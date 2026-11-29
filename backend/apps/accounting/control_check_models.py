"""One row per control check per organisation per day (see control_checks.py)."""

from django.db import models

from apps.core.models import MoneyField, TenantAwareModel


class ControlCheckRun(TenantAwareModel):
    run_date = models.DateField()
    check_key = models.CharField(max_length=40)
    label = models.CharField(max_length=120)
    control_balance = MoneyField(default=0, help_text="What the ledger account says.")
    subledger_balance = MoneyField(default=0, help_text="What the open items add up to.")
    variance = MoneyField(default=0)
    ok = models.BooleanField(default=True)
    detail = models.CharField(max_length=300, blank=True)

    class Meta(TenantAwareModel.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["organisation", "check_key", "run_date"],
                condition=models.Q(is_deleted=False),
                name="uniq_control_check_per_day",
            ),
        ]
        indexes = [models.Index(fields=["organisation", "run_date"])]

    def __str__(self):
        return f"{self.check_key} {self.run_date} {'ok' if self.ok else 'OFF by ' + str(self.variance)}"
