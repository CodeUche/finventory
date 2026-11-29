"""
Supplier TIN (Tax Identification Number) helpers.

There is NO hard dependency on an official lookup: nobody has confirmed a public
NRS API for TIN or VAT-registration checks. So Audity does three honest things:

1. a FORMAT check (digits only, a sensible length) so obvious typing mistakes are
   caught at once;
2. a "TIN verified manually on <date>" record, set by a person after checking the
   TIN on the tax authority's own website;
3. a plain prompt + link that sends the person to that manual check.

A TIN that passes the format check is not proof of anything. It only means "looks
like a TIN". Whether the supplier is VAT registered is a separate fact kept in
``Supplier.vat_registered`` (registered / unknown / not registered).
"""
import re

from django.conf import settings

# Separators people type between groups (8-digit TIN + 4-digit suffix, spaces).
_SEPARATORS = re.compile(r"[\s\-/]")
MIN_DIGITS = 8     # shortest TIN in use (the older 8-digit TIN)
MAX_DIGITS = 14    # the longest forms (TIN plus branch suffix)

DEFAULT_CHECK_URL = "https://www.nrs.gov.ng"
CHECK_PROMPT = (
    "Audity cannot look up TINs for you. To check this supplier's TIN, use the tax "
    "authority's own TIN check, then tick \"TIN verified\" here with today's date."
)


def check_url():
    """Where to send a person for the manual check (settings can change it)."""
    return getattr(settings, "NRS_TIN_CHECK_URL", DEFAULT_CHECK_URL)


def normalise_tin(value):
    """Digits only, no spaces or dashes. Empty string for blank input."""
    return _SEPARATORS.sub("", (value or "").strip())


def check_tin(value):
    """Returns (ok, message). A blank TIN is 'not ok' with the message 'No TIN on record'."""
    raw = (value or "").strip()
    if not raw:
        return False, "No TIN on record"
    digits = normalise_tin(raw)
    if not digits.isdigit():
        return False, "A TIN has digits only (dashes and spaces are fine). Please check it."
    if len(digits) < MIN_DIGITS:
        return False, "This TIN is too short. A TIN has at least %d digits." % MIN_DIGITS
    if len(digits) > MAX_DIGITS:
        return False, "This TIN is too long. A TIN has at most %d digits." % MAX_DIGITS
    return True, ""


def has_valid_tin(supplier):
    """True when the supplier has a TIN that passes the format check."""
    return bool(supplier) and check_tin(getattr(supplier, "tax_id", ""))[0]
