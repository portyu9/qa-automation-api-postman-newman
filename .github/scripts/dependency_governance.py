#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import difflib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / ".github" / "dependency-governance.json"
PAGE_SIZE = 100
TRANSIENT_GET_ATTEMPTS = 3
TRANSIENT_GET_DELAY_SECONDS = 0.25
TRANSIENT_GET_STATUSES = frozenset({500, 502, 503, 504})
SAFE_TERMINAL_CONCLUSIONS = {"success", "neutral", "skipped"}
ACTION_LINE = re.compile(
    r"^(?P<prefix>\s*(?:-\s+)?uses:\s+)(?P<action>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)"
    r"@(?P<ref>[0-9a-fA-F]{40})(?P<suffix>\s+#\s+v(?P<version>\d+(?:\.\d+){0,2})\s*)$"
)
POSITIVE_INT = re.compile(r"^[1-9]\d*$")
QUALIFICATION_POLL_ATTEMPTS = 90
QUALIFICATION_POLL_INTERVAL_SECONDS = 10.0
POST_MERGE_POLL_ATTEMPTS = 120
POST_MERGE_POLL_INTERVAL_SECONDS = 10.0
_QUALIFICATION_WAIT_STATES = frozenset(
    {
        "requested",
        "existing-queued",
        "existing-in_progress",
        "existing-waiting",
        "existing-pending",
        "existing-requested",
    }
)


class GovernanceError(RuntimeError):
    """Operational/configuration failure: the workflow should fail."""


class PolicyBlock(RuntimeError):
    """Expected fail-closed policy decision: no merge, but not an outage."""


@dataclass(frozen=True)
class Assessment:
    pull: dict[str, Any]
    base_sha: str
    files: list[dict[str, Any]]
    ecosystem: str
    provenance: dict[str, Any]
    metadata: dict[str, Any]
    semantic: dict[str, Any]
    qualification: dict[str, Any] | None


def unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def parse_positive_integer(value: Any, name: str = "value") -> int:
    text = str(value if value is not None else "").strip()
    if not POSITIVE_INT.fullmatch(text):
        raise GovernanceError(f"{name} must be a positive integer")
    number = int(text)
    if number > 9_007_199_254_740_991:
        raise GovernanceError(f"{name} exceeds the safe integer range")
    return number


def load_config(path: Path | None = None) -> dict[str, Any]:
    config_path = path or Path(os.environ.get("GOVERNANCE_CONFIG", DEFAULT_CONFIG))
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GovernanceError(f"unable to read governance config {config_path}: {exc}") from exc
    errors = validate_config(config)
    if errors:
        raise GovernanceError("invalid dependency governance config:\n- " + "\n- ".join(errors))
    return config


def validate_config(config: dict[str, Any]) -> list[str]:
    errors: list[str] = []

    def nonempty(value: Any) -> bool:
        return isinstance(value, str) and bool(value.strip())

    if config.get("schemaVersion") != 1:
        errors.append("schemaVersion must equal 1")
    if config.get("botLogin") != "dependabot[bot]":
        errors.append("botLogin must be dependabot[bot]")
    if not isinstance(config.get("botUserId"), int) or config["botUserId"] <= 0:
        errors.append("botUserId must be a positive integer")
    if config.get("trustedWorkflowDispatchActorLogin") != "github-actions[bot]":
        errors.append("trustedWorkflowDispatchActorLogin must be github-actions[bot]")
    if config.get("trustedWorkflowDispatchActorUserId") != 41898282:
        errors.append("trustedWorkflowDispatchActorUserId must be the GitHub Actions bot identity")
    for key in (
        "botAuthorEmail",
        "trustedCommitterLogin",
        "gitCommitterName",
        "gitCommitterEmail",
        "signedOffBy",
        "baseBranch",
        "statusCommentMarker",
    ):
        if not nonempty(config.get(key)):
            errors.append(f"{key} must be non-empty")
    if config.get("mergeMethod") not in {"merge", "squash", "rebase"}:
        errors.append("mergeMethod is invalid")
    if not isinstance(config.get("automergeEnabled"), bool):
        errors.append("automergeEnabled must be boolean")
    if config.get("ownerApprovalRequired") is not True:
        errors.append("ownerApprovalRequired must remain true")
    if not nonempty(config.get("ownerApprovalLogin")):
        errors.append("ownerApprovalLogin must be non-empty")
    if not isinstance(config.get("ownerApprovalUserId"), int) or config.get("ownerApprovalUserId", 0) <= 0:
        errors.append("ownerApprovalUserId must be a positive integer")

    for key, maximum in (
        ("maxChangedFiles", 100),
        ("maxPullRequestAgeDays", 90),
        ("maxPaginationPages", 20),
    ):
        value = config.get(key)
        if not isinstance(value, int) or value < 1 or value > maximum:
            errors.append(f"{key} must be an integer from 1 to {maximum}")

    lease = config.get("nativeRefreshEscalationMinutes")
    if type(lease) is not int or not 30 <= lease <= 1440:
        errors.append("nativeRefreshEscalationMinutes must be an integer from 30 to 1440")

    labels = config.get("manualReviewLabels")
    if not isinstance(labels, list) or not labels or not all(nonempty(x) for x in labels):
        errors.append("manualReviewLabels must be a non-empty string list")

    workflows = config.get("requiredWorkflows")
    if not isinstance(workflows, list) or not workflows:
        errors.append("requiredWorkflows must be non-empty")
    else:
        names: set[str] = set()
        gates: set[str] = set()
        files: set[str] = set()
        for item in workflows:
            if not isinstance(item, dict):
                errors.append("each required workflow must be an object")
                continue
            workflow, gate, filename = item.get("workflow"), item.get("gate"), item.get("file")
            if not all(nonempty(x) for x in (workflow, gate, filename)):
                errors.append("each required workflow needs workflow, gate, and file")
                continue
            if "/" in filename or not re.fullmatch(r"[A-Za-z0-9._-]+\.ya?ml", filename):
                errors.append(f"workflow file {filename} must be a workflow basename")
            if workflow in names:
                errors.append(f"duplicate workflow {workflow}")
            if gate in gates:
                errors.append(f"duplicate gate {gate}")
            if filename in files:
                errors.append(f"duplicate workflow file {filename}")
            names.add(workflow)
            gates.add(gate)
            files.add(filename)

    allowed_updates = config.get("allowedActionUpdateTypes")
    if (
        not isinstance(allowed_updates, list)
        or not allowed_updates
        or any("major" in str(update) for update in allowed_updates)
    ):
        errors.append("allowedActionUpdateTypes must exist and never include major updates")

    manual_paths = config.get("manualReviewPaths")
    if not isinstance(manual_paths, list):
        errors.append("manualReviewPaths must be a list")
        manual_paths = []
    critical = {
        ".github/workflows/security.yml",
        ".github/workflows/dependency-governance.yml",
        ".github/dependency-governance.json",
        ".github/scripts/dependency_governance.py",
        ".github/scripts/dependency_governance_selfcheck.py",
        ".github/scripts/validate_codeql_sarif.py",
        ".github/scripts/validate_codeql_sarif_selfcheck.py",
        ".github/scripts/validate_security_stack.py",
        ".github/scripts/validate_npm_audit.js",
        ".github/scripts/test_npm_audit_validator.js",
        ".github/security/npm-audit-exceptions.json",
        ".github/dependabot.yml",
    }
    for path in sorted(critical):
        if path not in manual_paths:
            errors.append(f"{path} must require manual review")

    ecosystems = config.get("ecosystems")
    if not isinstance(ecosystems, dict):
        errors.append("ecosystems must be configured")
        return unique(errors)
    npm = ecosystems.get("npm")
    if not isinstance(npm, dict) or npm.get("mode") != "autonomous":
        errors.append("npm ecosystem must use governed autonomous validation")
    elif not isinstance(npm.get("files"), list) or npm.get("files") != ["package.json", "package-lock.json"]:
        errors.append("npm files must be exactly ['package.json', 'package-lock.json']")
    elif not nonempty(npm.get("reason")):
        errors.append("npm autonomous validation reason must be non-empty")

    actions = ecosystems.get("github-actions")
    if not isinstance(actions, dict):
        errors.append("github-actions ecosystem policy is missing")
    else:
        if not nonempty(actions.get("workflowPrefix")):
            errors.append("github-actions workflowPrefix must be non-empty")
        extensions = actions.get("extensions")
        if not isinstance(extensions, list) or sorted(extensions) != [".yaml", ".yml"]:
            errors.append("github-actions extensions must be .yml and .yaml")
    return unique(errors)


class GitHubApi:
    def __init__(self, token: str, repository: str, max_pagination_pages: int):
        if not token:
            raise GovernanceError("GITHUB_TOKEN is required")
        if repository.count("/") != 1:
            raise GovernanceError("GITHUB_REPOSITORY must be owner/repo")
        self.token = token
        self.repository = repository
        self.owner, self.repo = repository.split("/", 1)
        self.root = f"https://api.github.com/repos/{repository}"
        self.max_pagination_pages = max_pagination_pages

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        url = path if path.startswith("https://") else f"{self.root}{path}"
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "dependency-governance",
                **({"Content-Type": "application/json"} if payload is not None else {}),
            },
        )
        # Retry only authenticated GET. Writes may already have succeeded
        # remotely and must never be replayed by this controller.
        for attempt in range(TRANSIENT_GET_ATTEMPTS):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    raw = response.read()
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read(1000).decode("utf-8", "replace")
                if (
                    method == "GET"
                    and exc.code in TRANSIENT_GET_STATUSES
                    and attempt + 1 < TRANSIENT_GET_ATTEMPTS
                ):
                    time.sleep(TRANSIENT_GET_DELAY_SECONDS * (attempt + 1))
                    continue
                raise GovernanceError(
                    f"GitHub API {method} {url} failed ({exc.code}): {detail}"
                ) from exc
            except OSError as exc:
                raise GovernanceError(f"GitHub API {method} {url} failed: {exc}") from exc
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GovernanceError(f"GitHub API {method} {url} returned invalid JSON") from exc

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, payload: dict[str, Any]) -> Any:
        return self.request("POST", path, payload)

    def patch(self, path: str, payload: dict[str, Any]) -> Any:
        return self.request("PATCH", path, payload)

    def put(self, path: str, payload: dict[str, Any]) -> Any:
        return self.request("PUT", path, payload)

    def paginate(self, path: str, selector: str | None = None) -> list[Any]:
        values: list[Any] = []
        for page in range(1, self.max_pagination_pages + 1):
            separator = "&" if "?" in path else "?"
            payload = self.get(f"{path}{separator}per_page={PAGE_SIZE}&page={page}")
            page_values = payload.get(selector) if selector else payload
            if not isinstance(page_values, list):
                raise GovernanceError(
                    f"pagination endpoint {path} did not return {selector or 'an array'}"
                )
            values.extend(page_values)
            if len(page_values) < PAGE_SIZE:
                return values
        raise GovernanceError(
            f"pagination safety limit reached for {path} after "
            f"{self.max_pagination_pages} page(s)"
        )

    def file_at(self, filename: str, ref: str) -> str:
        encoded_path = "/".join(urllib.parse.quote(part, safe="") for part in filename.split("/"))
        payload = self.get(f"/contents/{encoded_path}?ref={urllib.parse.quote(ref, safe='')}")
        if payload.get("encoding") != "base64" or not isinstance(payload.get("content"), str):
            raise GovernanceError(f"unable to decode {filename}@{ref}")
        return base64.b64decode(payload["content"].replace("\n", "")).decode("utf-8")


def parse_dependabot_metadata(message: str) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    in_block = False
    for line in str(message or "").splitlines():
        if line.strip() == "updated-dependencies:":
            in_block = True
            continue
        if not in_block:
            continue
        if line.strip() == "...":
            break
        match = re.match(r"\s*-\s+dependency-name:\s*(.+?)\s*$", line)
        if match:
            if current:
                result.append(current)
            current = {"name": _unquote(match.group(1))}
            continue
        if not current:
            continue
        for key, field in (
            ("version", "dependency-version"),
            ("dependencyType", "dependency-type"),
            ("updateType", "update-type"),
        ):
            match = re.match(rf"\s+{re.escape(field)}:\s*(.+?)\s*$", line)
            if match:
                current[key] = _unquote(match.group(1))
    if current:
        result.append(current)
    return result


def _unquote(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1]
    return text


def classify_ecosystem(files: list[dict[str, Any]], config: dict[str, Any]) -> str:
    names = [str(file.get("filename", "")) for file in files]
    npm_files = set(config["ecosystems"]["npm"]["files"])
    if names and all(name in npm_files for name in names):
        return "npm"
    actions = config["ecosystems"]["github-actions"]
    prefix, extensions = actions["workflowPrefix"], tuple(actions["extensions"])
    if names and all(name.startswith(prefix) and name.endswith(extensions) for name in names):
        return "github-actions"
    return "unknown"


def validate_provenance(
    pull: dict[str, Any],
    commits: list[dict[str, Any]],
    base_sha: str,
    config: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    reasons: list[str] = []
    now = now or datetime.now(timezone.utc)
    user = pull.get("user") or {}
    if user.get("login") != config["botLogin"]:
        reasons.append(f"PR author is {user.get('login') or 'unknown'}, not {config['botLogin']}")
    if user.get("id") != config["botUserId"]:
        reasons.append(
            f"PR author numeric identity is {user.get('id', 'unknown')}, expected {config['botUserId']}"
        )
    base = pull.get("base") or {}
    head = pull.get("head") or {}
    if base.get("ref") != config["baseBranch"]:
        reasons.append(f"base branch is {base.get('ref')}, expected {config['baseBranch']}")
    if (head.get("repo") or {}).get("full_name") != (base.get("repo") or {}).get("full_name"):
        reasons.append("Dependabot PR head must be in the same repository")
    if not str(head.get("ref") or "").startswith("dependabot/"):
        reasons.append("head branch is not a Dependabot branch")
    if pull.get("draft"):
        reasons.append("draft PRs are never autonomously merged")
    if config.get("automergeEnabled") is not True:
        reasons.append("repository autonomous merge kill switch is disabled")

    labels = {
        label if isinstance(label, str) else label.get("name")
        for label in (pull.get("labels") or [])
    }
    for label in config["manualReviewLabels"]:
        if label in labels:
            reasons.append(f"PR carries manual-review label {label}")

    try:
        created_at = datetime.fromisoformat(str(pull.get("created_at")).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        reasons.append("PR creation timestamp is invalid")
    else:
        age = now - created_at.astimezone(timezone.utc)
        if age.total_seconds() > config["maxPullRequestAgeDays"] * 86_400:
            reasons.append(
                f"PR is older than autonomous limit {config['maxPullRequestAgeDays']} day(s)"
            )

    if len(commits) != 1 or pull.get("commits") != 1:
        reasons.append("autonomous merge requires exactly one untouched Dependabot commit")
    commit = commits[0] if len(commits) == 1 else None
    if commit:
        author = commit.get("author") or {}
        committer = commit.get("committer") or {}
        git_commit = commit.get("commit") or {}
        git_author = git_commit.get("author") or {}
        git_committer = git_commit.get("committer") or {}
        verification = git_commit.get("verification") or {}
        if author.get("login") != config["botLogin"]:
            reasons.append(
                f"commit author is {author.get('login') or 'unknown'}, not {config['botLogin']}"
            )
        if author.get("id") != config["botUserId"]:
            reasons.append("commit author numeric identity does not match canonical Dependabot")
        if committer.get("login") != config["trustedCommitterLogin"]:
            reasons.append(
                f"commit was materialized by {committer.get('login') or 'unknown'}, "
                f"expected {config['trustedCommitterLogin']}"
            )
        if git_author.get("name") != config["botLogin"]:
            reasons.append("Git commit author name does not match Dependabot")
        if git_author.get("email") != config["botAuthorEmail"]:
            reasons.append("Git commit author email does not match canonical Dependabot identity")
        if (
            git_committer.get("name") != config["gitCommitterName"]
            or git_committer.get("email") != config["gitCommitterEmail"]
        ):
            reasons.append("Git commit committer identity does not match GitHub signing infrastructure")
        if verification.get("verified") is not True or verification.get("reason") != "valid":
            reasons.append("Dependabot commit signature is not GitHub-verified as valid")
        if not isinstance(verification.get("signature"), str) or not verification["signature"]:
            reasons.append("Dependabot commit has no verifiable signature material")
        if config["signedOffBy"] not in str(git_commit.get("message") or ""):
            reasons.append("Dependabot commit is missing the canonical Signed-off-by trailer")
        parents = commit.get("parents") or []
        if len(parents) != 1:
            reasons.append("Dependabot commit must not be a merge commit")
        elif parents[0].get("sha") != base_sha:
            reasons.append("PR is not rebased directly on the current base branch head")
        if commit.get("sha") != head.get("sha"):
            reasons.append("PR head SHA does not equal the verified Dependabot commit SHA")
    return {"eligible": not reasons, "reasons": unique(reasons), "commit": commit}


def validate_signed_metadata(commit: dict[str, Any] | None) -> dict[str, Any]:
    metadata = parse_dependabot_metadata(((commit or {}).get("commit") or {}).get("message", ""))
    reasons: list[str] = []
    if not metadata:
        reasons.append("verified Dependabot commit contains no updated-dependencies metadata")
    for item in metadata:
        if not item.get("name") or not item.get("version"):
            reasons.append("Dependabot metadata entry is incomplete")
    return {"eligible": not reasons, "reasons": unique(reasons), "metadata": metadata}


def parse_version(value: str) -> tuple[int, int, int] | None:
    parts = value.split(".")
    if not 1 <= len(parts) <= 3 or any(not part.isdigit() for part in parts):
        return None
    numbers = [int(part) for part in parts]
    numbers.extend([0] * (3 - len(numbers)))
    return tuple(numbers)  # type: ignore[return-value]


def compare_versions(old: str, new: str) -> str:
    old_v, new_v = parse_version(old), parse_version(new)
    if old_v is None or new_v is None:
        return "unknown"
    if new_v < old_v:
        return "downgrade"
    if new_v[0] != old_v[0]:
        return "major"
    if old_v[0] == 0 and new_v[1] != old_v[1]:
        return "major-risk"
    if new_v[1] != old_v[1]:
        return "minor"
    if new_v[2] != old_v[2]:
        return "patch"
    return "same"


def _changed_line_pairs(base_text: str, head_text: str) -> list[tuple[str | None, str | None]]:
    before = base_text.splitlines()
    after = head_text.splitlines()
    matcher = difflib.SequenceMatcher(a=before, b=after, autojunk=False)
    pairs: list[tuple[str | None, str | None]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old = before[i1:i2]
        new = after[j1:j2]
        if tag != "replace" or len(old) != len(new):
            pairs.extend((line, None) for line in old)
            pairs.extend((None, line) for line in new)
            continue
        pairs.extend(zip(old, new, strict=True))
    return pairs


def validate_actions_semantic_change(
    files: list[dict[str, Any]],
    base_contents: dict[str, str],
    head_contents: dict[str, str],
    metadata: list[dict[str, str]],
    config: dict[str, Any],
) -> dict[str, Any]:
    reasons: list[str] = []
    changes: list[dict[str, str]] = []
    metadata_by_name = {item.get("name"): item for item in metadata if item.get("name")}

    for file in files:
        filename = str(file.get("filename") or "")
        before = base_contents.get(filename)
        after = head_contents.get(filename)
        if before is None or after is None:
            reasons.append(f"unable to load both revisions of {filename}")
            continue

        pairs = _changed_line_pairs(before, after)
        if not pairs:
            reasons.append(f"{filename} contains no semantic action reference change")
            continue
        for old_line, new_line in pairs:
            if old_line is None or new_line is None:
                reasons.append(f"{filename} changes line structure outside a uses reference")
                continue
            old_match, new_match = ACTION_LINE.fullmatch(old_line), ACTION_LINE.fullmatch(new_line)
            if not old_match or not new_match:
                reasons.append(f"{filename} changes content outside an immutable uses reference")
                continue
            if old_match.group("prefix") != new_match.group("prefix"):
                reasons.append(f"{filename} changes YAML structure around an action reference")
                continue
            if old_match.group("action") != new_match.group("action"):
                reasons.append(f"{filename} changes action identity")
                continue
            if old_match.group("ref") == new_match.group("ref"):
                reasons.append(f"{filename} changes action annotation without changing immutable SHA")
                continue

            action = old_match.group("action")
            signed = metadata_by_name.get(action)
            if not signed:
                reasons.append(f"{action} changed but is absent from signed Dependabot metadata")
                continue
            update_type = signed.get("updateType")
            if update_type not in config["allowedActionUpdateTypes"]:
                reasons.append(f"{action} uses non-autonomous update type {update_type or 'unknown'}")

            old_version, new_version = old_match.group("version"), new_match.group("version")
            # Grouped GitHub Actions metadata can lag the exact immutable pin selected by
            # Dependabot (for example metadata may name v4.38.1 while the workflow diff
            # pins v4.38.2). Keep signed metadata authoritative for action identity and
            # update type, while proving the exact version transition from the reviewed
            # one-for-one immutable workflow diff itself.
            risk = compare_versions(old_version, new_version)
            if risk in {"major", "major-risk", "downgrade", "unknown"}:
                reasons.append(f"{action} action annotation transition is {risk}")
            elif risk == "same" and update_type not in config["allowedActionUpdateTypes"]:
                reasons.append(f"{action} coarse action annotation cannot prove a non-major update")
            changes.append(
                {
                    "ecosystem": "github-actions",
                    "name": action,
                    "from": old_version,
                    "to": new_version,
                    "risk": risk,
                }
            )

    changed_names = {change["name"] for change in changes}
    metadata_names = {item.get("name") for item in metadata}
    extras = sorted(name for name in metadata_names if name and name not in changed_names)
    if extras:
        reasons.append(
            "signed metadata contains dependency changes not proven in workflow diff: "
            + ", ".join(extras)
        )
    if not changes:
        reasons.append("no immutable GitHub Action update could be proven")
    return {"eligible": not reasons, "reasons": unique(reasons), "changes": changes}


def validate_npm_semantic_change(
    base_package: dict[str, Any],
    head_package: dict[str, Any],
    base_lock: dict[str, Any],
    head_lock: dict[str, Any],
    metadata: list[dict[str, str]],
    config: dict[str, Any],
) -> dict[str, Any]:
    """Validate Dependabot dependency versions against immutable package and lock authority."""
    reasons: list[str] = []
    changes: list[dict[str, str]] = []
    sections = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")

    def without_dependencies(value: dict[str, Any], *, root: bool = False) -> dict[str, Any]:
        result = {k: v for k, v in value.items() if k not in sections}
        if root:
            overrides = result.pop("overrides", None)
            if overrides is not None and overrides != base_package.get("overrides", {}):
                reasons.append("package-lock root overrides conflict with immutable package.json")
        return result

    if without_dependencies(base_package) != without_dependencies(head_package):
        reasons.append("package.json runtime, scripts, or security overrides changed")
    if not all(base_lock.get(key) == head_lock.get(key) for key in ("name", "version", "lockfileVersion")):
        reasons.append("package-lock identity or format changed")
    before_packages = base_lock.get("packages")
    after_packages = head_lock.get("packages")
    if not isinstance(before_packages, dict) or not isinstance(after_packages, dict):
        return {"eligible": False, "reasons": ["package-lock packages graph is missing"], "changes": []}
    before_root = before_packages.get("")
    after_root = after_packages.get("")
    if not isinstance(before_root, dict) or not isinstance(after_root, dict):
        return {"eligible": False, "reasons": ["package-lock root package record is missing"], "changes": []}
    if without_dependencies(before_root, root=True) != without_dependencies(after_root, root=True):
        reasons.append("package-lock root changed outside versioned dependency declarations")
    for section in sections:
        if after_root.get(section, {}) != head_package.get(section, {}):
            reasons.append(f"package-lock root {section} differs from package.json")

    old_specs: dict[str, tuple[str, str]] = {}
    new_specs: dict[str, tuple[str, str]] = {}
    for section in sections:
        for dep, spec in base_package.get(section, {}).items():
            if dep in old_specs:
                reasons.append(f"duplicate direct dependency {dep}")
            old_specs[dep] = (section, spec)
        for dep, spec in head_package.get(section, {}).items():
            if dep in new_specs:
                reasons.append(f"duplicate direct dependency {dep}")
            new_specs[dep] = (section, spec)
    if set(old_specs) != set(new_specs):
        reasons.append("direct dependency names were added or removed")
    for dep in sorted(set(old_specs) & set(new_specs)):
        old_section, old_spec = old_specs[dep]
        section, new_spec = new_specs[dep]
        if section != old_section:
            reasons.append(f"{dep} changed its direct dependency section")
        if old_spec == new_spec:
            continue
        risk = compare_versions(old_spec, new_spec)
        if risk not in {"patch", "minor"}:
            reasons.append(f"{dep} has non-autonomous version change {risk}")
        changes.append({"dependency": dep, "from": old_spec, "to": new_spec, "risk": risk})

    if not changes:
        # An attested Dependabot security update may repair an indirect
        # dependency without modifying package.json. Prove every changed
        # lock record against signed metadata; never trust PR titles.
        if base_package != head_package:
            reasons.append("lockfile-only security update modifies package.json")
        before_envelope = {k: v for k, v in base_lock.items() if k != "packages"}
        after_envelope = {k: v for k, v in head_lock.items() if k != "packages"}
        if before_envelope != after_envelope or before_root != after_root:
            reasons.append("lockfile-only security update modifies root or lockfile metadata")
        if not metadata or any(
            item.get("dependencyType") != "indirect"
            or item.get("updateType") not in {
                "security-update:semver-patch", "security-update:semver-minor"
            }
            for item in metadata
        ):
            reasons.append("lockfile-only update requires signed indirect security metadata")

        package_paths = sorted(set(before_packages) | set(after_packages))
        changed_paths = [
            package_path for package_path in package_paths
            if package_path and before_packages.get(package_path) != after_packages.get(package_path)
        ]
        if not changed_paths:
            reasons.append("lockfile-only update has no package records changed")
        evidence_by_name = {item.get("name", ""): item for item in metadata}
        for package_path in changed_paths:
            match = re.search(r"(?:^|/)node_modules/((?:@[^/]+/)?[^/]+)$", package_path)
            dep = match.group(1) if match else ""
            previous = before_packages.get(package_path)
            current = after_packages.get(package_path)
            item = evidence_by_name.get(dep, {})
            if not dep or not isinstance(previous, dict) or not isinstance(current, dict) or not item:
                reasons.append(f"unsigned, added or removed indirect package: {package_path}")
                continue

            risk = compare_versions(
                str(previous.get("version", "")), str(current.get("version", ""))
            )
            if risk not in {"patch", "minor"} or item.get("version") != current.get("version"):
                reasons.append(f"{dep} indirect upgrade lacks signed patch/minor version proof")
            if item.get("updateType") != f"security-update:semver-{risk}":
                reasons.append(f"{dep} indirect metadata update type disagrees with exact version")
            tar_name = dep.split("/")[-1]
            expected_tarball = (
                f"https://registry.npmjs.org/{dep}/-/{tar_name}-{current.get('version', '')}.tgz"
            )
            if current.get("resolved") != expected_tarball:
                reasons.append(f"{dep} indirect tarball lacks canonical npm registry provenance")
            integrity = current.get("integrity", "")
            if not isinstance(integrity, str) or not re.fullmatch(
                r"sha512-[A-Za-z0-9+/]{86}==", integrity
            ):
                reasons.append(f"{dep} indirect package lacks strong SHA-512 integrity")
            identity_fields = {"version", "resolved", "integrity"}
            old_fixed = {k: v for k, v in previous.items() if k not in identity_fields}
            new_fixed = {k: v for k, v in current.items() if k not in identity_fields}
            if old_fixed != new_fixed:
                reasons.append(f"{dep} indirect update mutates dependencies or lifecycle metadata")
            changes.append({
                "dependency": dep, "from": previous.get("version", ""),
                "to": current.get("version", ""), "risk": risk, "indirect": True,
            })

    signed = {item.get("name", ""): item for item in metadata}
    if len(signed) != len(metadata) or set(signed) != {item["dependency"] for item in changes}:
        reasons.append("signed Dependabot metadata does not exactly match direct version changes")
    for change in changes:
        dep = change["dependency"]
        signed_item = signed.get(dep, {})
        if change.get("indirect"):
            if signed_item.get("dependencyType") != "indirect":
                reasons.append(f"{dep} must be signed as an indirect security dependency")
            if signed_item.get("updateType") != f"security-update:semver-{change['risk']}":
                reasons.append(f"{dep} indirect update is not a signed compatible security fix")
            continue
        expected_type = "direct:development" if new_specs[dep][0] == "devDependencies" else "direct:production"
        if signed_item.get("dependencyType") != expected_type:
            reasons.append(f"{dep} signed dependency type differs from manifest section")
        if signed_item.get("updateType") not in config["allowedActionUpdateTypes"]:
            reasons.append(f"{dep} signed update is not permitted minor/patch")
        if str(signed_item.get("version", "")).removeprefix("v") != new_specs[dep][1].lstrip("^~v"):
            reasons.append(f"{dep} signed resolved version differs from package.json")
        locked = after_packages.get("node_modules/" + dep)
        if not isinstance(locked, dict) or locked.get("version") != new_specs[dep][1].lstrip("^~v"):
            reasons.append(f"{dep} lockfile direct package version does not match signed update")

    for package_path, record in after_packages.items():
        if package_path == "":
            continue
        previous = before_packages.get(package_path)
        if not isinstance(record, dict):
            reasons.append(f"package-lock package record is invalid for {package_path}")
            continue
        if record.get("hasInstallScript") is True and (not isinstance(previous, dict) or previous.get("hasInstallScript") is not True):
            reasons.append(f"{package_path} adds an unreviewed install lifecycle script")
        if isinstance(previous, dict) and previous.get("integrity") and not record.get("integrity"):
            reasons.append(f"{package_path} removes dependency integrity metadata")
        if record != previous and record.get("version") != (previous or {}).get("version"):
            if not isinstance(record.get("integrity"), str) or not record["integrity"].startswith("sha512-"):
                reasons.append(f"{package_path} lacks SHA-512 package integrity")
    if not changes:
        reasons.append("Dependabot PR changes no direct dependency version")
    return {"eligible": not reasons, "reasons": unique(reasons), "changes": changes}


def _workflow_subject_identity_matches(
    run: dict[str, Any], pull: dict[str, Any], requirement: dict[str, str]
) -> bool:
    expected_path = f".github/workflows/{requirement['file']}"
    return (
        run.get("name") == requirement["workflow"]
        and run.get("path") == expected_path
        and run.get("head_sha") == (pull.get("head") or {}).get("sha")
        and run.get("head_branch") == (pull.get("head") or {}).get("ref")
    )


def workflow_identity_matches(
    run: dict[str, Any], pull: dict[str, Any], requirement: dict[str, str]
) -> bool:
    associations = run.get("pull_requests")
    association_matches = (
        not isinstance(associations, list)
        or not associations
        or any(item.get("number") == pull.get("number") for item in associations)
    )
    return (
        _workflow_subject_identity_matches(run, pull, requirement)
        and run.get("event") == "pull_request"
        and association_matches
    )


def trusted_dispatch_identity_matches(
    run: dict[str, Any],
    pull: dict[str, Any],
    requirement: dict[str, str],
    config: dict[str, Any],
) -> bool:
    actor = run.get("actor") or {}
    triggering_actor = run.get("triggering_actor") or {}
    expected_login = config["trustedWorkflowDispatchActorLogin"]
    expected_id = config["trustedWorkflowDispatchActorUserId"]
    return (
        _workflow_subject_identity_matches(run, pull, requirement)
        and run.get("event") == "workflow_dispatch"
        and actor.get("login") == expected_login
        and actor.get("id") == expected_id
        and triggering_actor.get("login") == expected_login
        and triggering_actor.get("id") == expected_id
    )


def select_qualification_run(
    runs: list[dict[str, Any]],
    pull: dict[str, Any],
    requirement: dict[str, str],
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if config is not None:
        dispatches = [
            run
            for run in runs
            if trusted_dispatch_identity_matches(run, pull, requirement, config)
        ]
        dispatches.sort(
            key=lambda run: str(run.get("updated_at") or run.get("created_at") or ""),
            reverse=True,
        )
        if dispatches:
            return dispatches[0]

    matches = [run for run in runs if workflow_identity_matches(run, pull, requirement)]
    matches.sort(
        key=lambda run: str(run.get("updated_at") or run.get("created_at") or ""),
        reverse=True,
    )
    return matches[0] if matches else None


def qualification_for_head(
    api: GitHubApi, pull: dict[str, Any], config: dict[str, Any]
) -> dict[str, Any]:
    head_sha = (pull.get("head") or {}).get("sha")
    query = urllib.parse.urlencode({"head_sha": head_sha})
    runs = api.paginate(f"/actions/runs?{query}", "workflow_runs")
    qualifications: list[dict[str, Any]] = []
    any_failed = False
    all_success = True

    for requirement in config["requiredWorkflows"]:
        run = select_qualification_run(runs, pull, requirement, config)
        if not run:
            all_success = False
            qualifications.append({**requirement, "state": "missing", "runId": None})
            continue
        if run.get("status") != "completed":
            all_success = False
            qualifications.append(
                {**requirement, "state": str(run.get("status") or "pending"), "runId": run.get("id")}
            )
            continue
        if run.get("conclusion") != "success":
            all_success = False
            any_failed = True
            qualifications.append(
                {
                    **requirement,
                    "state": f"workflow-{run.get('conclusion') or 'unknown'}",
                    "runId": run.get("id"),
                }
            )
            continue

        jobs = api.paginate(f"/actions/runs/{run['id']}/jobs", "jobs")
        gates = [job for job in jobs if job.get("name") == requirement["gate"]]
        if len(gates) != 1:
            state = "gate-missing" if not gates else "gate-ambiguous"
            all_success = False
            any_failed = True
        else:
            gate = gates[0]
            if gate.get("status") != "completed":
                state = str(gate.get("status") or "gate-pending")
                all_success = False
            elif gate.get("conclusion") != "success":
                state = f"gate-{gate.get('conclusion') or 'unknown'}"
                all_success = False
                any_failed = True
            else:
                state = "success"
        qualifications.append({**requirement, "state": state, "runId": run.get("id")})

    relevant_runs: list[dict[str, Any]] = []
    for run in runs:
        if run.get("head_sha") != head_sha:
            continue
        if run.get("event") == "pull_request":
            relevant_runs.append(run)
            continue
        if any(
            trusted_dispatch_identity_matches(run, pull, requirement, config)
            for requirement in config["requiredWorkflows"]
        ):
            relevant_runs.append(run)
    relevant_runs.sort(
        key=lambda run: str(run.get("updated_at") or run.get("created_at") or ""),
        reverse=True,
    )
    latest_by_identity: dict[str, dict[str, Any]] = {}
    for run in relevant_runs:
        identity = str(run.get("path") or run.get("name") or run.get("id"))
        latest_by_identity.setdefault(identity, run)
    for run in latest_by_identity.values():
        if run.get("status") != "completed":
            all_success = False
        elif run.get("conclusion") not in SAFE_TERMINAL_CONCLUSIONS:
            all_success = False
            any_failed = True

    return {
        "allSuccess": all_success,
        "anyFailed": any_failed,
        "qualifications": qualifications,
        "runCount": len(runs),
    }

def get_current_base_sha(api: GitHubApi, branch: str) -> str:
    payload = api.get(f"/git/ref/heads/{urllib.parse.quote(branch, safe='')}")
    sha = ((payload or {}).get("object") or {}).get("sha")
    if not sha:
        raise GovernanceError(f"unable to resolve base branch {branch}")
    return sha


def get_pull_files(
    api: GitHubApi, pull: dict[str, Any], config: dict[str, Any]
) -> list[dict[str, Any]]:
    reported = pull.get("changed_files")
    if isinstance(reported, int) and reported > config["maxChangedFiles"]:
        raise PolicyBlock(
            f"PR changes {reported} files, exceeding autonomous limit {config['maxChangedFiles']}"
        )
    files = api.paginate(f"/pulls/{pull['number']}/files")
    if len(files) > config["maxChangedFiles"]:
        raise PolicyBlock(
            f"PR changes {len(files)} files, exceeding autonomous limit {config['maxChangedFiles']}"
        )
    if isinstance(reported, int) and reported != len(files):
        raise GovernanceError(
            f"GitHub reports {reported} changed files but pagination enumerated {len(files)}"
        )
    return files


def get_pull_commits(api: GitHubApi, pull: dict[str, Any]) -> list[dict[str, Any]]:
    reported = pull.get("commits")
    if isinstance(reported, int) and reported > 100:
        raise PolicyBlock(f"PR contains {reported} commits; refusing oversized autonomous history")
    commits = api.paginate(f"/pulls/{pull['number']}/commits")
    if isinstance(reported, int) and reported != len(commits):
        raise GovernanceError(
            f"GitHub reports {reported} commits but pagination enumerated {len(commits)}"
        )
    return commits


def assess_pull(
    api: GitHubApi,
    number: int,
    config: dict[str, Any],
    include_qualification: bool = True,
) -> Assessment:
    pull = api.get(f"/pulls/{number}")
    base_sha = get_current_base_sha(api, config["baseBranch"])
    try:
        files = get_pull_files(api, pull, config)
        commits = get_pull_commits(api, pull)
    except PolicyBlock as exc:
        fallback = {"eligible": False, "reasons": [str(exc)], "commit": None}
        return Assessment(
            pull,
            base_sha,
            [],
            "unknown",
            fallback,
            {
                "eligible": False,
                "reasons": ["provenance could not be established"],
                "metadata": [],
            },
            {
                "eligible": False,
                "reasons": ["change semantics were not evaluated"],
                "changes": [],
            },
            {"allSuccess": False, "anyFailed": False, "qualifications": []}
            if include_qualification
            else None,
        )

    provenance = validate_provenance(pull, commits, base_sha, config)
    metadata = (
        validate_signed_metadata(provenance["commit"])
        if provenance["commit"]
        else {
            "eligible": False,
            "reasons": ["no single verified Dependabot commit"],
            "metadata": [],
        }
    )
    ecosystem = classify_ecosystem(files, config)

    if ecosystem == "npm" and provenance["eligible"] and metadata["eligible"]:
        base_package = json.loads(api.file_at("package.json", base_sha))
        head_package = json.loads(api.file_at("package.json", (pull.get("head") or {})["sha"]))
        base_lock = json.loads(api.file_at("package-lock.json", base_sha))
        head_lock = json.loads(api.file_at("package-lock.json", (pull.get("head") or {})["sha"]))
        semantic = validate_npm_semantic_change(
            base_package, head_package, base_lock, head_lock, metadata["metadata"], config
        )
    elif ecosystem == "github-actions" and provenance["eligible"] and metadata["eligible"]:
        base_ref = base_sha
        head_ref = (pull.get("head") or {}).get("sha")
        base_contents: dict[str, str] = {}
        head_contents: dict[str, str] = {}
        for file in files:
            filename = str(file.get("filename") or "")
            base_contents[filename] = api.file_at(filename, base_ref)
            head_contents[filename] = api.file_at(filename, head_ref)
        semantic = validate_actions_semantic_change(
            files, base_contents, head_contents, metadata["metadata"], config
        )
    elif ecosystem == "github-actions":
        semantic = {
            "eligible": False,
            "reasons": [
                "semantic auto-merge evaluation skipped because provenance or signed metadata is not eligible"
            ],
            "changes": [],
        }
    else:
        semantic = {
            "eligible": False,
            "reasons": [
                "changed files do not match an autonomously supported dependency ecosystem"
            ],
            "changes": [],
        }

    qualification = None
    if include_qualification:
        if provenance["eligible"] and metadata["eligible"] and semantic["eligible"]:
            qualification = qualification_for_head(api, pull, config)
        else:
            qualification = {
                "allSuccess": False,
                "anyFailed": False,
                "qualifications": [
                    {**item, "state": "not-evaluated", "runId": None}
                    for item in config["requiredWorkflows"]
                ],
            }
    return Assessment(
        pull,
        base_sha,
        files,
        ecosystem,
        provenance,
        metadata,
        semantic,
        qualification,
    )


def render_comment(
    assessment: Assessment,
    config: dict[str, Any],
    merged: bool = False,
    dispatches: list[dict[str, Any]] | None = None,
) -> str:
    dispatches = dispatches or []
    pull = assessment.pull
    eligible = (
        assessment.provenance["eligible"]
        and assessment.metadata["eligible"]
        and assessment.semantic["eligible"]
    )
    exact_green = bool(assessment.qualification and assessment.qualification.get("allSuccess"))
    decision = "MERGED" if merged else "QUALIFIED" if eligible and exact_green else "MANUAL / WAIT"
    lines = [
        config["statusCommentMarker"],
        "## Dependency governance",
        "",
        f"**Decision:** `{decision}`",
        "",
        f"- Ecosystem: `{assessment.ecosystem}`",
        f"- Head: `{(pull.get('head') or {}).get('sha', 'unknown')}`",
        f"- Current `{config['baseBranch']}`: `{assessment.base_sha}`",
        f"- Canonical provenance: `{'pass' if assessment.provenance['eligible'] else 'blocked'}`",
        f"- Signed metadata: `{'pass' if assessment.metadata['eligible'] else 'blocked'}`",
        f"- Semantic scope: `{'pass' if assessment.semantic['eligible'] else 'blocked'}`",
    ]
    blockers = unique(
        assessment.provenance["reasons"]
        + assessment.metadata["reasons"]
        + assessment.semantic["reasons"]
    )
    if blockers:
        lines.extend(["", "**Why autonomous merge is blocked**", ""])
        lines.extend(f"- {reason}" for reason in blockers)

    if assessment.qualification:
        lines.extend(
            [
                "",
                "**Exact-head qualification**",
                "",
                "| Workflow | Stable gate | State |",
                "| --- | --- | --- |",
            ]
        )
        for item in assessment.qualification["qualifications"]:
            lines.append(
                f"| `{item['workflow']}` | `{item['gate']}` | `{item['state']}` |"
            )

    if merged and dispatches:
        lines.extend(
            [
                "",
                "**Post-merge exact-main requalification**",
                "",
                "| Workflow | Stable gate | State |",
                "| --- | --- | --- |",
            ]
        )
        for item in dispatches:
            lines.append(
                f"| `{item['workflow']}` | `{item.get('gate', 'unknown')}` | `{item['state']}` |"
            )

    lines.extend(
        [
            "",
            "> Safety invariant: privileged governance executes only trusted default-branch code, "
            "requires an untouched GitHub-signed Dependabot commit directly on current main, proves "
            "exact workflow identities and stable gates for the exact head, requires an owner-authenticated "
            "approval for that exact SHA, and never autonomously merges major, downgrade, stale-base, "
            "aged-out, control-plane, or semantically ambiguous changes. Every autonomous merge is then "
            "requalified on its exact resulting main commit.",
            "",
        ]
    )
    return "\n".join(lines)


def upsert_comment(api: GitHubApi, pull_number: int, marker: str, body: str) -> None:
    comments = api.paginate(f"/issues/{pull_number}/comments")
    matches = [
        comment
        for comment in comments
        if (comment.get("user") or {}).get("login") == "github-actions[bot]"
        and marker in str(comment.get("body") or "")
    ]
    if len(matches) > 1:
        raise GovernanceError(
            f"found {len(matches)} governance status comments; refusing ambiguous idempotent update"
        )
    if matches:
        api.patch(f"/issues/comments/{matches[0]['id']}", {"body": body})
    else:
        api.post(f"/issues/{pull_number}/comments", {"body": body})


OWNER_REVIEW_MARKER = "<!-- dependency-owner-review:v1:"
OWNER_APPROVAL_MARKER = "<!-- dependency-owner-approval:v1:"
OWNER_REFRESH_MARKER = "<!-- dependency-owner-refresh:v1:"


def verify_owner_identity(owner_api: GitHubApi | None, config: dict[str, Any]) -> None:
    if owner_api is None:
        raise GovernanceError(
            "DEPENDABOT_OWNER_TOKEN is required for owner-authenticated Dependabot refresh, review, and approval"
        )
    identity = owner_api.get("https://api.github.com/user")
    if not isinstance(identity, dict):
        raise GovernanceError("owner token identity response is invalid")
    if (
        identity.get("login") != config["ownerApprovalLogin"]
        or identity.get("id") != config["ownerApprovalUserId"]
    ):
        raise GovernanceError(
            "DEPENDABOT_OWNER_TOKEN does not authenticate the configured repository owner identity"
        )


def verify_scheduled_owner_readiness(
    event_name: str, owner_api: GitHubApi | None, config: dict[str, Any]
) -> dict[str, Any]:
    """An empty scheduled Dependabot queue does not excuse missing owner authority."""
    if event_name != "schedule":
        return {"checked": False}
    verify_owner_identity(owner_api, config)
    return {"checked": True, "identity": "verified"}


def has_exact_owner_approval(
    owner_api: GitHubApi, number: int, head_sha: str, config: dict[str, Any]
) -> bool:
    reviews = owner_api.paginate(f"/pulls/{number}/reviews")
    return any(
        review.get("state") == "APPROVED"
        and review.get("commit_id") == head_sha
        and (review.get("user") or {}).get("login") == config["ownerApprovalLogin"]
        and (review.get("user") or {}).get("id") == config["ownerApprovalUserId"]
        for review in reviews
    )


def ensure_owner_review_and_approval(
    owner_api: GitHubApi | None,
    assessment: Assessment,
    config: dict[str, Any],
) -> None:
    verify_owner_identity(owner_api, config)
    assert owner_api is not None
    number = int(assessment.pull["number"])
    head_sha = str((assessment.pull.get("head") or {}).get("sha") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        raise GovernanceError("Dependabot head SHA is not canonical")

    comment_marker = f"{OWNER_REVIEW_MARKER}{head_sha} -->"
    comments = owner_api.paginate(f"/issues/{number}/comments")
    exact_comments = [
        comment
        for comment in comments
        if comment_marker in str(comment.get("body") or "")
        and (comment.get("user") or {}).get("login") == config["ownerApprovalLogin"]
        and (comment.get("user") or {}).get("id") == config["ownerApprovalUserId"]
    ]
    if len(exact_comments) > 1:
        raise GovernanceError(f"PR #{number} has duplicate exact-head owner review comments")
    if not exact_comments:
        owner_api.post(
            f"/issues/{number}/comments",
            {
                "body": (
                    f"{comment_marker}\n"
                    "## Owner-authenticated Dependabot review\n\n"
                    f"- Exact head: {head_sha}\n"
                    "- Canonical Dependabot provenance: **pass**\n"
                    "- Semantic dependency scope: **pass**\n"
                    "- Exact-head CI / Extended / Security / Docs qualification: **pass**\n"
                    "- Action: approve this exact head, revalidate it, then merge only if unchanged and qualified.\n"
                )
            },
        )

    if not has_exact_owner_approval(owner_api, number, head_sha, config):
        owner_api.post(
            f"/pulls/{number}/reviews",
            {
                "event": "APPROVE",
                "commit_id": head_sha,
                "body": (
                    f"{OWNER_APPROVAL_MARKER}{head_sha} -->\n"
                    "Owner-authenticated automated approval for this exact Dependabot head after "
                    "canonical provenance, governed semantic scope, and all required exact-head "
                    "qualification gates passed. Repository rules remain authoritative."
                ),
            },
        )
    if not has_exact_owner_approval(owner_api, number, head_sha, config):
        raise GovernanceError(f"PR #{number} does not have the required exact-head owner approval")


def request_dependabot_refresh(
    owner_api: GitHubApi | None,
    assessment: Assessment,
    config: dict[str, Any],
    *,
    observed_at: datetime | None = None,
) -> bool:
    """Escalate an ignored signed native rebase once, without mutating bot refs."""
    stale_reason = "PR is not rebased directly on the current base branch head"
    if assessment.provenance.get("reasons") != [stale_reason]:
        return False
    verify_owner_identity(owner_api, config)
    assert owner_api is not None
    now = observed_at if observed_at is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise GovernanceError("Dependabot refresh observation clock must be timezone-aware")
    number = int(assessment.pull["number"])
    head_sha = str((assessment.pull.get("head") or {}).get("sha") or "")
    comments = owner_api.paginate(f"/issues/{number}/comments")

    def marker(command: str) -> str:
        return f"{OWNER_REFRESH_MARKER}{head_sha}:{assessment.base_sha}:{command} -->"

    def matching(command: str) -> list[dict[str, Any]]:
        return [
            item for item in comments
            if marker(command) in str(item.get("body") or "")
            and (item.get("user") or {}).get("login") == config["ownerApprovalLogin"]
            and (item.get("user") or {}).get("id") == config["ownerApprovalUserId"]
            and item.get("performed_via_github_app") is None
        ]

    rebases = matching("rebase")
    recreates = matching("recreate")
    if len(rebases) > 1 or len(recreates) > 1:
        raise GovernanceError("ambiguous owner-authenticated Dependabot refresh markers")

    command = "rebase"
    if rebases:
        raw = rebases[0].get("created_at")
        try:
            issued = datetime.fromisoformat(raw.replace("Z", "+00:00")) if isinstance(raw, str) else None
        except ValueError:
            issued = None
        # No trusted timestamp, no escalation; future timestamps also fail closed.
        if issued is None or issued.tzinfo is None or now < issued.astimezone(timezone.utc):
            return True
        if now - issued.astimezone(timezone.utc) < timedelta(minutes=config["nativeRefreshEscalationMinutes"]):
            return True
        command = "recreate"
    if (command == "rebase" and rebases) or (command == "recreate" and recreates):
        return True

    owner_api.post(
        f"/issues/{number}/comments",
        {"body": (
            f"@dependabot {command}\n\n"
            f"{marker(command)}\n"
            "Owner-authenticated native refresh against accepted main. Recreate is permitted "
            "only after the configured rebase lease expires without a new signed Dependabot head. "
            "Any replacement requires fresh canonical provenance and exact-head CI, extended, "
            "security and docs gates. No privileged bot ref write or gate bypass."
        )},
    )
    return True


def request_exact_head_qualification_dispatches(
    api: GitHubApi,
    assessment: Assessment,
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    eligible = (
        assessment.pull.get("state") == "open"
        and assessment.provenance["eligible"]
        and assessment.metadata["eligible"]
        and assessment.semantic["eligible"]
    )
    if not eligible:
        return []

    head = assessment.pull.get("head") or {}
    head_branch = str(head.get("ref") or "")
    head_sha = str(head.get("sha") or "")
    if not head_branch or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        raise GovernanceError("eligible pull request has no exact head branch/SHA")

    ref_payload = api.get(f"/git/ref/heads/{urllib.parse.quote(head_branch, safe='')}")
    live_head = ((ref_payload or {}).get("object") or {}).get("sha")
    if live_head != head_sha:
        raise GovernanceError("pull-request head moved before exact-head qualification dispatch")

    query = urllib.parse.urlencode({"head_sha": head_sha})
    runs = api.paginate(f"/actions/runs?{query}", "workflow_runs")
    outcomes: list[dict[str, Any]] = []

    for requirement in config["requiredWorkflows"]:
        trusted_dispatches = [
            run
            for run in runs
            if trusted_dispatch_identity_matches(run, assessment.pull, requirement, config)
        ]
        trusted_dispatches.sort(
            key=lambda run: str(run.get("updated_at") or run.get("created_at") or ""),
            reverse=True,
        )
        if trusted_dispatches:
            existing = trusted_dispatches[0]
            state = str(existing.get("status") or "unknown")
            if state == "completed":
                state = str(existing.get("conclusion") or "unknown")
            outcomes.append(
                {
                    "workflow": requirement["workflow"],
                    "file": requirement["file"],
                    "state": f"existing-{state}",
                    "runId": existing.get("id"),
                }
            )
            continue

        pull_runs = [
            run for run in runs if workflow_identity_matches(run, assessment.pull, requirement)
        ]
        pull_runs.sort(
            key=lambda run: str(run.get("updated_at") or run.get("created_at") or ""),
            reverse=True,
        )
        pull_run = pull_runs[0] if pull_runs else None
        should_dispatch = pull_run is None or (
            pull_run.get("status") == "completed"
            and pull_run.get("conclusion") == "action_required"
        )
        if not should_dispatch:
            outcomes.append(
                {
                    "workflow": requirement["workflow"],
                    "file": requirement["file"],
                    "state": "not-needed",
                    "runId": pull_run.get("id") if pull_run else None,
                }
            )
            continue

        api.post(
            f"/actions/workflows/{urllib.parse.quote(requirement['file'], safe='')}/dispatches",
            {"ref": head_branch},
        )
        outcomes.append(
            {
                "workflow": requirement["workflow"],
                "file": requirement["file"],
                "state": "requested",
                "runId": None,
            }
        )
    return outcomes


def wait_for_exact_head_qualification_dispatches(
    api: GitHubApi,
    assessment: Assessment,
    config: dict[str, Any],
    dispatch_outcomes: list[dict[str, Any]],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    poll_attempts: int = QUALIFICATION_POLL_ATTEMPTS,
    poll_interval_seconds: float = QUALIFICATION_POLL_INTERVAL_SECONDS,
) -> Assessment:
    if not any(
        str(item.get("state") or "") in _QUALIFICATION_WAIT_STATES
        for item in dispatch_outcomes
    ):
        return assessment
    if poll_attempts < 1:
        raise GovernanceError("qualification poll_attempts must be positive")
    if poll_interval_seconds < 0:
        raise GovernanceError("qualification poll_interval_seconds must be non-negative")

    number = parse_positive_integer(assessment.pull.get("number"), "pull request number")
    original_head = str((assessment.pull.get("head") or {}).get("sha") or "")
    original_base = assessment.base_sha
    current = assessment

    for attempt in range(poll_attempts):
        current_head = str((current.pull.get("head") or {}).get("sha") or "")
        if (
            current.pull.get("state") != "open"
            or current_head != original_head
            or current.base_sha != original_base
        ):
            return assessment
        if not (
            current.provenance.get("eligible") is True
            and current.metadata.get("eligible") is True
            and current.semantic.get("eligible") is True
        ):
            return current
        qualification = current.qualification or {}
        if qualification.get("allSuccess") is True:
            return current
        if qualification.get("anyFailed") is True and not any(
            item.get("state") == "requested" for item in dispatch_outcomes
        ):
            return current
        if attempt + 1 >= poll_attempts:
            break
        sleep_fn(poll_interval_seconds)
        current = assess_pull(api, number, config, include_qualification=True)
    return current


def trusted_main_dispatch_identity_matches(
    run: dict[str, Any],
    merge_sha: str,
    requirement: dict[str, Any],
    config: dict[str, Any],
) -> bool:
    actor = run.get("actor") or {}
    triggering_actor = run.get("triggering_actor") or {}
    return (
        run.get("name") == requirement["workflow"]
        and run.get("path") == f".github/workflows/{requirement['file']}"
        and run.get("event") == "workflow_dispatch"
        and run.get("head_sha") == merge_sha
        and run.get("head_branch") == config["baseBranch"]
        and actor.get("login") == config["trustedWorkflowDispatchActorLogin"]
        and actor.get("id") == config["trustedWorkflowDispatchActorUserId"]
        and triggering_actor.get("login") == config["trustedWorkflowDispatchActorLogin"]
        and triggering_actor.get("id") == config["trustedWorkflowDispatchActorUserId"]
    )


def dispatch_and_wait_for_main_requalification(
    api: GitHubApi,
    merge_sha: str,
    config: dict[str, Any],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    poll_attempts: int = POST_MERGE_POLL_ATTEMPTS,
    poll_interval_seconds: float = POST_MERGE_POLL_INTERVAL_SECONDS,
) -> list[dict[str, Any]]:
    if not re.fullmatch(r"[0-9a-f]{40}", merge_sha):
        raise GovernanceError("merge result did not provide a canonical main commit SHA")
    if get_current_base_sha(api, config["baseBranch"]) != merge_sha:
        raise GovernanceError("main moved before exact post-merge requalification dispatch")

    outcomes: list[dict[str, Any]] = []
    for requirement in config["requiredWorkflows"]:
        try:
            api.post(
                f"/actions/workflows/{urllib.parse.quote(requirement['file'], safe='')}/dispatches",
                {"ref": config["baseBranch"]},
            )
            outcomes.append(
                {
                    "workflow": requirement["workflow"],
                    "file": requirement["file"],
                    "gate": requirement["gate"],
                    "state": "requested",
                    "runId": None,
                }
            )
        except GovernanceError as exc:
            outcomes.append(
                {
                    "workflow": requirement["workflow"],
                    "file": requirement["file"],
                    "gate": requirement["gate"],
                    "state": "dispatch-failed",
                    "runId": None,
                    "error": str(exc),
                }
            )
    if any(item["state"] == "dispatch-failed" for item in outcomes):
        return outcomes

    for _attempt in range(poll_attempts):
        query = urllib.parse.urlencode({"head_sha": merge_sha})
        runs = api.paginate(f"/actions/runs?{query}", "workflow_runs")
        settled: list[dict[str, Any]] = []
        all_success = True
        terminal_failure = False

        for requirement in config["requiredWorkflows"]:
            matches = [
                run
                for run in runs
                if trusted_main_dispatch_identity_matches(run, merge_sha, requirement, config)
            ]
            matches.sort(
                key=lambda run: str(run.get("updated_at") or run.get("created_at") or ""),
                reverse=True,
            )
            if not matches:
                all_success = False
                settled.append(
                    {
                        "workflow": requirement["workflow"],
                        "file": requirement["file"],
                        "gate": requirement["gate"],
                        "state": "waiting-for-run",
                        "runId": None,
                    }
                )
                continue

            run = matches[0]
            run_id = parse_positive_integer(run.get("id"), "post-merge workflow run id")
            status = str(run.get("status") or "")
            conclusion = str(run.get("conclusion") or "")
            if status != "completed":
                all_success = False
                settled.append(
                    {
                        "workflow": requirement["workflow"],
                        "file": requirement["file"],
                        "gate": requirement["gate"],
                        "state": status or "pending",
                        "runId": run_id,
                    }
                )
                continue
            if conclusion != "success":
                all_success = False
                terminal_failure = True
                settled.append(
                    {
                        "workflow": requirement["workflow"],
                        "file": requirement["file"],
                        "gate": requirement["gate"],
                        "state": f"workflow-{conclusion or 'unknown'}",
                        "runId": run_id,
                    }
                )
                continue

            jobs = api.paginate(f"/actions/runs/{run_id}/jobs", "jobs")
            gates = [job for job in jobs if job.get("name") == requirement["gate"]]
            if len(gates) != 1:
                all_success = False
                terminal_failure = True
                state = "gate-missing" if not gates else "gate-ambiguous"
            else:
                gate = gates[0]
                gate_status = str(gate.get("status") or "")
                gate_conclusion = str(gate.get("conclusion") or "")
                if gate_status != "completed":
                    all_success = False
                    state = gate_status or "gate-pending"
                elif gate_conclusion != "success":
                    all_success = False
                    terminal_failure = True
                    state = f"gate-{gate_conclusion or 'unknown'}"
                else:
                    state = "success"
            settled.append(
                {
                    "workflow": requirement["workflow"],
                    "file": requirement["file"],
                    "gate": requirement["gate"],
                    "state": state,
                    "runId": run_id,
                }
            )

        if all_success:
            return settled
        if terminal_failure:
            return settled
        outcomes = settled
        if poll_interval_seconds < 0:
            raise GovernanceError("post-merge poll interval must be non-negative")
        sleep_fn(poll_interval_seconds)

    return [
        {**item, "state": f"timeout-{item['state']}" if item["state"] != "success" else "success"}
        for item in outcomes
    ]


def maybe_merge(
    api: GitHubApi,
    owner_api: GitHubApi | None,
    assessment: Assessment,
    config: dict[str, Any],
    allow_merge: bool,
) -> tuple[bool, Assessment, list[dict[str, Any]]]:
    eligible = (
        assessment.provenance["eligible"]
        and assessment.metadata["eligible"]
        and assessment.semantic["eligible"]
    )
    if not eligible or not (assessment.qualification or {}).get("allSuccess") or not allow_merge:
        return False, assessment, []

    ensure_owner_review_and_approval(owner_api, assessment, config)
    refreshed = assess_pull(api, assessment.pull["number"], config, include_qualification=True)
    still_eligible = (
        refreshed.pull.get("state") == "open"
        and (refreshed.pull.get("head") or {}).get("sha")
        == (assessment.pull.get("head") or {}).get("sha")
        and refreshed.base_sha == assessment.base_sha
        and refreshed.provenance["eligible"]
        and refreshed.metadata["eligible"]
        and refreshed.semantic["eligible"]
        and bool((refreshed.qualification or {}).get("allSuccess"))
    )
    if not still_eligible:
        return False, refreshed, []

    verify_owner_identity(owner_api, config)
    assert owner_api is not None
    refreshed_head = str((refreshed.pull.get("head") or {}).get("sha") or "")
    if not has_exact_owner_approval(
        owner_api, int(refreshed.pull["number"]), refreshed_head, config
    ):
        raise GovernanceError("exact-head owner approval disappeared before merge")

    result = api.put(
        f"/pulls/{refreshed.pull['number']}/merge",
        {
            "merge_method": config["mergeMethod"],
            "sha": refreshed_head,
            "commit_title": refreshed.pull.get("title") or "Qualified dependency update",
            "commit_message": (
                "Qualified and merged by dependency governance after canonical provenance, "
                "semantic-scope, exact-base, CI, extended, security, and documentation gates."
            ),
        },
    )
    merged = bool(result and result.get("merged") is True)
    if not merged:
        raise GovernanceError(f"GitHub rejected exact-head merge: {result}")
    merge_sha = str((result or {}).get("sha") or "")
    requalification = dispatch_and_wait_for_main_requalification(api, merge_sha, config)
    return True, refreshed, requalification


def process_pull(
    api: GitHubApi,
    owner_api: GitHubApi | None,
    number: int,
    config: dict[str, Any],
    allow_merge: bool,
) -> dict[str, Any]:
    assessment = assess_pull(api, number, config, include_qualification=True)
    user = assessment.pull.get("user") or {}
    if user.get("login") != config["botLogin"] or user.get("id") != config["botUserId"]:
        return {"skipped": True, "reason": "not canonical Dependabot", "merged": False}

    request_dependabot_refresh(owner_api, assessment, config)
    qualification_dispatches = request_exact_head_qualification_dispatches(
        api, assessment, config
    )
    if qualification_dispatches:
        assessment = assess_pull(api, number, config, include_qualification=True)
        if allow_merge:
            assessment = wait_for_exact_head_qualification_dispatches(
                api, assessment, config, qualification_dispatches
            )

    merged, final_assessment, requalification = maybe_merge(
        api, owner_api, assessment, config, allow_merge
    )
    body = render_comment(
        final_assessment, config, merged=merged, dispatches=requalification
    )
    upsert_comment(api, number, config["statusCommentMarker"], body)

    failed = [
        item
        for item in requalification
        if item.get("state") != "success"
    ]
    if merged and failed:
        detail = "; ".join(
            f"{item['workflow']}: {item.get('state')} {item.get('error', '')}".strip()
            for item in failed
        )
        raise GovernanceError(
            f"merge succeeded but exact-main requalification failed for {len(failed)} workflow(s): {detail}"
        )
    return {"skipped": False, "merged": merged, "assessment": final_assessment}

def reconcile_independently(
    pulls: list[dict[str, Any]],
    processor: Callable[[dict[str, Any]], Any],
) -> tuple[list[tuple[int, Any]], list[tuple[int, str]]]:
    results: list[tuple[int, Any]] = []
    failures: list[tuple[int, str]] = []
    for pull in pulls:
        number = pull.get("number")
        try:
            results.append((number, processor(pull)))
        except Exception as exc:
            failures.append((number, str(exc)))
    return results, failures


def event_pull_number(event: dict[str, Any], event_name: str) -> int | None:
    if event_name in {"pull_request_target", "pull_request"}:
        number = (event.get("pull_request") or {}).get("number")
        return number if isinstance(number, int) else None
    if event_name == "workflow_dispatch":
        raw = (event.get("inputs") or {}).get("pr-number")
        return None if raw in {None, ""} else parse_positive_integer(
            raw, "workflow_dispatch pr-number"
        )
    if event_name == "workflow_run":
        associations = (event.get("workflow_run") or {}).get("pull_requests") or []
        if associations and isinstance(associations[0].get("number"), int):
            return associations[0]["number"]
    return None


def resolve_workflow_run_pull(api: GitHubApi, event: dict[str, Any]) -> int | None:
    direct = event_pull_number(event, "workflow_run")
    if direct:
        return direct
    branch = (event.get("workflow_run") or {}).get("head_branch")
    if not branch:
        return None
    query = urllib.parse.urlencode({"state": "open", "head": f"{api.owner}:{branch}"})
    pulls = api.paginate(f"/pulls?{query}")
    return pulls[0]["number"] if len(pulls) == 1 else None


def _read_event() -> dict[str, Any]:
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path:
        raise GovernanceError("GITHUB_EVENT_PATH is required")
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GovernanceError(f"unable to read GitHub event payload: {exc}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--validate-config", action="store_true")
    args = parser.parse_args(argv)
    config = load_config()
    if args.validate_config:
        print("dependency-governance config: valid")
        return 0

    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not event_name:
        raise GovernanceError("GITHUB_EVENT_NAME is required")
    event = _read_event()
    api = GitHubApi(token, repository, config["maxPaginationPages"])
    owner_token = os.environ.get("DEPENDABOT_OWNER_TOKEN", "").strip()
    owner_api = (
        GitHubApi(owner_token, repository, config["maxPaginationPages"])
        if owner_token
        else None
    )
    allow_merge = os.environ.get("ALLOW_MERGE") == "true"

    if event_name in {"schedule", "push"}:
        owner_readiness = verify_scheduled_owner_readiness(event_name, owner_api, config)
        pulls = api.paginate("/pulls?state=open")
        dependabot_pulls = [
            pull
            for pull in pulls
            if (pull.get("user") or {}).get("login") == config["botLogin"]
            and (pull.get("user") or {}).get("id") == config["botUserId"]
        ]
        results, failures = reconcile_independently(
            dependabot_pulls,
            lambda pull: process_pull(
                api, owner_api, pull["number"], config, allow_merge
            ),
        )
        print(json.dumps({"reconciled": len(results), "failed": failures, "ownerReadiness": owner_readiness}, indent=2))
        if failures:
            raise GovernanceError(
                f"scheduled dependency governance failed for {len(failures)} PR(s)"
            )
        return 0

    number = event_pull_number(event, event_name)
    if number is None and event_name == "workflow_run":
        number = resolve_workflow_run_pull(api, event)
    if number is None:
        print(f"No pull request resolved for {event_name}; nothing to do.")
        return 0

    result = process_pull(api, owner_api, number, config, allow_merge)
    print(
        json.dumps(
            {
                "pr": number,
                "skipped": result.get("skipped", False),
                "merged": result.get("merged", False),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PolicyBlock as exc:
        print(f"policy block: {exc}")
        raise SystemExit(0) from None
    except GovernanceError as exc:
        print(f"governance error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
