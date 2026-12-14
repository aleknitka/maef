// Claude Code harness (H.7): run the Claude Code CLI headless against the MAEF model proxy.
//
// Reads /maef/run.json (mounted read-only), points the CLI at the proxy (ANTHROPIC_BASE_URL +
// ANTHROPIC_AUTH_TOKEN = the run's scoped key), installs the agent's skills under ~/.claude/skills, writes the
// system prompt to ~/.claude/CLAUDE.md, runs `claude -p <instruction>` once in /workspace and writes its answer
// to /workspace/out/output.md.
//
// Exit codes: 0 done, 1 the CLI ran but did not finish, 2 unusable input (no run.json or environment).

const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const WORKSPACE = '/workspace';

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

  // The Anthropic SDK appends /v1/messages itself, so the base must not keep the OpenAI-style /v1 suffix.
  const anthropicBase = baseUrl.replace(/\/+$/, '').replace(/\/v1$/, '');
  const home = path.join(WORKSPACE, '.claude-home');
  const claude = path.join(home, '.claude');
  fs.mkdirSync(path.join(claude, 'skills'), { recursive: true });
  fs.writeFileSync(path.join(claude, 'CLAUDE.md'), run.system_prompt || '');
  for (const file of run.skills || []) {
    try {
      const dir = path.join(claude, 'skills', path.basename(path.dirname(file)));
      fs.mkdirSync(dir, { recursive: true });
      fs.copyFileSync(file, path.join(dir, 'SKILL.md'));
    } catch {
      // a missing skill file only costs that skill
    }
  }
  const settings = {
    env: { ANTHROPIC_BASE_URL: anthropicBase, ANTHROPIC_AUTH_TOKEN: key },
    permissions: { defaultMode: 'bypassPermissions' },
  };
  fs.writeFileSync(path.join(claude, 'settings.json'), JSON.stringify(settings, null, 2));

  fs.mkdirSync(run.output_dir, { recursive: true });
  const args = ['-p', run.instruction, '--output-format', 'text', '--dangerously-skip-permissions'];
  const done = spawnSync('claude', args, {
    cwd: WORKSPACE,
    env: {
      ...process.env,
      HOME: home,
      ANTHROPIC_BASE_URL: anthropicBase,
      ANTHROPIC_AUTH_TOKEN: key,
      CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: '1',
      DISABLE_TELEMETRY: '1',
      DISABLE_AUTOUPDATER: '1',
    },
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024,
  });
  fs.writeFileSync(path.join(run.output_dir, 'output.md'), done.stdout || done.stderr || '');
  return done.status === 0 ? 0 : 1;
}

process.exit(main());
