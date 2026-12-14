// Codex CLI harness (H.7): run `codex exec` headless against the MAEF model proxy.
//
// Reads /maef/run.json (mounted read-only). Writes $CODEX_HOME/config.toml with a `maef` model provider whose
// base_url is the proxy (OPENAI_BASE_URL, which ends in /v1) and whose key is read by Codex from the environment
// variable named by env_key (OPENAI_API_KEY, the run's scoped key), so the file holds no secret. The system prompt
// and the skills go to $CODEX_HOME/AGENTS.md (Codex's global instructions) and $CODEX_HOME/skills. Runs
// `codex exec` once in /workspace; the container is the sandbox, so Codex's own sandbox is bypassed. The final
// message is written to <output_dir>/output.md and the config to <output_dir>/codex-config.toml as an artifact.
//
// Exit codes: 0 done, 1 the CLI ran but did not finish, 2 unusable input (no run.json or environment).

const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const WORKSPACE = '/workspace';

function tomlString(value) {
  return JSON.stringify(String(value)); // a JSON string is a valid TOML basic string
}

function main() {
  let run;
  let baseUrl;
  let key;
  try {
    run = JSON.parse(fs.readFileSync(process.env.MAEF_RUN_JSON || '/maef/run.json', 'utf8'));
    baseUrl = process.env.OPENAI_BASE_URL;
    key = process.env.OPENAI_API_KEY;
  } catch {
    return 2;
  }
  if (!baseUrl || !key) return 2;

  const home = path.join(WORKSPACE, '.codex-home');
  fs.mkdirSync(path.join(home, 'skills'), { recursive: true });
  const skillPaths = [];
  for (const file of run.skills || []) {
    try {
      const dir = path.join(home, 'skills', path.basename(path.dirname(file)));
      fs.mkdirSync(dir, { recursive: true });
      fs.copyFileSync(file, path.join(dir, 'SKILL.md'));
      skillPaths.push(path.join(dir, 'SKILL.md'));
    } catch {
      // a missing skill file only costs that skill
    }
  }
  let agents = run.system_prompt || '';
  if (skillPaths.length) {
    agents += `\n\n## Skills\n\nRead these files when a task matches them:\n${skillPaths.map((p) => `- ${p}`).join('\n')}\n`;
  }
  fs.writeFileSync(path.join(home, 'AGENTS.md'), agents);

  const config = [
    'model = "maef"', // the proxy applies the agent's model whatever name is sent
    'model_provider = "maef"',
    'approval_policy = "never"',
    'sandbox_mode = "danger-full-access"',
    'check_for_update_on_startup = false',
    '',
    '[analytics]',
    'enabled = false',
    '',
    '[feedback]',
    'enabled = false',
    '',
    '[history]',
    'persistence = "none"',
    '',
    '[model_providers.maef]',
    'name = "maef"',
    `base_url = ${tomlString(baseUrl)}`,
    'env_key = "OPENAI_API_KEY"',
    'wire_api = "responses"',
    '',
  ].join('\n');
  fs.writeFileSync(path.join(home, 'config.toml'), config);

  fs.mkdirSync(run.output_dir, { recursive: true });
  fs.copyFileSync(path.join(home, 'config.toml'), path.join(run.output_dir, 'codex-config.toml'));
  const answer = path.join(run.output_dir, 'output.md');
  const done = spawnSync(
    'codex',
    [
      'exec',
      '--strict-config',
      '--skip-git-repo-check',
      '--dangerously-bypass-approvals-and-sandbox',
      '-C',
      WORKSPACE,
      '-o',
      answer,
      run.instruction,
    ],
    {
      cwd: WORKSPACE,
      env: { ...process.env, CODEX_HOME: home, HOME: home },
      stdio: ['ignore', 'pipe', 'pipe'],
      encoding: 'utf8',
      maxBuffer: 64 * 1024 * 1024,
    },
  );
  if (done.status !== 0 || !fs.existsSync(answer)) fs.writeFileSync(answer, (done.stdout || '') + (done.stderr || ''));
  process.stderr.write((done.stderr || '').slice(-4000));
  return done.status === 0 ? 0 : 1;
}

process.exit(main());
