"""Valida el cableado con un LLM real (formato OpenAI vía LiteLLM) usando un transporte HTTP simulado."""

import json

import httpx
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from asp.orchestrator.brain import GatewayBrain


def fake_openai(handler):
    def _respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        message = handler(body)
        return httpx.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": body["model"],
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(_respond))


def tool_call(name, args):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}],
    }


async def test_supervisor_usa_salida_estructurada(settings):
    seen = {}

    def handler(body):
        seen.update(body)
        return tool_call("RouteDecision", {"agent": "account", "reason": "pregunta por su pedido"})

    brain = GatewayBrain(
        settings.model_copy(update={"llm_provider": "gateway"}), http_async_client=fake_openai(handler)
    )
    d = await brain.route([HumanMessage("¿dónde está mi pedido O-1001?")])
    assert d.agent == "account"
    assert seen["model"] == "supervisor" and seen["tools"][0]["function"]["name"] == "RouteDecision"
    assert seen["messages"][0]["role"] == "system" and "SUPERVISOR" in seen["messages"][0]["content"]


async def test_agente_de_cuenta_recibe_solo_sus_herramientas_y_el_ciclo_actual(settings):
    seen = {}

    def handler(body):
        seen.update(body)
        return tool_call("get_order", {"order_id": "O-1001"})

    brain = GatewayBrain(
        settings.model_copy(update={"llm_provider": "gateway"}), http_async_client=fake_openai(handler)
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_order",
                "description": "d",
                "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}},
            },
        }
    ]
    history = [
        HumanMessage("hola"),
        AIMessage("¡Hola!"),
        HumanMessage("estado de O-1001"),
        AIMessage("", tool_calls=[{"id": "c0", "name": "get_order", "args": {"order_id": "O-1001"}}]),
        ToolMessage('{"status": "entregado"}', tool_call_id="c0"),
    ]
    msg = await brain.account_step(history, tools)
    assert msg.tool_calls[0]["name"] == "get_order"
    assert [t["function"]["name"] for t in seen["tools"]] == ["get_order"]
    roles = [m["role"] for m in seen["messages"]]
    assert roles == ["system", "user", "assistant", "user", "assistant", "tool"]
