"""In-memory stand-in for SplitPro /api/v1, shaped like v2.2.0 responses."""
import json
from urllib.parse import parse_qs, urlparse

import httpx

KEYS = {"spro_alice_test_key": 1, "spro_assistant_test_key": 1, "spro_bob_test_key": 2}

USERS = {
    1: {"id": 1, "name": "Alice", "email": "alice@example.org", "currency": "EUR", "defaultCurrency": "EUR"},
    2: {"id": 2, "name": "Bob", "email": "bob@example.org", "currency": "EUR", "defaultCurrency": "EUR"},
    3: {"id": 3, "name": "Carol", "email": "carol@example.org", "currency": "EUR", "defaultCurrency": None},
}
GROUP = {"id": 1, "name": "Household", "defaultCurrency": "EUR",
         "groupUsers": [{"userId": 1, "groupId": 1, "user": USERS[1]}, {"userId": 2, "groupId": 1, "user": USERS[2]}]}


def _expense(i, day, amount, payer=1):
    other = 2 if payer == 1 else 1
    return {"id": f"e{i}", "name": f"Einkauf {i}", "amount": amount, "currency": "EUR", "category": "groceries",
            "splitType": "EQUAL", "paidBy": payer, "paidByUser": USERS[payer], "groupId": 1,
            "expenseDate": f"{day}T12:00:00.000Z", "deletedAt": None, "addedBy": payer,
            "createdAt": f"{day}T13:00:00.000Z", "recurrenceId": None, "fileKey": None,
            "expenseParticipants": [{"userId": payer, "amount": amount // 2, "expenseId": f"e{i}"},
                                    {"userId": other, "amount": -(amount // 2), "expenseId": f"e{i}"}]}


class FakeSplitPro:
    def __init__(self):
        days = [f"2026-11-{d:02d}" for d in range(30, 0, -1)]  # newest first
        self.expenses = [_expense(i, d, 1000 + i * 2) for i, d in enumerate(days)]
        self.added: list[dict] = []
        self.edits: list[dict] = []
        from datetime import datetime, timezone
        self.now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        uid = KEYS.get(auth.removeprefix("Bearer "))
        if uid is None:
            return httpx.Response(401, json={"error": {"message": "UNAUTHORIZED", "code": -32001}})
        proc = urlparse(str(request.url)).path.rsplit("/", 1)[-1]
        self.calls.append(proc)
        qs = parse_qs(urlparse(str(request.url)).query)
        inp = json.loads(qs["input"][0]) if "input" in qs else {}
        ok = lambda data: httpx.Response(200, json={"result": {"data": data}})
        if proc == "user.me":
            return ok(USERS[uid])
        if proc == "user.getFriends":
            return ok([u for k, u in USERS.items() if k != uid])
        if proc == "group.getAllGroups":
            return ok([{"group": GROUP}])
        if proc == "group.getGroupDetails":
            return ok({**GROUP, "groupBalances": [
                {"userId": 1, "friendId": 2, "currency": "EUR", "amount": 31813, "groupId": 1},
                {"userId": 2, "friendId": 1, "currency": "EUR", "amount": -31813, "groupId": 1}]})
        if proc == "expense.getBalances":
            return ok({"balances": [{"friendId": 2, "friend": USERS[2], "currencies": [{"currency": "EUR", "amount": 31813}], "maxAmount": 31813}]})
        if proc == "expense.getGroupExpenses":
            items = self.expenses
            if inp.get("search"):
                items = [e for e in items if inp["search"].lower() in e["name"].lower()]
            start = 0
            if inp.get("cursor"):
                start = next(i for i, e in enumerate(items) if e["id"] == inp["cursor"]["id"]) + 1
            limit = inp.get("limit", 50)
            page = items[start:start + limit]
            nxt = {"date": page[-1]["expenseDate"], "id": page[-1]["id"]} if start + limit < len(items) else None
            return ok({"items": page, **({"nextCursor": nxt} if nxt else {})})
        if proc == "expense.getAllExpenses":
            items = sorted(self.expenses + self.added, key=lambda e: e["createdAt"], reverse=True)
            items = [e for e in items if any(p["userId"] == uid for p in e["expenseParticipants"])]
            start = 0
            if inp.get("cursor"):
                start = next(i for i, e in enumerate(items) if e["id"] == inp["cursor"]["id"]) + 1
            limit = inp.get("limit", 50)
            page = items[start:start + limit]
            nxt = {"date": page[-1]["createdAt"], "id": page[-1]["id"]} if start + limit < len(items) else None
            rows = [{"expenseId": e["id"], "userId": uid,
                     "amount": next(p["amount"] for p in e["expenseParticipants"] if p["userId"] == uid),
                     "expense": {k: v for k, v in e.items() if k != "expenseParticipants"}} for e in page]
            return ok({"items": rows, **({"nextCursor": nxt} if nxt else {})})
        if proc == "expense.getExpenseDetails":
            e = next(e for e in self.expenses + self.added if e["id"] == inp["expenseId"])
            return ok({**e, "group": GROUP, "expenseNotes": [], "addedByUser": USERS[1],
                       "expenseParticipants": [{**p, "user": USERS[p["userId"]]} for p in e["expenseParticipants"]]})
        if proc == "expense.addOrEditExpense":
            body = json.loads(request.content)
            out = []
            for e in body:
                assert sum(p["amount"] for p in e["participants"]) == 0
                if e.get("expenseId"):
                    self.edits.append(e)
                    target = next(x for x in self.expenses + self.added if x["id"] == e["expenseId"])
                    target.update({k: v for k, v in e.items() if k not in ("expenseId", "participants")},
                                  expenseParticipants=e["participants"], paidByUser=USERS[e["paidBy"]])
                    out.append({"id": target["id"]})
                    continue
                new = {**e, "id": f"new{len(self.added)}", "expenseParticipants": e["participants"],
                       "createdAt": self.now, "deletedAt": None, "addedBy": uid, "paidByUser": USERS[e["paidBy"]],
                       "recurrenceId": None}
                self.added.append(new)
                out.append({"id": new["id"]})
            return ok(out)
        return httpx.Response(404, json={"error": {"message": f"No procedure {proc}"}})
