"""Servidor MCP de la base de conocimiento (RAG)."""

from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field

from asp.common.config import Settings, get_settings
from asp.common.mcp_security import ScopeGuard, build_mcp_server, http_app
from asp.mcp_kb.store import KBStore, build_store


class KBResult(BaseModel):
    id: str
    title: str
    section: str
    content: str
    source: str
    score: float


def create_server(
    settings: Settings | None = None, authenticated: bool = True, store: KBStore | None = None
) -> MCPServer:
    settings = settings or get_settings()
    store = store or build_store(settings)
    guard = ScopeGuard("kb", allow_in_process=not authenticated)
    mcp = build_mcp_server(
        "kb", "Búsqueda en la base de conocimiento oficial de soporte.", settings, authenticated=authenticated
    )

    @mcp.tool()
    def search_kb(
        query: Annotated[str, Field(min_length=2, max_length=500, description="Pregunta o palabras clave")],
        k: Annotated[int, Field(ge=1, le=8)] = 3,
    ) -> list[KBResult]:
        """Busca artículos de ayuda relevantes. Devuelve fragmentos con su fuente (oficial/comunidad)."""
        guard.require("kb:read", "search_kb")
        return [KBResult(**c.public()) for c in store.search(query, k)]

    return mcp


def app():
    from asp.common.logging import setup_logging
    from asp.common.telemetry import setup_tracing

    settings = get_settings()
    setup_logging(settings.log_level)
    setup_tracing("asp-mcp-kb", settings.otel_exporter_otlp_endpoint)
    return http_app(create_server(settings), settings)
