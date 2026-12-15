.PHONY: api worker studio studio-build tui docs docs-build docs-llm test test-oci test-registry test-pg test-s3 check
PORT ?= 8765
api:
	uv run uvicorn maef_api.main:app --app-dir apps/api --reload --host 127.0.0.1 --port $(PORT)
worker:
	cd apps/api && uv run python -m maef_api.worker
studio:
	cd apps/studio && npm run dev
studio-build:
	cd apps/studio && npm ci && npm run build
tui:
	cd apps/tui && bun run start
docs:
	uv run mkdocs serve
docs-build:
	uv run mkdocs build
docs-llm:
	uv run python scripts/build_llms_txt.py
test:
	uv run pytest -q
test-oci:
	MAEF_ALLOW_UNPINNED_IMAGES=1 uv run pytest -q -m oci tests/test_sandbox_oci.py tests/test_harness_oci.py tests/test_task_graders_code.py
test-registry:
	uv run pytest -q -m registry
test-pg:
	uv run pytest -q -m pg
test-s3:
	uv run pytest -q -m s3
check:
	uv run ruff check
	uv run ruff format --check
	uv run ty check
	uv run pytest -q
