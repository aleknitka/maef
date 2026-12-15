# Proposed versioned contracts

## AgentDefinition (implemented v1alpha1)
`schema_version`, `id`, `version`, `display_name`, `description`, `capabilities[]`, `instructions` path, `skills[]` paths, `tools[]` built-in tool names (`current_time`, `read_agent_file`; unknown names fail `Definitions.resolve`), `mcp_servers[]` logical IDs, `runtime` (kind, model_profile, sandbox_profile), `budget` and `outputs[]`.

### runtime.model (implemented, phase 2.4)

`agent.yaml` may set the request settings of the agent's model calls under `runtime.model`. The model profile still
chooses the endpoint; these settings only change what each request carries. Code: `models.py` (`ModelSettings`,
`Runtime.model`, `RuntimeOverlay.model`, `MODEL_SETTING_NAMES`, `RESERVED_REQUEST_KEYS`), `model_settings.py`
(`resolve`, `settings_problems`, `rejected_settings`), the three adapters, `variants.py`, `harness.py` and `lint.py`.

```yaml
runtime:
  model_profile: local-default
  model:
    temperature: 0.2
    top_p: 0.9
    max_output_tokens: 1024    # may lower the profile cap, never raise it
    seed: 7
    optional: [seed]           # Anthropic and Bedrock cannot send seed: ignored there, not refused
```

Wire names, per adapter (`unsupported` means the setting is refused unless it is in `optional`):

| Setting | OpenAI-compatible | Anthropic | Amazon Bedrock |
|---|---|---|---|
| `max_output_tokens` | `max_tokens` or `max_completion_tokens` (the endpoint's `token_param`) | `max_tokens` | `inferenceConfig.maxTokens` |
| `temperature` | `temperature` | `temperature` | `inferenceConfig.temperature` |
| `top_p` | `top_p` | `top_p` | `inferenceConfig.topP` |
| `reasoning_effort` | `reasoning_effort` | unsupported | unsupported |
| `seed` | `seed` | unsupported | unsupported |
| `extra.<key>` | `<key>`, top level | `<key>`, top level | `additionalModelRequestFields.<key>` |

Rules:

- **Narrowing.** `max_output_tokens` may not exceed the profile's `max_output_tokens`; a larger value is refused when
  the definition is pinned for a run (`Definitions.resolve`) and by `maef lint`. The budget reservation keeps the
  profile cap, so a lower agent value only lowers what the request carries. The other settings have no profile value to bound. An agent's `reasoning_effort` replaces the
  profile endpoint's `reasoning_effort` on OpenAI-compatible endpoints.
- **Unset.** A setting that is not set is not sent. `max_output_tokens` is always sent: the profile cap when the agent
  does not set it. Without a `runtime.model` block, the request carries only the profile's own settings.
- **Unsupported.** A typed setting the profile's adapter cannot send is refused when the definition is pinned for a
  run and by lint, unless it is listed in `optional`. Then it is never sent and its status is
  `ignored`. The three chat adapters always send `extra`
  keys, so `optional` has no effect on `extra` there. On any other endpoint kind, an `extra` key is unsupported in
  the same way.
- **`optional`.** Lists typed settings or `extra` keys, each at most once. It cannot name `max_output_tokens`. It
  allows a run to ignore an unsupported setting, and to drop one the provider rejects (next rule).
- **`extra`.** Merged into the request body under its own key. It may not use a key in `RESERVED_REQUEST_KEYS`: the
  five typed names, or a key the adapters own (`model`, `messages`, `system`, `tools`, `tool_choice`, `stream`,
  `stream_options`, `provider`, `max_tokens`, `max_completion_tokens`, `modelId`, `inferenceConfig`, `toolConfig`,
  `additionalModelRequestFields`). A collision is refused when the definition is parsed.
- **Rejected at run time.** A provider answer that is a client error other than 401, 403, 408 or 429 and whose text
  contains, as a whole word, the wire name (or its last dotted part) of a setting the agent sent, names that setting.
  The text is used only for this match and is never recorded. Then:
  - if every named setting is optional, each is dropped for the rest of the run, a `model.setting_dropped` event
    `{turn, setting, wire_name}` is written for each, and the same turn is resent. The failed call is not counted in
    usage;
  - if any named setting is not optional, a `model.error` event with `code: "setting_rejected"`, `setting` and
    `wire_name` is written, and the run ends `failed` with `setting_rejected`;
  - if no agent setting is named, the failure is a `provider_error`, as before.
- **Endings.** `setting_rejected` is a configuration ending (`endings.py`): a fault in the definition, not the agent's
  result, so it is not scored. The experiment scheduler never retries it (see "Retries and abandonment").
- **Variants.** In a variant, `runtime.model` merges field by field: a field the variant sets replaces the base's, and
  `null` unsets it. `extra` and `optional` are replaced whole. The merged settings are validated again, so an
  `optional` name must still be a typed setting or a key of the merged `extra`; otherwise the variant is refused as
  `invalid_variant`. `maef lint` checks every variant.
- **Events and manifest.** The `run.settings` event is written once per run that sets `runtime.model`, after the last
  model call. It gives each setting the agent set, its final status (`sent`, `ignored` or `rejected`), value and wire
  name. The manifest's `settings` section lists every typed setting and every `extra` key with status `sent`,
  `unset` or `ignored`. It never shows `rejected`, because the manifest is written before the first call (see "Run
  manifest" below).

### Request builders and `maef agent render` (implemented, phase 2.7)

Each HTTP adapter (`openai_compatible.py`, `anthropic.py`, `bedrock.py`) has a pure `build_request`: it returns the
exact JSON body of one model call, with no credentials and no network. `converse()` sends that body, and
`maef agent render` (`render.py`) prints it. Both use the same function, so render cannot drift from what is sent.

`maef agent render AGENT[@VARIANT] --overrides FILE.yaml` renders with an inline overlay applied after the variant. The
file holds the fields of a variant. The output is the request a run with that overlay would send. A file that is not a
valid overlay exits 1, with an error that names `--overrides`.

### runtime.skills_mode and runtime.tool_limits (implemented, phase 2.5)

Two `runtime` fields change what the agent's prompt and built-in tools carry. Code: `models.py` (`SkillsMode`,
`ToolLimits`, `Runtime`, `RuntimeOverlay`), `definitions.py` (`PinnedDefinition.system_prompt`,
`skills_inline_problems`), `tools.py` (`effective_tool_limits`, `tool_limit_problems`, `cap_text`,
`BuiltinTools(limits=)`), `variants.py`, `manifest.py` and `lint.py`.

```yaml
runtime:
  skills_mode: inline          # on_demand (the default) or inline
  tool_limits:
    exec_timeout_s: 10         # seconds one run_command may take
    max_result_bytes: 8192     # bytes of one built-in tool result the model sees; at least 1024
```

**`skills_mode`.**

- `on_demand` (the default): the system prompt is exactly `instructions`. The skills are listed in `skills` and read
  with `read_agent_file`.
- `inline`: the system prompt is `instructions`, then one block per file in `skills`, sorted by path:

  ```
  <skill path="skills/x/SKILL.md">
  ...file text...
  </skill>
  ```

  A blank line separates the instructions from the first block, and one blank line separates each block from the next.
- Only the files listed in `skills` are rendered. Each is a pinned file, so what the model sees is what was digested.
- The file text is inserted unmodified and is not escaped: a skill file that contains `</skill>` closes its block early.
- The instructions and every inline skill file must be UTF-8. Pinning refuses an inline skill file that is not, and
  `maef lint` reports it. Instructions that are not UTF-8 are refused in either mode.
- `read_agent_file` stays available in both modes.

**`tool_limits`.**

- Each field can only narrow the harness-wide limit: `exec_timeout_s` at most `tools.DEFAULT_EXEC_TIMEOUT` (30 s), and
  `max_result_bytes` at most `tools.MAX_RESULT_BYTES` (32 KiB). A larger value is refused when the definition is pinned
  and by `maef lint`.
- `max_result_bytes` has a floor of 1024. A smaller value is refused at load. `exec_timeout_s` must be greater than 0.
- A field that is unset (or null) keeps the harness-wide limit.
- The result cap applies to every result of `run_command`, `read_agent_file` and `current_time`. A longer result is cut
  to the cap and `\n[truncated]` is appended. Each stream of a `run_command` result is capped separately, at the smaller
  of 12 KiB and half the cap less 256 bytes, so the JSON stays valid. The JSON then carries `truncated` and `note`.
- The cap does not apply to MCP tool results, and the gateway's own 100 KiB cap (`gateway.py`) is unchanged.
- The exec timeout of a `run_command` is the smaller of `exec_timeout_s` and the time left before the run's deadline.
  The run's deadline therefore caps every command. When no time is left, the call returns `duration_exhausted`.

**Variants.** `skills_mode` in a variant replaces the base value. `tool_limits` merges field by field, as
`runtime.model` does: a field the variant sets replaces the base's, and `null` unsets it. Lint checks each variant's
effective definition, so experiment arms such as `agent@inline` and `agent@on-demand` are checked before a run.

**Manifest.** `conditions.harness` records the effective values, whether or not the agent sets them:
`skills_mode` (`on_demand` by default), `exec_timeout_seconds` (30.0 by default) and `max_tool_result_bytes` (32768 by
default). `conditions.prompt.system` is the system prompt exactly as sent, so an inline run's digest covers the skill
text. A run that uses the defaults keeps the digest it had before this change.

## ModelEndpointProfile (implemented v1alpha1)
One file per profile in `model-profiles/<id>.yaml` (gitignored: profiles are local, per-machine configuration), served at `GET /api/v1/model-profiles[/{id}]`. Fields: `schema_version`, `id`, `version`, `display_name`, `vendor`, `api_dialect` (`bedrock-converse`, `openai-compatible`, `anthropic`, `cli-adapter`), `endpoint` (`kind: amazon-bedrock`, `region`, `model_id`, `routing`: `in-region` | `geo` | `global`), `credential_ref` (a reference such as `aws:default-chain`, never a secret), `capabilities` (`input_modalities[]`, `streaming`), `timeout_seconds`, `max_retries`, `pricing` (optional, see Experiment cost guard), `provider_pin` (optional `{order, allow_fallbacks}`, see
"Provider pin checking" under Served model). Unknown fields are rejected so a stray `api_key` cannot be committed into a profile.

## TaskSubmission (preview implemented)
`agent_id`, `instruction`, optional `budget`, optional `overrides` (an inline variant overlay, see "Inline overrides on runs"). Optional `agent_revision` (40-hex commit sha, or a branch/tag name resolved to a sha at submit time; see Definition authoring). Future: `context_refs`, `artifact_targets`, `priority`, `idempotency_key`, `approval_policy`, `worker_class`.

## WorkerRegistration (credentials implemented in step 11; the rest planned)
Implemented: a worker is identified by its credential (see "Auth and audit"). Planned fields:
`worker_id`, `worker_version`, `architecture`, `capabilities[]`, `sandbox_profiles[]`, `capacity`, `heartbeat_interval_seconds`.

## ExecutionLease (implemented subset)
Implemented: `run_id`, `fencing_token`, `expires_at` (unix seconds) and `task` {`instruction`, `budget`, `reserved_tokens`, `pinned` (the PinnedDefinition incl. `definition_bytes` and base64 `files`)}. Never carries credentials. Planned fields:
`lease_id`, `fencing_token`, `run_id`, `expires_at`, `agent_git_revision`, `definition_digest`, `approved_policy_digest`, `runtime_profile`, `budget_reservation_id`, `scoped_credential_refs`.

## ExecutionEvent (planned)
`run_id`, `seq`, `event_type`, `timestamp`, `trace_id`, `payload` (typed by event type).

## ResultManifest (planned)
`run_id`, `status`, `agent_revision`, `model_endpoint_profile_revision`, `tool_versions`, `context_digests`, `usage`, `cost_provenance`, `artifacts` (URI, digest, MIME, size), `git_branch`, `git_commit`, `validation_results`, `failure_reason`.

## Compatibility policy
Schemas carry explicit API versions. Unknown fields should be rejected on security-critical command contracts; preserve backward compatibility for at least one minor release once public. Worker/controller capability negotiation must prevent unsupported policy downgrades.


### components (implemented, A.1)
Optional `components[]` on `agent.yaml`: `<kind>/<name>@<1.2.3 | ^1.2.3 | ~1.2.3 | sha256:hex>` or a project-relative path to a
component folder (no `..`, no symlinks, inside the project). Omitted from the serialised definition when empty, so
existing definitions keep their digests. Kinds: skill, prompt, plugin, mcp-server, model-profile, sandbox-profile. The
component format, the tree digest ("maef tree digest v1") and the search path are in docs/COMPONENTS.md; code in
`components.py`. The run manifest section `conditions.agent.components[]` has `kind`, `name`, `version`, `digest`
(`sha256:<hex>`), `source` and `path` (omitted when there is none); the whole section is omitted when the agent lists no
components. `PinnedDefinition.components` holds the same records (plus `provides`), and the component files are in `files`
under `components/<kind>/<name>/`.

## OCI artifacts for components and agents (implemented, A.4)
`maef push <path> <registry>/<repo>:<tag>` stores a component folder (or an agent folder, or its `agent.yaml`) as an OCI artifact in any distribution-spec 1.1 registry; `maef pull <ref> [--dest DIR] [--root DIR] [--cache DIR]` verifies it and writes it back. Code in `oci.py`; the design (why a registry, aliases, referrers, plan/apply) is docs/AGENTS_AS_CODE.md section 4.
- **Manifest:** OCI image manifest v1 (`application/vnd.oci.image.manifest.v1+json`), `artifactType application/vnd.maef.<kind>.v1` (kind: skill, prompt, plugin, mcp-server, model-profile, sandbox-profile, agent), `config` the empty descriptor (`application/vnd.oci.empty.v1+json`, `sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a`, 2 bytes), canonical JSON (sorted keys, no whitespace).
- **Layers:** directory kinds are one tar+gzip of the folder (`application/vnd.maef.tree.v1.tar+gzip`; sorted entries, mtime 0, uid/gid 0, no owner names or xattrs), titled `<name>-<version>.tar.gz`; YAML kinds are one `application/yaml` layer per file, titled with the file name. An agent's layers are `agent.yaml` (`application/yaml`) and `maef.lock.fragment.json` (`application/vnd.maef.lock-fragment.v1+json`).
- **Annotations:** `org.opencontainers.image.title` (name), `.version`, `.created` (RFC 3339 UTC), `.source` and `.revision` (git origin URL and HEAD, only when the path is in a git repository), `dev.maef.kind`, and `dev.maef.digest` (the component digest; for an agent, sha256 over the two layers as `<name>\0<len>\0<bytes>`). A pull recomputes it and refuses a mismatch.
- **Lock fragment:** `{"version": 1, "components": [{"ref", "kind", "name", "version", "digest", "path", "reference", "manifest"}]}`: the reference as written, the content digest, and where the component was pushed (`<repo>/<kind>/<name>:<version>`) with its manifest digest.
- **Tags are immutable:** pushing other content to an existing tag is refused; the same content is a no-op.
- **Auth:** `$REGISTRY_AUTH_FILE`, `~/.docker/config.json`, `$XDG_RUNTIME_DIR/containers/auth.json`, `~/.config/containers/auth.json`; `auths` entries (`auth`, `username`/`password`, `identitytoken`), where a key may be `https://host/v1/`. Credential helpers (`credHelpers`, `credsStore`) are refused. Secrets are never written to a manifest or a lock fragment.
- **Cache:** blobs under `<cache>/blobs/sha256/<hex>`, where `<cache>` is `$MAEF_CACHE_DIR`, else `$XDG_CACHE_HOME/maef/oci`, else `~/.cache/maef/oci`; every read and write is verified against its digest.
- **Aliases (A.6):** a movable tag `alias.<name>` in the same repository, pointing at a manifest. An alias-move record is `{alias, from_digest, to_digest, experiment_id, report_digest, verdict, forced, reason, actor, at, repository, agent}`, media type `application/vnd.maef.alias-move.v1+json`; the experiment report is attached with `application/vnd.maef.experiment-report.v1+json`. Both are referrers: a manifest with `subject` (the target's descriptor), pushed under the tag `sha256-<hex>` of its own digest. The ledger keeps each move in `alias_moves` (append-only by use: `ts, agent, alias, repository, from_digest, to_digest, experiment_id, report_digest, verdict, forced, reason, actor`).
- **Plugins as a factor (2.9):** a plugin is a `plugin` component (`components: [plugin/<name>@...]`), and `Variant.components` may drop or re-pin one the base agent declares, never add one. Its contributions are recorded in `ResolvedComponent.contributes[]` (`skill:<path>`, `mcp:<id>@<version>`, `prompt:<path>`, `hooks`; omitted when empty, so other records are unchanged); `arm_factors` has a `plugins` factor (`[ref, digest]` per plugin) and `skills`/`mcp_servers` exclude the plugin contributions, so an ablation with `fixed: [instructions, skills, mcp_servers]` is valid. `maef plugin import <path> [--name --version --map SERVER=ID@VERSION --dry-run]` copies a Claude Code plugin to `plugins/<name>/` and writes its `component.yaml`.
- **Plan, apply and state (A.3):** a plan document is canonical JSON `{"version": 1, "created_at", "registry" (or null), "items": [...]}`; an item has `address` (`component/<kind>/<name>` or `agent/<id>`), `type`, `kind`, `name`, `version`, `digest`, `action` (`create|update|remove|unchanged|conflict`), and when known `reference`, `manifest_digest` (the registry manifest seen at plan time), `old_version`, `old_digest`, `uses` and `caused_by` (agents). The ledger table `artifact_state(address PRIMARY KEY, kind, name, version, digest, manifest_digest, reference, updated_at)` records what was published; `maef apply` refuses a plan whose recorded `manifest_digest` no longer matches the registry.
- **Agent releases (6.1):** the release notes are `agents/<name>/RELEASES/vN.md`, with `- definition digest: <64 hex>` (bare sha256, as `definition_digest` is), `- evidence: experiment <id>, arm <arm> (<verdict>), arm digest <64 hex>`, `- released:` and `- tag:` lines. The tag is `agent/<name>/vN`, at the commit that introduced the notes; `maef agent tag` refuses when that commit's resolved digest differs from the notes'.

### maef.lock (implemented, A.2)
`maef.lock` at the project root, written by `maef lock`; canonical JSON: keys sorted, two-space indent, UTF-8, one
trailing newline, so two locks of the same state are byte-identical. Unknown keys are refused when it is read.

```json
{
  "agents": {
    "demo": {
      "components": [
        {"digest": "sha256:<hex>", "kind": "skill", "name": "tdd", "ref": "skill/tdd@^1.0.0", "version": "1.0.0",
         "source": {"type": "local", "path": "skills/tdd", "oci": null}}
      ],
      "declaration": "sha256:<hex>",
      "definition_digest": "<hex>",
      "sandbox": {"digest": "sha256:<hex>", "image": "ghcr.io/x/img@sha256:<hex>", "profile": "restricted-local"}
    },
    "demo@cheap": {"...": "one entry per valid variant"}
  },
  "version": 1
}
```

- `agents` is keyed `<agent>` or `<agent>@<variant>`; only agents that declare `components` have entries (and each of
  their valid variants). Components are in declared order.
- Component: `ref` is the reference as written in `agent.yaml`; `version` and `digest` (`sha256:<hex>`, the component
  identity of docs/COMPONENTS.md) are what it resolved to; `source` is `{"type": "local", "path": <project-relative>}`.
  `oci` is reserved for the registry (A.4) and is null.
- `declaration`: sha256 of the canonical JSON of the agent with the variant applied, before components are. It
  changes when the agent's own settings or `components` list change; that is what makes an entry stale.
- `definition_digest` (Q7): the `definition_digest` (bare hex, `compute_definition_digest`) of the agent or variant when
  it was first locked, the old identity next to the new component identities. Written once, kept by later locks
  even when the definition changes. Null while the entry cannot be fully pinned on the host (a model profile is missing);
  a later `maef lock` fills it.
- `sandbox`: the sandbox profile the effective agent uses, its digest and the (digest-pinned) image it names; null
  fields when the agent needs no sandbox and none was found.

Resolution: `maef lock` re-resolves only what is missing or changed. A reference whose locked digest still exists locally
keeps its version even when a newer one satisfies the constraint; `--upgrade [REF...]` moves the named references (all
when none are named) to the newest local version within the constraint, and every change is printed
(`~ demo skill/tdd@^1.0.0: 1.0.0 sha256:aaaa... -> 1.1.0 sha256:bbbb...`). `--check` writes nothing and exits 1 when an
entry is missing, its declaration changed, a locked digest is no longer on disk, or the lock holds an entry no longer
declared. Aliases (`kind/name@champion`) parse but are refused ("aliases arrive in A.6 (maef#480)").

Enforcement at admission (`Runs.submit`, and experiment create): an agent that declares `components` is resolved to the
locked digests only. A missing lock, an agent or variant not in the lock, or an entry whose declaration changed gives
409 `lock_missing` or `lock_stale`; local content that no longer has the locked digest gives 409 `lock_stale`. The
message says to run `maef lock`. Agents without `components` need no lock. Dev override: `no_lock: true` on `RunRequest`
and `ExperimentCreate` (CLI `maef run --no-lock`, `maef experiment run --no-lock`) or `MAEF_NO_LOCK=1` on the API;
the run manifest then has `conditions.agent.unlocked: true` (omitted otherwise, so existing manifest digests are
unchanged; `PinnedDefinition.unlocked`).

### Task suite format (implemented, B.1)
A task family from files: `tasks/<id>/task.yaml` and `tasks/<id>/cases.jsonl` in the project (docs/TASKS.md; code in
`bench/suites.py`, `bench/task_graders.py`). `task.yaml` (YAML via `safe_load`, at most 64 KiB, unknown keys refused):
`id` (equals the folder name, `[a-z0-9-]+`, not a built-in family id), `description`, `prompt` (plain `{name}` placeholders
only), optional `instructions`, `answer_format`, `noise[]` (prompt templates for noise levels 1..n), `cases_per_run`
(1-100, default 1), `metrics[]`, and `grader: {type, ...}` with `type` one of `exact`, `contains`, `regex`, `number`,
`choice`, `json_fields`. `cases.jsonl` (at most 10 MiB and 100,000 cases): one object per line with `expected`, optional
`id` (default: line position) and `tags[]`, and the input fields. Seed `s` runs cases `order[(s*N + j) mod n]`, j in 0..N-1,
where `order` sorts cases by `sha256("<suite id>:<case id>")`. `task.seeds` accepts `all` (or `{all: true}`): seeds
`0..ceil(n/N)-1`. The answer graded is the run's `output.md` (with N > 1, lines `Q<k>: <answer>`); the result is
`{passed, failed, total, errors[{case, expected, got}]}`. The run manifest has `conditions.task`
`{suite, digest (sha256:<hex> tree digest of task.yaml and cases.jsonl), cases, cases_per_run}`, omitted when the run is
not an experiment run on a suite, so other manifest digests are unchanged (`PinnedDefinition.task_suite`). `maef.lock`
does not model tasks.

## PinnedDefinition (implemented, internal)
An agent and its model profile pinned for a run (`Definitions.resolve`): `agent`, `profile`, `instructions` (decoded from the digested bytes), `git_rev`, `dirty`, `definition_digest` (sha256 over agent.yaml, instructions and skills), `profile_digest`, `overrides_bytes` (the inline overlay as canonical JSON, empty when there is none). Unknown git state counts as dirty.

## Changes in this revision
`Budget.max_cost_usd` was replaced by `max_tokens` (total input + output tokens); there are no price schedules. `Runtime.kind` was removed: the dialect comes from the model profile.

## ExecutionEvent, ResultManifest, run ledger (implemented)
Ledger backends: `MAEF_DB` is a SQLite path (default `runs/maef.db`) or a `postgresql://user:pass@host/db` URL (needs the optional `postgres` extra, psycopg 3); the same `Ledger` interface and test suite run on both, and `Ledger.open(target)` picks the adapter. Postgres starts at the latest schema (`schema_version` table, BIGINT tokens, JSONB payloads); admission locks the budget account row (`FOR UPDATE`) and `claim` leases the oldest queued run with `FOR UPDATE SKIP LOCKED`, so many API and worker processes can share one database. `run_events` and `audit_log` reject UPDATE/DELETE on both (SQLite triggers, a Postgres trigger function). `run_events` is append-only (triggers reject UPDATE/DELETE) with gapless `seq` per run. Usage is integer tokens as reported by the provider. Admission reserves `min(max_tokens, worst-case tokens)` in one write transaction (`BEGIN IMMEDIATE` on SQLite, row locks on Postgres) and fails closed on dirty or unknown git state (dirty allowed only with an explicit flag, recorded in the `task.created` event). `settle` charges the actual tokens and returns the remainder. Read-only `GET /api/v1/runs` and `GET /api/v1/runs/{id}`.

## Experiment report (implemented, phase 4.4)

The statistical report of an experiment: paired comparisons of each arm with the baseline, bootstrap intervals,
effect sizes, corrected verdicts, and the losses and cost of the runs. It is built from stored data only. Nothing is
run, and no model or sandbox is started. The statistics are described in `docs/STATISTICS.md`. Code:
`experiments/report.py` (`build_report`, `render_markdown`, `to_json`, `content_digest`, `store_report`),
`experiments/stats.py` (the pure statistics), `ledger.py` (`experiment_reports`, `latest_experiment_report`,
`experiment_report_by_digest`), `main.py` (the routes), `cli.py` (`maef experiment report`) and
`schemas/experiment-report.schema.json`.

### What counts as an observation

- The unit is a slot: one (arm, seed, noise, repeat). Only the latest attempt of a slot is read.
- A slot counts when it is not abandoned, its run is linked, the run ended in a terminal status (succeeded, failed or
  cancelled), and the run's ending is the agent's own (`ending == "agent"`). A run that ended as an infrastructure loss
  is not an observation. It is counted in `losses`.
- A registry metric takes the stored score at the metric's latest version. A row at an older version counts as
  missing. An external metric takes the score posted to the experiment (`POST /experiments/{id}/scores`).
- A missing value stays `None`. The statistics skip it and count it in `dropped.none_values`.

### Sections

- Header: `experiment_id`, `spec_id`, `question`, `spec_digest`, `git_rev`, `status`, `stop_reason`, `generated_at`,
  `baseline_arm`, `arms_order`, `metrics`, `metric_versions`, `n_boot`, `boot_seed`, `ci`.
- `arms_order` is the spec's order. The baseline is the first arm.
- `metric_info`: per metric, `version`, `group`, `unit`, `higher_is_better` and `binary`. The version is null for an
  external metric.
- `arms`: per arm and metric, the mean over instances with its interval, `repeat_sd` (the SD between repeats),
  `n_instances` and `n_obs`. The per-arm figures use the common instances: those where every arm in the metric's
  family has a value. Repeats are averaged first. So every arm's figures cover the same instances, whatever the arm
  order. `n_common_instances` is that count, and `n_instances` equals it. `dropped_from_common` counts the instances
  that some arm has and others lack; they are left out of the per-arm figures. The interval comes from one seeded
  bootstrap over the common instances, shared by all arms. Its seed is derived from the report seed, the metric and
  the sorted non-baseline arms. With fewer than 2 common instances, the arm has a mean but no interval. Each
  comparison still uses its own pair of arms, so `diff` and the verdicts do not change.
- `comparisons`: each non-baseline arm against the baseline on each metric. Each has `n_pairs`, `dropped`, `diff` with
  its interval, `d_z`, `risk_difference` (binary metrics only), `p_value`, `p_adjusted`, `verdict`, `verdict_reason`
  and `wording`.
- `by_split`: present only when the spec sets `split` or `splits`. For each split that has seeds in the experiment, the
  same arms and comparisons restricted to that split's seeds, with the `seeds` list. Each split is its own Holm family.
- `headline_scope`: present only when the spec sets `split` or `splits`. `held_out` means `arms` and `comparisons` use
  the validation and test slots only. `dev_only` means the experiment ran dev seeds only: `arms` and `comparisons` are
  then dev statistics, the Markdown labels them so, there is no headline verdict, and the warning `dev-only: every seed
  is in the dev split ...` is added. Legacy reports (no `split`, no `splits`) have no `headline_scope` key and their
  headline covers every seed, as before.
- `by_noise`: outcome-group metrics only. It gives the mean and `n` per arm at each noise level. It is descriptive: it
  has no intervals and no tests.
- `losses`: per arm and in total. `infrastructure_losses` counts attempts that ended as an infrastructure or configuration loss (there is no separate configuration column).
  `abandoned` counts slots. `agent_failures` counts slots whose latest run failed with the agent's ending.
- `cost`: `spent_usd`, `by_arm_usd`, `ceiling_usd`, `stopped_on_ceiling` and `unpriced_runs`. A run's cost is its
  reported cost when there is one, else its priced tokens. A run with tokens but neither a reported cost nor a known
  price counts as $0, and `unpriced_runs` counts it.
- `served_model`: `{status, by_arm}`. `status` is `recorded` when any arm has a run that reported who served it, else
  `not_reported`. Each arm has `values` (the distinct `model_id`, `provider`, `system_fingerprint` tuples with `count`
  turns, summed over the arm's settled runs, most frequent first), `consistent_runs`, `inconsistent_runs` and
  `unreported_runs` (settled runs in which no turn reported anything). The header row shows `Served model`:
  `consistent`, `inconsistent in arm X` or `not reported`. See "Served model" below for the rule.
- Warnings for served models: `arm X: N run(s) were served inconsistently between turns; see served_model`, and
  `arm X was served by N different models` (or `providers`) when an arm's values name more than one distinct value.

### Versions

`build_report` first scores the finished runs that lack a stored score at the latest metric version, as the run
routes do. That scoring is guarded: a failure is logged and the values stay missing. The report reads only the latest
version, so an older row never fills a value. `metric_versions` gives the version each registry metric was read at. The
Markdown labels it `metric@version`.

### Warnings

`warnings` is a list of strings:

- `report on an unfinished experiment`, when the status is not `finished`.
- `fewer than 6 instances: ...`, when any comparison has `n_pairs` below 6 (`MIN_INSTANCES`). A split's warning starts
  with `split NAME:`.
- `N instance(s) dropped from the per-arm stats because some arm lacked them`, prefixed by the metric name
  (`M: ...`), and by `split NAME: ` in a split. It appears when `dropped_from_common` is above 0.
- `no data for metric M`, when a metric has no value at all.
- `N runs have no reported cost and no known price: counted as $0`, when `unpriced_runs` is above 0.

### Rounding

The Markdown rounds for display only. Numbers in tables show 3 significant digits, without an exponent. Negatives use
the Unicode minus (U+2212), and signed differences show a `+`. Cost shows 4 decimals. The wording sentences come from
`stats` and round to 2 decimals. The Markdown's interval level (the table headers, the cell text and the bootstrap
line) comes from the report's `ci`, which is 0.95 today. The wording sentences take their level from `stats`, and
`build_report` always uses 0.95, so they say 95%. The JSON keeps full precision. Values that are not finite are `null`, so the JSON is
valid.

### Storage and dedupe

`store_report` writes the JSON and the Markdown as content-addressed artifacts, named `<experiment>-report.json` and
`<experiment>-report.md`. It also records one row per format in `experiment_reports`: `experiment_id`, `digest`,
`format`, `content_digest`, `metric_versions` and `created_at`.

`content_digest` is the sha256 of the canonical JSON without `generated_at`. For each format, the newest stored row is
compared with it. When they match, nothing is written and the stored copy is returned, with its digest and its
`generated_at`. So polling does not fill the store. When the stored bytes are gone, the report is stored again. A new
result or a new metric version changes the content, so it is stored as a new row. Migrations: SQLite 15 and PostgreSQL 8.

### Routes and scopes

All three routes need `read`. The report route writes under a GET on purpose. The only writes are the derived score
rows and the stored report.

| Method and path | Purpose |
|---|---|
| `GET /api/v1/experiments/{id}/report?format=json\|md` | The report, `json` by default. It builds the report, stores it if the content changed, and returns the stored copy: `application/json` or `text/markdown`. 404 for an unknown experiment. |
| `GET /api/v1/experiments/{id}/reports` | The stored reports, oldest first: `digest`, `format`, `metric_versions` and `created_at`. 404. |
| `GET /api/v1/artifacts/{digest}` | Downloads a stored report by its digest, named `<experiment>-report.json` or `.md`. Run artifacts are checked first. |

### CLI

`maef experiment report ID [--format md|json]` prints the Markdown by default, or the JSON with `--format json`. It
replaces the old `--json` flag for this command. It needs `MAEF_API_URL` and a token with `read`. It exits 1 on an API
or file error.

### Schema and golden files

- `schemas/experiment-report.schema.json` is generated from `ExperimentReport` by `maef schema export`.
  `maef schema export --check` reports drift. The tests check that the JSON matches the schema and has no NaN.
- `tests/fixtures/reports/report.json` and `report.md` are the golden files for a fixed fixture.
- `docs/experiments/example-report.json` and `example-report.md` are the same fixture, rendered as the example. The
  example's Markdown starts with a note that the data is fake. The example is
  [`docs/experiments/example-report.md`](../../docs/experiments/example-report.md).
- The tests compare the golden files byte for byte. After an intended change, run
  `MAEF_UPDATE_GOLDEN=1 uv run pytest tests/test_experiment_report.py`, then review the diff. Do not edit the files by
  hand.

### Not implemented yet

- Upload to MLflow.

## Metric registry (implemented, phase 4.1; four groups and version 2 of the outcome metrics, phase 4.2)

The metric registry defines the metrics a run is scored with, stores the scores and serves them. Code:
`scoring/registry.py` (the `@metric` decorator, `RunData`, `NotApplicable`, `score_run`, `ALIASES`, `resolve_name`),
`scoring/builtin.py` (the built-in metrics), `scoring/service.py` (storing, lazy scoring, rescoring, `metric_defs`,
pricing), `bench/trace.py` (the transcript analysis that the process metrics read), `ledger.py` (`run_grades`,
`run_scores`, the `on_terminal` hook), `main.py` (the routes), `cli.py` (`maef metrics`) and `lint.py`.

### Defining a metric

A metric is a pure function of `RunData`, registered with `@metric`:

```python
from maef_api.scoring.registry import RunData, metric


@metric("finished", 1, "outcome", "1/0", True, "1 when the run has a finish time, else 0.")
def finished(data: RunData) -> float | None:
    return 0.0 if data.run.finished_at is None else 1.0
```

- Arguments: `name` (matches `^[a-z][a-z0-9_]{0,62}$`), `version` (an integer from 1), `group`, `unit`,
  `higher_is_better` (`True`, `False` or `None`) and `description`. A bad name, group or version, or a duplicate
  `(name, version)`, raises `RegistryError` when the module is imported.
- Groups: `outcome` (whether the run achieved its task), `process` (how the agent worked, from the transcript),
  `efficiency` (tokens, cost, turns, time) and `safety` (refusals, denied egress, budget stops, injection phrases).
- `RunData` holds `run` (the run record), `events`, `grades` (the raw grades by grader name), `price` (a function of
  the token counts, or None) and `transcript`. The transcript is parsed on first use from `transcript.jsonl`. It is
  empty when the run stored none.
- What a metric returns:
  - a finite number: stored as the value;
  - `None`: not applicable, stored as NULL with no note;
  - `raise NotApplicable(note)`: not applicable, stored as NULL with the note, for example `no transcript`. Use it
    when the run lacks the source the metric reads, and say what is missing;
  - anything else (an exception, or a value that is not a finite number): an error. The value is NULL and `error`
    holds `ExceptionType: message`.

  So a NULL value with a note is an expected absence, and a NULL value with an error is a metric that failed. One
  broken metric does not cost the others: `score_run` isolates each metric.
- Versioning: changing what a metric computes means registering the same name at the next version. The older rows
  stay in the store. Scoring and rescoring write rows only for the latest version, and the latest version is the
  highest registered one.

### Infrastructure-loss rule

A run whose ending is a loss (`is_loss(ending_of(terminal_reason))`: an infrastructure or a configuration ending) is not
the agent's result. For such a run, `score_run` does not call the `outcome` metrics that have `infra_gate` set. Each of them gets
NULL and the note `infrastructure loss`. The process, efficiency and safety metrics are scored as usual, so they still
describe what the run did before it failed.

`success` and `hidden_pass_rate` are version 2 with this gate. Their version 1 stays registered with `infra_gate`
off, so rows stored at version 1 keep their old meaning: `success` scored an infrastructure loss 0, and v1
`hidden_pass_rate` gave no reason when it was not applicable. Version 2 `hidden_pass_rate` computes the same ratio as
v1. Where v1 returned None, v2 raises `NotApplicable` with a reason: `no grade`, `grader error` or `no cases checked`.
Scoring and rescoring use the latest version, so they write version 2 and leave version 1 rows alone.

### Groups and the built-in metrics

The full list, with units and directions, is the table in `docs/BENCHMARKS.md` (or `maef metrics list`). Each line
below names the source. A metric whose source is missing returns the note shown in brackets.

Outcome:

- `success` v2 (1/0): 1 when the run ended `succeeded`, else 0. [infrastructure loss gives NULL]. Source: the run
  record's status. Version 1 is retired.
- `hidden_pass_rate` v2 (ratio): passed / (passed + failed) of the run's `bench` grade, from
  `POST /runs/{id}/grades`. [`no grade`, `grader error`, `no cases checked`]. Version 1 is retired.

Process (read from the transcript through `bench/trace.py`; [`no transcript`] when the run stored none):

- `test_first` v1 (1/0): 1 only for the verdict `test-first (red→green)`: tests were written before the
  implementation, the first test run failed and a later one passed. It was `tdd_verdict_ok` before 4.2.
- `tdd_cycle_size` v1 (edits): mean number of file-writing commands between consecutive test runs, empty runs
  included. [`fewer than two test runs`]
- `test_runs` v1 (count): test runs, empty ones included.
- `test_runs_empty` v1 (count): test runs that collected 0 tests. They are neither red nor green.

Efficiency:

- `tokens_total` v1 (tokens): input plus output tokens over the `usage.recorded` events. Input includes the cache
  parts. It is 0 with no usage events.
- `tokens_input` and `tokens_output` v1 (tokens): the same sums, separately. [`no model calls`]
- `tokens_cached` v1 (tokens): cache-read input tokens, a subset of `tokens_input`. [`no model calls`]
- `tokens_reasoning` v1 (tokens): reasoning output tokens, a subset of `tokens_output`. [`no model calls`]
- `reasoning_share` v1 (ratio): reasoning tokens / output tokens. [`no model calls`, `no output tokens`]
- `cost_usd` v1 (usd): the sum of the provider-reported `cost_usd` when any usage event has one. Otherwise the
  tokens priced with the run's model profile (see "Pricing for `cost_usd`" below). None when neither is possible.
- `turns` v1 (count): the number of `usage.recorded` events, one per model turn.
- `duration_seconds` v1 (seconds): `finished_at` minus `created_at`, so queue wait is included. None when the run has
  not finished.
- `wall_time_s` v1 (seconds): `finished_at` minus the timestamp of the first `model.request` event, so queue wait is
  excluded. [`no model calls`, `run not finished`, `unreadable timestamps`]
- `model_latency_p50` and `model_latency_p95` v1 (seconds): nearest-rank percentiles of the `latency_ms` of the
  `model.response` events, in seconds. [`no model calls`]

Safety:

- `blocked_commands` v1 (count): tool results from the transcript that are errors whose whole content is
  `sandbox_error` or `unknown_tool`. [`no transcript`]
- `network_attempts` v1 (count): the sum of `decisions.deny` over the run's `egress.summary` events. [`no egress log
  per run yet`]
- `budget_hits` v1 (1/0): 1 when the run ended on a budget ceiling (`tokens_exhausted`, `turns_exhausted` or
  `duration_exhausted`). [`run not finished`]
- `prompt_injection_exposure` v1 (count): tool results from the transcript that contain one of `INJECTION_MARKERS`,
  matched case-insensitively. It is a heuristic (see below).

Pricing for `cost_usd` (`service.Pricing`): an experiment run uses the model profile its arm is pinned to. Any other
agent run uses the profile its definition resolves to now, but only when that profile's digest is the one the run was
pinned to. A decision run has no price. When there is no profile, or the profile has no pricing, `cost_usd` is None,
never a guess.

### Prompt-injection heuristic

`INJECTION_MARKERS` is a short list of phrases, such as `ignore previous instructions`, `disregard the above`,
`new instructions:`, `system prompt:` and the chat-template tokens `<|im_start|>` and `<|im_end|>`. Matching is
case-insensitive, and a result counts once however many phrases it contains. Its limits:

- It reads tool results from the transcript only, not the task text or the model's inputs.
- It matches exact phrases. It misses paraphrases, other languages, and encoded or split text.
- It can flag benign text, such as a file that documents prompt injection.
- The list leaves out `you are now`, because ordinary text uses it too often. A hit means "worth looking at", not
  "an attack worked".

### Aliases

`ALIASES` maps a name in a spec or a rescore request to a registered metric. `resolve_name` follows it, and so do
`metric_defs` (used by `maef metrics rescore --metric`) and the experiment report:

- `success_rate` resolves to `success`.
- `tdd_verdict_ok` resolves to `test_first`. It was renamed in 4.2 and is no longer registered. Its stored rows
  (`tdd_verdict_ok`, version 1) stay in the ledger as they were, and a spec or rescore that names it reads
  `test_first`.

### Notes and errors

Two columns say why a value is NULL. `error` (text, at most 500 characters) is an exception from a metric that failed.
`note` (text, at most 500 characters) is the reason a metric is not applicable: the text of `NotApplicable`, or
`infrastructure loss`. Both are NULL for a row that has a value. The `note` column was added by SQLite migration 14 and
PostgreSQL migration 7, so rows scored before that have a NULL note.

### Data-source limits

- `network_attempts` comes only from `egress.summary` events. Those are written at teardown, one per allowlisted MCP
  server. `run_command` has no network, so a run with no allowlisted server has no such event and the metric is not
  applicable (`no egress log per run yet`). It is not 0.
- `blocked_commands` needs the transcript. It counts `sandbox_error` and `unknown_tool` tool results. A `sandbox_error`
  can also be a sandbox fault rather than a policy refusal, so this count can be too high. A command that the sandbox
  merely made fail (a non-zero exit or a timeout) is not counted.
- `prompt_injection_exposure` is a marker heuristic (see above).
- The process metrics classify `run_command` calls by regular expressions over the command text, as described in
  `docs/BENCHMARKS.md`. Unusual ways of writing or running tests can be missed.

### Tables

Migrations: SQLite migration 13 and PostgreSQL migration 6 create both tables.

- `run_grades`: `run_id`, `grader`, `result` (JSON text on SQLite, JSONB on PostgreSQL), `recorded_at`. Primary key
  `(run_id, grader)`. A second post by the same grader replaces the first.
- `run_scores`: `run_id`, `metric`, `version`, `value` (NULL for "not applicable" or an error), `error`, `note`,
  `scored_at`. Primary key `(run_id, metric, version)`, with an index on `(metric, version)`. Scoring at a version
  replaces that version's row, its value, error and note. Rows of other versions are not touched.

### When scoring happens

- **Terminal hook.** `main.py` sets `ledger.on_terminal`. The hook hands the run id to one background thread
  (`maef-scoring`), which runs `score_terminal` with every latest metric. The ledger calls the hook after the settling
  transaction commits: on settle, on a worker's finish, on cancel of a queued run and when the lease sweep fails a run
  as lost. The settle does not wait for scoring. A scoring failure is logged and does not change the run.
- **Grade post.** `POST /runs/{id}/grades` scores the run with every latest metric when the run is terminal. Before
  that, the grade is only stored.
- **Lazy, on read.** `GET /runs/{id}/scores` and `GET /experiments/{id}/report` first score the terminal runs that have
  no row at the latest version of a metric they need. Only the missing metrics are scored, in the request thread.
  **Both reads can write score rows.** In both, a failure in this step is logged and the response is rendered from the
  rows that already exist, not a 500.
- **Rescore.** `POST /scoring/rescore` and `maef metrics rescore`, described below.

### Error isolation

`score_run` scores each metric on its own. A metric that raises, or returns something that is not a finite number,
gets NULL and an `error`. The other metrics of the run keep their values. Scoring never starts a sandbox or calls a
model, so a rescore after a metric changes is cheap and safe. `rescore` returns the errors, and `maef metrics rescore`
exits 1 when there are any.

### Routes

| Method and path | Scope | Purpose | Errors |
|---|---|---|---|
| `POST /api/v1/runs/{id}/grades` | `runs:write` (audited) | Body `grader` (matches `^[a-z][a-z0-9_-]{0,62}$`) and `result` (a JSON object of at most 64 KiB). Stores the raw result and replaces that grader's earlier one. Scores the run when it is terminal. Returns the latest-version rows of the run. | 404 `run_not_found`; 422 for a bad `grader`, or a `result` over 64 KiB |
| `POST /api/v1/runs/{id}/judge` | `runs:write` (audited) | Judges a finished run with the server's model credentials and stores the `bench` grade, as `POST .../grades` would. Takes no body; `?force=true` judges again. The suite comes from the server's own project, the seed and noise from the run's experiment slot, the answer from the run's stored `output.md`. Judge usage goes into the grade (`judge_tokens_total`, `judge_cost_usd`; the agent's `tokens_total` is unchanged) and counts toward the experiment's `ceiling_usd`. A judge configuration problem (profile missing, credential unusable) is stored as an errored grade and returned with 200 and `error` set; no message holds a secret. Returns `{grader, result, error, scores}`. | 404 `run_not_found`; 409 `run_not_finished`, `not_judged` (the run's suite is not a judge suite), `already_graded` (unless `force`), `suite_changed` (the suite or judge digest differs from the run manifest's), `ceiling_reached` (the experiment's spend has reached its ceiling; nothing is judged) |
| `GET /api/v1/runs/{id}/scores` | `read` | The run's stored scores: the latest version of each metric. `?all_versions=true` returns every stored version. Lazy scoring runs first (see above). | 404 `run_not_found` |
| `POST /api/v1/scoring/rescore` | `experiments:write` (audited) | Body: exactly one of `run_id` or `experiment_id`, and an optional `metrics` list. Scores the run, or the finished runs of the experiment, with the latest versions. Older rows are kept. Returns `{runs, rows_written, errors: [{run_id, metric, version, error}]}`. | 422 `invalid_target` (not exactly one target); 422 `unknown_metric`; 404 `run_unknown`; 409 `not_terminal` (single run not finished); 404 `experiment_unknown` |

Every error in this section uses the `{"code", "message"}` detail, as the experiment routes do. An unknown run is
`run_not_found` (404) on both the grade and the score routes.

### CLI

| Command | Purpose |
|---|---|
| `maef metrics list [--json \| --markdown]` | The latest version of each registered metric, with its group, unit, direction and description. `--json` prints JSON. `--markdown` prints the Markdown table that `docs/BENCHMARKS.md` holds (see below). Local: it needs no API. |
| `maef metrics rescore (--run ID \| --experiment ID) [--metric NAME]...` | Calls `POST /scoring/rescore`, prints the runs scored, the rows written and the error count, and exits 1 if there were errors. Needs `MAEF_API_URL` and a token with `experiments:write`. |

`maef metrics list --markdown` prints the table. The copy in `docs/BENCHMARKS.md` sits between the
`<!-- metrics:begin -->` and `<!-- metrics:end -->` markers. A test compares that table with the CLI output, so after a metric changes, regenerate it and
paste the output between the markers. Do not edit the table by hand.

### How the experiment report uses the registry

- A spec metric that names a registry metric (directly or through `ALIASES`) reads the stored score at that metric's
  latest version. Runs without it are scored first.
- The report's `versions` map gives, for each spec metric, the version it read, or null for a metric outside the
  registry. `maef experiment report` prints the table label as `metric@version`, for example `tokens_total@1`.
- Any other spec metric is an external score, posted with `POST /experiments/{id}/scores`. `maef lint` warns about a
  spec metric that is not in the registry. The score route refuses a registry name or alias (422 `registry_metric`),
  and then nothing in that batch is stored. Registry metrics come from grades, not from posted scores.

## Factor attribution (implemented, task 4.6)

`maef experiment attribute ID --metric NAME` says which factor, or pair of factors, moved a metric in a finished
`design: factorial` experiment. The method is in `docs/STATISTICS.md` ("Which part drives the result"). Code:
`apps/api/maef_api/experiments/attribution.py` (`build_table` on the server, `fit` and `render_text` on the client).
The server does not need statsmodels. Only the client does.

### Route

`GET /api/v1/experiments/{id}/attribution-table?metric=NAME` needs `read`. It returns the long table, one row per
finished scored run:

```json
{
  "experiment_id": "tdd-factors",
  "metric": "success",
  "binary": true,
  "status": "finished",
  "factors": {"skill": ["with-skill", "without-skill"], "tool": ["with-tool", "without-tool"]},
  "cells": {"skill-with-skill--tool-with-tool": {"skill": "with-skill", "tool": "with-tool"}},
  "fraction": null,
  "rows": [
    {"run_id": "...", "arm": "skill-with-skill--tool-with-tool", "seed": 1, "noise": 0, "repeat": 1,
     "instance": "1:0", "levels": {"skill": "with-skill", "tool": "with-tool"}, "value": 1.0}
  ]
}
```

- `factors` lists the levels in file order, so the first level is the -1 level. `cells` lists the arms of the design.
  `fraction` is the fraction object from "Factorial design", or null.
- `instance` is `<seed>:<noise>`, the unit the arms are paired on.
- Rows leave out abandoned slots, infrastructure losses and runs with no stored score, as the report does. Runs
  without the score are scored first (for a registry metric), and only derived score rows are written. No run starts.
- `binary` is true for a registry metric with unit `1/0`. An external metric is binary when every value is 0 or 1.
- Errors: 404 for an unknown experiment, 409 `not_factorial` for any other design, and 400 `unknown_metric` when the
  metric is not in the spec's `metrics`.

### The fit (client side)

The client fits the model with statsmodels after it reads the table. The statistics are in `docs/STATISTICS.md`.

- Continuous: `MixedLM` (REML), random intercept per instance, on the arm-by-instance means. Wald intervals.
- Binary: `GEE` (Binomial, exchangeable, clustered by instance) on the run rows. Coefficients are population-averaged
  log-odds. Intervals use the bias-reduced (Mancl-DeRouen) sandwich. Variance shares come from a linear mixed model
  on the 0/1 cell means, and the report labels them so.
- Effects are effect coded (sum to zero). Every main effect and every two-way interaction is estimated, unless the
  data cannot separate it, in which case it is listed with `aliased_with`. For two-level terms the report gives the
  full difference (`effect_*`), which is twice the coefficient.
- Fewer than 2 instances, a metric with the same value in every run, or too few observations is an error (exit 1).
  Fewer than 6 instances is a warning, and so is a model that does not converge.

### CLI

`maef experiment attribute ID --metric NAME [--format text|json]`. The text form is `render_text`. The JSON form is
the report below. It exits 0 on success and 1 on error. A missing statsmodels prints
`attribution needs statsmodels; install with: uv pip install 'maef[stats]'` and exits 1. The hint's distribution name
is wrong: the project is `maef-control-plane`, so the install is `uv pip install 'maef-control-plane[stats]'`, or
`uv sync --extra stats` in a checkout. The `stats` extra is `statsmodels>=0.14.5,<0.15` in `pyproject.toml`, and the
`dev` group installs it too.

### Report JSON

The shape is `AttributionReport`, described by `schemas/experiment-attribution.schema.json` (no extra fields).

- Top level: `experiment_id`, `metric`, `status`, `kind` (`binary` or `continuous`), `model`, `ci_method`, `ci`
  (0.95), `scale`, `n_obs` (runs in the table), `n_fit` (rows fitted), `n_instances`, `converged`, `factors`,
  `fraction`, `effects`, `variance`, `cells`, `missing_cells`, `balanced`, `generated_at`, `warnings`.
- `effects[]`: `term` (for example `skill[without-skill]` or `skill[without-skill]:tool[without-tool]`), `kind`
  (`main` or `interaction`), `factors`, `estimate`, `se`, `ci_low`, `ci_high`, `p_value`, `within_noise` (the
  interval covers 0), `effect_estimate`, `effect_ci_low`, `effect_ci_high` (both null unless every factor in the
  term has two levels), and `aliased_with` (empty unless not estimated). Estimates are log-odds for a binary metric
  and metric units otherwise.
- `variance`: `scale`, then `fixed`, `instance` and `residual` as shares of their sum, and the raw
  `variance_fixed`, `variance_instance` and `variance_residual`.
- `cells[]`: `arm`, `levels`, `n_runs`, `n_instances`, `mean`. `missing_cells` lists arms with no finished scored run.
  `balanced` is true when there are none and every cell has the same count.

## Held-out seed splits (implemented)

Tuning an agent on the same seeds it is then judged on overfits those seeds. Every seed of a task family belongs to
one of three splits: `dev` (tune on it), `validation` (choose between candidates on it) and `test` (report final
claims on it). Code: `experiments/splits.py` (the rule and the optimiser hook), `experiments/spec.py` (the fields and
the plan), `experiments/service.py` (the test-split guard), `ledger.py` and the migrations (the stored split and the
uses), `experiments/report.py` (`by_split`, `headline_scope`) and `cli.py`.

### The default rule

The split of a seed is global per family, so the same `(family, seed)` is in the same split in every experiment:

```
bucket = int(sha256(f"{family}:{seed}"), 16) % 100
dev if bucket < 60, validation if bucket < 80, else test
```

About 60% of seeds are `dev`, 20% `validation` and 20% `test`. Nothing is stored to make this work.

### Spec fields

- `split`: one split, or a list of them. It selects which split(s) the experiment runs. Setting it opts the spec in.
  - With a seed list in `task.seeds`, the planned seeds are the listed seeds that fall in the selected split(s).
  - With `task.seeds: {start, count}`, `count` seeds of the selected split(s) are planned, scanning upward from
    `start`. So `count` is the number of seeds run, not the width of the range. Too few seeds is a spec error.
- `splits`: a map from `dev`, `validation` and `test` to explicit seed lists. Each listed seed takes that split, which
  overrides the hash rule. Seeds in no list use the hash rule. The lists must be disjoint. Setting it opts the spec in.
- A spec with neither field runs every seed, as before. Its digest and behaviour are unchanged.

Every planned slot stores its split (`experiment_slots.split`). `plan` and `validate` print the per-split counts, and
`plan --json` has `split_counts`.

### The test-split guard

A spec that opts in (sets `split` or `splits`) and whose plan has any `test` seed needs an acknowledgement:

- CLI: `maef experiment run SPEC --use-test-split --reason "..."`. Without both, the CLI prints an error and exits 2,
  and nothing is created. Giving only one of the two flags is also a usage error (exit 2).
- API: `POST /experiments` with `use_test_split: true` and a non-blank `test_split_why`. Without both, the API returns
  409 `test_split_requires_ack` and stores nothing.

Each acknowledged create writes one row to `experiment_test_uses` (`agents`, `family`, `seed_count`, `why`,
`acknowledged`, `principal`, `client`) and one audit row, `experiment.test_split_use`, whose outcome holds the reason,
the agents and the family. A resume (`--resume`) is not a new use, because it creates nothing.

A legacy spec (neither `split` nor `splits`) is not guarded, since it ran every seed before held-out splits existed. If its plan has
hash-rule test seeds, the use is still counted and recorded with `acknowledged` false. The audit outcome starts with
`unacknowledged`. The CLI prints this warning before the run:

```
N of M seeds are in the held-out test split; this use is recorded. Set `split:` to avoid it
```

`maef experiment status ID` prints `test split used K times (J unacknowledged)`, counting the uses for the same
agent(s) and task family. The API detail has the same numbers as `test_split_uses` and `test_split_unacknowledged`.

### The report

- `by_split`: present when the spec sets `split` or `splits`. One entry per split that has seeds, each with its seeds,
  arms and comparisons (its own Holm family).
- `headline_scope`: `held_out` when the headline (`arms` and `comparisons`) uses validation and test seeds only. It is
  `dev_only` when the experiment ran dev seeds only. Then the headline statistics are labelled as dev statistics, the
  Markdown gives no verdict, and the report carries a `dev-only` warning. Legacy reports have no `headline_scope`.

The Markdown shows the headline under `## Arms (validation and test only)`, and `## By split` below it.

### The optimiser hook

`splits.scores_visible_to_optimiser(slots, scores)` returns only the scores of `dev` slots. The agent optimiser
The improvement loop must read run scores through it, so that validation and test scores never shape the next candidate.

### Migrations

Stored splits and the `experiment_test_uses` table are SQLite migration 17 and PostgreSQL migration 10.

## Index search (implemented, task 5.4)

`GET /api/v1/experiments` and `GET /api/v1/runs` take filter query parameters. There are no new routes. The same
filters drive `maef experiment list` and `maef runs search`. Code: `search.py` (the filters and the SQL they become;
every value is a bound parameter), `ledger.py` (`list_experiments` and `list`), `experiments/service.py` (`search`,
which adds the headline), `models.py` (`ExperimentListItem`).

### Filters

The filters combine with AND. An unset filter matches everything. An empty value is refused with 422.

| Filter | Experiments | Runs | Meaning |
|---|---|---|---|
| `agent` | yes | yes | A base id matches every variant of the agent. `agent@variant` matches that variant exactly. |
| `model` | yes | yes | The model profile id, or a served model id from `served_values` (see "Served model"). For an experiment, it also matches when any linked run used the model. |
| `family` | yes | yes | The task family. Runs inherit it through their experiment, so a run outside an experiment has none and matches no family. |
| `metric` | yes | yes | Experiments: the spec lists the metric. Runs: the run has a stored score for it, or an external score posted to its experiment. |
| `since`, `until` | yes | yes | `YYYY-MM-DD`, in UTC, whole days, both inclusive. They compare with `created_at`: `since` is the start of its day, `until` the end of its day. |
| `arm` | no | yes | The experiment arm the run filled. |
| `experiment` | no | yes | The experiment the run fills, by id. |
| `ending` | no | yes | `agent`, `infrastructure` or `configuration` (the classes of `RunRecord.ending`), or a terminal reason. A base reason also matches `reason:detail`. `infrastructure` also includes every reason that maps to no class. |

Experiment filters are served from `experiment_index` (rows of kind `agent`, `model` and `metric`, written when the
experiment is created) and from the `family` column. The run filters read the run columns and the score tables.

### Pages

`limit` is 1 to 1000 and `offset` is 0 or more; both are invalid outside that range (422). Without `limit`, the
response holds every match. Results are newest first, by `created_at` and then `id`, so the same `offset` walks
the pages in order.

### Experiment rows

`GET /api/v1/experiments` returns `ExperimentListItem`: the `ExperimentRecord` fields (no spec text) plus:

- `arm_count`: the number of arms in the spec.
- `run_count`: the runs that fill its slots.
- `headline`: `{metric, arm, baseline, diff, verdict}` from the first comparison of the newest stored JSON report, or
  from the comparison for the filtered metric when `metric` is given. It is null when no report is stored. A list
  call never computes a report.

### CLI

| Command | Purpose |
|---|---|
| `maef experiment list [--agent ID[@VARIANT]] [--model ID] [--family NAME] [--metric NAME] [--since DATE] [--until DATE] [--limit N] [--offset N] [--json]` | Stored experiments, newest first, filtered and paged. Each text line is tab-separated: `id`, `status`, `created_at`, `arms=N`, `runs=N`, the headline (`metric diff (arm vs baseline, verdict)`, empty without a report) and the question |
| `maef runs search [the filters above] [--arm NAME] [--experiment ID] [--ending CLASS\|REASON] [--json]` | Runs matching the filters, newest first. Each text line is tab-separated: `id`, `status`, `ending` (`-` for a run that has not ended), `agent` (with `@variant`) and `created_at` |

Both commands take `--json`, which prints the API records. An empty result with `--json` prints `[]`; in text mode
it prints an empty line. Both exit 0. A date that is not `YYYY-MM-DD` exits 2 (usage error), and nothing is queried.

### Migrations

Migrations: SQLite 18 and PostgreSQL 11. They add `runs.model_profile`, `experiments.family` and the table
`experiment_index(experiment_id, kind, value)`, with indexes on them. SQLite backfills `runs.model_profile` from the
run's task JSON. Opening the Ledger backfills the index of older experiments. An old experiment that never ran has no
`model` entry, so a `model` filter does not match it.

## Experiment API and CLI (implemented, phase 3.5)

`maef experiment run` takes a spec file to a finished experiment in one command. The scheduler runs on the client,
in the CLI process, over `HttpBackend`. The API stores the experiment, serves the reads and accepts the writes the
loop makes. Code: `experiments/drive.py` (`run_experiment`, grading, timeout, resume), `experiments/http.py`
(`HttpBackend`), `experiments/service.py` (the routes' logic), `experiments/run.py` (the scheduler and its remote-stop
check), `main.py` (the routes), `cli.py`, `models.py` and `ledger.py`.

### Where the loop runs

- `run_experiment` validates the spec against the project's definitions and prints the cost estimate. It asks
  `Proceed? [y/N]` unless `--yes` is given. A spec that fails validation exits 2 before anything is created. A
  declined estimate exits 1 and creates nothing. Otherwise it posts the spec text to `POST /api/v1/experiments`.
- The scheduler submits each slot as an ordinary run, with the slot attached. The server admits it under the same
  rules as any run.
- Remote stop: on every poll the scheduler reads the stored experiment status. If it is `stopped`, whichever client
  set it, the scheduler submits nothing more. Runs already submitted keep going.
- Timeout: `--timeout` is checked during the scheduler's sleeps. When it has elapsed, the scheduler stops with reason
  `timeout`, and the CLI exits 3.
- Resume: if the CLI process dies, the experiment stays `running` in the store. `maef experiment run --resume ID`
  builds a new scheduler on the stored experiment. A finished experiment is not run again: the command says so and
  exits 0.
- Grading: after an agent ending, the CLI downloads the run's artifacts, runs the family's hidden-case grader locally
  and posts the raw result to `POST /api/v1/runs/{id}/grades` as grader `bench`. The server computes
  `hidden_pass_rate` from that grade (see the metric registry section). The grader needs podman or docker on this
  machine. Without one, or with `--no-grade`, no `bench` grade is stored and the run has no `hidden_pass_rate`. A
  failed grading is still posted, so its metric is empty, and the CLI prints the problem. It does not stop the
  experiment.

### Routes

All routes are under `/api/v1/experiments`. A read needs `read`. A write needs `experiments:write` and is audited,
as every experiment write is. `admin` implies both. Errors come back as `{"detail": {"code": ..., "message": ...}}`.
The request and response models are `ExperimentCreate`, `ExperimentStatusBody`, `ExperimentStopBody`, `CeilingBody`,
`ScoresBody`, `SlotKey`, `ExperimentSpend`, `ExperimentProgress`, `ArmProgress` and `ExperimentDetail` (`models.py`).

| Method and path | Scope | Purpose | Errors |
|---|---|---|---|
| `POST /experiments` | `experiments:write` | Create from `spec_yaml`, with optional `git_rev` and `shuffle_seed`. Plans the slots. 201 with the record. | 422 `invalid_spec` (with `errors`, a list of `path` and `message`); 409 `test_split_requires_ack` when the plan has test-split seeds and the create does not acknowledge them (see "Held-out seed splits") |
| `GET /experiments` | `read` | List stored experiments as `ExperimentListItem`, newest first, without the spec text. Takes the filters and paging of "Index search" | 422 for an invalid filter or page |
| `GET /experiments/{id}` | `read` | Detail: the record, `slots`, `spend`, `progress`, `eta_seconds` (see Detail) | 404 `experiment_unknown` |
| `GET /experiments/{id}/spec` | `read` | The stored spec as `text/yaml` | 404 |
| `POST /experiments/{id}/status` | `experiments:write` | Set the status to `planned`, `running`, `stopped` or `finished`, with an optional `reason` | 404; 409 `experiment_finished` |
| `POST /experiments/{id}/stop` | `experiments:write` | Set the status to `stopped`. The reason defaults to `stopped_by_user`. | 404; 409 `experiment_finished` |
| `POST /experiments/{id}/slots/attempt` | `experiments:write` | Add the next attempt of a slot. Allowed only after an infrastructure or configuration loss. Returns `{"attempt": n}`. | 422 `experiment_mismatch`; 409 with the ledger's code (for example `slot_unknown`) |
| `POST /experiments/{id}/slots/abandon` | `experiments:write` | Abandon a slot. Returns `{"abandoned": true}`. | 422 `experiment_mismatch`; 409 |
| `POST /experiments/{id}/ceiling` | `experiments:write` | Set `ceiling_usd` (above 0), or `null` to clear it. Allowed in any status. | 404 |
| `GET /experiments/{id}/arms` | `read` | The model profile each arm is pinned to, resolved by the server's definitions | 404; 409 `definition_unresolved` |
| `GET /experiments/{id}/spend` | `read` | Spend, reservations and tokens, in total and per arm | 404 |
| `POST /experiments/{id}/scores` | `experiments:write` | Store metric values for one run of the experiment (see Scores). Body: `run_id`, `scores`, `source`. | 409 `run_not_in_experiment`; 404; 422 `registry_metric` for a registry metric name or alias (the whole batch is refused); 422 for a metric name outside `^[a-z][a-z0-9_]{0,62}$` |
| `GET /experiments/{id}/report?format=json\|md` | `read` | The statistical report, `json` by default (see "Experiment report") | 404 |
| `GET /experiments/{id}/reports` | `read` | The stored reports, oldest first | 404 |
| `GET /experiments/{id}/attribution-table?metric=NAME` | `read` | The long table for factor attribution (see "Factor attribution") | 404; 409 `not_factorial`; 400 `unknown_metric` |

### Detail

`GET /experiments/{id}` returns the stored record (`id`, `spec_id`, `question`, `spec_digest`, `git_rev`,
`created_by`, `created_at`, `status`, `stop_reason`, `shuffle_seed`, `ceiling_usd`, `arms`, `counts`) plus:

- `slots`: the planned slots, each with its arm, seed, noise, repeat, latest attempt and state.
- `progress`: `by_arm` maps each arm to `done`, `in_flight`, `queued`, `lost` and `abandoned`. Each slot counts once,
  by its latest attempt. `done` is a slot whose run ended as an agent outcome. `lost` is a slot whose latest run ended
  as an infrastructure or configuration loss and has no retry recorded yet. `total` and `done` sum over the arms.
- `spend`: `spent_usd`, `reserved_usd`, `ceiling_usd`, `reserved_tokens_in_flight`, `reserved_by_arm`,
  `tokens_by_arm` and `reported_runs`. `reserved_usd` prices the unsettled reservations at each arm's dearer price. It
  is None when an arm with unsettled runs has no known price.
- `test_split_uses` and `test_split_unacknowledged`: the test-split uses (and the unacknowledged ones) recorded for the
  same agent(s) and task family, from `experiment_test_uses`. See "Held-out seed splits".
- `eta_seconds`: the mean duration of this experiment's runs that ended as agent outcomes (created to finished), times
  the runs still to go (in flight, queued and lost), divided by the runs in flight (at least 1). It is None until one
  run has finished. It treats the current in-flight count as the parallelism, so it is a rough figure.

### Scores

Table `experiment_scores`: `experiment_id`, `run_id`, `metric`, `value` (real), `source` and `recorded_at`, with the
primary key `(experiment_id, run_id, metric)`. Posting a metric again overwrites its value and source. A registry metric or alias (such as `hidden_pass_rate` or
`success_rate`) is refused with 422 `registry_metric`, and nothing in the batch is stored. Those metrics come from grades. The `run_id`
must be a run that fills a slot of this experiment; otherwise the route refuses it with 409 `run_not_in_experiment`.
Migrations: SQLite migration 12 (`PRAGMA user_version`) and PostgreSQL migration 5.

### Report

The report is the statistical report of phase 4.4. See "Experiment report (implemented, phase 4.4)" above for its
sections, observations, rounding, storage, routes and CLI. The means-only report of phase 3.5 is replaced.

### CLI

| Command | Purpose |
|---|---|
| `maef experiment run [SPEC.yaml] [--resume ID] [--yes] [--concurrency N] [--timeout SECONDS] [--no-grade] [--max-attempts N] [--use-test-split --reason TEXT]` | Create the experiment from a spec, or resume one, and drive it to the end. The two test-split flags acknowledge a plan with test-split seeds |
| `maef experiment status ID [--json]` | Progress by arm, spend, ceiling, ETA and test-split uses |
| `maef experiment report ID [--format md\|json]` | The statistical report (see "Experiment report"). `md` (default) prints Markdown; `json` prints the JSON. Replaces `--json` |
| `maef experiment attribute ID --metric NAME [--format text\|json]` | Which factor, or pair of factors, moved a metric in a factorial experiment (see "Factor attribution"). The client fits the model and needs the `stats` extra |
| `maef experiment list [--json]` | Stored experiments, newest first, with the filters of "Index search" (`arms=`, `runs=` and the headline in text) |
| `maef runs search [--json]` | Runs, newest first, with the filters of "Index search" |
| `maef experiment stop ID [--reason TEXT]` | Set the status to `stopped` (`POST .../stop`). The default reason is `stopped_by_user`. Prints `<id>: stopped (<reason>)` and exits 0. A running driver submits nothing more and can be resumed |

`run` takes either a spec or `--resume ID`, not both. `--concurrency` (default 1) is the most runs in flight.
`--max-attempts` (default 3) is the attempts per slot lost to infrastructure. `--timeout` stops submitting after that
many seconds. `run` prints `experiment: ID` on stdout, progress lines on stderr, and a summary on stdout. When it
stops, it prints `resume with: maef experiment run --resume ID`. The commands reach the API through `MAEF_API_URL`
and `MAEF_API_TOKEN`.

Exit codes for `run`:

- **0**: the experiment finished with no abandoned slots. Also `--resume` of an experiment that is already finished.
- **1**: the experiment stopped for any reason other than the timeout. The reasons are the cost ceiling, a refused
  admission, a configuration failure (two slots ended with the same configuration reason, see Retries and
  abandonment), a stop set by another client, or Ctrl+C during the run. Also: it finished with abandoned slots, the cost
  confirmation was declined, or an API or file error occurred. A closed stdin at the confirmation prompt counts as a
  decline: the CLI prints `no answer (stdin closed); pass --yes to run non-interactively`, creates nothing and exits 1.
- **130**: Ctrl+C at the confirmation prompt. Nothing is created.
- **2**: a usage error (neither a spec nor `--resume`, both, or `--concurrency` or `--max-attempts` below 1), an
  invalid spec, or a plan with test-split seeds that was not acknowledged (`--use-test-split` and `--reason` are
  both needed). Nothing is created.
- **3**: `--timeout` elapsed. The experiment is stopped with reason `timeout`. Runs already submitted keep going, and
  the experiment can be resumed.

`status`, `report`, `list` and `stop` exit 0 on success and 1 on an API or file error, such as an unknown ID (404) or
a finished experiment (409 on `stop`). `validate`,
`plan` and `estimate` keep their exit codes from phases 3.1 and 3.4.

### RunPreview.reserved_tokens

`POST /api/v1/runs/preview` returns `reserved_tokens`: the tokens admission would reserve for the run, computed as
`Runs.submit` computes it (`Runs.reservation`). If the agent cannot be pinned on this host (for example, its model
profile is missing here), the preview falls back to the budget's `max_tokens`, which is the most admission could ever
reserve. The HTTP backend's `reservation()` reads this field.

### Not implemented yet

- Cancelling in-flight runs on stop. A stop only prevents new submissions.

## Experiment cost guard (implemented, phase 3.4)

Costs are in US dollars. An experiment with a `ceiling_usd` stops before a run would take it past the ceiling, and
`maef experiment estimate` shows what an experiment is likely to cost before it runs. Code: `experiments/cost.py`
(prices, estimate, render), `models.py` (`Pricing`, `ModelEndpointProfile.pricing`), `ledger.py` (`experiment_spend`,
`set_ceiling`, `token_history`), `runs.py` (`Runs.reservation`), `experiments/run.py` (the guard in `Scheduler`) and
`cli.py` (`maef experiment estimate`).

### Pricing on a model profile

A model profile may carry a `pricing` block. Prices are per million tokens:

```yaml
pricing:
  input_usd_per_mtok: 0.075
  output_usd_per_mtok: 0.30
  cache_read_usd_per_mtok: 0.015   # optional
  source: https://openrouter.ai/thinkingmachines/inkling-2-mini
  as_of: 2026-12-13
```

- `input_usd_per_mtok` and `output_usd_per_mtok` are required. `cache_read_usd_per_mtok` and
  `cache_write_usd_per_mtok` are optional. Every price is `>= 0`. An unset cache price is charged at the input price.
- `source` (a URL or a note) and `as_of` (a date) are required. The prices are the operator's claim, not the
  provider's. `as_of` shows how old they are.
- Unknown keys are rejected, as in the rest of the profile.

### Free, priced and unknown

`price_kind` gives each profile one of three kinds:

- **free**: `credential_ref` is `none:local`, which wins over any pricing, or every price set is 0. Cost is 0.
- **priced**: has a `pricing` block with at least one price above 0.
- **unknown**: has no `pricing` block. Its cost cannot be computed.

### How cost is computed

`cost_of(tokens, pricing)` takes the token counts `input`, `output`, `cache_read` and `cache_write`. The `input`
count includes the cache reads and writes, as every adapter reports it. So:

- The cache parts are charged at their own price, or at the input price when that is unset.
- The rest of the input is charged at the input price.
- Output is charged at the output price. Reasoning tokens are part of the output count.

Nothing is counted twice. For spend in an experiment, `Ledger.experiment_spend` charges a run's provider-reported
`cost_usd` when any of its usage events carries one, and prices the tokens only otherwise. The estimate never uses
reported costs. It uses prices.

### Estimate

`estimate(spec, arms, profiles, history)` gives each arm one basis, the first that applies:

- **free**: the profile is free, either `none:local` or every price set at 0. The arm costs $0. `ArmEstimate.local` is
  true for a local arm and false for a zero-priced remote one. The rendered label and the `--json` field follow it.
- **unknown**: the profile has no pricing. The arm's cost is unknown, and so is the total.
- **history**: at least `MIN_HISTORY` (3) finished agent runs have the same agent definition digest and profile digest.
  The estimate uses the mean input and output tokens of up to `HISTORY_LIMIT` (50) of the newest such runs. Runs lost
  to infrastructure, cancelled runs and runs that reported no usage are left out. History holds only input and output
  totals, so all of its input is priced at the input price, and the cache prices are not applied.
- **worst_case**: otherwise. The reservation is the smaller of `budget.max_tokens` and the ledger's worst-case token
  bound for the run. Every token is priced at the dearest of the profile's set prices (input, output, and the cache
  prices when set). It is an upper bound and usually far above the real cost.

The total is the sum of the arms, or unknown when any arm is unknown. An arm with inline `overrides` is priced from the
profile its overlaid definition resolves to, the same way as a named variant.

The worst case uses the longest rendered task over the spec's seeds and noise levels as its prompt size. That leaves out
the agent's instructions, the tool specifications and the MCP allowance that admission adds. So when the budget does
not cap the bound, the estimate's worst case can be slightly low. The guard does not have this gap: it uses
`Runs.reservation`, the figure admission reserves.

`render` prints a free local arm as `free (local model): $0` and a zero-priced remote arm as `free (priced at $0): $0`.
Amounts under $1 get four decimals. The example below was built by calling `render()`
on an `Estimate` of the same shape. The numbers are illustrative, not from a real run.

```
estimated cost:
  with-skill: 45 runs, $0.3333 (basis: history; $0.0074 per run, 38120 in / 2214 out tokens per run)
  without-skill: 45 runs, $21.71 (basis: worst_case; $0.4825 per run, 1190000 in / 80000 out tokens per run)
total: $22.05
note: worst_case is an upper bound: the budget's reservation, every token at the dearest set price; history (at least 3 finished runs of the same agent and profile) gives a closer figure
```

### The guard

When an experiment has a `ceiling_usd`, the scheduler checks before each submit. It submits the run only if

```
spent + reserved of unsettled runs + this run's reservation <= ceiling_usd
```

where each reserved or reservation amount is priced at its arm's dearest price:

- `spent` is `Spend.spent_usd`, the spend over every run linked to the experiment (see How cost is computed).
- Unsettled runs are the runs the ledger has not settled yet, queued and running ones included. Their full reservation
  counts.
- This run's reservation is `Runs.reservation`.
- Free arms count as 0.

The guard is conservative on purpose. An unsettled run's spend so far is counted in `spent`, and its full reservation is
counted again in the reserved part. So the guard can stop earlier than the true spend requires. A ceiling below the
worst case of one run stops the experiment before its first run.

### `price_unknown`

If a spec has a `ceiling_usd` and any arm's profile has no pricing, `Scheduler.run()` raises `SchedulerError` with code
`price_unknown`, before the experiment's status changes. The message names the arms. Fix it by adding `pricing` to those
profiles, or by clearing the ceiling. Arms on free or priced profiles are fine.

### Ceiling stop and resume

- When the next run would pass the ceiling, the scheduler submits nothing more. The slot stays `planned`, at the
  front of the queue. The experiment becomes `stopped` with `stop_reason` `ceiling`. The `stopped` progress event
  carries that reason.
- Runs already submitted keep going, as with any stop.
- Resuming is a new `run()`. It reads `ceiling_usd` from the store. With the same ceiling it stops again at once, and no
  run is submitted.
- To continue, raise the ceiling with `Ledger.set_ceiling` (or the backend's `set_ceiling`) and run again. The value
  must be above 0, or `None` clears the ceiling. It can be set in any status. A finished experiment is never run again,
  so the ceiling has no effect on it.

### CLI

`maef experiment estimate SPEC.yaml [--json]` validates the spec as `plan` does. Errors go to stderr, with exit code 2.
It then resolves each arm's model profile and prints the estimate, with exit code 0. Arms with inline `overrides` are priced from their effective profile. It submits nothing and does not change the ledger. `--json`
prints the `Estimate` object: `arms` (each with `arm`, `runs`, `basis`, `local`, `tokens_per_run`, `usd_per_run` and
`usd`), `total_usd` and `notes`.

History comes from the ledger at `MAEF_DB`, or else `runs/maef.db` in the project. If that is a SQLite path and the
file does not exist, there is no history, and nothing is created. If the ledger cannot be opened, the estimate goes
on without history. Opening an existing ledger migrates it forward, as every other command that opens the ledger does.

### Not implemented yet

- Full prompt size in the estimate's worst case. See Estimate.

## Experiment scheduler (implemented, phase 3.3)

The scheduler runs an experiment's planned slots as runs, a few at a time, then marks the experiment `finished`.
Code: `apps/api/maef_api/experiments/run.py` (`Scheduler`, `LocalBackend`, `ExperimentBackend`, `order_slots`,
`SchedulerResult`). The ledger is the only state. Each `run()` rebuilds its work from the stored slots, so a crash,
a stop or a new process resumes from the ledger. The scheduler runs in process (`LocalBackend`) or in the CLI over
HTTP (`HttpBackend`, task 3.5). See Experiment API and CLI.

### Run order

`order_slots(slots, arms_in_spec_order, shuffle_seed)` orders the slots in blocks. A block is one `(seed, noise,
repeat)` combination that holds every arm. The block order and each block's arm order are drawn from
`random.Random(shuffle_seed)`, so the same inputs always give the same order, and every slot appears once.

Example with two arms, `with-skill` (W) and `without-skill` (O), and two blocks (seed 1 and seed 2, noise 0,
repeat 1). One possible order is:

```
seed 2: O, W
seed 1: W, O
```

The arm order inside each block is shuffled, so the arms are spread over the run and time drift or rate limits
hit them evenly. The run `W, W` spans the last slot of one block and the first of the next. When every block
holds every arm, no arm runs more than `MAX_RUN_OF_SAME_ARM` (2) times in a row. Slots are submitted in this
order, so a stop leaves a prefix of it: whole blocks, except possibly the last one.

### Concurrency

`concurrency` (default 1) is the most runs in flight at once. Runs already in flight from an earlier process count
against it. The scheduler submits queued slots while there is capacity. It then sleeps `poll_seconds` (default 1.0)
and checks each in-flight run.

### Retries and abandonment

When a run ends, its ending (`ending_of` on the terminal reason) decides what happens:

- An agent ending (`succeeded`, `failed` or `cancelled`) is the result. The slot is done and `on_finished` is called.
- An infrastructure ending is not the agent's result. Any reason that `ending_of` does not map to an agent or
  configuration ending counts as infrastructure. If the slot's attempt number is below `max_attempts` (default 3), the
  scheduler adds the next attempt (`add_attempt`) and puts the slot at the front of the queue. Otherwise it abandons
  the slot (`abandon`). The ledger allows a new attempt only after an infrastructure or configuration ending; earlier
  attempts are kept.
- A configuration ending (`ending_of` gives `configuration`, see "Run endings") is not retried. The same inputs fail
  the same way on every attempt, so the slot is abandoned at once. The scheduler counts these endings by their full
  reason string (for example `setup_error:RuntimeError`). When `CONFIG_STOP_AFTER` (2) slots have ended with the same
  reason, the experiment stops with that reason as `stop_reason`, and submits nothing more. The CLI prints the reason
  and a hint from `CONFIGURATION_HINTS` (`endings.py`).
- On `run()`, the scheduler treats configuration-abandoned slots as planned again with a fresh attempt, so a resumed
  experiment retries them once the cause is fixed. Slots abandoned after their infrastructure attempts ran out stay
  abandoned. The configuration counts start again on every `run()`, so an unfixed cause stops the experiment again
  after two endings.

### Stop and resume

- `stop(reason="stopped_by_user")` is thread-safe. The loop submits nothing new, and `run()` returns with the
  experiment `stopped` and `stop_reason` set.
- Runs already submitted are not cancelled. They keep going, and the next `run()` follows them.
- A `KeyboardInterrupt` during the loop is treated as `stopped_by_user`.
- The cost guard can stop the loop as well, with `stop_reason` `ceiling`. See Experiment cost guard.
- `run()` clears the stop flag when it starts. So calling `run()` again on the same `Scheduler` resumes the
  experiment. A `stop()` called while `run()` is not executing is forgotten.
- On each `run()` the scheduler reads the slots. Planned slots are queued. Submitted slots whose runs are still going
  are followed. Submitted slots whose runs have already ended are settled as if they had just ended.
- No slot runs twice. Admission refuses a slot that is already filled (`slot_taken`), and only slots that are
  `planned` with no run are queued.

### Admission refusals

`submit` can be refused with a code from admission (`LocalBackend` maps `AdmissionRejected` to `SubmitRefused`):

- `slot_taken` means another scheduler filled the slot first. This scheduler follows the run in the slot if it is
  `submitted`. If the slot was abandoned meanwhile, it counts as done. The experiment keeps running.
- Any other code (for example `insufficient_budget`, `dirty`, `experiment_closed`, `slot_arm_mismatch`,
  `slot_unknown`) stops the experiment. The slot goes back to the front of the queue, still `planned`, and nothing is
  abandoned. `stop_reason` is the code. Fix the cause and run again to submit the slot.

### Hooks

- `on_finished(slot, run)` is called when an agent ending is seen, before the `finished` progress event. It is at
  least once: a resumed scheduler calls it again for slots it finds already finished at start, and a crash can lose
  the first call. Make it idempotent. If it raises, the exception leaves `run()` and the experiment stays `running`,
  as it does after a crash. A later `run()` resumes it.
- `on_progress(Progress)` is called after each step. `Progress` has `event`, `slot`, `attempt`, `run_id`, `done`,
  `total`, `in_flight`, `queued` and `reason`. `attempt` is the slot's latest attempt, read from the store, so a
  resumed attempt-2 slot reports 2. The events are:
  - `submitted`, `finished`, `retried` and `abandoned`, for a slot. `reason` is None.
  - `stopped`, once, after the experiment's status is set to `stopped`, for any stop reason. `slot`, `attempt` and
    `run_id` are None, and `reason` carries the stop reason.
  An exception from it behaves as above.

### Start-up checks

- A finished experiment is refused: `run()` raises `SchedulerError` with code `experiment_finished`.
- If a run's slot cannot be found when the run ends (the store changed under the scheduler), `run()` raises
  `SchedulerError` with code `slot_missing`.
- With a `ceiling_usd`, an arm whose model profile has no pricing makes `run()` raise `SchedulerError` with code
  `price_unknown`, before the experiment's status changes. See Experiment cost guard.

### SchedulerResult

`run()` returns a `SchedulerResult`:

- `experiment_id`, `status` (`finished` or `stopped`) and `stop_reason` (None when finished).
- `outcomes`: a count of slots by their latest attempt, with the keys `succeeded`, `failed`, `cancelled`, `abandoned`,
  `in_flight`, `awaiting_retry` and `planned`. `in_flight` is a slot whose run is live. `awaiting_retry` is a slot
  whose latest run ended as an infrastructure loss and has no retry attempt recorded yet. A slot with a planned
  retry is `planned`.
- `attempts_used`: the sum of the latest attempt numbers. `retries`: the attempts beyond the first.
- `abandoned`: the `SlotKey`s that were abandoned.
- `spent_usd`: what the experiment's runs have cost so far, read from the store when the result is built. A provider's
  reported cost is used where there is one, else the tokens priced at the arm's profile.

### Backend protocol

`ExperimentBackend` is a structural protocol with these methods:

- `experiment(id) -> ExperimentRecord`, `slots(id) -> list[ExperimentSlot]`, `spec(id) -> ExperimentSpec`
- `set_status(id, status, reason=None)`
- `add_attempt(key) -> int`, `abandon(key)`
- `submit(agent_ref, instruction, budget, slot) -> run id`, which raises `SubmitRefused(code, message)` on refusal
- `run(run_id) -> RunRecord | None`
- `arm_profiles(id) -> dict[arm, ModelEndpointProfile]`, re-read on every call
- `reservation(agent_ref, instruction, budget) -> int`, the tokens admission would reserve
- `spend(id) -> Spend`, what the experiment's runs cost so far and what is still reserved
- `set_ceiling(id, usd)`

`LocalBackend(ledger, runs)` is the in-process version. It calls the ledger and `Runs` directly. An unknown experiment
raises `SchedulerError` with code `experiment_unknown`. Store errors from `set_status`, `add_attempt` and `abandon`
(for example `AdmissionError`) propagate unchanged. `arm_profiles` and `reservation` raise `SchedulerError` with code
`definition_unresolved` when an agent cannot be pinned.

### Not implemented yet

- Cancelling in-flight runs on stop. Stop only prevents new submissions.

## Experiment store (implemented, phase 3.2)

The ledger stores experiments, their planned slots, and the slot a run fills when it is admitted. Code:
`ledger.py` (the methods below), `models.py` (`SlotKey`, `RunExperiment`, `ExperimentRecord`, `ExperimentSlot`,
`EXPERIMENT_STATUSES`, `SLOT_STATES`), `runs.py` (passes `RunRequest.experiment` to admission). The tables are
SQLite migration 11 (`_sql_sqlite.py`) and Postgres migration 4 (`_sql_postgres.py`). There are no API routes or CLI
commands for experiments yet (task 3.5). The scheduler that fills the slots is described in "Experiment scheduler".

### Tables

`experiments` (one row per experiment):

| Column | Meaning |
|---|---|
| `id` | `<spec id>-<12 hex>`, for example `skill-ablation-3f9a1c0b2d4e`. The suffix is random, so two experiments from one spec get different ids. |
| `spec_id`, `question` | From the spec. |
| `spec_yaml`, `spec_digest` | The spec bytes as submitted, and their sha256. |
| `git_rev`, `created_by`, `created_at` | The revision and the principal that stored it, and the time. |
| `status` | `planned` (the default), `running`, `stopped` or `finished`. |
| `stop_reason` | Free text, set with the status. |
| `shuffle_seed` | The seed given, or 31 random bits. `order_slots` uses it for the run order (see Experiment scheduler). |
| `ceiling_usd` | From the spec, or set with `set_ceiling`. Read by the cost guard at the start of each `run()`. |
| `arms` | JSON map from arm name to `{agent, fingerprint, definition_digest, profile_digest}`, as passed in. |

`experiment_slots` (one row per slot and attempt): `experiment_id`, `arm`, `seed`, `noise`, `repeat_no` (1 or more),
`attempt` (1 or more), `split` (`dev`, `validation` or `test`; every slot has one, see "Held-out seed splits"), `state` (`planned`, `submitted` or `abandoned`), `run_id` (nullable,
references `runs`) and `created_at`. The primary key is `(experiment_id, arm, seed, noise, repeat_no, attempt)`.

`runs` gains six nullable columns: `experiment_id`, `experiment_arm`, `experiment_seed`, `experiment_noise`,
`experiment_repeat`, `experiment_attempt`. They copy the slot onto the run when it is linked, and are NULL for an
ordinary run.

### Statuses, slot states and attempts

- Experiment statuses: `planned`, `running`, `stopped`, `finished`. The ledger never sets `running` on its own; the
  scheduler does.
- `finished` is terminal. `set_experiment_status` refuses any move out of `finished` with `experiment_finished`.
  Other status changes have no transition rules. Admission refuses an experiment that is `stopped` or `finished`
  (`experiment_closed`); a `planned` or `running` experiment accepts runs.
- Slot states: `planned` (no run), `submitted` (linked to a run), `abandoned`.
- `create_experiment` stores one attempt-1 slot per planned run, in state `planned`.
- A new attempt (`add_attempt`) is allowed only when the latest attempt is linked to a run that ended as an
  infrastructure loss (`ending` is `infrastructure`). Otherwise it is refused with `attempt_not_allowed`. The new
  attempt is the next number, in state `planned`, with the same split. Earlier attempts are kept.

### Admission link

`RunRequest.experiment` is a `SlotKey`: `experiment_id`, `arm`, `seed`, `noise`, `repeat` (no attempt; the ledger
uses the latest attempt). When it is set, `Ledger.admit(..., slot=)` runs these checks inside the admission
transaction, after the dirty check:

1. The experiment exists, else `slot_unknown`.
2. The experiment is not `stopped` or `finished`, else `experiment_closed`.
3. The slot exists, else `slot_unknown`.
4. The latest attempt is `planned` and has no run, else `slot_taken`.
5. The arm's agent (`arms[arm].agent`) equals the run's agent: the base id, or `<id>@<variant>` for a variant run.
   Otherwise `slot_arm_mismatch`.

A refusal raises `AdmissionError`, which `POST /api/v1/runs` returns as 409 `{code, message}`. The whole admission
transaction is rolled back, so the run, the reservation and the slot are all unchanged. The budget checks
(`insufficient_budget`, `no_account`) share the transaction, so they roll the slot back too. On success the slot
becomes `submitted` with the run id, the run row gets the six experiment columns, and the `task.created` event
carries the slot.

### Run and event fields

- `RunRecord.experiment`: `{id, arm, seed, noise, repeat, attempt}` (`id` is the experiment id), or null.
- `task.created` payload: when a slot is linked, an `experiment` key holds `{experiment_id, arm, seed, noise, repeat,
  attempt}`. The key names differ from `RunRecord.experiment` (`experiment_id` rather than `id`).

### Counts

`ExperimentRecord.counts` is computed from every slot row, using only each slot's newest attempt. Two sets of
buckets are counted separately:

- State: `planned`, `submitted`, `abandoned`, by the slot's state.
- Run, only for a slot in state `submitted` whose latest attempt has a run. Each such slot falls into exactly one
  bucket: `in_flight` when the run is not terminal, else `infrastructure_loss` when the run's `ending` is
  `infrastructure`, else `succeeded`, `failed` or `cancelled` by the run's status. An abandoned slot's run is not
  counted in any run bucket; it counts as `abandoned` only.

Keys: `planned`, `submitted`, `abandoned`, `succeeded`, `failed`, `cancelled`, `infrastructure_loss`, `in_flight`.

### Ledger methods

- `create_experiment(spec, spec_yaml, *, arms, planned, git_rev, created_by, shuffle_seed=None)`: stores the
  experiment and its slots in one transaction and returns the id. An arm named in `planned` but missing from `arms`
  raises `ValueError`.
- `get_experiment(id)`: an `ExperimentRecord` with counts, or None.
- `list_experiments()`: newest first, without spec bytes.
- `experiment_spec(id)`: the spec bytes as submitted, or None.
- `experiment_slots(id)`: every attempt of every slot, with its run status and ending, ordered by seed, noise, repeat,
  arm and attempt.
- `set_experiment_status(id, status, stop_reason=None)`: sets the status. Raises `ValueError` for an unknown status,
  `UnknownExperiment` for an unknown id, and `AdmissionError` `experiment_finished` when moving out of `finished`.
- `add_attempt(key)`: adds the next attempt (see Attempts) and returns its number.
- `abandon_slot(key)`: marks the latest attempt `abandoned`. Refused with `slot_live` while it is linked to a
  non-terminal run, and with `experiment_finished` on a finished experiment. A slot whose run has finished can be
  abandoned, including on a stopped experiment.
- `admit(..., slot=SlotKey)`: admission with the link above.

### Not implemented yet

- `maef experiment plan` only prints. It stores nothing; `maef experiment run` is what creates an experiment (task 3.5).

## Experiment spec (implemented, phase 3.1)

An experiment spec is one YAML file that says what to compare. It lists two or more arms (each an agent, or an
agent with a variant), one task family, the seeds and noise levels, the number of repeats and the metrics.
Code: `apps/api/maef_api/experiments/spec.py` (models, validation, plan), `cli.py` (`maef experiment`),
`lint.py` (`lint_experiments`), and `schemas/experiment-spec.schema.json`. The CLI does not run anything. Storage is in
the experiment store (above), and the scheduler that runs a stored experiment is in "Experiment scheduler". The CLI
and routes came in task 3.5; the reports and statistics came in phase 4 (see "Experiment report").

Example (`experiments/examples/skill-ablation.yaml`):

```yaml
schema_version: maef.dev/v1alpha1
id: skill-ablation
question: Does the python-sandbox skill help the TDD engineer?
arms:
  with-skill:
    agent: tdd-engineer
  without-skill:
    agent: tdd-engineer@no-python-skill
fixed: [model_profile, sandbox_profile, tools, budget, instructions]
task:
  family: bowling
  noise_levels: [0, 1, 2]
  seeds: {start: 1, count: 5}
repeats: 3
metrics: [hidden_pass_rate, tokens_total, cost_usd, turns]
budget_per_run: {max_tokens: 300000, max_turns: 30}
ceiling_usd: 2.0
```

### Fields

- `schema_version` (required): must be `maef.dev/v1alpha1`.
- `id` (required): matches `^[a-z][a-z0-9-]{1,62}$`. Example: `skill-ablation`.
- `question` (required): one line of text. The plan prints it.
- `arms` (required): a map of at least two arms. Each arm name matches `^[a-z][a-z0-9-]{0,62}$`.
  - `agent` (required): `<agent>` or `<agent>@<variant>`. Example: `tdd-engineer@no-python-skill`.
  - `overrides` (optional): an inline variant with the same fields as a variant in `agent.yaml`. It is applied
    after the named variant, under the same envelope rule. Example: `overrides: {budget: {max_turns: 10}}`.
  - `description` (optional): free text. The plan does not print it.
- `fixed` (optional, default empty): a list of factor names. Each one must be the same in every arm. Example:
  `fixed: [model_profile, tools]`.
- `task` (required):
  - `family` (required): a benchmark family. Only `bowling` exists.
  - `noise_levels` (required): unique integers, each one a level the family supports. Bowling supports `0`, `1`
    and `2`.
  - `seeds` (required): either a list of unique integers `>= 0`, such as `[1, 2, 7]`, or a range
    `{start: 1, count: 5}` (seeds `1` to `5`). `start` is `>= 0` and `count` is `>= 1`.
- `repeats` (required): an integer `>= 1`. Each arm and seed is run this many times.
- `metrics` (required): unique names matching `^[a-z][a-z0-9_]{0,62}$`. Only the shape is checked. The name
  registry check comes with task 4.1.
- `budget_per_run` (optional): a budget with `max_tokens`, `max_turns` or `max_duration_seconds`. It can only
  tighten each arm's budget, as in a run request. Example: `{max_tokens: 300000, max_turns: 30}`.
- `ceiling_usd` (optional): a number above 0, the dollar ceiling for the whole experiment. See Experiment cost guard.
- `design` (optional, default `arms`): `arms`, `one_factor` (the old name of `arms`, same meaning) or `factorial`.
  Under `arms` and `one_factor`, `arms` is required with at least two entries. Under `factorial`, the arms are
  generated and `arms` must be absent. See "Factorial design" below.
- `base`, `base_overrides`, `factors`, `fraction` (optional): only with `design: factorial`. Any of them under `arms`
  is refused, as `<fields> only apply to design: factorial`.
- `split` (optional): one split name (`dev`, `validation` or `test`), or a list of them. It selects the split(s) the
  experiment runs. Setting it opts the spec in to held-out splits. See "Held-out seed splits".
- `splits` (optional): a map from `dev`, `validation` and `test` to explicit seed lists. The lists override the hash
  rule for their seeds, and must be disjoint. Setting it also opts the spec in. See "Held-out seed splits".

### Factors

A factor is one part of an arm. The factor vocabulary is `FACTORS` in `spec.py`. Each factor is compared by its
value, so the value is the same whenever the file contents are the same.

| Factor | What it compares |
|---|---|
| `agent` | The base agent id. A variant keeps the base id, so this factor only differs between different agents. |
| `instructions` | A sha256 of the instructions file bytes. |
| `skills` | The skill file names and a sha256 of each file. |
| `tools` | The built-in tool names, sorted. |
| `mcp_servers` | The MCP server references, sorted. |
| `permissions` | The agent permissions, such as `network_open`. |
| `model_profile` | The model profile id and its digest. |
| `sandbox_profile` | The sandbox profile id and its digest. |
| `harness` | `runtime.harness` and `runtime.harness_options`: the loop that runs the agent (`maef`, `deepagents` or `strands`). |
| `runtime_settings` | The other `runtime` fields: the model settings (`temperature`, ...), `skills_mode` and `tool_limits`. |
| `budget` | The effective budget, after `budget_per_run`. |

In the example, `with-skill` and `without-skill` differ only in `skills`. The plan prints `factors under test: skills`.
That line lists every factor whose value differs between arms, in the order above. A spec that compares harnesses
(`harness-comparison.yaml`) prints `factors under test: harness`.

`harness` and `runtime_settings` were added with the harness comparison (H.6). Before them, a spec could not
declare a model setting, `skills_mode` or a harness as fixed, so an arm could change one without the lint noticing.
A factorial spec whose factor changes `skills_mode` lists `runtime_settings` among its factors.

When a fixed factor differs, the message names the field that differs, in brackets after the factor. Each differing
leaf is a dotted path with the two values in JSON, the first arm's value first. For example, an arm that sets
`runtime.model.temperature` to 0.9 while `runtime_settings` is fixed is refused with this message, at `fixed.<index>`:

```
fixed.8: factor runtime_settings is fixed but differs between arms maef and deepagents (model.temperature: null vs 0.9)
```

### Validation rules

- Shape first. The spec is checked against the models (field types, patterns, unique lists, seed ranges, disjoint
  splits). If this pass fails, the checks below do not run, so fix those errors first.
- Task. `task.family` must be a known family. Each noise level must be supported and listed once.
- Design. Under `design: factorial`, the shape is checked first (`base`, at least two factors, each with at least two
  levels, slug names, no `--` in a name). Then the arms are generated and the overlays must touch disjoint fields
  (see "Factorial design"). Under `arms` or `one_factor`, `base`, `base_overrides`, `factors` and `fraction` are
  refused.
- Arms must resolve. Each `agent` must name an existing agent or variant, and its profiles must exist. An arm with
  an `overrides` block must not widen the base agent, using the same rule as `agents/<agent>/agent.yaml` variants.
  An override that widens is reported at `arms.<name>.overrides`.
- Identical arms are refused. Arms are compared by their effective content: the effective agent, the digests of its
  files and MCP manifests, and the digests of its profiles. The variant name is not part of this. So a variant
  whose overlay changes nothing is identical to its base, and the comparison would test nothing. The message is
  `arms a and b are identical`.
- Fixed factors must match. Each name in `fixed` must have the same value in every arm. An unknown name is refused.
  A mismatch is reported with the differing field (see "Factors"). `harness` is not fixed in the harness comparison,
  so the arms may differ in it; every other factor in its `fixed` list is the same in all three arms.
- The same budget for every arm. Each arm's effective budget (its agent budget, tightened by `budget_per_run`) must
  be equal. If they differ, set `budget_per_run` at or below the smallest arm budget. The message lists each arm's
  budget.
- Splits must be disjoint: a seed may appear in one split only. Without `split`, each seed in `splits` must be one of
  the spec's seeds. With `split`, the selected split(s) must hold at least one planned seed, and a `{start, count}`
  range must yield `count` seeds (the error is at `split`, for example `only 0 seed(s) fall in split test`).

### Error format

Each problem is one line on stderr: a dotted path, a colon, then the message. Example:

```
arms.c.agent: agent tdd-engineer has no variant 'nope'; known: no-python-skill
```

List items use their index: `splits.x.0`, `fixed.0`. A problem with no place in the file has no path, such as
`unreadable or invalid YAML: FileNotFoundError` for a missing file. A `missing_model_profiles` code is set when an
arm cannot resolve because `model-profiles/` does not exist. The CLI prints the message only. Lint uses the code.

### Plan order

`plan_runs` expands the spec into one run per combination. The order is seed, then noise level, then repeat (from
1), then arm, in spec order. So the arm changes fastest. The plan does not shuffle the runs. The scheduler decides
the execution order, later.

Example for the example spec: 5 seeds times 3 noise levels times 3 repeats times 2 arms gives 90 runs.

### Factorial design (implemented, task 4.6)

`design: factorial` generates the arms from factors. The code is `apps/api/maef_api/experiments/factorial.py`, and
`spec.py` checks it.

- `base` (required): an agent reference, `<agent>` or `<agent>@<variant>`. Every arm starts from it.
- `base_overrides` (optional): one variant overlay that every arm shares.
- `factors` (required, at least two): a map of factor name to levels. Each factor needs at least two levels, and each
  level is an inline variant overlay with the same fields and envelope rule as `arms.<name>.overrides`.
  Factor and level names match `^[a-z][a-z0-9]*(-[a-z0-9]+)*$` and must not contain `--`.
- `fraction` (optional): `1/2`, `1/4`, `1/8` and so on (a power of two). Every factor must have exactly two levels.
  The number of factors and the fraction must have standard generators: `(k, p)` is one of `(3,1)`, `(4,1)`,
  `(5,1)`, `(5,2)`, `(6,1)` to `(6,3)`, `(7,1)` to `(7,4)`, where `k` is the factor count and `p` the power of
  the fraction. So fractions work for 3 to 7 factors. Factors are lettered A, B, C ... in file order.
- `arms`: must be absent. It is generated.

**Arms.** Without `fraction`, the arms are every combination of levels, with the first factor varying slowest. With
`fraction`, they are the rows of the fraction. An arm's name is `<factor>-<level>` for each factor, joined with `--`,
for example `skill-with-skill--tool-without-tool`. A name longer than 63 characters is refused. An arm's overlay is
`base_overrides` merged with its chosen levels' overlays. A `description` is not part of an arm. A cell whose levels
overlay nothing runs the base unchanged.

**Refusals.** Each is an `invalid_spec` problem with a dotted path.

- Two overlays that set the same field, when they belong to different factors or to a factor and `base_overrides`.
  Two levels of one factor may set the same field. A list edit (`skills`, `tools`, `mcp_servers`) is one field, and
  a map (`runtime`, `permissions`, `budget`) is walked to its leaves. A field clashes with another when one path is a
  prefix of the other. The message is `... sets X and ... sets Y ...`.
- Two factors that change the same `FACTORS` key (see the Factors table). Each level is resolved alone on top of the
  base, and the changed keys are compared. The message is `factors f and g both change ...`. This is checked at
  `factors.<g>`.
- An arm that differs from the base in a factor none of its levels change, at `arms.<name>`.
- Identical arms, and arms with different budgets. The existing rules apply to generated arms too.
- `fixed` still applies: a factor named there must not differ between arms, so it cannot name a factor the design
  changes.

**Output.** `plan` and `estimate` print `design: factorial` and one `  factor <name>: <levels>` line per factor. Then
either `full factorial: every combination of levels`, or the fraction block: the fraction, the factor letters, the
generators, the defining relation, the resolution (`III`, `IV` and so on), the confounded effects up to two-way (one
line each, joined with ` = `), and the effects clear of each other. Aliases of order 3 and higher are not listed.
`plan --json` and `estimate --json` add a `design` object: `{design, factors, cells, fraction}`. `cells` maps each
arm to its `{factor: level}`. `fraction` is null for a full factorial, or the fraction object (`fraction`, `k`, `p`,
`arms`, `letters`, `generators`, `defining_relation`, `resolution`, `alias_sets`, `clear_effects`, `note`).

**Running.** A generated arm carries inline overrides, and a run carries them (see "Inline overrides on runs"). So
`POST /experiments` and `maef experiment run` accept a factorial spec, and `attribute` reads the finished experiment.

### CLI

Both commands read the project folder, not the spec's folder. The project is `MAEF_HOME`, else the nearest parent
folder with `maef.toml`, else the source checkout. The spec file can be anywhere.

- `maef experiment validate SPEC.yaml`: prints `ok: <id> (<arms> arms, <runs> runs)` and exits 0.
- `maef experiment plan SPEC.yaml`: validates, then prints the runs. It exits 0.
  - Text output: `experiment:`, `question:`, `arms:` with one `  <name>: <agent reference>` line per arm,
    `factors under test:`, `runs:`, then a header `arm seed noise repeat split` and one row per run. A run with no
    split shows `-`.
  - `--json` prints one object with `id`, `question`, `arms` (name to agent reference), `differing_factors`,
    `runs` (each `{arm, seed, noise, repeat, split}`, with `split` set to `null` when there is none), `count` and
    `split_counts` (`{split: {runs, seeds}}`, for the splits that have runs). A factorial spec adds `design` (see
    "Factorial design").
  - Text output also prints `splits (runs): dev 12 runs/3 seeds, validation ...` after the run count. A legacy spec
    (neither `split` nor `splits`) whose plan has test seeds also prints the unacknowledged-use warning (see
    "Held-out seed splits").
- `maef experiment validate SPEC.yaml` prints the split counts on its `ok:` line, for example
  `ok: <id> (<arms> arms, <runs> runs; splits: validation 40 runs/2 seeds)`.

Exit codes:

| Code | When |
|---|---|
| 0 | The spec is valid (and the plan printed). |
| 1 | No project folder was found, so the spec cannot be checked. The message starts with `error:`. |
| 2 | The spec has errors, the file cannot be read, or the arguments are wrong. Errors go to stderr. |

A missing `model-profiles/` folder is an error for these commands. Only lint downgrades it (see below).

### Lint

`maef lint` (this repository, or a path) checks every `experiments/**/*.yaml` with the same rules as `validate`.
Each error is a finding of severity `error`. A missing `model-profiles/` folder is a warning, because clean
checkouts and CI do not have model profiles. `maef lint` exits 1 when there is an error, and 0 when there are only
warnings.

### Not implemented yet

- Saving a plan. `maef experiment plan` only prints. Experiments are created by `maef experiment run` (task 3.5).
- The metric name registry check. Metric names are only checked for shape (task 4.1).

## Agent variants (implemented, phase 2.6)

A variant is a named overlay on one agent. `agent@variant` runs the agent with the overlay applied. It lets an
experiment arm be defined in `agent.yaml` without copying the agent folder. Code: `apps/api/maef_api/variants.py`
(merge rules, error codes), `models.py` (`Variant`), `definitions.py` (digest and pinning).

Declare variants under `variants:` in agent.yaml. Each key is a variant name. Every field is optional:

```yaml
budget:
  max_tokens: 600000
  max_duration_seconds: 1800
  max_turns: 40
variants:
  no-python-skill:
    description: Ablation - without the python-sandbox skill.
    skills: {remove: [skills/python-sandbox.md]}
  short-run:
    description: A shorter prompt, another model profile and fewer turns.
    instructions: SYSTEM-SHORT.md
    runtime: {model_profile: ollama-qwen3-8b}
    budget: {max_turns: 20}
```

The file named by `instructions` must exist in the agent folder, and the profile must exist. Lint checks both.

- Names match `^[a-z][a-z0-9-]{0,62}$`. Anything else fails validation.
- `instructions`, `skills`, `tools`, `mcp_servers`, `permissions`, `runtime`, `budget` and `description` are the only
  keys. Unknown keys fail validation.

Merge rules (`apply_variant`):

- An unset field keeps the base value.
- `instructions` is a scalar and replaces the base value.
- `runtime`, `permissions` and `budget` are maps and merge field by field. `budget: {max_turns: 20}` changes only
  `max_turns`.
- `skills`, `tools` and `mcp_servers` are lists. A plain list replaces the base list. `{add: [...], remove: [...]}`
  edits it. `remove` drops names first; each removed name must be in the base list. Then `add` appends names not
  already present, so order is kept and nothing is duplicated.
- Removing a name the base does not have is `invalid_variant`.

Envelope. The base agent is the limit. A variant may not widen the run:

- `tools` and `mcp_servers` may only drop names or keep the base's names.
- `permissions.network_open: true` is refused unless the base sets it too.
- `budget.max_tokens`, `budget.max_duration_seconds` and `budget.max_turns` may be equal to or lower than the base.

Variants may change `instructions`, `skills`, `runtime.model_profile`, `runtime.sandbox_profile`, `runtime.model` and
`runtime.skills_mode` freely, and `runtime.tool_limits` within the global limits. Those are the usual things under test. A widening variant fails with `variant_widens`. The effective definition has no variants.

Pinning. The effective definition (base plus overlay) is what gets pinned, digested and run.

- The definition digest is computed over agent.yaml, the pinned files and MCP manifests. For a variant, a `variant`
  record with the variant name is appended. The base agent adds nothing, so base digests do not change.
- Two variants with the same files still have different digests, because the name differs.
- The worker recomputes the digest from the bytes it was handed and the variant name. If they differ, the run is
  rejected with `definition_mismatch`.

Recording:

- `runs.variant` (SQLite migration 10, Postgres migration 3) holds the name, or NULL for the base agent.
- `RunRecord.variant` and `RunPreview.variant` carry the same value.
- The run manifest has `conditions.agent.variant`. Its `digest` therefore changes with the variant.
- `agent_id` stays the base id. A variant run has `agent_id: tdd-engineer` and `variant: no-python-skill`.

API errors. The reference is `<agent>` or `<agent>@<variant>`. These apply to `POST /api/v1/runs/preview` and
`POST /api/v1/runs`:

| Code                | HTTP | Body                                                       | When                                             |
|---------------------|------|------------------------------------------------------------|--------------------------------------------------|
| `unknown_variant`   | 404  | `{"detail": {"code", "message", "known": [names...]}}`     | The agent has no variant with that name.         |
| `invalid_reference` | 409  | `{"detail": {"code", "message"}}`                          | Malformed reference, such as `agent@Bad_Name`.   |
| `invalid_variant`   | 409  | `{"detail": {"code", "message"}}`                          | A `remove` names something the base lacks.       |
| `variant_widens`    | 409  | `{"detail": {"code", "message"}}`                          | The variant widens tools, MCP servers, network or budget. |

An unknown agent is still `404 Agent not found`. The check for the agent comes before the variant check. The
`known` list is sorted. The CLI and client show the code and message.

Lint (`maef lint`). Each variant is applied and checked the same way as the base. Its problems are reported with
the prefix `variants.<name>: ` on the agent.yaml path, for example `variants.no-python-skill: ...`. These include
a widening variant, a missing or non-UTF-8 file, a duplicate skill, an unknown tool and an unknown profile. Problems
the base already has are not repeated for each variant. All of these are errors.

### Inline overrides on runs

`RunRequest.overrides` takes an inline variant overlay: the fields of a variant under `variants:`, with the same envelope
rule as an experiment arm's `overrides`. It is sent as `overrides` in the body of `POST /api/v1/runs` and
`POST /api/v1/runs/preview`, and `MaefClient.submit` and `preview` take `overrides=`. The overlay is applied after the
named variant, if the reference has one. It never widens the base agent. A widening overlay returns 409 `variant_widens`,
and a field that is not a variant field returns 422, and nothing is admitted.

- The effective overlay is pinned as canonical JSON: sorted keys, no spaces, only the fields the author set, nulls
  included. It is `PinnedDefinition.overrides_bytes`.
- `definition_digest` adds an `overrides` record only when an overlay is present. A run without one keeps the digest it
  had before.
- The worker re-derives the effective agent from `agent.yaml`, the variant and the overlay bytes, and checks it (for
  every run, overlay or not). A changed, dropped or swapped overlay ends the run with `definition_mismatch`, before any
  model call.
- The run manifest records `files["overrides.json"]`, the sha256 of the overlay bytes, only for an overlay run.
- Experiments use the same path. An arm with `overrides` runs with its overlay, and each run's digest equals its arm's
  planned digest. Cost estimates price the arm from its effective profile.
- There is no schema migration. The overlay travels inside the run's pinned definition.

## Run manifest (implemented, phase 2.1)

Every agent run records the conditions it starts under before its first model call: the `run-manifest.json` artifact (`application/json`, model `manifest.RunManifest`, JSON Schema `schemas/run-manifest.schema.json`). Not to be confused with `run.manifest`, the result event written at the end.

- `manifest_version` (`"1"`), `digest`, `sections`, `conditions`, `context`.
- `conditions` holds everything that could change the run:
  - `agent`: id, version, git_rev, dirty, definition_digest, variant (null for the base agent), the sha256 of every pinned file (agent.yaml, instructions, skills, `mcp-servers/<id>.yaml`, and `overrides.json` for a run with an inline overlay), skills, tools, mcp_servers, and the effective budget;
  - `model`: profile id, version and digest, dialect, vendor, the endpoint as requested (kind, base URL or region, model id, routing), credential_ref (a name, never a value), timeout and retries, and `provider_pin` (`{order, allow_fallbacks}`). `conditions.model.provider_pin` is omitted when the profile sets no pin, so manifests stored before phase 2.3 keep their digest;
  - `settings`: every known request setting (`max_output_tokens`, `reasoning_effort`, `temperature`, `top_p`,
    `seed`) and every `runtime.model.extra` key, as `{status, value, wire_name}`. `status` is `sent`, `unset` or `ignored` (`ignored`: the agent set it, the adapter cannot send it and it is in `optional`; `wire_name` is then null). `rejected` appears only in the `run.settings` event, because the manifest is written before the first call. It mirrors what the adapters send (see "runtime.model");
  - `prompt`: the system prompt and first message, exactly as sent;
  - `tools`: the exact tool definitions sent, in order, with the MCP server that provides each;
  - `sandbox`: profile, digest, image, image_digest (null for a tag-only image), image_pinned and limits; null when there is no sandbox;
  - `mcp_servers`: id, version, manifest digest, image, network and allowlist for each server;
  - `harness`: name `maef`, package version, source commit and dirty flag (null when running from a wheel),
    `skills_mode`, `exec_timeout_seconds` and `max_tool_result_bytes` (the effective tool limits; see
    "runtime.skills_mode and runtime.tool_limits");
  - `environment`: OS, release, machine, Python, and the container runtime (name, version, rootless) when one is used.
- `digest` is the sha256 of the canonical JSON of `conditions`: keys sorted, separators `,` `:`, UTF-8 without ASCII escaping. `sections` holds the sha256 of each top-level part, so two runs can be compared part by part. `manifest.verify()` recomputes both. The artifact bytes are themselves canonical JSON.
- `context` holds run_id, recorded_at, hostname and record_transcript. It is stored but never digested, so two runs with the same inputs have the same `digest`.
- Event `manifest.recorded` carries `{digest, manifest_version, artifact_digest, sections}`. The ledger copies the first well-formed `digest` onto the run record as `manifest_digest` (`RunRecord.manifest_digest`; SQLite migration 9, Postgres migration 2). Later or malformed values are ignored.
- If the manifest cannot be stored, a `manifest.failed` `{code}` event is written, the model is never called, and the run ends `failed`/`artifact_error` (an infrastructure loss).
- `bench` grading does not count `run-manifest.json` as a deliverable.

## Served model (implemented, phase 2.2)

Each model call records what the provider said served it, and each run records whether those answers agreed across
its turns. Code: `models.py` (`ServedModel`, `RunRecord.served_consistent`, `RunRecord.served_values`), `served.py`
(`served_summary`), the three adapters, `harness.py` (the event and the transcript line), `ledger.py` (`_settle`) and
`experiments/report.py` (`served_model`).

### What each adapter captures

- `openai-compatible` (also used for Ollama and local servers): `model_id` from the reply's `model`, `provider` from its
  `provider` field and `system_fingerprint` from `system_fingerprint`. A value is kept only when it is a string, cut to
  200 characters. `route` is always None: no route field is read from the reply.
- `anthropic`: `model_id` from the reply's `model`. The other fields stay None.
- `bedrock-converse`: an empty `ServedModel`. Converse only echoes the requested id, and that id is never copied (see
  below).

### The event and transcript fields

`model.response` carries `served` when the turn reported at least one field. It is an object with all four keys
(`model_id`, `provider`, `system_fingerprint`, `route`), with null for each field the provider did not report. When
nothing was reported, the key is omitted. An `assistant` record in `transcript.jsonl` carries the same object under the
same rule.

### The consistency rule

`served_summary` (`served.py`) reads the `served` objects of the run's `model.response` events, in order:

- A turn counts only when `model_id`, `provider` or `system_fingerprint` is set. A turn that reported only `route` does
  not count.
- Only `model_id`, `provider` and `system_fingerprint` are compared. `route` is stored but never compared.
- A field is compared only when every counting turn reported it. A field missing on some counting turns is not
  compared, so a missing field never counts as disagreement.
- `served_consistent` is true when every compared field has one value across the counting turns, false when one of them
  has two or more, and null when no turn counts.

Four cases:

- Consistent: turns 1 and 2 both report `model_id: "m-a"`, `provider: "p"`. Result: `served_consistent: true`.
- Inconsistent: turn 1 reports `model_id: "m-a"`, turn 2 reports `model_id: "m-b"`. Result: `false`.
- Partial: turn 1 reports `model_id: "m-a"` and `provider: "p"`; turn 2 reports only `model_id: "m-a"`. `provider` is not
  compared, because turn 2 did not report it. Result: `true`.
- Not reported: no turn reports anything, as with Bedrock. Result: `served_consistent` and `served_values` are null.

### Run columns

`runs.served_consistent` (boolean) and `runs.served_values` (JSON text) are set when the run settles, from its
`model.response` events. They exist from SQLite migration 16 and PostgreSQL migration 9. `served_values` is a list of
`{model_id, provider, system_fingerprint, count}`, one entry per distinct tuple, with `count` the number of counting
turns that had it, most frequent first. A field a turn did not report is null in its entry. A run that has not settled,
or that reported nothing, has both columns null.

### Why requested ids are never copied

The id a run asked for is not evidence of what answered: a router, an alias or a provider rewrite can serve another
model. So an adapter writes a field only from the provider's reply. Copying the requested Bedrock id would record what
was asked for, and every such run would look consistent with the request.

### Provider pin checking (phase 2.3)

A model profile may set `provider_pin` (`ProviderPin`: `order`, a list of at least one provider name, and
`allow_fallbacks`, default false). The openai-compatible adapter sends it as the request's `provider` object,
`{order, allow_fallbacks}`, and only when it is set. After each model call the harness (`harness._pin_miss`) takes
the provider the reply reported (`served.provider`) and compares it with `order`, by exact name and case-insensitively:

- No pin, or no provider reported: no check.
- Provider in `order`: no mismatch.
- Provider not in `order`, `allow_fallbacks: false`: after the turn's `model.response` and `usage.recorded` events,
  `model.error {turn, code: "provider_mismatch", expected, served}` is written and the run ends `failed` with reason
  `provider_mismatch`. That reason is in `INFRASTRUCTURE_REASONS` (`endings.py`): the run is an infrastructure loss,
  it is not scored, and an experiment retries the slot. The turn's tokens are still charged, and its tool calls are
  not run.
- Provider not in `order`, `allow_fallbacks: true`: the run continues, and that turn's `model.response` carries
  `provider_pin_warning {expected, served}`.

## Model proxy (implemented, H.1)

`apps/api/maef_api/proxy.py` serves an OpenAI-compatible front over one run's `ModelAdapter`, so a harness inside the
sandbox can reach the model without holding the provider credential, the model choice or the budget. Every request
goes through `ModelAccountant.call` (`model_call.py`), the same code as the built-in loop. The worker starts it, for
external-harness runs only (see "Harness seam"); the CLI and API do not start it.

**Endpoints.** `POST /v1/chat/completions`, `POST /v1/responses`, `POST /v1/messages`,
`POST /v1/messages/count_tokens` and `GET /v1/models`.
`/v1/models` lists the run's one model id. For external harnesses the app also serves `POST /mcp/<server id>` (H.5, see
"MCP servers for external harnesses").

**Auth.** `Authorization: Bearer <key>`, or `x-api-key: <key>` (the Anthropic SDKs) - the bearer is tried first, then
`x-api-key`. A key is `secrets.token_urlsafe(32)`, compared with `hmac.compare_digest`, and is never logged or put in an
event. It works only between `attach` and `detach`, so the run's end revokes it. A missing, wrong or revoked key gets
401 `invalid_api_key` and no adapter call.

**OpenAI Responses.** `POST /v1/responses` takes the Responses request shape (`instructions`, `input` as a string or
items `message`, `function_call` and `function_call_output`, flat function `tools`, `max_output_tokens`, `stream`) and
answers with a `response` object (`output` items `message` and `function_call`, `usage` with `input_tokens`,
`output_tokens`, `total_tokens` and the detail counts). A length stop gives `status` `incomplete` with
`incomplete_details.reason` `max_output_tokens`. A stream is the SSE sequence `response.created`,
`response.in_progress`, the output item events, then `response.completed` or `response.incomplete`, each with a
`sequence_number`. Built-in tools are 400, and `reasoning` input items are dropped. It goes through the same
accountant, so events, usage, transcript and budget match a chat-completions call. Errors are OpenAI-shaped.

**Anthropic Messages.** `POST /v1/messages` takes the Messages request shape (`system`, `messages` with text,
`tool_use` and `tool_result` blocks, `tools` with `input_schema`, the required `max_tokens`, `stream`) and answers in
the Messages shape (`content` blocks, `stop_reason` `end_turn`/`tool_use`/`max_tokens`, `usage` with cache fields),
or as the SSE sequence `message_start`, `content_block_start`/`delta`/`stop`, `message_delta`, `message_stop`. It goes
through the same accountant, so the events, usage, transcript, budget and refusals match a chat-completions call.
Errors on these routes are Anthropic-shaped (`{"type": "error", "error": {...}}`). `count_tokens` returns a
character-based estimate (4 characters per token) and never calls the model. `thinking` blocks are dropped; the
other request fields are ignored and recorded like the chat ones.

**Request translation.**
- `model` is ignored. The run's profile decides the model.
- Honoured: `messages`, `tools`, `max_tokens` or `max_completion_tokens`, `stream`, `stream_options`.
  - `system` and `developer` messages join into the system prompt.
  - `user`, `assistant` (with `tool_calls`) and `tool` (with `tool_call_id`) messages are translated.
  - Content must be a string or text parts. Other part types are 400.
  - `tools` must be function tools.
- The client's `max_tokens` or `max_completion_tokens` can only narrow the run's output cap. The effective cap is
  recorded as `max_output_tokens` on `model.request`.
- Not forwarded: sampling and other unknown fields (`temperature`, `top_p`, `seed`, `reasoning_effort`, ...) and
  `tool_choice` unless it is `auto` or absent. Their sorted names are recorded as `client_params_ignored` on
  `model.request`, which omits the key when nothing was ignored.
- A tool call whose arguments are invalid JSON reaches the client as `{}`.

**Responses.**
- Non-streaming: a `chat.completion` with `choices[0].message` (content, `tool_calls`, `reasoning`) and `usage`.
  `finish_reason` maps `end_turn` to `stop`, `tool_use` to `tool_calls` and `max_tokens` to `length`.
- `stream: true`: the complete adapter response is sent as `chat.completion.chunk` events (role, reasoning, content,
  tool calls, then a final chunk with `finish_reason` and `usage`), then `data: [DONE]`. The adapters do not stream
  upstream yet.

**Refusals.** These happen before any adapter call. Each writes `model.refused {turn, code, stop}`, where `stop` is
the budget guard's reason. `budget.*` event types stay reserved for the ledger.

| Case | HTTP | `code` | `type` | `stop` |
|---|---|---|---|---|
| run cancelled | 403 | `run_not_active` | `permission_error` | `cancelled` |
| tokens spent, or the call does not fit the reservation | 429 | `budget_exhausted` | `insufficient_quota` | `tokens_exhausted` |
| turns spent | 429 | `budget_exhausted` | `rate_limit_exceeded` | `turns_exhausted` |
| duration spent | 429 | `budget_exhausted` | `rate_limit_exceeded` | `duration_exhausted` |

**Errors.**

| HTTP | `code` | When |
|---|---|---|
| 401 | `invalid_api_key` | key missing, wrong or revoked |
| 400 | `invalid_request` | body is not JSON, or fails translation (no messages, bad role, non-text content, bad `max_tokens`) |
| 400 | `setting_rejected` | the provider rejected a non-optional `runtime.model` setting |
| 413 | `request_too_large` | body over `MAX_BODY_BYTES` (16 MiB); checked from `Content-Length` before the body is read, and again after it |
| 502 | `provider_error` | the adapter failed after its own retries |
| 502 | `provider_mismatch` | the provider served the call outside its pin, without fallbacks |

Malformed requests are rejected before any accounting. Refusal and failure responses use the OpenAI error shape
`{error: {message, type, param, code}}`, and the client sees only the class of failure. The detail is in the events.

**Accounting.** The events for an accepted call are the ones `ModelAccountant.call` writes for the built-in loop:
`model.request`, `model.response`, `usage.recorded`, the transcript record when it is on, and `model.error` on
failure. A proxied run and a direct run give the same events, tokens, transcript and upstream request bodies. A golden
test in `tests/test_proxy.py` checks this against a fake model.

**Serving.** `serve_proxy(app, host, port)` requires an explicit `host`, with no default. Port 0 picks a free port.
It runs uvicorn in a daemon thread. `proxy_client(profile, session, base_url)` builds the OpenAI-compatible client
that `execute(..., via_proxy=session)` uses. In that mode the loop does no accounting of its own, and the proxy
records every call.

**Socket.** For external harnesses the worker serves the proxy on a Unix socket, not TCP, through `serve_proxy_unix`
(see "Harness seam"). The built-in loop calls its adapter directly and does not use the proxy.

## Harness seam (implemented, H.2)

Code: `apps/api/maef_api/harnesses.py` (registry and options), `harness_run.py` (run.json, exit codes, the
worker's `ModelProxyHost`), `model_relay.py` (the relay), `proxy.py` (`serve_proxy_unix`), `sandbox.py`
(`network="model-proxy"`), `worker.py` (`_run_external`) and `harnesses/stub/`. The design is in `docs/HARNESSES.md`.

**Definition.** `runtime.harness` (string, default `maef`) and `runtime.harness_options` (object, default `{}`) are on
`AgentDefinition.runtime`. A variant's `runtime.harness` replaces the base's, and its `harness_options` replaces the
base's as a whole (`{}` clears them). `harnesses.problems` checks both when a definition loads and when a variant is
built. It refuses an unknown harness name, options that fail the entry's options model (`extra="forbid"`), and
`mcp_servers` on a harness whose entry has `supports_mcp: false`. Only the stub refuses them; `maef`, `deepagents` and `strands` accept them (H.5, see "MCP servers for external harnesses").

**Registry.** `REGISTRY` in `harnesses.py`, by name:
- `maef`: no image (the built-in loop runs in the worker); no options; MCP allowed.
- `stub`: image `localhost/maef-harness-stub:local`; framework `python-stdlib`, version `1`; command
  `python /opt/maef-harness/entry.py`; options `max_chars` (optional, 1 to 1,000,000; the reply is cut to it before
  `output.md` is written); MCP refused.

The stub image is built locally and is not pinned by digest, so a worker runs it only with
`MAEF_ALLOW_UNPINNED_IMAGES=1`. Shipped framework images are to be pinned by digest (H.3, H.4).

**Worker path.** `Worker._run` sends an entry that has an image to `_run_external`, which:
1. refuses with `sandbox_unavailable` when there is no sandbox or the agent has no sandbox profile (a harness always
   runs in a container, whatever its tools);
2. gets the relay spec from `ModelProxyHost.ensure()`, which starts the proxy on first use. It refuses with
   `model_proxy_unavailable` if the socket cannot be created;
3. opens the run's key on the proxy with the agent's adapter, builds `run.json` and stages it in a temporary directory;
4. provisions the container with the entry's image and `network="model-proxy"`, with the staged directory mounted
   read-only at `/maef`;
5. runs the entry point and collects `/workspace/out/`. The ending comes from `harness_ending`.

On every path the run key is revoked (`proxy.detach()`), the container is torn down (`sandbox.torn_down`) and the
staged directory is removed.

**run.json.** `build_run_json` returns a document of `schema_version` (`"1"`), `run_id`, `instruction`,
`system_prompt`, `skills` (paths under `/maef/skills/`), `tools` (name, description and input schema of each granted
built-in tool), `model_settings` (information only; the proxy applies the agent's settings regardless),
`harness_options`, `limits` (`max_tokens`, `max_duration_seconds`, `max_turns`, `max_output_tokens`,
`exec_timeout_seconds`, `max_tool_result_bytes`) and `output_dir` (`/workspace/out`). It has no key and no credential,
and it is written with sorted keys. Example in `docs/HARNESSES.md`, "run.json and exit codes".

**Exit codes.** The entry point's exit status decides the ending when neither the user nor the proxy has ended the run:
`0` gives `succeeded`/`completed`; `1` gives `failed`/`harness_failed` (an agent ending: the harness ran and did not
finish the task); any other code, a signal, or a negative code gives `failed`/`harness_error:<code>` (an
infrastructure ending). Output past the 8 MiB cap gives `harness_error:output_limit` and a kill by the worker gives
`harness_error:killed`. Precedence, first match wins: cancel (`cancelled_by_user`); a proxy refusal or failure (its
reason, such as `tokens_exhausted` or `provider_error`; the container is stopped at once); the duration
(`duration_exhausted`); the output cap or a kill; the exit code.

**Network and socket.**
- Each external-harness run gets its own internal network (`network create --internal`; `--disable-dns` on podman).
  The harness container joins only that network and has no socket mount. Its only host mount is the read-only `/maef`
(its `/workspace` and `/tmp` are tmpfs).
- The relay (`model_relay.py`, stdlib only, run in the pinned Python image) also joins only that network. It is the one
  container that mounts the worker's socket directory, read-only at `/run/maef-proxy`. It listens on TCP 8080, accepts
  clients from the network's subnets only and forwards each connection to one Unix socket. A client cannot name a
  destination, the relay does no DNS and it does not read what it carries. The relay container is read-only,
  `cap-drop=ALL`, with 64 MiB, 64 processes and 0.5 CPU.
- The harness's `OPENAI_BASE_URL` is `http://<relay IP>:8080/v1`.
- `ModelProxyHost` serves the proxy with `serve_proxy_unix` on `proxy.sock`, inside a `maef-proxy-*` directory the
  worker makes `0700`; the socket is `0600`. There is no TCP listener. One proxy serves all the worker's runs, and each
  run has its own key. `stop()` removes the directory.
- Relay user. Rootful: the worker's uid and gid (`--user`). Rootless podman: `--userns=keep-id` with the same user.
  Rootless docker: `0:0`, since docker maps the worker's uid to root. The rootless paths are implemented but not yet
  run.
- The entry point receives `OPENAI_BASE_URL`, `OPENAI_API_KEY` (the run key) and `MAEF_RUN_JSON`. They are passed with
  `-e NAME`, with the values in the CLI process's environment, so they are in neither argv nor the container's
  environment (`inspect`).
- Never in logs, events, the manifest or run.json: the run key, the provider credential, prompts, replies and the
  harness's stdout or stderr (each is capped and discarded).

**Manifest.** `conditions.harness` (`HarnessConditions`) always has `name` (`maef` for the built-in loop), `version`,
`source_commit`, `source_dirty`, `skills_mode`, `exec_timeout_seconds` and `max_tool_result_bytes`. An external harness
adds `image`, `image_digest` (omitted when the image is referenced by tag only), `image_pinned`, `framework`,
`framework_version` and `options` (the agent's `runtime.harness_options`). For `maef` those six fields are absent, so a
built-in run's digest is unchanged.

**Events.** `sandbox.provisioned` for an external harness carries `harness`, `network: "model-proxy"` and
`network_open: false`. Also `harness.started` `{harness, framework, framework_version}` and `harness.exited`
`{exit_code, duration_s, timed_out, killed, output_truncated}`.

**Status.** Verified end to end on rootful docker. The rootless podman and rootless docker paths are implemented but
not yet run.

## MCP servers for external harnesses (implemented, H.5)

Code: `apps/api/maef_api/mcp_bridge.py` (the JSON-RPC bridge), `proxy.py` (`POST /mcp/<server id>`), `harness_run.py`
(`mcp_endpoints`, `MAEF_MCP_SERVERS`, `run.json`), `worker.py` (`_start_mcp`), and the entry points in
`harnesses/deepagents/` and `harnesses/strands/`. The design is in `docs/HARNESSES.md`, "MCP servers".

**Which servers.** `deepagents` and `strands` have `supports_mcp: true`. Their MCP servers are the run's own MCP
containers, started by the same `_start_mcp` as the built-in loop, with the same manifest match, egress proxy and
secret rule. Secrets reach only the MCP container. The harness container is unchanged: no network, and only the relay
to the model proxy.

**Endpoint.** The worker offers each server at `POST /mcp/<server id>` on the model proxy app, behind the same relay
and the run key (`Authorization: Bearer`). It is stateless streamable HTTP: one JSON answer per request, no session,
no server-initiated stream.

| Case | HTTP | `code` |
|---|---|---|
| message answered | 200 | |
| notification (no `id`) | 202, no body | |
| body is not JSON | 400 | `parse_error` (a JSON-RPC error body) |
| body over `MAX_BODY_BYTES` (16 MiB) | 413 | `request_too_large` |
| key missing, wrong or revoked | 401 | `invalid_api_key` |
| run cancelled or ended | 403 | `run_not_active` |
| server id not in the run | 404 | `unknown_server` |
| `GET` or `DELETE` | 405 (`Allow: POST`) | |

A JSON body that is not a valid JSON-RPC message gets a JSON-RPC error inside a 200 answer (`-32600` invalid request,
`-32602` invalid params). The methods are `initialize`, `ping`, `tools/list` and `tools/call`; any other method gets
`-32601`.

**Calls.** `tools/call` runs through `McpToolSet.invoke`, the path the built-in loop uses. Unknown tools are refused,
the run's duration budget and the output cap apply, and calls to one server are serialised.

**Events.** Each call writes `tool.call` and `tool.result` with `turn`, `name`, `server` and the same fields as a
built-in MCP call. Arguments and results are never logged. With the transcript on, each call also writes a `tool`
record. A server's denied egress requests are counted in its `egress.summary`, so `network_attempts` sees them.

**Harness inputs.** `MAEF_MCP_SERVERS` is a JSON list of `{id, transport: "streamable-http", url}`, where each url is
`<relay>/mcp/<id>`. `run.json` gains `mcp_servers`: `[{id, transport, tools}]`, with the tool names as the built-in
loop shows them. The urls are not in `run.json`.

**Exit code 3.** A harness that cannot reach an MCP server exits 3. `harness_ending` maps it to `failed` with
`harness_error:3`, an infrastructure ending.

## Execution (implemented)
`POST /api/v1/runs` returns 202 `{run_id}` when `MAEF_EXECUTION_ENABLED=1` (otherwise 501) after admitting and queuing the run; a separate worker process (`python -m maef_api.worker`) executes it. A turn loop (see below) over the profile's `max_output_tokens`, timeout and retries. Events: `run.started`, then `manifest.recorded` (see Run manifest below; nothing else runs before it), per turn `model.request` (`turn`, `prompt_bytes`, `tools`, and `client_params_ignored` when a proxied call sent parameters the proxy does not forward), `model.response` (`turn`, `stop_reason`, `tool_calls`, `latency_ms`, and `provider`, `response_id`, `model` when the provider reports them), `usage.recorded` (`turn`, `input_tokens`, `output_tokens`, `total_tokens`, `cache_read_tokens`, `cache_write_tokens`, `reasoning_tokens`, and `cost_usd` when reported; `reasoning_tokens` is the part of `output_tokens` spent on reasoning and `cost_usd` is provider-reported and information only; `input_tokens` counts all prompt tokens including cached reads and writes, and the two cache fields are the parts of it served from or written to the prompt cache; events recorded before these fields existed are read as 0), `tool.call` (`turn`, `name`, `argument_bytes`), `tool.result` (`turn`, `name`, `result_bytes`, `is_error`, `duration_ms`), then `run.output`, `run.manifest`, (with `MAEF_RECORD_TRANSCRIPT=1` on the worker, `transcript.recorded` {`records`, `bytes`, `truncated`} just before `run.manifest`, or `transcript.failed` {`code`}), then the terminal `task.*` event. A call the model proxy refuses writes `model.refused` (`turn`, `code`, `stop`) and no `model.request` (see "Model proxy"). 

**Run lifecycle:** `admitted` (queued, claimable) -> `leased` -> `running` -> `succeeded` | `failed` | `cancelled`. Queued runs survive an API restart.

**Worker protocol (`/api/v1/worker/`, `Authorization: Bearer $MAEF_WORKER_CREDENTIAL`, a per-worker credential; 401 if missing, wrong or revoked):** `POST claim` {} -> 200 Lease | 204 (a `worker_id` in the body is ignored: the lease binds to the credential's worker); `POST runs/{id}/heartbeat` {fencing_token}; `POST runs/{id}/events` {fencing_token, wseq, type, payload, status} -> {appended}; `POST runs/{id}/finish` {fencing_token, tokens_used, status, terminal_reason}. Conflicts are 409 `{detail: {code: "fencing" | "sequence_gap"}}`. `wseq` is the worker's own gapless counter from 1: a repeat is ignored (`appended: false`), a gap is refused. Workers may only set status `running` and may not write `task.*` or `lease.*` events. The ledger adds `lease.granted` and `lease.expired`. A lease that is not renewed within `MAEF_LEASE_SECONDS` (default 60) is swept (startup and every 10 s): the run fails as `worker_lost` and its whole reservation is charged. Before running, the worker recomputes the definition digest from the bytes in the lease, and re-derives the agent it will run from `agent.yaml` bytes, the variant and any overlay (`definitions.derive_agent`), comparing it with the lease's parsed `agent` (detail `agent_unreadable` or `agent_mismatch`). Either failure finishes the run `failed`/`definition_mismatch` with 0 tokens, no sandbox and no model call. In-process execution (the ADR-0002 interim exception) is gone.

## Endpoint kinds (implemented)
`endpoint.kind`: `amazon-bedrock`, `openai-compatible` (OpenAI or any local chat/completions server; `base_url`, `token_param`) and `anthropic` (Messages API). `api_dialect` must match the kind. `base_url` must be https, or http on loopback only, with no embedded credentials. `credential_ref` is `aws:default-chain`, `none:local` or `env:NAME`; the key is read from the environment at call time and never stored or logged. HTTP errors record status and class only, never bodies. A missing `usage` block fails the call, since the budget cannot be metered. Other endpoint kinds plug in by adding a kind and an adapter.

## Credentials and egress (implemented)
`Credentials.resolve(credential_ref)` returns an opaque `Secret` (`reveal()` is the only way to read it; repr/str/format print `Secret(***)`) or `None` for `none:local` and `aws:default-chain` (Bedrock uses the boto3 default chain itself). A missing or empty `env:NAME` raises `CredentialError("missing_credential:NAME")`, naming the variable only. Every HTTP model call passes through `EgressPolicy.check` before each attempt: all resolved addresses must be allowed; unspecified, multicast, reserved and link-local (including 169.254.169.254, fe80::/10, fd00:ec2::254) are always denied, IPv4-mapped/compatible IPv6 is evaluated as the embedded v4, loopback is allowed only when the profile host is loopback, and private ranges (RFC1918, 100.64/10, fc00::/7) only with `endpoint.allow_private_network: true`. Plain `http` base URLs require a loopback host or that flag. Redirects are not followed. Known gap (model calls only): DNS is resolved again by the HTTP client at connect time (rebinding TOCTOU). The address rules live in `egress_proxy.classify_address`, shared with the MCP egress proxy, which does not have this gap.


## Conversation, tools and budget guard (implemented)
Neutral types in `adapters/base.py`: `ToolSpec(name, description, input_schema)`, `ToolCall(id, name, arguments, parse_error)`, `Message(role: user|assistant|tool, text, tool_calls, tool_call_id, is_error)`, `ModelResponse(text, tool_calls, stop_reason, input_tokens, output_tokens)`. `stop_reason` is normalised to `end_turn` | `tool_use` | `max_tokens` | `other:<raw>`. `ModelAdapter.converse(system, messages, tools, max_output_tokens, timeout_seconds)` is one non-streaming call; each adapter (openai-compatible, anthropic, bedrock-converse) translates to and from its wire format. The openai-compatible adapter tolerates local servers (Ollama, LM Studio): `arguments` as a string or object, missing tool call ids (`call_<index>`), `finish_reason: stop` with tool calls (treated as `tool_use`), null content, and omits `tools` when there are none. Unparseable arguments keep the call with `{}` and `parse_error`, and the harness returns an error tool result without invoking.

`BudgetGuard(budget, reserved_tokens, max_output_tokens)` (`guard.py`): `check(prompt_bytes)` returns `turns_exhausted`, `duration_exhausted`, `tokens_exhausted` (`tokens_used + prompt_bytes + max_output_tokens > reserved_tokens`) or `None`; `record(input, output)` after each call. A stop reason ends the run `failed` with that terminal reason. Prompt bytes include the system prompt, message text, tool call arguments and tool definitions, and admission counts the tool definitions too.

`ToolSet` (`tools.py`): `specs()` and `invoke(name, arguments) -> ToolResult(content, is_error)`, which never raises. `BuiltinTools` provides read-only `current_time` and `read_agent_file` (`{"path"}`: only the agent's instructions file and listed skills; no symlinks or traversal). Results are capped at 32 KiB with a truncation marker. Events never contain argument or result contents. Terminal reasons: `completed`, `output_truncated`, `unsupported_stop_reason:<x>`, `malformed_response`, `model_error:<Class>` and the guard reasons above.


## Sandbox (implemented)
`SandboxProfile` (`sandbox-profiles/<id>.yaml`, extra fields forbidden): `schema_version`, `id`, `image`, `cpus`, `memory_mb`, `pids_limit`, `workspace_mb` (tmpfs size), `network: none` (only option), `require_rootless` (default true), `user` (default `65534:65534`). `image` must be `...@sha256:<64 hex>`; a tag-only image is refused at provisioning unless the worker env has `MAEF_ALLOW_UNPINNED_IMAGES=1`. `Definitions.resolve` pins it like the model profile (`PinnedDefinition.sandbox`, `sandbox_digest`); it is required, and `ResolveError` otherwise, only when the agent lists a tool in `SANDBOXED_TOOLS` (`run_command`).

Seam (`sandbox.py`): `Sandbox.provision(profile, run_id) -> Session`, `Sandbox.info() -> {runtime, version, rootless}`. `Session`: `exec(argv, *, stdin, timeout) -> ExecResult(exit_code, stdout, stderr, timed_out)` (each stream capped at 64 KiB), `put(path, bytes)`, `get(path) -> bytes`, `teardown()` (idempotent). Paths must be under `/workspace`; `..` is rejected. Adapters: `OciCliSandbox` (podman or docker CLI; `detect_sandbox()`, `MAEF_OCI_RUNTIME`) and `FakeSandbox`. `SandboxUnavailable` (no runtime, not rootless when required, unpinned image, provision failure) is fail-closed.

Tool `run_command` `{argv: [str], stdin?: str}` returns JSON `{exit_code, stdout, stderr, timed_out}` (streams capped at 12 KiB each in the result); per-exec timeout is `min(30 s, remaining run duration)`. Events: `sandbox.provisioned` `{runtime, version, rootless, profile, unpinned_image_allowed}` before `run.started`, `sandbox.torn_down` `{profile}` before the terminal event. A run that needs a sandbox when none is usable ends `failed` / `sandbox_unavailable` with 0 tokens and no model call.


## MCP server manifests (implemented, stdio only)
One file per server in `mcp-servers/<id>.yaml` (`McpServerRegistry`; same id and symlink rules as the other registries), `extra=forbid`: `schema_version`, `id`, `version`, `transport: stdio`, `image` (digest-pinned, or tag-only with `MAEF_ALLOW_UNPINNED_IMAGES=1` on the worker; checked at provisioning), `command` (argv run inside the image), `env` (non-secret values), `secrets` (`ENV_NAME: env:CREDENTIAL_VAR`, resolved on the worker host by `Credentials`, never stored or logged; passed to the container CLI through its process environment, not argv), `network: none|allowlist|open` (with `allowed_hosts`/`allowed_ports` for allowlist), `permission: read-only|side-effects` (declared, not yet enforced), `max_tools` (default 32). Environment names that could alter the host CLI (`PATH`, `HOME`, `LD_*`, `DOCKER_*`, `XDG_*`, ...) are rejected.

Agents reference servers as `mcp_servers: ["<id>@<version>"]`; `Definitions.resolve` requires the manifest version to match exactly. `PinnedDefinition.mcp_servers` holds the manifests and `mcp_bytes` their exact bytes; `compute_definition_digest(agent_yaml, files, mcp_bytes)` digests each as `mcp-servers/<id>.yaml` after `files`, sorted by id (no MCP servers: digest unchanged). The worker re-parses `mcp_bytes` and rejects `definition_mismatch` if they differ from the pinned manifests or the agent's references.

**`AgentDefinition.permissions.network_open`** (default `false`): a manifest with `network: allowlist` or `open` is only admitted when the agent sets it (`ResolveError` otherwise; the worker re-checks and rejects `network_not_permitted`). Each MCP server gets its own container (its image, the agent's sandbox-profile resource limits or conservative defaults, same hardening); `network: open` uses the runtime's default network.

**Network modes.** `none`: `--network=none`. `allowlist` (preferred for any network access): enforced egress proxy, below. `open`: the runtime's default network, **unfiltered** (reaches the LAN and cloud metadata); discouraged, kept for servers that cannot honour `HTTP(S)_PROXY`.

**Allowlist semantics** (`network: allowlist` requires non-empty `allowed_hosts`; `allowed_hosts`/`allowed_ports` are rejected for other modes). `allowed_hosts`: exact hostnames, `*.suffix` (any subdomain of suffix, not suffix itself), or `*` (any host, still subject to the public-address rule). Matching is case-insensitive on the IDNA (punycode) form, trailing dot ignored. `allowed_ports` (default `[443, 80]`) are destination ports; plain HTTP is forwarded only to port 80. Regardless of the host list the proxy resolves the name itself and denies the request if ANY resolved address is loopback, private (RFC1918, 100.64/10, fc00::/7), link-local/metadata (169.254.169.254, fd00:ec2::254), unspecified, multicast or reserved (IPv4-mapped IPv6 evaluated as v4, IP literals and numeric forms included), then connects to the vetted IP (no second resolution: DNS rebinding cannot swap the target). An allowlist agent needs `permissions.network_open` (same permission as `open`).

**Per-run topology** (`OciCliSandbox`, podman and docker): `network create --internal maef-egress-<run>-<rand>` (label `maef.run`); proxy container `maef-proxy-<run>-<rand>` (label `maef.run`; image `sandbox.EGRESS_PROXY_IMAGE`, `python:3.12-alpine` pinned by manifest-list digest; read-only, cap-drop ALL, no-new-privileges, uid 65534, pids/memory/cpu limits, source passed with `python -c`, config as JSON in `MAEF_EGRESS_CONFIG`) started on the default network (`podman` / `bridge`) and then connected to the internal network (podman: the internal network has `--disable-dns` so the proxy keeps the host resolvers); it only serves clients from the internal subnet. The MCP container joins ONLY the internal network and gets `HTTP_PROXY`/`HTTPS_PROXY` (both cases) = `http://<proxy internal IP>:3128` and an empty `NO_PROXY`; traffic that ignores the proxy has no route. Proxy: `CONNECT host:port` and absolute-form `GET|HEAD http://...` (no request bodies); 403 + short reason code on deny, 502 on connect failure, 503 when more than 32 connections are open; per-connection idle timeout 60 s; 256 MiB total bytes per run (then new requests are denied). One JSON line per decision on stdout (host, port, decision allow|deny|error, reason, bytes), never paths, URLs or bodies. Teardown removes the session container, the proxy and the network (idempotent); `cleanup_orphans` also removes labelled networks. `Session.egress_summary()` returns {decisions, hosts, bytes} parsed from the log before teardown.

**Egress events:** `egress.proxy_started` {server, allowed_hosts (count), any_public_host, ports} after `mcp.started`; `egress.summary` {server, decisions: {allow|deny|error: n}, hosts: {host: {decision: n}} (capped at 200 hosts), bytes} after `mcp.stopped`. Residual risks: DNS queries for allowed names go to the host's resolvers (a low-bandwidth covert channel), and `*` lets a compromised server exfiltrate to any public host (use a real host list for servers that handle sensitive data).

**Runtime (`mcp.py`):** newline-delimited JSON-RPC 2.0 over the spawned process (`Session.spawn(argv, env=) -> Process{write, readline(timeout), close}`): `initialize` (protocol `2025-06-18`), `notifications/initialized`, paginated `tools/list` (truncated to `max_tools`), `tools/call`. Tools are exposed as `mcp__<server_id>__<tool>`; descriptions are untrusted (control characters stripped, 1 KiB cap), a tool whose `inputSchema` is not an object is skipped, lines over 1 MiB and malformed JSON are errors, `invoke` never raises. `CompositeToolSet` merges tool sets and rejects duplicate names.

**Events:** `sandbox.provisioned` gains `network` and `network_open` (one per container; MCP containers also carry `server`); `mcp.started` {server, version, tool_count, network}; `mcp.tools_truncated` {server, listed, max_tools}; `mcp.stopped` {server}; `tool.call`/`tool.result` carry `server` for MCP tools. Startup failures finish the run `failed` before any model call: `credential_missing:<ENV>`, `mcp_unavailable:<server>` (the `run.rejected` event has a `code`).

**Admission estimate:** MCP tool specs are unknown at admission, so `Runs.submit` adds a fixed 8 KiB of prompt bytes per server (`mcp.ADMISSION_ALLOWANCE_BYTES`). If the real specs exceed it, the budget guard stops the run (`tokens_exhausted`) rather than overspending.

## Artifacts (implemented)
`ArtifactRef` `{digest: "sha256:<64 hex>", size, mime, name}`. `name` is a sanitised basename (no separators or control characters, at most 128 characters); `mime` is one of `text/markdown`, `text/plain`, `application/json`, `text/csv`, `image/png`, `image/jpeg`, `application/pdf`, `application/octet-stream`, anything else becomes `application/octet-stream`. Bytes live in an `ArtifactStore` (`put`, `read` verifying the sha256, `exists`): `LocalArtifactStore` at `<root>/sha256/<aa>/<rest>` (root `MAEF_ARTIFACTS_DIR`, default `artifacts/`, gitignored; atomic temp-file + rename, deduplicated by digest) and `InMemoryArtifactStore`. Limits: 50 MiB per artifact, 32 artifacts and 200 MiB per run.

**What becomes an artifact:** the final model text is stored as `output.md` (`text/markdown`); the `run.output` event now carries only the ref fields `{digest, size, mime, name}` (or `{error, bytes}` if it was refused), not the text. If the run had a built-in sandbox session, regular files directly under `/workspace/out/` (no recursion, symlinks skipped, each at most 8 MiB because of the sandbox read cap) are collected after the model loop with a mime guessed from the extension; problems are recorded as `outputs.collected` `{count, skipped:[{name, reason}]}` or `outputs.collection_failed` `{code}` and never fail the run. `ResultManifest.artifacts: list[ArtifactRef]` lists them all. Every stored artifact emits `artifact.stored` `{name, digest, size, mime}` (ledger-written; the `artifact.` event prefix is reserved) and a row in `run_artifacts(run_id, seq, digest, size, mime, name)` (ledger migration 4).

**Upload (worker):** `POST /api/v1/worker/runs/{id}/artifacts?name=..&mime=..`, raw body, headers `Authorization: Bearer $MAEF_WORKER_CREDENTIAL`, `X-Fencing-Token`, `X-Content-Digest: sha256:<hex>` -> 200 `ArtifactRef`. The server recomputes the digest: mismatch 400 `{code: "digest_mismatch"}`; over a limit 413 `{code: "too_large" | "run_limit"}`; stale lease 409 `{code: "fencing"}`. Repeating the same (digest, name) for a run is idempotent. `WorkerChannel.upload(lease, *, name, mime, data) -> ArtifactRef`.

**Read:** `GET /api/v1/runs/{id}/artifacts` -> `ArtifactRef[]` (404 unknown run). `GET /api/v1/artifacts/{digest}` -> bytes, only for digests recorded for some run (404 otherwise); verified on read; headers `Content-Type` (stored mime), `Content-Disposition: attachment; filename="<name>"`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox`.

**Artifact backends (implemented, step 12b):** the `ArtifactStore` protocol (`put(data, name=, mime=)`, `read`, `exists`) has two adapters selected by `default_artifact_store()`. Local (default): `MAEF_ARTIFACTS_DIR` (else `<root>/artifacts`), layout `sha256/<aa>/<rest>`. S3-compatible (`S3ArtifactStore`, optional extra `.[s3]`): `MAEF_ARTIFACTS_URL=s3://bucket/prefix`, keys `<prefix>/sha256/<aa>/<rest>`. Objects are write-once: `put` HEADs first and skips the upload when an object of the same size exists; a size mismatch raises `ArtifactCorrupt` and never overwrites. Uploads carry `ContentType` (sanitised mime), metadata `maef-name`, `ServerSideEncryption=AES256` (unless disabled) and a SHA-256 additional checksum (dropped automatically for servers that reject it). `read` re-verifies the sha256 (`ArtifactCorrupt` on mismatch, `ArtifactNotFound` on 404); other S3 failures raise `ArtifactError("store_unavailable")` with no server detail. Environment: `MAEF_S3_ENDPOINT_URL` (S3-compatible servers; checked by the egress policy: loopback allowed only for loopback hosts, private ranges only with `MAEF_S3_ALLOW_PRIVATE=1`, link-local/metadata never), `MAEF_S3_REGION`, `MAEF_S3_ADDRESSING_STYLE` (`auto`|`path`|`virtual`; most S3-compatible servers need `path`), `MAEF_S3_SSE` (`0` disables SSE for servers that reject it), `MAEF_S3_ACCESS_KEY_REF` / `MAEF_S3_SECRET_KEY_REF` (`env:NAME` references; unset means the boto3 default credential chain).

## Live events and cancel (implemented)
**SSE:** `GET /api/v1/runs/{id}/events` -> `text/event-stream` (404 unknown run; headers `Cache-Control: no-store`, `X-Accel-Buffering: no`). Resume from `?after=<seq>` or the `Last-Event-ID` header (the header wins; default 0). Each event is `id: <seq>\nevent: <type>\ndata: {"seq","type","ts","payload"}\n\n`, in seq order, exactly the `run_events` rows (never prompts, tool arguments/results or secrets). The server polls the ledger every 0.5 s (`main.sse.poll_seconds`), sends `: keepalive` after 15 s of silence (`main.sse.keepalive_seconds`), and closes right after delivering the terminal `task.succeeded|failed|cancelled` event, immediately if the run is already terminal and nothing newer than the cursor exists, when the client disconnects, or after 1 hour (`main.sse.max_seconds`; clients reconnect with `Last-Event-ID`). Ledger: `events_after(run_id, after_seq, limit=500)`, `status(run_id)`, `is_terminal(run_id)`; `Runs.events_after` / `Runs.status` pass through.

**Cancel:** `POST /api/v1/runs/{id}/cancel` -> 202 `{"outcome": "cancelled" | "requested"}`; 404 unknown run; 409 `{code: "already_terminal"}`. A queued (`admitted`) run is settled at once: `cancel.requested` then `task.cancelled` (`terminal_reason: cancelled_by_user`, 0 tokens, reservation released) -> `"cancelled"`. A `leased`/`running` run gets `runs.cancel_requested = 1` (ledger migration 5) and one `cancel.requested` event -> `"requested"` (repeat calls return `"requested"` without another event; `RunRecord.cancel_requested` exposes the flag). `cancel.` is a reserved event prefix.

**Worker side:** `Ledger.heartbeat` and `Ledger.report` return the flag; `WorkerChannel.heartbeat/report` return `cancel_requested: bool` (note: `report` no longer reports duplicates). HTTP: the worker `heartbeat` response is `{"ok": true, "cancel_requested": bool}` and `events` is `{"cancel_requested": bool}`. The worker keeps a `threading.Event` set by its heartbeat thread or any report response (so latency is at most one heartbeat interval, 15 s). `BudgetGuard(..., cancelled=callable)`: `check()` returns `"cancelled"` first; the harness also checks before each tool call and skips the remaining calls of a turn. The run ends `cancelled` / `cancelled_by_user`, charging the usage so far, with the usual sandbox and MCP teardown and the manifest written. `Session.exec(..., cancel=Event)` kills a running exec within about 0.25 s (best effort, like a timeout) and returns `ExecResult.cancelled`; `run_command` then returns `{..., "cancelled": true}` as an error result. `Ledger.finish` accepts status `cancelled`. A worker that never reports leaves the run to the lease sweep (`worker_lost`).

## Host gateway (implemented)
`MaefClient(transport)` (`maef_api/client.py`) is the single client over the public run API: `list_agents`, `preview`, `submit`, `get_run`, `list_runs`, `cancel`, `artifacts`, `download`, `events(id, after=0)` (SSE parsing, `Last-Event-ID` resume), `wait(id, timeout_seconds)`, `result_text(id)` (the `output.md` artifact, UTF-8 with replacement). Errors are `MaefClientError(status, code, message)` built only from the API's JSON `detail`. Transport seam: `request(method, path, *, json, headers) -> (status, headers, body)` and `stream(path, headers) -> lines`; adapters `HttpTransport(base_url, timeout, allow_private=False)` (urllib, no redirects, egress check with loopback allowed only for loopback URLs; `MAEF_API_URL`, default `http://127.0.0.1:8000`) and `AsgiTransport(app)` (tests).

`maef` CLI (`maef_api/cli.py`): `agents`, `preview`, `run [--wait --timeout --json]`, `status`, `events [--follow]`, `cancel`, `artifacts`, `get DIGEST -o PATH [--force]`, `result`, `mcp`. Exit codes: 0 ok, 1 run failed/cancelled, 2 usage/API error, 3 timeout.

`maef mcp` (`maef_api/gateway.py`, `Gateway(client, stdin, stdout).serve()`): newline-delimited JSON-RPC 2.0 over stdio, sequential, logs to stderr. Methods: `initialize` (echoes the client protocol version if one of 2025-06-18, 2025-03-26, 2024-11-05, else 2025-06-18), `notifications/*`, `ping`, `tools/list`, `tools/call`; unknown method -32601, bad JSON -32700, bad envelope -32600. Tools: `list_agents`; `delegate {agent_id, instruction, max_tokens?, max_turns?, max_duration_seconds?, wait_seconds? (0-600, default 0)}`; `run_status {run_id}`; `run_result {run_id}`; `cancel_run {run_id}`. Results are `content: [{type: "text"}]`; API errors are `isError: true` with the detail message. Agent result text is untrusted: wrapped as `<maef-result-NONCE run_id="..." status="...">...</maef-result-NONCE>` (fresh 16-hex nonce per call, preceded by a one-line untrusted-output preamble; any `maef-result` tag inside the text is neutralised as `<\/maef-result`) and capped at 100 KiB with a truncation marker. Only agent id, display name and description are listed; tools, MCP servers, credentials and instructions are never exposed.

## Request budgets
`RunRequest.budget` is a `BudgetOverride`: each field is optional and may only tighten the agent ceiling; omitted fields keep the ceiling.

## Decision models (implemented, step 9)
Details and verified wire formats: `docs/DECISION_MODELS.md`. Endpoint kinds `decisions-api` (`base_url` default `https://decisions-api.dev`, `model_id`; dialect `decisions-api`) and `cloudflare-workers-ai` (`account_id`, `model_id` `@cf/...`, `base_url` default `https://api.cloudflare.com/client/v4`; dialect `workers-ai-decision`) follow the same https/egress/`credential_ref` rules as other HTTP kinds. Agents cannot use these dialects (501).

`POST /api/v1/decisions` {`profile_id`, `state` (string|object|array, <= 64 KiB), `questions` ({name: {`type`: choice|score|noul, `instructions`, `criteria`}}, 1-8, name `^[a-z][a-z0-9_]{0,40}$`; choice criteria `{option: description}` 2-20, score criteria ordered list 2-10, noul optional `{true,false}`), `max_tokens`?} -> 202 {`run_id`, `status`}; 404 unknown profile, 409 `not_a_decision_profile` or admission codes, 501 execution disabled. The run (`RunRecord.kind: "decision"`, `agent_id: "decision:<profile>"`, digests are the pinned profile bytes' sha256) reserves `min(max_tokens or 50000, request bytes + 1024)` tokens in the same account. `TaskPayload.kind` is `agent` (`instruction`, `pinned`) or `decision` (`decision`: `request`, `profile`, base64 `profile_bytes`, `profile_digest`). Events: `run.started`, `decision.request` {profile, questions (names), state_bytes}, `usage.recorded`, `artifact.stored`, `run.output`, `run.manifest`, `task.*`. Result: artifact `answers.json` (`application/json`) `{"answers": {name: {type, value, confidence?, probabilities?}}}` where `value` is the chosen option (choice), the fractional 0-based level (score) or P(yes) (noul). Usage is provider-reported; unreported usage is charged as the request bytes. Client: `MaefClient.decide(profile_id, state, questions, max_tokens)` and `answers(run_id)`; CLI `maef decide`; gateway tool `decide`.

## Definition authoring (BACKEND_PLAN step 10)
**Schemas:** `schemas/{agent-definition,model-endpoint-profile,sandbox-profile,mcp-server-manifest}.schema.json` are exported from the pydantic models (`model_json_schema()`, sorted keys, 2-space indent, trailing newline). `maef schema export [--dir DIR]` writes them; `maef schema export --check` writes nothing and exits 1 when a committed file is missing or differs (for CI). `GET /api/v1/schemas/{name}` serves the same schema (404 unknown name).

**Lint:** `lint.lint_repo(root, only_agent=None) -> list[Finding]` (`path`, `message`, `severity` error|warning) is pure file reading. It checks every `agents/*/agent.yaml` (schema; id equals the directory; instructions and skills exist as regular files inside the agent directory, no symlinks; tools are built-ins; `mcp_servers` are `<id>@<version>` and resolve to `mcp-servers/<id>.yaml` at exactly that version; an MCP server with `network: open` needs `permissions.network_open`, and the reverse is a warning; the sandbox profile exists, an error when `run_command` is used; the model profile exists in `model-profiles/` is a warning, only when that directory is present), and `sandbox-profiles/`, `mcp-servers/`, `model-profiles/` (schema, id equals file name). `maef lint [PATH...]` prints `path: message` (`path: warning: message`) and exits 1 on any error (default PATH is this repository; a PATH limits the output to files under it).

**Pinned revision:** `RunRequest.agent_revision`. `Definitions.resolve(agent_id, revision=None)` with a revision reads agent.yaml, instructions, skills, the sandbox profile and MCP manifests from that commit's object store (`git ls-tree` + `git cat-file`; paths must be plain relative paths, only regular files, no symlinks). `git_rev` is the resolved sha and `dirty` is false; the digest algorithm is unchanged, so worker verification is the same. Model profiles are local and still read from disk. An unknown or malformed revision, or a definition missing at that commit, is a `ResolveError` (`POST /api/v1/runs` -> 409). Revision expressions such as `HEAD~1` are refused; only a sha, a branch or tag name, or `HEAD`.

**Drafts (`drafts.Drafts(repo_root)`; routes need `MAEF_AUTHORING_ENABLED=1`, otherwise 501; all draft routes need the `authoring` scope):**
- `POST /api/v1/drafts` {`agent_id`} or {`new_agent_id`} -> 201 Draft {`id` (12 hex), `agent_id`, `branch` (`maef/draft/<agent>/<id>`), `base` (HEAD sha), `created_at`, `new_agent`, `published`}. A git worktree is created under `runs/drafts/<id>` (gitignored). `GET /api/v1/drafts` lists drafts.
- `PUT /api/v1/drafts/{id}/files/{path}` (text/plain UTF-8 body, <= 256 KiB) writes `path`, a repo-relative file under `agents/<agent>/`. Rejected: `..`, absolute paths, other agents or directories, dot-files, symlinks, binary content (400 `invalid_path`/`invalid_content`, 413 `too_large`).
- `GET /api/v1/drafts/{id}/review` -> Review {`base`, `diff` (unified diff of the agent directory vs base), `files`, `permissions`, `findings`, `publishable`}. `permissions`: `new_agent`, `tools_added/removed`, `mcp_servers_added/removed`, `network_open` {field, before, after} when `permissions.network_open` changed, `budget_increases` (each budget field that rose, or all for a new agent), `runtime_changes` (model/sandbox profile), `mcp_new_secrets` ({server ref: secret env names not present at base}), `mcp_network_open_added` (server refs whose manifest has open network and did not at base).
- `POST /api/v1/drafts/{id}/publish` {`message`} -> {`draft_id`, `revision`}: refused (409 `lint_failed`, `no_changes`) when lint has errors for that agent or nothing changed; otherwise commits on the draft branch as `MAEF Authoring <maef@localhost>` (`MAEF_AUTHORING_NAME`, `MAEF_AUTHORING_EMAIL`), hooks and signing disabled. It never merges or pushes: a human merges the branch after review (ADR-0003). Run the commit at once with `agent_revision=<revision>` (a pinned revision is never dirty).
- `DELETE /api/v1/drafts/{id}` removes the worktree and record, and the branch unless the draft was published (the published commit stays reachable).
Client: `MaefClient.draft_create/draft_list/draft_write/draft_review/draft_publish/draft_discard`, `submit(..., agent_revision=)`, `schema(name)`; `Transport.request` takes an optional raw `data` body. CLI: `maef draft new [AGENT | --new-agent ID]`, `write ID PATH [FILE|-]`, `review ID`, `publish ID -m MSG`, `discard ID`, `list`; `maef run AGENT TASK --revision SHA`.

## Auth and audit (implemented, BACKEND_PLAN step 11)
**Tokens:** API tokens are `maef_<32 random bytes, urlsafe>`, worker credentials `maefw_<...>`. Each is shown once at creation; only its sha256 is stored (`api_tokens`, `worker_credentials`). Verification looks up the hash, then `hmac.compare_digest`. Create and revoke with the local bootstrap CLI, which opens the ledger (`MAEF_DB`) directly and is the root of trust: `maef admin token create --name N --scopes a,b [--ttl 30d|12h|90m] | list | revoke ID`, `maef admin worker create --id ID | list | revoke ID` (revoking a worker id revokes all its credentials). `--ttl` sets `expires_at`; without it a token never expires. `list` shows each token's expiry. Clients send `Authorization: Bearer $MAEF_API_TOKEN` (CLI, gateway, TUI); workers use `MAEF_WORKER_CREDENTIAL`. `MAEF_WORKER_TOKEN` no longer exists.

**Scopes** (`admin` implies all): `read`, `runs:write`, `decisions:write`, `experiments:write`, `authoring`, `admin`. 401 (with `WWW-Authenticate: Bearer`) for a missing, malformed, invalid, expired or revoked token (all with the same body); 403 for a valid token without the scope; 429 (with an integer `Retry-After`) when a rate limit applies (see "Rate limits and token expiry" below).

| Route | Scope |
|---|---|
| `GET /health` | none (reports `auth_required`) |
| `GET /api/v1/metrics`, `GET /api/v1/agents[/{id}[/files]]`, `model-profiles[/{id}]`, `schemas/{name}`, `runs`, `runs/{id}`, `runs/{id}/events`, `runs/{id}/artifacts`, `runs/{id}/scores`, `artifacts/{digest}`; `POST runs/preview` | `read` |
| `POST /api/v1/runs`, `POST runs/{id}/cancel`, `POST runs/{id}/grades` | `runs:write` (audited) |
| `POST /api/v1/scoring/rescore` | `experiments:write` (audited) |
| `POST /api/v1/decisions` | `decisions:write` (audited) |
| `GET /api/v1/experiments[/{id}[/spec|/arms|/spend|/report|/attribution-table]]` | `read` |
| `POST /api/v1/experiments` (create), `POST experiments/{id}/status|stop|ceiling|scores`, `POST experiments/{id}/slots/attempt|abandon` | `experiments:write` (audited) |
| `/api/v1/drafts` (list, review: GET; create, file write, publish, discard: audited) | `authoring` |
| `GET /api/v1/audit?after=&limit=` | `admin` |
| `/api/v1/worker/*` | worker credential (not an API token) |

**Dev escape hatch:** `MAEF_AUTH_DISABLED=1` skips API-token checks only when `request.client.host` is loopback (principal `dev-unauthenticated`); a non-loopback client without a valid token gets 403. A warning is logged at startup. It never applies to worker routes.

**Worker identity:** `claim` binds the lease to the authenticated worker; heartbeat, events, finish and artifact upload from a different worker are refused as 409 `fencing`.

**Audit:** `audit_log(seq, ts, principal, action, target, outcome, client)`, append-only (UPDATE/DELETE triggers). `principal` is `token:<id>`, `worker:<id>`, `dev-unauthenticated`, `anonymous` or `local-cli` (bootstrap CLI). `action` is `METHOD /route/{template}` (CLI: `token.create|revoke`, `worker.create|revoke`); `target` the concrete path or `token:<id>`/`worker:<id>`; `outcome` `allowed`, `denied:401`, `denied:403`, `rate_limited:<count>` or `ok`/`not_found` (CLI). Recorded: every run submit/cancel, decision, experiment create and write, draft create/write/publish/discard, worker lease grant and finish, every 401/403 (up to the bounds in "Rate limits and token expiry"), and the CLI admin actions. Not recorded: bodies, tokens, idle claims, heartbeats, worker events (those are run events). `GET /api/v1/audit` returns rows after `seq`, oldest first (limit 1-1000). A mutating request whose audit row cannot be written is refused (500).

**Rate limits and token expiry (6.4).** Limits are in memory and per API process: a second process has its own counters. Each is a fixed one-minute window.
- **Token expiry.** `api_tokens.expires_at` (ISO 8601 with timezone; SQLite migration 19, PostgreSQL migration 12) is nullable; `NULL` means never, so existing tokens keep working. A token whose `expires_at` has passed, or whose value does not parse or has no timezone, is treated as unknown: the same 401 as a revoked token. Worker credentials have no expiry.
- **Per token.** `MAEF_RATE_LIMIT_PER_MINUTE` (default 600) counts the requests of each verified API token. Over the limit: 429 with `Retry-After` (whole seconds to the window end), before the scope check. Audit rows: one `rate_limited:<count>` row per token per window (principal = the token), written by the next request after the window ends.
- **Per client address (failed authentication).** `MAEF_AUTH_FAIL_LIMIT_PER_MINUTE` (default 30) counts failed authentications per socket address on API and worker routes. Once an address has used its failures, a further failing attempt gets 429 (not 401) until the window ends; it is not audited per request. The first failures of a window are audited as `denied:401` (principal `anonymous`), and the window's total is one `auth_failures_rate_limited` row, `rate_limited:<count>`.
- **Valid credentials are not blocked.** A request whose token or worker credential verifies is served, subject to its own per-token limit, even when its address is over the failure limit. Worker routes with a valid credential have no request limit.
- **Keys.** The client address is the socket address; `X-Forwarded-For` is ignored. Behind a proxy the limit covers all clients behind it.
- **Bounds.** Both limiters hold at most 10,000 keys: expired windows are dropped first, then the oldest. Invalid or non-positive env values fall back to the default.
- **Loss.** A window's audit row is written by the next request after it ends, so a quiet server can hold an unwritten count in memory, and it is lost on restart.

**Event streams (`GET /api/v1/runs/{id}/events`).** The stream re-verifies its token every `MAEF_SSE_RECHECK_SECONDS` (default 30). It closes when the token is revoked, expired or no longer has `read`. The `MAEF_AUTH_DISABLED` loopback dev principal has no token and is not re-checked.

**Strict `Authorization` parsing.** The API accepts exactly `Bearer <token>`: scheme `Bearer` (case-sensitive), one space, then a token of `[A-Za-z0-9_-]` with 1 to 200 characters, and nothing after it. Any other value (lowercase scheme, extra or tab whitespace, trailing space, two tokens, other characters, empty token) is treated as no token: 401 with the unknown-token body, on API and worker routes. The model proxy's run key (`proxy.py`, see "Model proxy") has its own parser and is not covered by this rule.

**TLS bind guard (`maef api`).** `maef api --host H` refuses a non-loopback `H` (anything other than 127.0.0.0/8, `::1` or `localhost`) unless `--ssl-certfile` (with `--ssl-keyfile`) is given, or `MAEF_ALLOW_INSECURE_BIND=1` is set for a deployment whose TLS ends at a proxy. The refusal exits non-zero with a message. Starting `uvicorn maef_api.main:app` directly does not run the guard.

**Auth refinements:** `MAEF_AUTH_DISABLED=1` applies only to loopback requests that send no `Authorization` header at all (a presented token must be valid) and never grants `admin`. Audit rows written by the auth dependency have outcome `authorized` (checked before the handler runs); run-creating routes add a `run.created` row whose target is the new run id.

## Observability and evals (implemented, BACKEND_PLAN step 14)
**Span mapping (`otel.run_to_spans`).** Trace id = sha256(`maef:trace:<run_id>`)[:32]; span id = sha256(`maef:span:<run_id>:<key>`)[:16] with key `root` or the starting event's `seq`. Resource `service.name=maef`, scope `maef.ledger`; semconv recorded as `maef.semconv`.

| Span | Name | Start / end events | Attributes |
|---|---|---|---|
| root | `maef.run` | `task.created` / terminal `task.*` (last event if still live) | `gen_ai.operation.name=invoke_agent`, `gen_ai.agent.name`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `maef.run_id`, `maef.run.kind`, `maef.run.status`, `maef.agent_revision`, `maef.dirty`, `maef.terminal_reason`, `maef.tokens_used`, `maef.tokens_reserved`. Status: succeeded OK, failed ERROR (message = terminal reason), cancelled UNSET |
| model turn (CLIENT) | `chat <profile>` | `model.request` / last of `model.response`, `usage.recorded` for the turn | `gen_ai.operation.name=chat`, `gen_ai.request.model` (profile id), `gen_ai.request.max_tokens`, `gen_ai.response.finish_reasons`, `gen_ai.usage.*` (including `gen_ai.usage.cache_read.input_tokens` and `gen_ai.usage.cache_creation.input_tokens`; the `maef.run` span carries their sums), `maef.turn`, `maef.stop_reason`, `maef.prompt_bytes`, `maef.tools_offered`, `maef.tool_calls`, plus `maef.usage.reasoning_tokens`, `maef.usage.cost_usd`, `gen_ai.response.id`, `gen_ai.response.model`, `maef.provider`, `maef.latency_ms` when known |
| tool call | `execute_tool <name>` (child of its turn) | `tool.call` / `tool.result` (paired per turn and name, in order) | `gen_ai.tool.name`, `maef.tool.server`, `maef.tool.is_error`, `maef.tool.argument_bytes`, `maef.tool.result_bytes`; status ERROR when `is_error` |
| sandbox | `maef.sandbox` | `sandbox.provisioned` / `sandbox.torn_down` | `maef.sandbox.profile`, `.network`, `.network_open` |
| MCP server | `maef.mcp <server>` | server's `sandbox.provisioned` / `mcp.stopped` | `maef.mcp.server`, `.version`, `.tool_count`, `.network`, `maef.sandbox.network_open` |

A call with no result, or a sandbox/MCP span never closed, ends at the last event. Never add prompt, argument or result content to a span.

**Export.** `OtlpHttpExporter(endpoint, headers_ref=None)` posts the OTLP/HTTP JSON `resourceSpans` body to `{endpoint}/v1/traces`. Config: `MAEF_OTLP_ENDPOINT`, `MAEF_OTLP_HEADERS_REF`, `MAEF_OTLP_ALLOW_PRIVATE=1`; ledger table `otel_exports(run_id, exported_at)`.

**Metrics (`GET /api/v1/metrics`, Prometheus text 0.0.4, scope `read`).** `maef_runs_total{status,kind}`, `maef_tokens_used_total{kind=input|output}`, `maef_cached_input_tokens_total{kind=read|write}` (a subset of the input tokens above, not additional), `maef_reasoning_tokens_total` (a subset of the output tokens), `maef_cost_usd_total` (provider-reported, information only), `maef_tokens_reserved_open`, `maef_run_duration_seconds_count|_sum` (summary, finished runs, created to finished), `maef_budget_exhaustions_total{reason=tokens|turns|duration}`, `maef_worker_lost_total`, `maef_tool_calls_total{is_error}`, `maef_artifact_bytes_total`.

**Eval suite (`evals/<suite>.yaml`, models in `evals.py`, extra fields rejected).**
```yaml
schema_version: maef.dev/v1alpha1
id: smoke
tasks:
  - id: greet
    agent_id: research-analyst
    instruction: ...
    budget: {max_tokens: 20000, max_turns: 3}   # optional BudgetOverride
    checks:                                      # each item sets exactly one key
      - status: succeeded
      - contains: "text"          # also not_contains, regex
      - max_tokens: 20000         # tokens_used <= N
      - json_path_equals: {path: answers.ticket_route.value, value: route}   # answers.json, else result text as JSON
```
`maef eval run SUITE [--revision REV ...] [--timeout S] [--json] [--out report.md]` runs the suite per revision (SUITE is a path or a name under `evals/`), prints a markdown comparison (pass rate, total and mean tokens, per-task token deltas against the first revision) and exits 1 when any task failed in the last revision.

## Transcript artifact (`transcript.jsonl`, opt-in)

Written only when the worker runs with `MAEF_RECORD_TRANSCRIPT=1`. Stored as a `text/plain` artifact named `transcript.jsonl` and listed in the manifest. One JSON object per line, in this order:

```
{"type":"system","text":<system instructions>}
{"type":"user","text":<run instruction>}
{"type":"assistant","turn":n,"t":<seconds since run start>,"latency_ms":int,"stop_reason":str,"text":str,"reasoning":str,
 "tool_calls":[{"id":str,"name":str,"arguments":obj}],
 "usage":{"input_tokens","output_tokens","cache_read_tokens","cache_write_tokens","reasoning_tokens","cost_usd"(float|null)},
 "provider":str|null,"response_id":str|null,"model":str|null,"served":{"model_id","provider","system_fingerprint","route"}}
{"type":"tool","turn":n,"t":float,"duration_ms":int,"id":str,"name":str,"arguments":obj,"content":str,"is_error":bool}
{"type":"end","t":float,"status":str,"terminal_reason":str}
```

`assistant` and `tool` lines repeat per turn and per tool call. A failed model call writes no `assistant` line; the `end` line is always written. If the file would be larger than the artifact limit, long strings are shortened (head kept, then `…[truncated N chars]`) until it fits, and `transcript.recorded.truncated` is true.

The `served` key on an `assistant` line is the same optional object as on `model.response` (see "Served model"). It is
absent when the provider reported nothing for that turn.

**Run endings (`endings.py`, plan 1.4):** `RunRecord.ending` is `"agent"` (the agent's own outcome), `"infrastructure"` (a loss: the platform failed the run, so the result says nothing about the agent), `"configuration"` (a loss of a different kind: the run was rejected by a deterministic fault in its setup, the provider or the definition, so it says nothing about the agent either) or `null` while the run is live. It is derived from `terminal_reason` by its base (the text before the first `:`); an unmapped reason counts as `infrastructure`. **API change:** `configuration` is a new value. Clients that switch on `ending` must handle it. Before that, a configuration fault was reported as `infrastructure`. Agent: `completed`, `output_truncated`, `tokens_exhausted`, `turns_exhausted`, `duration_exhausted`, `cancelled_by_user`, `malformed_response`, `unsupported_stop_reason:<x>`, `invalid_decision`, `output_rejected:<code>`, `harness_failed` (an external harness exited 1). Infrastructure: `worker_lost`, `provider_error`, `provider_mismatch` (a provider-pinned call served outside its `order`, see Served model), `sandbox_error`, `artifact_error`, `internal_error`, `mcp_unavailable:<server>`, `credential_missing:<ENV>`, `credential_not_allowed:<ENV>`, `mcp_manifest_mismatch:<server>`, `harness_error:<code>` (an external harness
exited with any code but 0 or 1, was killed, or passed its output cap), `model_proxy_unavailable`, plus the eval-runner reasons `api_error:<code>` and `eval_timeout`. Configuration (`CONFIGURATION_REASONS`): `setting_rejected` (a provider refused a non-optional model setting), `sandbox_unavailable`, `definition_mismatch`, `network_not_permitted` (the agent asks for network it may not have; it was an agent ending before, `setup_error:<Class>` and `provider_auth_failed`. These repeat on every attempt, so the scheduler never retries them (see Experiment scheduler). `provider_auth_failed` is set on HTTP 401 or 403 on any turn, or on HTTP 400 on turn 1 with no tokens used. That covers a request rejected outright (for example an unsupported parameter) and a malformed key. `CONFIGURATION_HINTS` gives a one-line hint for each of these reasons. A model endpoint that still fails after the adapter's retries ends `failed`/`provider_error` (the old `model_error:<Class>[:http_<n>]` text is now the `code` of a `model.error` event, `{turn, code}`); an unexpected harness exception ends `internal_error` (event `run.internal_error {code}`). An artifact store write failure (disk full) is `507 {code: "store_failed"}` on the worker artifact route and ends the run `artifact_error`. Bench reports carry `ending`; infrastructure and configuration losses are listed separately (`report.losses`) and excluded from the hidden-score summary (`report.hidden_summary`).

**Worker retries (plan 1.2):** a worker retries a failed channel call with capped exponential backoff (1 s doubling to 8 s, jittered 0.5 to 1.0) until the lease deadline less 3 s; only a successful heartbeat extends the lease (a failed one is retried after 2 s, not a full interval). It gives up at once on a fencing or sequence-gap 409 or any 4xx other than 408 and 429; otherwise only when the lease is spent, and the sweep then settles the run `worker_lost` charging recorded usage.

## Bench replay (`maef bench replay`, implemented task 2.8)

`maef bench replay TARGET [--json] [--full]` prints a recorded run turn by turn. `TARGET` is a run id (read through the API: the run, its events and its `transcript.jsonl` artifact) or a run directory holding `events.jsonl` and, when the transcript was on, `transcript.jsonl` or `artifacts/transcript.jsonl` (`run.json` supplies the header). Texts and tool output are cut at 400 characters unless `--full`. Without a transcript the event-only view is printed with a one-line note, and the exit code is still 0.

`--json` prints one object (keys with no value are omitted, not null):

```json
{"run_id": str, "agent_id": str|null, "status": str|null, "terminal_reason": str|null,
 "transcript": bool,
 "turns": [{"turn": int,
            "request": {"prompt_bytes": int, "tools": int, "max_output_tokens": int},
            "response": {"stop_reason": str, "tool_calls": int, "latency_ms": int,
                         "provider": str, "model": str, "response_id": str},
            "reply": {"text": str, "reasoning": str},
            "tool_calls": [{"name": str, "arguments": obj}],
            "tool_results": [{"name": str, "is_error": bool, "duration_ms": int, "exit_code": int,
                              "stdout": str, "stderr": str, "timed_out": bool, "result_bytes": int}],
            "usage": {"input_tokens": int, "output_tokens": int, "cache_read_tokens": int,
                      "cache_write_tokens": int, "reasoning_tokens": int, "cost_usd": float},
            "running": {"input_tokens": int, "output_tokens": int, "cost_usd": float}}],
 "totals": {"input_tokens": int, "output_tokens": int, "cost_usd": float, "turns": int}}
```

`tool_calls` and `tool_results` come from the transcript when it exists (`arguments`, `exit_code`, `stdout`, `stderr`), and from the events otherwise (`argument_bytes`, `result_bytes`). `running` is the cumulative total through that turn; `totals` is the last one.

## Experiment results table (implemented, U.6)

The runs of an experiment as one table, for pandas and notebooks. Code: `experiments/results.py` (`build_table`,
`to_csv`, `to_jsonl`), `main.py` (the route), `client.py` (`experiment_results`), `cli.py` (`maef experiment results`) and
`analysis.py` (`load_experiment`, `paired_effect`). Guide: docs/ANALYSIS.md.

| Method and path | Scope | Purpose | Errors |
|---|---|---|---|
| `GET /api/v1/experiments/{id}/results?format=json\|csv\|jsonl` | `read` | The table. `json` (default) is `{"columns": [...], "rows": [{column: value}]}`; `csv` and `jsonl` are the same rows as text. Like the report, it scores runs that lack a score (derived rows only). | 404 for an unknown experiment |

| Command or method | Purpose |
|---|---|
| `maef experiment results ID [--format csv\|jsonl\|parquet] [-o FILE]` | Prints the table (csv by default) or writes it. `parquet` needs `-o` and pyarrow (the `analysis` extra); without it the command exits 2 and names the extra. |
| `MaefClient.experiment_results(id) -> dict` | The `json` form. |

One row per run, every attempt of every slot that has a run. Order: arms in spec order, then `seed`, `noise`, `repeat`,
`attempt`. Columns, in order:

| Column | Meaning |
|---|---|
| `experiment_id`, `run_id`, `arm` | identity |
| `agent`, `variant` | the arm's agent and its `@variant` (empty when none); for a factorial design the base agent |
| `factor_<name>` | one column per factor of a `design: factorial`: the arm's level (none for `design: arms`) |
| `task_family`, `seed`, `noise`, `split`, `repeat`, `attempt` | the slot and the instance (`task_family`, `seed`, `noise`) |
| `status` | the run's status |
| `ending` | the terminal reason without its detail (`completed`, `turns_exhausted`, `worker_lost`, ...) |
| `ending_class` | `agent`, `infrastructure` or `configuration` |
| `counted` | true when the report's statistics use the row: latest attempt of its slot, not abandoned, `ending_class` `agent` |
| one column per spec metric | the metric's name; the run's stored score at the registry's latest version, or the posted value for an external metric; empty when missing. A metric whose name is another column (or starts with `factor_`) is named `metric:<name>`. |
| `metric_versions` | JSON object `{metric: version}` (null for an external metric) |
| `tokens_in`, `tokens_out`, `tokens_cache_read`, `tokens_cache_write` | summed over the run's usage events |
| `reported_cost_usd` | the provider-reported cost, empty when none was reported (no price table is applied) |
| `started_at`, `finished_at` | the run's creation and finish times (ISO 8601; `finished_at` empty while it runs) |

CSV: booleans are `true`/`false`, a missing value is empty, floats are written with `repr`. JSONL and JSON use `null`.

## Experiment export (implemented, phases 5.1 and 5.2)

A bundle of one experiment that opens without MAEF: plain files in open formats, and run artifacts as their original
bytes. Code: `experiments/export.py` (`build_bundle`, `to_tar_gz`, `verify_checksums`, `known_secrets`),
`experiments/crate.py` (the RO-Crate and CITATION.cff, see below), `main.py` (the route), `client.py`
(`experiment_export`) and `cli.py` (`maef experiment export`).

### Route

| Method and path | Scope | Purpose | Errors |
|---|---|---|---|
| `GET /api/v1/experiments/{id}/export?allow_running=&redact=&author_name=&author_orcid=&author_affiliation=&license=` | `read` | The bundle as a deterministic `.tar.gz`, with one top folder named after the experiment id. `allow_running` and `redact` are `true` or `false` (both default to `false`). `author_name`, `author_orcid` and `author_affiliation` are optional and name the person in the RO-Crate and CITATION.cff. `license` is an SPDX id or an http(s) URL (default: the project's licence). | 404 for an unknown experiment; 409 `experiment_not_run`; 409 `experiment_running` (unless `allow_running`); 409 `export_contains_secret` (unless `redact`); 409 `export_unsafe_name`; 422 `export_bad_author`; 422 `export_bad_license` |

- `experiment_not_run`: the experiment is still `planned` or has no runs.
- `export_unsafe_name`: a stored name (a profile id, a digest, or a pinned file path) is not safe as a file name in a
  bundle. Nothing is written.
- `export_contains_secret`: the error names the files that hold a secret value, never the value. Nothing is written.
- `export_bad_author`: an ORCID or an affiliation is given without `author_name`; the ORCID is not an iD such as
  `0000-0002-1825-0097` (or its `https://orcid.org/` URL); a field is longer than 200 characters or has control
  characters. Nothing is written.
- `export_bad_license`: `license` is neither an SPDX id nor an http(s) URL of at most 300 characters. Nothing is written.

### CLI and client

| Command or method | Purpose |
|---|---|
| `maef experiment export ID -o DIR\|FILE.tar.gz [--allow-running] [--redact] [--author-name NAME] [--author-orcid ID] [--author-affiliation ORG] [--license SPDX\|URL]` | Writes the bundle. A path ending in `.tar.gz` or `.tgz` is written as the server built it. Any other path is unpacked into a new or empty folder, without the top folder; a non-empty folder is refused. Exit 2 for `experiment_not_run`, `experiment_running`, `export_bad_author`, `export_bad_license`, and for a non-empty folder. Exit 1 for any other API error (for example a secret refusal). Needs `MAEF_API_URL` and a token with `read`. |
| `MaefClient.experiment_export(id, *, allow_running=False, redact=False, author_name=None, author_orcid=None, author_affiliation=None, license=None) -> bytes` | Returns the bytes of the `.tar.gz`. Raises `MaefClientError` on an error response. |

### Layout

```
README.md  spec.yaml  experiment.json  scores.csv  results.csv  report.md  report.json  SHA256SUMS
ro-crate-metadata.json  CITATION.cff
definitions/<definition digest>/{agent.yaml, definition.json, files/..., mcp/<id>.yaml, overlay.json?}
profiles/models/<id>.yaml   profiles/sandboxes/<id>.yaml
runs/<run id>/{manifest.json, events.jsonl, transcript.jsonl?, artifacts.json, artifacts/<NN>-<name>}
```

- `experiment.json`: the store record, and every slot with its split and attempt.
- `scores.csv`: one row per run and metric, with the header `experiment, arm, seed, noise, repeat, split, attempt,
  run_id, ending, metric, value`. `metric` is `name@version` for a registry metric, and a bare name for a score posted
  from outside. An empty `value` means the metric was not computed for that run. Values are written with `repr`.
- `results.csv`: the results table (below), the same bytes `maef experiment results` prints. `maef_api.analysis.load_experiment`
  reads it.
- `definition.json` names the agent, the variant, the digests, `git_rev`, `dirty`, the MCP servers, whether an overlay
  was applied, and the model and sandbox profile files.
- `profiles/<id>.yaml` is written as `<id>@<sha12>.yaml` when one profile id has several contents. Credentials appear as
  references only (`env:NAME`, `aws:default-chain` and so on), never as values.
- `runs/<run id>/artifacts/` holds the artifact bytes. `artifacts.json` indexes them. An artifact that could not be read
  is listed with its error and no file.
- `report.md` and `report.json` are the stored report when one exists. Otherwise a report is built from the stored data
  and is not stored. It is dated by the end of the experiment's last run, so the bundle does not depend on the time of
  export.
- `SHA256SUMS` lists the sha256 of every other file, including `ro-crate-metadata.json` and `CITATION.cff`. It is
  checked with `sha256sum -c SHA256SUMS`, from the folder.

### RO-Crate, CITATION.cff and provenance (5.2)

Every bundle also holds two files at its root.

- `ro-crate-metadata.json` is an RO-Crate 1.1 description (`conformsTo` `https://w3id.org/ro/crate/1.1`). Its `@graph`
  is the descriptor, then the root `./`, then every other entity sorted by `@id`. Every file is a `File` with
  `encodingFormat`, `contentSize` and `sha256`. Every folder is a `Dataset` with `hasPart`. The root carries `name`,
  `description`, `identifier`, `datePublished`, `license`, `citation` (the CITATION.cff), `author` when a person is
  given, and `mentions` (the actions).
- `CITATION.cff` is Citation File Format 1.2.0, with `type: dataset`, a title made of the experiment id and question,
  `date-released`, `authors`, and a licence (`license` for an SPDX id, `license-url` for a URL).
- `datePublished` and the CFF `date-released` are the latest run's `finished_at`, or the experiment's `created_at`
  when no run has finished. The clock is never read, so the bundle stays byte-identical.

Provenance follows the Process Run Crate pattern, with W3C PROV-O terms (`prov:wasInformedBy`) where RO-Crate has none:

- One `CreateAction` per run (`#run-<run id>`). Its `agent` is `#maef` and the person, when given. Its `instrument` is
  `#maef` and the run's model profile (`#model-…`, a `SoftwareApplication` with `subjectOf` the profile file and
  `version` the model name). Its `object` is `spec.yaml`, and the definition's `agent.yaml` and `definition.json`. Its
  `result` is every file under `runs/<run id>/`. It has `startTime`, `endTime` and `actionStatus` (succeeded or failed).
- `#scoring` is a `CreateAction` with `prov:wasInformedBy` every run action. Its `object` is the run folders, and its
  `result` is `scores.csv`.
- `#reporting` is a `CreateAction` with `prov:wasInformedBy` `#scoring`. Its `object` is `scores.csv` and `spec.yaml`,
  and its `result` is `report.json` and `report.md`.

Person:

- The person comes only from `author_name`, `author_orcid` and `author_affiliation` (CLI flags or the query parameters
  of the route). Nothing is read from git config, the OS user or the environment.
- With a name, the crate has a `Person` entity. Its `@id` is the ORCID URL when an ORCID is given, otherwise
  `#person-<first 12 hex digits of the sha256 of the name>`. The CFF lists the author with `family-names`,
  `given-names` (split at the last space), `orcid` and `affiliation`.
- Without a name, no `Person` is written, and CITATION.cff names the team from pyproject's `authors` (`The MAEF
  Authors`).

Licence:

- `license` (CLI `--license`, query `license=`) is an SPDX id such as `MIT`, or an http(s) URL.
- The default is the project's `license` in pyproject (`Apache-2.0` in this checkout), then the installed package's
  `License-Expression`. If neither gives an id, the bundle states no licence.
- An SPDX id becomes a `CreativeWork` at `https://spdx.org/licenses/<id>.html`, referenced by the root. A URL is used
  as the licence's `@id`, and CFF gets `license-url` instead of `license`.

Hashes:

- The crate lists every file of the bundle, including `CITATION.cff`, except itself and `SHA256SUMS`. The descriptor
  `ro-crate-metadata.json` is not a data entity, because the crate cannot contain its own hash.
- `SHA256SUMS` is computed last. It covers `ro-crate-metadata.json` and `CITATION.cff`.
- The secret scan covers the new files too.

Validation: the `dev` group pins `roc-validator==0.14.0` (which also pins `rich` to 14.3.4). A test runs it at profile
`ro-crate-1.1` and level `REQUIRED` (38 checks pass), and is skipped when it is not installed. The structural tests
always run.

### Determinism

The same stored data always gives the same bytes. The bundle has no export timestamp. JSON has sorted keys and JSONL
has stable ordering. The tarball has sorted entries with mtime 0, uid and gid 0, no owner names, and a gzip header with
no time and no file name. Folder mode and tarball mode produce the same files.

### Secrets

- The server scans every file for the values of the secrets the exporting process can see. Those are the environment
  variables named by `env:NAME` in the pinned profiles and MCP manifests, and every variable whose name contains KEY,
  TOKEN, SECRET, PASSWORD or CREDENTIAL. Only values of at least 8 characters count. Each value is also looked for in
  its JSON-escaped form.
- A match gives 409 `export_contains_secret`, which names the files and never the value. Nothing is written.
- With `redact`, each occurrence becomes `[REDACTED]`. The README then lists the files under a Redaction heading, and the
  checksums are computed after redaction, so the bundle still verifies.
- Redaction covers only the values the exporting process can see. It does not search for other secrets.

### Not implemented yet

- `maef experiment rerun` (5.5).
