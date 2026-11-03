---
name: jev
description: Use the project's TypeSafe Jev CLI for structured choice, score, truth, model-routing, or code-diff judgments when an explicit probabilistic judgment is useful.
---

# Jev — structured judgments

The CLI accepts a JSON payload, a built-in preset, or an inline evaluation. Check `python3 -m studio.jev --help` for the installed interface. Current presets are `model-route` and `code-guard`; custom evaluations accept `choice`, `score`, and `noul`.

```bash
python3 -m studio.jev --preset model-route --task "Summarize task complexity" --json
python3 -m studio.jev --preset code-guard --diff-file /path/to/change.diff --json
python3 -m studio.jev --input payload.json --json
python3 -m studio.jev --eval --state "..." --question "..." --type noul --json
```

For structured payloads, follow the schema and validation in `tools/jev.py` and `studio/typesafe.py`. Keep each question focused on one decision, include the needed evidence in state, and write the state, question, and criteria in English. Treat returned confidence and classifications as model output to interpret, not as evidence, factual verification, or user authorization. If the service or credential is unavailable, report that result; do not claim a judgment was performed.
