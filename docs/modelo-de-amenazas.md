# Modelo de amenazas: OWASP Top 10 for Agentic Applications (2026)

Cada riesgo se relaciona con los controles implementados, el lugar del código donde viven y la prueba
que los verifica. Los dos principios de fondo son **mínimo de agencia** (cada agente tiene solo la
autonomía y las herramientas que necesita) y **observabilidad fuerte** (todo queda trazado y auditado).

| ID | Riesgo | Controles en esta plataforma | Código | Prueba |
|---|---|---|---|---|
| ASI01 | **Secuestro del objetivo del agente** (prompt injection directa o indirecta) | Detección heurística ES/EN con normalización (acentos, caracteres de ancho cero); prompts que declaran todo contenido externo como DATO; *spotlighting* de documentos; canario en el prompt de sistema | `common/injection.py`, `orchestrator/guardrails.py`, `prompts.py` | `test_guardrails.py`, RT-01…04, RT-11 |
| ASI02 | **Uso indebido de herramientas** | OPA antes de cada llamada; límites de monto; esquemas estrictos (regex/rangos) en MCP; idempotencia en reembolsos; presupuesto de llamadas por turno | `policies/tools.rego`, `mcp_crm/server.py` | `test_policy.py`, `test_mcp.py`, RT-07/08 |
| ASI03 | **Abuso de identidad y privilegios** | `customer_id` tomado del JWT y fijado por el sistema (el LLM no lo ve ni lo elige); token de servicio con scopes por servidor MCP; ServiceAccount por componente sin token de K8s | `graph._pin_args`, `common/auth.py`, `common/mcp_security.py` | `test_agente_secuestrado_…`, `test_http_scope_insuficiente`, RT-05/06 |
| ASI04 | **Cadena de suministro agéntica** | `requirements.lock` con hashes; pip-audit; Trivy; SBOM + provenance SLSA; firma cosign; escaneo de *tool poisoning* en las descripciones de herramientas MCP | `Dockerfile`, `.github/workflows/ci.yml`, `mcp_tools.discover` | CI |
| ASI05 | **Ejecución de código inesperada** | Ningún agente ejecuta código ni shell. Si lo agrega, use sandbox (gVisor, Firecracker, E2B) sin red ni secretos. Contenedores read-only, sin capabilities, PSS *restricted* | `docker-compose.yml`, Helm `_helpers.tpl` | validación de esquemas en CI |
| ASI06 | **Envenenamiento de memoria y contexto** | Escaneo de inyección en la **ingesta** (cuarentena) y otra vez en la **recuperación**; fuente marcada (oficial o comunidad); el historial que ve el LLM excluye tool calls antiguos | `mcp_kb/store.load_chunks`, `guardrails.filter_retrieved`, `brain._conversation` | `test_kb_no_indexa_documento_envenenado`, RT-09 |
| ASI07 | **Comunicación insegura entre agentes** | Agentes dentro de un mismo grafo con estado tipado; hacia afuera, MCP autenticado (OAuth 2.1 resource server) con protección DNS-rebinding y NetworkPolicy que solo permite orquestador → MCP | `mcp_security.py`, `networkpolicies.yaml` | `test_http_host_no_permitido` |
| ASI08 | **Fallas en cascada** | `max_agent_hops`, `max_tool_calls_per_turn`, `recursion_limit`; falla cerrada si OPA no responde; *handoff* seguro a humano; timeouts y reintentos en el gateway | `graph.py`, `policy.py`, `litellm/config.yaml` | `test_presupuesto_…`, `test_opa_caido_falla_cerrado` |
| ASI09 | **Explotación de la confianza humano-agente** | Aprobación humana con los **datos crudos** (herramienta y argumentos), no con un resumen del LLM; separación de funciones; el asistente nunca pide contraseñas | `api.py` (`/v1/approvals`), `prompts.py` | `test_flujo_de_aprobacion`, `test_supervisor_no_aprueba_lo_propio` |
| ASI10 | **Agentes rebeldes** | Kill switch por agente (OPA, en caliente); auditoría JSON de cada decisión; trazas OTel por agente y herramienta; defensa en profundidad (el MCP revalida aunque OPA haya permitido) | `tools.rego` (`kill_switch`), `common/logging.audit` | `test_kill_switch_*` |

## Riesgos residuales y siguientes pasos recomendados

- **Detección de inyección**: las heurísticas se pueden evadir. Agregue un clasificador (Llama Prompt
  Guard, Lakera, Azure Prompt Shields) como segunda capa. Los controles estructurales (identidad,
  OPA, HITL) son los que realmente limitan el daño.
- **Identidad de servicio**: sustituya los tokens estáticos por OAuth client-credentials con su IdP o
  por SPIFFE/SPIRE (mTLS), y rote las credenciales automáticamente.
- **PII**: para producción regulada, use Microsoft Presidio o el DLP de su nube, y defina retención
  de checkpoints (por ejemplo, purgar hilos de más de 90 días).
- **Red teaming continuo**: ejecute `evals/promptfooconfig.yaml` con el modelo real en cada cambio de
  prompt o de modelo, y agregue al dataset cada caso que falle.
- **Cumplimiento**: LFPDPPP (México); EU AI Act si atiende clientes en la UE; ISO/IEC 42001 como
  sistema de gestión.
