# Test Scenarios

This document defines the public behavior matrix for `openclaw-model-failover`.

The automated pytest suite covers these scenarios with temporary runtime files and monkeypatched side effects. The scenarios intentionally use neutral model IDs and do not depend on a private OpenClaw installation.

## Scenario Matrix

| ID | Scenario | Expected result |
|----|----------|-----------------|
| 01 | Normalize legacy state fields | State is migrated to the current per-model structure |
| 02 | First failed probe after availability | `status` and `successCount` are preserved, `failCount` becomes 1 |
| 03 | Current model is not available | AUTO switches to the best available model |
| 04 | All models unavailable on cold start | No all-down alert is emitted before the system has ever seen availability |
| 05 | Duplicate model priority | Startup fails fast without entering probe or switching flow |
| 06 | PINNED failure counting | `pinnedFailCount` reuses the current run's health observation |
| 07 | Stable available model with recent probe | Routine probe is skipped within the reduced probe interval |
| 08 | Stale available switch target | Target is force-probed before switching |
| 09 | Current model is highest-priority available | AUTO keeps the current model |
| 10 | Two consecutive failed probes | Model degrades to `unavailable` and AUTO can switch away |
| 11 | Higher-priority model recovers | AUTO switches upward after it becomes available |
| 12 | Pin an available non-current model | Script switches to the target and enters PINNED mode |
| 13 | Pin an unavailable model | Script rejects the pin request |
| 14 | Pin the current available model | Script enters PINNED mode without switching |
| 15 | Pinned model repeatedly fails | Script auto-unlocks after the configured threshold and switches to the best available model |
| 16 | Unpin from PINNED mode | Script returns to AUTO and immediately re-evaluates switching |
| 17 | Unpin while already in AUTO | Script exits successfully without switching side effects |
| 18 | Valid `models.json` | Models load and sort by priority |
| 19 | Missing or malformed `models.json` | Script returns an error and records a fatal path where appropriate |
| 20 | Current model is available with a stale lower-priority candidate | AUTO keeps the current model without force-probing the lower-priority candidate |
| 21 | First and third successful probes | First success enters `standby`; third consecutive success enters `available` |
| 22 | Available model with recent successful session | Routine probe is skipped and the session observation counts as healthy |
| 23 | Stale switch target fails forced probe | Candidate is excluded from the current decision even if persisted status remains `available` after one failure |
| 24 | `ALL_DOWN` outage recovers and fails again | Alert is emitted once per transition from any available model to zero available models |
| 25 | State/config current default mismatch | Startup reconciliation treats OpenClaw config as source of truth |
| 26 | State normalization drops and adds models | Removed configured models are dropped; newly configured models are initialized as `unavailable`; `lastCheckAt` maps to `lastProbeAt` |
| 27 | PINNED warning threshold and stable skip | `pinnedFailCount == 2` warns subject to cooldown; `stable_skip` leaves the counter unchanged |
| 28 | Pinned model health recovers | `session_success` and `probe_success` reset `pinnedFailCount` |
| 29 | Provider probe response classification | HTTP failures, JSON API errors, `type == "error"`, non-JSON bodies, and curl errors are failures |
| 30 | Provider endpoint and auth selection | `anthropic-messages` probes `/v1/messages` with `x-api-key`; other/default probes `/v1/chat/completions` with bearer auth |

## Validation Boundaries

- Provider HTTP probes are isolated in tests to avoid real network calls.
- OpenClaw config writes are redirected to temporary files.
- Notifications are monkeypatched so tests verify control flow without sending messages.
- Runtime state, logs, and changelog files are created under temporary directories.

## Manual Checks Before Release

- Run the full pytest suite.
- Verify `README.md` matches the implemented state thresholds.
- Verify examples contain no real provider credentials, account IDs, or notification targets.
- Verify runtime state, logs, backups, and virtualenv files are not included in the release tree.
