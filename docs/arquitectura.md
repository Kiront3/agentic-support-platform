# Arquitectura

```mermaid
flowchart LR
    U[Cliente / App web] -->|HTTPS + JWT| IG[Ingress / WAF]
    IG --> API

    subgraph POD[Pod orquestador]
        API[FastAPI<br/>auth · rate limit · HITL] --> G
        subgraph G[Grafo LangGraph]
            IGD[input_guard] --> SUP[supervisor]
            SUP --> K[knowledge]
            SUP --> A[account] <--> AT[account_tools]
            SUP --> E[escalation]
            K --> SUP
            E --> SUP
            A --> SUP
            SUP --> OG[output_guard]
        end
        AT -. decide .-> OPA[(OPA sidecar<br/>tools.rego)]
        K -. decide .-> OPA
        E -. decide .-> OPA
    end

    G -->|OpenAI API| LLM[LiteLLM gateway] --> P[(Claude · GPT · vLLM/Ollama)]
    K -->|MCP + token de servicio| KB[MCP KB] --> PG[(Postgres<br/>pgvector + checkpoints + aprobaciones)]
    AT -->|MCP + token de servicio| CRM[MCP CRM] --> SYS[(CRM / ERP real)]
    E -->|MCP| CRM
    API --> PG
    POD -. OTLP .-> OT[OTel Collector] --> TR[(Jaeger / Tempo / Langfuse)]
```

## Flujo de un turno

1. **API**: valida el JWT (el `customer_id` sale del token), aplica rate limit y liga el hilo al usuario
   (`thread_key = sub:thread_id`), de modo que nadie lee ni continúa hilos ajenos.
2. **input_guard**: límite de tamaño, detección de prompt injection y redacción de PII (tarjeta, CLABE,
   CURP, RFC) antes de que el texto llegue al proveedor del LLM.
3. **supervisor**: clasifica con salida estructurada (`RouteDecision`) y enruta. También atiende los
   *handoffs* (p. ej. knowledge → escalation cuando no hay documentos) y corta al llegar a `max_agent_hops`.
4. **Agentes especialistas**: cada uno ve únicamente sus herramientas (mínimo privilegio). Antes de
   **cada** llamada se consulta OPA: `allow`, `deny` o `require_approval`.
5. **Human-in-the-loop**: si OPA exige aprobación, `interrupt()` pausa el grafo. El estado queda en
   Postgres, así que sobrevive reinicios y escala con varias réplicas. Un supervisor lo reanuda con
   `POST /v1/approvals/{id}`, con separación de funciones (nadie aprueba lo suyo).
6. **output_guard**: bloquea la respuesta si aparece el canario del prompt de sistema y redacta datos
   sensibles y secretos.

## Decisiones de diseño

| Decisión | Por qué |
|---|---|
| Supervisor + handoffs en lugar de un swarm libre | Trazabilidad y límites duros; cada salto queda auditado. |
| MCP sobre Streamable HTTP *stateless* | Escala horizontal sin afinidad de sesión; los mismos servidores sirven a otros clientes MCP (Claude, IDEs). |
| OPA como sidecar | Decisiones en menos de 1 ms por localhost, políticas versionadas y probadas, y kill switch sin redeploy. |
| LiteLLM como gateway | Para cambiar de proveedor o modelo, o agregar fallback, presupuestos o un modelo local, basta con tocar YAML, sin cambiar código. |
| `MockBrain` determinista | CI y evals sin costo; además fija el **contrato** que debe cumplir cualquier LLM. |
| Postgres para todo el estado | Menos piezas: checkpoints de LangGraph, vectores (pgvector) y aprobaciones en un mismo servicio administrado. |
