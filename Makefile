.PHONY: install test lint policy up up-llm down demo token-ana token-supervisor lock helm-sync

install:            ## entorno local con dependencias fijadas por hash
	uv venv --python 3.13 && uv pip install --require-hashes -r requirements.lock && uv pip install --no-deps -e . \
	  && uv pip install ruff bandit pip-audit pytest pytest-asyncio

test:               ## tests, evals de red team y paridad Python/OPA
	uv run pytest -q

lint:
	uv run ruff check src tests scripts && uv run ruff format --check src tests scripts
	uv run bandit -q -c pyproject.toml -r src && uv run pip-audit -r requirements.lock

policy:
	opa fmt --list --fail policies && opa check --strict policies && opa test policies -v

up:                 ## plataforma completa con LLM simulado (sin API keys)
	test -f .env || cp .env.example .env
	docker compose up --build -d

up-llm:             ## con modelos reales vía LiteLLM (configure las API keys en .env)
	docker compose --profile llm up --build -d

down:
	docker compose down

demo:
	uv run python scripts/demo.py --url http://localhost:8000

token-ana:
	@uv run python -m asp.devtools token --sub u-ana --customer C-001

token-supervisor:
	@uv run python -m asp.devtools token --sub sup-maria --role support_reviewer

lock:               ## regenerar requirements.lock con hashes
	uv pip compile pyproject.toml --python-version 3.13 --generate-hashes -o requirements.lock

helm-sync:          ## copiar la política OPA al chart
	cp policies/tools.rego deploy/helm/asp/files/policies/tools.rego
