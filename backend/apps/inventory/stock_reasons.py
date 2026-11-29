"""
Reason codes for stock adjustments (0.4.3 work package D).

The reason code, not the amount, decides which ledger account a stock loss lands
in (accountant ruling):

  casualty reasons  (fire, theft, flood, other casualty)
        DR Casualty and Other Losses, CR Inventory. Shown as its own line on the
        Profit & Loss, outside cost of sales and outside running costs. Needs a
        manager's approval, a written note and a supporting document (a police,
        fire or insurance report).
  everything else   (counting difference, expiry/spoilage, normal wastage, ...)
        DR Inventory Shrinkage and Adjustments, CR Inventory (cost of sales), as before.

A warning (never a block) is raised when a period's ordinary shrinkage is
unusually high compared with its sales.
"""

from decimal import Decimal

CASUALTY_REASONS = {
    "fire": "Fire",
    "theft": "Theft or robbery",
    "flood": "Flood or water damage",
    "other_casualty": "Other disaster or accident",
}

NORMAL_REASONS = {
    "counting_difference": "Stock count difference",
    "expiry_spoilage": "Expired or spoiled",
    "normal_wastage": "Normal wastage or breakage",
    "found_stock": "Stock found",
    "other": "Other",
}

ALL_REASONS = {**CASUALTY_REASONS, **NORMAL_REASONS}

# A write-off note this short says nothing; the person must explain what happened.
CASUALTY_NOTE_MIN_CHARS = 10

# "Unusually high" ordinary shrinkage: more than this share of the period's sales,
# and at least this many naira (so a small shop's first loss does not nag).
SHRINKAGE_WARN_PERCENT_OF_SALES = Decimal("2")
SHRINKAGE_WARN_MIN_AMOUNT = Decimal("10000")

ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024
ATTACHMENT_EXTENSIONS = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".heic")


def is_casualty(code) -> bool:
    return (code or "") in CASUALTY_REASONS


def choices():
    return [(k, v) for k, v in ALL_REASONS.items()]


def options():
    """For the screen: [{code, label, casualty}]."""
    return [{"code": k, "label": v, "casualty": is_casualty(k)} for k, v in ALL_REASONS.items()]
