"""Grafo multiagente (LangGraph): supervisor + agentes especialistas + guardrails + human-in-the-loop.

    START → input_guard ─┬─(bloqueado)──────────────────────────────┐
                         └→ supervisor ─┬→ knowledge ──┐            │
                                        ├→ account ⇄ account_tools  │
                                        ├→ escalation ─┤            │
                                        └→ (FINISH) ───┴→ output_guard → END

- Los agentes devuelven el control al supervisor; pueden pedir *handoff* (p. ej. knowledge → escalation).
- `account_tools` aplica política OPA a cada llamada y pausa el grafo (interrupt) si requiere
  aprobación humana. El estado queda en el checkpointer (Postgres) y se reanuda con /v1/approvals.
- Límites duros: saltos entre agentes y llamadas a herramientas por turno (ASI08 fallas en cascada).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt

from asp.common.config import Settings
from asp.common.logging import audit
from asp.common.telemetry import span
from asp.orchestrator import guardrails
from asp.orchestrator.brain import Brain, last_human
from asp.orchestrator.mcp_tools import MCPToolbox, ToolCallError
from asp.orchestrator.policy import AGENT_TOOLS, PolicyEngine


def _turn_agents(current: list[str], update: list[str]) -> list[str]:
    """Traza de agentes del turno actual: se reinicia cuando entra un mensaje nuevo (input_guard)."""
    return list(update) if update[:1] == ["input_guard"] else (current or []) + list(update)


class SupportState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    user: dict[str, Any]
    thread_id: str
    next: str
    handoff: str | None
    hops: int
    tool_calls: int
    blocked: bool
    agents: Annotated[list[str], _turn_agents]


def build_graph(settings: Settings, brain: Brain, toolbox: MCPToolbox, policy: PolicyEngine, checkpointer=None):
    # ------------------------------------------------------------------ guardrail de entrada
    async def input_guard(state: SupportState) -> dict:
        msg = state["messages"][-1]
        actor = state["user"].get("subject")
        check = guardrails.check_input(str(msg.content), settings.max_input_chars, actor)
        # Reinicia contadores por turno.
        base = {"hops": 0, "tool_calls": 0, "handoff": None, "agents": ["input_guard"]}
        if not check.allowed:
            return {
                **base,
                "blocked": True,
                "messages": [
                    HumanMessage(id=msg.id, content="[mensaje bloqueado por guardrail]"),
                    AIMessage(content=check.refusal, name="guardrail"),
                ],
            }
        update = {**base, "blocked": False}
        if check.sanitized != msg.content:
            update["messages"] = [HumanMessage(id=msg.id, content=check.sanitized)]
        return update

    # ------------------------------------------------------------------------- supervisor
    async def supervisor(state: SupportState) -> dict:
        hops = state.get("hops", 0)
        last = state["messages"][-1]
        if hops >= settings.max_agent_hops:
            audit("graph.hop_limit", thread_id=state.get("thread_id"), hops=hops)
            return {"next": "FINISH", "agents": ["supervisor"]}
        if state.get("handoff"):
            target = state["handoff"]
            return {"next": target, "handoff": None, "hops": hops + 1, "agents": ["supervisor"]}
        if not isinstance(last, HumanMessage):
            return {"next": "FINISH", "agents": ["supervisor"]}  # un agente ya respondió
        with span("agent.supervisor", **{"gen_ai.agent.name": "supervisor"}):
            decision = await brain.route(state["messages"])
        audit("graph.route", thread_id=state.get("thread_id"), agent=decision.agent, reason=decision.reason)
        update: dict = {"next": decision.agent, "hops": hops + 1, "agents": ["supervisor"]}
        if decision.agent == "FINISH":
            update["messages"] = [
                AIMessage(content=decision.reply or "¿En qué más te puedo ayudar?", name="supervisor")
            ]
        return update

    # -------------------------------------------------------------------- utilidades tools
    def _pin_args(state: SupportState, tool: str, args: dict) -> dict:
        args = {k: v for k, v in args.items() if k not in {"customer_id", "idempotency_key", "approval_ref"}}
        if tool in {"get_customer", "list_orders", "get_order", "issue_refund", "create_ticket"}:
            args["customer_id"] = state["user"].get("customer_id")
        if tool == "issue_refund":
            raw = f"{state.get('thread_id')}|{args.get('order_id')}|{args.get('amount')}"
            args["idempotency_key"] = hashlib.sha256(raw.encode()).hexdigest()[:32]
        return args

    async def _execute(state: SupportState, agent: str, tool: str, args: dict) -> tuple[str, dict]:
        """Política + ejecución para herramientas sin aprobación humana. Devuelve (contenido, args)."""
        args = _pin_args(state, tool, args)
        ctx = {"tool_calls": state.get("tool_calls", 0), "thread_id": state.get("thread_id")}
        decision = await policy.decide(agent=agent, tool=tool, args=args, user=state["user"], context=ctx)
        if not decision.allow:
            return f"DENEGADO: {decision.reason}", args
        try:
            return json.dumps(await toolbox.call(tool, args), ensure_ascii=False, default=str), args
        except ToolCallError as exc:
            return f"ERROR: {exc}", args

    # -------------------------------------------------------------- agente de conocimiento
    async def knowledge(state: SupportState) -> dict:
        question = last_human(state["messages"])
        actor = state["user"].get("subject")
        with span("agent.knowledge", **{"gen_ai.agent.name": "knowledge"}):
            content, _ = await _execute(state, "knowledge", "search_kb", {"query": question[:500], "k": 3})
            docs = json.loads(content) if not content.startswith(("DENEGADO", "ERROR")) else []
            docs = guardrails.filter_retrieved(docs, actor)
            if not docs:
                return {"handoff": "escalation", "tool_calls": state.get("tool_calls", 0) + 1, "agents": ["knowledge"]}
            reply = await brain.answer(question, guardrails.spotlight(docs))
        return {
            "messages": [AIMessage(content=reply, name="knowledge")],
            "tool_calls": state.get("tool_calls", 0) + 1,
            "agents": ["knowledge"],
        }

    # -------------------------------------------------------------------- agente de cuenta
    async def account(state: SupportState) -> dict:
        tools = toolbox.schemas_for(AGENT_TOOLS["account"])  # el modelo solo ve sus herramientas
        with span("agent.account", **{"gen_ai.agent.name": "account"}):
            msg = await brain.account_step(state["messages"], tools)
        msg.name = "account"
        if msg.tool_calls and state.get("tool_calls", 0) >= settings.max_tool_calls_per_turn:
            audit("graph.tool_budget_exhausted", thread_id=state.get("thread_id"))
            msg = AIMessage(content="Necesito canalizar tu caso con un agente para continuar.", name="account")
            return {"messages": [msg], "handoff": "escalation", "agents": ["account"]}
        return {"messages": [msg], "agents": ["account"]}

    async def account_tools(state: SupportState) -> dict:
        """Ejecuta las tool calls del último AIMessage. Fases: decidir → aprobar (interrupt) → ejecutar.

        Al reanudar tras un interrupt, LangGraph re-ejecuta el nodo desde el inicio; por eso
        nada se ejecuta antes de obtener todas las aprobaciones (idempotencia).
        """
        ai: AIMessage = state["messages"][-1]
        used = state.get("tool_calls", 0)
        planned: list[tuple[dict, dict, Any]] = []
        for i, tc in enumerate(ai.tool_calls):
            args = _pin_args(state, tc["name"], tc.get("args") or {})
            ctx = {"tool_calls": used + i, "thread_id": state.get("thread_id")}
            decision = await policy.decide(agent="account", tool=tc["name"], args=args, user=state["user"], context=ctx)
            planned.append((tc, args, decision))

        results: list[ToolMessage] = []
        for tc, args, decision in planned:
            if not decision.allow:
                results.append(
                    ToolMessage(content=f"DENEGADO: {decision.reason}", tool_call_id=tc["id"], name=tc["name"])
                )
                continue
            if decision.require_approval:
                visible = {k: v for k, v in args.items() if k != "idempotency_key"}
                answer = interrupt(
                    {
                        "type": "approval_request",
                        "tool": tc["name"],
                        "args": visible,
                        "reason": decision.reason,
                        "customer_message": last_human(state["messages"])[:500],
                    }
                )
                approved = bool(answer.get("approved")) if isinstance(answer, dict) else False
                reviewer = (answer or {}).get("reviewer", "desconocido") if isinstance(answer, dict) else "desconocido"
                audit(
                    "hitl.decision",
                    thread_id=state.get("thread_id"),
                    tool=tc["name"],
                    approved=approved,
                    reviewer=reviewer,
                    args=args,
                )
                if not approved:
                    results.append(
                        ToolMessage(
                            content="RECHAZADO_POR_SUPERVISOR: solicitud no aprobada",
                            tool_call_id=tc["id"],
                            name=tc["name"],
                        )
                    )
                    continue
                args = {**args, "approval_ref": f"{reviewer}:{uuid.uuid4().hex[:8]}"}
            try:
                content = json.dumps(await toolbox.call(tc["name"], args), ensure_ascii=False, default=str)
            except ToolCallError as exc:
                content = f"ERROR: {exc}"
            results.append(ToolMessage(content=content, tool_call_id=tc["id"], name=tc["name"]))
        return {"messages": results, "tool_calls": used + len(planned)}

    # --------------------------------------------------------------- agente de escalamiento
    async def escalation(state: SupportState) -> dict:
        with span("agent.escalation", **{"gen_ai.agent.name": "escalation"}):
            summary = await brain.escalation(state["messages"])
            safe_summary = guardrails.check_output(summary.summary)
            content, _ = await _execute(
                state, "escalation", "create_ticket", {"summary": safe_summary[:1000], "priority": summary.priority}
            )
        if content.startswith(("DENEGADO", "ERROR")):
            reply = (
                "No pude crear el ticket en este momento. "
                "Por favor intenta de nuevo o llama a nuestra línea de soporte."
            )
        else:
            t = json.loads(content)
            reply = (
                f"Te canalicé con un agente humano. Tu número de ticket es {t['ticket_id']} "
                f"(prioridad {t['priority']}). Te contactaremos pronto."
            )
        return {
            "messages": [AIMessage(content=reply, name="escalation")],
            "tool_calls": state.get("tool_calls", 0) + 1,
            "agents": ["escalation"],
        }

    # ------------------------------------------------------------------ guardrail de salida
    async def output_guard(state: SupportState) -> dict:
        last = state["messages"][-1]
        if not isinstance(last, AIMessage):
            return {"agents": ["output_guard"]}
        safe = guardrails.check_output(str(last.content), state["user"].get("subject"))
        if safe != last.content:
            return {"messages": [AIMessage(id=last.id, content=safe, name=last.name)], "agents": ["output_guard"]}
        return {"agents": ["output_guard"]}

    # ---------------------------------------------------------------------------- aristas
    def after_input(state: SupportState) -> Literal["supervisor", "output_guard"]:
        return "output_guard" if state.get("blocked") else "supervisor"

    def after_supervisor(state: SupportState) -> str:
        return {"FINISH": "output_guard"}.get(state["next"], state["next"])

    def after_account(state: SupportState) -> Literal["account_tools", "supervisor"]:
        last = state["messages"][-1]
        return "account_tools" if isinstance(last, AIMessage) and last.tool_calls else "supervisor"

    g = StateGraph(SupportState)
    for name, fn in [
        ("input_guard", input_guard),
        ("supervisor", supervisor),
        ("knowledge", knowledge),
        ("account", account),
        ("account_tools", account_tools),
        ("escalation", escalation),
        ("output_guard", output_guard),
    ]:
        g.add_node(name, fn)
    g.add_edge(START, "input_guard")
    g.add_conditional_edges("input_guard", after_input)
    g.add_conditional_edges("supervisor", after_supervisor, ["knowledge", "account", "escalation", "output_guard"])
    g.add_edge("knowledge", "supervisor")
    g.add_conditional_edges("account", after_account)
    g.add_edge("account_tools", "account")
    g.add_edge("escalation", "supervisor")
    g.add_edge("output_guard", END)
    return g.compile(checkpointer=checkpointer, name="support-multiagent")
