#!/usr/bin/env bash
# Mutation score of apps/api/maef_api/auth.py, with only the auth tests as the runner (mutmut 3).
# mutmut names modules from the path under the project root and only strips a leading `src.`, so the
# package is mirrored into a scratch copy laid out as src/maef_api. Memory-light: one worker.
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
work=${MUTATE_DIR:-$(mktemp -d -t maef-mutate-XXXXXX)}
mkdir -p "$work/src"
rsync -a --delete "$repo/apps/api/maef_api/" "$work/src/maef_api/"
for d in tests agents sandbox-profiles mcp-servers schemas harnesses examples evals experiments packages; do
  [ -e "$repo/$d" ] && rsync -a --delete "$repo/$d/" "$work/$d/"
done
cp "$repo/pyproject.toml" "$work/pyproject.toml"
cat >> "$work/pyproject.toml" <<'TOML'

[tool.mutmut]
source_paths = ["src/maef_api"]
only_mutate = ["src/maef_api/auth.py"]
pytest_add_cli_args_test_selection = ["tests/test_auth_hardening.py", "tests/test_auth.py"]
also_copy = ["tests", "agents", "sandbox-profiles", "mcp-servers", "schemas", "harnesses", "examples", "evals", "experiments", "packages"]
TOML
# conftest seeds the test admin token at import time with auth.hash_token; mutmut's forced-failure check
# needs failures to be test failures, not a conftest import error, so the scratch copy hashes locally.
sed -i 's#^    from maef_api.auth import hash_token$#    from hashlib import sha256\n\n    def hash_token(t):\n        return sha256(t.encode()).hexdigest()#' "$work/tests/conftest.py"
sed -i 's#^pythonpath = .*#pythonpath = ["src"]#' "$work/pyproject.toml"
cd "$work"
rm -rf mutants
"$repo/.venv/bin/mutmut" run --max-children 1 "$@"
"$repo/.venv/bin/mutmut" results | grep -v ": killed" || true
"$repo/.venv/bin/mutmut" export-cicd-stats >/dev/null 2>&1 && cat mutants/mutmut-cicd-stats.json || true
echo "work dir: $work"
