# Components

A component is a reusable piece of agent setup - a skill, a prompt, a plugin, an MCP server definition, a model
profile or a sandbox profile - kept in its own folder with a name and a version. An agent references components
instead of copying files, and a component's identity is the sha256 of its content: `name@version` is only a label,
the digest is the truth. This page covers the format, the digests, how an agent references them, what a run
records, the lock file, and how to push and pull them to a registry.

A component is a versioned, content-addressed piece an agent is composed of. Code: `apps/api/maef_api/components.py`.

## Format

A component is a folder with `component.yaml` and its files:

```yaml
kind: skill          # skill | prompt | plugin | mcp-server | model-profile | sandbox-profile
name: tdd            # lowercase letters, digits, single hyphens, at most 64 characters
version: 1.2.0       # semantic version
description: Test-first work.
```

| Kind | Files | Checked |
| --- | --- | --- |
| `skill` | `SKILL.md` and optional `scripts/`, `references/`, `assets/` | agentskills.io: `SKILL.md` frontmatter has `name` and `description`; `name` equals the directory name and the component name |
| `prompt` | `prompt.md` | present, UTF-8 |
| `plugin` | a Claude Code plugin directory | `.claude-plugin/plugin.json` is present, is JSON, and has a `name` |
| `mcp-server` | `mcp-server.yaml` | validates as an MCP server manifest; its `id` equals the name and its `version` equals the component version |
| `model-profile` | `model-profile.yaml` | validates as a model endpoint profile; its `id` equals the name |
| `sandbox-profile` | `sandbox-profile.yaml` | validates as a sandbox profile; its `id` equals the name |

JSON Schemas: `schemas/component-<kind>.schema.json` (the `component.yaml` of each kind) and
`schemas/skill-frontmatter.schema.json`. `maef schema export` writes them, `maef schema export --check` and a test fail
on drift.

Symlinks inside a component are refused. A file larger than 5 MiB, more than 50 MiB in all, or more than 2000 files is
refused. A `.git` directory is skipped.

## Digests

The digest is the identity: `sha256:<hex>`. A version label never proves content.

- **Directory kinds** (skill, prompt, plugin): "maef tree digest v1". sha256 over the lines
  `<path>\0<size>\0<sha256 hex of the file>\n`, sorted by the UTF-8 bytes of the path, `/` as separator, every file in
  the folder (`component.yaml` included). Mtimes, modes, owners and the order of creation are not inputs.
- **Line endings.** A file is text when it is valid UTF-8 and has no NUL byte. For text, each `\r\n` is replaced by `\n`
  before the size and the content hash are taken; a lone `\r` is kept. Binary files are hashed as they are. So a
  checkout with CRLF line endings has the same digest as one with LF.
- **YAML kinds** (mcp-server, model-profile, sandbox-profile): sha256 of `canonical_json` (`manifest.py`) of the parsed
  and validated model. Comments, key order and formatting do not matter.

`maef component digest <path>` prints the digest. `maef component lint <path> [--root DIR]` validates the folder and
checks that no other component in the project has the same kind, name and version with a different digest. Both exit 0
when fine and 1 when there are problems. `maef lint` also checks every component under the search path and every
agent's `components:` references.

A version is immutable: two components with the same kind, name and version but a different digest are refused, when
linted and when an agent resolves.

## Search path

Relative to the project root, a component is any folder that holds a `component.yaml` in:

- `components/`, at any depth up to 3 (for example `components/skills/tdd/`);
- directly under `skills/`, `prompts/`, `plugins/`, `mcp-servers/`, `model-profiles/` or `sandbox-profiles/`.

Skills must sit in a folder named like the skill, so one folder holds one version at a time until the registry exists.

## Referencing components

`agent.yaml` has an optional list `components`. It is omitted at its default, so every existing definition, spec and
manifest digest is unchanged.

```yaml
components:
  - skill/tdd@1.2.0            # exact
  - skill/tdd@^1.2.0           # >=1.2.0 and <2.0.0 (^0.2.3: <0.3.0; ^0.0.3: exactly 0.0.3)
  - prompt/terse@~1.0.0        # >=1.0.0 and <1.1.0
  - plugin/lint-kit@sha256:...  # by digest
  - components/skills/tdd      # a path to a component folder, relative to the project root
```

Only exact, `^` and `~` constraints exist. A path may not contain `..`, may not go through a symlink, and an absolute
path must be inside the project. The newest local version that satisfies the constraint is used.

## The effective definition

When an agent is resolved (`Definitions.resolve`), the components are applied to the agent first, then the variant, then
any inline overlay, so a variant can still edit the result:

- skill: its `SKILL.md` is appended to `skills`, at `components/skill/<name>/SKILL.md`; its other files are pinned
  beside it and readable with `read_agent_file`;
- prompt: replaces `instructions` (`components/prompt/<name>/prompt.md`); at most one;
- plugin: its skills are appended to `skills` and its MCP servers to `mcp_servers`, in the order the agent declares
  its components (never sorted); its prompt fragments are appended to the system prompt after the instructions and
  skills, under a heading that names the plugin, and its hooks are recorded in `contributes` (only the Claude Code
  harness would run them). It references project MCP servers only - it never brings an unpinned image;
- mcp-server: `<id>@<version>` is appended to `mcp_servers` and the manifest is pinned like one from `mcp-servers/`;
- model-profile and sandbox-profile: set `runtime.model_profile` and `runtime.sandbox_profile`; at most one of each.

The component files are part of `files`, so `definition_digest` covers them. The worker re-derives the effective agent
from `agent.yaml`, the pinned component records, the variant and the overlay (`definitions.derive_agent`).

An agent with `components` can be pinned to a git `revision`. The definition, its component folders and `maef.lock`
are all read from that commit's object store (never the working tree), and each reference resolves to exactly the
digest the lock holds there. A commit without a current `maef.lock` entry, or one that does not hold a locked
digest, is refused (`ResolveError`, `PinRefused`): the same revision always gives the same definition digest. A
registry reference in `agent.yaml` is resolved by the lock file (A.2); until then, `maef pull` fetches a
component or agent by tag or digest into the project.

## Publishing to a registry

A component or agent is stored as an OCI artifact in any OCI distribution-spec 1.1 registry: Zot locally; Harbor,
Artifactory, ECR, GHCR, ACR or GAR in companies.

```console
maef push skills/tdd 127.0.0.1:5000/maef/skills/tdd:1.0.0
maef pull 127.0.0.1:5000/maef/skills/tdd:1.0.0              # into components/skill/tdd/
maef push agents/research-analyst ghcr.io/acme/agents/research-analyst:0.1.0
maef pull ghcr.io/acme/agents/research-analyst:0.1.0        # the agent and its components
```

- `push` takes a component folder, an agent folder or an `agent.yaml`, and a `<registry>/<repository>:<version>`
  target (the registry host is explicit; there is no Docker Hub default). It prints the content digest and the
  manifest digest. A version tag is immutable: pushing different content to it is refused, and pushing the same
  content again changes nothing.
- `pull` verifies every layer and the artifact's own digest before writing anything, and keeps the verified blobs in
  a content-addressed cache (`$MAEF_CACHE_DIR`, else `~/.cache/maef/oci`). A mismatch is refused and nothing is
  written. `--dest DIR` chooses an exact folder; `--root DIR` sets the project for the default destination.
- An agent's artifact holds `agent.yaml` and a lock fragment that names each component's reference, digest and
  manifest digest. Pulling the agent pulls its components too, from `<repo>/<kind>/<name>:<version>`.
- `--plain-http` is for a registry without TLS; localhost is http by default.

Auth reuses the docker/podman config: `$REGISTRY_AUTH_FILE`, `~/.docker/config.json` or
`~/.config/containers/auth.json`. `docker login ghcr.io` (or `podman login`) is enough. Credential helpers are
refused, and a secret is never written to a manifest or a lock fragment. The media types and annotations are in
[CONTRACTS.md](../packages/contracts/CONTRACTS.md).

`make test-registry` runs the whole path (push, pull, resolve, run on the fake model) against a throwaway Zot, and
checks with the plain `oras` CLI, when it is installed, that what MAEF pushed is an ordinary OCI artifact.

### Aliases

An alias is a movable tag `alias.<name>` in the artifact's repository, pointing at one version:
`@champion`, `@candidate`, or any name you define.

```console
maef alias set research-analyst candidate --to ghcr.io/acme/agents/research-analyst:0.3.0 --evidence exp-124
maef alias set research-analyst champion --to ghcr.io/acme/agents/research-analyst:0.2.0 --evidence exp-123 --arm b
maef alias show research-analyst champion --repo ghcr.io/acme/agents/research-analyst
maef alias history research-analyst champion
```

- `@candidate` moves freely. Every other alias moves only with evidence: the experiment's stored report must
  show an arm better than the baseline beyond noise (`--arm` picks the arm) and no arm worse. `--force --reason`
  overrides, and the reason is recorded.
- Each move attaches the experiment report and an alias-move record to the new target as OCI referrers
  (`oras discover <ref>` lists them), moves the alias tag, and records the move in the ledger (`alias_moves`),
  which `maef alias history` reads.
- `--to` is the artifact reference (`REGISTRY/REPO:TAG` or `@sha256:...`, or a bare digest with `--repo`).

### Plan, apply and state

`maef plan` compares what the project declares now with what was published, and shows the diff:

```console
maef plan --repo 127.0.0.1:5000/maef --detailed-exitcode
+ create component/skill/tdd - -> 1.0.0 sha256:848d...
+ create agent/research-analyst - -> 0.1.0 sha256:5caa...  (affected by component/skill/tdd)
Plan: 2 to change. Apply it with: maef apply maef.plan.json
```

- Each address is `component/<kind>/<name>` or `agent/<id>`, marked `+ create`, `~ update`, `- remove` or
  `= unchanged`. An agent whose components changed lists them, so a skill edit shows which agents it affects.
- `--repo REGISTRY/REPO` also reads the registry: a version that already exists there with different content is a
  `! conflict` (exit 1) - a version is immutable, so bump it.
- `--detailed-exitcode` follows Terraform: 0 no changes, 2 changes, 1 error.
- `maef plan -out p.plan` saves the plan; `maef apply p.plan` applies exactly it (the default file is
  `maef.plan.json`): it pushes the new versions, refreshes `maef.lock`, and records the state. If the registry
  changed since planning, apply refuses the plan as stale. After an apply, `maef plan` reports no changes.
- `maef state list` shows every published artifact; `maef state show <address>` adds its registry reference, the
  aliases pointing at it, and the experiments and recent runs that used it.
- The state lives in the project's ledger (`artifact_state`), next to the run history, not in a separate file.
  Without `--repo`, apply only records the state and refreshes the lock.

### Releasing an agent

A release records that one experiment arm's definition became the agent's released revision.

```console
maef agent promote <experiment> <arm>      # writes a draft branch, for a human to merge
maef draft review <id>                     # the diff, the permissions, the lint findings
# merge the draft branch
maef agent tag research-analyst            # agent/research-analyst/v1 at the merged commit
maef agent info research-analyst           # released versions, digests and evidence
```

- `promote` bakes the arm's effective definition (variant and overlay applied) into `agent.yaml` on a draft
  branch, and writes `agents/<name>/RELEASES/vN.md` with the evidence link and the headline comparison. A
  `within noise` or worse arm is refused unless `--force --reason`, and the promotion is audited in the ledger.
- The notes record the released definition digest; `tag` refuses a commit whose definition differs from it, and
  creates `agent/<name>/vN`.
- An agent with `components:` is released like any other. The draft keeps the `components:` list (the variant and
  overlay are baked into the declaration, not the skills a component adds) and carries a fresh `maef.lock`, and the
  notes list each locked component as `- component: <ref> <kind>/<name> <version> sha256:<digest>`. `tag` checks
  those lines against the commit, so a release pins its components by digest: resolving the tag later gives the
  same definition even after the working-tree component changes, and `maef agent bundle` and `maef agent gate`
  work on it.
- The arm's own digest (which includes the variant name) is the evidence link, not the tag check: the released
  revision is the baked base definition.
- For a registry, the same promotion also moves the alias: `maef alias set champion <ref> --evidence <experiment>`
  (above). The git tag and the alias are two views of the same release.

### Regression gate

A new release over an existing one must show it is not worse than the release it replaces. `maef agent gate`
tests that, and `promote` requires it.

```console
maef agent gate research-analyst --candidate my-branch            # plans, estimates, asks, runs, prints the table
maef agent gate research-analyst --candidate 3f2a9c1 --size smoke --yes --json    # for CI
maef agent gate research-analyst --experiment gate-research-analyst-3f2a9c1-a41d0e2   # evaluate a finished one
maef agent promote <experiment> <arm> --gate-experiment <gate experiment>
```

The rule, in plain words: for each gated metric MAEF takes the paired difference candidate minus released on the
same task instances (repeats averaged), oriented so a positive number is better (a lower-is-better metric such as
cost is negated). It builds a confidence interval with the same paired bootstrap as the experiment report. The
candidate **passes** a metric when the interval's lower bound is above minus the margin: it may be a little worse,
but not by more than the margin. Each interval is 95%. There is no Holm correction here, unlike the experiment
report: the gate passes only when every metric passes, so testing each at 5% already keeps the chance of passing a
regression under 5%, and a correction would only refuse good candidates more often. The experiment has two
arms, `released` and `candidate` (the same agent pinned to two git revisions with `revision:`), and always runs on
the `validation` split, never `test`.

| Metric | Default margin |
| --- | --- |
| `hidden_pass_rate` | 0.05, absolute |
| `cost_usd`, `tokens_total` | 10% of the released arm's mean, relative |

Any other metric is not gated unless you ask: `--metric NAME` adds one (10% relative unless you set it), and
`--margin METRIC=VALUE` overrides a margin (`--margin hidden_pass_rate=0.02`, `--margin cost_usd=15%`; a trailing
`%` means relative to the released mean). `--released` takes a git revision or `vN` (default: the newest release
tag); `--task` names the task family (default: the one the release was tested on); `--size` is `smoke`, `standard`
(default) or `thorough`, as in `maef experiment new`.

Exit codes: **0** pass, **1** fail (the report names each failing metric and how far its lower bound is below the
margin), **2** no verdict. A metric with fewer than two comparable instances is "no data": the gate never passes
silently, and tells you to raise the seeds or repeats (a bigger `--size`). Exit 2 also covers a usage error, an
unfinished experiment, and a gate that was not run (declined, or no terminal and no `--yes`). If one metric fails and
another has no data, the exit code is 1.

`promote` over an existing release (any `RELEASES/vN.md` or `agent/<name>/vN` tag) needs one of:
- `--gate-experiment ID`: a finished gate experiment, evaluated now with the default margins. It must pass, and it
  must have tested the definition being promoted (commit the arm's definition and gate that revision), or the
  promotion is refused;
- no flag: the gate runs now (the arm at `HEAD` against the newest release; `--gate-size`, `--task`, and `--yes` to
  skip the question); a failure refuses the promotion before anything is drafted;
- `--skip-gate`: allowed, with a warning, and recorded as `- gate: skipped (--skip-gate)` in the release notes and in
  the audit log.

The notes record `- gate: passed (...)` with the gate experiment. A first release has nothing to compare with and
is not gated (`- gate: none (first release)`). `--force` does not skip the gate.

GitHub Actions: run the gate on every pull request against a MAEF server; the token comes from a secret.

```yaml
name: agent-gate
on: pull_request
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: {fetch-depth: 0}          # the released and candidate revisions must be in the clone
      - uses: astral-sh/setup-uv@v5
      - name: Regression gate
        env:
          MAEF_API_URL: ${{ vars.MAEF_API_URL }}
          MAEF_API_TOKEN: ${{ secrets.MAEF_API_TOKEN }}
        run: uvx --from maef-control-plane maef agent gate research-analyst --candidate "$GITHUB_SHA" --size standard --yes --json | tee gate.json
      - uses: actions/upload-artifact@v4
        if: always()
        with: {name: gate, path: gate.json}
```

The job fails on exit 1 (regression) and on exit 2 (no verdict). The server needs a worker and a model profile, and
the runs cost money: the plan and the estimate are printed (on stderr with `--json`) before anything starts.

## Share an agent: bundles

A bundle packages one released agent so it runs on another install, with no registry in between (6.2, maef#470). It is an OCI image layout: a folder holding `oci-layout`, `index.json` and `blobs/sha256/<hex>`, or a `.tar` of that folder. Every blob is named by its sha256 and listed in `index.json`.

```bash
maef agent bundle research-analyst@v1 -o research-analyst.tar   # or -o a-new-folder/
maef agent install research-analyst.tar --dir ../other-project  # --force replaces files that differ
```

`bundle` reads the release tag `agent/<name>/vN` (see `maef agent promote` and `maef agent tag`), so the bundle holds the definition exactly as it was released; it refuses when the definition at the tag no longer hashes to the digest in the release notes. It packs:

- the agent folder at the release revision (`agent.yaml`, instructions, skills, the release notes);
- each component the agent uses, with its project path, version and digest;
- the MCP server manifests and the sandbox profile (the sandbox image stays a reference, it is not packed);
- `requirements.json`: the model capabilities the agent needs (tool calling, input modalities, streaming) and the id of the model profile it names, never an endpoint, credential reference or key;
- the release evidence as an OCI referrer of the bundle manifest: the experiment, arm and verdict, the report digest (when this project's ledger holds the report), the release revision and the definition digest.

It never packs model profiles, images, run data or anything that looks like a secret: a file named `.env`, `*.key`, `*.pem`, `id_rsa` and the like, or content with a private key block or a provider token, stops the bundle with the file's name.

`install` verifies before it writes: every blob must hash to its name, and the chain `index.json` -> manifest -> layers must match in digests and sizes (a mismatch is refused as `checksum mismatch: blob sha256:...`). Tar members and layout paths must be plain relative paths: absolute paths, `..`, symlinks and hardlinks are refused. It then writes the agent and components into the project, refusing to overwrite a file whose content differs unless `--force` (identical files are left alone), updates `maef.lock` for an agent that uses components, and prints which model capability you must provide, for example `needs a model profile named local-default with tool calling`. The project needs that model profile; commit the installed files, then `maef run <name> "..."` records the same definition digest as the release.

## The run manifest

`conditions.agent.components` lists every component the agent uses, and is omitted when the agent lists none:

```json
{"kind": "skill", "name": "tdd", "version": "1.2.0", "digest": "sha256:...", "source": "skill/tdd@^1.2.0", "path": "skills/tdd"}
```

`source` is the reference as written, `path` the project-relative folder (omitted for a component outside the project).

## Migration: existing agents

Agents without `components:` (the ones with skills as plain files in their folder, `tdd-engineer`, `research-analyst`,
`python-smoke`) work unchanged, and their `definition_digest` is byte for byte what it was; a test pins the current values.
They are implicit local components of themselves: they have no component identity yet.

The component identity (`sha256:` tree or model digest) is separate from `definition_digest` (bare hex over raw bytes). The
one-time mapping from an old `definition_digest` to the new identity is recorded by the lock file (below).

## Lock file

`maef lock` writes `maef.lock` at the project root: every component reference of every agent that declares `components`
(and of each valid variant), resolved to an exact version and digest. Like `.terraform.lock.hcl` and `uv.lock`, commit it.
The format is in `packages/contracts/CONTRACTS.md`; code in `apps/api/maef_api/lockfile.py`.

```
maef lock                      # resolve what is missing or changed; print what moved
maef lock --upgrade            # move every reference to the newest local version within its constraint
maef lock --upgrade skill/tdd@^1.0.0   # move only the named references
maef lock --check              # exit 1 if the lock is stale or missing (for CI); writes nothing
```

- It is JSON with sorted keys and a `"version": 1`, so it is deterministic: locking twice gives the same bytes, and a
  change is a small diff. No network is used, and every path stays inside the project.
- An entry that is current is kept as it is: a reference keeps its locked version even when a newer local version satisfies `^`.
  Only `--upgrade` moves it, and it prints `old -> new` version and digest.
- Each entry records the declaration hash (to see that `agent.yaml` changed), the sandbox profile with its image digest, and
  the `definition_digest` at the first lock. That is the one-time mapping from the old identity to the component identities
  (Q7); later locks keep it.
- Aliases (`skill/tdd@champion`) parse but cannot be resolved: "aliases arrive in A.6 (maef#480)".

**Enforcement.** When a run or an experiment starts for an agent that declares `components`, only the locked digests are
used. A missing lock, an agent or variant that is not in it, a changed declaration, or local content that no longer has the
locked digest is refused with 409 `lock_missing` or `lock_stale` and a message to run `maef lock`. Agents without `components`
are unaffected and need no lock. For development, `maef run --no-lock`, `maef experiment run --no-lock`, `no_lock` in the
request, or `MAEF_NO_LOCK=1` on the API skips the check; the run manifest then records `conditions.agent.unlocked: true`.
