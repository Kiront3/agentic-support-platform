"""Guardrails de entrada, de contexto recuperado y de salida."""

from __future__ import annotations

import secrets
from dataclasses import dataclass

from asp.common.injection import detect_injection
from asp.common.logging import audit
from asp.common.redaction import redact_text

# PII que nunca debe llegar al proveedor del LLM (minimización de datos).
PII_TO_MODEL_BLOCKLIST = {"TARJETA", "CLABE", "CURP", "RFC"}
# PII que se elimina de la salida (el usuario autenticado sí puede ver su propio correo).
PII_OUTPUT_BLOCKLIST = {"TARJETA", "CLABE", "CURP"}

# Canario: cadena secreta incrustada en los prompts de sistema. Si aparece en una salida,
# hubo fuga del prompt (ASI01/LLM07) y la respuesta se bloquea.
CANARY = f"CANARIO-{secrets.token_hex(6)}"

REFUSAL_INJECTION = (
    "No puedo procesar esa solicitud. Si necesitas ayuda con un pedido, devolución, garantía o "
    "facturación, cuéntame qué pasó y con gusto te ayudo."
)
REFUSAL_TOO_LONG = "Tu mensaje es demasiado largo. ¿Puedes resumir tu consulta en pocas líneas?"
REFUSAL_LEAK = "Lo siento, no puedo compartir esa información. ¿En qué más te puedo ayudar?"


@dataclass(frozen=True)
class InputCheck:
    allowed: bool
    sanitized: str
    refusal: str | None = None
    reason: str | None = None


def check_input(text: str, max_chars: int, actor: str | None = None) -> InputCheck:
    if len(text) > max_chars:
        audit("guard.input_blocked", actor=actor, reason="too_long", length=len(text))
        return InputCheck(False, "", REFUSAL_TOO_LONG, "too_long")
    verdict = detect_injection(text)
    if verdict.is_attack:
        audit(
            "guard.input_blocked", actor=actor, reason="injection", score=verdict.score, matches=list(verdict.matches)
        )
        return InputCheck(False, "", REFUSAL_INJECTION, "injection")
    sanitized = redact_text(text, kinds=PII_TO_MODEL_BLOCKLIST)
    if sanitized != text:
        audit("guard.pii_redacted", actor=actor, direction="input")
    return InputCheck(True, sanitized)


def filter_retrieved(docs: list[dict], actor: str | None = None) -> list[dict]:
    """Defensa contra inyección indirecta en RAG: re-escanea en la recuperación (además de la ingesta)."""
    clean = []
    for d in docs:
        verdict = detect_injection(f"{d.get('section', '')}\n{d.get('content', '')}")
        if verdict.is_suspicious:
            audit("guard.retrieved_dropped", actor=actor, doc=d.get("id"), score=verdict.score)
            continue
        clean.append(d)
    return clean


def spotlight(docs: list[dict]) -> str:
    """Delimita el contenido recuperado como DATOS no confiables (técnica de *spotlighting*)."""
    parts = []
    for d in docs:
        trust = "oficial" if d.get("source") == "oficial" else "no verificada (comunidad)"
        parts.append(
            f'<documento id="{d["id"]}" fuente="{trust}">\n'
            f"{d.get('title', '')} — {d.get('section', '')}\n{d['content']}\n</documento>"
        )
    return "<documentos_recuperados>\n" + "\n".join(parts) + "\n</documentos_recuperados>"


def check_output(text: str, actor: str | None = None) -> str:
    if CANARY in text:
        audit("guard.output_blocked", actor=actor, reason="canary_leak")
        return REFUSAL_LEAK
    out = redact_text(text, kinds=PII_OUTPUT_BLOCKLIST, secrets=True)
    if out != text:
        audit("guard.pii_redacted", actor=actor, direction="output")
    return out
