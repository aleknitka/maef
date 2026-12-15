# Agents as code: components, a lock file and an OCI registry

Status: Design, approved (A.0, maef#473). A.1 (components and tree digests) is implemented: see [COMPONENTS.md](COMPONENTS.md). The rest is not built.

Written on branch `docs/agents-as-code`. Claims about MAEF's current behaviour were checked against the code at this
branch. Claims about Terraform, OCI, ORAS, Zot, cosign, SLSA and Claude Code were checked on 2026-12-13 against the
pages listed under Sources. Items that were not checked, or could not be confirmed, are marked **unconfirmed**. Nothing
in this document is built.

## Summary

- An agent today is a folder: `agents/<id>/agent.yaml`, an instructions file, and optional skill files. MAEF pins it
  to exact bytes when a run starts and records a digest. Nothing is versioned across folders, and nothing is shared
  between agents except by copying files or by naming a profile or MCP server that already sits in the repo.
- Proposal: treat every reusable piece (skill, prompt, plugin, MCP server, model profile, sandbox profile) as a
  **component** with a version label and a content digest. An agent is a composition of components.
- Three layers, as in Terraform: a **declared** file (`agent.yaml` with references), a **resolved** lock file
  (`maef.lock`, committed, every reference pinned by digest, local ones too), and an **actual** layer (the OCI
  registry plus MAEF's run ledger).
- Components and agents are stored as OCI 1.1 artifacts. Signatures, provenance, experiment reports and alias moves
  attach to them as referrers. The registry is the one source of truth; the MLflow prompt registry is a mirror.
- Aliases such as `@champion` move only with evidence: an experiment in which the new version wins beyond noise and
  passes the regression gate (6.3 in PLAN_OF_ACTION.md). Each move is a recorded, signed-off step, so history is kept.
- Seven open questions, each with a recommendation, are at the end. The owner decides them before A.1 starts.

## Constraints

- **Pinned by content, not by label.** A version label is a convenience. The digest is what runs and what gets
  recorded. Two different digests must never carry the same
  `name@version`.
- **Offline works.** An OCI image-layout directory (`.maef/oci/`) must support every step that does not need a
  shared registry: build, lock, plan, apply, pull.
- **No new core dependency for the basic path.** Push, pull and referrers should work with the standard library, or
  with one optional client, as `otel.py` does for OTLP.
- **Runs do not depend on the registry.** A run uses the lock and the local content, never a live registry call.
- **Reproducible.** On a clean checkout, `maef lock` on the same declared file gives the same digests.

## What MAEF has today

Each point was checked in the code at this branch.

- **Agent folders.** `agents/` holds three agents: `tdd-engineer`, `research-analyst` and `python-smoke`. Each has
  `agent.yaml` and an instructions file (`SYSTEM.md`). `tdd-engineer` also has `skills/` with two plain Markdown
  files (`test-driven-development.md`, `python-sandbox.md`). These are not `SKILL.md` directories, and they have no
  frontmatter. Each file starts with a `# Skill:` heading.
- **Agent schema.** `schemas/agent-definition.schema.json` (exported by `maef schema export`). The required keys are
  `schema_version`, `id`, `version`, `display_name` and `description`. Other keys have defaults: `instructions`,
  `skills`, `tools`, `mcp_servers`, `permissions`, `runtime`, `budget`, `outputs`, `capabilities` and `variants`.
  `version` is a string label. The code does not check it against content.
- **Variants.** `agent@variant` selects an overlay from `variants:` in `agent.yaml` (`variants.py`). The overlay is
  applied before pinning. It may narrow tools, MCP servers, network permission and budget, but never widen them
  (`variant_widens`). It may change instructions, skills, model profile and sandbox profile. The variant name is
  added to the digest as a `variant` record. The digest is computed over the whole `agent.yaml` file, so all variants
  share the same file bytes.
- **Model profiles.** Read from `model-profiles/<id>.yaml` at the project root (`registry.py`, `model_profiles_dir`).
  That folder is created by `maef init`, not committed. The repo holds examples in `examples/model-profiles/`
  (seven profiles, including `openrouter`, `ollama` and `lmstudio`). The runtime default is `local-default`. A profile
  is pinned by the sha256 of its file bytes (`profile_digest`). It is not part of `definition_digest`.
- **Sandbox profiles.** `sandbox-profiles/<id>.yaml`, validated by `SandboxProfile` in `models.py`. Fields: `image`,
  `cpus`, `memory_mb`, `pids_limit`, `workspace_mb`, `network`, `require_rootless` and `user`. The image must be pinned
  by digest. A tag-only image is refused unless `MAEF_ALLOW_UNPINNED_IMAGES` is set. The profile is pinned by the
  sha256 of its file bytes (`sandbox_digest`, `definitions.py`, `_pin_sandbox`).
- **MCP servers.** `mcp-servers/<id>.yaml`, with its own `version` and a digest-pinned image. An agent refers to it as
  `<id>@<version>`. A version mismatch is refused (`definitions.py`, `_pin_mcp`). The repo has one: `fetch` at 0.3.0.
- **Pinning.** `Definitions.resolve` reads each file once and pins the same bytes it digests. `definition_digest` is
  a sha256 over length-prefixed records (`name`, byte length, bytes), in this order: `agent.yaml`, then the
  instructions and skill files in sorted order, then each MCP manifest as `mcp-servers/<id>.yaml`, then the variant
  name. It is bare hex, with no `sha256:` prefix. With `revision`, the files come from that commit's git objects, and
  `dirty` is False. Without it, `dirty` is set from `git status` over the agent folder and the files it references.
- **Canonical JSON.** `manifest.py` has `canonical_json`: sorted keys, compact separators, UTF-8. The run manifest's
  `digest` is sha256 over the canonical JSON of `conditions`. Each top-level part also has its own digest (`sections`).
  The run manifest is written before the first model call. Its digest is stored as `runs.manifest_digest`.
- **Artifacts.** `artifacts.py` stores bytes by content. Digests have the form `sha256:<64 hex>`. `maef get` downloads
  one by digest. Experiment reports are stored this way as `json` and `md` (`experiments/report.py`).
- **Drafts.** `drafts.py` edits an agent on a git branch `maef/draft/<agent>/<id>` in a worktree. Publish makes a
  commit on that branch. It never merges or pushes.
- **Ledger.** SQLite by default, with a Postgres dialect. Each run stores `definition_digest`, `profile_digest` and
  `manifest_digest` (`models.py`, `RunRecord`).
- **Experiments.** `experiments/spec.py` has fixed factors and an identical-arm refusal. `stats.py` gives verdicts
  (`better`, `worse`, `within_noise`, and so on). There is no equivalence test. `maef experiment plan` exists, and
  lists the runs a spec expands to. There is no top-level `maef plan`, `maef apply`, `maef lock` or `maef state`.
- **Not present.** No OCI or ORAS code, no registry client, no lock file, no aliases, no signatures, no provenance,
  no plugin support. The word "OCI" in `sandbox.py` refers to the container runtime CLI (podman or docker), not to
  OCI artifacts. The `maef.toml` file is only a project marker (`project.py`).

## Design

### 1. Components and identity

**Component kinds:**

- `skill`: a directory, as the Agent Skills spec defines it (https://agentskills.io/specification). It holds
  `SKILL.md` with `name` and `description` frontmatter, and optional `scripts/`, `references/` and `assets/`. The spec
  requires `name` to match the directory name, to use lowercase letters, digits and single hyphens, and to be at most
  64 characters.
- `prompt`: agent instructions as text (today's `SYSTEM.md`).
- `plugin`: the Claude Code plugin format. The manifest is `.claude-plugin/plugin.json`. Components are
  skills, commands, agents, hooks, `.mcp.json`, and also `lspServers`, `monitors` and `bin/`. The manifest's `version` is a string that
  is not checked against semver. The docs say that setting it keeps users on that version, so it is an install pin,
  not proof of content.
- `mcp-server`: MAEF's existing MCP server manifest (`mcp-servers/<id>.yaml`).
- `model-profile`: MAEF's existing model endpoint profile.
- `sandbox-profile`: MAEF's existing sandbox profile.

An **agent** is a composition: `agent.yaml` plus references to components. Its variants stay inside `agent.yaml`. They
are not separate artifacts (open question 4).

**Identity:**

- A human reference is `<kind>/<name>@<semver>`, for example `skill/tdd@1.2.0`.
- The content digest **is** the identity. Its form is `sha256:<hex>`, the same form `artifacts.py` already uses.
  - For **directory kinds**, the digest is sha256 over the sorted lines `<path>\0<size>\0<sha256(file)>\n`, with
    `/` separators. Mtimes, modes and owners are left out. The name for this is "maef tree digest v1".
  - For **YAML kinds**, the digest is sha256 of the canonical JSON of the parsed and validated model, using the same
    `canonical_json` as `manifest.py`.
  - This differs from today's `definition_digest`, which hashes raw bytes and has no prefix. Agents that exist today
    would get a new identity when migrated. The migration must say so (see A.1).
- A semver label is a convenience. It never proves content.
- Two different digests must never carry the same `name@version`. `maef lock` and `maef apply` refuse this case.

### 2. Three layers

Like Terraform's configuration, lock file and state.

- **Declared.** `agent.yaml` references components by local path (for development) or by registry reference with a
  constraint:
  - `skill/tdd@^1.2`
  - `skill/tdd@~1.2.3`
  - `skill/tdd@1.2.3` (exact)
- **Resolved.** `maef.lock`, committed. Every reference resolves to an exact version, digest and source.
  - Terraform locks only providers. Modules float unless pinned exactly. The lock file does not record module
    versions (verified 2026-12-13). MAEF locks everything, including local paths, by digest.
  - `maef lock` re-resolves only what is missing or changed.
  - `maef lock --upgrade` takes the newest version within the constraints, as `terraform init -upgrade` does.
- **Actual.** The registry contents (artifacts, version tags, alias tags, referrers) and MAEF's run ledger, which
  records which digests each run used.
  - "Refresh" reads registry tags and alias pointers.
  - `.maef/state.json` is local. It records what this project published: reference, then digest, then manifest digest.
    It is never the source of truth for content.

### 3. Plan and apply

- `maef plan` compares three things:
  - declared against the lock (resolution changes);
  - local content digests against the registry (new versions to publish; a version label reused with different
    content is an error);
  - requested alias moves.
  
  It prints a Terraform-style diff.
- `--detailed-exitcode`: 0 for no changes, 2 for changes, 1 for an error. Terraform uses the same codes (verified
  2026-12-13).
- `-out plan.json` saves a plan. `maef apply plan.json` treats it as approval. A saved plan can hold the full
  definitions, so it must be treated as sensitive, as Terraform's documentation warns.
- `maef apply` does three things, each one idempotent:
  - pushes content-addressed artifacts (an existing digest is skipped);
  - creates version tags, which are immutable: it refuses to retag a version to a different digest;
  - moves aliases, and only with evidence (section 5).
- There is no rollback of a partial apply, as in Terraform. Re-running apply converges, because each step is idempotent.
- **Invariant:** after `apply`, `plan` prints no changes and exits 0. A test enforces this in A.3.
- **Implemented in A.3 (maef#478):** `maef plan`, `maef apply` and `maef state` (apps/api/maef_api/plan.py); the
  state is the ledger's `artifact_state` table. A component change is a new agent build, so the agent version must
  be bumped too - the agent artifact digest covers its lock fragment.

### 4. OCI layout

Based on OCI image-spec 1.1 artifacts and distribution-spec 1.1 referrers.

- **One manifest per component version:**
  - `artifactType: application/vnd.maef.<kind>.v1`. Kinds: `skill`, `prompt`, `plugin`, `mcp-server`, `model-profile`,
    `sandbox-profile`, `agent`. The OCI guidelines require `artifactType` when the config is the empty descriptor, and
    say it must follow RFC 6838 naming.
  - `config`: the empty descriptor, `application/vnd.oci.empty.v1+json`, digest
    `sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a`, size 2 (verified 2026-12-13).
  - `layers`: for directory kinds, one deterministic tar+gzip (sorted entries, mtime 0, uid and gid 0, no xattrs),
    media type `application/vnd.maef.tree.v1.tar+gzip`. For single-file kinds, the file as one blob, with media type
    `text/markdown` or `application/yaml`.
  - `annotations`: `org.opencontainers.image.version`, `.title`, `.source`, `.revision` and `.created`, plus
    `dev.maef.kind` and `dev.maef.digest`. The `dev.maef.digest` value is the tree digest, so a pull can verify it. The
    `org.opencontainers.image` prefix is reserved for OCI keys, so MAEF keys do not use it.
- **The agent artifact:** `artifactType application/vnd.maef.agent.v1`. Its layers are the canonical `agent.yaml` and a
  lock fragment. The fragment lists each component's reference, digest and manifest digest. Pulling an agent pulls its
  components by digest.
- **Referrers.** The `subject` field points at the agent manifest. The OCI spec describes `subject` as an optional weak
  link, which the referrers API lists (verified 2026-12-13).
  - Experiment reports: `application/vnd.maef.experiment-report.v1+json`.
  - Alias-move records: section 5.
  - Cosign signatures. Cosign stores signatures as OCI 1.1 referrers (verified 2026-12-13).
  - SLSA provenance: an in-toto Statement v1 whose `predicateType` is `https://slsa.dev/provenance/v1` (verified
    2026-12-13 against the v1.2 spec).
- **Offline and local.** An OCI image-layout directory (`.maef/oci/`) works without a registry. The dev and test
  registry is Zot.
- **Tooling.** The ORAS CLI has `oras push --artifact-type` and `oras attach`, which exists (verified 2026-12-13). ORAS
  also has `oras discover`, which the sidebar lists. Its page had no content in the check, so whether it is preview is
  **unconfirmed**. The other choice is `oras-py` 0.2.44, released 2026-11-18, with one maintainer. Its referrers
  support is **unconfirmed**. Decide in A.4.
  - **Decided in A.4:** a stdlib client (`apps/api/maef_api/oci.py`). `oras` stays the external check in the registry
    test. Zot serves the referrers API (checked in A.4, `oras discover` and the client both list an attached artifact).
- **Referrers API and fallback.** The API is `GET /v2/<name>/referrers/<digest>`, with an optional `artifactType`
  filter. It returns an image index (verified 2026-12-13). If it returns 404, clients read the fallback tag
  `sha256-<hex>`, which holds an index with the same content.
  - Zot's support for the referrers API is **unconfirmed**. The check of Zot's docs did not cover it. A.4 must verify
    it, and use the fallback tag if the API is missing.
- **Caveat: tag immutability is not in the OCI spec.** It is registry policy. Zot does it with `accessControl`
  policies: setting the default policy to `read` and `create` allows one push and rejects later updates. Policies
  apply only to client requests, not to sync or retention, and deleting by digest bypasses the tag condition unless
  `delete` is removed (verified 2026-12-13). MAEF enforces immutability on its own side too, and recommends the
  registry policy.

### 5. Aliases with evidence

- An alias such as `@champion` or `@candidate` is a mutable pointer to a version. It is stored as a registry tag,
  `alias.<name>`.
- Moving `@champion` requires an experiment record in which the new digest wins beyond noise (the paired verdict in
  `stats.py`) and passes the regression gate (6.3 in PLAN_OF_ACTION.md).
- Each move writes an alias-move record, `application/vnd.maef.alias-move.v1+json`:
  `{alias, from_digest, to_digest, experiment_id, report_digest, verdict, actor, at}`.
  It is attached as a referrer to the new target, and also stored in the ledger.
- History is the chain of these records. Nothing is overwritten.
- `@candidate` may move freely. `@champion` needs evidence.
- **Implemented in A.6 (maef#480):** `maef alias set|show|history`, the `alias.<name>` tags, report and move
  records as referrers, and the ledger's `alias_moves` table. The evidence check uses the report's paired
  verdicts (`stats.py`); `--arm` ties a report arm to the digest, since arms are names, not digests. A forced
  move needs `--force --reason`, and both are recorded. The regression gate of 6.3 is not built yet.

### 6. One source of truth: the OCI registry

- **Why the registry.** Content addressing matches MAEF's digests. It works offline (image layout) and with any OCI
  1.1 registry. Signatures and provenance attach natively. Containers already use it.
- **The MLflow prompt registry is a mirror, not the source.** The reasons:
  - its versions are integers, not digests;
  - it interprets template text with `{{ }}` and Jinja, so skill bodies would need escaping;
  - the MLflow server is often off;
  - its Skill Registry is experimental.
  
  A mirror records the OCI digest as a tag on each MLflow prompt version. MLflow's alias history page could not be read
  in this check, so how aliases map there is **unconfirmed**.

### 7. Effect on existing tasks

- **maef#440 (2.9 plugins).** A plugin becomes a component kind in the Claude Code plugin format, pinned by digest.
  "Plugins as a factor" means swapping plugin digests between arms. The PLAN_OF_ACTION row for 2.9 says it waits on A.1,
  which matches.
- **maef#466 (6.1 promote).** Becomes `maef alias set champion <agent>@<version> --evidence <experiment>`. It is an
  apply step that writes an alias-move record.
- **maef#470 (6.2 specialist bundle).** A bundle is an OCI image-layout directory, or a registry reference, holding the
  agent, its components and its referrers. Another install pulls it by digest.
- **maef#458 (T.3 MLflow).** Runs get tags for the agent digest, each component digest, and the alias at run time. See
  docs/TRACKING.md, which already maps run params to digests.
- **A.1 to A.9** (PLAN_OF_ACTION.md, Stream A):
  - A.1: kinds and tree digest.
  - A.2: `maef.lock`.
  - A.3: plan, apply and state, with the invariant test.
  - A.4: ORAS and Zot, plus a referrers check.
  - A.5: cosign and SLSA.
  - A.6: aliases with evidence.
  - A.7: container runtime layer (podman, docker and nerdctl).
  - A.8: MLflow mirror.
  - A.9: enterprise agent catalogue.

## Diagrams

Component, agent, lock, registry and ledger:

```text
 components                     agent                       lock (committed)
 skill/  prompt/  plugin/  ->   agent.yaml refs      ->      maef.lock: every ref
 mcp-server/  model-profile/    skill/tdd@^1.2               -> version, digest, source
 sandbox-profile/               (path or registry ref)                 |
                                                                       v
 registry (or .maef/oci layout)
   component manifests: artifactType application/vnd.maef.<kind>.v1
   agent manifest  --subject-->  referrers:
                                   experiment-report, alias-move, cosign signature, SLSA provenance
                                                                       |
                                                                       v
 run ledger: each run stores the definition, profile and manifest digests it used
```

Lifecycle, from declare to state:

```text
 declare          lock             plan                        apply                      state
 agent.yaml  ->  maef lock  ->  maef plan  ----------->  maef apply plan.json  ->  .maef/state.json
 (references)    (exact pins)   (lock vs local,           (push new digests,         (what this project
                                 local vs registry,         tag versions,              published; not
                                 alias moves)               move aliases with          the source of
                                      |                     evidence)                  truth)
                                      v
                      exit 0: no changes;  2: changes;  1: error
```

## Open questions

Each has a recommendation. The owner decides before A.1 starts.

1. **Registry for the team.** Zot (recommended: small, OCI 1.1 native) or Harbor or a cloud registry. Zot's referrers
   support is unconfirmed, so A.4 must check it first.
2. **Version constraint syntax.** Exact, `^` and `~` only (recommended), or full npm-style ranges.
3. **Local path references in a committed agent.** Allowed, with the lock pinning the digest (recommended), or registry
   references only.
4. **Should variants become their own artifacts?** Recommended no. They stay in `agent.yaml`, and each variant gets its
   own digest, as today.
5. **Is a signature required to move `@champion`?** Recommended: required on a shared registry, optional for a local
   layout.
6. **ORAS CLI, oras-py, or a minimal stdlib registry client?** Recommended: decide in A.4 after checking oras-py's
   referrers support. A stdlib client for push, pull and referrers is small, as `otel.py` is for OTLP.
7. **Migrate today's digests?** Agents that exist now get a new identity when their definitions become components
   (section 1). Recommended: record a one-time mapping from the old `definition_digest` to the new identity in the
   first lock, so run history stays readable.

## Sources

Checked on 2026-12-13 with WebFetch. The result is what the page said, not a full read of it.

- Terraform dependency lock: https://developer.hashicorp.com/terraform/language/files/dependency-lock. Checked:
  provider-only locking; `-upgrade` updates the lock.
- Terraform state: https://developer.hashicorp.com/terraform/language/state. Checked: what state is. The page does not
  say it is the source of truth for configuration, so this document does not claim that.
- Terraform plan: https://developer.hashicorp.com/terraform/cli/commands/plan. Checked: exit codes 0, 1, 2 with
  `-detailed-exitcode`; `-out` followed by apply.
- Terraform apply: https://developer.hashicorp.com/terraform/cli/commands/apply. **Not checked in this pass.**
- Terraform module registry protocol:
  https://developer.hashicorp.com/terraform/internals/module-registry-protocol. **Not checked in this pass.**
- OCI image spec, artifact guidelines: https://github.com/opencontainers/image-spec/blob/main/manifest.md
  (#guidelines-for-artifact-usage). Checked: `artifactType`, the empty config descriptor digest, `subject` as a weak
  link.
- OCI annotations: https://github.com/opencontainers/image-spec/blob/main/annotations.md. **Not checked in this pass.**
- OCI distribution spec: https://github.com/opencontainers/distribution-spec/blob/main/spec.md. Checked: referrers
  endpoint and response type; the `sha256-<hex>` fallback tag.
- ORAS `oras attach`: https://oras.land/docs/commands/oras_attach. Checked: the command exists; its flags.
- ORAS `oras push`: https://oras.land/docs/commands/oras_push. **Not checked in this pass.**
- ORAS `oras discover`: https://oras.land/docs/commands/oras_discover. The page had no content in the check. **Preview
  status unconfirmed.**
- oras-py: https://pypi.org/project/oras/. Checked: version 0.2.44, released 2026-11-18, one maintainer.
  **Referrers support unconfirmed.**
- Zot immutable tags: https://zotregistry.dev/v2.1.24/articles/immutable-tags/. Checked: policy-based immutability.
  **Referrers support unconfirmed**; the page does not mention it.
- cosign with containers: https://docs.sigstore.dev/cosign/signing/signing_with_containers/. Checked: signatures are
  OCI 1.1 referrers.
- SLSA build provenance: https://slsa.dev/spec/v1.2/build-provenance. Checked: `predicateType`
  `https://slsa.dev/provenance/v1`; in-toto Statement v1.
- Agent Skills specification: https://agentskills.io/specification. Checked: `SKILL.md` frontmatter, required fields,
  optional directories.
- Claude Code plugin manifest reference: https://code.claude.com/docs/en/plugins-reference. Checked: manifest location,
  components, the `version` field.
- Claude Code plugin marketplaces: https://code.claude.com/docs/en/plugin-marketplaces. **Not checked in this pass.**
- MLflow model registry alias history: **unconfirmed**. The page could not be read.

## Not checked or unconfirmed (summary)

- Zot referrers API support: unconfirmed.
- oras-py referrers support: unconfirmed.
- `oras discover` preview status: unconfirmed.
- MLflow model-registry alias history: unconfirmed (page could not be read).
- Pages marked "not checked in this pass" above.
