#!/usr/bin/env bash
# Build the wheel and sdist, then prove the wheel works on its own: install it into a throwaway tool directory,
# set up a project in an empty folder, and do one run against the fake model (no paid model, no container runtime).
# Usage: bash scripts/check-wheel.sh
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
PIDS=()

cleanup() {
  local pid
  for pid in "${PIDS[@]}"; do
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  done
  rm -rf "$WORK"
}
trap cleanup EXIT

step() { printf '\n== %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

free_port() {
  python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'
}

# Wait until $1 (a command string) succeeds, for up to 30 seconds; show the log $2 when it does not.
wait_for() {
  local i
  for i in $(seq 1 60); do
    if eval "$1" >/dev/null 2>&1; then return 0; fi
    sleep 0.5
  done
  [ -z "${2:-}" ] || sed 's/^/  | /' "$2" >&2 || true
  fail "timed out waiting for: $1"
}

# Nothing from the caller's environment may leak into the check (tokens, database or repository overrides).
for var in $(env | sed -n 's/^\(MAEF_[A-Z0-9_]*\)=.*/\1/p'); do unset "$var"; done
unset UV_LOCKED UV_FROZEN

export UV_TOOL_DIR="$WORK/tools"
export UV_TOOL_BIN_DIR="$WORK/bin"
export PATH="$WORK/bin:$PATH"

step "build the wheel and sdist"
(cd "$REPO" && uv build --out-dir "$WORK/dist")
ls "$WORK/dist"
uvx twine check "$WORK"/dist/*

step "install the wheel as a tool (temporary tool directories)"
WHEEL="$(ls "$WORK"/dist/*.whl)"
uv tool install "$WHEEL"

step "start the fake model"
MODEL_PORT="$(free_port)"
python3 "$REPO/tests/fake_model.py" --port "$MODEL_PORT" >"$WORK/model.log" 2>&1 &
PIDS+=("$!")
wait_for "(exec 3<>/dev/tcp/127.0.0.1/$MODEL_PORT)" "$WORK/model.log"

step "maef --version, init and lint in an empty folder"
PROJECT="$WORK/project"
mkdir "$PROJECT"
cd "$PROJECT"
VERSION_LINE="$(maef --version)"
echo "$VERSION_LINE"
case "$VERSION_LINE" in "maef "[0-9]*) ;; *) fail "unexpected --version output: $VERSION_LINE" ;; esac
maef init --model-id fake --base-url "http://127.0.0.1:$MODEL_PORT/v1"
[ -f maef.toml ] || fail "init did not write maef.toml"
[ -f agents/research-analyst/agent.yaml ] || fail "init did not copy the starter agents"
maef lint

step "add an agent that needs only model calls (the shipped hello agent does this too)"
mkdir agents/wheel-smoke
cat >agents/wheel-smoke/agent.yaml <<'YAML'
schema_version: maef.dev/v1alpha1
id: wheel-smoke
version: 0.1.0
display_name: Wheel Smoke
description: Asks the model for the time once and reports it. Needs no container runtime.
capabilities: [smoke-test]
instructions: SYSTEM.md
skills: []
tools: [current_time]
mcp_servers: []
permissions:
  network_open: false
runtime:
  model_profile: local-default
  sandbox_profile: restricted-local
budget:
  max_tokens: 20000
  max_duration_seconds: 120
  max_turns: 4
outputs: [report-markdown]
YAML
printf 'Use the current_time tool once, then answer in one sentence.\n' >agents/wheel-smoke/SYSTEM.md
git add agents/wheel-smoke
git -c user.name=check-wheel -c user.email=check-wheel@localhost -c commit.gpgsign=false commit --quiet -m "Add wheel-smoke agent"
maef lint

step "start the API and the worker"
API_PORT="$(free_port)"
export MAEF_API_URL="http://127.0.0.1:$API_PORT"
MAEF_API_TOKEN="$(maef admin token create --name wheel-check --scopes read,runs:write 2>/dev/null)"
export MAEF_API_TOKEN
MAEF_WORKER_CREDENTIAL="$(maef admin worker create --id wheel-worker 2>/dev/null)"
export MAEF_WORKER_CREDENTIAL
MAEF_EXECUTION_ENABLED=1 maef api --port "$API_PORT" >"$WORK/api.log" 2>&1 &
PIDS+=("$!")
wait_for "maef agents" "$WORK/api.log"
maef worker >"$WORK/worker.log" 2>&1 &
PIDS+=("$!")

step "run the smoke agent"
RESULT="$(maef run wheel-smoke "What time is it?" --wait --timeout 90 --json)" || {
  sed 's/^/  api    | /' "$WORK/api.log" >&2
  sed 's/^/  worker | /' "$WORK/worker.log" >&2
  fail "maef run exited non-zero"
}
echo "$RESULT"
RUN_ID="$(printf '%s' "$RESULT" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["status"] == "succeeded", d; print(d["run_id"])')"
maef artifacts "$RUN_ID" | tee "$WORK/artifacts.txt"
grep -q 'output.md' "$WORK/artifacts.txt" || fail "run $RUN_ID produced no output.md artifact"

step "a failing command exits non-zero"
set +e
maef run no-such-agent "hello" >/dev/null 2>"$WORK/fail.err"
CODE=$?
set -e
cat "$WORK/fail.err"
[ "$CODE" -eq 1 ] || fail "expected exit code 1 for an unknown agent, got $CODE"

# The definition digest a run recorded: the `run.manifest` event of the run.
run_digest() {
  maef events "$1" --json | python3 -c '
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    event = json.loads(line)
    if event.get("type") == "run.manifest":
        print(event["payload"]["definition_digest"])
        break
'
}

step "release the smoke agent offline (release notes and a tag, as promote and tag leave them)"
TOOL_PYTHON="$(ls "$UV_TOOL_DIR"/*/bin/python | head -n 1)"
RELEASE_DIGEST="$("$TOOL_PYTHON" -c '
from maef_api.experiments import project_definitions
print(project_definitions(".").resolve("wheel-smoke").definition_digest)
')"
FIRST_DIGEST="$(run_digest "$RUN_ID")"
[ "$RELEASE_DIGEST" = "$FIRST_DIGEST" ] || fail "run digest $FIRST_DIGEST is not the pinned $RELEASE_DIGEST"
mkdir agents/wheel-smoke/RELEASES
printf '# wheel-smoke v1\n\n- definition digest: %s\n- evidence: experiment wheel-check-1, arm b (better), arm digest %s\n- gate: none (first release)\n' \
  "$RELEASE_DIGEST" "$RELEASE_DIGEST" >agents/wheel-smoke/RELEASES/v1.md
git add agents/wheel-smoke
git -c user.name=check-wheel -c user.email=check-wheel@localhost -c commit.gpgsign=false commit --quiet -m "Release wheel-smoke v1"
git tag agent/wheel-smoke/v1

step "bundle the release, install it into a second empty folder, and run it there"
maef agent bundle wheel-smoke@v1 -o "$WORK/wheel-smoke.tar"
maef agent bundle wheel-smoke@v1 -o "$WORK/wheel-smoke-layout"
[ -f "$WORK/wheel-smoke-layout/oci-layout" ] || fail "the bundle folder has no oci-layout"
PROJECT2="$WORK/project2"
mkdir "$PROJECT2"
cd "$PROJECT2"
maef init --model-id fake --base-url "http://127.0.0.1:$MODEL_PORT/v1"
maef agent install "$WORK/wheel-smoke.tar" | tee "$WORK/install.txt"
grep -q 'tool calling' "$WORK/install.txt" || fail "install did not say which model capability is needed"
git add -A
git -c user.name=check-wheel -c user.email=check-wheel@localhost -c commit.gpgsign=false commit --quiet -m "Install wheel-smoke v1"
maef lint
for pid in "${PIDS[@]}"; do
  # keep the fake model (the first pid); stop the first project's API and worker
  [ "$pid" = "${PIDS[0]}" ] || { kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; }
done
PIDS=("${PIDS[0]}")
API_PORT="$(free_port)"
export MAEF_API_URL="http://127.0.0.1:$API_PORT"
MAEF_API_TOKEN="$(maef admin token create --name wheel-check-2 --scopes read,runs:write 2>/dev/null)"
export MAEF_API_TOKEN
MAEF_WORKER_CREDENTIAL="$(maef admin worker create --id wheel-worker-2 2>/dev/null)"
export MAEF_WORKER_CREDENTIAL
MAEF_EXECUTION_ENABLED=1 maef api --port "$API_PORT" >"$WORK/api2.log" 2>&1 &
PIDS+=("$!")
wait_for "maef agents" "$WORK/api2.log"
maef worker >"$WORK/worker2.log" 2>&1 &
PIDS+=("$!")
RESULT2="$(maef run wheel-smoke "What time is it?" --wait --timeout 90 --json)" || {
  sed 's/^/  api    | /' "$WORK/api2.log" >&2
  sed 's/^/  worker | /' "$WORK/worker2.log" >&2
  fail "maef run on the installed bundle exited non-zero"
}
RUN2_ID="$(printf '%s' "$RESULT2" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["status"] == "succeeded", d; print(d["run_id"])')"
INSTALLED_DIGEST="$(run_digest "$RUN2_ID")"
[ "$INSTALLED_DIGEST" = "$FIRST_DIGEST" ] || fail "installed run digest $INSTALLED_DIGEST differs from the release $FIRST_DIGEST"
echo "definition digest of the installed run matches the release: $INSTALLED_DIGEST"

step "a damaged bundle is refused"
mkdir "$WORK/bad"
cp -r "$WORK/wheel-smoke-layout" "$WORK/bad/layout"
VICTIM="$(ls -S "$WORK"/bad/layout/blobs/sha256/* | head -n 1)"
printf 'x' >>"$VICTIM"
mkdir "$WORK/project3"
set +e
maef agent install "$WORK/bad/layout" --dir "$WORK/project3" 2>"$WORK/bad.err"
CODE=$?
set -e
cat "$WORK/bad.err"
[ "$CODE" -eq 1 ] || fail "expected exit code 1 for a damaged bundle, got $CODE"
grep -q 'checksum mismatch' "$WORK/bad.err" || fail "the damaged bundle was not refused with a checksum error"
[ -z "$(ls -A "$WORK/project3")" ] || fail "a refused install wrote files"

printf '\ncheck-wheel: OK\n'
