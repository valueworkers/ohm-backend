from django.conf import settings
from django.db import models
from django.utils import timezone


class Priority(models.TextChoices):
    P0 = "P0", "P0 — Critical / Must Have"
    P1 = "P1", "P1 — High Priority"
    P2 = "P2", "P2 — Nice to Have"


class Complexity(models.TextChoices):
    LOW = "Low", "Low"
    MEDIUM = "Medium", "Medium"
    HIGH = "High", "High"


class DevStatus(models.TextChoices):
    PLANNED = "Planned", "Planned"
    IN_PROGRESS = "In Progress", "In Progress"
    COMPLETED = "Completed", "Completed"


class Module(models.Model):
    """One of the 22 product modules (sheet: Module Overview).

    Feature counts, P0/P1/P2 split and "completed" are NOT stored — the API
    annotates them from Feature so they can never drift (the sheet uses formulas too).
    """

    class Phase(models.IntegerChoices):
        MVP = 1, "Phase 1 — MVP"
        GROWTH = 2, "Phase 2 — Growth"
        ADVANCED = 3, "Phase 3 — Advanced"

    module_no = models.PositiveSmallIntegerField(unique=True)
    name = models.CharField(max_length=150)
    phase = models.PositiveSmallIntegerField(choices=Phase.choices, null=True, blank=True)
    complexity = models.CharField(max_length=10, choices=Complexity.choices, blank=True)
    tech_stack = models.CharField(max_length=255, blank=True)
    is_new = models.BooleanField(default=False, help_text="Marked ★ New Module (v2) in the sheet")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["module_no"]

    def __str__(self):
        return f"M{self.module_no} {self.name}"


class Feature(models.Model):
    """A feature row (sheet: Feature List, enriched from the per-module sheets)."""

    module = models.ForeignKey(Module, on_delete=models.CASCADE, related_name="features")
    # NOT globally unique: PAY-01..10 exist in both module 5 and module 18.
    # Nullable because one source row (module 2, "Daily Order Limit Settings") has no ID.
    feature_id = models.CharField(max_length=20, null=True, blank=True)
    name = models.CharField(max_length=255)
    group = models.CharField(max_length=120, blank=True, help_text="Section banner inside the module sheet")
    notes = models.TextField(blank=True, help_text="Sub-features / clinical notes")
    regulations = models.CharField(max_length=150, blank=True, help_text="Regulation(s) covered (compliance module)")
    tech_integration = models.CharField(max_length=255, blank=True)
    priority = models.CharField(max_length=2, choices=Priority.choices, blank=True)
    complexity = models.CharField(max_length=10, choices=Complexity.choices, blank=True)
    status = models.CharField(max_length=15, choices=DevStatus.choices, default=DevStatus.PLANNED)
    sort_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "id"]
        constraints = [
            models.UniqueConstraint(fields=["module", "feature_id"], name="uniq_feature_id_per_module"),
        ]
        indexes = [
            models.Index(fields=["priority"]),
            models.Index(fields=["status"]),
        ]

    def __str__(self):
        return f"{self.feature_id or '—'} {self.name}"


class Integration(models.Model):
    """External system or standard (sheet: Integration Map)."""

    name = models.CharField(max_length=150, unique=True)
    integration_type = models.CharField(max_length=60, blank=True)
    purpose = models.TextField(blank=True)
    used_in = models.CharField(max_length=150, blank=True, help_text="Free text, e.g. 'EMR, Medicine'")
    protocol = models.CharField(max_length=80, blank=True)
    status = models.CharField(max_length=15, choices=DevStatus.choices, default=DevStatus.PLANNED)
    sort_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self):
        return self.name


class BugReport(models.Model):
    """A bug raised by a user, optionally tied to a module / feature of the bug_report app."""

    class Severity(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"
        CRITICAL = "critical", "Critical"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        TRIAGED = "triaged", "Triaged"
        IN_PROGRESS = "in_progress", "In Progress"
        RESOLVED = "resolved", "Resolved"
        CLOSED = "closed", "Closed"
        WONT_FIX = "wont_fix", "Won't Fix"

    title = models.CharField(max_length=200)
    description = models.TextField()
    steps_to_reproduce = models.TextField(blank=True)
    expected_result = models.TextField(blank=True)
    actual_result = models.TextField(blank=True)
    module = models.ForeignKey(Module, null=True, blank=True, on_delete=models.SET_NULL, related_name="bug_reports")
    feature = models.ForeignKey(Feature, null=True, blank=True, on_delete=models.SET_NULL, related_name="bug_reports")
    severity = models.CharField(max_length=10, choices=Severity.choices, default=Severity.MEDIUM)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN)
    page_url = models.URLField(max_length=500, blank=True)
    reported_from_tenant = models.CharField(max_length=100, blank=True, help_text="Tenant slug/schema the report came from")
    reporter = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="bug_reports")
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="assigned_bug_reports"
    )
    resolution_notes = models.TextField(blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status"]), models.Index(fields=["severity"])]

    def save(self, *args, **kwargs):
        done = {self.Status.RESOLVED, self.Status.CLOSED, self.Status.WONT_FIX}
        if self.status in done and self.resolved_at is None:
            self.resolved_at = timezone.now()
        elif self.status not in done:
            self.resolved_at = None
        super().save(*args, **kwargs)

    def __str__(self):
        return f"#{self.pk} {self.title}"
