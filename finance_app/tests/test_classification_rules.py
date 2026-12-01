from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services import classification_rules as rules


def test_upsert_rule_creates_and_replaces_tags():
    db = MagicMock()
    db.scalar.return_value = None
    rule = SimpleNamespace(id=5, payee_id=9, spending_category_id=0, source="")
    db.add.side_effect = lambda obj: setattr(obj, "id", 5) if not hasattr(obj, "id") else None

    # First call: create rule (scalar None). Flush assigns via side effect on CategoryRule.
    created = []

    def add(obj):
        created.append(obj)
        if getattr(obj, "payee_id", None) is not None and not hasattr(obj, "id"):
            obj.id = 5

    db.add.side_effect = add
    result = rules.upsert_rule(
        db,
        payee_id=9,
        spending_category_id=3,
        tagged_event_ids=[10, 11, 10],
        source="learned",
    )
    assert result.payee_id == 9
    assert result.spending_category_id == 3
    assert any(getattr(o, "tagged_event_id", None) == 10 for o in created)
    assert any(getattr(o, "tagged_event_id", None) == 11 for o in created)


def test_upsert_rule_rejects_split_sentinel():
    db = MagicMock()
    try:
        rules.upsert_rule(db, payee_id=1, spending_category_id=-1)
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_learn_from_transactions_uses_tag_intersection():
    t1 = SimpleNamespace(id=1, payee_id=7, spending_category_id=3, external_id=101)
    t2 = SimpleNamespace(id=2, payee_id=7, spending_category_id=3, external_id=102)
    db = MagicMock()
    db.scalars.return_value.all.return_value = [t1, t2]

    with patch.object(rules, "_tag_ids_for_transaction", side_effect=[{1, 2, 3}, {2, 3, 9}]):
        with patch.object(rules, "upsert_rule") as upsert:
            n = rules.learn_from_transactions(db, [101, 102])
    assert n == 1
    upsert.assert_called_once_with(
        db,
        payee_id=7,
        spending_category_id=3,
        tagged_event_ids=[2, 3],
        source=rules.SOURCE_LEARNED,
    )


def test_learn_skips_when_categories_disagree():
    t1 = SimpleNamespace(id=1, payee_id=7, spending_category_id=3, external_id=101)
    t2 = SimpleNamespace(id=2, payee_id=7, spending_category_id=4, external_id=102)
    db = MagicMock()
    db.scalars.return_value.all.return_value = [t1, t2]
    with patch.object(rules, "upsert_rule") as upsert:
        assert rules.learn_from_transactions(db, [101, 102]) == 0
    upsert.assert_not_called()


def test_apply_bundle_attaches_missing_tags_only():
    txn = SimpleNamespace(id=50, spending_category_id=None)
    db = MagicMock()
    db.scalars.return_value.all.return_value = [10]
    rules.apply_bundle_to_transaction(
        db,
        txn,
        spending_category_id=3,
        tagged_event_ids=[10, 11],
        overwrite_category=False,
    )
    assert txn.spending_category_id == 3
    added_tags = [c.args[0].tagged_event_id for c in db.add.call_args_list]
    assert added_tags == [11]


def test_auto_classify_links_payee_then_applies_rule():
    txn = SimpleNamespace(
        id=9,
        payee_id=None,
        description="PUBLIX #123",
        bank_orig_description="PUBLIX #123",
        spending_category_id=None,
    )
    db = MagicMock()
    db.get.return_value = txn
    with patch.object(rules, "resolve_payee_id", return_value=44):
        with patch.object(rules, "apply_rule_to_transaction", return_value=True) as apply:
            with patch.object(rules, "bank_text_for_transaction", return_value="PUBLIX #123"):
                payee = SimpleNamespace(id=44, canonical_name="Publix")
                db.get.side_effect = lambda model, pk: txn if pk == 9 else payee
                assert rules.auto_classify_transaction(db, 9) is True
    assert txn.payee_id == 44
    assert txn.description == "Publix"
    apply.assert_called_once()


def test_suggest_classification_requires_payee_and_rule():
    txn = SimpleNamespace(external_id=1, payee_id=None)
    db = MagicMock()
    db.scalar.return_value = txn
    assert rules.suggest_classification(db, external_ids=[1]) is None

    txn.payee_id = 9
    with patch.object(rules, "get_rule_for_payee", return_value=None):
        assert rules.suggest_classification(db, external_ids=[1]) is None

    bundle = rules.RuleBundle(
        payee_id=9,
        spending_category_id=3,
        tag_ids=(1,),
        tag_names=("Core",),
        source="learned",
    )
    payee = SimpleNamespace(canonical_name="Publix")
    db.get.return_value = payee
    with patch.object(rules, "get_rule_for_payee", return_value=bundle):
        with patch.object(rules.txn_service, "category_label_for_id", return_value="Groceries"):
            hit = rules.suggest_classification(db, external_ids=[1])
    assert hit is not None
    assert hit.category_name == "Groceries"
    assert hit.tag_names == ("Core",)
    assert hit.payee_name == "Publix"


def test_assign_and_approve_wires_assign_tags_approve(monkeypatch):
    from app.services import transactions as txn_service

    calls = []

    def fake_assign(db, *, external_ids, category_id, commit=True):
        calls.append(("assign", category_id, commit))
        return 2

    def fake_attach(db, *, external_ids, tag_name, commit=True):
        calls.append(("tag", tag_name, commit))
        return 2, SimpleNamespace(id=1, tag=tag_name)

    def fake_approve(db, *, external_ids, commit=True):
        calls.append(("approve", commit))
        return 2

    monkeypatch.setattr(txn_service, "assign_categories", fake_assign)
    monkeypatch.setattr(txn_service, "attach_tag", fake_attach)
    monkeypatch.setattr(txn_service, "approve_categories", fake_approve)

    n = txn_service.assign_and_approve(
        MagicMock(),
        external_ids=[1, 2],
        category_id=5,
        tag_names=["Core", "Flex"],
        commit=True,
    )
    assert n == 2
    assert calls[0] == ("assign", 5, False)
    assert ("tag", "Core", False) in calls
    assert ("tag", "Flex", False) in calls
    assert calls[-1] == ("approve", True)
