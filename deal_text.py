"""Shared sale-price extraction for deal titles and descriptions."""
import re

_PRICE_RE = re.compile(r"\$\s*([\d,]+(?:\.\d{2})?)")
_SKIP_BEFORE_RE = re.compile(
    r"(?:save|saves|saving|was|were|reg\.?|regular|retail|list|msrp|"
    r"compare|worth|value of|original|originally|from|starting\s+at|"
    r"starts?\s+at|between|before)\s*(?:price)?\s*:?\s*$"
)
_SKIP_AFTER_RE = re.compile(
    r"\s*(?:off|less|savings|gift\s*card|rebate|coupon|store\s*credit)\b"
)
# A plus immediately after the amount ($35+ Free Shipping) marks a purchase
# threshold, while a spaced plus ($2,499.99 + Free Shipping) is a real price.
_SKIP_AFTER_PLUS_RE = re.compile(
    r"^\+\s*(?:free\s+shipping|ship(?:ping)?\s+free)\b"
)
# Postfix thresholds such as "$200 order" or "$500 minimum purchase".
_POSTFIX_THRESHOLD_AFTER_RE = re.compile(
    r"^\s*(?:minimum\s+)?(?:purchase|orders?|spend)\b"
)
_MAX_SAVINGS_BEFORE_RE = re.compile(r"\bsave\s+up\s+to\s*$")
_NON_PRICE_BEFORE_RE = re.compile(
    r"(?:gift\s*card|coupon|rebate|store\s*credit)\s*$"
)
_THRESHOLD_BEFORE_RE = re.compile(
    r"(?:\bfree\s+shipping\s+(?:on|over|above|of)|"
    r"\bshipping\s+(?:on|over|above|of)|"
    r"\b(?:on\s+)?orders?\s+(?:over|above|of|from)|"
    r"\bspend\s+(?:over|above)|"
    r"(?:^|\s)orders?)\s*$"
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
        if _SKIP_AFTER_RE.match(after) or _SKIP_AFTER_PLUS_RE.match(after):
            continue
        if _POSTFIX_THRESHOLD_AFTER_RE.match(after):
            continue
        if _NON_PRICE_BEFORE_RE.search(before):
            continue
        if "gift card" in before or "rebate" in before:
            continue
        if _MAX_SAVINGS_BEFORE_RE.search(before):
            continue
        # Match a standalone purchase/order keyword so hyphenated "Pre-Order"
        # still yields its real price.
        if re.search(r"(?:^|\s)(?:purchase|spend|orders?)\s*$", before):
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
