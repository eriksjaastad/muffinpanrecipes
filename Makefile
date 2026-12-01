.PHONY: help test lint health health-monitor preflight

help:
	@echo "muffinpanrecipes common commands"
	@echo "  make test       run the Python test suite"
	@echo "  make lint       run ruff checks"
	@echo "  make health         run read-only production health diagnostics"
	@echo "  make health-monitor run production monitor with alerts/state"
	@echo "  make preflight  verify required Doppler-injected secrets are present"

test:
	uv run pytest -q

lint:
	uv run ruff check .

health:
	doppler run --project muffinpanrecipes --config prd -- uv run python scripts/health_check.py

health-monitor:
	doppler run --project muffinpanrecipes --config prd -- uv run python scripts/health_check.py --monitor

preflight:
	doppler run -- sh -lc 'if [ -n "$$OPENROUTER_API_KEY" ]; then echo "OPENROUTER_API_KEY: present"; else echo "OPENROUTER_API_KEY: missing"; exit 1; fi'
