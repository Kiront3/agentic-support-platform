# Operación (runbook)

## Despliegue en Kubernetes

```bash
# 1. Namespace con Pod Security "restricted"
kubectl create ns soporte
kubectl label ns soporte pod-security.kubernetes.io/enforce=restricted

# 2. Secretos (o External Secrets: --set externalSecrets.enabled=true)
kubectl -n soporte create secret generic asp-secrets \
  --from-literal=ASP_DATABASE_URL='postgresql://asp:***@pg.interno:5432/asp' \
  --from-literal=ASP_LLM_API_KEY='sk-litellm-***' \
  --from-literal=ASP_MCP_SERVICE_TOKEN='***' \
  --from-literal=ASP_MCP_ACCEPTED_TOKENS='***:orchestrator:crm:read,crm:write,tickets:write,kb:read'

# 3. Instalar (imagen firmada, por digest)
helm upgrade --install asp deploy/helm/asp -n soporte \
  --set image.repository=ghcr.io/su-org/asp --set image.digest=sha256:... \
  --set orchestrator.ingress.host=soporte-api.su-dominio.com
```

Requisitos externos: PostgreSQL 16+ con la extensión `vector` (RDS, Cloud SQL, Azure Flexible Server o
CloudNativePG), LiteLLM (chart oficial) y un OTel Collector. Ajuste `networkPolicy.*` a sus CIDR y
namespaces.

**Publicar una imagen**: el pipeline construye y escanea en cada push, pero solo publica en GHCR
(con SBOM, provenance y firma) cuando se crea un tag: `git tag v0.1.0 && git push origin v0.1.0`.

**Verificar la firma** antes de desplegar (o haga cumplir la verificación con Kyverno o Sigstore Policy Controller):
```bash
cosign verify ghcr.io/su-org/asp@sha256:... \
  --certificate-identity-regexp 'https://github.com/su-org/.*' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## Incidentes

| Situación | Acción inmediata |
|---|---|
| Un agente actúa de forma anómala | **Kill switch**: `helm upgrade asp ... --reuse-values --set 'killSwitch.disabledAgents={account}'`. OPA recarga en menos de 1 minuto y las solicitudes se canalizan a humanos. |
| Sospecha de fuga de credenciales del LLM | Revocar la llave virtual en LiteLLM (`/key/delete`) y rotar el secret; el resto sigue operando con fallback. |
| Inyección detectada en la base de conocimiento | Revise los eventos `kb.quarantine` y `guard.retrieved_dropped`, corrija la fuente y reejecute el Job `kb-ingest`. |
| Costos disparados | Presupuestos por llave en LiteLLM; baje `limits.maxToolCallsPerTurn` y `rateLimitPerMinute`. |
| OPA caído | El sistema **falla cerrado**: niega herramientas y escala a humanos. Revise el sidecar `opa`. |

## Auditoría

Todos los eventos de seguridad salen como JSON con `"audit": true`. Los argumentos se registran
solo como hash (`args_sha256`). Eventos clave: `policy.decision`, `hitl.requested`, `hitl.resolved`,
`hitl.decision`, `guard.input_blocked`, `guard.output_blocked`, `guard.pii_redacted`, `kb.quarantine`,
`mcp.refund`, `mcp.scope_denied`, `graph.route`, `graph.hop_limit`. Envíelos a su SIEM (Sentinel,
Splunk, Elastic, Chronicle) con alertas sobre `guard.output_blocked` (posible fuga de prompt) y
picos de `policy.decision` con resultado `deny`.

## Extender la plataforma

**Agregar una herramienta**: impleméntela en un servidor MCP (con `guard.require(scope)` y
validaciones de negocio) → regístrela en `AGENT_TOOLS` y en `tools.rego` → agregue casos a
`tests/test_policy.py` → `make helm-sync && make test`.

**Agregar un agente**: cree el nodo en `graph.py` y agréguelo a `RouteDecision.agent`, al prompt del
supervisor y a `agent_tools` en la política. Agregue casos al dataset de red team.

**Cambiar de modelo**: edite `deploy/litellm/config.yaml` (los alias `supervisor` y `worker`). Corra
las evals con `ASP_LLM_PROVIDER=gateway` y el red team de promptfoo antes de promover a producción.

**Conectar el CRM real**: reemplace `CRMStore` en `mcp_crm/server.py` por un cliente de su API
(Salesforce, Zendesk, HubSpot, SAP), conservando las validaciones de pertenencia, límites e idempotencia.
