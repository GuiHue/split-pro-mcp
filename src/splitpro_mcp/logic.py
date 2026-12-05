"""Pure helpers: money, categories, name resolution, split maths, previews.

The SplitPro write format is easy for a model to get wrong (integer cents, and
each participant's amount is a signed *balance* that must sum to zero), so the
model never builds it. It passes human terms; this module computes the payload.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

# Mirrors src/lib/category.ts in SplitPro v2.2.0. Stored values are either a
# section name (e.g. "food") or a sub-category (e.g. "groceries"); "other" is
# never stored, the section name is used instead.
CATEGORIES: dict[str, list[str]] = {
    "entertainment": ["games", "movies", "music", "sports"],
    "food": ["diningOut", "groceries", "liquor"],
    "home": ["electronics", "furniture", "supplies", "maintenance", "mortgage", "pets", "rent", "services"],
    "life": ["childcare", "clothing", "education", "gifts", "insurance", "medical", "taxes"],
    "travel": ["bicycle", "bus", "train", "car", "fuel", "hotel", "parking", "plane", "taxi"],
    "utilities": ["cleaning", "electricity", "gas", "internet", "trash", "phone", "water"],
    "general": [],
}
_CATEGORY_LOOKUP = {c.lower(): c for sec, subs in CATEGORIES.items() for c in [sec, *subs]}

# Only currencies with two minor digits are supported for writes.
ZERO_DECIMAL_CURRENCIES = {"JPY", "KRW", "VND", "CLP", "ISK", "HUF", "TWD", "UGX", "XAF", "XOF"}

MAX_AMOUNT_CENTS = 10_000_000  # 100,000.00, guards against "4200" meaning 4200 EUR by accident

PREVIEW_TTL_SECONDS = 15 * 60


class UserInputError(ValueError):
    """An error the model should see and can fix by changing its arguments."""


# --- money ------------------------------------------------------------------

def to_cents(amount: float | int | str, currency: str) -> int:
    if currency.upper() in ZERO_DECIMAL_CURRENCIES:
        raise UserInputError(f"{currency} has no minor unit; only 2-decimal currencies are supported for writes")
    try:
        value = Decimal(str(amount).replace(",", "."))
    except InvalidOperation:
        raise UserInputError(f"Not a number: {amount!r}")
    if value <= 0:
        raise UserInputError("Amount must be positive (refunds and settlements are not supported here)")
    if value != value.quantize(Decimal("0.01")):
        raise UserInputError("Amount has more than two decimals")
    cents = int((value * 100).to_integral_value(ROUND_HALF_UP))
    if cents > MAX_AMOUNT_CENTS:
        raise UserInputError("Amount is above 100,000; add it in the app if it is real")
    return cents


def fmt_cents(cents: int | str | None, currency: str = "") -> str:
    if cents is None:
        return "?"
    c = int(cents)
    sign = "-" if c < 0 else ""
    c = abs(c)
    return f"{sign}{c // 100}.{c % 100:02d}{(' ' + currency) if currency else ''}"


# --- categories --------------------------------------------------------------

def normalize_category(value: str | None) -> str:
    if not value or not value.strip():
        return "general"
    v = value.strip()
    if "/" in v:  # accept "food/groceries"
        section, _, sub = v.partition("/")
        v = section if sub.strip().lower() in ("", "other") else sub
    found = _CATEGORY_LOOKUP.get(v.strip().lower())
    if not found:
        raise UserInputError(f"Unknown category {value!r}. Call list_categories for valid values.")
    return found


# --- users and groups --------------------------------------------------------

@dataclass(frozen=True)
class Person:
    id: int
    name: str
    email: str | None = None


def person_from(user: dict) -> Person:
    return Person(id=int(user["id"]), name=(user.get("name") or user.get("email") or f"user {user['id']}"),
                  email=user.get("email"))


def resolve_person(ref: str, me: Person, candidates: list[Person]) -> Person:
    r = ref.strip().lower()
    if r in ("me", "ich", "myself", "i"):
        return me
    pool = {p.id: p for p in [me, *candidates]}.values()
    exact = [p for p in pool if p.name.lower() == r or (p.email or "").lower() == r]
    if len(exact) == 1:
        return exact[0]
    partial = [p for p in pool if p.name.lower().startswith(r) or r in p.name.lower().split()]
    if len(partial) == 1:
        return partial[0]
    if not partial and not exact:
        names = ", ".join(sorted(p.name for p in pool))
        raise UserInputError(f"No person matches {ref!r}. Known: {names}")
    names = ", ".join(sorted(p.name for p in (exact or partial)))
    raise UserInputError(f"{ref!r} is ambiguous: {names}")


def resolve_group(ref: str | int, groups: list[dict]) -> dict:
    flat = [g.get("group", g) for g in groups]
    s = str(ref).strip()
    if s.isdigit():
        for g in flat:
            if int(g["id"]) == int(s):
                return g
    exact = [g for g in flat if g["name"].lower() == s.lower()]
    if len(exact) == 1:
        return exact[0]
    partial = [g for g in flat if s.lower() in g["name"].lower()]
    if len(partial) == 1:
        return partial[0]
    names = ", ".join(sorted(g["name"] for g in flat)) or "(none)"
    if not partial:
        raise UserInputError(f"No group matches {ref!r}. Your groups: {names}")
    raise UserInputError(f"Group {ref!r} is ambiguous: {', '.join(g['name'] for g in partial)}")


# --- dates -------------------------------------------------------------------

def parse_day(value: str | None, tz: str) -> date:
    if not value:
        return datetime.now(ZoneInfo(tz)).date()
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        raise UserInputError(f"Date must be YYYY-MM-DD, got {value!r}")


def day_to_api(d: date, tz: str) -> str:
    # Noon local time keeps the calendar day stable in every UI time zone.
    return datetime.combine(d, dtime(12, 0), ZoneInfo(tz)).isoformat()


# --- split maths -------------------------------------------------------------

def equal_shares(total: int, people: list[Person], payer: Person) -> dict[int, int]:
    """Split ``total`` cents equally; leftover cents go to non-payers first, in list order."""
    n = len(people)
    base, rest = divmod(total, n)
    shares = {p.id: base for p in people}
    order = [p for p in people if p.id != payer.id] + [p for p in people if p.id == payer.id]
    for p in order[:rest]:
        shares[p.id] += 1
    return shares


def participants_from_shares(total: int, payer: Person, shares: dict[int, int]) -> list[dict[str, int]]:
    """Turn cost shares into SplitPro participant balances (payer positive, sum zero)."""
    if sum(shares.values()) != total:
        raise UserInputError(f"Shares add up to {fmt_cents(sum(shares.values()))}, expected {fmt_cents(total)}")
    if any(v < 0 for v in shares.values()):
        raise UserInputError("Shares cannot be negative")
    ids = list(shares)
    if payer.id not in shares:
        ids.append(payer.id)
    parts = []
    for uid in ids:
        share = shares.get(uid, 0)
        amount = (total - share) if uid == payer.id else -share
        parts.append({"userId": uid, "amount": amount})
    assert sum(p["amount"] for p in parts) == 0
    return parts


# --- previews ----------------------------------------------------------------

@dataclass
class Preview:
    id: str
    client: str
    payload: dict[str, Any]
    summary: str
    expires_at: float
    fingerprint: str = field(default="")


class PreviewStore:
    """Holds unconfirmed expenses per client. Confirm is one-shot and expires."""

    def __init__(self, ttl: float = PREVIEW_TTL_SECONDS):
        self.ttl = ttl
        self._items: dict[str, Preview] = {}

    def _gc(self) -> None:
        now = time.monotonic()
        for k in [k for k, v in self._items.items() if v.expires_at < now]:
            del self._items[k]

    def put(self, client: str, payload: dict[str, Any], summary: str) -> Preview:
        self._gc()
        fp = hashlib.sha256(repr(sorted(payload.items())).encode()).hexdigest()[:12]
        pid = "pv_" + secrets.token_urlsafe(9)
        p = Preview(id=pid, client=client, payload=payload, summary=summary,
                    expires_at=time.monotonic() + self.ttl, fingerprint=fp)
        self._items[pid] = p
        return p

    def take(self, client: str, preview_id: str) -> Preview:
        self._gc()
        p = self._items.get(preview_id.strip())
        if p is None or p.client != client:
            raise UserInputError("Unknown or expired preview_id. Call preview_expense again.")
        del self._items[p.id]
        return p


# --- edits, digest, audit ---------------------------------------------------

_SECTION_OF = {c.lower(): sec for sec, subs in CATEGORIES.items() for c in [sec, *subs]}


def category_section(category: str | None) -> str:
    return _SECTION_OF.get((category or "general").lower(), "general")


def shares_from_participants(amount: int, paid_by: int, participants: list[dict]) -> dict[int, int]:
    """Recover each person's cost share from SplitPro's signed balances."""
    out = {}
    for p in participants:
        uid, bal = int(p["userId"]), int(p["amount"])
        out[uid] = (amount - bal) if uid == paid_by else -bal
    return out


class AuditLog:
    """Append-only JSONL record of every write, with the full 'before' state of edits.

    SplitPro's API cannot delete, so this is the undo path: revert_expense
    restores an edited expense from its last 'before' entry.
    """

    def __init__(self, path: str | None):
        self.path = path

    def append(self, entry: dict[str, Any]) -> None:
        if not self.path:
            return
        import json, os
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": datetime.now().astimezone().isoformat(), **entry}, default=str) + "\n")

    def last_before(self, expense_id: str) -> dict[str, Any] | None:
        if not self.path:
            return None
        import json, os
        if not os.path.exists(self.path):
            return None
        found = None
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("expense_id") == expense_id and e.get("action") == "edit" and e.get("before"):
                    found = e["before"]
        return found
