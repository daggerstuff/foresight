---
sidebar_label: CLI Reference
title: CLI Reference
---

# CLI Reference

Command-line interface for Foresight memory operations, context blocks, and
curation runs.

## Installation

```bash
# Run the installed CLI
uv run foresight --help

# Or use the compatibility wrapper
uv run python scripts/foresight-cli.py --help
```

## Global options

| Option                      | Description                                                    | Default |
| --------------------------- | -------------------------------------------------------------- | ------- |
| `--help`                    | Show help                                                      | -       |
| `--output`, `-o`            | Output mode: `human`, `agent`, or `json`                       | `human` |
| `--agent`, `-a`             | Force agent output mode (same as `--output agent`)             | `false` |
| `--json`, `-j`              | Emit the raw backend JSON envelope or a wrapped error envelope | `false` |
| `--user-id`, `-u`           | Override the active user ID                                    | auto    |
| `--verbose`, `-v`           | Verbose output                                                 | `false` |
| `--version`                 | Print the version and exit                                     | -       |
| `--install-completion`      | Install completion for the current shell                       | `false` |
| `--show-completion [SHELL]` | Print the completion script for the current shell and exit     | none    |

Global options come before the command: `foresight --json status`, not
`foresight status --json`.

## Memory commands

```bash
foresight store <content> [options]
foresight query <query> [options]
foresight list [options]
foresight get <memory_id>
foresight memory update <memory_id> [options]
foresight delete <memory_id>
foresight synthesize [options]
foresight reflect [options]
foresight analysis diff <memory_id> <version1> <version2>
foresight analysis rollback <memory_id> <version>
foresight memory export <output> [--markdown]
foresight status
```

`foresight memory export <dir> --markdown` (or `-m`) writes the derived-layer
Markdown mirror tree instead of a JSON/JSONL file. See
[Markdown Mirror](../guides/markdown-mirror).

## Markdown mirror commands

```bash
foresight mirror sync <directory> [--user-id <id>]
foresight mirror proposals <directory> [--user-id <id>]
foresight mirror submit <directory> [--dry-run] [--user-id <id>]
```

`sync` regenerates the mirror and reports managed-block edits as proposals;
`proposals` diffs the tree against the last rendered baseline without
writing; `submit` files each edit into the review queue as a pending
`mirror_proposal` memory.

## Context block commands

```bash
foresight blocks list
foresight blocks get <label>
foresight blocks update <label> <content>
foresight blocks reset <label>
foresight blocks clear <label>
```

Common labels include `guidance`, `pending_items`, `project_context`,
`session_patterns`, and `user_preferences`.

`foresight blocks list` only shows non-empty blocks. A cleared block can still
be read with `foresight blocks get <label>`, which returns an empty string until
the block is reset or updated again.

## Curation commands

```bash
foresight curate create --source-bank-id <bank> [options]
foresight curate get <run_id>
foresight curate list [options]
foresight curate cancel <run_id>
foresight curate archive <run_id>
```

### `foresight curate create` options

| Option                    | Description                                            | Default             |
| ------------------------- | ------------------------------------------------------ | ------------------- |
| `--source-bank-id`        | Source bank to curate                                  | `default`           |
| `--output-bank-id`        | Optional destination bank override for reviewable runs | auto                |
| `--policy-mode`           | `preserve`, `rebalance`, or `rebuild`                  | `rebalance`         |
| `--tool-access`           | `disabled`, `observe`, or `operate`                    | `observe`           |
| `--output-mode`           | `reviewable_output` or `in_place`                      | `reviewable_output` |
| `--instructions`          | Curator guidance for this run                          | none                |
| `--transcript-bundle`     | JSON transcript bundle to fold into curation           | none                |
| `--session-id`            | Optional session identifier for the transcript bundle  | none                |
| `--run-clustering`        | Run clustering after curation                          | `false`             |
| `--user-id`, `-u`         | Override the active user ID                            | auto                |

`reviewable_output` writes curated memories to a separate bank. `in_place` first
writes to a staging bank, and only after a successful run archives the original
source rows and promotes the staged rows into the source bank. `in_place` does
not allow `--output-bank-id`; the staging bank is always generated
automatically.

## Examples

```bash
# Store a memory
foresight store "User prefers concise updates" --category preference

# Inspect context blocks
foresight blocks list
foresight blocks get guidance
foresight blocks update guidance "Keep updates short and concrete."

# Create a reviewable curation run
foresight curate create \
  --source-bank-id default \
  --policy-mode rebalance \
  --tool-access observe \
  --output-mode reviewable_output \
  --instructions "Merge duplicates and preserve durable preferences"

# Create a transcript-aware in-place run
foresight curate create \
  --source-bank-id default \
  --tool-access operate \
  --output-mode in_place \
  --transcript-bundle /tmp/transcript-bundle.json

# Inspect run state
foresight curate list
foresight curate get cur_abc123def456
foresight curate cancel cur_abc123def456
```

## Migration note

Older documentation may mention `foresight subconscious ...` commands. Those
names have been replaced on the public CLI by `foresight blocks ...`. Update
automation to the new command names; the CLI does not expose a public
`subconscious` command group anymore.
