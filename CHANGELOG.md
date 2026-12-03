# Changelog

All notable changes to Foresight MCP are documented here.

## [Unreleased]

### Added

- **Standing questions (`foresight.reflect`, `foresight.server`, FOR-47..FOR-50):**
  Mental models can now be pinned as standing questions
  (`manage_mental_models` actions `pin`/`unpin`, REST parity). Pinned rows
  carry `pinned` and `refresh_watermark` columns (schema v33), are exempt
  from expiry, and are re-checked against memories created since the
  watermark by `refresh_pinned_mental_models` — gated by the cross-encoder
  reranker when enabled. Pinned question/answer pairs are injected into the
  static lane at session start via a `[Standing questions]` section.
- **Markdown mirror of the derived layer (`foresight.markdown_mirror`,
  FOR-51..FOR-54):** `render_mirror`/`write_mirror` project the store into a
  deterministic `tenant-*/user-*/project-*/agent-*/` Markdown tree (static and
  dynamic profile, observations, standing questions, context blocks, approved
  skills) where every page body lives inside `foresight:managed` markers.
  Regeneration never clobbers human edits: edits inside managed blocks are
  reported as proposals and can be filed into the review queue as
  `category='mirror_proposal'` pending memories via
  `submit_mirror_proposals`. Sensitive/encrypted rows render as redacted
  stubs. CLI: `foresight memory export <dir> --markdown` and the `foresight
  mirror` group (`sync`, `proposals`, `submit`).
- **Surprise-first, gate-first consolidation (FOR-41/42/43/44/45):**
  Observation curation now supports novelty-first selection — memories are
  ranked by pgvector distance to the nearest existing observation embedding
  and only the top-N (`novelty_top_n` on `manage_curation_runs`, or
  `FORESIGHT_CURATION_NOVELTY_TOP_N`) are scanned — followed by a reranker
  gate (`FORESIGHT_RERANK_ENABLED`) that drops low-evidence candidates before
  synthesis. Curation runs can be scheduled (`FORESIGHT_CURATION_INTERVAL_SECONDS`,
  optionally restricted to a `FORESIGHT_CURATION_OFFPEAK` UTC window), are
  idempotent under replay (`pattern_key` upserts, `curation_run:{id}`-tagged
  outputs), and resumable: runs whose worker disappears are requeued after
  `FORESIGHT_CURATION_STALE_SECONDS`. Every pass records cost/yield metrics
  (memories scanned/selected, candidates, rerank-gated, observations
  created/refined, `llm_calls`, latency) per selection mode in telemetry and
  in the run summary. Schema migration 34 adds `observations.embedding`,
  `embedding_provider`, and `embedding_dimension`.
- **Rules as a never-truncated lane (`foresight.block_registry`, `foresight.context_blocks`, `foresight.injection_budget`, FOR-32):**
  Added a registered `rules` context block schema (`statement`, `strength`
  `must | must_not | should`, `applies_when`, `exception`, `source`), condition-
  and exception-aware retrieval (`retrieve_matching_rules`), a never-truncated
  `Lane.RULES` in `injection_budget.py` (alongside `Lane.SAFETY`, preserved even
  under zero/minimal character budgets and gated recall), and strength-preserving
  graduation from reviewed procedural experiences (`graduate_experience_to_rule`,
  never upgrading `should` to `must`).
- **Skill crystallization (`foresight.skill_crystallization`, FOR-55):**
  Procedural observations crossing the proof threshold (`N` successful episodes
  with zero unresolved contradicting failures; any `is_sensitive` evidence
  blocks graduation) are rendered as `SKILL.md` artifacts, HMAC-SHA256 signed with the
  `profile_export.py` key, versioned in `memory_versions`, and staged in the
  `manage_inferred` review queue.
- **Observe-first staging & gated loading:** `manage_curation_runs` surfaces
  `skill_candidates` and stages `SKILL.md` artifacts (`inferred=1`); only
  human-approved, signature-verified skills are exposed to agents via
  `inject_context`, `load_skill`, `foresight://skills`, and REST `/skills`.
- **Evidence-driven retirement:** Skills auto-retire (and are flagged in
  `manage_inferred`) when underlying observations or supporting memories are
  superseded, contradicted, archived, deleted, or expired.
- **CLI & REST support:** Added `foresight skills` (`crystallize`, `list`,
  `approve`, `decline`, `export`, `verify`) writing `skills/<name>/SKILL.md`,
  plus `/skills`, `/skills/{skill_name}`, and `/skills/crystallize` REST routes.
- **Experience memory from task outcomes (FOR-60 / PIX-5039).** A finished
  session is now an `episodes` row linked to its raw events, with an outcome
  (`success` / `failure` / `mixed` / `unknown`), an `outcome_score`, and the
  `score_source` that produced it (`user_feedback` for the new
  `record_episode_outcome` tool, `ci_result` for CI/test ingestion,
  `llm_rubric`, or the deterministic `fallback`). Episodes are built at
  session end in `process_session_transcript` and scored automatically;
  explicit outcomes recorded via `record_episode_outcome` always win.
  Failed sessions carry a normalized `error_signature` (paths, ids, and
  volatile numbers stripped) so the same failure class maps to one signature;
  an exit code is kept as its own `exit-code-N` signature.
  Scored episodes that resolve to a success or a failure are distilled into
  procedural observations whose evidence is the producing episodes (new
  `observations.supporting_episode_ids` and `memory_type` columns) and into
  procedural memories (`memory_type = 'procedural'`) so the keyword retrieval
  signal surfaces prior failures and reusable recipes for similar queries.
  `mixed` and `unknown` episodes produce no observations, and `is_sensitive`
  episodes are never distilled. Set `FORESIGHT_EPISODE_SCORING=llm|auto` to enable the LLM
  rubric; the default `fallback` path needs no LLM and is reported as
  `degraded` in `score_detail`. The episodes table descends from the legacy
  out-of-band `episodes` shape: migration 30 adds the missing columns
  idempotently instead of recreating it. New eval scenarios
  `S12_experience_repeat_task` and `S13_experience_failure_signature` gate
  the recall of distilled experiences.

## [0.19.0] - 2026-07-15

### Added

- `scripts/drain_sqlite_to_postgres.py`: drains any pre-existing standalone
  SQLite data (`~/.foresight/operations.db`,
  `~/.foresight/narrative_cache.sqlite`) into Postgres idempotently
  (`ON CONFLICT DO NOTHING`).
- `scripts/rollout_fleet.sh`: fleet rollout helper for the Postgres-only
  migration. Dry-run by default; pass `--apply` to drain legacy SQLite and
  restart `foresight-mcp` on local / billy / gnasty.

### Fixed

- `foresight export` no longer silently fails. It previously relied on
  `search_memories(query_type="list")`, which returns a formatted string rather
  than a list, so the `isinstance(result, list)` guard always raised and exited.
  Export now reads directly from PostgreSQL via `get_db_connection()`.

### Changed

- **Postgres-only storage.** Foresight has no local SQLite backend; the daemon
  fails fast if `FORESIGHT_DB_URL` is unset. Documentation updated throughout
  (README, example MCP client configs).
- `OperationQueue` (`foresight/sync.py`) and `NarrativeCache`
  (`foresight/narrative_cache.py`) now read/write the shared Postgres
  `operations` and `narrative_cache` tables created by `init_db` (schema v12).
  Standalone SQLite files are no longer created or written.
- **CLI config rename:** `db_path` → `db_url` and `FORESIGHT_DB_PATH` →
  `FORESIGHT_DB_URL` across the CLI. `FORESIGHT_DB_PATH` is still recognized and
  emits a deprecation warning (it is no longer used). The `eval` command's
  `--db-path` option is intentionally retained — it points at an isolated temp
  SQLite database for the evaluation harness, not the main store.
- Version 0.18.1 → 0.19.0.

### Notes

- The SQLite→Postgres migration is complete. Persisted memory now lives solely
  in the shared Ghost Postgres instance; no SQLite store remains.
