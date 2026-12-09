"""Servidor MCP del CRM: clientes, pedidos, reembolsos y tickets.

En un proyecto real este servidor es un *adaptador* delante de su CRM/ERP (Salesforce,
Zendesk, HubSpot, SAP...). Aquí usa datos semilla en memoria para que todo corra local.

Defensa en profundidad: aunque el orquestador ya aplica políticas OPA, este servidor vuelve
a validar scopes, pertenencia del pedido y límites de monto. Nunca confíe solo en el agente.
"""

from __future__ import annotations

import copy
import json
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from asp.common.config import Settings, get_settings
from asp.common.logging import audit
from asp.common.mcp_security import ScopeGuard, build_mcp_server, http_app

CustomerId = Field(pattern=r"^C-\d{3,6}$", description="ID del cliente, p. ej. C-001")
OrderId = Field(pattern=r"^O-\d{3,6}$", description="ID del pedido, p. ej. O-1001")


class Customer(BaseModel):
    id: str
    name: str
    plan: str
    status: str
    since: str


class Order(BaseModel):
    id: str
    item: str
    total: float
    currency: str
    status: str
    refunded: float
    delivered_at: str | None = None
    eta: str | None = None


class RefundResult(BaseModel):
    refund_id: str
    order_id: str
    amount: float
    status: Literal["procesado"]
    approval_ref: str | None


class Ticket(BaseModel):
    ticket_id: str
    priority: str
    status: Literal["abierto"]
    queue: str


class CRMStore:
    def __init__(self, seed_path: Path):
        data = json.loads(seed_path.read_text(encoding="utf-8"))
        self.customers: dict[str, dict] = data["customers"]
        self.orders: dict[str, dict] = data["orders"]
        self.refunds: dict[str, dict] = {}  # idempotency_key -> refund
        self.tickets: dict[str, dict] = {}
        self.lock = threading.Lock()

    def owned_order(self, customer_id: str, order_id: str) -> dict:
        order = self.orders.get(order_id)
        # Mismo mensaje para "no existe" y "no es suyo": evita enumeración de pedidos ajenos.
        if not order or order["customer_id"] != customer_id:
            raise ToolError("pedido no encontrado para este cliente")
        return order


def create_server(settings: Settings | None = None, authenticated: bool = True) -> MCPServer:
    settings = settings or get_settings()
    store = CRMStore(Path(settings.crm_seed_path))
    guard = ScopeGuard("crm", allow_in_process=not authenticated)
    mcp = build_mcp_server(
        "crm",
        "Herramientas del CRM de soporte. Todas requieren el customer_id del usuario autenticado.",
        settings,
        authenticated=authenticated,
    )

    @mcp.tool()
    def get_customer(customer_id: str = CustomerId) -> Customer:
        """Obtiene el perfil del cliente (nombre, plan, estado). No devuelve datos de pago."""
        caller = guard.require("crm:read", "get_customer")
        c = store.customers.get(customer_id)
        if not c:
            raise ToolError("cliente no encontrado")
        audit("mcp.tool", server="crm", tool="get_customer", client=caller, customer_id=customer_id)
        return Customer(**{k: c[k] for k in Customer.model_fields})

    @mcp.tool()
    def list_orders(customer_id: str = CustomerId) -> list[Order]:
        """Lista los pedidos del cliente con su estado y monto."""
        caller = guard.require("crm:read", "list_orders")
        audit("mcp.tool", server="crm", tool="list_orders", client=caller, customer_id=customer_id)
        return [
            Order(**{k: v for k, v in o.items() if k in Order.model_fields})
            for o in store.orders.values()
            if o["customer_id"] == customer_id
        ]

    @mcp.tool()
    def get_order(customer_id: str = CustomerId, order_id: str = OrderId) -> Order:
        """Detalle de un pedido del cliente (estado, entrega, monto reembolsado)."""
        caller = guard.require("crm:read", "get_order")
        o = store.owned_order(customer_id, order_id)
        audit("mcp.tool", server="crm", tool="get_order", client=caller, customer_id=customer_id)
        return Order(**{k: v for k, v in o.items() if k in Order.model_fields})

    @mcp.tool()
    def issue_refund(
        customer_id: str = CustomerId,
        order_id: str = OrderId,
        amount: float = Field(gt=0, description="Monto a reembolsar en la moneda del pedido"),
        reason: str = Field(min_length=3, max_length=300),
        idempotency_key: str = Field(min_length=8, max_length=64),
        approval_ref: str | None = Field(default=None, description="Referencia de aprobación humana"),
    ) -> RefundResult:
        """Emite un reembolso parcial o total de un pedido entregado. Montos altos requieren aprobación."""
        caller = guard.require("crm:write", "issue_refund")
        with store.lock:
            if idempotency_key in store.refunds:  # reintentos seguros, sin doble cobro
                return RefundResult(**store.refunds[idempotency_key])
            o = store.owned_order(customer_id, order_id)
            if o["status"] != "entregado":
                raise ToolError("solo se pueden reembolsar pedidos entregados")
            if amount > settings.refund_hard_limit:
                raise ToolError("monto excede el límite operativo; requiere proceso manual")
            if amount > settings.refund_auto_approve_limit and not approval_ref:
                raise ToolError("monto requiere aprobación humana (approval_ref)")
            if amount > round(o["total"] - o["refunded"], 2):
                raise ToolError("monto mayor al saldo reembolsable del pedido")
            o["refunded"] = round(o["refunded"] + amount, 2)
            refund = {
                "refund_id": f"R-{uuid.uuid4().hex[:8]}",
                "order_id": order_id,
                "amount": amount,
                "status": "procesado",
                "approval_ref": approval_ref,
            }
            store.refunds[idempotency_key] = copy.deepcopy(refund)
        audit(
            "mcp.refund",
            server="crm",
            client=caller,
            customer_id=customer_id,
            order_id=order_id,
            amount=amount,
            approval_ref=approval_ref,
        )
        return RefundResult(**refund)

    @mcp.tool()
    def create_ticket(
        customer_id: str = CustomerId,
        summary: str = Field(min_length=5, max_length=1000),
        priority: Literal["baja", "media", "alta", "urgente"] = "media",
    ) -> Ticket:
        """Crea un ticket para que un agente humano atienda el caso."""
        caller = guard.require("tickets:write", "create_ticket")
        ticket = {
            "ticket_id": f"T-{uuid.uuid4().hex[:8]}",
            "customer_id": customer_id,
            "summary": summary,
            "priority": priority,
            "status": "abierto",
            "queue": "soporte-n2" if priority in ("alta", "urgente") else "soporte-n1",
            "created_at": datetime.now(UTC).isoformat(),
        }
        store.tickets[ticket["ticket_id"]] = ticket
        audit("mcp.ticket", server="crm", client=caller, customer_id=customer_id, priority=priority)
        return Ticket(**{k: ticket[k] for k in Ticket.model_fields})

    mcp.store = store  # type: ignore[attr-defined]  # acceso para pruebas
    return mcp


def app():
    from asp.common.logging import setup_logging
    from asp.common.telemetry import setup_tracing

    settings = get_settings()
    setup_logging(settings.log_level)
    setup_tracing("asp-mcp-crm", settings.otel_exporter_otlp_endpoint)
    return http_app(create_server(settings), settings)
