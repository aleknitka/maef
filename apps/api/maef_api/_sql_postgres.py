"""PostgreSQL dialect for the Ledger (psycopg 3, imported lazily so SQLite-only installs do not need it).

Same logical schema as the SQLite adapter at its latest version; Postgres starts fresh at the latest
schema, so MIGRATIONS holds one script per version rather than the SQLite history. Differences: BIGINT
token columns, JSONB payloads, an `ord` identity column for insertion order (SQLite's rowid), a
`schema_version` table, and a trigger function that rejects UPDATE/DELETE/TRUNCATE on append-only tables.
Concurrency comes from row locks (SELECT ... FOR UPDATE, FOR UPDATE SKIP LOCKED) in READ COMMITTED.
"""

import json
from contextlib import contextmanager

MIGRATIONS = [
    """
    CREATE TABLE budget_accounts (
        id TEXT PRIMARY KEY,
        limit_tokens BIGINT NOT NULL CHECK (limit_tokens >= 0),
        reserved_tokens BIGINT NOT NULL DEFAULT 0 CHECK (reserved_tokens >= 0),
        spent_tokens BIGINT NOT NULL DEFAULT 0 CHECK (spent_tokens >= 0)
    );
    CREATE TABLE runs (
        ord BIGINT GENERATED ALWAYS AS IDENTITY,
        id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        account_id TEXT NOT NULL REFERENCES budget_accounts(id),
        agent_id TEXT NOT NULL,
        git_rev TEXT,
        dirty INTEGER NOT NULL,
        definition_digest TEXT NOT NULL,
        profile_digest TEXT NOT NULL,
        effective_budget JSONB NOT NULL,
        reserved_tokens BIGINT NOT NULL,
        tokens_used BIGINT,
        terminal_reason TEXT,
        created_at TEXT NOT NULL,
        finished_at TEXT,
        task TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        kind TEXT NOT NULL DEFAULT 'agent'
    );
    CREATE INDEX runs_queue ON runs(status, created_at, ord);
    CREATE TABLE run_events (
        run_id TEXT NOT NULL REFERENCES runs(id),
        seq BIGINT NOT NULL,
        type TEXT NOT NULL,
        ts TEXT NOT NULL,
        payload JSONB NOT NULL,
        PRIMARY KEY (run_id, seq)
    );
    CREATE TABLE reservations (
        run_id TEXT PRIMARY KEY REFERENCES runs(id),
        account_id TEXT NOT NULL REFERENCES budget_accounts(id),
        reserved_tokens BIGINT NOT NULL,
        settled_tokens BIGINT,
        released_tokens BIGINT
    );
    CREATE TABLE leases (
        run_id TEXT PRIMARY KEY REFERENCES runs(id),
        worker_id TEXT NOT NULL,
        fencing_token BIGINT NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL,
        last_wseq BIGINT NOT NULL DEFAULT 0
    );
    CREATE TABLE run_artifacts (
        ord BIGINT GENERATED ALWAYS AS IDENTITY,
        run_id TEXT NOT NULL REFERENCES runs(id),
        seq BIGINT NOT NULL,
        digest TEXT NOT NULL,
        size BIGINT NOT NULL,
        mime TEXT NOT NULL,
        name TEXT NOT NULL,
        PRIMARY KEY (run_id, seq)
    );
    CREATE INDEX run_artifacts_digest ON run_artifacts(digest);
    CREATE TABLE api_tokens (
        ord BIGINT GENERATED ALWAYS AS IDENTITY,
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        scopes TEXT NOT NULL,
        created_at TEXT NOT NULL,
        revoked_at TEXT
    );
    CREATE TABLE worker_credentials (
        ord BIGINT GENERATED ALWAYS AS IDENTITY,
        worker_id TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        revoked_at TEXT
    );
    CREATE INDEX worker_credentials_worker ON worker_credentials(worker_id);
    CREATE TABLE audit_log (
        seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        ts TEXT NOT NULL,
        principal TEXT NOT NULL,
        action TEXT NOT NULL,
        target TEXT NOT NULL,
        outcome TEXT NOT NULL,
        client TEXT NOT NULL
    );
    CREATE TABLE otel_exports (
        run_id TEXT PRIMARY KEY REFERENCES runs(id),
        exported_at TEXT NOT NULL
    );
    CREATE FUNCTION maef_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
    END;
    $$;
    CREATE TRIGGER run_events_append_only BEFORE UPDATE OR DELETE ON run_events
        FOR EACH ROW EXECUTE FUNCTION maef_append_only();
    CREATE TRIGGER run_events_no_truncate BEFORE TRUNCATE ON run_events
        FOR EACH STATEMENT EXECUTE FUNCTION maef_append_only();
    CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
        FOR EACH ROW EXECUTE FUNCTION maef_append_only();
    CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log
        FOR EACH STATEMENT EXECUTE FUNCTION maef_append_only();
    """,
    # Run manifest (phase 2.1): sha256 of the conditions the run was started under, set once.
    """
    ALTER TABLE runs ADD COLUMN manifest_digest TEXT;
    """,
    # Agent variants: the `agent@variant` a run targeted; NULL for the base agent and decision runs.
    """
    ALTER TABLE runs ADD COLUMN variant TEXT;
    """,
    # Experiment store (phase 3.2): experiments, their planned slots, and the slot a run fills (denormalised on runs).
    """
    CREATE TABLE experiments (
        id TEXT PRIMARY KEY,
        spec_id TEXT NOT NULL,
        question TEXT NOT NULL,
        spec_yaml TEXT NOT NULL,
        spec_digest TEXT NOT NULL,
        git_rev TEXT,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'planned' CHECK (status IN ('planned', 'running', 'stopped', 'finished')),
        stop_reason TEXT,
        shuffle_seed BIGINT NOT NULL,
        ceiling_usd DOUBLE PRECISION,
        arms JSONB NOT NULL
    );
    CREATE TABLE experiment_slots (
        experiment_id TEXT NOT NULL REFERENCES experiments(id),
        arm TEXT NOT NULL,
        seed BIGINT NOT NULL,
        noise BIGINT NOT NULL,
        repeat_no INTEGER NOT NULL CHECK (repeat_no >= 1),
        attempt INTEGER NOT NULL CHECK (attempt >= 1),
        split TEXT,
        state TEXT NOT NULL DEFAULT 'planned' CHECK (state IN ('planned', 'submitted', 'abandoned')),
        run_id TEXT REFERENCES runs(id),
        created_at TEXT NOT NULL,
        PRIMARY KEY (experiment_id, arm, seed, noise, repeat_no, attempt)
    );
    CREATE INDEX experiment_slots_run ON experiment_slots (run_id);
    CREATE INDEX experiment_slots_experiment ON experiment_slots (experiment_id);
    ALTER TABLE runs ADD COLUMN experiment_id TEXT;
    ALTER TABLE runs ADD COLUMN experiment_arm TEXT;
    ALTER TABLE runs ADD COLUMN experiment_seed BIGINT;
    ALTER TABLE runs ADD COLUMN experiment_noise BIGINT;
    ALTER TABLE runs ADD COLUMN experiment_repeat INTEGER;
    ALTER TABLE runs ADD COLUMN experiment_attempt INTEGER;
    CREATE INDEX runs_experiment ON runs (experiment_id);
    """,
    # Experiment scores (phase 3.5): metric values recorded per run, e.g. the client-side grader's pass rate.
    """
    CREATE TABLE experiment_scores (
        experiment_id TEXT NOT NULL REFERENCES experiments(id),
        run_id TEXT NOT NULL REFERENCES runs(id),
        metric TEXT NOT NULL,
        value DOUBLE PRECISION NOT NULL,
        source TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (experiment_id, run_id, metric)
    );
    """,
    # Metric registry (phase 4.1): the graders' raw results and the scores the registry computes from a run.
    """
    CREATE TABLE run_grades (
        run_id TEXT NOT NULL REFERENCES runs(id),
        grader TEXT NOT NULL,
        result JSONB NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (run_id, grader)
    );
    CREATE TABLE run_scores (
        run_id TEXT NOT NULL REFERENCES runs(id),
        metric TEXT NOT NULL,
        version INTEGER NOT NULL,
        value DOUBLE PRECISION,
        error TEXT,
        scored_at TEXT NOT NULL,
        PRIMARY KEY (run_id, metric, version)
    );
    CREATE INDEX run_scores_metric ON run_scores (metric, version);
    """,
    """
    ALTER TABLE run_scores ADD COLUMN note TEXT;
    """,
    # Experiment reports (phase 4.4): a stored report's artifact digest, one row per format.
    """
    CREATE TABLE experiment_reports (
        ord BIGINT GENERATED ALWAYS AS IDENTITY,
        experiment_id TEXT NOT NULL REFERENCES experiments(id),
        digest TEXT NOT NULL,
        format TEXT NOT NULL,
        content_digest TEXT NOT NULL,
        metric_versions JSONB NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (experiment_id, digest, format)
    );
    CREATE INDEX experiment_reports_experiment ON experiment_reports (experiment_id);
    """,
    # Served model (maef#426): consistency of what the provider reported across a run's turns, set on settle.
    """
    ALTER TABLE runs ADD COLUMN served_consistent BOOLEAN;
    ALTER TABLE runs ADD COLUMN served_values TEXT;
    """,
    # Test-split uses (maef#450): one acknowledged use of the held-out test split per experiment.
    """
    CREATE TABLE experiment_test_uses (
        experiment_id TEXT PRIMARY KEY REFERENCES experiments(id),
        agents TEXT NOT NULL,
        family TEXT NOT NULL,
        seed_count INTEGER NOT NULL,
        why TEXT NOT NULL,
        acknowledged BOOLEAN NOT NULL DEFAULT TRUE,
        principal TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX experiment_test_uses_target ON experiment_test_uses (family, agents);
    """,
    # Index search (maef#453): the model profile a run was pinned to, the experiment's task family and a side table
    # of what an experiment is searchable by (agent refs, spec metrics, model profile ids). Existing runs are
    # filled from their stored task; existing experiments are filled by the Ledger on open.
    """
    ALTER TABLE runs ADD COLUMN model_profile TEXT;
    CREATE INDEX runs_model_profile ON runs (model_profile);
    CREATE INDEX runs_agent_id ON runs (agent_id);
    CREATE INDEX runs_created_at ON runs (created_at);
    ALTER TABLE experiments ADD COLUMN family TEXT;
    CREATE INDEX experiments_family ON experiments (family);
    CREATE INDEX experiments_created_at ON experiments (created_at);
    CREATE TABLE experiment_index (
        experiment_id TEXT NOT NULL REFERENCES experiments(id),
        kind TEXT NOT NULL CHECK (kind IN ('agent', 'metric', 'model')),
        value TEXT NOT NULL,
        PRIMARY KEY (experiment_id, kind, value)
    );
    CREATE INDEX experiment_index_value ON experiment_index (kind, value);
    """,
    "ALTER TABLE api_tokens ADD COLUMN expires_at TEXT;",
    """
    CREATE TABLE alias_moves (
        seq BIGSERIAL PRIMARY KEY,
        ts TEXT NOT NULL,
        agent TEXT NOT NULL,
        alias TEXT NOT NULL,
        repository TEXT NOT NULL,
        from_digest TEXT NOT NULL,
        to_digest TEXT NOT NULL,
        experiment_id TEXT NOT NULL,
        report_digest TEXT NOT NULL,
        verdict TEXT NOT NULL,
        forced INTEGER NOT NULL,
        reason TEXT NOT NULL,
        actor TEXT NOT NULL
    );
    CREATE INDEX alias_moves_target ON alias_moves (agent, alias);
    """,
    """
    CREATE TABLE artifact_state (
        address TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        name TEXT NOT NULL,
        version TEXT NOT NULL,
        digest TEXT NOT NULL,
        manifest_digest TEXT NOT NULL,
        reference TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
]

_MIGRATION_LOCK = 727_001  # pg_advisory_xact_lock key: serialises concurrent first starts


class _Conn:
    """A psycopg connection that speaks the ledger's `?` placeholders and returns dict rows."""

    def __init__(self, raw):
        self._raw = raw

    def execute(self, sql: str, params=None):
        if params is None:
            return self._raw.execute(sql)  # no parameters: multi-statement scripts are allowed
        return self._raw.execute(sql.replace("?", "%s"), params)


class PostgresDialect:
    name = "postgres"
    order_col = "ord"
    row_lock = " FOR UPDATE"
    skip_locked = " FOR UPDATE SKIP LOCKED"
    true_literal, false_literal = "TRUE", "FALSE"
    jsonp = "CAST(? AS JSONB)"

    def __init__(self, url: str):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as e:  # pragma: no cover - depends on the install
            raise RuntimeError("A postgresql:// MAEF_DB needs the optional driver: uv sync --extra postgres") from e
        self.url = url
        self._psycopg, self._dict_row = psycopg, dict_row
        self.database_error = psycopg.DatabaseError
        self.path = None

    @contextmanager
    def connect(self):
        """A fresh connection per use. Autocommit: transactions are explicit BEGIN/COMMIT, like SQLite."""
        raw = self._psycopg.connect(self.url, autocommit=True, row_factory=self._dict_row)  # ty: ignore[invalid-argument-type]  # psycopg row_factory overloads are not resolved by ty 0.0.111
        try:
            yield _Conn(raw)
        finally:
            raw.close()

    @staticmethod
    def begin(conn) -> None:
        conn.execute("BEGIN")

    @staticmethod
    def commit(conn) -> None:
        conn.execute("COMMIT")

    @staticmethod
    def rollback(conn) -> None:
        conn.execute("ROLLBACK")

    def migrate(self, conn) -> None:
        self.begin(conn)
        try:
            conn.execute(f"SELECT pg_advisory_xact_lock({_MIGRATION_LOCK})")
            conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
            version = row["v"] or 0
            for n, script in enumerate(MIGRATIONS[version:], start=version + 1):
                conn.execute(script)
                conn.execute("DELETE FROM schema_version")
                conn.execute("INSERT INTO schema_version (version) VALUES (?)", (n,))
        except BaseException:
            self.rollback(conn)
            raise
        self.commit(conn)

    @staticmethod
    def dump_json(value: dict) -> str:
        return json.dumps(value, sort_keys=True)

    @staticmethod
    def load_json(value):
        return json.loads(value) if isinstance(value, str) else value  # psycopg already decodes JSONB

    @staticmethod
    def json_int(column: str, key: str) -> str:
        return f"CAST({column}->>'{key}' AS BIGINT)"

    @staticmethod
    def json_float(column: str, key: str) -> str:
        return f"CAST({column}->>'{key}' AS DOUBLE PRECISION)"

    @staticmethod
    def json_bool(column: str, key: str) -> str:
        return f"COALESCE(CAST(CAST({column}->>'{key}' AS BOOLEAN) AS INTEGER), 0)"

    @staticmethod
    def seconds_between(start: str, end: str) -> str:
        return f"EXTRACT(EPOCH FROM (CAST({end} AS TIMESTAMPTZ) - CAST({start} AS TIMESTAMPTZ)))"
