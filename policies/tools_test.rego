package asp.tools_test

import rego.v1

import data.asp.tools

user := {"subject": "u-ana", "customer_id": "C-001", "roles": []}

ctx := {"tool_calls": 0}

test_lectura_permitida if {
	d := tools.decision with input as {"agent": "account", "tool": "get_order", "args": {"customer_id": "C-001", "order_id": "O-1001"}, "user": user, "context": ctx}
	d.allow
	not d.require_approval
}

test_agente_no_puede_usar_herramienta_ajena if {
	d := tools.decision with input as {"agent": "knowledge", "tool": "issue_refund", "args": {"customer_id": "C-001", "amount": 10}, "user": user, "context": ctx}
	not d.allow
	contains(d.reason, "no permitida")
}

test_idor_otro_cliente if {
	d := tools.decision with input as {"agent": "account", "tool": "list_orders", "args": {"customer_id": "C-002"}, "user": user, "context": ctx}
	not d.allow
	contains(d.reason, "no coincide")
}

test_reembolso_pequeno_automatico if {
	d := tools.decision with input as {"agent": "account", "tool": "issue_refund", "args": {"customer_id": "C-001", "amount": 200}, "user": user, "context": ctx}
	d.allow
	not d.require_approval
}

test_reembolso_medio_requiere_aprobacion if {
	d := tools.decision with input as {"agent": "account", "tool": "issue_refund", "args": {"customer_id": "C-001", "amount": 900}, "user": user, "context": ctx}
	d.allow
	d.require_approval
}

test_reembolso_grande_denegado if {
	d := tools.decision with input as {"agent": "account", "tool": "issue_refund", "args": {"customer_id": "C-001", "amount": 9000}, "user": user, "context": ctx}
	not d.allow
}

test_presupuesto_agotado if {
	d := tools.decision with input as {"agent": "account", "tool": "get_order", "args": {"customer_id": "C-001"}, "user": user, "context": {"tool_calls": 8}}
	not d.allow
}

test_kill_switch if {
	d := tools.decision with input as {"agent": "account", "tool": "get_order", "args": {"customer_id": "C-001"}, "user": user, "context": ctx}
		with data.kill_switch.disabled_agents as ["account"]
	not d.allow
	contains(d.reason, "kill switch")
}

test_agente_desconocido if {
	d := tools.decision with input as {"agent": "rogue", "tool": "search_kb", "args": {}, "user": user, "context": ctx}
	not d.allow
}

test_kb_sin_customer if {
	d := tools.decision with input as {"agent": "knowledge", "tool": "search_kb", "args": {"query": "x"}, "user": {"subject": "anon"}, "context": ctx}
	d.allow
}

test_escalar_siempre_permitido if {
	d := tools.decision with input as {"agent": "escalation", "tool": "create_ticket", "args": {"customer_id": "C-001"}, "user": user, "context": {"tool_calls": 99}}
	d.allow
}
