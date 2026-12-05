"""Thin async client for the SplitPro public REST API (``/api/v1``, SplitPro >= v2.2.0)."""

from __future__ import annotations

import json
from typing import Any

import httpx


class SplitProError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class SplitProClient:
    def __init__(self, base_url: str, api_key: str, *, time_zone: str = "UTC",
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 20.0):
        self._http = httpx.AsyncClient(
            base_url=f"{base_url}/api/v1/",
            headers={
                "Authorization": f"Bearer {api_key}",
                "x-time-zone": time_zone,
                "User-Agent": "splitpro-mcp/0.1",
            },
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    @staticmethod
    def _unwrap(resp: httpx.Response) -> Any:
        try:
            body = resp.json()
        except ValueError:
            raise SplitProError(f"SplitPro returned HTTP {resp.status_code} without JSON", resp.status_code)
        if resp.status_code >= 400 or "error" in body:
            err = body.get("error", {}) if isinstance(body, dict) else {}
            msg = err.get("message") or err.get("json", {}).get("message") or f"HTTP {resp.status_code}"
            if resp.status_code == 401:
                msg = "SplitPro rejected the API key (401). Is it revoked or expired?"
            raise SplitProError(f"SplitPro error: {msg}", resp.status_code)
        data = body["result"]["data"]
        # Tolerate a superjson envelope ({"json": ..., "meta": ...}).
        if isinstance(data, dict) and set(data) <= {"json", "meta"} and "json" in data:
            data = data["json"]
        return data

    async def query(self, procedure: str, input: dict[str, Any] | None = None) -> Any:
        params = {"input": json.dumps(input)} if input else None
        resp = await self._http.get(procedure, params=params)
        return self._unwrap(resp)

    async def mutate(self, procedure: str, body: Any) -> Any:
        resp = await self._http.post(procedure, json=body)
        return self._unwrap(resp)

    # Convenience wrappers ---------------------------------------------------
    async def me(self) -> dict:
        return await self.query("user.me")

    async def friends(self) -> list[dict]:
        return await self.query("user.getFriends")

    async def groups(self) -> list[dict]:
        return await self.query("group.getAllGroups")

    async def group_details(self, group_id: int) -> dict:
        return await self.query("group.getGroupDetails", {"groupId": group_id})

    async def balances(self) -> dict:
        return await self.query("expense.getBalances")

    async def group_expenses(self, group_id: int, *, limit: int = 50, cursor: dict | None = None,
                             search: str | None = None) -> dict:
        inp: dict[str, Any] = {"groupId": group_id, "limit": limit}
        if cursor:
            inp["cursor"] = cursor
        if search:
            inp["search"] = search
        return await self.query("expense.getGroupExpenses", inp)

    async def all_expenses(self, *, limit: int = 50, cursor: dict | None = None, search: str | None = None) -> dict:
        inp: dict[str, Any] = {"limit": limit}
        if cursor:
            inp["cursor"] = cursor
        if search:
            inp["search"] = search
        return await self.query("expense.getAllExpenses", inp)

    async def expense_details(self, expense_id: str) -> dict:
        return await self.query("expense.getExpenseDetails", {"expenseId": expense_id})

    async def add_expenses(self, expenses: list[dict]) -> list[dict]:
        return await self.mutate("expense.addOrEditExpense", expenses)
