# Dependency security and compatibility

The committed npm lock is the executable dependency contract. Installation uses `npm ci --ignore-scripts`; CI does not silently regenerate the lock or execute dependency lifecycle scripts.

## Advisory evidence

The npm gate checks every reported severity, including informational, LOW, and MODERATE findings. Version-2 report metadata must contain explicit safe integer counters whose totals agree with the complete package-finding inventory. Missing metadata, unknown severities, error envelopes, and contradictory command outcomes fail closed.

The accepted exception configuration is empty. Historical HIGH-advisory exception logic remains regression-tested with its exact version, expiry, source-marker, and execution-surface restrictions; it cannot waive a lower-severity advisory. No new exception is introduced for this repair. A passing accepted graph therefore requires zero actual npm findings, not just zero HIGH/CRITICAL findings.

Trivy and CodeQL remain independent controls with their existing scopes. GitHub Dependency Review availability is separately reported: a repository-wide clean audit does not prove that GitHub's change-aware comparison service executed.

## Patched consumer qualification

Newman's direct version remains unchanged. Transitive overrides repair the CSV parser, IP classification, query serialization, semantic version parser, UUID generation, and JWT implementation. The jose override uses the maintained major rather than relying on an end-of-life patch line.

`npm run test:dependencies` executes real installed consumers on both qualified Node lanes. Coverage includes CSV BOM and numeric/quoted fields through Newman's actual options loader, duplicate prototype-header safety, parser error propagation, UUID consumers, query parsing, address classification, and signing/verification through Postman's actual JWT authorizer for its supported symmetric, RSA, RSA-PSS, and elliptic-curve algorithms.

The CSV package's new API exports a named parse function. `scripts/csv-compat.js` adapts it only for the exact installed `newman/lib/run/options.js` consumer, translating its legacy `relax` option to `relax_quotes`. It does not replace unrelated module exports, mutate caller options, drop parse errors, or reinstate the vulnerable parser. The existing preload installs both the original Faker compatibility adapter and this scoped CSV adapter.

## Preserved isolation and authority

The local node-forge replacement remains inert and fails closed for unsupported ASAP signing. It is not a patched upstream cryptography library and cannot verify signatures. Its unchanged vendor runtime declaration is now explicitly bound in the normalized lock and isolation guard; registry or nested node-forge implementations remain forbidden.

Existing Newman evidence-ledger, privacy redaction, local-fixture topology, data-driven checks, signed dependency provenance, owner approval, and protected-main execution controls remain required. The new compatibility adapter and regression surfaces are explicit manual-review paths for dependency governance.

A one-off read-only resolver produced the candidate lock under the exact repository toolchain. Its artifact identity was verified before committing the bytes. That temporary workflow is removed from the final source; ordinary qualification always installs and tests the committed graph.
