from unittest.mock import MagicMock

from app.services.payees import PayeeSuggestion, suggest_payee
from app.services.payee_normalize import payee_fingerprint


def test_fingerprint_stable_across_ids():
    a = "CHECKCARD 07/08 AMAZON MKTPLACE AMZN.COM/BILL WA 9876543210"
    b = "CHECKCARD 08/01 AMAZON MKTPLACE AMZN.COM/BILL WA 1112223334"
    assert payee_fingerprint(a) == payee_fingerprint(b)


def test_suggest_uses_alias_when_present():
    db = MagicMock()
    txn = MagicMock()
    txn.bank_orig_description = "CHECKCARD AMAZON MKTPLACE 12345"
    txn.orig_description = None
    txn.description = "CHECKCARD AMAZON MKTPLACE 12345"
    txn.payee_id = None

    # Force alias path by stubbing _suggest_from_aliases via suggest flow:
    # First execute() for exact alias miss returns [], second path uses token scan.
    # Simpler: call suggest with payee_id set.
    payee = MagicMock()
    payee.canonical_name = "Amazon"
    db.get.return_value = payee
    txn.payee_id = 9

    # Make alias lookup return nothing
    db.execute.return_value.all.return_value = []

    hit = suggest_payee(db, txn)
    assert hit == PayeeSuggestion("Amazon", 1, "alias")


def test_suggest_falls_back_to_brand_list():
    db = MagicMock()
    txn = MagicMock()
    txn.bank_orig_description = "CHECKCARD 07/08 AMAZON MKTPLACE AMZN.COM/BILL WA 9876543210"
    txn.orig_description = None
    txn.description = txn.bank_orig_description
    txn.payee_id = None
    # Alias + history queries return nothing.
    db.execute.return_value.all.return_value = []

    hit = suggest_payee(db, txn)
    assert hit == PayeeSuggestion("Amazon", 0, "brand")


def test_neighboring_payees_only_aliased_and_ordered():
    from datetime import date
    from unittest.mock import MagicMock

    from app.services import payees as payee_service

    db = MagicMock()
    # execute() is called for before, exact, after, then usage stats
    # DB returns before-window in desc name order; service reverses to ascending.
    before_desc = [(1, "Apple"), (2, "Amazon")]
    exact = (3, "Quip")
    after = [(4, "Quip Nyc Inc"), (5, "Target")]
    stats_rows = [
        (1, 10, date(2026, 1, 1)),
        (2, 5, date(2026, 2, 1)),
        (3, 34, date(2026, 3, 1)),
        (4, 8, date(2026, 4, 1)),
        (5, 1, None),
    ]

    calls = {"n": 0}

    class Result:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

        def first(self):
            return self._rows[0] if self._rows else None

    def execute(stmt):
        calls["n"] += 1
        n = calls["n"]
        if n == 1:
            return Result(before_desc)
        if n == 2:
            return Result([exact])
        if n == 3:
            return Result(after)
        return Result(stats_rows)

    db.execute.side_effect = execute
    rows = payee_service.neighboring_payees(db, "Quip", before=2, after=2)
    assert [r.canonical_name for r in rows] == [
        "Amazon",
        "Apple",
        "Quip",
        "Quip Nyc Inc",
        "Target",
    ]
    assert rows[2].is_exact is True
    assert rows[2].use_count == 34
    assert rows[0].position == "before"
    assert rows[3].position == "after"


def test_neighboring_payees_strips_nearby_prefixes_before_search():
    from unittest.mock import MagicMock, patch

    from app.services import payees as payee_service

    db = MagicMock()
    db.execute.return_value.all.return_value = []
    db.execute.return_value.first.return_value = None
    cases = [
        ("CHECKCARD 1125 PUBLIX #160 YULEE FL", "PUBLIX #160 YULEE FL"),
        ("SQ *CALYPSO CAFE", "CALYPSO CAFE"),
        ("ICP*SafeSplash SwimLabs", "SafeSplash SwimLabs"),
    ]
    for raw, needle in cases:
        with patch.object(
            payee_service,
            "strip_nearby_search_prefixes",
            return_value=needle,
        ) as strip_fn:
            payee_service.neighboring_payees(db, raw, before=1, after=1)
            strip_fn.assert_called_once_with(raw)
