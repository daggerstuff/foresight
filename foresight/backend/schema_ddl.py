"""Portable schema DDL for Foresight MCP.

Single source of truth for all CREATE TABLE / ALTER TABLE / CREATE INDEX
statements that Foresight needs to bootstrap a fresh database.
``PostgresBackend._translate_sql`` performs the dialect rewrite
(``?`` → ``%s``, ``INTEGER PRIMARY KEY AUTOINCREMENT`` → ``SERIAL``,
``BLOB`` → ``BYTEA``) so the same DDL works against PostgreSQL.

The dictionary is intentionally keyed by an integer version so the
migration runner (``backend_migrations.run_migrations``) can apply
versions sequentially and record each in ``schema_migrations``.

Anything database-portability-sensitive lives here; nothing else in the
codebase should hard-code per-table CREATE TABLE strings.
"""

from __future__ import annotations

# Ordered by version (Phase N → SQL list). Each list is executed in a
# transaction by ``backend_migrations.run_migrations``; statements that are
# already applied (e.g. duplicate column) are skipped.
MIGRATIONS: dict[int, list[str]] = {
    1: [
        """CREATE TABLE IF NOT EXISTS tenants (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            rate_limit INTEGER DEFAULT 100,
            burst_limit INTEGER DEFAULT 20,
            created_at TEXT NOT NULL,
            config TEXT DEFAULT '{}'
        )""",
        """CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            scope TEXT DEFAULT 'session',
            retention TEXT DEFAULT 'short_term',
            category TEXT DEFAULT 'fact',
            user_id TEXT DEFAULT 'default',
            bank_id TEXT DEFAULT 'default',
            created_at TEXT NOT NULL,
            updated_at TEXT,
            tags TEXT DEFAULT '[]',
            emotional_context TEXT DEFAULT '{}',
            metrics TEXT DEFAULT '{}',
            vector_id TEXT,
            gist TEXT,
            is_ghost INTEGER DEFAULT 0,
            synthesized_from TEXT DEFAULT '[]',
            version INTEGER DEFAULT 1
        )""",
        """CREATE TABLE IF NOT EXISTS memory_versions (
            id TEXT PRIMARY KEY,
            memory_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            content TEXT NOT NULL,
            version INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            tags TEXT DEFAULT '[]',
            emotional_context TEXT DEFAULT '{}',
            metrics TEXT DEFAULT '{}',
            rollback_of TEXT DEFAULT NULL,
            FOREIGN KEY (memory_id) REFERENCES memories(id) ON DELETE CASCADE
        )""",
        "CREATE INDEX IF NOT EXISTS idx_memories_tenant ON memories(tenant_id)",
        "CREATE INDEX IF NOT EXISTS idx_memories_user ON memories(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_memories_content ON memories(content)",
        "CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories(scope)",
        "CREATE INDEX IF NOT EXISTS idx_memories_tags ON memories(tags)",
        "CREATE INDEX IF NOT EXISTS idx_versions_memory ON memory_versions(memory_id)",
        "CREATE INDEX IF NOT EXISTS idx_versions_tenant ON memory_versions(tenant_id)",
        "CREATE INDEX IF NOT EXISTS idx_versions_created ON memory_versions(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_tenants_id ON tenants(id)",
    ],
    2: [
        "ALTER TABLE memories ADD COLUMN accessed_at TEXT DEFAULT CURRENT_TIMESTAMP",
        "ALTER TABLE memories ADD COLUMN importance REAL DEFAULT 1.0",
        "ALTER TABLE memories ADD COLUMN decay_rate REAL DEFAULT 0.01",
        "ALTER TABLE memories ADD COLUMN activation_count INTEGER DEFAULT 0",
        "ALTER TABLE memories ADD COLUMN retrieval_count INTEGER DEFAULT 0",
        "ALTER TABLE memories ADD COLUMN strength_trend TEXT DEFAULT 'stable'",
        "ALTER TABLE memories ADD COLUMN last_retrieved_at TEXT",
        # NOTE: SQLite allows ADD COLUMN for category twice (idempotent if the
        # original table already declared it).  Postgres will error on duplicate
        # column adds — the runner catches that and skips.
        "ALTER TABLE memories ADD COLUMN category TEXT DEFAULT 'general'",
        # Clinical/safety/privacy gating — see PIX-3956. is_sensitive is
        # opt-in, default 0 (false).  Per-tenant because every read filters
        # by (user_id, tenant_id).  Maintenance gates read this column to
        # exclude sensitive memories from auto-consolidation and to forbid
        # any auto-archival of sensitive rows.
        "ALTER TABLE memories ADD COLUMN is_sensitive INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE memories ADD COLUMN sensitivity_reason TEXT",
        "CREATE INDEX IF NOT EXISTS idx_memories_user_created ON memories(user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_memories_user_accessed ON memories(user_id, accessed_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_memories_importance ON memories(user_id, importance DESC, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_memories_strength_trend ON memories(user_id, strength_trend, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_memories_category ON memories(user_id, category, created_at DESC)",
        """CREATE TABLE IF NOT EXISTS decay_config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'general',
            half_life_hours REAL DEFAULT 168.0,
            min_importance REAL DEFAULT 0.1,
            activation_boost REAL DEFAULT 1.2,
            strengthening_threshold INTEGER DEFAULT 5,
            stale_threshold REAL DEFAULT 0.2,
            UNIQUE(tenant_id, user_id, category)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_decay_config_tenant ON decay_config(tenant_id)",
    ],
    3: [
        """CREATE TABLE IF NOT EXISTS curation_runs (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            source_bank_id TEXT NOT NULL,
            output_bank_id TEXT NOT NULL,
            policy_mode TEXT NOT NULL,
            tool_access TEXT NOT NULL,
            output_mode TEXT NOT NULL,
            status TEXT NOT NULL,
            instructions TEXT,
            summary_json TEXT DEFAULT '{}',
            error_json TEXT DEFAULT '{}',
            created_at TEXT NOT NULL,
            started_at TEXT,
            ended_at TEXT,
            archived_at TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS idx_curation_runs_tenant_user "
        "ON curation_runs(tenant_id, user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_curation_runs_status "
        "ON curation_runs(tenant_id, user_id, status, created_at DESC)",
    ],
    4: [
        """CREATE TABLE IF NOT EXISTS context_blocks (
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            label TEXT NOT NULL,
            content TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (tenant_id, user_id, label)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_context_blocks_lookup ON context_blocks(tenant_id, user_id, updated_at DESC)",
    ],
    5: [
        "ALTER TABLE curation_runs ADD COLUMN transcript_bundle_json TEXT",
        "ALTER TABLE curation_runs ADD COLUMN session_id TEXT",
        "ALTER TABLE curation_runs ADD COLUMN project_path TEXT",
    ],
    6: [
        """CREATE TABLE IF NOT EXISTS memory_relationships (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            source_memory_id TEXT NOT NULL,
            target_memory_id TEXT NOT NULL,
            relationship_type TEXT NOT NULL
                CHECK(relationship_type IN (
                    'updates', 'extends', 'derives',
                    'contradicts', 'supports', 'related'
                )),
            confidence REAL DEFAULT 1.0 CHECK(confidence >= 0 AND confidence <= 1),
            metadata TEXT DEFAULT '{}',
            created_at TEXT NOT NULL,
            UNIQUE(tenant_id, user_id, source_memory_id, target_memory_id, relationship_type),
            FOREIGN KEY (source_memory_id) REFERENCES memories(id) ON DELETE CASCADE,
            FOREIGN KEY (target_memory_id) REFERENCES memories(id) ON DELETE CASCADE
        )""",
        "CREATE INDEX IF NOT EXISTS idx_memory_relationships_source "
        "ON memory_relationships(tenant_id, user_id, source_memory_id)",
        "CREATE INDEX IF NOT EXISTS idx_memory_relationships_target "
        "ON memory_relationships(tenant_id, user_id, target_memory_id)",
        "CREATE INDEX IF NOT EXISTS idx_memory_relationships_type "
        "ON memory_relationships(tenant_id, user_id, relationship_type)",
        "ALTER TABLE memories ADD COLUMN relation_type TEXT",
        "ALTER TABLE memories ADD COLUMN related_memory_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_memories_relation ON memories(tenant_id, user_id, relation_type)",
    ],
    7: [
        """CREATE TABLE IF NOT EXISTS memory_embeddings (
            memory_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            dimension INTEGER NOT NULL,
            vector BLOB NOT NULL,
            model_version TEXT DEFAULT '1',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (tenant_id, user_id, memory_id, provider)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_memory_embeddings_user ON memory_embeddings(tenant_id, user_id, provider)",
    ],
    8: [
        """CREATE TABLE IF NOT EXISTS documents (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            title TEXT NOT NULL,
            source TEXT NOT NULL,
            content TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            char_count INTEGER NOT NULL,
            chunk_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            metadata TEXT DEFAULT '{}',
            UNIQUE(tenant_id, user_id, content_hash)
        )""",
        """CREATE TABLE IF NOT EXISTS document_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            document_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            memory_id TEXT,
            chunk_index INTEGER NOT NULL,
            start_offset INTEGER NOT NULL,
            end_offset INTEGER NOT NULL,
            text TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(document_id, chunk_index),
            FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
        )""",
        "CREATE INDEX IF NOT EXISTS idx_documents_user ON documents(tenant_id, user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_documents_hash ON documents(tenant_id, user_id, content_hash)",
        "CREATE INDEX IF NOT EXISTS idx_document_chunks_doc ON document_chunks(document_id, chunk_index)",
        "CREATE INDEX IF NOT EXISTS idx_document_chunks_memory ON document_chunks(memory_id)",
    ],
    9: [
        "ALTER TABLE memories ADD COLUMN current_strength REAL",
        "ALTER TABLE memories ADD COLUMN last_decay_at TEXT",
        "CREATE INDEX IF NOT EXISTS idx_memories_strength ON memories(tenant_id, user_id, current_strength)",
        """CREATE TABLE IF NOT EXISTS memory_decay_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            old_strength REAL,
            new_strength REAL,
            decay_factor REAL,
            reason TEXT,
            created_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_memory_decay_events_lookup "
        "ON memory_decay_events (tenant_id, user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_memory_decay_events_memory ON memory_decay_events (memory_id, created_at DESC)",
    ],
    10: [
        "ALTER TABLE memories ADD COLUMN content_hash TEXT",
        "CREATE INDEX IF NOT EXISTS idx_memories_content_hash ON memories(tenant_id, user_id, content_hash)",
    ],
    11: [
        """CREATE TABLE IF NOT EXISTS injection_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            query_length INTEGER NOT NULL,
            latency_ms REAL NOT NULL,
            memories_fetched INTEGER NOT NULL,
            memories_returned INTEGER NOT NULL,
            fast_path INTEGER,
            signal_counts TEXT NOT NULL DEFAULT '{}',
            max_memories_requested INTEGER NOT NULL,
            min_relevance REAL NOT NULL,
            max_chars INTEGER
        )""",
        "CREATE INDEX IF NOT EXISTS idx_injection_runs_lookup ON injection_runs(tenant_id, user_id, created_at DESC)",
    ],
    # v12 — Reconcile v11 drift (add missing index), add 002_unified_schema
    # columns, and register 11 tables that individual modules create inline
    # with CREATE TABLE IF NOT EXISTS so Postgres gets them through the
    # migration runner.
    12: [
        # v11 drift — schema_ddl.MIGRATIONS v11 created injection_runs but
        # server.py._SCHEMA_MIGRATIONS v11 created idx_memories_tenant_user_created.
        # Production Postgres has the index (init_db uses _SCHEMA_MIGRATIONS);
        # this ensures the index also exists when schema_ddl.MIGRATIONS drives
        # the migration.
        "CREATE INDEX IF NOT EXISTS idx_memories_tenant_user_created ON memories(tenant_id, user_id, created_at DESC)",
        # 002_unified_schema columns — folded into the versioned schema_ddl
        # system so the SOT is truly complete.
        "ALTER TABLE memories ADD COLUMN schema_version TEXT",
        "ALTER TABLE memories ADD COLUMN source_service TEXT",
        # ── graph_store tables ──────────────────────────────────────────────
        # 001_add_tenant_to_graph_tables — for databases that already have
        # these tables without tenant_id, the ALTER TABLE below adds it.
        # CREATE TABLE IF NOT EXISTS handles fresh databases (with tenant_id
        # in the DDL); the ALTER then hits a harmless "duplicate column"
        # idempotent error.
        """CREATE TABLE IF NOT EXISTS memory_entities (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            name TEXT NOT NULL,
            entity_type TEXT NOT NULL
                CHECK(entity_type IN ('person', 'place', 'concept', 'event', 'emotion', 'object', 'cluster')),
            description TEXT,
            properties TEXT DEFAULT '{}',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(tenant_id, user_id, name, entity_type)
        )""",
        "ALTER TABLE memory_entities ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'",
        "CREATE INDEX IF NOT EXISTS idx_entities_user ON memory_entities(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_entities_tenant ON memory_entities(tenant_id)",
        "CREATE INDEX IF NOT EXISTS idx_memory_entities_tenant ON memory_entities(tenant_id)",
        "CREATE INDEX IF NOT EXISTS idx_entities_type ON memory_entities(entity_type)",
        "CREATE INDEX IF NOT EXISTS idx_entities_name ON memory_entities(name)",
        """CREATE TABLE IF NOT EXISTS entity_relationships (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            source_entity_id TEXT NOT NULL,
            target_entity_id TEXT NOT NULL,
            relationship_type TEXT NOT NULL
                CHECK(relationship_type IN (
                    'mentions', 'located_at', 'experienced', 'caused',
                    'relates_to', 'contradicts', 'supports', 'part_of', 'created'
                )),
            confidence REAL DEFAULT 1.0 CHECK(confidence >= 0 AND confidence <= 1),
            last_accessed TEXT DEFAULT CURRENT_TIMESTAMP,
            decay_factor REAL DEFAULT 1.0 CHECK(decay_factor >= 0 AND decay_factor <= 1),
            metadata TEXT DEFAULT '{}',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(tenant_id, user_id, source_entity_id, target_entity_id, relationship_type)
        )""",
        "ALTER TABLE entity_relationships ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'",
        "CREATE INDEX IF NOT EXISTS idx_rel_source ON entity_relationships(source_entity_id)",
        "CREATE INDEX IF NOT EXISTS idx_rel_target ON entity_relationships(target_entity_id)",
        "CREATE INDEX IF NOT EXISTS idx_rel_user ON entity_relationships(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_rel_tenant ON entity_relationships(tenant_id)",
        """CREATE TABLE IF NOT EXISTS memory_entity_links (
            memory_id TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            relevance_score REAL DEFAULT 1.0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (memory_id, entity_id)
        )""",
        "ALTER TABLE memory_entity_links ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'",
        "CREATE INDEX IF NOT EXISTS idx_links_memory ON memory_entity_links(memory_id)",
        "CREATE INDEX IF NOT EXISTS idx_links_entity ON memory_entity_links(entity_id)",
        "CREATE INDEX IF NOT EXISTS idx_links_user ON memory_entity_links(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_links_tenant ON memory_entity_links(tenant_id)",
        # ── auth tables ─────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            email TEXT UNIQUE NOT NULL,
            role TEXT NOT NULL,
            is_active BOOLEAN DEFAULT true,
            created_at TEXT NOT NULL,
            last_login TEXT,
            password_hash TEXT NOT NULL,
            api_key TEXT UNIQUE NOT NULL,
            tenant_access TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)",
        "CREATE INDEX IF NOT EXISTS idx_users_api_key ON users(api_key)",
        """CREATE TABLE IF NOT EXISTS auth_sessions (
            session_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            ip_address TEXT,
            user_agent TEXT,
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )""",
        "CREATE INDEX IF NOT EXISTS idx_sessions_user ON auth_sessions(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_expires ON auth_sessions(expires_at)",
        # ── event_bus tables ────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS events (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            event_type TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            actor TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            payload TEXT NOT NULL,
            metadata TEXT DEFAULT '{}'
        )""",
        "CREATE INDEX IF NOT EXISTS idx_events_entity ON events(entity_id)",
        "CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type)",
        "CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events(timestamp)",
        "CREATE INDEX IF NOT EXISTS idx_events_tenant ON events(tenant_id)",
        # ── audit tables ────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            resource_id TEXT NOT NULL,
            metadata_json TEXT NOT NULL,
            created_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_audit_events_tenant_time ON audit_events(tenant_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_audit_events_type ON audit_events(event_type)",
        "CREATE INDEX IF NOT EXISTS idx_audit_events_resource ON audit_events(resource_id)",
        "CREATE INDEX IF NOT EXISTS idx_audit_events_tenant_type ON audit_events(tenant_id, event_type)",
        # ── hooks tables ────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS hooks (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            name TEXT NOT NULL,
            event_type TEXT NOT NULL,
            hook_type TEXT NOT NULL,
            handler TEXT NOT NULL,
            condition_name TEXT,
            retry_count INTEGER DEFAULT 3,
            timeout INTEGER DEFAULT 30,
            metadata TEXT DEFAULT '{}',
            enabled INTEGER DEFAULT 1,
            created_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_hooks_event_type ON hooks(event_type)",
        "CREATE INDEX IF NOT EXISTS idx_hooks_enabled ON hooks(enabled)",
        "CREATE INDEX IF NOT EXISTS idx_hooks_tenant ON hooks(tenant_id)",
        # ── sync tables ─────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS operations (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            type TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at TEXT NOT NULL,
            retry_count INTEGER DEFAULT 0,
            last_attempt TEXT,
            vector_clock TEXT DEFAULT '{}'
        )""",
        "CREATE INDEX IF NOT EXISTS idx_ops_entity ON operations(entity_type, entity_id)",
        "CREATE INDEX IF NOT EXISTS idx_ops_created ON operations(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_ops_tenant ON operations(tenant_id)",
        # ── narrative_cache table ───────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS narrative_cache (
            cache_key TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            report_id TEXT NOT NULL,
            model_version TEXT NOT NULL,
            insights_hash TEXT NOT NULL,
            narrative TEXT NOT NULL,
            created_at DOUBLE PRECISION NOT NULL,
            last_accessed_at DOUBLE PRECISION NOT NULL,
            access_count INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX IF NOT EXISTS idx_narrative_cache_tenant_user ON narrative_cache(tenant_id, user_id)",
    ],
    13: [
        "ALTER TABLE narrative_cache ALTER COLUMN created_at TYPE DOUBLE PRECISION",
        "ALTER TABLE narrative_cache ALTER COLUMN last_accessed_at TYPE DOUBLE PRECISION",
    ],
    14: [
        """CREATE TABLE IF NOT EXISTS memory_merge_history (
            id TEXT PRIMARY KEY,
            primary_id TEXT NOT NULL,
            merged_ids TEXT NOT NULL DEFAULT '[]',
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT,
            cluster_id TEXT,
            avg_overlap REAL,
            merged_at TEXT NOT NULL,
            merged_by TEXT DEFAULT 'system',
            pre_merge_content TEXT,
            merged_content TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS idx_merge_history_primary ON memory_merge_history(primary_id)",
        "CREATE INDEX IF NOT EXISTS idx_merge_history_tenant ON memory_merge_history(tenant_id)",
        "CREATE INDEX IF NOT EXISTS idx_merge_history_user ON memory_merge_history(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_merge_history_merged_at ON memory_merge_history(merged_at)",
    ],
    15: [
        # PIX-4702 truth resolution. is_latest=1 marks the current version of
        # a fact; write-time supersede detection flips it to 0 and stores the
        # replacing memory id in superseded_by. inferred=1 marks memories
        # synthesized via 'derives' links rather than directly captured.
        "ALTER TABLE memories ADD COLUMN is_latest INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE memories ADD COLUMN inferred INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE memories ADD COLUMN superseded_by TEXT",
        "CREATE INDEX IF NOT EXISTS idx_memories_tenant_user_latest ON memories(tenant_id, user_id, is_latest)",
    ],
    16: [
        # PIX-4703 inferred-fact review queue. review_status tracks the human
        # decision on inferred memories: NULL = never reviewed, 'approved' =
        # promoted to a stated fact, 'declined' = rejected. review_reason
        # records why a memory was declined.
        "ALTER TABLE memories ADD COLUMN review_status TEXT",
        "ALTER TABLE memories ADD COLUMN review_reason TEXT",
    ],
    17: [
        # PIX-4701 retrieval quality. pgvector ANN support for
        # memory_embeddings. The untyped `vector` column accepts any
        # dimension; the partial HNSW expression index only covers 384-dim
        # rows (the local-hash / FastEmbed default) so mixed-dimension
        # deployments never feed wrong-width vectors into the cast. Requires
        # the pgvector extension: run_migrations probes it first via
        # ensure_pgvector_extension and skips this version (still recording
        # it) when unavailable, degrading gracefully to the Python cosine
        # scan. Postgres-only — skipped on SQLite (see
        # POSTGRES_ONLY_MIGRATIONS).
        "CREATE EXTENSION IF NOT EXISTS vector",
        "ALTER TABLE memory_embeddings ADD COLUMN embedding vector",
        "CREATE INDEX IF NOT EXISTS idx_memory_embeddings_hnsw_384 ON memory_embeddings"
        " USING hnsw ((embedding::vector(384)) vector_cosine_ops) WHERE dimension = 384",
    ],
    18: [
        # PIX-4721 per-memory expiration: nullable ISO-8601 timestamp; a
        # memory with expires_at in the past is excluded from retrieval and
        # deleted by memory_gc. PIX-4723 memory taxonomy: episodic / semantic
        # / procedural (mem0's taxonomy). Default 'semantic' preserves legacy
        # behavior for rows written before this column existed.
        #
        # Version note: this content shipped as v18 in server.py's local
        # migration dict before the registries were unified, so existing
        # databases already record version 18 with this meaning.
        "ALTER TABLE memories ADD COLUMN expires_at TEXT",
        "ALTER TABLE memories ADD COLUMN memory_type TEXT DEFAULT 'semantic'",
    ],
    19: [
        # Postgres btree caps index rows at ~2704 bytes (BTMaxItemSize), so
        # the v1 index on raw memories.content made every INSERT with content
        # over that limit fail with "index row size N exceeds btree maximum"
        # — no memory longer than ~2.7 KB could ever be stored. No query
        # filters on raw content (dedupe uses the content_hash index from
        # v10), so the index is dropped rather than replaced. Idempotent and
        # valid on both backends.
        "DROP INDEX IF EXISTS idx_memories_content",
    ],
    20: [
        # Bitemporal validity intervals (MemLake/Hindsight model). valid_from
        # / valid_until delimit when a memory was true in the world (business
        # time); created_at stays the system-time record. NULL valid_until
        # means the memory is still valid. truth_resolution closes the
        # interval when a supersede fires. Backfill: every existing row was
        # valid since its creation. The backfill is one atomic UPDATE — the
        # migration runner applies static statements only, and a one-time
        # single-statement backfill is acceptable for self-hosted deploys.
        #
        # Version note: v19 was already consumed by the idx_memories_content
        # drop (branch fix/pool-intrans-commit, applied to the shared
        # production and test databases on 2026-10-10 before it reached
        # main), so the bitemporal migration lands as v20 — reusing v19
        # would be silently skipped by databases whose ledger already
        # records it.
        "ALTER TABLE memories ADD COLUMN valid_from TEXT",
        "ALTER TABLE memories ADD COLUMN valid_until TEXT",
        "UPDATE memories SET valid_from = created_at WHERE valid_from IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_memories_tenant_user_validity ON memories(tenant_id, user_id, valid_from)",
    ],
    21: [
        # MemLake raw layer. raw_events stores immutable source observations
        # (session messages) so derived memories can be rebuilt by reprocessing.
        # tombstone=1 indicates a privacy erasure: content is nulled but the row
        # shape is preserved for auditability. memory_provenance links each
        # derived memory back to the raw events that contributed to it.
        """CREATE TABLE IF NOT EXISTS raw_events (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL DEFAULT 'default',
            session_id TEXT,
            role TEXT,
            content TEXT,
            position INTEGER NOT NULL DEFAULT 0,
            captured_at TEXT NOT NULL,
            source TEXT,
            metadata TEXT DEFAULT '{}',
            tombstone INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX IF NOT EXISTS idx_raw_events_tenant_user ON raw_events(tenant_id, user_id)",
        "CREATE INDEX IF NOT EXISTS idx_raw_events_session ON raw_events(tenant_id, user_id, session_id, position)",
        "CREATE INDEX IF NOT EXISTS idx_raw_events_captured ON raw_events(tenant_id, user_id, captured_at DESC)",
        """CREATE TABLE IF NOT EXISTS memory_provenance (
            memory_id TEXT NOT NULL,
            raw_event_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            created_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (memory_id, raw_event_id),
            FOREIGN KEY (raw_event_id) REFERENCES raw_events(id) ON DELETE CASCADE
        )""",
        "CREATE INDEX IF NOT EXISTS idx_memory_provenance_raw_event ON memory_provenance(raw_event_id)",
    ],
    22: [
        # Backfill for databases that recorded migration 21 before the
        # `position` and `created_at` columns were added. SQLite test DBs are
        # recreated from v21 and skip these statements; production and shared
        # Postgres databases recorded v21 without these columns.
        "ALTER TABLE raw_events ADD COLUMN IF NOT EXISTS position INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE memory_provenance ADD COLUMN IF NOT EXISTS created_at TEXT NOT NULL DEFAULT ''",
        "CREATE INDEX IF NOT EXISTS idx_raw_events_session ON raw_events(tenant_id, user_id, session_id, position)",
    ],
    23: [
        # Derived layer: mental models cache reflect() answers keyed by a
        # normalized question. citations_json holds the memory receipts so
        # stale models can be invalidated when a cited memory is superseded
        # or archived. expires_at participates in the existing decay/GC
        # sweep; stale=1 marks models awaiting lazy recompute. namespace_agent_id
        # reserves the Phase-4 agent lane (NULL = unscoped).
        """CREATE TABLE IF NOT EXISTS mental_models (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL DEFAULT 'default',
            namespace_agent_id TEXT,
            question_key TEXT NOT NULL,
            question_text TEXT NOT NULL,
            answer TEXT NOT NULL DEFAULT '',
            citations_json TEXT NOT NULL DEFAULT '[]',
            hit_count INTEGER NOT NULL DEFAULT 0,
            last_hit_at TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT,
            stale INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX IF NOT EXISTS idx_mental_models_lookup "
        "ON mental_models(tenant_id, user_id, question_key, namespace_agent_id)",
        "CREATE INDEX IF NOT EXISTS idx_mental_models_expiry ON mental_models(expires_at)",
    ],
    24: [
        # Derived layer: evidence-linked observations. Each row is a recurring
        # pattern/trend/contradiction distilled from memories, anchored to the
        # supporting memory IDs that evidence it. Refinement unions evidence
        # and bumps version rather than overwriting. pattern_key is the
        # dedupe identity for upserts (not in the minimal spec column list —
        # required so a follow-up curation run can find and refine the row).
        """CREATE TABLE IF NOT EXISTS observations (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL DEFAULT 'default',
            pattern_key TEXT NOT NULL DEFAULT '',
            observation_text TEXT NOT NULL,
            category TEXT,
            confidence REAL NOT NULL DEFAULT 0.5,
            supporting_memory_ids TEXT NOT NULL DEFAULT '[]',
            evidence_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            first_seen_at TEXT NOT NULL,
            last_refined_at TEXT,
            version INTEGER NOT NULL DEFAULT 1
        )""",
        "CREATE INDEX IF NOT EXISTS idx_observations_scope ON observations(tenant_id, user_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_observations_pattern ON observations(tenant_id, user_id, pattern_key)",
    ],
    25: [
        # Namespace dimension: optional agent_id / project lanes on every
        # scoped table. NULL/'default' is the shared legacy lane — unscoped
        # callers see everything (byte-identical default behavior), while a
        # caller passing agent_id/project sees its own lane plus 'default'.
        # context_blocks additionally gains visibility: 'private' blocks are
        # lane-scoped, 'shared' blocks inject for every agent in the same
        # (tenant_id, project).
        "ALTER TABLE memories ADD COLUMN agent_id TEXT",
        "ALTER TABLE memories ADD COLUMN project TEXT",
        "ALTER TABLE context_blocks ADD COLUMN agent_id TEXT",
        "ALTER TABLE context_blocks ADD COLUMN project TEXT",
        "ALTER TABLE context_blocks ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private'",
        "ALTER TABLE mental_models ADD COLUMN project TEXT",
        "ALTER TABLE observations ADD COLUMN agent_id TEXT",
        "ALTER TABLE observations ADD COLUMN project TEXT",
        "UPDATE memories SET agent_id = 'default' WHERE agent_id IS NULL",
        "UPDATE memories SET project = 'default' WHERE project IS NULL",
        "UPDATE context_blocks SET agent_id = 'default' WHERE agent_id IS NULL",
        "UPDATE context_blocks SET project = 'default' WHERE project IS NULL",
        "UPDATE mental_models SET project = 'default' WHERE project IS NULL",
        "UPDATE observations SET agent_id = 'default' WHERE agent_id IS NULL",
        "UPDATE observations SET project = 'default' WHERE project IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_memories_namespace ON memories(tenant_id, user_id, agent_id, project)",
        "CREATE INDEX IF NOT EXISTS idx_observations_namespace ON observations(tenant_id, user_id, agent_id, project)",
        # context_blocks: widen the PK to include the namespace lanes so two
        # agents/projects can hold same-named blocks without clobbering.
        """CREATE TABLE context_blocks_v25 (
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            label TEXT NOT NULL,
            content TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            agent_id TEXT NOT NULL DEFAULT 'default',
            project TEXT NOT NULL DEFAULT 'default',
            visibility TEXT NOT NULL DEFAULT 'private',
            PRIMARY KEY (tenant_id, user_id, label, agent_id, project)
        )""",
        """INSERT INTO context_blocks_v25
            (tenant_id, user_id, label, content, updated_at, agent_id, project, visibility)
            SELECT tenant_id, user_id, label, content, updated_at,
                   COALESCE(agent_id, 'default'), COALESCE(project, 'default'),
                   COALESCE(visibility, 'private')
            FROM context_blocks""",
        "DROP TABLE context_blocks",
        "ALTER TABLE context_blocks_v25 RENAME TO context_blocks",
        "CREATE INDEX IF NOT EXISTS idx_context_blocks_lookup ON context_blocks(tenant_id, user_id, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_context_blocks_namespace "
        "ON context_blocks(tenant_id, user_id, agent_id, project, visibility)",
    ],
    26: [
        # Memanto-inspired upgrades:
        # - source_tool: which coding tool (claude-code, cursor, codex, ...) wrote
        #   the memory, resolved per request. Distinct from source_service,
        #   which tracks internal writers (foresight / ai-services / astro).
        # - expired_at / expired_by: reversible expiry state. Expired memories
        #   are excluded from default retrieval but recallable via
        #   include_expired; restore clears the stamp. expired_by records the
        #   cause: 'policy:<rule>' | 'manual' | 'conflict-resolution' |
        #   'retention:<category>'. purge_expired_after is the only destructive
        #   path and defaults to 'never'.
        # - memory_policies: declarative per-(tenant, user) retention policy
        #   (retention map + ordered rules + purge window) as JSON.
        "ALTER TABLE memories ADD COLUMN source_tool TEXT",
        "ALTER TABLE memories ADD COLUMN expired_at TEXT",
        "ALTER TABLE memories ADD COLUMN expired_by TEXT",
        """CREATE TABLE IF NOT EXISTS memory_policies (
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            preset TEXT,
            policy_json TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (tenant_id, user_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_memory_policies_scope ON memory_policies(tenant_id, user_id)",
        "CREATE INDEX IF NOT EXISTS idx_memories_expired ON memories(tenant_id, user_id, expired_at)",
    ],
    27: [
        # Cached reflections keep the synthesis mode that produced them, so a
        # mental-model cache hit reports the same degraded status (and reason)
        # as the answer it replays instead of claiming a clean LLM synthesis.
        "ALTER TABLE mental_models ADD COLUMN degraded INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE mental_models ADD COLUMN synthesized_by TEXT",
    ],
    28: [
        # Context blocks track whether their content is machine-generated, so
        # distillation can refresh its own output without overwriting a
        # hand-edited block.
        "ALTER TABLE context_blocks ADD COLUMN auto_generated INTEGER NOT NULL DEFAULT 0",
    ],
    29: [
        # Models written before the provenance column existed have unknown
        # provenance; mark them stale so they are recomputed instead of
        # reported as clean. Kept out of migration 27 because databases that
        # already recorded 27 would never re-run it.
        "UPDATE mental_models SET stale = 1 WHERE synthesized_by IS NULL",
    ],
    30: [
        # FOR-60 / PIX-5039 experience memory. One row per finished task
        # (session), linked to the raw events it was built from. Outcome
        # scoring is recorded on the episode itself: score_source is one of
        # 'user_feedback' | 'ci_result' | 'llm_rubric' | 'fallback'.
        # episode_events carries the raw event ids so distilled procedural
        # observations can cite episodes as evidence.
        #
        # The episodes table predates this migration in at least one
        # long-lived database (created out of band with the columns id,
        # tenant_id, user_id, outcome, outcome_score, resolved, summary), so
        # every statement here is idempotent against both fresh and
        # pre-existing tables: CREATE ... IF NOT EXISTS for new tables, plus
        # plain ADD COLUMN for new columns (the runner tolerates
        # "already exists"/"duplicate column" errors, SQLite has no
        # ADD COLUMN IF NOT EXISTS). Never edit rows of the old table.
        """CREATE TABLE IF NOT EXISTS episodes (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL DEFAULT 'default',
            session_id TEXT NOT NULL DEFAULT '',
            agent_id TEXT,
            project TEXT,
            outcome TEXT NOT NULL DEFAULT 'unknown',
            outcome_score REAL,
            score_source TEXT,
            score_detail TEXT,
            summary TEXT NOT NULL DEFAULT '',
            error_signature TEXT,
            is_sensitive INTEGER NOT NULL DEFAULT 0,
            resolved INTEGER NOT NULL DEFAULT 0,
            raw_event_first_id TEXT,
            raw_event_last_id TEXT,
            raw_event_first_pos INTEGER,
            raw_event_last_pos INTEGER,
            raw_event_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        )""",
        "ALTER TABLE episodes ADD COLUMN session_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE episodes ADD COLUMN agent_id TEXT",
        "ALTER TABLE episodes ADD COLUMN project TEXT",
        "ALTER TABLE episodes ADD COLUMN outcome_score REAL",
        "ALTER TABLE episodes ADD COLUMN score_source TEXT",
        "ALTER TABLE episodes ADD COLUMN score_detail TEXT",
        "ALTER TABLE episodes ADD COLUMN summary TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE episodes ADD COLUMN error_signature TEXT",
        "ALTER TABLE episodes ADD COLUMN is_sensitive INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE episodes ADD COLUMN resolved INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE episodes ADD COLUMN raw_event_first_id TEXT",
        "ALTER TABLE episodes ADD COLUMN raw_event_last_id TEXT",
        "ALTER TABLE episodes ADD COLUMN raw_event_first_pos INTEGER",
        "ALTER TABLE episodes ADD COLUMN raw_event_last_pos INTEGER",
        "ALTER TABLE episodes ADD COLUMN raw_event_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE episodes ADD COLUMN created_at TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE episodes ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''",
        "UPDATE episodes SET created_at = '1970-01-01T00:00:00+00:00' WHERE created_at = ''",
        "UPDATE episodes SET updated_at = '1970-01-01T00:00:00+00:00' WHERE updated_at = ''",
        # Partial unique index: pre-existing rows carry session_id = '' and
        # must not collide. Session ids are non-empty for real episodes.
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_episodes_session "
        "ON episodes(tenant_id, user_id, session_id) WHERE session_id <> ''",
        "CREATE INDEX IF NOT EXISTS idx_episodes_scope ON episodes(tenant_id, user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_episodes_signature ON episodes(tenant_id, user_id, error_signature)",
        """CREATE TABLE IF NOT EXISTS episode_events (
            episode_id TEXT NOT NULL,
            raw_event_id TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (episode_id, raw_event_id),
            FOREIGN KEY (episode_id) REFERENCES episodes(id) ON DELETE CASCADE,
            FOREIGN KEY (raw_event_id) REFERENCES raw_events(id) ON DELETE CASCADE
        )""",
        "CREATE INDEX IF NOT EXISTS idx_episode_events_raw ON episode_events(raw_event_id)",
        # Procedural observations carry episode ids as evidence (memory_type
        # marks the observation as distilled experience rather than a mined
        # pattern). Plain ADD COLUMN: runners tolerate "already exists" and
        # SQLite has no IF NOT EXISTS for ADD COLUMN.
        "ALTER TABLE observations ADD COLUMN supporting_episode_ids TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE observations ADD COLUMN memory_type TEXT NOT NULL DEFAULT 'semantic'",
        # Distilled failure signatures land on a procedural memory row so the
        # keyword signal can surface prior failures for a matching error.
        "ALTER TABLE memories ADD COLUMN error_signature TEXT",
        "CREATE INDEX IF NOT EXISTS idx_memories_error_signature ON memories(tenant_id, user_id, error_signature)",
    ],
    31: [
        # Backfill for long-lived databases that recorded Postgres-only
        # migration 22 before `created_at` was added to memory_provenance.
        "ALTER TABLE memory_provenance ADD COLUMN created_at TEXT NOT NULL DEFAULT ''",
    ],
    32: [
        "ALTER TABLE observations ADD COLUMN steps_checked_at TEXT",
    ],
    33: [
        # FOR-47 / PIX-5043 standing questions: pinned mental models with
        # delta refresh. pinned=1 exempts the row from the reflective TTL
        # (expires_at stays NULL); refresh_watermark records the created_at
        # horizon the last delta refresh consumed so the next pass only
        # considers memories written since.
        "ALTER TABLE mental_models ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE mental_models ADD COLUMN refresh_watermark TEXT",
        "CREATE INDEX IF NOT EXISTS idx_mental_models_pinned ON mental_models(tenant_id, user_id, pinned)",
    ],
    34: [
        # FOR-42 / FOR-41 surprise-first consolidation: observations carry the
        # embedding of their distilled text (packed float32, same encoding as
        # memory_embeddings.vector) so curation can rank recent memories by
        # distance to the nearest existing observation. Provider and
        # dimension are recorded because vectors from different embedders are
        # not comparable; NULL until the first embedding backfill.
        "ALTER TABLE observations ADD COLUMN embedding BLOB",
        "ALTER TABLE observations ADD COLUMN embedding_provider TEXT",
        "ALTER TABLE observations ADD COLUMN embedding_dimension INTEGER",
    ],
}


# Versions whose statements are PostgreSQL-only. Migration runners apply
# them (and record the version) only on postgresql backends; other backends
# skip the statements but still record the version so bookkeeping stays
# uniform across deployments sharing one schema ledger.
POSTGRES_ONLY_MIGRATIONS: frozenset[int] = frozenset({17, 22})

# The pgvector ANN migration. Gated behind a runtime capability probe
# (ensure_pgvector_extension) because Postgres deploys may lack the
# extension; those degrade to the existing Python cosine scan.
PGVECTOR_MIGRATION: int = 17


__all__ = ["MIGRATIONS", "PGVECTOR_MIGRATION", "POSTGRES_ONLY_MIGRATIONS"]
