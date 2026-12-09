"""API HTTP del orquestador (FastAPI).

Endpoints:
  POST /v1/chat                      cliente autenticado envía un mensaje
  GET  /v1/chat/{thread_id}          historial del hilo (solo su dueño)
  GET  /v1/approvals                 supervisores: solicitudes pendientes (HITL)
  POST /v1/approvals/{approval_id}   supervisores: aprobar/rechazar y reanudar el grafo
  GET  /healthz, /readyz             sondas de Kubernetes
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import defaultdict, deque
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, field

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import BaseModel, Field

from asp.common.auth import AuthError, Principal, verify_user_jwt
from asp.common.config import Settings, get_settings
from asp.common.logging import audit, setup_logging
from asp.common.telemetry import setup_tracing
from asp.orchestrator.brain import make_brain
from asp.orchestrator.graph import build_graph
from asp.orchestrator.mcp_tools import MCPToolbox
from asp.orchestrator.policy import PolicyEngine

log = logging.getLogger("asp.api")


# ------------------------------------------------------------------------------- modelos
class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    thread_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,64}$")


class ChatOut(BaseModel):
    thread_id: str
    status: str  # completed | pending_approval
    reply: str
    agents: list[str] = []
    approval_id: str | None = None


class ApprovalIn(BaseModel):
    approved: bool
    comment: str | None = Field(default=None, max_length=500)


@dataclass
class PendingApproval:
    approval_id: str
    thread_key: str
    thread_id: str
    requester: str
    tool: str
    args: dict
    reason: str
    customer_message: str
    created_at: float = field(default_factory=time.time)


class ApprovalRegistry:
    """Índice de aprobaciones pendientes en memoria (dev). El estado del grafo vive en el checkpointer."""

    def __init__(self):
        self.items: dict[str, PendingApproval] = {}
        self.lock = asyncio.Lock()

    async def add(self, a: PendingApproval) -> None:
        async with self.lock:
            self.items[a.approval_id] = a

    async def by_thread(self, thread_key: str) -> PendingApproval | None:
        return next((a for a in self.items.values() if a.thread_key == thread_key), None)

    async def list(self) -> list[PendingApproval]:
        return sorted(self.items.values(), key=lambda a: a.created_at)

    async def claim(self, approval_id: str, reviewer: str) -> PendingApproval:
        """Toma la aprobación de forma atómica (evita doble aprobación entre réplicas)."""
        async with self.lock:
            a = self.items.get(approval_id)
            if a is None:
                raise LookupError(approval_id)
            if a.requester == reviewer:
                raise PermissionError("separación de funciones")
            return self.items.pop(approval_id)


class PgApprovalRegistry(ApprovalRegistry):
    """Aprobaciones durables en Postgres: sobreviven reinicios y funcionan con varias réplicas."""

    def __init__(self, pool):
        self.pool = pool

    async def setup(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                """CREATE TABLE IF NOT EXISTS hitl_approvals (
                    approval_id text PRIMARY KEY, thread_key text NOT NULL, thread_id text NOT NULL,
                    requester text NOT NULL, tool text NOT NULL, args jsonb NOT NULL, reason text NOT NULL,
                    customer_message text NOT NULL, created_at double precision NOT NULL,
                    status text NOT NULL DEFAULT 'pending', reviewer text, resolved_at timestamptz)"""
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS hitl_pending ON hitl_approvals (thread_key) WHERE status='pending'"
            )

    @staticmethod
    def _row(r) -> PendingApproval:
        return PendingApproval(*r)

    async def add(self, a: PendingApproval) -> None:
        from psycopg.types.json import Jsonb

        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO hitl_approvals (approval_id, thread_key, thread_id, requester, tool, args, reason, "
                "customer_message, created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    a.approval_id,
                    a.thread_key,
                    a.thread_id,
                    a.requester,
                    a.tool,
                    Jsonb(a.args),
                    a.reason,
                    a.customer_message,
                    a.created_at,
                ),
            )

    async def by_thread(self, thread_key: str) -> PendingApproval | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT approval_id, thread_key, thread_id, requester, tool, args, reason, "
                "customer_message, created_at "
                "FROM hitl_approvals WHERE thread_key=%s AND status='pending' LIMIT 1",
                (thread_key,),
            )
            r = await cur.fetchone()
        return self._row(r) if r else None

    async def list(self) -> list[PendingApproval]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT approval_id, thread_key, thread_id, requester, tool, args, reason, "
                "customer_message, created_at "
                "FROM hitl_approvals WHERE status='pending' ORDER BY created_at LIMIT 200",
            )
            return [self._row(r) for r in await cur.fetchall()]

    async def claim(self, approval_id: str, reviewer: str) -> PendingApproval:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE hitl_approvals SET status='resolved', reviewer=%s, resolved_at=now() "
                "WHERE approval_id=%s AND status='pending' AND requester <> %s "
                "RETURNING approval_id, thread_key, thread_id, requester, tool, args, reason, "
                "customer_message, created_at",
                (reviewer, approval_id, reviewer),
            )
            r = await cur.fetchone()
            if r:
                return self._row(r)
            cur = await conn.execute(
                "SELECT requester FROM hitl_approvals WHERE approval_id=%s AND status='pending'", (approval_id,)
            )
            exists = await cur.fetchone()
        if exists:
            raise PermissionError("separación de funciones")
        raise LookupError(approval_id)


class RateLimiter:
    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= self.per_minute:
            return False
        q.append(now)
        return True


# ---------------------------------------------------------------------------- aplicación
def create_app(settings: Settings | None = None, toolbox: MCPToolbox | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(settings.log_level)
        setup_tracing("asp-orchestrator", settings.otel_exporter_otlp_endpoint)
        async with AsyncExitStack() as stack:
            if settings.database_url:
                from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

                checkpointer = await stack.enter_async_context(
                    AsyncPostgresSaver.from_conn_string(settings.database_url.get_secret_value())
                )
                await checkpointer.setup()
                from psycopg_pool import AsyncConnectionPool

                pool = await stack.enter_async_context(
                    AsyncConnectionPool(
                        settings.database_url.get_secret_value(),
                        min_size=1,
                        max_size=5,
                        kwargs={"autocommit": True},
                        open=False,
                    )
                )
                approvals: ApprovalRegistry = PgApprovalRegistry(pool)
                await approvals.setup()
            else:
                if settings.environment == "prod":
                    raise RuntimeError("En prod se requiere ASP_DATABASE_URL para checkpoints durables")
                checkpointer = InMemorySaver()
                approvals = ApprovalRegistry()
            tb = toolbox or MCPToolbox(
                {"crm": settings.mcp_crm_url, "kb": settings.mcp_kb_url},
                service_token=settings.mcp_service_token.get_secret_value(),
            )
            for attempt in range(10):  # los MCP pueden tardar en arrancar
                try:
                    await tb.discover()
                    break
                except Exception as exc:  # noqa: BLE001
                    log.warning("descubrimiento MCP falló (intento %s): %s", attempt + 1, exc)
                    await asyncio.sleep(min(2**attempt, 10))
            app.state.toolbox = tb
            app.state.graph = build_graph(settings, make_brain(settings), tb, PolicyEngine(settings), checkpointer)
            app.state.approvals = approvals
            app.state.ratelimit = RateLimiter(settings.rate_limit_per_minute)
            yield

    app = FastAPI(
        title="Agentic Support Platform",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if settings.environment == "prod" else "/docs",
        redoc_url=None,
        openapi_url=None if settings.environment == "prod" else "/openapi.json",
    )

    if settings.otel_exporter_otlp_endpoint:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    bearer = HTTPBearer(auto_error=False)

    async def current_user(creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Principal:
        if creds is None:
            raise HTTPException(401, "falta token Bearer", headers={"WWW-Authenticate": "Bearer"})
        try:
            return verify_user_jwt(creds.credentials, settings)
        except AuthError as exc:
            raise HTTPException(401, str(exc), headers={"WWW-Authenticate": "Bearer"}) from exc

    async def reviewer(user: Principal = Depends(current_user)) -> Principal:
        if not user.is_reviewer:
            raise HTTPException(403, "requiere rol support_reviewer")
        return user

    def user_ctx(p: Principal) -> dict:
        return {"subject": p.subject, "customer_id": p.customer_id, "roles": sorted(p.roles)}

    def thread_key(p: Principal, thread_id: str) -> str:
        # El hilo queda ligado al sujeto: nadie puede leer o continuar hilos ajenos.
        return f"{p.subject}:{thread_id}"

    async def _finish(request: Request, out: dict, key: str, thread_id: str, requester: str) -> ChatOut:
        if "__interrupt__" in out:
            payload = out["__interrupt__"][0].value
            approval = PendingApproval(
                approval_id=uuid.uuid4().hex,
                thread_key=key,
                thread_id=thread_id,
                requester=requester,
                tool=payload["tool"],
                args=payload["args"],
                reason=payload["reason"],
                customer_message=payload.get("customer_message", ""),
            )
            await request.app.state.approvals.add(approval)
            audit("hitl.requested", actor=requester, approval_id=approval.approval_id, tool=approval.tool)
            return ChatOut(
                thread_id=thread_id,
                status="pending_approval",
                agents=out.get("agents", []),
                approval_id=approval.approval_id,
                reply="Tu solicitud requiere la revisión de un supervisor. Te avisaremos en cuanto se resuelva.",
            )
        last = out["messages"][-1]
        return ChatOut(thread_id=thread_id, status="completed", reply=str(last.content), agents=out.get("agents", []))

    # ------------------------------------------------------------------------- rutas
    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz(request: Request):
        tools = getattr(request.app.state, "toolbox", None)
        if not tools or not tools.tools:
            raise HTTPException(503, "herramientas MCP no disponibles")
        return {"status": "ready", "tools": sorted(tools.tools)}

    @app.post("/v1/chat", response_model=ChatOut)
    async def chat(body: ChatIn, request: Request, user: Principal = Depends(current_user)) -> ChatOut:
        if not request.app.state.ratelimit.check(user.subject):
            raise HTTPException(429, "demasiadas solicitudes; intenta en un minuto")
        thread_id = body.thread_id or uuid.uuid4().hex
        key = thread_key(user, thread_id)
        if await request.app.state.approvals.by_thread(key):
            raise HTTPException(409, "este hilo tiene una solicitud pendiente de aprobación")
        config = {
            "configurable": {"thread_id": key},
            "recursion_limit": 30,
            "metadata": {"user": user.subject, "thread_id": thread_id},
        }
        out = await request.app.state.graph.ainvoke(
            {"messages": [HumanMessage(body.message)], "user": user_ctx(user), "thread_id": thread_id}, config
        )
        return await _finish(request, out, key, thread_id, user.subject)

    @app.get("/v1/chat/{thread_id}")
    async def history(thread_id: str, request: Request, user: Principal = Depends(current_user)):
        snap = await request.app.state.graph.aget_state({"configurable": {"thread_id": thread_key(user, thread_id)}})
        msgs = (snap.values or {}).get("messages", [])
        visible = [
            {
                "role": "user" if isinstance(m, HumanMessage) else "assistant",
                "content": m.content,
                "agent": getattr(m, "name", None),
            }
            for m in msgs
            if isinstance(m, HumanMessage) or (isinstance(m, AIMessage) and not m.tool_calls)
        ]
        pending = await request.app.state.approvals.by_thread(thread_key(user, thread_id))
        return {"thread_id": thread_id, "messages": visible, "pending_approval": bool(pending)}

    @app.get("/v1/approvals")
    async def list_approvals(request: Request, _: Principal = Depends(reviewer)):
        return [
            {k: v for k, v in asdict(a).items() if k != "thread_key"} for a in await request.app.state.approvals.list()
        ]

    @app.post("/v1/approvals/{approval_id}", response_model=ChatOut)
    async def decide(
        approval_id: str, body: ApprovalIn, request: Request, rev: Principal = Depends(reviewer)
    ) -> ChatOut:
        try:
            approval = await request.app.state.approvals.claim(approval_id, rev.subject)
        except LookupError as exc:
            raise HTTPException(404, "aprobación no encontrada") from exc
        except PermissionError as exc:
            raise HTTPException(403, "separación de funciones: no puedes aprobar tu propia solicitud") from exc
        audit("hitl.resolved", actor=rev.subject, approval_id=approval_id, approved=body.approved, comment=body.comment)
        config = {"configurable": {"thread_id": approval.thread_key}, "recursion_limit": 30}
        out = await request.app.state.graph.ainvoke(
            Command(resume={"approved": body.approved, "reviewer": rev.subject}), config
        )
        return await _finish(request, out, approval.thread_key, approval.thread_id, approval.requester)

    return app


def app() -> FastAPI:  # uvicorn --factory asp.orchestrator.api:app
    return create_app()
