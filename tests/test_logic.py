import pytest

from splitpro_mcp.logic import (Person, PreviewStore, UserInputError, equal_shares, normalize_category,
                                participants_from_shares, resolve_person, to_cents)

A, B, C = Person(1, "Alice"), Person(2, "Bob"), Person(3, "Carol Example")


def test_to_cents():
    assert to_cents("42.80", "EUR") == 4280
    assert to_cents("12,5", "EUR") == 1250
    assert to_cents(7, "eur") == 700
    for bad in ("0", "-3", "1.234", "abc", "100000.01"):
        with pytest.raises(UserInputError):
            to_cents(bad, "EUR")
    with pytest.raises(UserInputError):
        to_cents("100", "JPY")


def test_categories():
    assert normalize_category(None) == "general"
    assert normalize_category("Groceries") == "groceries"
    assert normalize_category("food/other") == "food"
    assert normalize_category("food/diningout") == "diningOut"
    with pytest.raises(UserInputError):
        normalize_category("snacks")


def test_equal_split_odd_cent_goes_to_non_payer():
    shares = equal_shares(1001, [A, B], A)
    assert shares == {1: 500, 2: 501}
    parts = participants_from_shares(1001, A, shares)
    assert parts == [{"userId": 1, "amount": 501}, {"userId": 2, "amount": -501}]


def test_payer_not_in_split():
    parts = participants_from_shares(2000, A, {2: 2000})
    assert {p["userId"]: p["amount"] for p in parts} == {2: -2000, 1: 2000}


def test_shares_must_add_up():
    with pytest.raises(UserInputError):
        participants_from_shares(1000, A, {1: 400, 2: 500})


def test_resolve_person():
    assert resolve_person("me", A, [B, C]) == A
    assert resolve_person("bob", A, [B, C]) == B
    assert resolve_person("Carol", A, [B, C]) == C
    with pytest.raises(UserInputError):
        resolve_person("Ca", A, [B, C, Person(4, "Carla")])  # ambiguous
    with pytest.raises(UserInputError):
        resolve_person("Dave", A, [B, C])


def test_preview_is_one_shot_and_per_client():
    s = PreviewStore()
    p = s.put("assistant", {"a": 1}, "x")
    with pytest.raises(UserInputError):
        s.take("claude", p.id)
    assert s.take("assistant", p.id).payload == {"a": 1}
    with pytest.raises(UserInputError):
        s.take("assistant", p.id)


def test_preview_expires():
    s = PreviewStore(ttl=-1)
    p = s.put("assistant", {}, "x")
    with pytest.raises(UserInputError):
        s.take("assistant", p.id)
