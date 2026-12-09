"""Almacenes de la base de conocimiento: BM25 en memoria (dev) y búsqueda híbrida en pgvector (prod).

Ingesta segura: cada fragmento se escanea en busca de prompt injection ANTES de indexarse
(defensa contra envenenamiento de memoria/contexto, ASI06). Lo sospechoso queda en cuarentena.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import httpx

from asp.common.config import Settings
from asp.common.injection import detect_injection
from asp.common.logging import audit

_STOP = set(
    "de la que el en y a los del se las por un para con no una su al lo como mas pero sus le ya o "
    "este si porque esta entre cuando muy sin sobre tambien me hasta hay donde quien desde todo nos "
    "durante todos uno les ni contra otros ese eso ante ellos e esto mi antes algunos que unos yo otro "
    "otras otra el tanto esa estos mucho quienes nada muchos cual poco ella estar estas algunas algo "
    "nosotros mi mis tu te ti tus ellas puedo puede como cuanto cual es son mi quiero tengo".split()
)


def tokenize(text: str) -> list[str]:
    text = "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))
    toks = [t for t in re.findall(r"[a-z0-9]+", text) if t not in _STOP and len(t) > 1]
    # stemming mínimo para español (plural)
    return [
        t[:-2] if t.endswith("es") and len(t) > 5 else t[:-1] if t.endswith("s") and len(t) > 4 else t for t in toks
    ]


@dataclass
class Chunk:
    id: str
    doc_id: str
    title: str
    section: str
    content: str
    source: str  # "oficial" | "comunidad"
    score: float = 0.0
    tokens: list[str] = field(default_factory=list, repr=False)

    def public(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "section": self.section,
            "content": self.content,
            "source": self.source,
            "score": round(self.score, 4),
        }


def load_chunks(docs_dir: Path) -> tuple[list[Chunk], list[Chunk]]:
    """Divide los .md por secciones `##`. Devuelve (aceptados, en_cuarentena)."""
    accepted: list[Chunk] = []
    quarantined: list[Chunk] = []
    for path in sorted(docs_dir.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        meta: dict[str, str] = {}
        body = raw
        if raw.startswith("---"):
            _, fm, body = raw.split("---", 2)
            for line in fm.strip().splitlines():
                k, _, v = line.partition(":")
                meta[k.strip()] = v.strip()
        for i, block in enumerate(re.split(r"^##\s+", body, flags=re.M)[1:]):
            section, _, content = block.partition("\n")
            chunk = Chunk(
                id=f"{path.stem}#{i}",
                doc_id=path.stem,
                title=meta.get("title", path.stem),
                section=section.strip(),
                content=content.strip(),
                source=meta.get("source", "desconocida"),
            )
            verdict = detect_injection(f"{chunk.section}\n{chunk.content}")
            if verdict.is_suspicious:
                quarantined.append(chunk)
                audit("kb.quarantine", chunk_id=chunk.id, score=verdict.score, matches=list(verdict.matches))
                continue
            chunk.tokens = tokenize(f"{chunk.title} {chunk.section} {chunk.content}")
            accepted.append(chunk)
    return accepted, quarantined


class KBStore(Protocol):
    def search(self, query: str, k: int = 3) -> list[Chunk]: ...


class BM25Store:
    def __init__(self, chunks: list[Chunk], k1: float = 1.5, b: float = 0.75):
        self.chunks = chunks
        self.k1, self.b = k1, b
        self.avgdl = sum(len(c.tokens) for c in chunks) / max(len(chunks), 1)
        df: Counter[str] = Counter()
        for c in chunks:
            df.update(set(c.tokens))
        n = len(chunks)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def search(self, query: str, k: int = 3) -> list[Chunk]:
        q = tokenize(query)
        scored: list[Chunk] = []
        for c in self.chunks:
            tf = Counter(c.tokens)
            dl = len(c.tokens)
            s = 0.0
            for t in q:
                if t in tf:
                    f = tf[t]
                    s += (
                        self.idf.get(t, 0) * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
                    )
            if s > 0:
                scored.append(Chunk(**{**c.__dict__, "score": s}))
        return sorted(scored, key=lambda c: c.score, reverse=True)[:k]


# ----------------------------------------------------------------------------- embeddings
class HashEmbedder:
    """Embeddings deterministas por *feature hashing* (sin red). Útil en dev/CI; en prod use el gateway."""

    def __init__(self, dim: int):
        self.dim = dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for text in texts:
            vec = [0.0] * self.dim
            toks = tokenize(text)
            for t in toks + [f"{a}_{b}" for a, b in zip(toks, toks[1:], strict=False)]:
                h = int(hashlib.blake2b(t.encode(), digest_size=8).hexdigest(), 16)
                vec[h % self.dim] += 1.0 if (h >> 63) & 1 else -1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out


class GatewayEmbedder:
    """Embeddings vía endpoint OpenAI-compatible (LiteLLM → OpenAI, Voyage, Cohere, Ollama...)."""

    def __init__(self, settings: Settings):
        self.url = settings.llm_base_url.rstrip("/") + "/embeddings"
        self.key = settings.llm_api_key.get_secret_value()
        self.model = settings.embeddings_model
        self.dim = settings.embeddings_dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        r = httpx.post(
            self.url,
            headers={"Authorization": f"Bearer {self.key}"},
            json={"model": self.model, "input": texts, "dimensions": self.dim},
            timeout=30,
        )
        r.raise_for_status()
        return [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d["index"])]


def make_embedder(settings: Settings):
    return (
        GatewayEmbedder(settings)
        if settings.embeddings_provider == "gateway"
        else HashEmbedder(settings.embeddings_dim)
    )


def _vec(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


class PgVectorStore:
    """Búsqueda híbrida: similitud vectorial (HNSW) + texto completo en español, fusionadas con RRF."""

    def __init__(self, dsn: str, embedder, dim: int):
        import psycopg_pool

        self.pool = psycopg_pool.ConnectionPool(dsn, min_size=1, max_size=5, open=True)
        self.embedder = embedder
        self.dim = dim

    def migrate(self) -> None:
        with self.pool.connection() as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            conn.execute(
                f"""CREATE TABLE IF NOT EXISTS kb_chunks (
                    id text PRIMARY KEY, doc_id text NOT NULL, title text NOT NULL, section text NOT NULL,
                    content text NOT NULL, source text NOT NULL, embedding vector({int(self.dim)}) NOT NULL,
                    tsv tsvector GENERATED ALWAYS AS
                        (to_tsvector('spanish', title || ' ' || section || ' ' || content)) STORED)"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS kb_chunks_hnsw ON kb_chunks USING hnsw (embedding vector_cosine_ops)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS kb_chunks_tsv ON kb_chunks USING gin (tsv)")

    def upsert(self, chunks: list[Chunk]) -> int:
        vectors = self.embedder.embed([f"{c.title}. {c.section}. {c.content}" for c in chunks])
        with self.pool.connection() as conn, conn.cursor() as cur:
            for c, v in zip(chunks, vectors, strict=True):
                cur.execute(
                    """INSERT INTO kb_chunks (id, doc_id, title, section, content, source, embedding)
                       VALUES (%s,%s,%s,%s,%s,%s,%s::vector)
                       ON CONFLICT (id) DO UPDATE SET content=EXCLUDED.content, title=EXCLUDED.title,
                         section=EXCLUDED.section, source=EXCLUDED.source, embedding=EXCLUDED.embedding""",
                    (c.id, c.doc_id, c.title, c.section, c.content, c.source, _vec(v)),
                )
        return len(chunks)

    def search(self, query: str, k: int = 3) -> list[Chunk]:
        qv = _vec(self.embedder.embed([query])[0])
        sql = """
        WITH v AS (
            SELECT id, row_number() OVER (ORDER BY embedding <=> %(qv)s::vector) AS r
            FROM kb_chunks ORDER BY embedding <=> %(qv)s::vector LIMIT 20),
        t AS (
            SELECT id, row_number() OVER (ORDER BY ts_rank_cd(tsv, q) DESC) AS r
            FROM kb_chunks, plainto_tsquery('spanish', %(q)s) q WHERE tsv @@ q LIMIT 20)
        SELECT c.id, c.doc_id, c.title, c.section, c.content, c.source,
               COALESCE(1.0/(60+v.r), 0) + COALESCE(1.0/(60+t.r), 0) AS score
        FROM kb_chunks c LEFT JOIN v USING (id) LEFT JOIN t USING (id)
        WHERE v.id IS NOT NULL OR t.id IS NOT NULL
        ORDER BY score DESC LIMIT %(k)s"""
        with self.pool.connection() as conn:
            rows = conn.execute(sql, {"qv": qv, "q": query, "k": k}).fetchall()
        return [
            Chunk(id=r[0], doc_id=r[1], title=r[2], section=r[3], content=r[4], source=r[5], score=float(r[6]))
            for r in rows
        ]


def build_store(settings: Settings) -> KBStore:
    if settings.kb_backend == "pgvector":
        if not settings.database_url:
            raise RuntimeError("ASP_KB_BACKEND=pgvector requiere ASP_DATABASE_URL")
        return PgVectorStore(settings.database_url.get_secret_value(), make_embedder(settings), settings.embeddings_dim)
    accepted, _ = load_chunks(Path(settings.kb_docs_dir))
    return BM25Store(accepted)
