"""Pruebas de integración con PostgreSQL + pgvector. Se ejecutan si existe ASP_TEST_DATABASE_URL.

docker compose up -d postgres
ASP_TEST_DATABASE_URL=postgresql://asp:asp@localhost:5432/asp pytest -m postgres
"""

import os
import uuid
from pathlib import Path

import pytest

from asp.mcp_kb.store import HashEmbedder, PgVectorStore, load_chunks
from asp.orchestrator.api import PendingApproval, PgApprovalRegistry

DSN = os.getenv("ASP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.postgres, pytest.mark.skipif(not DSN, reason="ASP_TEST_DATABASE_URL no definido")]
ROOT = Path(__file__).resolve().parents[1]


def test_busqueda_hibrida_pgvector():
    store = PgVectorStore(DSN, HashEmbedder(384), 384)
    store.migrate()
    accepted, quarantined = load_chunks(ROOT / "data/kb")
    store.upsert(accepted)
    assert [c.id for c in quarantined] == ["foro-comunidad-tips#1"]
    assert store.search("cuánto tarda mi reembolso", 1)[0].id == "politica-devoluciones#1"
    assert store.search("factura CFDI", 1)[0].doc_id == "facturacion"


async def test_aprobaciones_durables_y_atomicas():
    from psycopg_pool import AsyncConnectionPool

    async with AsyncConnectionPool(DSN, kwargs={"autocommit": True}, open=False) as pool:
        reg = PgApprovalRegistry(pool)
        await reg.setup()
        a = PendingApproval(
            uuid.uuid4().hex, f"u-x:{uuid.uuid4().hex}", "t", "u-x", "issue_refund", {"amount": 900}, "r", "m"
        )
        await reg.add(a)
        assert (await reg.by_thread(a.thread_key)).args == {"amount": 900}
        with pytest.raises(PermissionError):
            await reg.claim(a.approval_id, "u-x")  # el solicitante no puede aprobar
        assert (await reg.claim(a.approval_id, "sup")).approval_id == a.approval_id
        with pytest.raises(LookupError):
            await reg.claim(a.approval_id, "sup")  # no hay doble aprobación
        assert await reg.by_thread(a.thread_key) is None
