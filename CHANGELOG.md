# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

Phase 1 of the roadmap: runs you can trust.

### Added

- Inspect AI task import (S1.1, maef#595): `maef task import --inspect TASK [--limit N] [--first-target] [--sandbox PROFILE]` turns an Inspect AI task (`inspect_evals/<task>` or a local `.py`) into a MAEF suite: samples become cases, the scorer becomes a built-in grader or a `judge`, multiple-choice options are formatted into the prompt, and an agentic or tool-using solver is refused. A `source:` block in `task.yaml` records the task, the Inspect versions and a dataset revision when known, and the command prints every part it could not represent. The optional `inspect` extra (`uv sync --extra inspect`); `maef task lint`/`preview` show `source:`.
- Releases for agents with components (6.1a, maef#593): `maef agent promote` no longer refuses an agent that uses `components:`. Resolving an agent at a git `revision` now reads `components:`, the component folders and `maef.lock` from that commit and resolves each component by its locked digest (a missing or stale lock, or a digest the commit does not hold, is refused; nothing falls back to the working tree). The draft carries the re-locked `maef.lock`, the release notes list each component digest (`- component: ...`) and `tag` checks them. `maef agent gate` and `maef agent bundle` work on component agents.
- Specialist bundles (6.2, maef#470): `maef agent bundle NAME@vN -o PATH` packs a released agent (its definition at the release revision, components, MCP manifests, sandbox profile, required model capabilities and the release evidence as a referrer) as an OCI image layout, a folder or a `.tar`; `maef agent install PATH [--dir PROJECT] [--force]` verifies every blob digest and the manifest chain, refuses unsafe paths and links, unpacks into the project, updates `maef.lock` and prints the model capability needed. Secrets, model profiles and images are never packed. `scripts/check-wheel.sh` now bundles, installs and runs an agent from the wheel.
- Regression gate (6.3, maef#471): `maef agent gate NAME --candidate REV [--released REV|vN] [--size] [--task] [--margin METRIC=VALUE] [--metric NAME] [--yes] [--no-run] [--experiment ID] [--json]` runs a 2-arm experiment (`released` and `candidate`, the same agent at two git revisions, on the validation split) and passes the candidate when, for each gated metric, the lower bound of the paired-bootstrap interval of the oriented difference (level `1 - 0.05/m`, Holm-adjusted) is above minus the margin (`hidden_pass_rate` 0.05 absolute; `cost_usd` and `tokens_total` 10% of the released mean). Exit 0 pass, 1 fail, 2 no verdict (too little data never passes). `maef agent promote` over an existing release needs a passing gate (`--gate-experiment ID`, or it runs now; `--skip-gate` is recorded in the release notes as skipped). New experiment arm field `revision:` pins an arm to a git revision.
- The model judge runs on the API server (B.4c, maef#586): `POST /api/v1/runs/{id}/judge` (`?force=true`) judges a finished run with the server's credentials, taking the suite, seed, noise and answer from its own records; `maef experiment run` no longer needs a model key on the client. Judge cost is added to the experiment's spend (`judge_usd`) and counts toward `ceiling_usd`; a spent ceiling refuses with 409 `ceiling_reached`. Also 409 `run_not_finished`, `not_judged`, `already_graded`, `suite_changed`. `MaefClient.run_judge`; the `judge_factory` option is removed.
- `maef task new ID --grader python|command|judge` (B.4b, maef#585) scaffolds the code graders: a commented `grade.py`; a one-case coding task whose hidden `python -m unittest` test lives in the grader command (the default image has no pytest; `image:` is pointed to); a `rubric.md` with pass and fail criteria and a `profile` (your first model profile, else a marked placeholder that lint flags), with a cost and noise warning. `maef task import` accepts `--grader python|judge`; `command` is refused with the reason.
- A per-suite grading image (B.4a, maef#584): `grader.image` on a `python` or `command` grader runs it in your own digest-pinned image (for example one with `pytest`); an unpinned image is refused by `maef task lint` unless `MAEF_ALLOW_UNPINNED_IMAGES=1`; the container hardening is unchanged and the image is recorded in the suite digest and `conditions.task.grader_image`.
- Code graders and a model judge for task suites (B.4, maef#529): `grader: {type: python, file, function}` runs your `grade(output, case)` in the hardened, network-less grading container (never imported on the host; a crash or bad return is a grading error for that case), `grader: {type: command, run, timeout_s}` runs a command over the agent's workspace in that container (pass = exit 0; one case per run), and `grader: {type: judge, profile, rubric, repeats}` asks a model for a JSON verdict through the model adapter. The grader file, rubric and judge profile digests are pinned in the manifest (`conditions.task`, `conditions.task.judge`); new metrics `grader_score`, `judge_tokens_total`, `judge_cost_usd`, `judge_agreement`; `maef task lint` and `maef lint` warn that judging costs money and is noisy; the cost estimate includes judge calls.
- `maef experiment new` (B.3, maef#528): defines an experiment from a question (`--question prompt|model|skill|setting|harness`, `--size smoke|standard|thorough`) by prompts on a terminal or by flags in scripts; writes a short commented `experiments/<name>.yaml` (inline arm overlays, every other factor in `fixed:`, `split: dev`), prints the run count, assumed detectable effect, worst-case tokens, cost estimate and lint result, and asks `Run it now? [y/N]` (`--yes`, `--no-run`, `--force`).
- `maef task` (B.2, maef#527): `new ID [--grader]` scaffolds a commented suite that passes lint, `lint ID|PATH [--json]` lists every problem with file, line and a fix hint, `preview ID [--seed] [--noise]` shows the exact task text, the expected answers and the seed's split, and `import ID FILE --input COL --expected COL` builds a suite from a local CSV or JSONL file. An empty `expected` is now a lint error.
- Results as a table (U.6, maef#524): `maef experiment results ID [--format csv|jsonl|parquet] [-o FILE]` and `GET /api/v1/experiments/{id}/results` give one row per run with arm, agent, factors, instance, split, ending, every metric, tokens and cost; `results.csv` joins the export bundle. `maef_api.analysis` (`load_experiment`, `paired_effect`, which recomputes the report's paired effect) and the optional `analysis` extra (pandas, pyarrow); `examples/notebooks/first-experiment.ipynb`, run by `tests/test_notebook.py`; docs/ANALYSIS.md and docs/FAQ.md.
- Task suites from files (B.1, maef#526): `tasks/<id>/task.yaml` + `cases.jsonl` is a task family with built-in graders (`exact`, `contains`, `regex`, `number`, `choice`, `json_fields`) graded in-process from `output.md` with no container, `cases_per_run`, `seeds: all` (one seed per case), `maef lint` checks with line numbers, and the suite digest in the run manifest (`conditions.task`, omitted for built-in families). Example `examples/tasks/capitals/`, docs/TASKS.md.
- `maef demo` (U.2, maef#520): a one-minute, offline two-arm experiment on a built-in fake model (`api_dialect: demo`, refused by the ordinary API and worker) with a container-free `demo` task family; prints the report, a short "how to read this" and next steps. `--keep`, `--seeds`, `--repeats`, `--json`.
- First-run fixes (U.7, maef#525): `maef doctor` (OK/WARN/FAIL checks with a fix line; `--containers`, `--remote`, `--json`), a
  container-free starter agent `hello`, one default API port (8765) with `make api PORT=`, `maef lint --strict`, and worker
  log lines that name the URL and HTTP status and back off up to 60 s. `maef lint` now warns (not errors) about a missing
  model profile in an experiment spec; the example specs use `split: dev`; `init` prints the same next steps as the docs
  and no longer claims the container runtime works; a failed run with `mcp_unavailable` points at `maef doctor --containers`.

- Components (A.1, maef#475): versioned, content-addressed skills, prompts, plugins, MCP servers, model profiles and
  sandbox profiles (`apps/api/maef_api/components.py`, docs/COMPONENTS.md). `maef component digest|lint`, an optional
  `components:` list in `agent.yaml` and `conditions.agent.components` in the run manifest, both omitted when empty so
  existing digests are unchanged; JSON Schemas under `schemas/component-*.schema.json`.
- OCI registry (A.4, maef#477): `maef push` and `maef pull` store components and agents as OCI artifacts in any
  distribution-spec 1.1 registry (`apps/api/maef_api/oci.py`, docs/COMPONENTS.md). A stdlib client, as `otel.py` is
  for OTLP, with docker/podman credential reuse, a verified content-addressed blob cache, immutable version tags, and
  `-m registry` tests (`make test-registry`) against a throwaway Zot, checked by the plain `oras` CLI.
- `maef.lock` (A.2, maef#476): `maef lock [--upgrade [REF...]] [--check]` resolves component references to exact
  digests (`apps/api/maef_api/lockfile.py`, docs/COMPONENTS.md). A run or experiment of an agent that declares
  `components` is refused with 409 `lock_missing` / `lock_stale` unless locked; dev-mode `--no-lock`, `no_lock` or
  `MAEF_NO_LOCK=1` skips it and the manifest records `conditions.agent.unlocked`. Agents without `components` are
  unaffected.
- Registry aliases with evidence (A.6, maef#480): `maef alias set|show|history` move `alias.<name>` tags. `@candidate`
  moves freely; other aliases need an experiment report whose arm wins beyond noise and has no worse arm, or
  `--force --reason`. Each move attaches the report and an alias-move record as OCI referrers and appends to the
  ledger's `alias_moves` table (`apps/api/maef_api/aliases.py`).
- Plugins as a first-class factor (2.9, maef#440, in progress): a plugin component's skills and MCP servers are
  merged into the agent in declared order, `Variant.components` can drop one (an ablation), a `plugins` experiment
  factor keeps plugin contributions out of the `skills`/`mcp_servers` factors for `fixed:`, and
  `maef plugin import` converts a Claude Code plugin folder (listing what it cannot represent). The design is
  docs/PLUGINS.md.
- Cookbook (U.5, maef#523): six worked examples in `examples/` - prompt A/B, skill ablation, model A/B, a runtime
  setting, harness comparison, and your own task suite - each a README (question, setup, command, expected shape,
  how to read it, cost) plus a minimal spec, indexed by question in docs/COOKBOOK.md. Every spec is validated in CI
  against a real project, and one example runs end-to-end on the fake model (tests/test_cookbook.py).
- Signed artifacts and provenance (A.5, maef#479): `maef push --sign [--key FILE]` attaches a cosign signature and
  an in-toto/SLSA-v1 provenance attestation (source commit, builder, component digests) to the pushed manifest as
  OCI referrers; `[registry] require_signed` + `cosign_pub` in `maef.toml` makes `maef pull` refuse an unsigned
  artifact before writing anything. Tests on Zot: sign -> verify -> attest -> tamper -> verify fails, and the policy.
- Reports are interpreter-independent: statistics are rounded to 12 significant digits at the source, so the same
  inputs give byte-identical reports (and golden tests) on Python 3.11, 3.12 and 3.13.
- Quickstart and README (U.3, maef#521): `docs/QUICKSTART.md`, first after Home in the site nav - the demo, a free
  local or hosted model, a 10-line experiment and how to read its report. The README now leads with the problem
  ("did it help, or was it noise?"), the demo as its first command and a 3-step path, with the doc links trimmed to
  the user-facing pages. `experiments/examples/hello-ab.yaml` is the shipped 2-run example, and
  `tests/test_quickstart.py` runs every local command block of both pages (and fails on an unaccounted one).
- Plan, apply and state (A.3, maef#478): `maef plan [-out FILE] [--repo REGISTRY/REPO] [--detailed-exitcode]` diffs
  the declared components and agents against what was published - and the registry tags - with Terraform-style
  marks and exit codes (0/2/1); `maef apply PLAN` pushes exactly a saved plan (refusing a stale one or an immutable
  version), refreshes `maef.lock` and records the state in the ledger's `artifact_state` table, which
  `maef state list|show` reads.
- Agent releases (6.1, maef#466): `maef agent promote <experiment> <arm>` bakes a winning arm into a reviewed draft
  branch with `RELEASES/vN.md` notes (a within-noise or worse arm is refused unless `--force --reason`, audited),
  `maef agent tag <name>` tags the merged commit after checking its definition digest, and `maef agent info <name>`
  shows the released versions with their evidence. The registry half is `maef alias set champion ... --evidence`
  (A.6).
- Container runtime layer (A.7, maef#474): `nerdctl` joins podman and docker behind the one `OciCliSandbox`
  interface, selected with `MAEF_CONTAINER_RUNTIME=podman|docker|nerdctl` (auto-detected; `MAEF_OCI_RUNTIME` still
  works), and the sandbox conformance suite now runs once per available runtime, with a CI matrix for podman and
  docker. A missing runtime is skipped with a reason. `docs/RUNNING.md` documents the rootless/rootful differences.

### Fixed

- The worker now re-derives the agent it runs from the lease's `agent.yaml` bytes, variant and overlay for every run,
  not only overlay runs, and refuses a lease whose parsed agent differs (`definition_mismatch`, maef#483).

- Token accounting (R1): every settle path, including lease expiry, charges min(max(reported, recorded),
  reservation); over-reports are clamped and recorded as `budget.overreport`; `tokens_used` is bounded.
- Worker outages (R2): the worker retries reports and heartbeats with capped, jittered backoff until its lease
  deadline, and stops at once when the run is no longer its own; artifact store failures end the run as
  `artifact_error` instead of crashing the worker.
- Gateway output (R3) is wrapped in a block with a per-call random delimiter; `maef-result` tags inside it are
  neutralised.
- Sandbox output (R4) is streamed with a per-stream byte cap, and the command is stopped when it overflows.
- Worker credentials (R7): only names referenced by local model profiles or MCP manifests, or listed in
  `MAEF_WORKER_ALLOWED_CREDENTIALS`, are resolved; a profile's key works only with that profile's endpoint; an MCP
  server's secrets are passed only when the lease's manifest matches the worker's local copy.
- `docs/SECURITY.md` and `docs/BUDGETS_OBSERVABILITY.md` describe what the code does, with known gaps listed.

### Added

- Claude Code harness adapter (H.7): `harnesses/claude-code/` installs the proprietary CLI at build time (never
  redistributed), maps the run's proxy URL and key to `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN`, installs the
  agent's skills under `~/.claude/skills`, writes the system prompt to `CLAUDE.md` and runs `claude -p` headless
  with permissions skipped (the container is the sandbox). Registered as `runtime.harness: claude-code`; an OCI test
  runs it on the fake model through the proxy.
- Codex CLI harness adapter (H.7, maef#515): `harnesses/codex/` installs `@openai/codex` 0.177.4 (Apache-2.0) on the
  Debian node image, writes `$CODEX_HOME/config.toml` (a `maef` provider with `wire_api = "responses"` at the run's
  proxy URL, key read from the environment, telemetry and update checks off) and `AGENTS.md` from the system prompt,
  and runs `codex exec` with Codex's own sandbox bypassed (the container is the sandbox). Registered as
  `runtime.harness: codex`; the config is kept as the `codex-config.toml` artifact. The Responses endpoint now drops
  the `namespace` and `web_search` tools Codex always sends (named in the ignored parameters) instead of a 400.
- Model proxy: an OpenAI Responses endpoint `POST /v1/responses` (streaming and not) over the same adapter and
  accounting path as `/v1/chat/completions`, so Codex can use `wire_api = "responses"` (maef#513).
- Auth hardening (6.4, maef#460): API tokens can expire (`maef admin token create --ttl 30d|12h|90m`; `expires_at` is
  shown by `token list`; migrations SQLite 19, PostgreSQL 12). Per-token rate limits (`MAEF_RATE_LIMIT_PER_MINUTE`,
  default 600) and per-address failed-authentication limits (`MAEF_AUTH_FAIL_LIMIT_PER_MINUTE`, default 30) return 429
  with `Retry-After`. Rejected requests are audited in bounded rows. Event streams re-check their token every
  `MAEF_SSE_RECHECK_SECONDS` (default 30) and close when it is revoked or expired. `maef api` gains `--ssl-certfile`
  and `--ssl-keyfile`. `scripts/mutate-auth.sh` runs mutation testing on `auth.py` (248 of 296 mutants killed, 83.8%).
- Index search (5.4, maef#453): `GET /api/v1/experiments` and `GET /api/v1/runs` take filters (agent, model, family,
  metric, date, and for runs arm, experiment and ending) with `limit` and `offset`. `maef experiment list` takes the
  same filters, and `maef runs search` is new. The `maef experiment list` text output changed: each line now adds
  `arms=`, `runs=` and the headline of the newest stored report. Migrations: SQLite 18, PostgreSQL 11.
- Harness comparison (H.6, maef#467): `experiments/examples/harness-comparison.yaml` compares `maef`, `deepagents` and
  `strands` on the `tdd-engineer` agent (135 runs), with a 9-run pilot spec, both on the `openrouter-harness` profile.
  The experiment factors gained `harness` and `runtime_settings`, so a spec can fix a model setting, `skills_mode` or
  the harness; a fixed factor that differs names the field. `scripts/run-harness-comparison.sh [--pilot]` runs it. The
  paid run is pending the owner's approval.
- Experiment export (5.1, maef#465): `maef experiment export ID -o DIR|FILE.tar.gz` writes a finished experiment as a
  deterministic bundle in open formats (JSON, JSONL, CSV, YAML, Markdown, plus the original artifact bytes), with
  `SHA256SUMS` to verify it. A bundle that would contain a secret value is refused unless `--redact` is given.
- RO-Crate and PROV (5.2, maef#469): every export bundle also holds `ro-crate-metadata.json` (RO-Crate 1.1, with a
  `CreateAction` per run and PROV links to scoring and reporting) and `CITATION.cff` (CFF 1.2.0). `maef experiment
  export` takes `--author-name`, `--author-orcid`, `--author-affiliation` and `--license`, with matching client and API
  parameters. Nothing is read from git or the environment, and `roc-validator` checks the crate in the test suite.
- MCP servers for external harnesses (H.5, maef#452): `deepagents` and `strands` use the run's MCP servers, through
  the worker's `POST /mcp/<server id>` endpoint on the model proxy. The servers are the same containers, egress proxy
  and secret rule as the built-in loop, and each call is recorded as the native `tool.call` and `tool.result` events
  (with `server`). The harness container keeps no network. A harness that cannot reach a server exits 3. An OCI test
  per harness uses a stdlib test MCP server; a live `research-analyst` fetch run is not done yet.
- Held-out seed splits (4.8, maef#450): every seed of a task family is `dev`, `validation` or `test` by a global hash
  rule, which an experiment spec can override with `splits:`. `split:` runs one or more splits, and the test split
  needs `--use-test-split --reason` (or the API's acknowledgement) and is audited. The report adds `by_split` and
  `headline_scope`, and a held-out headline never uses dev. Migrations: SQLite 17, PostgreSQL 10.
- Anthropic Messages endpoint on the model proxy (H.1): `POST /v1/messages` translates the Messages request and
  response (text, `tool_use`/`tool_result`, the SSE event sequence) onto the same `ModelAdapter` and accountant as
  chat completions, so events, usage, transcript and budget are identical; `POST /v1/messages/count_tokens` is a
  character estimate that never calls the model; `x-api-key` is accepted as the run key. Error bodies on those routes
  are Anthropic-shaped.
- Strands harness adapter (H.4): `harnesses/strands/` with locked `strands-agents[openai]` dependencies, a
  `Containerfile` and a `maef-harness-run` entry point. It builds a Strands `Agent` (`OpenAIModel` through the
  model proxy, a shell tool rooted at `/workspace`, skills read on demand from `/maef` or inlined with
  `skills_mode: inline`) and writes `/workspace/out/output.md`. Registered as `runtime.harness: strands`; the
  OCI test covers both framework harnesses.
- Deep Agents harness adapter (H.3): `harnesses/deepagents/` with locked dependencies, a `Containerfile` on the
  pinned python base and a `maef-harness-run` entry point. It builds a deep agent (`ChatOpenAI` through the model
  proxy, skills read from the read-only `/maef` mount, a shell backend rooted at `/workspace`, and the
  `harness_options` `subagents` and `planning`) and writes `/workspace/out/output.md`. Registered as
  `runtime.harness: deepagents`; the manifest records the framework and its version. An OCI test runs it end to
  end on the fake model.
- Second benchmark family (4.5): `settings`, a text-parsing family (an INI-like settings format to typed dicts)
  whose noise changes the comment character, separator, boolean words and names, then the rules (inline comments,
  last duplicate wins, an implicit default section). A reference parser defines the expected values, each variant
  has 15 hidden cases graded in the separate grading container, and `docs/BENCHMARKS.md` lists the families.
- Power and sample-size planner (4.7): `maef experiment power` estimates the between-instance and repeat
  variance components from a pilot experiment in the ledger and recommends (seeds, repeats) pairs that reach a
  target power, with each pair's run count and cost; `maef experiment plan --power-from ID` prints the minimum
  detectable effect for the spec's size. The power is the normal approximation of the paired test
  (`experiments/power.py`, standard library only), checked against a simulated sign-flip test and documented in
  `docs/STATISTICS.md`.
- Bench replay (2.8): `maef bench replay` prints a recorded run turn by turn - replies, reasoning, tool calls
  with arguments, tool results with exit codes and output, and running token and cost totals - from the
  transcript when one was recorded, from the events otherwise (with a note, still exit 0). `--json` emits a
  stable schema (CONTRACTS.md) and `--full` stops truncating. It reads a run id through the API or a run
  directory on disk, and reuses `bench/trace.py` for parsing.
- Run manifest (phase 2.1): every agent run stores `run-manifest.json` before its first model call. It records the
  agent files, prompt and first message, the exact tool definitions, request settings (sent or unset), the model
  endpoint, sandbox and image digest, MCP manifests, the harness version and commit, and the host and container
  runtime. Its sha256 (`manifest_digest`) is on the run record, so runs with equal digests had equal inputs. The
  schema is in `schemas/run-manifest.schema.json`. A run whose manifest cannot be stored ends `artifact_error`
  without calling the model.
- Agent variants (phase 2.6): `agent@variant` runs a named overlay declared under `variants:` in agent.yaml. A variant
  may change instructions, skills, profiles and budget, but never widen tools, MCP servers, network or budget. Each
  variant pins its own digest, and the run records `variant`. Unknown or widening variants are refused with
  `unknown_variant` (404) or `variant_widens` (409), and `maef lint` checks every variant.
- Experiment spec (phase 3.1): a YAML file in `experiments/` that names two or more arms, a task family, seeds, repeats
  and metrics. `maef experiment validate` and `maef experiment plan` check it and list the runs, without running
  anything. Identical arms, fixed factors that differ and unequal budgets are refused. The schema is in
  `schemas/experiment-spec.schema.json`.
- Experiment store (phase 3.2): the ledger stores experiments and their planned slots, and a run can fill a slot when
  it is admitted (`RunRequest.experiment`). A slot that is taken, belongs to another arm or sits in a closed experiment
  is refused with a 409 and nothing is kept. There are no API routes or CLI commands for experiments yet.
- Experiment scheduler (phase 3.3): `experiments/run.py` runs a stored experiment's slots a few at a time, in
  block-randomised order. It retries infrastructure losses, stops on a refused admission and resumes from the
  ledger. It is in-process only; the CLI and HTTP routes come in task 3.5.
- Experiment cost guard (phase 3.4): model profiles take an optional `pricing` block.
  `maef experiment estimate SPEC.yaml` estimates an experiment's cost from the prices and earlier runs. A
  `ceiling_usd` stops the scheduler before it would pass the ceiling, and refuses to start when an arm has no
  pricing. Running from the CLI comes in task 3.5.
- Experiment run, end to end (phase 3.5): `maef experiment run SPEC.yaml` creates an experiment, runs its slots from the
  client over the API, grades finished runs locally and stores their scores. `--resume`, `--timeout` and a remote stop
  are supported. `status`, `report` and `list` read the experiment, and `report` gives per-arm means, min and max
  with losses. The API gains 13 `/api/v1/experiments` routes under the new `experiments:write` scope. Statistics
  are still to come.
- Metric registry (phase 4.1): metrics are defined in code with `@metric` and versioned; seven built-ins (success,
  hidden_pass_rate, tdd_verdict_ok, tokens_total, cost_usd, turns, duration_seconds) are scored when a run settles and
  on read. Raw grades are stored per run (`POST /runs/{id}/grades`), scores per version, and `maef metrics list|rescore`
  and `GET /runs/{id}/scores` read them. Experiment reports show `metric@version`. Statistics and the four-group set
  are still to come.
- Paired statistics (phase 4.3): arms are compared on the same task instances, with bootstrap intervals, a paired
  effect size, permutation p-values and Holm-Bonferroni adjustment. A directional verdict needs the interval to exclude
  zero and the (adjusted) p-value to be at most 1 - ci; otherwise it is within noise. At least 6 instances are needed.
  See [docs/STATISTICS.md](docs/STATISTICS.md).
- Metrics in four groups (phase 4.2): every built-in metric is `outcome`, `process`, `efficiency` or `safety`. A metric
  with nothing to measure stores a reason in `run_scores.note`. Safety metrics count refused commands, denied egress,
  budget stops and injection-phrase hits. `tdd_verdict_ok` is renamed `test_first` (the old name still resolves).
  `maef metrics list --markdown` prints the table in `docs/BENCHMARKS.md`.
- Experiment report (phase 4.4): `maef experiment report ID [--format md|json]` and `GET /api/v1/experiments/{id}/report`
  build the statistical report from stored data: paired differences with intervals, effect sizes, corrected verdicts,
  per-split comparisons, descriptive noise levels, losses and cost. Each build is stored by content digest, so
  unchanged data is not stored twice. The schema is `schemas/experiment-report.schema.json`. See "Experiment report" in
  `packages/contracts/CONTRACTS.md` and [docs/STATISTICS.md](docs/STATISTICS.md).
- Served-model capture (phase 2.2): each model call records what the provider reported about who served it, and each
  run records whether the turns agreed (`served_consistent`, `served_values`). The experiment report shows the served
  models per arm and warns about inconsistent or mixed serving. Bedrock records nothing, since its replies do not name
  the model served.
- Provider pinning (phase 2.3): a model profile may set `provider_pin` (`order`, `allow_fallbacks`) to send OpenRouter's
  `provider` object. A turn served by a provider outside `order` ends the run as an infrastructure loss
  (`provider_mismatch`), unless `allow_fallbacks` is set, which records `provider_pin_warning` instead.
- Per-agent model settings (phase 2.4): `runtime.model` sets temperature, top_p, seed, max_output_tokens and
  reasoning_effort, plus `extra` request keys, and variants can change them. An unsupported setting is refused
  unless `optional` lists it (then ignored); a rejected non-optional setting ends the run as `setting_rejected`.
- Skills mode and tool limits (phase 2.5): `runtime.skills_mode` (`inline` renders the pinned skill files into the
  system prompt; `on_demand`, the default, lists them for `read_agent_file`) and `runtime.tool_limits`
  (`exec_timeout_s`, `max_result_bytes`) narrow the harness limits for built-in tool results. The manifest records the
  effective values.
- `maef agent render AGENT[@VARIANT]` (phase 2.7) prints the first model request without calling a model: the system
  prompt, tools, settings and digests. `--format json` is the exact request body; `--diff` compares two arms.
- Model proxy (phase H.1): an OpenAI-compatible `/v1/chat/completions` in front of a run's model adapter, reached with
  a run-scoped key. Each call is accounted by the same code as the built-in loop, so events, tokens and transcript
  match a direct run. The worker starts it for external harnesses only (H.2); the CLI and API do not.
- Harness seam (H.2): `runtime.harness` (`maef` or `stub`) runs an agent in a container whose only route to the
  model is a relay to the worker's model proxy over a Unix socket. Exit 0 is `completed`, 1 `harness_failed`,
  other `harness_error:<code>`. Verified on rootful docker; the rootless paths are not yet run.
- Factorial designs and attribution (task 4.6): `design: factorial` generates the arms from factors, with two-level
  fractions for 3 to 7 factors. `maef experiment attribute` fits main effects and two-way interactions, with their
  variance shares. Factorial experiments run end to end, since runs can carry inline overrides (see the bullet below).
- Inline run overrides (maef#495): `RunRequest.overrides` (`overrides=` on `MaefClient.submit` and `preview`) applies a
  variant-shaped overlay to one run, after its named variant, under the same envelope rules (409 `variant_widens`, 422
  for an unknown field). The overlay is pinned, digested and re-checked by the worker, and an overlay run's manifest
  records `overrides.json`. Experiment arms with `overrides` run and are priced from their effective profile, and
  `maef agent render --overrides FILE.yaml` renders with an overlay. No schema migration.
- Run endings: every terminal reason is an agent outcome or an infrastructure loss (`ending` on the run record);
  bench reports leave losses out of the score. Model endpoint failures end as `provider_error`.
- `maef admin account reset` starts a new budget period (audited).
- The fetch MCP server ships an explicit host list; `maef lint` warns on `*` in an allowlist.

### Changed

- Configuration endings (maef#491): a third class, `configuration`, covers deterministic rejections such as
  `sandbox_unavailable`, `definition_mismatch`, `network_not_permitted`, `setup_error:*`, `setting_rejected` and the new
  `provider_auth_failed` (HTTP 401/403, or an early 400). Like a loss, it is not scored, but the experiment scheduler
  never retries it: two slots with the same reason stop the experiment with that reason. Resuming gives those slots a
  fresh attempt. **API change:** `RunRecord.ending` can now be `"configuration"`. Clients that switch on `ending` must
  handle it.
- A worker without a project folder needs `MAEF_WORKER_ALLOWED_CREDENTIALS` to resolve any `env:` credential.
- `success` and `hidden_pass_rate` are version 2. An infrastructure loss gets no value (note `infrastructure loss`)
  instead of a score. Version 1 stays registered, so old rows keep their meaning.
- A unittest or pytest run that collects 0 tests (`Ran 0 tests`, `NO TESTS RAN`, `collected 0 items`) no longer counts
  as red. It is counted as an empty run (`test_runs_empty`).
- The experiment report route and CLI replaced the means-only report. `maef experiment report --json` became
  `maef experiment report --format json`, and `GET /api/v1/experiments/{id}/report` returns the statistical report
  (`format=json` by default, or `format=md`).
- **Breaking for some setups:** API `Authorization` headers must be exactly `Bearer <token>`. A lowercase scheme, extra
  whitespace or a malformed token now gets 401 (see Added). Check any script or proxy that rewrites the header.
- **Breaking for some setups:** `maef api --host` on a non-loopback address refuses to start unless `--ssl-certfile` and
  `--ssl-keyfile` are given, or `MAEF_ALLOW_INSECURE_BIND=1` is set for a TLS-terminating proxy. Existing deployments
  that bind a LAN address without TLS must add one of these.

## [0.1.0] - 2026-11-26

First release. What exists:

- Agents defined in files (instructions, skills, tools, budget), pinned by git revision and file digest for every run.
- A FastAPI service, a separate worker, a SQLite or Postgres ledger and local or S3-compatible result storage.
- Model adapters for Ollama, LM Studio, OpenAI, Anthropic and AWS Bedrock, and decision models (Jev, Clef).
- Token budgets reserved before a run; per-run and account-wide limits.
- Podman or Docker sandboxes, MCP tool servers behind an egress allowlist, and the `maef mcp` gateway.
- Scoped API tokens, worker credentials, an audit log, git-backed drafts for editing agents.
- OpenTelemetry export, Prometheus metrics, golden-task evals and the `maef bench` benchmarks.
- A terminal interface (`apps/tui`) and a read-only web Studio (`apps/studio`).

Release engineering in this version:

- Apache-2.0 licence, NOTICE and TRADEMARKS.md.
- Packaging as a wheel and sdist (hatchling). The starter agents, sandbox and model-profile examples, MCP server
  manifests, schemas and evals ship inside the wheel; `scripts/check-wheel.sh` builds it, installs it into a throwaway
  tool directory and runs `maef init`, `maef lint` and a run against a fake model.
- `maef --version`, `maef api` and `maef worker`.
- `maef init` in an empty folder creates a project: starter files, `maef.toml`, a git repository with the starter
  files committed (agent definitions are pinned by git revision), then the model profile, results folder and database.
- `project_root()`: the project is `MAEF_HOME`, else the nearest folder above the current one with a `maef.toml`, else
  the source checkout.
- CI on GitHub Actions: lint, types, unit tests on Python 3.11 to 3.13, container suites, TUI tests, Studio build,
  dependency audit, package check, and a weekly macOS run.
- Test fixtures: a fake OpenAI-compatible model server, labelled test containers that are always removed, a budget
  property test, and strict expected failures for the known budget and worker-outage bugs.
- Tooling moved to uv (`uv sync`, `uv run`, a committed `uv.lock`), ruff for lint and format, ty for type checks.
- The `maef` command exits 1 on any failure (message on stderr), 2 on a usage error and 3 on a timeout. It used to
  exit 2 for API errors.
- `maef init` no longer reports success when it fails.
- Benchmark reports record the installed harness version alongside the git revision.

Known issues (from the 2026-11-25 readiness review; fixes planned in `docs/ROADMAP.md`, phase 1):

- A worker can report more tokens than its run reserved, and an expired lease is charged only the reservation (R1).
- A worker abandons its run when the API is unreachable for more than about 3 seconds (R2).
- Agent output returned through the gateway is not escaped (R3); sandbox command output is buffered in full before
  it is cut to size (R4).
- `docs/SECURITY.md` and `docs/BUDGETS_OBSERVABILITY.md` claim some protections the code does not provide yet (R7).
