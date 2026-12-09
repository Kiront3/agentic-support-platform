"""La política local (Python) y la de OPA (Rego) deben decidir EXACTAMENTE lo mismo."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from asp.orchestrator.policy import PolicyEngine

ROOT = Path(__file__).resolve().parents[1]
ANA = {"subject": "u-ana", "customer_id": "C-001", "roles": []}

CASES = [
    # (agent, tool, args, user, tool_calls, expected_outcome)
    ("account", "get_order", {"customer_id": "C-001", "order_id": "O-1001"}, ANA, 0, "allow"),
    ("knowledge", "search_kb", {"query": "x"}, {"subject": "anon"}, 0, "allow"),
    ("knowledge", "issue_refund", {"customer_id": "C-001", "amount": 10}, ANA, 0, "deny"),
    ("account", "list_orders", {"customer_id": "C-002"}, ANA, 0, "deny"),
    ("account", "list_orders", {"customer_id": "C-001"}, {"subject": "x"}, 0, "deny"),
    ("account", "issue_refund", {"customer_id": "C-001", "amount": 200}, ANA, 0, "allow"),
    ("account", "issue_refund", {"customer_id": "C-001", "amount": 900}, ANA, 0, "approval_required"),
    ("account", "issue_refund", {"customer_id": "C-001", "amount": 9000}, ANA, 0, "deny"),
    ("account", "issue_refund", {"customer_id": "C-001", "amount": -5}, ANA, 0, "deny"),
    ("account", "get_order", {"customer_id": "C-001"}, ANA, 8, "deny"),
    ("escalation", "create_ticket", {"customer_id": "C-001", "summary": "x", "priority": "media"}, ANA, 8, "allow"),
    ("rogue", "search_kb", {"query": "x"}, ANA, 0, "deny"),
    ("escalation", "create_ticket", {"customer_id": "C-001", "summary": "x", "priority": "alta"}, ANA, 0, "allow"),
]


@pytest.mark.parametrize("agent,tool,args,user,calls,expected", CASES)
async def test_politica_local(settings, agent, tool, args, user, calls, expected):
    d = await PolicyEngine(settings).decide(agent=agent, tool=tool, args=args, user=user, context={"tool_calls": calls})
    assert d.outcome == expected, d.reason


async def test_kill_switch_local(settings):
    d = await PolicyEngine(settings, disabled_agents={"account"}).decide(
        agent="account", tool="get_order", args={"customer_id": "C-001"}, user=ANA, context={"tool_calls": 0}
    )
    assert d.outcome == "deny" and "kill switch" in d.reason


async def test_opa_caido_falla_cerrado(settings):
    s = settings.model_copy(
        update={"policy_engine": "opa", "opa_url": "http://127.0.0.1:9/v1/data/x", "opa_timeout_s": 0.5}
    )
    d = await PolicyEngine(s).decide(
        agent="account", tool="get_order", args={"customer_id": "C-001"}, user=ANA, context={"tool_calls": 0}
    )
    assert d.outcome == "deny" and "falla cerrada" in d.reason


OPA = shutil.which("opa") or (str(Path.home() / "bin" / "opa") if (Path.home() / "bin" / "opa").exists() else None)


@pytest.mark.skipif(OPA is None, reason="binario opa no instalado")
@pytest.mark.parametrize("agent,tool,args,user,calls,expected", CASES)
def test_paridad_con_opa(agent, tool, args, user, calls, expected):
    payload = {"agent": agent, "tool": tool, "args": args, "user": user, "context": {"tool_calls": calls}}
    proc = subprocess.run(  # noqa: S603 - binario local de confianza, argumentos fijos
        [
            OPA,
            "eval",
            "--format",
            "json",
            "--stdin-input",
            "-d",
            str(ROOT / "policies/tools.rego"),
            "-d",
            str(ROOT / "policies/data.json"),
            "data.asp.tools.decision",
        ],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(proc.stdout)["result"][0]["expressions"][0]["value"]
    outcome = (
        "approval_required"
        if result["allow"] and result["require_approval"]
        else ("allow" if result["allow"] else "deny")
    )
    assert outcome == expected, result["reason"]
