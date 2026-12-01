---
sidebar_label: Standing Questions
title: Guide - Standing Questions
---

# Standing Questions

A **standing question** is a mental model pinned so its answer is re-checked
against new memories as they arrive, and injected into every session's static
lane under a `[Standing Questions]` heading.

Use standing questions for answers that should stay fresh — release
cadences, on-call rotations, "who owns X" — rather than one-off reflections.

## Pin a question

```python
from foresight.server import ManageMentalModelsParams, manage_mental_models

result = manage_mental_models(
    ManageMentalModelsParams(action="pin", question="when does the release train leave?")
)
print(result)
```

Over MCP the same call is `{"params": {"action": "pin", "question": "..."}}`,
and over REST it is `POST /mental-models` with the same body.

`pin` runs the normal reflect pipeline, stores the resulting mental model with
`pinned=1`, and records a `refresh_watermark`. Pinned models do not expire.

## List and filter

```python
manage_mental_models(ManageMentalModelsParams(action="list", pinned=True))
manage_mental_models(ManageMentalModelsParams(action="list", pinned=False))
```

## Unpin

```python
manage_mental_models(ManageMentalModelsParams(action="unpin", model_id="mm_..."))
```

Unpinning keeps the cached answer but removes it from the standing set and
from static-lane injection.

## How refresh works

After each captured session, `refresh_pinned_mental_models` looks for memories
created after each pinned model's `refresh_watermark` (at most 50 candidates).
When the cross-encoder reranker is enabled it gates the delta — only memories
relevant to the pinned question can update the answer; without it, the
highest-importance candidates are used. New citations are merged into the
model's `citations_json` and the watermark advances.

The refresh is best-effort: it runs inside session processing and never blocks
or fails capture.

## Where answers appear

Pinned question/answer pairs are rendered into the static injection lane at
session start, so agents see the current standing answers without calling
`reflect` themselves. They also appear on the mirror's
`profile/derived/standing-questions.md` page.

## Related

- [Markdown Mirror](./markdown-mirror) — the derived layer as files
- [Memory Architecture](../concepts/memory) — scopes and retention
