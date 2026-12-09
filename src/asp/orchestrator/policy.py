"""Motor de políticas para llamadas a herramientas.

- `opa`: consulta OPA (policies/tools.rego). Es la opción de producción: las políticas se
  versionan, se prueban (`opa test`) y se cambian sin redeploy (kill switch vía API de OPA).
- `local`: réplica en Python de la misma lógica para desarrollo y tests sin OPA.

En ambos casos el sistema FALLA CERRADO: si OPA no responde, la acción se deniega.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from asp.common.config import Settings
from asp.common.logging import audit

AGENT_TOOLS: dict[str, set[str]] = {
    "knowledge": {"search_kb"},
    "account": {"get_customer", "list_orders", "get_order", "issue_refund"},
    "escalation": {"create_ticket"},
}
CUSTOMER_SCOPED = {"get_customer", "list_orders", "get_order", "issue_refund", "create_ticket"}


@dataclass(frozen=True)
class Decision:
    allow: bool
    require_approval: bool
    reason: str

    @property
    def outcome(self) -> str:
        return "approval_required" if self.allow and self.require_approval else "allow" if self.allow else "deny"


class PolicyEngine:
    def __init__(self, settings: Settings, disabled_agents: set[str] | None = None):
        self.settings = settings
        self.disabled_agents = disabled_agents if disabled_agents is not None else set(settings.disabled_agents)
        self._client = httpx.AsyncClient(timeout=settings.opa_timeout_s) if settings.policy_engine == "opa" else None

    async def decide(self, *, agent: str, tool: str, args: dict[str, Any], user: dict, context: dict) -> Decision:
        payload = {"agent": agent, "tool": tool, "args": args, "user": user, "context": context}
        if self._client is not None:
            decision = await self._decide_opa(payload)
        else:
            decision = self._decide_local(payload)
        audit(
            "policy.decision",
            actor=user.get("subject"),
            agent=agent,
            tool=tool,
            args=args,
            decision=decision.outcome,
            reason=decision.reason,
            thread_id=context.get("thread_id"),
        )
        return decision

    async def _decide_opa(self, payload: dict) -> Decision:
        try:
            r = await self._client.post(self.settings.opa_url, json={"input": payload})  # type: ignore[union-attr]
            r.raise_for_status()
            result = r.json().get("result")
            if not isinstance(result, dict):
                return Decision(False, False, "política sin resultado (falla cerrada)")
            return Decision(bool(result.get("allow")), bool(result.get("require_approval")), str(result.get("reason")))
        except httpx.HTTPError as exc:
            return Decision(False, False, f"motor de políticas no disponible (falla cerrada): {type(exc).__name__}")

    def _decide_local(self, p: dict) -> Decision:
        s = self.settings
        agent, tool, args, user, ctx = p["agent"], p["tool"], p["args"], p["user"], p["context"]
        reasons: list[str] = []
        if agent in self.disabled_agents:
            reasons.append("agente deshabilitado por kill switch")
        if tool not in AGENT_TOOLS.get(agent, set()):
            reasons.append("herramienta no permitida para este agente")
        if tool in CUSTOMER_SCOPED:
            if not user.get("customer_id"):
                reasons.append("usuario sin customer_id")
            elif args.get("customer_id") != user.get("customer_id"):
                reasons.append("customer_id no coincide con el usuario autenticado")
        if tool == "issue_refund":
            amount = float(args.get("amount") or 0)
            if amount > s.refund_hard_limit:
                reasons.append("monto excede el límite operativo")
            if amount <= 0:
                reasons.append("monto inválido")
        # Escalar a un humano siempre está permitido (salida segura al agotar el presupuesto).
        if tool != "create_ticket" and ctx.get("tool_calls", 0) >= s.max_tool_calls_per_turn:
            reasons.append("presupuesto de llamadas a herramientas agotado")
        if reasons:
            return Decision(False, False, "; ".join(sorted(reasons)))
        if tool == "issue_refund" and float(args.get("amount") or 0) > s.refund_auto_approve_limit:
            return Decision(True, True, "requiere aprobación de un supervisor humano")
        return Decision(True, False, "permitido")
