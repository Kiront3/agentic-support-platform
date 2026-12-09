"""Ingesta de documentos a pgvector: `python -m asp.mcp_kb.ingest`.

Pipeline: cargar .md → fragmentar por sección → escanear inyección (cuarentena) → embeddings → upsert.
Ejecútelo como Job de Kubernetes (ver Helm `kb-ingest`) cada vez que cambie la documentación.
"""

from __future__ import annotations

import sys
from pathlib import Path

from asp.common.config import get_settings
from asp.common.logging import setup_logging
from asp.mcp_kb.store import PgVectorStore, load_chunks, make_embedder


def main() -> int:
    settings = get_settings()
    setup_logging(settings.log_level)
    if not settings.database_url:
        print("ASP_DATABASE_URL es obligatorio para la ingesta", file=sys.stderr)
        return 2
    accepted, quarantined = load_chunks(Path(settings.kb_docs_dir))
    store = PgVectorStore(settings.database_url.get_secret_value(), make_embedder(settings), settings.embeddings_dim)
    store.migrate()
    n = store.upsert(accepted)
    print(f"indexados={n} cuarentena={len(quarantined)} ({', '.join(c.id for c in quarantined) or '-'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
