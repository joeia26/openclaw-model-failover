# Contributing to openclaw-model-failover

## Reporting Issues

- Search existing issues before opening a new one.
- Include your OpenClaw version, Python version, operating system, config shape, and a minimal reproduction when reporting a bug.
- Do not include provider API keys, private notification targets, or personal account IDs.

## Code Changes

1. Fork the repository and create a focused branch from `main`.
2. Keep behavior changes small and deterministic.
3. Add or update pytest coverage for state transitions and switching behavior.
4. Update `docs/test-scenarios.md` when public behavior changes.
5. Run the test suite before opening a pull request.

## Development

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
.venv/bin/python -B -m pytest -q
```

## Project Boundaries

This project is an out-of-band OpenClaw default-model controller. It is not a gateway, proxy, or request retry layer.

Preferred contributions:

- tighter state-machine tests
- safer config write and verification behavior
- clearer docs and examples
- additional notification integrations
- portability improvements for non-default OpenClaw paths

Avoid contributions that turn the project into a runtime proxy or hide selection behind opaque dynamic routing. Deterministic priority behavior is a core design constraint.
