# openclaw-model-failover

Priority-based OpenClaw default-model failover with proactive health probes, explicit AUTO/PINNED control, and production-safe switching.

## Highlights

- **Explicit AUTO / PINNED modes**: continuous automation and temporary human override share one state model; unhealthy pinned models warn first and can auto-unlock.
- **Natural-language operator control**: the optional skill maps requests such as "pin provider B" or "return to AUTO" to safe `--pin` / `--unpin` script actions.
- **Proactive direct HTTP probes**: checks provider endpoints directly instead of waiting for runtime request failures, and inspects both HTTP status and response-body errors.
- **Deterministic priority failover**: lower `priority` numbers always win when multiple models are available, making behavior predictable under automation.
- **Probe-cost control**: recent successful OpenClaw sessions and stable available models can skip routine probes, reducing health-check token usage without disabling freshness checks.
- **Stale-target protection**: a stale switch target is force-probed before it can become the new default, preventing moves onto outdated health state.
- **Model-independent notifications**: alerts are sent through a separately configured messaging channel, so model-provider outages do not block failover notifications.
- **Noise-controlled alerts**: all-down alerts are edge-triggered, and repeated fatal/pinned warnings are cooled down.
- **Operational safety**: supports dry-run mode, config backups, write-back verification, changelog entries, state/config reconciliation, and pytest coverage.

## Why this exists

OpenClaw already supports model configuration and runtime behavior, but some operators need an out-of-band controller that keeps the global default model aligned with real upstream availability.

This project is not a gateway, proxy, or request retry layer. It runs as a small controller, typically from cron, and updates OpenClaw's default model according to explicit health and priority rules.

## How it differs from runtime-failure-driven failover

Many failover tools react after a request fails with rate-limit, quota, cooldown, timeout, or server errors. This project makes the switching decision before the next user request whenever possible:

- health detection is separated from switching decisions
- provider responses are inspected directly through HTTP status and response body errors
- switch targets must be fresh enough to avoid moving onto stale state
- AUTO mode and operator-controlled PINNED mode share the same state model

## Behavior summary

Model health uses a small finite-state machine:

| Observation | Result |
|-------------|--------|
| Initial state | `unavailable` |
| 1-2 successful observations | `standby` |
| 3+ successful observations | `available` |
| First failed probe | keep current status, set `failCount = 1` |
| 2 consecutive failed probes | `unavailable` |

Only `available` models are eligible switch targets.

AUTO mode:

- switches up to a higher-priority available model
- switches away when the current model is not available and another available model exists
- force-probes stale switch targets before switching, only when that target is actually being evaluated for a switch
- keeps the current model if no fresh available candidate exists

PINNED mode:

- `--pin <model_id>` locks the default model to the selected available model
- `--unpin` returns to AUTO and immediately re-evaluates the best available model
- repeated pinned-model failures warn first, then auto-unlock back to AUTO

Probe skipping:

- an available model with recent successful session activity can skip probing for that run
- a stable available model can skip routine probing for 30 minutes
- stale switch targets still require a fresh probe before switching
- lower-priority candidates are not force-probed while the current model remains available

## Repository layout

```text
openclaw-model-failover/
|-- model_failover.py
|-- model_failover_core.py
|-- models.example.json
|-- notification.example.json
|-- pyproject.toml
|-- pytest.ini
|-- requirements-dev.txt
|-- docs/
|   `-- test-scenarios.md
|-- skills/
|   `-- model-switch/
|       `-- SKILL.example.md
`-- tests/
    |-- test_model_failover.py
    |-- test_model_failover_core.py
    `-- test_properties.py
```

## Configuration

Create runtime config files from the examples:

```bash
cp models.example.json models.json
cp notification.example.json notification.json
```

`models.json` defines the candidate models:

```json
{
  "models": [
    {
      "id": "example/provider-a-model",
      "priority": 1,
      "provider": "provider-a"
    },
    {
      "id": "example/provider-b-model",
      "priority": 2,
      "provider": "provider-b"
    }
  ]
}
```

Each `provider` must match an entry in your OpenClaw config under `models.providers`.

Useful environment variables:

| Variable | Default |
|----------|---------|
| `OPENCLAW_CONFIG_PATH` | `~/.openclaw/openclaw.json` |
| `OPENCLAW_AGENTS_DIR` | `~/.openclaw/agents` |
| `MODEL_FAILOVER_CHANGELOG_PATH` | `./model-failover-changelog.md` |

## Running

```bash
python3 model_failover.py
python3 model_failover.py --dry-run
python3 model_failover.py --pin example/provider-b-model
python3 model_failover.py --unpin
```

Cron example:

```bash
*/6 * * * * flock -xn /tmp/model-failover.lock -c "cd /path/to/openclaw-model-failover && python3 model_failover.py >> model-failover.log 2>&1"
```

Use `--dry-run` before enabling automated writes in a production environment.

## Notifications

Notifications are optional and configured through `notification.json`.

Supported channels in the current script:

- `feishu`
- `openclaw-weixin`

If notifications are not needed, keep the example target empty or adapt `_notify_once()` for your own environment.

## Testing

Install test dependencies:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
```

Run tests:

```bash
.venv/bin/python -B -m pytest -q
```

If the environment is read-only, place the pytest cache under `/tmp`:

```bash
.venv/bin/python -B -m pytest -q -o cache_dir=/tmp/pytest-cache-openclaw-model-failover
```

The public behavior matrix is documented in `docs/test-scenarios.md`.

Property tests are included in the normal pytest suite and use Hypothesis to exercise state-machine and normalization invariants with generated inputs.

Mutation testing is configured with `mutmut` and is intentionally run separately because it is slower than the normal suite. The configured mutation target is `model_failover_core.py`, which contains the pure decision/state helpers; this keeps mutation feedback focused and avoids noisy mutations in shell, network, notification, and file-I/O code.

```bash
.venv/bin/mutmut run
.venv/bin/mutmut results
```

## Release scope

The public release intentionally excludes private runtime files:

- `models.json`
- `notification.json`
- `model-failover-state.json`
- `model-failover.log`
- backups, virtualenvs, and caches

Use the example files as templates and keep deployment-specific values outside version control.
