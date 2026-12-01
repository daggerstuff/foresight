---
sidebar_label: Markdown Mirror
title: Guide - Markdown Mirror
---

# Markdown Mirror

The Markdown mirror is a deterministic, human-readable projection of the
derived memory layer — static and dynamic profile, observations, standing
questions, context blocks, and approved skills — written as a tree of
Markdown files. It is a **view, never a source of truth**: the store remains
authoritative, and the mirror can be regenerated at any time.

## Generate the mirror

```bash
# From the Python CLI
foresight memory export ./foresight-memory --markdown

# Or the dedicated group
foresight mirror sync ./foresight-memory
```

Pages are laid out under scope lanes:

```
foresight-memory/
├── README.md                  # page index + source digest
├── .foresight-mirror.json     # managed-block baselines (do not edit)
└── tenant-<t>/user-<u>/project-<p>/agent-<a>/
    ├── profile/static.md            # trait/fact, long-term memories
    ├── profile/dynamic.md           # session/arc memories
    ├── profile/derived/
    │   ├── observations.md
    │   └── standing-questions.md
    ├── blocks/<label>.md            # context blocks
    ├── skills/<name>.md             # approved SKILL.md packages
    └── index.md                     # per-folder listings
```

## Managed blocks

Each generated page wraps its content in markers:

```markdown
<!-- foresight:managed:start -->
...generated content...
<!-- foresight:managed:end -->
```

- Text **outside** the markers is yours — it survives regeneration untouched.
- Edits **inside** the markers are never silently overwritten. On the next
  sync the page is left alone and each edit is reported as a proposal.

Memories marked sensitive or encrypted render as redacted stubs
(`_[redacted: this memory is marked sensitive]_`), and unreviewed inferred
memories are excluded until approved.

## Review edits as proposals

```bash
# Diff managed blocks against the last rendered baseline
foresight mirror proposals ./foresight-memory

# File each edit into the review queue as a pending proposal memory
foresight mirror submit ./foresight-memory            # apply
foresight mirror submit ./foresight-memory --dry-run  # preview
```

Submitted proposals land as `category='mirror_proposal'` memories with
`review_status='pending'` and `inferred=1`, so they stay out of retrieval
until a human approves the change through the normal curation flow. Applying
the approved change to the store and re-running `mirror sync` converges the
page.

There is no file watcher — regeneration is always explicit.

## Python API

```python
from foresight.markdown_mirror import render_mirror, write_mirror
from foresight.reflect import UserScope

scope = UserScope(user_id="vivi", tenant_id="default")
pages = render_mirror(scope)            # pure render, no writes
result = write_mirror(scope, "./foresight-memory")
```

`write_mirror` returns `written`, `unchanged`, `removed`, `conflicted`, and
`proposals` lists plus a `source_digest` for the rendered tree.

## Related

- [Standing Questions](./standing-questions) — pinned mental models
- [Managing Blocks](./managing-blocks) — context blocks shown on mirror pages
- [CLI Reference](../api/cli-reference) — command-line surface
