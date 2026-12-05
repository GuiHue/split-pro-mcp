import json

import httpx
import pytest
from starlette.testclient import TestClient

from splitpro_mcp.config import load_settings
from splitpro_mcp.server import build_app

from fake_splitpro import FakeSplitPro

TOK_CLAUDE = "c" * 40
TOK_ASSISTANT = "j" * 40
TOK_RO = "r" * 40


@pytest.fixture
def env(tmp_path):
    return {
        "MCP_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
        "SPLITPRO_URL": "http://splitpro.test",
        "MCP_CLIENTS": "claude,assistant,viewer",
        "MCP_CLIENT_CLAUDE_TOKEN": TOK_CLAUDE, "MCP_CLIENT_CLAUDE_SPLITPRO_KEY": "spro_alice_test_key", "MCP_CLIENT_CLAUDE_WRITE": "true",
        "MCP_CLIENT_ASSISTANT_TOKEN": TOK_ASSISTANT, "MCP_CLIENT_ASSISTANT_SPLITPRO_KEY": "spro_assistant_test_key", "MCP_CLIENT_ASSISTANT_WRITE": "true",
        "MCP_CLIENT_VIEWER_TOKEN": TOK_RO, "MCP_CLIENT_VIEWER_SPLITPRO_KEY": "spro_bob_test_key",
        "MCP_DEFAULT_GROUP": "Household",
        "MCP_ALLOWED_HOSTS": "testserver",
    }


@pytest.fixture
def fake():
    return FakeSplitPro()


@pytest.fixture
def client(env, fake):
    app = build_app(load_settings(env), transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as c:
        yield c


def rpc(c, token, method, params=None, id=1):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "MCP-Protocol-Version": "2025-06-18"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = c.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})
    return r


def tool(c, token, name, **args):
    r = rpc(c, token, "tools/call", {"name": name, "arguments": args})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "result" in body, body
    res = body["result"]
    if res.get("isError"):
        return {"error": res["content"][0]["text"]}
    return res.get("structuredContent") or json.loads(res["content"][0]["text"])


def test_rejects_missing_and_wrong_token(client):
    assert rpc(client, None, "tools/list").status_code == 401
    assert rpc(client, "x" * 40, "tools/list").status_code == 401
    assert client.get("/healthz").json() == {"status": "ok"}


def test_tools_list(client):
    r = rpc(client, TOK_CLAUDE, "tools/list")
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert names == {"whoami", "list_categories", "get_balances", "list_expenses", "get_expense",
                     "preview_expense", "preview_edit", "preview_revert", "confirm_expense",
                     "new_expenses_digest"}


def test_whoami_maps_client_to_user(client):
    assert tool(client, TOK_CLAUDE, "whoami")["me"]["name"] == "Alice"
    v = tool(client, TOK_RO, "whoami")
    assert v["me"]["name"] == "Bob" and v["can_add_expenses"] is False


def test_balances(client):
    b = tool(client, TOK_CLAUDE, "get_balances", group="household")
    assert b["balances"] == [{"with": "Bob", "amount": "318.13 EUR"}]
    b = tool(client, TOK_CLAUDE, "get_balances")
    assert b["balances"][0]["amount"] == "318.13 EUR"


def test_list_expenses_date_window_and_paging(client, fake):
    r = tool(client, TOK_CLAUDE, "list_expenses", since="2026-11-10", until="2026-11-20", limit=50)
    days = [e["date"] for e in r["expenses"]]
    assert days[0] == "2026-11-20" and days[-1] == "2026-11-10" and len(days) == 11
    assert r["expenses"][0]["my_balance"].endswith("EUR")


def test_get_expense(client):
    e = tool(client, TOK_CLAUDE, "get_expense", expense_id="e0")
    assert {p["name"] for p in e["participants"]} == {"Alice", "Bob"}
    assert e["participants"][0]["share"] == "5.00 EUR"


def test_preview_then_confirm(client, fake):
    pv = tool(client, TOK_ASSISTANT, "preview_expense", description="Grocer", amount="42.81", category="groceries")
    assert "preview_id" in pv and "42.81 EUR" in pv["summary"]
    assert fake.added == []  # nothing saved yet
    done = tool(client, TOK_ASSISTANT, "confirm_expense", preview_id=pv["preview_id"])
    assert done["saved"] is True
    saved = fake.added[0]
    assert saved["paidBy"] == 1  # Assistant acts as Alice, so Alice paid
    assert saved["amount"] == 4281 and saved["groupId"] == 1 and saved["splitType"] == "EQUAL"
    assert {p["userId"]: p["amount"] for p in saved["participants"]} == {1: 2141, 2: -2141}
    # one-shot
    assert "error" in tool(client, TOK_ASSISTANT, "confirm_expense", preview_id=pv["preview_id"])


def test_preview_cannot_be_confirmed_by_other_client(client, fake):
    pv = tool(client, TOK_ASSISTANT, "preview_expense", description="Grocer", amount="10")
    assert "error" in tool(client, TOK_CLAUDE, "confirm_expense", preview_id=pv["preview_id"])
    assert fake.added == []


def test_read_only_client_cannot_write(client, fake):
    r = tool(client, TOK_RO, "preview_expense", description="x", amount="1")
    assert "read-only" in r["error"]
    assert "read-only" in tool(client, TOK_RO, "confirm_expense", preview_id="pv_x")["error"]


def test_exact_split_and_paid_by_other(client, fake):
    pv = tool(client, TOK_CLAUDE, "preview_expense", description="Baumarkt", amount="100",
              paid_by="Bob", exact_shares={"me": "70", "Bob": "30"}, category="home/maintenance")
    tool(client, TOK_CLAUDE, "confirm_expense", preview_id=pv["preview_id"])
    s = fake.added[0]
    assert s["paidBy"] == 2 and s["splitType"] == "EXACT" and s["category"] == "maintenance"
    assert {p["userId"]: p["amount"] for p in s["participants"]} == {1: -7000, 2: 7000}


def test_bad_inputs_are_tool_errors(client):
    assert "Unknown category" in tool(client, TOK_CLAUDE, "preview_expense", description="x", amount="5", category="snacks")["error"]
    assert "No person matches" in tool(client, TOK_CLAUDE, "preview_expense", description="x", amount="5", paid_by="Carol")["error"]
    assert "add up" in tool(client, TOK_CLAUDE, "preview_expense", description="x", amount="5", exact_shares={"me": "1"})["error"]


def test_host_header_checked(env, fake):
    app = build_app(load_settings({**env, "MCP_ALLOWED_HOSTS": "splitpro-mcp.example.lan"}),
                    transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as c:
        assert rpc(c, TOK_CLAUDE, "tools/list").status_code in (403, 421)


def test_second_user_defaults_to_paying_5050(env, fake):
    env = {**env, "MCP_CLIENT_VIEWER_WRITE": "true"}
    app = build_app(load_settings(env), transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as c:
        pv = tool(c, TOK_RO, "preview_expense", description="dm", amount="20", category="supplies")
        tool(c, TOK_RO, "confirm_expense", preview_id=pv["preview_id"])
    s = fake.added[0]
    assert s["paidBy"] == 2
    assert {p["userId"]: p["amount"] for p in s["participants"]} == {2: 1000, 1: -1000}


def test_edit_amount_recalculates_equal_split_and_revert(client, fake, env):
    pv = tool(client, TOK_CLAUDE, "preview_edit", expense_id="e0", amount="30", category="diningOut")
    assert "BEFORE" in pv["summary"] and "30.00 EUR" in pv["summary"]
    assert fake.edits == []
    tool(client, TOK_CLAUDE, "confirm_expense", preview_id=pv["preview_id"])
    ed = fake.edits[0]
    assert ed["expenseId"] == "e0" and ed["amount"] == 3000 and ed["category"] == "diningOut"
    assert {p["userId"]: p["amount"] for p in ed["participants"]} == {1: 1500, 2: -1500}
    audit = open(env["MCP_AUDIT_LOG"]).read()
    assert '"action": "edit"' in audit and '"amount": 1000' in audit

    rv = tool(client, TOK_CLAUDE, "preview_revert", expense_id="e0")
    assert "RESTORE" in rv["summary"]
    tool(client, TOK_CLAUDE, "confirm_expense", preview_id=rv["preview_id"])
    back = fake.edits[1]
    assert back["amount"] == 1000 and back["category"] == "groceries"


def test_edit_payer_keeps_shares(client, fake):
    pv = tool(client, TOK_CLAUDE, "preview_edit", expense_id="e0", paid_by="Bob")
    tool(client, TOK_CLAUDE, "confirm_expense", preview_id=pv["preview_id"])
    ed = fake.edits[0]
    assert ed["paidBy"] == 2
    assert {p["userId"]: p["amount"] for p in ed["participants"]} == {1: -500, 2: 500}


def test_edit_nothing_and_readonly(client):
    assert "Nothing would change" in tool(client, TOK_CLAUDE, "preview_edit", expense_id="e0")["error"]
    assert "read-only" in tool(client, TOK_RO, "preview_edit", expense_id="e0", amount="1")["error"]
    assert "No earlier version" in tool(client, TOK_CLAUDE, "preview_revert", expense_id="e1")["error"]


def test_digest_clusters_new_expenses(client, fake):
    for desc, amt, cat in [("Grocer", "40", "groceries"), ("Pizza", "25", "diningOut"), ("Power", "90", "electricity")]:
        pv = tool(client, TOK_CLAUDE, "preview_expense", description=desc, amount=amt, category=cat)
        tool(client, TOK_CLAUDE, "confirm_expense", preview_id=pv["preview_id"])
    d = tool(client, TOK_ASSISTANT, "new_expenses_digest", hours=24)
    assert d["count"] == 3  # old fixture expenses are from November, outside the window
    areas = {a["area"]: a for a in d["areas"]}
    assert areas["food"]["count"] == 2 and areas["food"]["totals"] == "65.00 EUR"
    assert d["areas"][0]["area"] == "utilities"
    assert d["paid_by"] == {"Alice": "155.00 EUR"}
    assert d["my_balance_change"] == "77.50 EUR"
    assert d["text"].startswith("SplitPro: 3 new expense(s) in the last 24 h")
    assert "Food: 2 × 65.00 EUR" in d["text"] and "My balance: +77.50 EUR" in d["text"]


def test_digest_in_german(env, fake):
    app = build_app(load_settings({**env, "MCP_DIGEST_LANGUAGE": "de"}), transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as c:
        pv = tool(c, TOK_CLAUDE, "preview_expense", description="Grocer", amount="40", category="groceries")
        tool(c, TOK_CLAUDE, "confirm_expense", preview_id=pv["preview_id"])
        d = tool(c, TOK_CLAUDE, "new_expenses_digest")
    assert d["text"].startswith("SplitPro: 1 neue Ausgabe(n)") and "Essen: 1 × 40.00 EUR" in d["text"]


def test_bad_digest_language_rejected(env):
    from splitpro_mcp.config import ConfigError
    with pytest.raises(ConfigError):
        load_settings({**env, "MCP_DIGEST_LANGUAGE": "fr"})
