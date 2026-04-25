# Changelog

All notable project changes will be documented in this file.

This file is for release notes. Runtime switch records are written to `model-failover-changelog.md` by default and are ignored by git.

## [0.1.0] - 2026-04-25

### Added

- Priority-based OpenClaw default-model failover controller.
- Direct HTTP provider probing with status-code and response-body error inspection.
- Per-model finite-state health tracking with `standby`, `available`, and `unavailable` states.
- AUTO mode for deterministic upswitch and failover behavior.
- PINNED mode for operator-controlled model locking.
- Stale-target freshness checks before switching.
- Recent-session and stable-available probe skipping.
- Edge-triggered all-down alerts.
- Dry-run mode, config backups, write-back verification, and runtime changelog support.
- Public pytest suite covering the documented behavior matrix.
- Optional natural-language skill integration example.
