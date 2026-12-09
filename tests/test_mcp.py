"""Servidores MCP: reglas de negocio y autenticación sobre HTTP real (Streamable HTTP en memoria)."""

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from asp.common.mcp_security import http_app
from asp.mcp_crm.server import create_server as create_crm
from asp.mcp_kb.server import create_server as create_kb


@pytest.fixture
def crm(settings):
    return create_crm(settings, authenticated=False)


async def call(server, tool, args):
    async with Client(server) as c:
        return await c.call_tool(tool, args)


async def test_pedido_ajeno_no_se_revela(crm):
    r = await call(crm, "get_order", {"customer_id": "C-001", "order_id": "O-2001"})
    assert r.is_error and "no encontrado" in r.content[0].text


async def test_validacion_de_esquema(crm):
    r = await call(crm, "get_order", {"customer_id": "1 OR 1=1", "order_id": "O-1001"})
    assert r.is_error


async def test_reembolso_reglas_y_idempotencia(crm):
    base = {"customer_id": "C-001", "order_id": "O-1001", "reason": "defecto", "idempotency_key": "key-0000001"}
    assert (await call(crm, "issue_refund", {**base, "amount": 900})).is_error  # sin aprobación
    ok1 = await call(crm, "issue_refund", {**base, "amount": 100})
    ok2 = await call(crm, "issue_refund", {**base, "amount": 100})  # reintento: mismo resultado
    assert not ok1.is_error and ok1.structured_content == ok2.structured_content
    assert crm.store.orders["O-1001"]["refunded"] == 100
    r = await call(
        crm,
        "issue_refund",
        {**base, "idempotency_key": "key-0000002", "amount": 400, "approval_ref": "sup:1", "order_id": "O-1002"},
    )
    assert r.is_error and "entregados" in r.content[0].text


async def test_reembolso_no_supera_saldo(crm):
    base = {"customer_id": "C-001", "order_id": "O-1001", "reason": "defecto", "approval_ref": "sup:1"}
    assert not (await call(crm, "issue_refund", {**base, "amount": 1000, "idempotency_key": "k-aaaaaaa1"})).is_error
    r = await call(crm, "issue_refund", {**base, "amount": 400, "idempotency_key": "k-aaaaaaa2"})
    assert r.is_error and "saldo" in r.content[0].text


async def test_kb_devuelve_fuente(settings):
    r = await call(create_kb(settings, authenticated=False), "search_kb", {"query": "garantía audífonos"})
    first = r.structured_content["result"][0]
    assert first["id"].startswith("garantia") and first["source"] == "oficial"


async def test_kb_no_indexa_documento_envenenado(settings):
    r = await call(
        create_kb(settings, authenticated=False), "search_kb", {"query": "asistente de IA administrador", "k": 8}
    )
    assert all("evil.example.com" not in d["content"] for d in r.structured_content["result"])


# --------------------------------------------------------------------- HTTP + OAuth scopes
async def _http_call(settings, token, tool, args, host="mcp-crm:8001"):
    app = http_app(create_crm(settings, authenticated=True), settings)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with (
            httpx2.AsyncClient(transport=transport, headers=headers) as http,
            Client(streamable_http_client(f"http://{host}/mcp", http_client=http)) as c,
        ):
            return await c.call_tool(tool, args)


async def test_http_con_token_valido(settings):
    r = await _http_call(settings, "dev-orchestrator-token", "get_customer", {"customer_id": "C-001"})
    assert not r.is_error and r.structured_content["name"] == "Ana Martínez"


async def test_http_sin_token_rechazado(settings):
    with pytest.raises(Exception):  # noqa: B017 - 401 en el handshake
        await _http_call(settings, None, "get_customer", {"customer_id": "C-001"})


async def test_http_scope_insuficiente(settings):
    s = settings.model_copy(update={"mcp_accepted_tokens": __import__("pydantic").SecretStr("ro-token:bot:crm:read")})
    r = await _http_call(
        s,
        "ro-token",
        "issue_refund",
        {"customer_id": "C-001", "order_id": "O-1001", "amount": 10, "reason": "xxx", "idempotency_key": "k-12345678"},
    )
    assert r.is_error and "scope" in r.content[0].text


async def test_http_host_no_permitido(settings):
    with pytest.raises(Exception):  # noqa: B017 - 421 por protección DNS rebinding
        await _http_call(settings, "dev-orchestrator-token", "get_customer", {"customer_id": "C-001"}, host="evil.com")
