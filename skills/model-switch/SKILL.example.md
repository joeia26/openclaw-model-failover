# model-switch Skill

Use this optional skill to map natural-language operator requests to `model_failover.py` commands.

## Supported Intents

### Pin a model

Example user requests:

- Switch the default model to provider B.
- Pin the model to `example/provider-b-model`.
- Use the fallback model for now.

Command:

```bash
timeout 180 python3 ./model_failover.py --pin <model_id>
```

Maintain the alias-to-model mapping in your assistant or skill configuration.

Example:

```text
provider b -> example/provider-b-model
fallback -> example/provider-c-model
```

### Return to AUTO mode

Example user requests:

- Return to automatic mode.
- Unpin the current model.
- Resume automatic failover.

Command:

```bash
python3 ./model_failover.py --unpin
```

## Rules

- Call the script; do not edit OpenClaw config directly.
- Let the script handle notifications, backups, state, and write verification.
- Use a long enough timeout for `--pin`, because probing and notifications may take time.
- If the target model is unavailable, the script rejects the pin request and returns the reason.
