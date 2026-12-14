#!/usr/bin/env bash
# Runs the harness comparison (experiments/examples/harness-comparison.yaml: maef vs deepagents vs strands, one
# model) against OpenRouter. Makes real, paid model calls (ceiling in the spec): run it on purpose, after the owner
# has approved the model in examples/model-profiles/openrouter-harness.yaml (maef#467).
# Usage: run-harness-comparison.sh [--pilot]   (--pilot runs the 9-run pilot spec)
# Env: MAEF_PORT (default 8765), CONCURRENCY (default 2), MAEF_OCI_RUNTIME (podman or docker; default: detected).
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$repo"
port=${MAEF_PORT:-8765}
concurrency=${CONCURRENCY:-2}
stamp=$(date +%F)
keyfile="$HOME/.config/maef/openrouter.key"
spec=experiments/examples/harness-comparison.yaml
suffix=harness-comparison
case "${1:-}" in
  "") ;;
  --pilot) spec=experiments/examples/harness-comparison-pilot.yaml; suffix=harness-comparison-pilot ;;
  *) echo "usage: $0 [--pilot]" >&2; exit 2 ;;
esac

if [ ! -f "$keyfile" ]; then
  echo "error: no key file at $keyfile (put the OpenRouter API key there, chmod 600)" >&2
  exit 1
fi
profile=examples/model-profiles/openrouter-harness.yaml
if ! grep -q '^pricing:' "$profile"; then
  echo "error: $profile has no pricing block; the experiment ceiling would refuse (price_unknown)" >&2
  exit 1
fi
if ! grep -q '^ceiling_usd:' "$spec"; then
  echo "error: $spec has no ceiling_usd; a paid run needs one" >&2
  exit 1
fi

set +x
OPENROUTER_API_KEY=$(tr -d '[:space:]' <"$keyfile")
if LC_ALL=C grep -q '[[:cntrl:]]' <<<"$OPENROUTER_API_KEY"; then
  # e.g. ESC[200~ ... ESC[201~ from a bracketed paste into `read`: every request would get HTTP 400
  echo "error: $keyfile contains control characters (a terminal paste marker?); write the bare key" >&2
  exit 1
fi
export OPENROUTER_API_KEY

# The two framework images are built locally (their tags are not digest-pinned, hence the opt-in below).
runtime=${MAEF_OCI_RUNTIME:-}
if [ -z "$runtime" ]; then
  if command -v podman >/dev/null 2>&1; then runtime=podman
  elif command -v docker >/dev/null 2>&1; then runtime=docker
  else echo "error: no podman or docker found; the external harnesses run in containers" >&2; exit 1
  fi
fi
for h in deepagents strands; do
  image="localhost/maef-harness-$h:local"
  if ! "$runtime" image inspect "$image" >/dev/null 2>&1; then
    echo "building $image ..."
    "$runtime" build -q -t "$image" -f "harnesses/$h/Containerfile" "harnesses/$h" >/dev/null
  fi
done
export MAEF_ALLOW_UNPINNED_IMAGES=1

home="$repo/runs/harness-comparison-$stamp-$suffix"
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

# A fresh project (agents, sandbox profiles, a git commit that pins them), then the one paid-model profile.
uv run maef init >/dev/null
mkdir -p "$home/model-profiles" "$home/experiments"
cp "$profile" "$home/model-profiles/"
cp "$spec" "$home/experiments/"

MAEF_API_TOKEN=$(uv run maef admin token create --name harness-comparison --scopes read,runs:write,experiments:write 2>/dev/null)
MAEF_WORKER_CREDENTIAL=$(uv run maef admin worker create --id harness-comparison-worker 2>/dev/null)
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

# Fairness proof first: the plan names the factors that differ (it must print "factors under test: harness").
uv run maef experiment plan "$spec" | sed -n '/^factors under test/p'
uv run maef experiment estimate "$spec"
exp_out="$home/run.out"
uv run maef experiment run "$spec" --yes --concurrency "$concurrency" | tee "$exp_out"
exp_id=$(sed -n 's/^experiment: //p' "$exp_out" | head -1 | awk '{print $1}')
[ -n "$exp_id" ] || { echo "error: could not read the experiment id from the run output" >&2; exit 1; }

mkdir -p docs/experiments
out="docs/experiments/$stamp-$suffix.md"
uv run maef experiment report "$exp_id" --format md >"$out"
echo "report written to $out"
