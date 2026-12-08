"""Normalize bank payee text into a stable fingerprint for alias / history match.

Fuzziness lives in normalization only — matching is exact on the fingerprint
(or a unique short token-prefix fallback).
"""

from __future__ import annotations

import re

# Leading channel / entry-type noise (whole tokens).
_PREFIX_TOKENS = {
    "CHECKCARD",
    "CHKCARD",
    "POS",
    "ACH",
    "DEBIT",
    "CREDIT",
    "PURCHASE",
    "RECURRING",
    "RECURRINGPAYMENT",
    "PAYMENT",
    "WITHDRAWAL",
    "DEPOSIT",
    "TRANSFER",
    "VISA",
    "MC",
    "MASTERCARD",
    "PENDING",
    "MOBILE",
}

# Date-like and card-mask patterns removed before tokenization.
_DATE_RE = re.compile(
    r"""
    \b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b  # 07/08 or 07/08/26
    |\b\d{4}-\d{2}-\d{2}\b                   # 2026-07-08
    """,
    re.VERBOSE,
)
# Card masks: ****1234, XXXXX1663, and glued XXXXX1663XXXXXXXXXX1424 runs.
_CARD_MASK_RE = re.compile(
    r"\*{2,}\d{0,6}|[X*]{2,}\d*(?:[X*]+\d*)*",
    re.IGNORECASE,
)
# CHECKCARD often embeds bare MMDD (e.g. 0517) before the merchant name.
_MMDD_TOKEN_RE = re.compile(
    r"\b(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\b"
)
# Leading channel prefixes stripped before Nearby ±N search so neighbors are
# alphabetical around the merchant, not Square / Instant Connect / CHECKCARD noise.
_CHECKCARD_MMDD_PREFIX_RE = re.compile(
    r"^(?:CHECKCARD|CHKCARD)\s+(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\b\s*",
    re.IGNORECASE,
)
# Square "SQ *MERCHANT…" and Instant Connect "ICP*Merchant…" (optional spaces).
_SQ_ICP_PREFIX_RE = re.compile(
    r"^(?:SQ|ICP)\s*\*\s*",
    re.IGNORECASE,
)
# Long digit runs: auth / ref / txn ids (keep short nums like store #12 via len).
_LONG_DIGITS_RE = re.compile(r"\b\d{5,}\b")
_DIGIT_SEP_RE = re.compile(r"\b\d{3,}[- ]\d{2,}\b")
# Trailing US state / ZIP (and optional single city token before state).
_TRAILING_LOC_RE = re.compile(
    r"""
    (?:\s+[A-Z][A-Z.'-]{1,20})?   # optional one city-like word
    \s+[A-Z]{2}                   # state
    (?:\s+\d{5}(?:-\d{4})?)?      # zip
    \s*$
    """,
    re.VERBOSE,
)
_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")
_SPACE_RE = re.compile(r"\s+")

# ACH / bank-blob markers that mean the "payee" was never cleaned.
_BANK_BLOB_MARKERS = re.compile(
    r"""
    \bDES:
    |\bINDN:
    |\bCO\s*ID:
    |\bID:
    |\bPPD\b
    |\bCHECKCARD\b
    |\bACH\b
    |\bDIRECT\s+DEP\b
    |\bXXXXX
    """,
    re.VERBOSE | re.IGNORECASE,
)
# POS / card-dump leftovers that fingerprinting would otherwise collapse into a
# short "clean-looking" token list (e.g. SONIC DRIVE IN #2012 01/18 PURCHASE…).
_POS_DUMP_MARKERS = re.compile(
    r"""
    \bPURCHASE\b
    |\bMOBILE\b
    |\bREFUND\b
    |\bPOS\b
    |\#\s*\d+                          # store / location number
    |\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b  # embedded MMDD date
    |\b\d{3}[-.\s]?\d{3}[-.\s]?\d{4}\b # phone
    |\bXXX-XX
    """,
    re.VERBOSE | re.IGNORECASE,
)
_TRAILING_STATE_RE = re.compile(r"\b[A-Z]{2}\s*$", re.IGNORECASE)

# Clean hand-entered payee names stay short; import blobs do not.
_MAX_CLEAN_NAME_LEN = 80
_MAX_CLEAN_TOKEN_COUNT = 4
_MAX_CLEAN_RAW_WORDS = 5


def strip_nearby_search_prefixes(raw: str | None) -> str:
    """Strip leading channel prefixes before Nearby ±N payee search.

    Removes, when present at the start of the string:
    - ``CHECKCARD``/``CHKCARD`` + bare ``MMDD`` (e.g. ``1125``)
    - ``SQ*`` / ``SQ *`` (Square)
    - ``ICP*`` / ``ICP *`` (Instant Connect)

    Example: ``CHECKCARD 1125 PUBLIX #160…`` → ``PUBLIX #160…``;
    ``SQ *CALYPSO CAFE…`` → ``CALYPSO CAFE…``;
    ``ICP*SafeSplash…`` → ``SafeSplash…``.

    Returns the original trimmed text when nothing matches or stripping would
    empty the string. Prefixes are applied in order (CHECKCARD, then SQ/ICP).
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    stripped = _CHECKCARD_MMDD_PREFIX_RE.sub("", text, count=1).strip()
    stripped = _SQ_ICP_PREFIX_RE.sub("", stripped or text, count=1).strip()
    return stripped or text


def strip_checkcard_mmdd_prefix(raw: str | None) -> str:
    """Alias for :func:`strip_nearby_search_prefixes` (Nearby needle prep)."""
    return strip_nearby_search_prefixes(raw)


def normalize_payee_text(raw: str | None) -> str:
    """Uppercase, strip masks/dates/ids/location stubs, collapse whitespace."""
    if not raw:
        return ""
    text = str(raw).upper().strip()
    if not text:
        return ""
    text = _CARD_MASK_RE.sub(" ", text)
    text = _DATE_RE.sub(" ", text)
    text = _MMDD_TOKEN_RE.sub(" ", text)
    text = _DIGIT_SEP_RE.sub(" ", text)
    text = _LONG_DIGITS_RE.sub(" ", text)
    # Strip location stubs repeatedly (city+state, then leftover state).
    text = _TRAILING_LOC_RE.sub(" ", text)
    text = re.sub(r"\s+[A-Z]{2}\s*$", " ", text)
    text = _NON_ALNUM_RE.sub(" ", text)
    text = _SPACE_RE.sub(" ", text).strip()
    return text


def fingerprint_tokens(raw: str | None) -> list[str]:
    """Significant tokens used for fingerprinting (prefixes stripped)."""
    text = normalize_payee_text(raw)
    if not text:
        return []
    tokens = [t for t in text.split(" ") if t and t not in _PREFIX_TOKENS]
    # Drop pure numeric leftovers (store #s, short refs) after noise strip.
    return [t for t in tokens if not t.isdigit()]


def payee_fingerprint(raw: str | None) -> str:
    """Stable merchant fingerprint — exact-match key after noise removal."""
    return " ".join(fingerprint_tokens(raw))


def anti_alias_fingerprint(raw: str | None) -> str:
    """Stable exclude-from-alias key for a bank description.

    Like payee_fingerprint, strips card masks / dates / auth ids, but keeps
    location and short store numbers so "Publix YULEE FL" stays distinct from
    other Publix dumps that collapse to the same merchant fingerprint.
    """
    if not raw:
        return ""
    text = str(raw).upper().strip()
    if not text:
        return ""
    text = _CARD_MASK_RE.sub(" ", text)
    text = _DATE_RE.sub(" ", text)
    text = _MMDD_TOKEN_RE.sub(" ", text)
    text = _DIGIT_SEP_RE.sub(" ", text)
    text = _LONG_DIGITS_RE.sub(" ", text)
    # Do not strip trailing city/state — that is often why a txn is excluded.
    text = _NON_ALNUM_RE.sub(" ", text)
    text = _SPACE_RE.sub(" ", text).strip()
    tokens = [t for t in text.split(" ") if t and t not in _PREFIX_TOKENS]
    # Keep short store #s; drop leftover long digit noise only.
    tokens = [t for t in tokens if not (t.isdigit() and len(t) >= 5)]
    return " ".join(tokens)


def payee_prefix_key(raw: str | None, *, n: int = 3) -> str:
    """First N significant tokens; used only when uniquely mapped in history."""
    tokens = fingerprint_tokens(raw)
    if not tokens:
        return ""
    return " ".join(tokens[:n])


def looks_like_clean_payee_name(name: str | None) -> bool:
    """True for hand-cleaned payee labels; false for leftover bank/ACH blobs.

    Used so Suggest / nearby-payee grids ignore import-created payees whose
    canonical_name is still essentially the raw bank description. Import often
    creates a self-alias (raw_text == canonical_name), so "has an alias" alone
    is not enough — the label itself must look cleaned.
    """
    if not name:
        return False
    text = str(name).strip()
    if not text:
        return False
    if len(text) > _MAX_CLEAN_NAME_LEN:
        return False
    if _BANK_BLOB_MARKERS.search(text):
        return False
    if _POS_DUMP_MARKERS.search(text):
        return False
    raw_words = text.split()
    if len(raw_words) > _MAX_CLEAN_RAW_WORDS:
        return False
    # Clean names are merchant labels, not "… CITY ST" card dumps.
    if len(raw_words) >= 3 and _TRAILING_STATE_RE.search(text):
        return False
    tokens = fingerprint_tokens(text)
    if not tokens:
        return False
    if len(tokens) > _MAX_CLEAN_TOKEN_COUNT:
        return False
    return True
