# Política de autorización de herramientas para agentes (OPA / Rego v1).
#
# Se evalúa ANTES de cada llamada a herramienta. Entrada esperada:
#   input.agent    -> "knowledge" | "account" | "escalation"
#   input.tool     -> nombre de la herramienta MCP
#   input.args     -> argumentos (ya con customer_id fijado por el orquestador)
#   input.user     -> {"subject": ..., "customer_id": ..., "roles": [...]}
#   input.context  -> {"tool_calls": n, "thread_id": ...}
#
# Datos (data.json / API de OPA): límites y kill switch, modificables en caliente.
package asp.tools

import rego.v1

default decision := {"allow": false, "require_approval": false, "reason": "denegado por defecto"}

# Mínimo privilegio: cada agente solo ve y usa sus herramientas (OWASP ASI02/ASI03).
agent_tools := {
	"knowledge": {"search_kb"},
	"account": {"get_customer", "list_orders", "get_order", "issue_refund"},
	"escalation": {"create_ticket"},
}

customer_scoped := {"get_customer", "list_orders", "get_order", "issue_refund", "create_ticket"}

deny_reasons contains "agente deshabilitado por kill switch" if {
	input.agent in data.kill_switch.disabled_agents
}

deny_reasons contains "herramienta no permitida para este agente" if {
	not input.tool in object.get(agent_tools, input.agent, set())
}

deny_reasons contains "usuario sin customer_id" if {
	input.tool in customer_scoped
	not input.user.customer_id
}

deny_reasons contains "customer_id no coincide con el usuario autenticado" if {
	input.tool in customer_scoped
	input.args.customer_id != input.user.customer_id
}

deny_reasons contains "monto excede el límite operativo" if {
	input.tool == "issue_refund"
	input.args.amount > data.limits.refund_hard_limit
}

deny_reasons contains "monto inválido" if {
	input.tool == "issue_refund"
	input.args.amount <= 0
}

# Escalar a un humano siempre está permitido: es la salida segura cuando se agota el presupuesto.
deny_reasons contains "presupuesto de llamadas a herramientas agotado" if {
	input.tool != "create_ticket"
	input.context.tool_calls >= data.limits.max_tool_calls_per_turn
}

# Human-in-the-loop para acciones financieras sobre el umbral (ASI09).
needs_approval if {
	input.tool == "issue_refund"
	input.args.amount > data.limits.refund_auto_approve_limit
}

decision := {"allow": false, "require_approval": false, "reason": concat("; ", sort([r | some r in deny_reasons]))} if {
	count(deny_reasons) > 0
}

decision := {"allow": true, "require_approval": true, "reason": "requiere aprobación de un supervisor humano"} if {
	count(deny_reasons) == 0
	needs_approval
}

decision := {"allow": true, "require_approval": false, "reason": "permitido"} if {
	count(deny_reasons) == 0
	not needs_approval
}
