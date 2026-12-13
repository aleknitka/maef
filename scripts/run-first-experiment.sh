#!/usr/bin/env bash
# Runs the first real experiment (experiments/examples/reasoning-effort.yaml) against OpenRouter.
# Makes real, paid model calls (ceiling in the spec): run it on purpose.
# Usage: run-first-experiment.sh [--pilot]   (--pilot runs the 6-run pilot spec)
# Env: MAEF_PORT (default 8765), CONCURRENCY (default 2).
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$repo"
port=${MAEF_PORT:-8765}
concurrency=${CONCURRENCY:-2}
stamp=$(date +%F)
keyfile="$HOME/.config/maef/openrouter.key"
spec=experiments/examples/reasoning-effort.yaml
suffix=reasoning-effort
case "${1:-}" in
  "") ;;
  --pilot) spec=experiments/examples/reasoning-effort-pilot.yaml; suffix=reasoning-effort-pilot ;;
  *) echo "usage: $0 [--pilot]" >&2; exit 2 ;;
esac

if [ ! -f "$keyfile" ]; then
  echo "error: no key file at $keyfile (put the OpenRouter API key there, chmod 600)" >&2
  exit 1
fi
for e in low medium; do
  if ! grep -q '^pricing:' "examples/model-profiles/openrouter-effort-$e.yaml"; then
    echo "error: examples/model-profiles/openrouter-effort-$e.yaml has no pricing block; the experiment ceiling would refuse (price_unknown)" >&2
    exit 1
  fi
done

set +x
OPENROUTER_API_KEY=$(tr -d '[:space:]' <"$keyfile")
if LC_ALL=C grep -q '[[:cntrl:]]' <<<"$OPENROUTER_API_KEY"; then
  # e.g. ESC[200~ ... ESC[201~ from a bracketed paste into `read`: every request would get HTTP 400
  echo "error: $keyfile contains control characters (a terminal paste marker?); write the bare key" >&2
  exit 1
fi
export OPENROUTER_API_KEY

home="$repo/runs/first-experiment-$stamp"
if [ -e "$home" ]; then
  echo "error: $home already exists; move it away or wait for another day" >&2
  exit 1
fi
mkdir -p "$home"
export MAEF_HOME="$home"
export MAEF_API_URL="http://127.0.0.1:$port"

api_pid=""
worker_pid=""
cleanup() {
  for pid in "$worker_pid" "$api_pid"; do
    if [ -n "$pid" ]; then kill "$pid" 2>/dev/null || true; fi
  done
  wait 2>/dev/null || true
}
trap cleanup EXIT

# A fresh project (agents, sandbox profiles, a git commit that pins them), then the two free-model profiles.
uv run maef init >/dev/null
mkdir -p "$home/model-profiles" "$home/experiments"
cp examples/model-profiles/openrouter-effort-low.yaml examples/model-profiles/openrouter-effort-medium.yaml "$home/model-profiles/"
cp "$spec" "$home/experiments/"

MAEF_API_TOKEN=$(uv run maef admin token create --name first-experiment --scopes read,runs:write,experiments:write 2>/dev/null)
MAEF_WORKER_CREDENTIAL=$(uv run maef admin worker create --id first-experiment-worker 2>/dev/null)
export MAEF_API_TOKEN MAEF_WORKER_CREDENTIAL

MAEF_EXECUTION_ENABLED=1 uv run uvicorn maef_api.main:app --app-dir apps/api --host 127.0.0.1 --port "$port" \
  >"$home/api.log" 2>&1 &
api_pid=$!
for _ in $(seq 1 60); do
  if curl -fsS "$MAEF_API_URL/health" >/dev/null 2>&1; then break; fi
  sleep 1
done
curl -fsS "$MAEF_API_URL/health" >/dev/null || { echo "error: API did not start; see $home/api.log" >&2; exit 1; }

(cd apps/api && uv run python -m maef_api.worker) >"$home/worker.log" 2>&1 &
worker_pid=$!

uv run maef experiment estimate "$spec"
exp_out="$home/run.out"
uv run maef experiment run "$spec" --yes --concurrency "$concurrency" | tee "$exp_out"
exp_id=$(sed -n 's/^experiment: //p' "$exp_out" | head -1 | awk '{print $1}')
[ -n "$exp_id" ] || { echo "error: could not read the experiment id from the run output" >&2; exit 1; }

mkdir -p docs/experiments
out="docs/experiments/$stamp-$suffix.md"
uv run maef experiment report "$exp_id" --format md >"$out"
echo "report written to $out"
