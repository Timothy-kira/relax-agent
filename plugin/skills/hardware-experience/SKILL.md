---
name: hardware-experience
description: Find reusable hardware compatibility experience before selecting accelerator hardware or diagnosing driver, ABI or architecture failures.
---

# Hardware Experience

At task start, planning, or a relevant error diagnosis, query the local topic index before re-reading every historic run:

```text
kaggle-cli topics search --json '{"topic":"hardware-adaptation","query":"<current problem>","environment":{},"hardware":[],"limit":3}'
```

The MCP equivalent is `kaggle_topic_skills` with action `search`. Read only the returned exact `id@revision` needed for this decision, with `topics read --json '{"reference":"<id>@<revision>"}'`. Retrieval is not execution or permission. Current user instructions and the frozen task requirements remain controlling.

Check actual architecture, driver requirements, framework ABI, tested operators and unsupported hardware. Matching declared versions is only a context match; inspect the stated conditions, counterexamples and version-bound evidence. Unknown or mismatching conditions require fresh verification. Keep task history in its existing RSI tree and evidence store.

After a terminal independent review, the run review hook writes one idempotent extraction request beside that run. Turn only useful, sanitized experience into a local `candidate`, with its exact reviewed run/source reference. An audit checks the evidence, privacy and applicability before search exposes it. Failed runs may support a scoped counterexample; one success is never a universal rule. Do not copy raw private logs, tokens or private absolute paths. See [topic experience](../../docs/topic-skills.md) for the schema and CLI.
