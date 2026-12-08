from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.main import app
from app.services import classification_rules as rules


def test_delete_rule_removes_rule_and_tags():
    db = MagicMock()
    rule = SimpleNamespace(id=9, payee_id=3)
    db.scalar.return_value = rule
    assert rules.delete_rule(db, 3) is True
    db.execute.assert_called()
    db.delete.assert_called_once_with(rule)
    db.commit.assert_called_once()


def test_delete_rule_missing():
    db = MagicMock()
    db.scalar.return_value = None
    assert rules.delete_rule(db, 99) is False
    db.delete.assert_not_called()


def test_apply_rule_to_needs_stamps_bundle():
    db = MagicMock()
    bundle = rules.RuleBundle(
        payee_id=4,
        spending_category_id=7,
        tag_ids=(1, 2),
        tag_names=("Core", "Flex"),
        source="user",
    )
    t1 = SimpleNamespace(id=10, payee_id=4, spending_category_id=None)
    t2 = SimpleNamespace(id=11, payee_id=4, spending_category_id=None)
    db.scalars.return_value.all.return_value = [t1, t2]

    with patch.object(rules, "get_rule_for_payee", return_value=bundle):
        with patch.object(rules, "apply_bundle_to_transaction") as apply:
            n = rules.apply_rule_to_needs(db, 4)
    assert n == 2
    assert apply.call_count == 2
    db.commit.assert_called_once()


def test_apply_rule_to_needs_no_rule():
    db = MagicMock()
    with patch.object(rules, "get_rule_for_payee", return_value=None):
        assert rules.apply_rule_to_needs(db, 4) == 0


def test_upsert_rule_from_names_resolves_tags():
    db = MagicMock()
    tag_a = SimpleNamespace(id=10)
    tag_b = SimpleNamespace(id=11)
    bundle = rules.RuleBundle(
        payee_id=5,
        spending_category_id=2,
        tag_ids=(10, 11),
        tag_names=("A", "B"),
        source="user",
    )

    with patch.object(rules.txn_service, "get_or_create_tag", side_effect=[tag_a, tag_b]) as get_tag:
        with patch.object(rules, "upsert_rule") as upsert:
            with patch.object(rules, "get_rule_for_payee", return_value=bundle):
                result = rules.upsert_rule_from_names(
                    db,
                    payee_id=5,
                    spending_category_id=2,
                    tag_names=["A", "B", ""],
                )
    assert result.payee_id == 5
    upsert.assert_called_once_with(
        db,
        payee_id=5,
        spending_category_id=2,
        tagged_event_ids=[10, 11],
        source=rules.SOURCE_USER,
    )
    assert get_tag.call_count == 2


def test_apply_selected_sums():
    db = MagicMock()
    with patch.object(rules, "apply_rule_to_needs", side_effect=[3, 0, 5]) as apply:
        n = rules.apply_rules_to_needs_selected(db, [1, 2, 1, 3])
    assert n == 8
    # de-duped to 1, 2, 3
    assert apply.call_count == 3


def test_ignore_and_unignore_recommendation_roundtrip():
    store = {}

    def get_setting(db, key):
        return store.get(key)

    def set_setting(db, key, value, *, commit=False):
        store[key] = value

    db = MagicMock()
    with patch("app.services.app_settings.get_setting", side_effect=get_setting):
        with patch("app.services.app_settings.set_setting", side_effect=set_setting):
            names = rules.ignore_recommendation(db, "Amazon")
            assert names == ["Amazon"]
            assert rules.list_ignored_recommendation_names(db) == ["Amazon"]
            names = rules.unignore_recommendation(db, "amazon")
            assert names == []
            assert rules.list_ignored_recommendation_names(db) == []


def test_anti_alias_roundtrip_and_link_skip():
    from app.services.payee_normalize import anti_alias_fingerprint, payee_fingerprint

    store = {}

    def get_setting(db, key):
        return store.get(key)

    def set_setting(db, key, value, *, commit=False):
        store[key] = value

    yulee = "CHECKCARD 1125 PUBLIX #160 YULEE FL XXXXX4663"
    franklin = "CHECKCARD 0608 PUBLIX #176 FRANKLIN TN XXXXX4663"
    payee = SimpleNamespace(id=8, canonical_name="Publix")
    yulee_txn = SimpleNamespace(
        payee_id=None,
        description=yulee,
        bank_orig_description=yulee,
        orig_description=None,
        source_external_id="sf-yulee-1",
    )
    franklin_txn = SimpleNamespace(
        payee_id=None,
        description=franklin,
        bank_orig_description=franklin,
        orig_description=None,
        source_external_id="sf-franklin-1",
    )
    db = MagicMock()
    db.get.return_value = payee
    db.scalars.return_value.all.return_value = [yulee_txn, franklin_txn]
    key = f"desc:{payee_fingerprint(franklin)}"

    with patch("app.services.app_settings.get_setting", side_effect=get_setting):
        with patch("app.services.app_settings.set_setting", side_effect=set_setting):
            entries = rules.add_anti_alias(db, bank_text=yulee, source_external_id="sf-yulee-1")
            assert entries[0]["key"] == anti_alias_fingerprint(yulee)
            assert entries[0].get("source_external_id") == "sf-yulee-1"
            assert "bank_text" not in entries[0]
            assert anti_alias_fingerprint(yulee).lower() in rules.list_anti_alias_keys(db)
            with patch("app.services.payees._ensure_aliases"):
                _, linked, _ = rules.link_candidate_groups(
                    db,
                    payee_id=8,
                    group_keys=[key],
                    apply=False,
                )
            assert linked == 1
            assert yulee_txn.payee_id is None
            assert franklin_txn.payee_id == 8
            rules.remove_anti_alias(db, key=anti_alias_fingerprint(yulee))
            assert rules.list_anti_alias_keys(db) == set()


def test_link_candidate_groups_links_matching_keys():
    from app.services.payee_normalize import payee_fingerprint

    payee = SimpleNamespace(id=8, canonical_name="Publix")
    raw = "PUBLIX #176 08/03 MOBILE PURCHASE FRANKLIN TN"
    txn = SimpleNamespace(
        payee_id=None,
        description=raw,
        bank_orig_description=raw,
        orig_description=None,
        source_external_id=None,
    )
    key = f"desc:{payee_fingerprint(raw)}"
    db = MagicMock()
    db.get.return_value = payee
    db.scalars.return_value.all.return_value = [txn]

    with patch("app.services.payees._ensure_aliases"):
        with patch.object(rules, "list_anti_alias_keys", return_value=set()):
            with patch.object(rules, "list_anti_alias_entries", return_value=[]):
                with patch.object(rules, "apply_rule_to_needs", return_value=4) as apply:
                    out_payee, linked, applied = rules.link_candidate_groups(
                        db,
                        payee_id=8,
                        group_keys=[key],
                        apply=True,
                    )
    assert out_payee is payee
    assert linked == 1
    assert applied == 4
    assert txn.payee_id == 8
    assert txn.description == "Publix"
    apply.assert_called_once()


def test_match_line_from_txn_includes_date_amount_text():
    from datetime import date
    from decimal import Decimal

    txn = SimpleNamespace(
        accounting_date=date(2026, 12, 1),
        transaction_date=date(2026, 11, 30),
        amount=Decimal("-12.34"),
        description="STARBUCKS",
        bank_orig_description="STARBUCKS #1",
        orig_description=None,
        external_id=99,
    )
    with patch("app.services.classification_rules.bank_text_for_transaction", return_value="STARBUCKS #1"):
        line = rules._match_line_from_txn(txn)
    assert line.date == "2026-12-01"
    assert line.amount == "-12.34"
    assert line.bank_text == "STARBUCKS #1"
    assert "2026-12-01" in line.as_pipe_line()


def test_matches_popover_max_is_fifty():
    assert rules.MATCHES_POPOVER_MAX == 50


def test_link_candidate_groups_respects_timeline_dates():
    """Link count must match the Payees board timeline, not all-time fingerprint hits."""
    from datetime import date

    from app.services.payee_normalize import payee_fingerprint

    payee = SimpleNamespace(id=8, canonical_name="Starbucks")
    raw = "STARBUCKS STORE 12345"
    key = f"desc:{payee_fingerprint(raw)}"
    in_range = SimpleNamespace(
        payee_id=None,
        description=raw,
        bank_orig_description=raw,
        orig_description=None,
    )
    db = MagicMock()
    db.get.return_value = payee
    # Query already date-filtered by the service; only in-range rows returned.
    db.scalars.return_value.all.return_value = [in_range]

    with patch("app.services.payees._ensure_aliases"):
        with patch.object(rules, "list_anti_alias_keys", return_value=set()):
            with patch.object(rules, "list_anti_alias_entries", return_value=[]):
                with patch.object(rules, "_needs_date_clauses", return_value=[]) as date_clauses:
                    _, linked, _ = rules.link_candidate_groups(
                        db,
                        payee_id=8,
                        group_keys=[key],
                        apply=False,
                        start_date=date(2026, 11, 1),
                        end_date=date(2026, 12, 6),
                    )
    assert linked == 1
    date_clauses.assert_called_once_with(date(2026, 11, 1), date(2026, 12, 6))
    assert in_range.payee_id == 8


def test_link_candidate_groups_brand_sweep_covers_mask_fragments():
    """Brand Link should catch CHECKCARD mask variants even if keys omit them."""
    payee = SimpleNamespace(id=8, canonical_name="Publix")
    raw = (
        "CHECKCARD  1125 PUBLIX #160                                 "
        "FRANKLIN     TN XXXXX4663XXXXXXXXXX6647"
    )
    txn = SimpleNamespace(
        payee_id=None,
        description=raw,
        bank_orig_description=raw,
        orig_description=None,
        source_external_id=None,
    )
    db = MagicMock()
    db.get.return_value = payee
    db.scalars.return_value.all.return_value = [txn]

    with patch("app.services.payees._ensure_aliases"):
        with patch.object(rules, "list_anti_alias_keys", return_value=set()):
            with patch.object(rules, "list_anti_alias_entries", return_value=[]):
                _, linked, _ = rules.link_candidate_groups(
                    db,
                    payee_id=8,
                    payee_name="Publix",
                    group_keys=["desc:OTHER"],  # intentional miss on fingerprint
                    apply=False,
                )
    assert linked == 1
    assert txn.payee_id == 8
    assert txn.description == "Publix"


def test_matches_page_offset_limit():
    from datetime import date
    from decimal import Decimal

    txns = []
    for i in range(5):
        txns.append(
            SimpleNamespace(
                id=i + 1,
                accounting_date=date(2026, 12, 5 - i),
                transaction_date=date(2026, 12, 5 - i),
                amount=Decimal("-1.00"),
                description=f"PUBLIX #{i}",
                bank_orig_description=f"PUBLIX #{i} FRANKLIN TN",
                orig_description=None,
                external_id=100 + i,
                source_external_id=None,
            )
        )
    db = MagicMock()
    with patch.object(rules, "collect_unlinked_groups", return_value={"desc:PUBLIX": txns}):
        with patch.object(rules, "list_anti_alias_keys", return_value=set()):
            with patch.object(rules, "list_anti_alias_entries", return_value=[]):
                page1, total = rules.list_needs_txn_match_lines(
                    db, group_keys=["desc:PUBLIX"], offset=0, limit=2
                )
                page2, total2 = rules.list_needs_txn_match_lines(
                    db, group_keys=["desc:PUBLIX"], offset=2, limit=2
                )
    assert total == total2 == 5
    assert len(page1) == 2
    assert len(page2) == 2
    assert page1[0].bank_text != page2[0].bank_text
    assert page1[0].anti_alias_key


def test_rules_page_smoke_payees_and_manage():
    empty = rules.PayeeRulePage(
        items=[],
        total=0,
        page=1,
        page_size=100,
        total_pages=1,
        needs_rows_covered=0,
        rules_total=0,
        missing_rule_count=0,
    )
    client = TestClient(app)
    with patch.object(rules, "list_needs_payee_rows", return_value=empty):
        with patch.object(rules, "list_all_rules", return_value=empty):
            with patch("app.routers.pages.rules_service.list_needs_payee_rows", return_value=empty):
                with patch("app.routers.pages.rules_service.list_all_rules", return_value=empty):
                    with patch("app.routers.pages.txn_service.list_categories", return_value=[]):
                        with patch("app.routers.pages.txn_service.list_tags", return_value=[]):
                            payees = client.get("/rules?view=payees")
                            legacy = client.get("/rules?view=needs")
                            manage = client.get("/rules?view=manage")
    assert payees.status_code == 200
    assert "Mappings" in payees.text
    assert "Match messy bank text" in payees.text
    assert "Set category" not in payees.text
    assert 'href="/rules?view=manage"' in payees.text
    assert legacy.status_code == 200
    assert "Match messy bank text" in legacy.text
    assert manage.status_code == 200
    assert "Mappings" in manage.text
    assert "Category rules" in manage.text
    assert "Delete removes the rule only" in manage.text
    assert "Apply to uncategorized" in manage.text or "Saved category mappings" in manage.text
    assert "Cat rules" not in manage.text.split("<nav")[1].split("</nav>")[0]


def test_rules_api_list_endpoints_smoke():
    empty = rules.PayeeRulePage(
        items=[],
        total=0,
        page=1,
        page_size=5,
        total_pages=1,
        needs_rows_covered=0,
        rules_total=0,
        missing_rule_count=0,
    )
    client = TestClient(app)
    with patch("app.routers.api.rules_service.list_needs_payee_rows", return_value=empty):
        with patch("app.routers.api.rules_service.list_all_rules", return_value=empty):
            payees = client.get("/api/rules/payees?view=payees&page_size=5")
            manage = client.get("/api/rules/payees?view=manage&page_size=5")
    assert payees.status_code == 200
    body = payees.json()
    assert "items" in body
    assert "total" in body
    assert manage.status_code == 200
    assert "items" in manage.json()


def test_payees_board_sorts_recommendations_before_orphans():
    from app.services.payee_normalize import payee_fingerprint

    brand_raw = "PUBLIX #176 08/03 MOBILE PURCHASE FRANKLIN TN"
    orphan_raw = "WEIRD LOCAL MERCHANT 08/03 PURCHASE FRANKLIN TN"
    brand_txn = SimpleNamespace(
        id=1,
        payee_id=None,
        description=brand_raw,
        bank_orig_description=brand_raw,
        orig_description=None,
        external_id=101,
    )
    orphan_txn = SimpleNamespace(
        id=2,
        payee_id=None,
        description=orphan_raw,
        bank_orig_description=orphan_raw,
        orig_description=None,
        external_id=102,
    )
    # Orphan has more txns so count-only sort would put it first.
    orphan_group = [orphan_txn, SimpleNamespace(**{**orphan_txn.__dict__, "id": 3, "external_id": 103})]
    db = MagicMock()
    db.scalars.return_value.all.return_value = []  # no category rules
    db.execute.return_value.all.return_value = []

    def suggest(db, sample):
        raw = sample.bank_orig_description or ""
        if "PUBLIX" in raw:
            return ("Publix", "brand")
        return None

    with patch.object(rules, "_suggest_for_unlinked_group", side_effect=suggest):
        with patch.object(rules, "_payee_by_name", return_value=None):
            with patch.object(rules, "_ignored_name_keys", return_value=set()):
                with patch.object(rules, "list_mapped_bank_texts", return_value=[]):
                    with patch.object(rules, "_alias_names", return_value=()):
                        with patch.object(
                            rules,
                            "collect_unlinked_groups",
                            return_value={
                                f"desc:{payee_fingerprint(brand_raw)}": [brand_txn],
                                f"desc:{payee_fingerprint(orphan_raw)}": orphan_group,
                            },
                        ):
                            page = rules.list_needs_payee_rows(db, min_count=1, page_size=50)

    assert page.total == 2
    assert page.items[0].payee_name == "Publix"
    assert page.items[0].recommendation_source == "brand"
    assert page.items[1].recommendation_source is None
    assert page.items[1].candidate_count == 2


def test_needs_row_folds_brand_candidates():
    """Publix-like bank blobs recommend Publix and expose mapped samples."""
    from app.services.payee_normalize import payee_fingerprint

    raw = "PUBLIX #176 08/03 MOBILE PURCHASE FRANKLIN TN"
    txn = SimpleNamespace(
        id=1,
        payee_id=None,
        description=raw,
        bank_orig_description=raw,
        orig_description=None,
        external_id=101,
    )
    payee = SimpleNamespace(id=9, canonical_name="Publix")
    db = MagicMock()
    db.execute.return_value.all.return_value = []  # no linked Needs
    db.scalars.return_value.all.return_value = [9]  # rule payee ids
    db.get.return_value = payee

    with patch.object(rules, "get_rule_for_payee") as get_rule:
        get_rule.return_value = rules.RuleBundle(
            payee_id=9,
            spending_category_id=3,
            tag_ids=(1,),
            tag_names=("Core",),
            source="learned",
        )
        with patch.object(rules.txn_service, "category_label_for_id", return_value="Groceries"):
            with patch.object(rules, "list_mapped_bank_texts", return_value=["PUBLIX #100 NASHVILLE TN"]):
                with patch.object(rules, "_alias_names", return_value=("PUBLIX #100 NASHVILLE TN",)):
                    with patch.object(rules, "_suggest_for_unlinked_group", return_value=("Publix", "brand")):
                        with patch.object(rules, "_payee_by_name", return_value=payee):
                            with patch.object(rules, "_ignored_name_keys", return_value=set()):
                                with patch.object(rules, "collect_unlinked_groups", return_value={
                                    f"desc:{payee_fingerprint(raw)}": [txn],
                                }):
                                    page = rules.list_needs_payee_rows(db, min_count=1, page_size=50)

    assert page.total == 1
    row = page.items[0]
    assert row.payee_name == "Publix"
    assert row.payee_id == 9
    assert row.candidate_count == 1
    assert raw in row.candidate_samples
    assert row.mapped_samples == ("PUBLIX #100 NASHVILLE TN",)
    assert row.recommendation_source == "brand"
    assert f"desc:{payee_fingerprint(raw)}" in row.candidate_group_keys
