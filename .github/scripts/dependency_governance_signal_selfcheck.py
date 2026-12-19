"""Verify a notification-only PR signal and the trusted reconciliation boundary."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SIGNAL_PATH = ".github/workflows/dependency-governance-signal.yml"
CHECK_PATH = ".github/scripts/dependency_governance_signal_selfcheck.py"
EVENTS = ["opened", "reopened", "synchronize", "ready_for_review", "labeled", "unlabeled"]
COMMAND = "run: echo 'Pull-request state changed; trusted governance must independently revalidate the live proposal.'"


def signal_errors(source: str) -> list[str]:
    errors = []
    if not re.search(r"^name: dependency-governance-signal$", source, re.M):
        errors.append("unexpected signal identity")
    match = re.search(r"^on:\n  pull_request:\n    types: \[([^\]]+)\]$", source, re.M)
    events = [value.strip() for value in match.group(1).split(",")] if match else []
    if events != EVENTS:
        errors.append("PR lifecycle coverage changed")
    if not re.search(r"^permissions: \{\}$", source, re.M) or len(
        re.findall(r"^\s*permissions:", source, re.M)
    ) != 1:
        errors.append("signal must have zero token permissions")
    if re.search(
        r"^\s*(?:-\s*)?(?:uses|env|shell|container|services|environment|defaults|paths|paths-ignore):",
        source, re.M,
    ):
        errors.append("signal must not acquire credentials, code or dependencies")
    if re.search(r"\b(?:secrets|github\.token)\b", source):
        errors.append("signal references credentials")
    commands = [line.strip() for line in source.splitlines() if re.match(r"\s*run:", line)]
    if commands != [COMMAND]:
        errors.append("signal command must be constant")
    if not re.search(r"^    timeout-minutes: 2$", source, re.M):
        errors.append("signal must be bounded")
    return errors


class SignalBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.signal = (ROOT / SIGNAL_PATH).read_text(encoding="utf-8")
        cls.worker = (ROOT / ".github/workflows/dependency-governance.yml").read_text(encoding="utf-8")
        cls.config = json.loads((ROOT / ".github/dependency-governance.json").read_text(encoding="utf-8"))

    def test_signal_preserves_six_events_without_credentials_or_checkout(self) -> None:
        self.assertEqual(signal_errors(self.signal), [])

    def test_signal_rejects_privilege_execution_filter_and_event_mutations(self) -> None:
        changes = [
            ("permissions: {}", "permissions: write-all"),
            ("    steps:", "    permissions:\n      contents: write\n    steps:"),
            ("    steps:", "    steps:\n      - uses: actions/checkout@v7"),
            ("labeled, unlabeled", "labeled"),
            ("  pull_request:", "  pull_request:\n    paths: [package.json]"),
            ("        run: echo", "        env:\n          TOKEN: secrets.OWNER_TOKEN\n        run: echo"),
            ("run: echo 'Pull-request", "run: bash -c 'Pull-request"),
            ("    timeout-minutes: 2", "    timeout-minutes: 60"),
        ]
        for original, replacement in changes:
            with self.subTest(replacement=replacement):
                changed = self.signal.replace(original, replacement)
                self.assertNotEqual(changed, self.signal)
                self.assertTrue(signal_errors(changed))

    def test_worker_consumes_notifications_without_blocked_event_or_recursion(self) -> None:
        self.assertNotRegex(self.worker, r"(?m)^\s*pull_request_target:")
        match = re.search(r"^    workflows: \[([^\]]+)\]$", self.worker, re.M)
        self.assertIsNotNone(match)
        workflows = [value.strip() for value in match.group(1).split(",")]
        self.assertEqual(workflows, ["ci", "extended", "security", "docs", "dependency-governance-signal"])
        self.assertNotIn("dependency-governance", workflows)
        self.assertRegex(self.worker, r"workflow_run:\n    workflows: \[[^\]]+\]\n    types: \[completed\]")
        for event in ["schedule", "workflow_dispatch", "push"]:
            self.assertRegex(self.worker, rf"(?m)^  {event}:\s*$")
        self.assertIn("push:\n    branches: [main]", self.worker)

    def test_signal_is_not_qualification_or_permission_to_use_untrusted_code(self) -> None:
        self.assertEqual(
            [item["workflow"] for item in self.config["requiredWorkflows"]],
            ["ci", "extended", "security", "docs"],
        )
        self.assertTrue(self.config["ownerApprovalRequired"])
        self.assertIn("ref: ${{ github.event.repository.default_branch }}", self.worker)
        self.assertIn("persist-credentials: false", self.worker)
        self.assertNotRegex(
            self.worker,
            r"ref:\s*\$\{\{\s*github\.event\.(?:pull_request\.head|workflow_run\.head_sha)",
        )

    def test_bridge_source_and_selfcheck_require_manual_review(self) -> None:
        for path in [SIGNAL_PATH, CHECK_PATH]:
            self.assertIn(path, self.config["manualReviewPaths"])
            self.assertIn("      - '" + path + "'", self.worker)
        self.assertIn("run: python " + CHECK_PATH, self.worker)

    def test_privileged_worker_retains_the_exact_trusted_main_guard(self) -> None:
        guard = self.worker.split("\n  govern:\n", 1)[1].split("    runs-on:", 1)[0].rstrip()
        self.assertEqual(guard, "\n".join([
            "    name: govern-dependabot",
            "    if: >-",
            "      github.event_name != 'pull_request' &&",
            "      github.ref == 'refs/heads/main' &&",
            "      github.event.repository.default_branch == 'main'",
        ]))


if __name__ == "__main__":
    unittest.main()
