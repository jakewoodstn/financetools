from decimal import Decimal

from app.services.payee_normalize import (
    anti_alias_fingerprint,
    fingerprint_tokens,
    looks_like_clean_payee_name,
    normalize_payee_text,
    payee_fingerprint,
    payee_prefix_key,
    strip_checkcard_mmdd_prefix,
    strip_nearby_search_prefixes,
)


def test_strip_nearby_search_prefixes():
    raw = "CHECKCARD  1125 PUBLIX #160                                 YULEE        FL"
    assert strip_nearby_search_prefixes(raw) == (
        "PUBLIX #160                                 YULEE        FL"
    )
    assert strip_nearby_search_prefixes("CHKCARD 0608 AMAZON MKTPLACE") == "AMAZON MKTPLACE"
    assert strip_nearby_search_prefixes("SQ *CALYPSO CAFE 08/02 PURCHASE NASHVILLE TN") == (
        "CALYPSO CAFE 08/02 PURCHASE NASHVILLE TN"
    )
    assert strip_nearby_search_prefixes("ICP*SafeSplash SwimLabs 01/25 PURCHASE TN") == (
        "SafeSplash SwimLabs 01/25 PURCHASE TN"
    )
    assert strip_nearby_search_prefixes("SQ*Coffee Cake Guys") == "Coffee Cake Guys"
    assert strip_nearby_search_prefixes("ICP *SafeSplash") == "SafeSplash"
    # Slash dates / no MMDD — leave CHECKCARD alone (only bare MMDD).
    assert strip_nearby_search_prefixes("CHECKCARD 07/08 AMAZON") == "CHECKCARD 07/08 AMAZON"
    assert strip_nearby_search_prefixes("CHECKCARD AMAZON") == "CHECKCARD AMAZON"
    assert strip_nearby_search_prefixes("Publix") == "Publix"
    assert strip_nearby_search_prefixes("CHECKCARD 9999 NOPE") == "CHECKCARD 9999 NOPE"
    # Alias kept for older call sites / tests.
    assert strip_checkcard_mmdd_prefix("SQ *DAFU SAUCES LLC") == "DAFU SAUCES LLC"


def test_strips_checkcard_dates_and_ids():
    raw = "CHECKCARD 07/08 AMAZON MKTPLACE 1234567890 SEATTLE WA"
    assert payee_fingerprint(raw) == "AMAZON MKTPLACE"


def test_checkcard_mmdd_and_card_mask_collapse():
    # Bare MMDD + unique card-mask tails must not create per-txn fingerprints.
    a = "CHECKCARD  1125 PUBLIX #160                                 FRANKLIN     TN XXXXX4663XXXXXXXXXX6647"
    b = "CHECKCARD  0608 PUBLIX #160                                 FRANKLIN     TN XXXXX4663XXXXXXXXXX6720"
    c = "PUBLIX #160 04/25 PURCHASE FRANKLIN TN"
    assert payee_fingerprint(a) == payee_fingerprint(b) == "PUBLIX"
    assert payee_fingerprint(c) == "PUBLIX"


def test_mobile_is_noise_token():
    assert payee_fingerprint("PUBLIX #160 12/04 MOBILE PURCHASE FRANKLIN TN") == "PUBLIX"


def test_strips_card_mask_and_digit_runs():
    raw = "POS SHELL OIL ****1234 REF 99887766"
    fp = payee_fingerprint(raw)
    assert "SHELL" in fp
    assert "OIL" in fp
    assert "1234" not in fp
    assert "99887766" not in fp


def test_normalize_collapses_noise():
    assert normalize_payee_text("  amazon   marketplace  ") == "AMAZON MARKETPLACE"


def test_prefix_key():
    raw = "ACH COSTCO WHSE #1234 AUSTIN TX"
    # long digits / store nums stripped; COSTCO WHSE remain
    tokens = fingerprint_tokens(raw)
    assert tokens[0] == "COSTCO"
    assert payee_prefix_key(raw, n=2) == " ".join(tokens[:2])


def test_empty():
    assert payee_fingerprint(None) == ""
    assert payee_fingerprint("   ") == ""
    assert payee_prefix_key("") == ""
    assert anti_alias_fingerprint(None) == ""
    assert anti_alias_fingerprint("   ") == ""


def test_anti_alias_keeps_location_distinct_from_merchant_fp():
    """YULEE vacation Publix must not share an exclude key with Franklin Publix."""
    yulee = "CHECKCARD  1125 PUBLIX #160                                 YULEE        FL XXXXX4663XXXXXXXXXX6647"
    franklin = "CHECKCARD  0608 PUBLIX #176                                 FRANKLIN     TN XXXXX4663XXXXXXXXXX6720"
    assert payee_fingerprint(yulee) == payee_fingerprint(franklin) == "PUBLIX"
    assert anti_alias_fingerprint(yulee) != anti_alias_fingerprint(franklin)
    assert "YULEE" in anti_alias_fingerprint(yulee)
    assert "FRANKLIN" in anti_alias_fingerprint(franklin)
    # Same location + store survives card-mask / date noise across re-import text.
    yulee_b = "PUBLIX #160 04/25 PURCHASE YULEE FL"
    assert anti_alias_fingerprint(yulee) == anti_alias_fingerprint(yulee_b)


def test_looks_like_clean_payee_name():
    assert looks_like_clean_payee_name("AdhereHealth")
    assert looks_like_clean_payee_name("Amazon Marketplace")
    assert looks_like_clean_payee_name("Sonic Drive-in")
    assert looks_like_clean_payee_name("Quip")
    assert not looks_like_clean_payee_name(
        "ADHEREHEALTH SOL DES:PAYROLL ID:12V05 A0A50CJP1 INDN:WOODS, JAKE CO ID:XXXXX34033 PPD"
    )
    assert not looks_like_clean_payee_name(
        "Adherehealth Sol Des:payroll Id:12v05 A0a50cjp1 Indn:woods, Jake Co Id:xxxxxx4033 Ppd"
    )
    # Import self-aliases still leave POS dumps as canonical_name — reject those.
    assert not looks_like_clean_payee_name(
        "SONIC DRIVE IN #2012 01/18 PURCHASE 615-791-1300 TN"
    )
    assert not looks_like_clean_payee_name(
        "PUBLIX #160 04/25 PURCHASE FRANKLIN TN"
    )
    assert not looks_like_clean_payee_name("")
    assert not looks_like_clean_payee_name(None)
