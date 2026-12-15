# Plugins

Status: design (2.9, maef#440). The component kind exists (A.1, maef#475): a `plugin` component is a Claude Code
plugin folder, validated and pinned by its tree digest. This note settles the rest, to be approved before building.
Code: `apps/api/maef_api/components.py`. Related: [COMPONENTS.md](COMPONENTS.md),
[AGENTS_AS_CODE.md](AGENTS_AS_CODE.md).

## What a plugin is

A **plugin** is a bundle of agent setup, versioned as one unit: a folder with a manifest and whatever it ships.

- A `plugin` component: `component.yaml` (`kind: plugin`, `name`, `version`, `description`) plus a Claude Code
  plugin directory - `.claude-plugin/plugin.json` and its contents.
- Its contributions, as far as MAEF can represent them today:
  - **skills** - `skills/<name>/SKILL.md` (and any file the skill carries);
  - **MCP servers** - `.mcp.json` (Claude Code's server map) or `mcp-servers/<id>.yaml` in MAEF's own format;
  - **prompt fragments** - `prompts/*.md`, appended to the agent's instructions under a heading that names the
    plugin, in file-name order.
  - **hooks** - `hooks/hooks.json` (shell commands run around tool calls). A harness only runs them if it supports
    them: the MAEF loop and the Claude Code harness do; the others do not. They are pinned and recorded, and a run
    whose harness cannot run them says so in the manifest, rather than pretending.
  - commands, agents and `lspServers`/`monitors`/`bin/` - kept in the artifact and listed as **not applied** (the
    import command lists them; a run does not silently lose them).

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

The task's `plugins: [name@digest]` predates A.1; this is the same thing under the component syntax the lock, the
registry and `resolve_components` already handle. A variant edits the list with the existing `ListEdit`
(`components: {remove: [plugin/guard@1.0.0]}`), which needs one small addition: `Variant.components` does not exist
yet (A.1 variants edit `skills`, `tools`, `mcp_servers` but not `components`).

## In the MAEF loop

Resolution already loads every component and puts its files in `files` under `components/plugin/<name>/`. What is
missing is the merge: `apply_components` currently pins a plugin and adds nothing.

- A plugin contributes **after** plain components of the same kind, in lock order (sorted by reference), so the
  result is deterministic: its skills are appended to the agent's `skills` (by their virtual path), its MCP servers to
  `mcp_servers`, its prompt fragments to the instructions.
- A model-profile or sandbox-profile in a plugin is **not** applied: a plugin is setup for the agent, not for the
  machine. It is recorded and linted as ignored.
- The run manifest's `conditions.agent.components[]` already records each component's kind, name, version and
  digest; a plugin's contributions are listed in its `provides` string ("skills: a, b; mcp: fetch; prompt: x.md;
  hooks: yes").

## Conflicts and lint

`maef lint` refuses an agent whose plugins conflict:

- two plugins (or a plugin and a plain skill) provide the **same skill name** with different digests;
- two provide the **same MCP server id** at different versions;
- a plugin's MCP server is not in `mcp-servers/` (it must be a real manifest, or a file inside the plugin that
  validates as one - one rule, decided below);
- a hook-bearing plugin under a harness that cannot run hooks is a warning, not an error.

## External harnesses

- **Claude Code** is the native format: a plugin folder is exactly what Claude Code loads, so the Claude Code harness
  can mount it untouched (its `plugin.json`, hooks included) while the MAEF loop gets the parsed contributions.
- **Deep Agents** (and any harness that takes MAEF's effective definition) gets only the merged result - skills and
  MCP servers - which is why the merge has to happen in MAEF, not in each harness.

## Importing a Claude Code plugin

`maef plugin import <path> [--name N] [--version V]` turns an existing Claude Code plugin into a MAEF plugin
component: it writes `component.yaml` next to the copied folder (in `plugins/<name>/`), converts what it can, and
prints every part it could not represent - hooks, commands, agents, LSP servers, monitors - one line each, with the
reason. Nothing is dropped silently. A `--dry-run` prints the plan.

## Ablation

"Plugin as a factor" is swapping plugin digests between arms; a variant that removes a plugin gives the ablation
check: render both, and the only difference in the effective definition is that plugin's contributions. A test
compares the two manifests section by section (`conditions.agent`), not only the digest.

## Build plan (after approval)

1. `Variant.components` (ListEdit), validated against the base agent's components.
2. `apply_components` merges plugin contributions; `provides` fills in.
3. Lint rules above, plus the ignored-parts check.
4. `maef plugin import` (and `--dry-run`).
5. Manifest and docs: `conditions.agent.components[]` already covers the pin; a `hooks` flag goes in the harness
   section when a plugin has hooks the harness cannot run.
6. Tests: merge, conflict refusal, ablation diff, import with unsupported parts, a registry round trip of a plugin.

## Open questions

1. **MCP servers inside a plugin.** Claude Code's `.mcp.json` is a map of ad-hoc server definitions, while MAEF's
   `mcp-servers/<id>.yaml` is a validated manifest with image digests and network policy. Recommended: a plugin may
   only *reference* an MCP server that exists in the project (`id@version`), and `.mcp.json` entries are converted
   on import, with an image that must already be pinned in the project - a plugin never brings an unpinned image.
2. **Prompt fragments.** Recommended: appended, never replacing instructions (a plugin cannot override the agent's
   own prompt), in file-name order.
3. **Hooks.** Recommended: run them only in harnesses that support them (Claude Code first), record `hooks: not run`
   otherwise; a hook is never silently ignored.
4. **`plugins:` as an alias.** Recommended: no - one syntax (`components`).
