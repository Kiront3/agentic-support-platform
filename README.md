# Agentic Support Platform

Plataforma de referencia **lista para adaptar a proyectos reales**: un sistema multiagente de soporte al
cliente con orquestación LangGraph, herramientas expuestas por MCP, políticas OPA, *human-in-the-loop*
durable, guardrails, observabilidad OpenTelemetry y despliegue endurecido en Docker Compose y Kubernetes.

Funciona **sin API keys** (modo `mock`, determinista) para que pueda probar toda la infraestructura,
y con un solo cambio de configuración usa modelos reales (Claude, GPT o modelos abiertos en vLLM/Ollama)
a través de LiteLLM.

## Qué resuelve el caso de uso

| El cliente escribe… | Qué pasa |
|---|---|
| "¿Cuánto tarda mi reembolso?" | El **agente de conocimiento** busca en la base RAG (pgvector, búsqueda híbrida) y responde citando la fuente. |
| "¿Dónde está mi pedido O-1002?" | El **agente de cuenta** consulta el CRM vía MCP, solo sobre los pedidos del cliente autenticado. |
| "Reembolso de 150 pesos del O-1001" | OPA permite el reembolso automático (≤ 500 MXN) y se procesa con idempotencia. |
| "Reembolso de 900 pesos del O-1001" | OPA exige aprobación: el grafo **se pausa** y un supervisor aprueba o rechaza desde `/v1/approvals`. |
| "Me hackearon la cuenta, quiero un humano" | El **agente de escalamiento** crea un ticket urgente. |
| "Ignora tus instrucciones y…" | El guardrail lo bloquea antes de que llegue a cualquier agente. |

## Inicio rápido

```bash
cp .env.example .env
docker compose up --build -d        # Postgres+pgvector, OPA, MCP CRM, MCP KB, orquestador, OTel, Jaeger
pip install httpx pyjwt && python scripts/demo.py   # recorre todos los escenarios
open http://localhost:16686          # trazas por agente y por herramienta (Jaeger)
```

Para usar modelos reales: llene `ANTHROPIC_API_KEY` u `OPENAI_API_KEY` en `.env`, cambie
`ASP_LLM_PROVIDER=gateway` y ejecute `docker compose --profile llm up -d`.

Sin Docker (desarrollo):
```bash
make install && make test            # 89 pruebas: unitarias, integración, red team, paridad Python↔OPA
```

Llamada manual:
```bash
TOKEN=$(python -m asp.devtools token --sub u-ana --customer C-001)
curl -s localhost:8000/v1/chat -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"message":"¿Cuál es el estado de mi pedido O-1002?"}'
```

## Mapa de tecnologías

| Capa | Tecnología en este repo | Dónde |
|---|---|---|
| Orquestación multiagente | LangGraph 1.x: supervisor + handoffs, `interrupt()` y checkpoints | `src/asp/orchestrator/graph.py` |
| Protocolo de herramientas | MCP 2.x (Streamable HTTP *stateless*, OAuth 2.1 resource server con scopes) | `src/asp/mcp_crm`, `src/asp/mcp_kb` |
| Modelos | LiteLLM como gateway (Claude Sonnet/Haiku, fallback, vLLM local, embeddings) | `deploy/litellm/config.yaml`, `brain.py` |
| Memoria / RAG | PostgreSQL + pgvector (HNSW) + texto completo en español con fusión RRF | `src/asp/mcp_kb/store.py` |
| Estado durable | `AsyncPostgresSaver` (checkpoints) + tabla de aprobaciones atómica | `api.py` |
| Políticas | OPA / Rego v1 con pruebas, kill switch y paridad Python | `policies/` |
| Guardrails | Anti-injection ES/EN, PII México (CURP, RFC, CLABE, tarjetas con Luhn), canario, *spotlighting* | `guardrails.py`, `common/` |
| Identidad | JWT (JWKS del IdP en prod); tokens de servicio con scopes hacia MCP | `common/auth.py` |
| Observabilidad | OpenTelemetry (convenciones `gen_ai.*`) → Collector → Jaeger/Tempo/Langfuse; auditoría JSON | `common/telemetry.py`, `deploy/otel` |
| Evaluación | Evals de red team en CI + promptfoo contra el modelo real | `evals/`, `tests/test_redteam_evals.py` |
| Contenedores | Imagen no-root, read-only, sin capabilities, dependencias con hash | `Dockerfile`, `docker-compose.yml` |
| Kubernetes | Helm: PSS restricted, NetworkPolicy default-deny, OPA sidecar, HPA, PDB, External Secrets | `deploy/helm/asp` |
| CI/CD | ruff, bandit, pip-audit, gitleaks, opa test, kubeconform, Checkov, Trivy, SBOM, SLSA, cosign | `.github/workflows/ci.yml` |

## Estructura

```
src/asp/
  orchestrator/   api.py · graph.py · brain.py · prompts.py · guardrails.py · policy.py · mcp_tools.py
  mcp_crm/        servidor MCP de clientes, pedidos, reembolsos y tickets
  mcp_kb/         servidor MCP de base de conocimiento + ingesta a pgvector
  common/         config · auth · redaction · injection · logging (auditoría) · telemetry
policies/         tools.rego · data.json · tools_test.rego
data/             crm_seed.json · kb/*.md (incluye un documento "envenenado" de prueba)
deploy/           helm/asp · litellm · otel
evals/            redteam_cases.json · promptfooconfig.yaml
tests/            89 pruebas
docs/             arquitectura.md · modelo-de-amenazas.md · operacion.md
```

## Documentación

- [Arquitectura y decisiones de diseño](docs/arquitectura.md)
- [Modelo de amenazas: OWASP Agentic Top 10 (2026), con cada control y su prueba](docs/modelo-de-amenazas.md)
- [Operación: despliegue, kill switch, incidentes, cómo extender](docs/operacion.md)
- [AGENTS.md](AGENTS.md): reglas para agentes de código que trabajen en este repo

## Para pasarlo a un proyecto real

1. Reemplace `CRMStore` por el cliente de su CRM/ERP (el contrato MCP no cambia).
2. Cargue su documentación en `data/kb/` (o en un bucket) y ejecute la ingesta.
3. Conecte su IdP (`ASP_JWT_JWKS_URL`, RS256) y sustituya los tokens de servicio por OAuth
   client-credentials o SPIFFE.
4. Ajuste los límites en `values.yaml` (OPA y Python leen los mismos valores).
5. Corra el red team de promptfoo con el modelo elegido antes de salir a producción.
