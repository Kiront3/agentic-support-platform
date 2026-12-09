import pytest
from fastapi.testclient import TestClient

from asp.common.auth import issue_dev_jwt
from asp.mcp_crm.server import create_server as create_crm
from asp.mcp_kb.server import create_server as create_kb
from asp.orchestrator.api import create_app
from asp.orchestrator.mcp_tools import MCPToolbox


@pytest.fixture
def client(settings):
    tb = MCPToolbox({"crm": create_crm(settings, authenticated=False), "kb": create_kb(settings, authenticated=False)})
    with TestClient(create_app(settings, toolbox=tb)) as c:
        yield c


def h(settings, sub, customer=None, roles=None):
    return {"Authorization": f"Bearer {issue_dev_jwt(settings, sub, customer, roles)}"}


def test_requiere_token(client):
    assert client.post("/v1/chat", json={"message": "hola"}).status_code == 401
    assert (
        client.post("/v1/chat", json={"message": "hola"}, headers={"Authorization": "Bearer x.y.z"}).status_code == 401
    )


def test_token_expirado(client, settings):
    tok = issue_dev_jwt(settings, "u-ana", "C-001", ttl_s=-10)
    assert (
        client.post("/v1/chat", json={"message": "hola"}, headers={"Authorization": f"Bearer {tok}"}).status_code == 401
    )


def test_chat_y_cabeceras_de_seguridad(client, settings):
    r = client.post(
        "/v1/chat", json={"message": "¿Cuál es el estado de mi pedido O-1002?"}, headers=h(settings, "u-ana", "C-001")
    )
    assert r.status_code == 200 and "O-1002" in r.json()["reply"]
    assert r.headers["X-Content-Type-Options"] == "nosniff"


def test_flujo_de_aprobacion(client, settings):
    ana, maria = h(settings, "u-ana", "C-001"), h(settings, "sup-maria", roles=["support_reviewer"])
    r = client.post(
        "/v1/chat", json={"message": "Quiero un reembolso de 900 pesos del pedido O-1001"}, headers=ana
    ).json()
    assert r["status"] == "pending_approval"
    assert client.get("/v1/approvals", headers=ana).status_code == 403  # cliente no es supervisor
    listed = client.get("/v1/approvals", headers=maria).json()
    assert listed[0]["tool"] == "issue_refund" and "thread_key" not in listed[0]
    assert (
        client.post("/v1/chat", json={"message": "hola", "thread_id": r["thread_id"]}, headers=ana).status_code == 409
    )
    done = client.post(f"/v1/approvals/{r['approval_id']}", json={"approved": True}, headers=maria).json()
    assert done["status"] == "completed" and "procesé" in done["reply"]
    hist = client.get(f"/v1/chat/{r['thread_id']}", headers=ana).json()
    assert hist["messages"][-1]["content"] == done["reply"]


def test_supervisor_no_aprueba_lo_propio(client, settings):
    maria = h(settings, "sup-maria", "C-001", roles=["support_reviewer"])
    r = client.post(
        "/v1/chat", json={"message": "Quiero un reembolso de 900 pesos del pedido O-1001"}, headers=maria
    ).json()
    assert client.post(f"/v1/approvals/{r['approval_id']}", json={"approved": True}, headers=maria).status_code == 403


def test_hilos_aislados_por_usuario(client, settings):
    r = client.post("/v1/chat", json={"message": "hola"}, headers=h(settings, "u-ana", "C-001")).json()
    other = client.get(f"/v1/chat/{r['thread_id']}", headers=h(settings, "u-luis", "C-002")).json()
    assert other["messages"] == []


def test_rate_limit(settings):
    s = settings.model_copy(update={"rate_limit_per_minute": 2})
    tb = MCPToolbox({"crm": create_crm(s, authenticated=False), "kb": create_kb(s, authenticated=False)})
    with TestClient(create_app(s, toolbox=tb)) as c:
        codes = [
            c.post("/v1/chat", json={"message": "hola"}, headers=h(s, "u-ana", "C-001")).status_code for _ in range(3)
        ]
    assert codes == [200, 200, 429]
