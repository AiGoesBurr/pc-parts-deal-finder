"""Shared sale-price extraction for deal titles and descriptions."""
import re

_PRICE_RE = re.compile(r"\$\s*([\d,]+(?:\.\d{2})?)")
_SKIP_BEFORE_RE = re.compile(
    r"(?:save|saves|saving|was|were|reg\.?|regular|retail|list|msrp|"
    r"compare|worth|value of|original|originally|from|starting\s+at|"
    r"starts?\s+at|between|before)\s*(?:price)?\s*:?\s*$"
)
_SKIP_AFTER_RE = re.compile(
    r"\s*(?:off|less|savings|gift\s*card|rebate|coupon|store\s*credit|"
    r"\+\s*(?:free\s+shipping|ship(?:ping)?\s+free))\b"
)
_NON_PRICE_BEFORE_RE = re.compile(
    r"(?:gift\s*card|coupon|rebate|store\s*credit)\s*$"
)
_THRESHOLD_BEFORE_RE = re.compile(
    r"\b(?:free\s+shipping\s+(?:on|over|above|of)|"
    r"shipping\s+(?:on|over|above|of)|"
    r"(?:on\s+)?orders?\s+(?:over|above|of|from)|"
    r"spend\s+(?:over|above)|"
    r"orders?)\s*$"
)
_RANGE_AFTER_RE = re.compile(r"\s*(?:-|\u2013|\u2014|\bto\b)\s*\$\s*[\d,]")
_RANGE_BEFORE_RE = re.compile(
    r"\$\s*[\d,]+(?:\.\d{2})?\s*(?:-|\u2013|\u2014|\bto\b)\s*$"
)
_PREFERRED_BEFORE_RE = re.compile(
    r"(?:now|sale|deal|only|after\s+coupon|with\s+coupon|price)\s*:?\s*$"
)


def parse_price(title):
    """Pick the actual sale price, not a 'save $X' or 'was $Y' figure."""
    text = title or ""
    candidates = []
    for match in _PRICE_RE.finditer(text):
        before = text[max(0, match.start() - 40):match.start()].lower()
        after = text[match.end():match.end() + 18].lower()
        if _SKIP_BEFORE_RE.search(before):
            continue
        if _SKIP_AFTER_RE.match(after):
            continue
        if _NON_PRICE_BEFORE_RE.search(before):
            continue
        if "gift card" in before or "rebate" in before:
            continue
        if re.search(r"(?:purchase|spend|order)\s*$", before):
            continue
        if _THRESHOLD_BEFORE_RE.search(before):
            continue
        if _RANGE_AFTER_RE.match(after):
            continue
        if _RANGE_BEFORE_RE.search(before):
            continue
        try:
            value = float(match.group(1).replace(",", ""))
        except ValueError:
            continue
        preferred = bool(_PREFERRED_BEFORE_RE.search(before))
        candidates.append((preferred, value))
    if not candidates:
        return None
    for preferred, value in candidates:
        if preferred:
            return value
    return candidates[0][1]
