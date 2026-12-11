# M2 spikes

Scripts that answered an M2 question in [DESIGN §13.3](../../docs/DESIGN.md#133-m2-results-2026-12-11). Kept so the result can be reproduced; they are not harness code.

| File | What it does | Model calls |
|---|---|---|
| `claude_env_check.py` | Runs the image's real `claude -p` through the `command` runner with a fake OAuth token behind a deny-all proxy, and lists the `init` skills, plugins and agents. Given a real run's `trials.jsonl`, prints what that run had beyond this one: what came from the account rather than the CLI. | — |

```bash
python3 spikes/m2/claude_env_check.py results/<real-run>/trials.jsonl
```
