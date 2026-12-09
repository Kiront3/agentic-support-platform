"""Cliente MCP del orquestador: descubre herramientas y las expone a cada agente con mínimo privilegio.

Puntos de seguridad:
- El orquestador se autentica ante cada servidor MCP con su propio token de servicio (scopes).
- Los argumentos sensibles (customer_id, idempotency_key, approval_ref) se OCULTAN del esquema
  que ve el modelo y los fija el sistema: el LLM no puede elegir a qué cliente afectar.
- Las descripciones de herramientas de terceros se escanean (tool poisoning, ASI04).
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from asp.common.injection import detect_injection
from asp.common.logging import audit
from asp.common.telemetry import span

SYSTEM_PINNED_ARGS = {"customer_id", "idempotency_key", "approval_ref"}


class ToolCallError(Exception):
    pass


@dataclass
class ToolSpec:
    name: str
    server: str
    description: str
    input_schema: dict[str, Any]

    def for_model(self) -> dict[str, Any]:
        """Esquema OpenAI-compatible sin los argumentos que fija el sistema."""
        schema = copy.deepcopy(self.input_schema)
        props = schema.get("properties", {})
        for arg in SYSTEM_PINNED_ARGS:
            props.pop(arg, None)
        schema["required"] = [r for r in schema.get("required", []) if r not in SYSTEM_PINNED_ARGS]
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": schema},
        }


class MCPToolbox:
    """`servers` mapea nombre → URL (Streamable HTTP) o instancia MCPServer (tests en memoria)."""

    def __init__(
        self, servers: dict[str, Any], service_token: str | None = None, timeout_s: float = 20.0, transport: Any = None
    ):
        self.servers = servers
        self.transport = transport  # tests: httpx2.ASGITransport
        self.service_token = service_token
        self.timeout_s = timeout_s
        self.tools: dict[str, ToolSpec] = {}

    def _client(self, target: Any, http: httpx2.AsyncClient | None) -> Client:
        if isinstance(target, str):
            return Client(streamable_http_client(target, http_client=http), read_timeout_seconds=self.timeout_s)
        return Client(target)

    def _http(self) -> httpx2.AsyncClient:
        headers = {"Authorization": f"Bearer {self.service_token}"} if self.service_token else {}
        return httpx2.AsyncClient(headers=headers, timeout=self.timeout_s, transport=self.transport)

    async def discover(self) -> dict[str, ToolSpec]:
        for server, target in self.servers.items():
            async with self._http() as http, self._client(target, http) as client:
                result = await client.list_tools()
            for t in result.tools:
                verdict = detect_injection(t.description or "")
                if verdict.is_suspicious:
                    audit("mcp.tool_rejected", server=server, tool=t.name, reason="tool_poisoning", score=verdict.score)
                    continue
                self.tools[t.name] = ToolSpec(t.name, server, t.description or "", t.input_schema)
        return self.tools

    def schemas_for(self, allowed: set[str]) -> list[dict[str, Any]]:
        return [spec.for_model() for name, spec in self.tools.items() if name in allowed]

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        spec = self.tools.get(tool)
        if spec is None:
            raise ToolCallError(f"herramienta desconocida: {tool}")
        with span("mcp.tool_call", **{"gen_ai.tool.name": tool, "mcp.server": spec.server}):
            async with self._http() as http, self._client(self.servers[spec.server], http) as client:
                result = await client.call_tool(tool, args)
        text = "\n".join(getattr(c, "text", "") for c in result.content or [])
        if result.is_error:
            raise ToolCallError(re.sub(r"^Error executing tool \w+:\s*", "", text) or "error en la herramienta")
        if result.structured_content is not None:
            sc = result.structured_content
            return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
