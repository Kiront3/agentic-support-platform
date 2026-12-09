"""Configuración centralizada (12-factor). Todo se lee de variables de entorno con prefijo ASP_."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ASP_", env_file=".env", extra="ignore")

    environment: Literal["dev", "staging", "prod"] = "dev"
    service_name: str = "asp"
    log_level: str = "INFO"

    # --- LLM (vía gateway OpenAI-compatible: LiteLLM) ---------------------------------
    # "mock" = LLM determinista para desarrollo/tests sin API keys.
    llm_provider: Literal["gateway", "mock"] = "mock"
    llm_base_url: str = "http://litellm:4000/v1"
    llm_api_key: SecretStr = SecretStr("sk-change-me")
    llm_model_supervisor: str = "supervisor"  # alias de modelo definido en LiteLLM
    llm_model_worker: str = "worker"
    llm_timeout_s: float = 60.0

    # --- Identidad de usuarios finales (JWT) -------------------------------------------
    # En dev se usa HS256 con secreto compartido; en prod usar RS256/ES256 + JWKS del IdP.
    jwt_secret: SecretStr = SecretStr("dev-only-change-me-dev-only-change-me")
    jwt_jwks_url: str | None = None
    jwt_issuer: str = "https://idp.example.local"
    jwt_audience: str = "asp-api"
    jwt_algorithms: list[str] = Field(default_factory=lambda: ["HS256"])

    # --- Servidores MCP ----------------------------------------------------------------
    mcp_crm_url: str = "http://mcp-crm:8001/mcp"
    mcp_kb_url: str = "http://mcp-kb:8002/mcp"
    # Token de servicio del orquestador hacia los MCP (en prod: OAuth client-credentials / SPIFFE).
    mcp_service_token: SecretStr = SecretStr("dev-orchestrator-token")
    # Tokens aceptados por los servidores MCP: "token:client_id:scope1,scope2;..."
    mcp_accepted_tokens: SecretStr = SecretStr(
        "dev-orchestrator-token:orchestrator:crm:read,crm:write,tickets:write,kb:read"
    )
    mcp_public_base_url: str = "http://localhost"
    # Protección contra DNS rebinding: Host headers aceptados por los servidores MCP.
    mcp_allowed_hosts: list[str] = Field(
        default_factory=lambda: ["localhost:*", "127.0.0.1:*", "mcp-crm:*", "mcp-kb:*", "*.svc.cluster.local:*"]
    )

    # --- Políticas (OPA) ---------------------------------------------------------------
    policy_engine: Literal["opa", "local"] = "local"
    opa_url: str = "http://opa:8181/v1/data/asp/tools/decision"
    opa_timeout_s: float = 2.0
    # Kill switch para el motor local (con OPA se usa data.kill_switch, modificable en caliente).
    disabled_agents: list[str] = Field(default_factory=list)

    # --- Persistencia ------------------------------------------------------------------
    # Vacío = checkpoints en memoria (solo dev). En prod: postgresql://...
    database_url: SecretStr | None = None

    # Datos semilla del CRM de demostración (en un proyecto real: URL/credenciales de su CRM).
    crm_seed_path: str = "data/crm_seed.json"

    # --- Base de conocimiento ----------------------------------------------------------
    kb_backend: Literal["bm25", "pgvector"] = "bm25"
    kb_docs_dir: str = "data/kb"
    embeddings_provider: Literal["gateway", "hash"] = "hash"
    embeddings_model: str = "embeddings"
    embeddings_dim: int = 384

    # --- Límites (least agency / control de costos) ------------------------------------
    max_input_chars: int = 4000
    max_agent_hops: int = 4
    max_tool_calls_per_turn: int = 8
    rate_limit_per_minute: int = 30
    refund_auto_approve_limit: float = 500.0  # MXN
    refund_hard_limit: float = 5000.0  # MXN

    # --- Observabilidad ----------------------------------------------------------------
    otel_exporter_otlp_endpoint: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
