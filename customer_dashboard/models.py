from django.db import models

 








from django.db import models

# Create your models here.

from django.db import models

class BreakdownReport(models.Model):
    gen_date = models.DateField()
    loc_no = models.CharField(max_length=50)
    breakdown_remarks = models.TextField()

    def __str__(self):
        return f"{self.loc_no} - {self.gen_date}"


class PrescriptiveWorkOrder(models.Model):
    user = models.ForeignKey(
        "auth.User",
        on_delete=models.CASCADE,
        related_name="prescriptive_work_orders",
    )
    energy_type = models.CharField(max_length=16, default="solar")
    provider = models.CharField(max_length=150, blank=True, default="")
    asset_id = models.CharField(max_length=150)
    rds_code = models.CharField(max_length=50)
    component = models.CharField(max_length=150, blank=True, default="")
    risk_index = models.PositiveSmallIntegerField()
    failure_prob_30d = models.FloatField(null=True, blank=True)
    recommendation = models.TextField()
    last_event_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=16, default="OPEN")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "prescriptive_workorder"
        constraints = [
            models.UniqueConstraint(
                fields=("user", "energy_type", "provider", "asset_id", "rds_code"),
                name="uniq_prescriptive_workorder_component",
            ),
        ]
        ordering = ["-risk_index", "asset_id", "rds_code"]

    def __str__(self):
        return f"{self.asset_id} - {self.rds_code} ({self.risk_index})"

