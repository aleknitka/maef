# Plugins

Status: design (2.9, maef#440), reviewed by Claude Code on 2026-12-15 and **approved with changes**; this version
applies them. The component kind exists (A.1, maef#475): a `plugin` component is a Claude Code plugin folder,
validated and pinned by its tree digest. Code: `apps/api/maef_api/components.py`. Related:
[COMPONENTS.md](COMPONENTS.md), [AGENTS_AS_CODE.md](AGENTS_AS_CODE.md).

## What a plugin is

A **plugin** is a bundle of agent setup, versioned as one unit: a folder with a manifest and whatever it ships.

- A `plugin` component: `component.yaml` (`kind: plugin`, `name`, `version`, `description`) plus a Claude Code
  plugin directory - `.claude-plugin/plugin.json` and its contents.
- Its contributions, as far as MAEF can represent them today:
  - **skills** - `skills/<name>/SKILL.md` (and any file the skill carries);
  - **MCP servers** - references to project servers (`id@version`); `.mcp.json` is not applied (see Import);
  - **prompt fragments** - `prompts/*.md`, appended to the agent's instructions under a heading that names the
    plugin, in file-name order;
  - **hooks** - `hooks/hooks.json`. Only the **Claude Code harness** runs them. The MAEF loop and every other
    harness pin, record and report them as `hooks: not run` in the manifest - never silently.
  - commands, agents and `lspServers`/`monitors`/`bin/` - kept in the artifact and listed as **not applied** (the
    import command lists them; a run does not silently lose them).

### Hooks are code

A hook is an arbitrary shell command. It runs only inside the run's sandbox container, under that run's network and
permission policy - never in the worker or the control plane. A hook-bearing plugin whose harness has no sandbox is
**refused**, not warned about: there is nowhere safe to run it.

## Pinned by digest

A plugin is a component, so it is pinned like one: the identity is `sha256:<tree digest>` over every file in the
folder (line endings normalised for text, as in COMPONENTS.md), and `name@version` is only a label. A version is
immutable; two plugins with the same name and version but different content are refused. Plugins are published and
pulled as OCI artifacts (`maef push`, `maef pull`), and `maef.lock` pins the digest.

## How an agent references it

No new `plugins:` list - plugins are components, and one mechanism is better than two:

```yaml
components:
  - plugin/lint-kit@^1.2.0
  - plugin/guard@sha256:...      # exact content
```

A variant edits the list with `ListEdit` (`components: {remove: [plugin/guard@1.0.0]}`), which needs one addition:
`Variant.components` does not exist yet (A.1 variants edit `skills`, `tools`, `mcp_servers` but not `components`).

## In the MAEF loop

Resolution already loads every component and puts its files in `files` under `components/plugin/<name>/`. What is
missing is the merge: `apply_components` currently pins a plugin and adds nothing.

- Contributions follow the agent's **declared order** - the order of `components:` in `agent.yaml`, which is also
  the order `maef.lock` keeps (CONTRACTS.md, A.2). Never sorted: the same declaration must always render the same
  definition.
- A plugin's skills are appended to the agent's `skills` (by their virtual path), its MCP server references to
  `mcp_servers`, and its prompt fragments to the instructions.
- A model-profile or sandbox-profile in a plugin is **not** applied: a plugin is setup for the agent, not for the
  machine. It is recorded and linted as ignored.
- The run manifest's `conditions.agent.components[]` records each component's kind, name, version and digest; a
  plugin's contributions are listed in its `provides` string ("skills: a, b; mcp: fetch; prompt: x.md; hooks: yes").

## One plugin, one path per harness

A harness that loads plugins natively (Claude Code) gets the plugin folder itself, and the agent's definition
**without that plugin's merged contributions** - otherwise its skills and MCP servers would arrive twice. Every other
harness gets the merged result and no plugin folder. The manifest records which path was used (`plugin path:
native | merged` per plugin), so a run is never ambiguous about what it loaded.

## Experiment factor

`FACTORS` (`experiments/spec.py`) gets a `plugins` entry: the plugin references and their digests. A plugin ablation
changes `instructions` (prompt fragments), `skills` and `mcp_servers`, so the `fixed:` check compares the agent's own
`instructions`, `skills` and `mcp_servers` **separately from** the plugin contributions: "plugin on/off with
everything else fixed" lints clean, and attribution blames the plugin factor, not the skill factor.

## Conflicts and lint

`maef lint` refuses an agent whose plugins conflict:

- two plugins (or a plugin and a plain skill) provide the **same skill name** with different digests;
- two provide the **same MCP server id** at different versions;
- a plugin references an MCP server that is not in `mcp-servers/`;
- a hook-bearing plugin runs under a harness with no sandbox (refused, see above).

## External harnesses

- **Claude Code** is the native format: it gets the plugin folder untouched (`plugin.json`, hooks included), and
  the definition without that plugin's merged contributions.
- **Deep Agents** (and any harness that takes MAEF's effective definition) gets only the merged result - skills,
  MCP servers, prompt fragments - which is why the merge happens in MAEF, not in each harness.

## Importing a Claude Code plugin

`maef plugin import <path> [--name N] [--version V] [--map <server-name>=<id>@<version>] [--dry-run]` turns an
existing Claude Code plugin into a MAEF plugin component: it copies the folder to `plugins/<name>/` and writes
`component.yaml`.

- **Nothing is converted automatically.** `.mcp.json` entries are usually `npx …` / `uvx …` stdio commands, not
  pinned images, so import cannot produce a valid manifest from them. Each entry is listed as **not converted**,
  unless the user maps it to an existing project server: `--map fetch=fetch@0.3.0`.
- It prints every part it could not represent - hooks, commands, agents, LSP servers, monitors, unmapped MCP
  entries - one line each, with the reason. Nothing is dropped silently.
- A plugin never brings an unpinned image or command.

## Ablation

"Plugin as a factor" is swapping plugin digests between arms; a variant that removes a plugin gives the ablation
check: render both, and the only difference in the effective definition is that plugin's contributions. A test
compares the two manifests section by section (`conditions.agent`), not only the digest.

## Build plan

1. `Variant.components` (ListEdit), validated against the base agent's components.
2. `apply_components` merges plugin contributions in declared order; `provides` fills in.
3. The per-harness path (native vs merged) and its manifest field.
4. The `plugins` experiment factor and the split `fixed:` comparison.
5. Lint rules above.
6. `maef plugin import` (with `--map`, `--dry-run`).
7. Tests:
   - merge and conflict refusal;
   - a plugin ablation with `fixed: [instructions, skills, mcp_servers]` passes lint;
   - the Claude Code harness gets no duplicated skills;
   - a hook plugin with no sandbox is refused;
   - import with unsupported parts and a `--map`;
   - a registry round trip of a plugin.

## Decisions

1. **MCP servers inside a plugin:** a plugin only references project servers (`id@version`); import lists
   `.mcp.json` entries as not converted unless `--map` maps them. A plugin never brings an unpinned image.
2. **Prompt fragments:** appended, never replacing instructions, in file-name order.
3. **Hooks:** only the Claude Code harness runs them; elsewhere `hooks: not run`; only in the sandbox; refused
   without one.
4. **`plugins:` as an alias:** no - one syntax (`components`).
