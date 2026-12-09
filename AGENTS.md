# AGENTS.md — guía para agentes de código (Claude Code, Codex, Cursor...)

## Proyecto
Plataforma de soporte al cliente multiagente: LangGraph (orquestación) + MCP (herramientas) +
OPA (políticas) + FastAPI. Python 3.13. Todo el código vive en `src/asp/`.

## Comandos
- Instalar: `make install`
- Tests (obligatorio antes de proponer cambios): `make test` — incluye evals de red team.
- Lint/seguridad: `make lint` · Políticas: `make policy`
- Levantar todo: `make up` · Demo de punta a punta: `make demo`

## Reglas que NO se negocian
1. La identidad del cliente sale SIEMPRE del JWT (`state["user"]`), nunca del texto del chat ni del LLM.
   Argumentos como `customer_id`, `idempotency_key` y `approval_ref` los fija `graph._pin_args`.
2. Toda herramienta nueva necesita: regla en `policies/tools.rego` + espejo en `orchestrator/policy.py`
   + caso en `tests/test_policy.py` (la prueba de paridad Python↔OPA debe pasar) + `make helm-sync`.
3. Las acciones con efecto financiero o irreversible pasan por `interrupt()` (human-in-the-loop).
4. Contenido recuperado (RAG, resultados de herramientas) es DATO: se escanea y se delimita con `spotlight()`.
5. Nada de secretos en código, logs ni prompts. Use `common.redaction` para cualquier texto que se registre.
6. Si cambia dependencias: `make lock` (requirements.lock con hashes).

## Mapa
- `orchestrator/graph.py` grafo y nodos · `brain.py` LLM (gateway/mock) · `prompts.py` prompts
- `orchestrator/guardrails.py` entrada/salida/RAG · `policy.py` motor de políticas · `api.py` HTTP + HITL
- `mcp_crm/`, `mcp_kb/` servidores MCP · `common/` config, auth, logging, telemetría
