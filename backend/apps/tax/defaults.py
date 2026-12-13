"""
Default VAT: the rate a taxable product carries when nothing else says, and the
three VAT classes every business starts with (tax adviser ruling, 2026-12).
"""
from decimal import Decimal

from django.conf import settings

# (name, rate, treatment). The standard rate is filled in from settings.
DEFAULT_VAT_CLASSES = (
    ("Standard", None, "standard"),
    ("Zero-rated", Decimal("0"), "zero_rated"),
    ("Exempt", Decimal("0"), "exempt"),
)


def standard_rate() -> Decimal:
    return Decimal(str(settings.STANDARD_VAT_RATE))


def class_rate(tax_class) -> Decimal:
    """The rate a VAT class charges. Zero-rated and exempt are always 0."""
    if tax_class.treatment in ("zero_rated", "exempt"):
        return Decimal("0")
    return Decimal(str(tax_class.rate))


def add_missing_vat_classes(TaxClass, organisation_id) -> int:
    """Create the default classes the business does not already have.

    Adds only: a class of the same treatment or name, even a deleted one, means
    that default is left alone. Nothing existing is ever changed. Takes the model
    so the data migration can pass its historical one.
    """
    manager = getattr(TaxClass, "all_objects", TaxClass.objects)
    existing = manager.filter(organisation_id=organisation_id)
    treatments = {t for t in existing.values_list("treatment", flat=True)}
    names = {n.strip().lower() for n in existing.values_list("name", flat=True)}
    created = 0
    for name, rate, treatment in DEFAULT_VAT_CLASSES:
        if treatment in treatments or name.lower() in names:
            continue
        TaxClass.objects.create(
            organisation_id=organisation_id, name=name, treatment=treatment,
            rate=standard_rate() if rate is None else rate,
        )
        created += 1
    return created
