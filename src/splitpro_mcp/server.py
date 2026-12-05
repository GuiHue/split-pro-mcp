"""MCP server: SplitPro tools over streamable HTTP with per-client bearer tokens."""

from __future__ import annotations

import hmac

import httpx
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Annotated

from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from .config import ClientConfig, Settings
from .logic import (
    CATEGORIES,
    AuditLog,
    Person,
    PreviewStore,
    UserInputError,
    category_section,
    day_to_api,
    equal_shares,
    fmt_cents,
    normalize_category,
    parse_day,
    participants_from_shares,
    person_from,
    resolve_group,
    resolve_person,
    shares_from_participants,
    to_cents,
)
from .splitpro import SplitProClient, SplitProError

log = logging.getLogger("splitpro_mcp")

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)

INSTRUCTIONS = """\
SplitPro is the household expense-splitting app. Amounts are shown in currency
units (e.g. 12.50 EUR). Balances: positive means that person owes the caller.
Writes always take two steps: preview_expense (new), preview_edit (change) or
preview_revert (undo the last change made here), then show the summary to the user
and call confirm_expense only after they clearly agreed. Never confirm on your own.
Defaults for new expenses: paid by the person this connection belongs to, split
equally between the members of the default group (50:50 in a two-person group).
Deleting is not possible through this server; point the user to the app.
"""


def bearer(headers: Any) -> str | None:
    if not headers:
        return None
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    scheme, _, token = auth.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


def match_client(settings: Settings, token: str | None) -> ClientConfig | None:
    if not token:
        return None
    found = None
    for c in settings.clients:
        if hmac.compare_digest(c.token.encode(), token.encode()):
            found = c
    return found


class BearerAuthMiddleware:
    """Rejects every request to the MCP endpoint without a known client token."""

    def __init__(self, app, settings: Settings, open_paths: tuple[str, ...] = ("/healthz",)):
        self.app = app
        self.settings = settings
        self.open_paths = open_paths

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") in self.open_paths:
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        client = match_client(self.settings, bearer(headers))
        if client is None:
            resp = JSONResponse({"error": "unauthorized"}, status_code=401,
                                headers={"WWW-Authenticate": 'Bearer realm="splitpro-mcp"'})
            return await resp(scope, receive, send)
        scope.setdefault("state", {})["mcp_client"] = client.name
        return await self.app(scope, receive, send)


def _iso_day(value: Any) -> str:
    return str(value)[:10] if value else "?"


def build_server(settings: Settings, *, transport=None) -> tuple[MCPServer, PreviewStore]:
    previews = PreviewStore()
    audit = AuditLog(settings.audit_log)
    _clients: dict[str, SplitProClient] = {}

    mcp = MCPServer(name="splitpro", title="SplitPro", version="0.1.0", instructions=INSTRUCTIONS)

    # --- per-request identity ------------------------------------------------
    def client_for(ctx: Context) -> tuple[ClientConfig, SplitProClient]:
        cfg = match_client(settings, bearer(ctx.headers))
        if cfg is None:  # middleware already blocks this; defence in depth
            raise ToolError("Not authenticated")
        if cfg.name not in _clients:
            _clients[cfg.name] = SplitProClient(settings.splitpro_url, cfg.splitpro_key,
                                                time_zone=settings.time_zone, transport=transport)
        return cfg, _clients[cfg.name]

    async def call(coro):
        try:
            return await coro
        except SplitProError as e:
            raise ToolError(str(e))
        except httpx.HTTPError as e:
            log.warning("splitpro unreachable: %r", e)
            raise ToolError("SplitPro is not reachable right now. Try again later.")

    async def context_data(sp: SplitProClient) -> tuple[Person, list[Person], list[dict]]:
        me = person_from(await call(sp.me()))
        friends = [person_from(f) for f in await call(sp.friends())]
        groups = await call(sp.groups())
        return me, friends, groups

    def group_members(group: dict) -> list[Person]:
        return [person_from(gu["user"]) for gu in group.get("groupUsers", []) if gu.get("user")]

    def names_by_id(*lists: list[Person]) -> dict[int, str]:
        out: dict[int, str] = {}
        for lst in lists:
            for p in lst:
                out[p.id] = p.name
        return out

    def compact_expense(e: dict, me_id: int, names: dict[int, str], my_amount: Any = None) -> dict:
        mine = next((p for p in e.get("expenseParticipants", []) if int(p["userId"]) == me_id), None)
        if mine is None and my_amount is not None:
            mine = {"amount": my_amount}
        payer = e.get("paidByUser") or {}
        return {
            "id": e["id"],
            "date": _iso_day(e.get("expenseDate")),
            "description": e.get("name"),
            "amount": fmt_cents(e.get("amount"), e.get("currency", "")),
            "category": e.get("category"),
            "split": e.get("splitType"),
            "paid_by": payer.get("name") or names.get(int(e.get("paidBy", 0)), str(e.get("paidBy"))),
            "my_balance": fmt_cents(mine["amount"], e.get("currency", "")) if mine else None,
        }

    # --- read tools ----------------------------------------------------------
    @mcp.tool(annotations=READ)
    async def whoami(ctx: Context) -> dict:
        """Who this connection acts as in SplitPro, plus friends and groups (with ids and members)."""
        cfg, sp = client_for(ctx)
        me, friends, groups = await context_data(sp)
        return {
            "client": cfg.name,
            "can_add_expenses": cfg.write,
            "me": {"id": me.id, "name": me.name},
            "friends": [{"id": f.id, "name": f.name} for f in friends],
            "groups": [
                {"id": g.get("group", g)["id"], "name": g.get("group", g)["name"],
                 "members": [m.name for m in group_members(g.get("group", g))]}
                for g in groups
            ],
            "default_group": settings.default_group,
        }

    @mcp.tool(annotations=READ)
    def list_categories() -> dict:
        """Valid expense categories: a section name (e.g. 'food') or one of its sub-categories (e.g. 'groceries')."""
        return {"categories": CATEGORIES, "default": "general"}

    @mcp.tool(annotations=READ)
    async def get_balances(
        ctx: Context,
        group: Annotated[str | None, Field(description="Group name or id. Omit for balances across all groups.")] = None,
    ) -> dict:
        """Who owes whom. Positive amount = that person owes me; negative = I owe them."""
        _, sp = client_for(ctx)
        me, friends, groups = await context_data(sp)
        if group:
            g = resolve_group(group, groups)
            details = await call(sp.group_details(int(g["id"])))
            names = names_by_id(group_members(details), friends, [me])
            rows = [
                {"with": names.get(int(b["friendId"]), str(b["friendId"])),
                 "amount": fmt_cents(b["amount"], b["currency"])}
                for b in details.get("groupBalances", [])
                if int(b["userId"]) == me.id and int(b["amount"]) != 0
            ]
            return {"group": details["name"], "me": me.name, "balances": rows,
                    "note": "positive = they owe me" if rows else "all settled"}
        data = await call(sp.balances())
        rows = []
        for b in data.get("balances", []):
            who = (b.get("friend") or {}).get("name") or str(b["friendId"])
            for c in b.get("currencies", []):
                if int(c["amount"]) != 0:
                    rows.append({"with": who, "amount": fmt_cents(c["amount"], c["currency"])})
        return {"me": me.name, "balances": rows, "note": "positive = they owe me" if rows else "all settled"}

    @mcp.tool(annotations=READ)
    async def list_expenses(
        ctx: Context,
        group: Annotated[str | None, Field(description="Group name or id. Defaults to the server's default group; 'all' for every expense I am part of.")] = None,
        search: Annotated[str | None, Field(description="Text match on description, category, group or payer name.")] = None,
        since: Annotated[str | None, Field(description="Earliest expense date, YYYY-MM-DD.")] = None,
        until: Annotated[str | None, Field(description="Latest expense date, YYYY-MM-DD.")] = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 25,
    ) -> dict:
        """Recent expenses, newest first. Amounts in currency units; my_balance is my net effect (positive = I get money back)."""
        _, sp = client_for(ctx)
        me, friends, groups = await context_data(sp)
        since_d = parse_day(since, settings.time_zone) if since else None
        until_d = parse_day(until, settings.time_zone) if until else None
        gref = group or settings.default_group
        use_group = None if (gref is None or str(gref).lower() == "all") else resolve_group(gref, groups)
        names = names_by_id(friends, [me])

        out: list[dict] = []
        cursor = None
        pages = 0
        truncated = False
        while len(out) < limit:
            pages += 1
            if pages > 30:
                truncated = True
                break
            if use_group:
                page = await call(sp.group_expenses(int(use_group["id"]), limit=100, cursor=cursor, search=search))
            else:
                page = await call(sp.all_expenses(limit=100, cursor=cursor, search=search))
            items = page.get("items", [])
            stop = False
            for raw in items:
                e = raw.get("expense", raw)  # getAllExpenses returns participant rows with nested expense
                d = date.fromisoformat(_iso_day(e.get("expenseDate")))
                if until_d and d > until_d:
                    continue
                if since_d and d < since_d:
                    if use_group:  # group list is sorted by expenseDate desc, so we are done
                        stop = True
                        break
                    continue
                out.append(compact_expense(e, me.id, names, raw.get("amount") if "expense" in raw else None))
                if len(out) >= limit:
                    break
            cursor = page.get("nextCursor")
            if stop or not cursor:
                break
        return {
            "group": use_group["name"] if use_group else "all",
            "count": len(out),
            "expenses": out,
            "more_available": bool(cursor) and len(out) >= limit,
            "scan_truncated": truncated,
        }

    @mcp.tool(annotations=READ)
    async def get_expense(ctx: Context, expense_id: str) -> dict:
        """Full details of one expense: participants with their share, notes, who added it."""
        _, sp = client_for(ctx)
        e = await call(sp.expense_details(expense_id.strip()))
        cur = e.get("currency", "")
        parts = []
        for p in e.get("expenseParticipants", []):
            share = (int(e["amount"]) - int(p["amount"])) if int(p["userId"]) == int(e["paidBy"]) else -int(p["amount"])
            parts.append({"name": (p.get("user") or {}).get("name") or str(p["userId"]),
                          "share": fmt_cents(share, cur), "balance": fmt_cents(p["amount"], cur)})
        return {
            "id": e["id"],
            "date": _iso_day(e.get("expenseDate")),
            "description": e.get("name"),
            "amount": fmt_cents(e.get("amount"), cur),
            "category": e.get("category"),
            "split": e.get("splitType"),
            "group": (e.get("group") or {}).get("name"),
            "paid_by": (e.get("paidByUser") or {}).get("name"),
            "added_by": (e.get("addedByUser") or {}).get("name"),
            "participants": parts,
            "notes": [n.get("note") for n in e.get("expenseNotes", [])],
            "has_receipt": bool(e.get("fileKey")),
            "deleted": bool(e.get("deletedAt")),
        }

    # --- write tools ---------------------------------------------------------
    def require_write(cfg: ClientConfig) -> None:
        if not cfg.write:
            raise ToolError(f"Client '{cfg.name}' is read-only; adding or changing expenses is disabled.")

    def build_shares(*, total: int, cur: str, me: Person, pool: list[Person], members: list[Person],
                     payer: Person, split_with: list[str] | None, exact_shares: dict[str, str] | None,
                     default_people: list[Person] | None) -> tuple[dict[int, int], str]:
        if exact_shares:
            shares: dict[int, int] = {}
            for name, val in exact_shares.items():
                p = resolve_person(name, me, pool)
                shares[p.id] = shares.get(p.id, 0) + to_cents_allow_zero(val, cur)
            split_type = "EXACT"
        else:
            if split_with:
                people: list[Person] = []
                for n in split_with:
                    p = resolve_person(n, me, pool)
                    if p.id not in {x.id for x in people}:
                        people.append(p)
            elif default_people:
                people = default_people
            else:
                raise UserInputError("Say who shares the cost (split_with)")
            shares = equal_shares(total, people, payer)
            split_type = "EQUAL"
        if members:
            member_ids = {m.id for m in members}
            if any(i not in member_ids for i in shares) or payer.id not in member_ids:
                raise UserInputError("Payer and everyone in the split must be members of the group")
        if me.id not in set(shares) | {payer.id}:
            raise UserInputError("You must be the payer or part of the split")
        return shares, split_type

    def describe(payload: dict, names: dict[int, str], group_name: str | None) -> str:
        cur = payload["currency"]
        shares = shares_from_participants(int(payload["amount"]), int(payload["paidBy"]), payload["participants"])
        share_lines = [f"{names.get(uid, uid)}: {fmt_cents(v, cur)}" for uid, v in shares.items() if v]
        return (
            f"{payload['name']} | {fmt_cents(payload['amount'], cur)} | {str(payload['expenseDate'])[:10]} | "
            f"category {payload['category']} | paid by {names.get(int(payload['paidBy']), payload['paidBy'])} | "
            f"{'group ' + group_name if group_name else 'no group'} | "
            f"{'equal' if payload['splitType'] == 'EQUAL' else 'exact'} split: " + ", ".join(share_lines)
        )

    def payload_from_details(e: dict) -> dict:
        """Current state of an expense in the write format (for edits and the audit log)."""
        out = {
            "expenseId": e["id"],
            "name": e["name"],
            "amount": int(e["amount"]),
            "currency": e["currency"],
            "paidBy": int(e["paidBy"]),
            "groupId": e.get("groupId"),
            "category": e.get("category") or "general",
            "splitType": e["splitType"],
            "participants": [{"userId": int(p["userId"]), "amount": int(p["amount"])} for p in e.get("expenseParticipants", [])],
            "expenseDate": e.get("expenseDate"),
        }
        if e.get("fileKey"):
            out["fileKey"] = e["fileKey"]
        return out

    async def editable(sp: SplitProClient, expense_id: str) -> dict:
        e = await call(sp.expense_details(expense_id.strip()))
        if e.get("deletedAt"):
            raise UserInputError("This expense is deleted")
        if e.get("splitType") in ("SETTLEMENT", "CURRENCY_CONVERSION", "ADJUSTMENT", "PERCENTAGE", "SHARE"):
            raise UserInputError(f"{e.get('splitType')} expenses can only be changed in the app")
        if e.get("recurrenceId"):
            raise UserInputError("Recurring expenses can only be changed in the app")
        return e

    @mcp.tool(annotations=READ)
    async def preview_expense(
        ctx: Context,
        description: Annotated[str, Field(min_length=1, max_length=200)],
        amount: Annotated[str, Field(description="Total in currency units, e.g. '42.80'. Not cents.")],
        category: Annotated[str | None, Field(description="See list_categories. Defaults to 'general'.")] = None,
        paid_by: Annotated[str, Field(description="'me' (default: the person this connection belongs to) or a person's name.")] = "me",
        group: Annotated[str | None, Field(description="Group name or id. Defaults to the server's default group. Use 'none' for a non-group expense with split_with.")] = None,
        split_with: Annotated[list[str] | None, Field(description="People sharing the cost equally (names or 'me'). Defaults to all group members, i.e. 50:50 in a two-person group.")] = None,
        exact_shares: Annotated[dict[str, str] | None, Field(description="Optional unequal split: name -> share in currency units; must add up to amount.")] = None,
        currency: Annotated[str | None, Field(description="ISO code; defaults to the group's or my currency.")] = None,
        expense_date: Annotated[str | None, Field(description="YYYY-MM-DD, defaults to today.")] = None,
        note: Annotated[str | None, Field(max_length=1000)] = None,
    ) -> dict:
        """Prepare a NEW expense without saving it. Returns a summary and preview_id.
        Show the summary to the user; call confirm_expense only after they agree."""
        cfg, sp = client_for(ctx)
        require_write(cfg)
        try:
            me, friends, groups = await context_data(sp)
            gref = group if group is not None else settings.default_group
            g = None
            if gref and str(gref).lower() not in ("none", "no", "-"):
                g = resolve_group(gref, groups)
            members = group_members(g) if g else []
            pool = members or friends
            cur = (currency or (g or {}).get("defaultCurrency") or me_currency(await call(sp.me()))).upper()
            total = to_cents(amount, cur)
            payer = resolve_person(paid_by, me, pool)
            shares, split_type = build_shares(total=total, cur=cur, me=me, pool=pool, members=members, payer=payer,
                                              split_with=split_with, exact_shares=exact_shares, default_people=members)
            payload: dict[str, Any] = {
                "name": description.strip(),
                "amount": total,
                "currency": cur,
                "paidBy": payer.id,
                "groupId": int(g["id"]) if g else None,
                "category": normalize_category(category),
                "splitType": split_type,
                "participants": participants_from_shares(total, payer, shares),
                "expenseDate": day_to_api(parse_day(expense_date, settings.time_zone), settings.time_zone),
            }
        except UserInputError as e:
            raise ToolError(str(e))
        if note and note.strip():
            payload["initialComment"] = note.strip()
        summary = describe(payload, names_by_id(pool, [me]), g["name"] if g else None)
        pv = previews.put(cfg.name, {"kind": "add", "expense": payload, "before": None}, summary)
        return {"preview_id": pv.id, "summary": summary, "expires_in_minutes": int(previews.ttl // 60),
                "next_step": "Show the summary to the user. Only after explicit approval call confirm_expense(preview_id)."}

    @mcp.tool(annotations=READ)
    async def preview_edit(
        ctx: Context,
        expense_id: str,
        description: Annotated[str | None, Field(max_length=200)] = None,
        amount: Annotated[str | None, Field(description="New total in currency units. An equal split is recalculated; an exact split needs exact_shares.")] = None,
        category: str | None = None,
        expense_date: Annotated[str | None, Field(description="YYYY-MM-DD")] = None,
        paid_by: Annotated[str | None, Field(description="'me' or a person's name.")] = None,
        split_with: Annotated[list[str] | None, Field(description="New equal split between these people.")] = None,
        exact_shares: Annotated[dict[str, str] | None, Field(description="New exact split: name -> share; must add up to the amount.")] = None,
    ) -> dict:
        """Prepare a CHANGE to an existing expense without saving it. Only the fields you pass change.
        Returns before/after and a preview_id; call confirm_expense only after the user agrees."""
        cfg, sp = client_for(ctx)
        require_write(cfg)
        try:
            e = await editable(sp, expense_id)
            me, friends, groups = await context_data(sp)
            before = payload_from_details(e)
            after = {k: v for k, v in before.items()}
            g = None
            if e.get("groupId") is not None:
                g = resolve_group(str(e["groupId"]), groups)
            members = group_members(g) if g else []
            pool = members or friends
            participants_people = [Person(id=int(p["userId"]), name=(p.get("user") or {}).get("name") or str(p["userId"]))
                                   for p in e.get("expenseParticipants", [])]
            cur = before["currency"]

            if description is not None and description.strip():
                after["name"] = description.strip()
            if category is not None:
                after["category"] = normalize_category(category)
            if expense_date is not None:
                after["expenseDate"] = day_to_api(parse_day(expense_date, settings.time_zone), settings.time_zone)

            total = to_cents(amount, cur) if amount is not None else before["amount"]
            payer = resolve_person(paid_by, me, pool + participants_people) if paid_by else \
                next((p for p in participants_people if p.id == before["paidBy"]), Person(before["paidBy"], str(before["paidBy"])))
            money_changed = amount is not None or paid_by is not None or split_with or exact_shares
            if money_changed:
                old_shares = shares_from_participants(before["amount"], before["paidBy"], before["participants"])
                if exact_shares or split_with:
                    shares, split_type = build_shares(total=total, cur=cur, me=me, pool=pool + participants_people,
                                                      members=members, payer=payer, split_with=split_with,
                                                      exact_shares=exact_shares, default_people=None)
                elif total != before["amount"]:
                    if before["splitType"] != "EQUAL":
                        raise UserInputError("This expense has an exact split; pass exact_shares for the new amount")
                    sharers = [p for p in participants_people if old_shares.get(p.id, 0) > 0]
                    shares, split_type = equal_shares(total, sharers, payer), "EQUAL"
                else:
                    shares, split_type = {k: v for k, v in old_shares.items() if v or k != before["paidBy"]}, before["splitType"]
                if me.id not in set(shares) | {payer.id}:
                    raise UserInputError("You must stay the payer or part of the split")
                after.update(amount=total, paidBy=payer.id, splitType=split_type,
                             participants=participants_from_shares(total, payer, shares))
        except UserInputError as err:
            raise ToolError(str(err))

        if after == before:
            raise ToolError("Nothing would change")
        names = names_by_id(pool, participants_people, [me])
        gname = g["name"] if g else None
        summary = f"BEFORE: {describe(before, names, gname)}\nAFTER:  {describe(after, names, gname)}"
        pv = previews.put(cfg.name, {"kind": "edit", "expense": after, "before": before}, summary)
        return {"preview_id": pv.id, "summary": summary, "expires_in_minutes": int(previews.ttl // 60),
                "next_step": "Show before/after to the user. Only after explicit approval call confirm_expense(preview_id)."}

    @mcp.tool(annotations=READ)
    async def preview_revert(ctx: Context, expense_id: str) -> dict:
        """Prepare undoing the most recent change made through this server to an expense (restores its earlier state).
        New expenses cannot be removed here; deleting works only in the SplitPro app."""
        cfg, sp = client_for(ctx)
        require_write(cfg)
        before = audit.last_before(expense_id.strip())
        if not before:
            raise ToolError("No earlier version of this expense is recorded here. Change it with preview_edit or in the app.")
        try:
            e = await editable(sp, expense_id)
        except UserInputError as err:
            raise ToolError(str(err))
        me, friends, groups = await context_data(sp)
        current = payload_from_details(e)
        people = [Person(id=int(p["userId"]), name=(p.get("user") or {}).get("name") or str(p["userId"]))
                  for p in e.get("expenseParticipants", [])]
        names = names_by_id(friends, people, [me])
        gname = (e.get("group") or {}).get("name")
        summary = f"NOW:      {describe(current, names, gname)}\nRESTORE:  {describe(before, names, gname)}"
        pv = previews.put(cfg.name, {"kind": "revert", "expense": before, "before": current}, summary)
        return {"preview_id": pv.id, "summary": summary, "expires_in_minutes": int(previews.ttl // 60),
                "next_step": "Show this to the user. Only after explicit approval call confirm_expense(preview_id)."}

    @mcp.tool(annotations=WRITE)
    async def confirm_expense(ctx: Context, preview_id: str) -> dict:
        """Save what preview_expense, preview_edit or preview_revert prepared. Only after the user approved that exact preview."""
        cfg, sp = client_for(ctx)
        require_write(cfg)
        try:
            pv = previews.take(cfg.name, preview_id)
        except UserInputError as e:
            raise ToolError(str(e))
        kind, payload = pv.payload["kind"], pv.payload["expense"]
        result = await call(sp.add_expenses([payload]))
        new_id = result[0]["id"] if result else payload.get("expenseId")
        audit.append({"client": cfg.name, "action": kind, "expense_id": new_id,
                      "before": pv.payload.get("before"), "after": payload})
        log.info("client=%s %s expense id=%s amount=%s %s", cfg.name, kind, new_id, payload["amount"], payload["currency"])
        return {"saved": True, "action": kind, "expense_id": new_id, "summary": pv.summary}

    # --- digest --------------------------------------------------------------
    @mcp.tool(annotations=READ)
    async def new_expenses_digest(
        ctx: Context,
        hours: Annotated[int, Field(ge=1, le=24 * 31, description="Look back this many hours (by when the expense was entered).")] = 24,
        group: Annotated[str | None, Field(description="Only this group; omit for all my groups.")] = None,
    ) -> dict:
        """Expenses ENTERED in the last N hours (not expense date), clustered by category area,
        with totals per area and per payer and my net balance change. Meant for a daily summary.
        `text` is a ready-to-send message (language set by the server, empty when nothing is new): send it unchanged."""
        _, sp = client_for(ctx)
        me, friends, groups = await context_data(sp)
        g = resolve_group(group, groups) if group else None
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        names = names_by_id(friends, [me])
        rows: list[dict] = []
        cursor = None
        for _ in range(20):
            page = await call(sp.all_expenses(limit=100, cursor=cursor))
            stop = False
            for raw in page.get("items", []):
                e = raw.get("expense", raw)
                created = datetime.fromisoformat(str(e["createdAt"]).replace("Z", "+00:00"))
                if created < since:
                    stop = True
                    break
                if e.get("deletedAt") or e.get("splitType") == "CURRENCY_CONVERSION":
                    continue
                if g and e.get("groupId") != g["id"]:
                    continue
                rows.append({**compact_expense(e, me.id, names, raw.get("amount")),
                             "section": category_section(e.get("category")),
                             "_amount": int(e["amount"]), "_mine": int(raw.get("amount") or 0),
                             "_cur": e.get("currency", ""), "_settle": e.get("splitType") == "SETTLEMENT",
                             "_added_by": names.get(int(e.get("addedBy") or 0))})
            cursor = page.get("nextCursor")
            if stop or not cursor:
                break

        clusters: dict[str, dict] = {}
        by_payer: dict[str, dict[str, int]] = {}
        net: dict[str, int] = {}
        settlements = []
        for r in rows:
            cur = r["_cur"]
            net[cur] = net.get(cur, 0) + r["_mine"]
            if r["_settle"]:
                settlements.append({k: v for k, v in r.items() if not k.startswith("_")})
                continue
            c = clusters.setdefault(r["section"], {"area": r["section"], "count": 0, "totals": {}, "expenses": []})
            c["count"] += 1
            c["totals"][cur] = c["totals"].get(cur, 0) + r["_amount"]
            c["expenses"].append({k: v for k, v in r.items() if not k.startswith("_") and k != "section"}
                                 | {"added_by": r["_added_by"]})
            p = by_payer.setdefault(r["paid_by"], {})
            p[cur] = p.get(cur, 0) + r["_amount"]

        fmt_tot = lambda d: ", ".join(fmt_cents(v, k) for k, v in sorted(d.items()))
        ordered = sorted(clusters.values(), key=lambda c: -sum(c["totals"].values()))
        for c in ordered:
            c["totals"] = fmt_tot(c["totals"])
        t = DIGEST_TEXT[settings.digest_language]
        lines = [t["head"].format(n=len(rows), h=hours) + (f" ({g['name']})" if g else "")]
        for c in ordered:
            lines.append("")
            lines.append(f"{t['areas'].get(c['area'], c['area'])}: {c['count']} × {c['totals']}")
            for e in c["expenses"]:
                lines.append(f"• {e['description']} {e['amount']} ({e['paid_by']}, {e['date']})")
        if settlements:
            lines.append("")
            lines.append(t["settlements"])
            for e in settlements:
                lines.append(f"• {e['amount']} {t['from']} {e['paid_by']} ({e['date']})")
        if by_payer:
            lines.append("")
            lines.append(t["paid"] + " " + "; ".join(f"{k} {fmt_tot(v)}" for k, v in by_payer.items()))
        if net:
            lines.append(t["balance"] + " " + ", ".join(
                ("+" if v > 0 else "") + fmt_cents(v, k) for k, v in sorted(net.items())))
        text = "\n".join(lines) if rows else ""
        return {
            "text": text,
            "period": f"last {hours} h (entered since {since.astimezone().strftime('%Y-%m-%d %H:%M %Z')})",
            "group": g["name"] if g else "all",
            "count": len(rows),
            "areas": ordered,
            "paid_by": {k: fmt_tot(v) for k, v in by_payer.items()},
            "settlements": settlements,
            "my_balance_change": fmt_tot(net) if net else "0",
            "note": "my_balance_change positive = others owe me more than before",
        }

    # --- health --------------------------------------------------------------
    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    return mcp, previews


DIGEST_TEXT = {
    "en": {
        "head": "SplitPro: {n} new expense(s) in the last {h} h",
        "areas": {"food": "Food", "home": "Home", "life": "Life", "travel": "Travel",
                  "utilities": "Utilities", "entertainment": "Entertainment", "general": "General"},
        "settlements": "Settlements:", "from": "from", "paid": "Paid:", "balance": "My balance:",
    },
    "de": {
        "head": "SplitPro: {n} neue Ausgabe(n) in den letzten {h} h",
        "areas": {"food": "Essen", "home": "Haushalt", "life": "Leben", "travel": "Unterwegs",
                  "utilities": "Nebenkosten", "entertainment": "Freizeit", "general": "Sonstiges"},
        "settlements": "Ausgleichszahlungen:", "from": "von", "paid": "Bezahlt:", "balance": "Mein Saldo:",
    },
}


def me_currency(me: dict) -> str:
    return (me.get("defaultCurrency") or me.get("currency") or "EUR")


def to_cents_allow_zero(value: str | float, currency: str) -> int:
    if str(value).strip() in ("0", "0.0", "0.00"):
        return 0
    return to_cents(value, currency)


def build_app(settings: Settings, *, transport=None):
    mcp, _ = build_server(settings, transport=transport)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=bool(settings.allowed_hosts),
        allowed_hosts=list(settings.allowed_hosts),
        allowed_origins=[f"https://{h}" for h in settings.allowed_hosts],
    )
    app = mcp.streamable_http_app(stateless_http=True, json_response=True, transport_security=security,
                                  host=settings.host)
    return BearerAuthMiddleware(app, settings)
