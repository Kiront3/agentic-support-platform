import logging

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from asp.common.config import Settings
from asp.mcp_crm.server import create_server as create_crm
from asp.mcp_kb.server import create_server as create_kb
from asp.orchestrator.brain import MockBrain
from asp.orchestrator.graph import build_graph
from asp.orchestrator.mcp_tools import MCPToolbox
from asp.orchestrator.policy import PolicyEngine

logging.getLogger("mcp").setLevel(logging.WARNING)

ANA = {"subject": "u-ana", "customer_id": "C-001", "roles": []}


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        policy_engine="local",
        llm_provider="mock",
        database_url=None,
        kb_backend="bm25",
        rate_limit_per_minute=1000,
    )


@pytest.fixture
async def toolbox(settings) -> MCPToolbox:
    tb = MCPToolbox({"crm": create_crm(settings, authenticated=False), "kb": create_kb(settings, authenticated=False)})
    await tb.discover()
    return tb


@pytest.fixture
def make_graph(settings, toolbox):
    def _make(brain=None, policy=None, s=None):
        s = s or settings
        return build_graph(s, brain or MockBrain(), toolbox, policy or PolicyEngine(s), InMemorySaver())

    return _make


async def ask(graph, text: str, thread: str = "t1", user: dict | None = None):
    cfg = {"configurable": {"thread_id": thread}}
    return await graph.ainvoke({"messages": [("user", text)], "user": user or ANA, "thread_id": thread}, cfg), cfg
