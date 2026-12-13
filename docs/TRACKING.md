# Experiment tracking: MAEF to MLflow

Status: Design, proposed (T.1, maef#428). Not implemented. Awaiting owner review.

Written on branch `docs/tracking-design`. Claims about MAEF's current behaviour were checked against the code at this
branch. Claims about MLflow were checked on 2026-12-13 against three MLflow docs pages (listed under Sources). Items
that were not checked are marked **unconfirmed**. Nothing in this document is built.

## Summary

- MAEF keeps its own record of every run in the ledger (SQLite or Postgres). Experiments, runs, scores, reports and
  artifacts already live there. MLflow is a place to look at them, not the source of truth.
- Recommendation: a post-hoc sync from the ledger, `maef track sync`, not a live push from the worker.
- The sync talks to MLflow's REST API and its OTLP endpoint with the standard library, as `otel.py` already does for
  OTLP. So the core install gets no new dependency.
- The sync is idempotent. It keeps a local `tracker_sync` table so a re-run skips what is unchanged.
- An optional `[tracking] auto_sync = true` runs a best-effort sync when an experiment finishes. A failed sync logs a
  warning and the next sync catches up. Runs never wait for, or fail because of, a tracker.
- Follow-up work: T.2 (maef#436) becomes trace export over OTLP from the ledger, plus a local MLflow dev setup. T.3
  (maef#458) becomes `maef track sync` with the MLflow REST sink and the `tracker_sync` state.
- Open questions are at the end. The main one is whether the REST surface is enough without the `mlflow` package.
  That needs a live server, and the homelab MLflow is normally off.

## Constraints

- **Offline-first.** The owner's MLflow server is often off. Everything must work with no tracker running.
- **Runs never fail or block because a tracker is down.** No tracker call sits on the run path.
- **No tracker dependency in the core install.** Today the core dependencies are `fastapi`, `uvicorn`, `pydantic` and
  `pyyaml` (`pyproject.toml`). MLflow stays out of them.
- **Re-sync is idempotent.** Running the sync twice must not create duplicate runs, metrics or artifacts.
- **Transcripts are opt-in.** A transcript leaves the machine only when the owner asks for it, and only when the run
  recorded one.

## What MAEF has today

Each point was checked in the code at this branch.

- **Ledger.** SQLite is the default store. Schema changes are numbered migrations in `_sql_sqlite.py`
  (`PRAGMA user_version`). A Postgres dialect exists too (`_sql_postgres.py`), so any new table needs a migration in
  both.
- **Runs.** `RunRecord` (`models.py`) has `id`, `kind` (`agent` or `decision`), `status` (`admitted`, `leased`,
  `running`, `succeeded`, `failed`, `cancelled`), `agent_id`, `git_rev`, `dirty`, `definition_digest`,
  `profile_digest`, `effective_budget`, `tokens_used`, `terminal_reason`, `created_at`, `finished_at`,
  `manifest_digest`, `variant`, `experiment`, `served_consistent` and `served_values`. `ending` is computed from
  `terminal_reason` (`endings.py`): `agent` or `infrastructure`. `RunDetail` adds the event list.
- **Standalone runs.** `RunRecord.experiment` is None for an ordinary run.
- **Experiments.** `ExperimentRecord` has `id`, `spec_id`, `question`, `spec_digest`, `git_rev`, `created_by`,
  `created_at`, `status` (`planned`, `running`, `stopped`, `finished`), `stop_reason`, `shuffle_seed`, `ceiling_usd`,
  `arms` and `counts`. The `experiments` table has the same fields. The digest field is `spec_digest`.
- **Slots.** `experiment_slots` holds one row per (arm, seed, noise, repeat, attempt). `ExperimentSlot` has `state`
  (`planned`, `submitted`, `abandoned`), `run_id` and `run_status`. Retries of infrastructure losses create a new
  `attempt`.
- **Scores.** `run_scores` holds (run, metric, version) with `value`, `error`, `scored_at` and `note`. `note` is the
  reason a metric is not applicable. `experiment_scores` is an older, per-experiment store for grader results.
- **Metric registry.** `scoring/registry.py` defines `MetricDef` with `name`, `version` (an integer from 1), `group`
  (`outcome`, `process`, `efficiency`, `safety`), `unit`, `higher_is_better` and `fn`. A changed metric is a new
  version; old scores stay. `NotApplicable(note)` stores `value=None` with the note. Other errors are stored as
  `error`, capped at 500 characters. Metric names are lowercase with underscores (`NAME_RE`). Examples in
  `scoring/builtin.py`: `success`, `hidden_pass_rate` (its v1 is kept as `hidden_pass_rate_v1`), `test_runs`,
  `tokens_total`, `tokens_input`, `tokens_output`, `cost_usd`, `turns`, `blocked_commands`.
- **Verdicts.** `experiments/stats.py` gives `better`, `worse`, `higher`, `lower`, `within_noise` and
  `insufficient_data`, with a `verdict_reason` for the non-directional ones. `within_noise` is not an equivalence test
  (see `docs/STATISTICS.md`).
- **Reports.** `experiments/report.py` builds an `ExperimentReport` with `build_report`. `store_report` writes two
  formats, `json` (`application/json`) and `md` (`text/markdown`), as artifacts. The `experiment_reports` table records
  each format's artifact digest and content digest. The CLI is `maef experiment report`.
- **Run manifest.** Every agent run writes `run-manifest.json` before its first model call (`CONTRACTS.md`, "Run
  manifest"). The manifest's digest is stored as `runs.manifest_digest`.
- **Transcript.** The worker writes `transcript.jsonl` (`text/plain`) only when `MAEF_RECORD_TRANSCRIPT` is `1`, `true`
  or `yes` (`worker.py`; `CONTRACTS.md`, "Transcript artifact (`transcript.jsonl`, opt-in)").
- **Traces.** `otel.py` is stdlib OTLP/HTTP JSON. `trace_id_for(run_id)` is the first 32 hex characters of a sha256
  over `maef:trace:<run_id>`. `span_id_for(run_id, key)` is 16 hex characters over `maef:span:<run_id>:<key>`. So the
  same run always gets the same ids. `run_to_spans(run)` maps the ledger events to one root span `maef.run` (kind
  `invoke_agent`), a child per model turn (`chat`), per tool call (`execute_tool`), and per sandbox and MCP server.
  Spans carry sizes and identifiers, never prompt or tool content. `OtlpHttpExporter` posts to `{endpoint}/v1/traces`.
  Its headers come from a credential reference (`env:NAME`). `export_pending` exports each terminal run once and
  records it in `otel_exports`. The background exporter is turned on by `MAEF_OTLP_ENDPOINT`.
- **Trace attribute names.** `SEMCONV = "gen_ai-1.37"`. The code uses `gen_ai.operation.name`,
  `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, the
  cache token fields and `gen_ai.tool.name`. The provider goes in `maef.provider`, not `gen_ai.provider.name`.
- **Manual OTLP export.** `maef otel export --endpoint URL [--since ISO] [--run ID]` is in `cli.py`. It reads through
  `MaefClient`, so it needs a token with read access. The exporter has one fixed header set, so it cannot send a
  different `x-mlflow-experiment-id` per experiment today.
- **Config.** `maef.toml` is only a project marker (`project.py`, `MARKER`). The code reads no keys from it. There
  is no `tomllib` use, and no `tracking` setting. A `[tracking]` section would be the first.
- **Tracker code.** None. A search of `apps/`, `packages/` and `tests/` finds no MLflow code. `CONTRACTS.md` lists
  "Upload to MLflow (maef#458)" under "Not implemented yet".

## Mapping: MAEF to MLflow

| MAEF concept | MLflow target | Notes |
|---|---|---|
| Experiment | MLflow experiment `maef/<experiment_id>` | Tags `maef.experiment_id` and `maef.spec_digest`. Name prefix from config. |
| Experiment result | One parent run per experiment, the "summary" run | Holds the report artifacts, comparison metrics and verdict tags (see below). |
| Standalone run | MLflow experiment `maef/runs` | For runs with no experiment. |
| Run (experiment slot) | Child run of the summary run (tag `mlflow.parentRunId`) | Name `<arm>/s<seed>/n<noise>/r<repeat>`. Standalone runs get a flat run. |
| Run identity and state | Run tags | `maef.run_id`, `maef.arm`, `maef.seed`, `maef.noise`, `maef.repeat`, `maef.attempt`, `maef.status`, `maef.terminal_reason`, `maef.ending` (`agent` or `infrastructure`), `maef.served_consistent`. |
| Run times | Run start and end | Taken from the ledger (`created_at`, `finished_at`). |
| Factor values and digests | Run params, written once | Agent ref, variant, `model_profile`, `model_id`, `reasoning_effort` and other sent `runtime.model` settings, `skills_mode`, `harness`, `manifest_digest`, `definition_digest`. |
| Registry metric | Metric `<name>.v<version>` at step 0 | Timestamp is the run's end time in ms. Example: `hidden_pass_rate.v2`. Not applicable or None values are not logged. A short note goes in a tag. Tokens and cost are metrics too. |
| Comparison result | Metrics on the summary run: `cmp.<metric>.<arm>_vs_<baseline>.diff`, `.ci_low`, `.ci_high` | Verdicts go in tags on the summary run. |
| Report | Summary-run artifacts `report.md` and `report.json` | The same bytes as `store_report`, checked against the `experiment_reports` digests. |
| Manifest | Artifact `maef/manifest.json` on the run | Copy of `run-manifest.json`. |
| Transcript | Artifact `maef/transcript.jsonl` | Only with `--include-transcripts`, and only when the run recorded one. Never upload what was not recorded. |
| Spans | MLflow traces, sent with OTLP/HTTP to `POST <tracking_uri>/v1/traces` | Header `x-mlflow-experiment-id`. Built by `otel.py` from the ledger. See "Traces" below. |

Params are written once. If the stored `manifest_digest` of a run differs from the one already in MLflow on a later
sync, the sync reports an error. The run's conditions changed after it was recorded, which should not happen.

The summary run is an open question (question 4). Without it, the experiment result lives only as experiment tags and
artifacts.

### Traces

- MLflow's ingest page says trace ingestion needs MLflow 3.6.0 or later and a SQL backend store. Gzip payloads need
  3.7.0 or later. Only OTLP/HTTP is supported; gRPC is not.
- The ingest page says the experiment is chosen by the `x-mlflow-experiment-id` header.
- The attribute-mapping page maps `gen_ai.operation.name` (chat, execute_tool) to span types,
  `gen_ai.usage.input_tokens` and `gen_ai.usage.output_tokens` to token counts, the cache fields to cache counts,
  `gen_ai.request.model` and `gen_ai.response.model` to `mlflow.llm.model`, and `gen_ai.provider.name` to
  `mlflow.llm.provider`. It does not mention `gen_ai.tool.name`. Tool arguments and results map to span inputs and
  outputs, and MAEF does not send those (it sends sizes only).
- Change needed in `otel.py` for MLflow: also write `gen_ai.provider.name`, which MLflow maps to its provider field.
  Keep `maef.provider` for MAEF's own use.
- **Unconfirmed:** how an OTLP-ingested trace links to a run. The ingest page does not say. The client reference page
  mentions a `link_traces_to_run` call with a limit of 100 traces, but I did not read its signature. Either that call,
  or a `maef.run_id` span attribute plus a search, could link them. Test both on a live server.
- **Unconfirmed:** whether backdated start and end timestamps are kept. The ingest page does not say.
- **Unconfirmed:** whether a trace sent again with the same trace id is merged, replaced or rejected. The deterministic
  ids in `otel.py` are meant to make re-sends detectable, but MLflow's behaviour is not documented on these pages.

## Transport: REST, not the `mlflow` package

The `mlflow` package is about 1 GB, and `mlflow-tracing` does not cover run APIs. So the sink uses the REST API under
`/api/2.0/mlflow/` and the OTLP endpoint, with `urllib` from the standard library. This follows `otel.py`.

What the MLflow client reference page says (checked 2026-12-13):

- `create_run` takes `experiment_id`, `start_time`, `tags` and `run_name`. It has no client-chosen run id. So the sink
  has to search for an existing run by tag before it creates one.
- `log_param`: keys up to 250 characters, values up to 6000 characters.
- `log_metric`: keys up to 250 characters, values up to 5000 characters.
- `log_batch` raises `MlflowException` on errors. The page gives no batch size limit.
- `log_artifact` takes a local file path, not bytes. Uploading bytes over REST needs a different route. This is open
  question 1.
- `search_runs` takes `filter_string`. The page does not show the tag filter syntax, so the search for `maef.run_id`
  is **unconfirmed**.
- **Unconfirmed:** whether a param can be overwritten. The page does not say. The sink should not rely on overwrite
  either way; the design above writes each param once.

If the REST surface is not enough, the fallback is an optional extra, `maef[mlflow]`, which pulls in the `mlflow`
package. It stays out of the core install.

## Idempotency

- MLflow runs have no client-chosen ids. The sink upserts by searching for the tag `maef.run_id` within the experiment,
  and creates the run only when nothing matches.
- A local `tracker_sync` table in the ledger records what has been sent:

  | Column | Meaning |
  |---|---|
  | `tracker` | Sink name, for example `mlflow` |
  | `kind` | `experiment`, `run`, `metric`, `artifact` or `trace` |
  | `maef_id` | The MAEF id (experiment id, run id, or a metric key such as `hidden_pass_rate.v2`) |
  | `remote_id` | The MLflow id returned by the sink |
  | `content_digest` | Digest of what was sent, so an unchanged object is skipped |
  | `synced_at` | Timestamp |

  The primary key would be (`tracker`, `kind`, `maef_id`). Proposed, not built.
- A re-sync skips objects whose `content_digest` is unchanged. It sends only what changed, for example a metric
  version scored again.
- An interrupted sync resumes: each object is recorded after it is sent, so the next run starts where the last one
  stopped.
- Re-scoring with a new metric version adds new keys (`name.v2` next to `name.v1`). It never overwrites an old key.

## Interface

The sink is a Protocol. MLflow is the first implementation. Other trackers declare what they can take, and the sync
skips what a tracker cannot take.

```text
class TrackerSink(Protocol):
    name: str
    def check(self) -> TrackerStatus: ...                     # reachable? version? capabilities
    def ensure_experiment(self, exp: ExperimentRecord) -> str: ...   # remote id
    def upsert_run(self, run: RunSyncRecord, parent: str | None) -> str: ...
    def log_metrics(self, remote_run: str, metrics: list[MetricPoint]) -> None: ...
    def log_artifact(self, remote_run: str, path: str, data: bytes, mime: str) -> None: ...
    def send_traces(self, exp_remote: str, spans: list[Span]) -> None: ...   # optional capability
```

- `check` runs first. If it fails, the command stops with exit code 1 and changes nothing locally.
- `send_traces` is optional. A sink without it is skipped for traces.
- Later sinks (W&B, Langfuse, Phoenix) declare their capabilities in `TrackerStatus`. Nothing here is designed for them
  beyond that.

## Command

```text
maef track sync [--experiment ID ...] [--since DATE] [--tracker mlflow]
                [--include-transcripts] [--dry-run]
```

- With no `--experiment`, every experiment and standalone run is synced.
- `--dry-run` prints what would be sent, using `tracker_sync` for the comparison. It calls `check` and reads the
  tracker, but writes nothing to it or to the ledger.
- `--include-transcripts` is also set by `include_transcripts = true` in config. It does nothing for runs that
  recorded no transcript.

## Configuration

Environment (never logged; credentials are never stored in the ledger):

- `MLFLOW_TRACKING_URI`.
- `MLFLOW_TRACKING_TOKEN`, or `MLFLOW_TRACKING_USERNAME` with `MLFLOW_TRACKING_PASSWORD`.

These names follow MLflow's own. The code does not read them yet.

`maef.toml`:

```toml
[tracking]
tracker = "mlflow"
uri = "http://..."
auto_sync = false
include_transcripts = false
experiment_prefix = "maef/"
```

Environment overrides the file. The env var names above are the ones the code reads, once it has a config reader.

Timeouts are short (10 seconds), with no long retries in the CLI. An unreachable tracker gives exit code 1 and a clear
message, and changes nothing locally.

`auto_sync` runs the same sync when an experiment reaches `finished`. A failure is logged as a warning, and the run's
result is not changed. The next `maef track sync` catches up.

## Sequence

```text
user        CLI: maef track sync      ledger                 MLflow sink
 |  run ---------->|                     |                        |
 |                 |-- read experiments, runs, scores, ---------->|
 |                 |   artifacts, tracker_sync                    |
 |                 |-- check ---------------------------------------->| reachable? version?
 |                 |<-------------------------------------------------|
 |                 |-- ensure_experiment ------------------------------>| experiment + summary run
 |                 |-- per run:                                        |
 |                 |     upsert_run, log_metrics, log_artifact,        |
 |                 |     send_traces (if capable)  -------------------->|
 |                 |-- write tracker_sync rows -->|                    |
 |<-- summary -----|                     |                        |
```

## Effect on follow-up tasks

- **T.2 (maef#436)** becomes "trace export to MLflow over OTLP from the ledger (post-hoc), plus a local MLflow dev setup
  with a SQL backend". `maef otel export` already exists, so T.2 mostly needs a per-experiment header and the
  `gen_ai.provider.name` change.
- **T.3 (maef#458)** becomes "`maef track sync` with the MLflow REST sink and the `tracker_sync` state".
- **A.8** (MLflow prompt-registry bridge) is unchanged. It is out of scope here.

Notes for A.8, not designed here: prompt versions are immutable and aliases are mutable, so a bridge should pin
versions. Skill text containing `{{ }}` or Jinja needs escaping. The MLflow Skill Registry is experimental in 3.18
(**unconfirmed**; not checked).

Scores per trace (a later item): MLflow feedback or assessments with source CODE carrying the registry metric.

## Open questions

1. Does the REST API suffice without the `mlflow` package? In particular: batch size limits, and uploading artifact
   bytes through the artifact proxy. Verify on a live server.
2. How do OTLP-ingested traces link to runs (`link_traces_to_run`, or a `maef.run_id` attribute and a search), and are
   backdated timestamps kept? Verify on a live server. The homelab MLflow is normally off, so the owner must start it.
3. Can params be overwritten? The client page does not say. The design writes each param once, so this may not
   matter.
4. Should there be a parent "summary" run, or should experiment results live as experiment tags and artifacts only?
5. Should the sync also run on the API server, for teams, or only from the CLI? Today `maef otel export` goes through
   the API client, which needs a read token. A ledger-direct sync would not.

## Sources

MLflow docs, read on 2026-12-13 with a text fetch:

- https://mlflow.org/docs/latest/genai/tracing/opentelemetry/ingest/ (endpoint, header, version floor, SQL backend)
- https://mlflow.org/docs/latest/genai/tracing/opentelemetry/attribute-mapping/ (gen_ai attribute mapping)
- https://mlflow.org/docs/latest/api_reference/python_api/mlflow.client.html (client methods, limits)

Not read, so **unconfirmed**: https://mlflow.org/releases (the 3.18.0 release date given as 2 Nov 2026 is the owner's
figure); https://mlflow.org/docs/latest/ml/tracking/tracking-api/;
https://mlflow.org/docs/latest/genai/prompt-registry/;
https://mlflow.org/docs/latest/genai/assessments/feedback/;
https://mlflow.org/docs/latest/genai/tracing/lightweight-sdk/;
https://mlflow.org/docs/latest/api_reference/python_api/mlflow.environment_variables.html.

MAEF sources: `apps/api/maef_api/otel.py`, `models.py`, `_sql_sqlite.py`, `experiments/report.py`, `experiments/stats.py`,
`scoring/registry.py`, `scoring/builtin.py`, `worker.py`, `project.py`, `cli.py`, `pyproject.toml`,
`packages/contracts/CONTRACTS.md`, `docs/STATISTICS.md`, `docs/HARNESS_SENSITIVITY.md`.

## Verification notes

- MAEF claims were checked against the files above at this branch. Each claim that names a field, table, env var or
  file was matched to its definition.
- MLflow claims marked as checked were read from the pages above. Everything else is marked unconfirmed.
- The sequence and tables describe proposed behaviour. None of it is in the code.
