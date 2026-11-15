import hashlib
import hmac
import uuid
from datetime import time, timezone as dt_timezone

from django.conf import settings
from django.db import models


class SiteSettings(models.Model):
    """Single-row company-wide settings (pk=1)."""
    company_name = models.CharField(max_length=120, default="Malkia Konnect")
    require_location = models.BooleanField(
        default=False, help_text="Reject scans made without GPS or outside an authorised office location.")
    duplicate_scan_seconds = models.PositiveIntegerField(
        default=300, help_text="Minimum seconds between clock-in and clock-out (blocks accidental double scans).")
    absent_cutoff = models.TimeField(
        default=time(12, 0), help_text="Employees with no clock-in after this time are marked absent.")
    notify_late = models.BooleanField(default=True, help_text="Alert managers when someone arrives late.")

    class Meta:
        verbose_name_plural = "site settings"

    def __str__(self):
        return "Site settings"

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class Holiday(models.Model):
    date = models.DateField(unique=True)
    name = models.CharField(max_length=120)

    class Meta:
        ordering = ["date"]

    def __str__(self):
        return f"{self.date} {self.name}"


class OfficeLocation(models.Model):
    """An authorised place to clock in. Its QR code is displayed at the office."""
    name = models.CharField(max_length=120)
    latitude = models.DecimalField(max_digits=9, decimal_places=6)
    longitude = models.DecimalField(max_digits=9, decimal_places=6)
    radius_m = models.PositiveIntegerField(default=150, help_text="Allowed distance from the point, in metres.")
    qr_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


def _utc(dt):
    return dt.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") if dt else ""


class AttendanceRecord(models.Model):
    class Status(models.TextChoices):
        PRESENT = "present", "Present"
        ABSENT = "absent", "Absent"
        LEAVE = "leave", "On leave"

    class Source(models.TextChoices):
        SELF = "self", "Self scan (phone)"
        OFFLINE = "offline", "Self scan (saved offline, synced later)"
        KIOSK = "kiosk", "Kiosk scan"
        MANUAL = "manual", "Manual entry (HR)"
        SYSTEM = "system", "System"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="attendance_records")
    date = models.DateField(db_index=True)
    check_in = models.DateTimeField(null=True, blank=True)
    check_out = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PRESENT)
    late_minutes = models.PositiveIntegerField(default=0)
    early_minutes = models.PositiveIntegerField(default=0)

    in_location = models.ForeignKey(OfficeLocation, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    in_lat = models.FloatField(null=True, blank=True)
    in_lng = models.FloatField(null=True, blank=True)
    in_accuracy = models.FloatField(null=True, blank=True)
    in_distance_m = models.FloatField(null=True, blank=True)
    out_lat = models.FloatField(null=True, blank=True)
    out_lng = models.FloatField(null=True, blank=True)
    out_accuracy = models.FloatField(null=True, blank=True)
    out_distance_m = models.FloatField(null=True, blank=True)

    source_in = models.CharField(max_length=10, choices=Source.choices, default=Source.SELF)
    source_out = models.CharField(max_length=10, choices=Source.choices, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    note = models.CharField(max_length=255, blank=True)

    integrity_hash = models.CharField(max_length=64, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date", "-check_in"]
        constraints = [models.UniqueConstraint(fields=["user", "date"], name="uniq_attendance_user_date")]

    def __str__(self):
        return f"{self.user_id} {self.date} {self.status}"

    # ---- tamper detection ------------------------------------------------
    def compute_hash(self):
        msg = "|".join([
            str(self.user_id), str(self.date), _utc(self.check_in), _utc(self.check_out),
            self.status, str(self.late_minutes), str(self.early_minutes),
        ])
        key = settings.ATTENDANCE_INTEGRITY_KEY.encode()
        return hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()

    @property
    def is_intact(self):
        return bool(self.integrity_hash) and hmac.compare_digest(self.integrity_hash, self.compute_hash())

    def save(self, *args, **kwargs):
        self.integrity_hash = self.compute_hash()
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            kwargs["update_fields"] = set(update_fields) | {"integrity_hash", "updated_at"}
        super().save(*args, **kwargs)

    # ---- display helpers -------------------------------------------------
    @property
    def worked_minutes(self):
        if self.check_in and self.check_out:
            return int((self.check_out - self.check_in).total_seconds() // 60)
        return None

    @property
    def worked_display(self):
        m = self.worked_minutes
        return "" if m is None else f"{m // 60}h {m % 60:02d}m"

    @property
    def is_late(self):
        return self.late_minutes > 0

    @property
    def is_early(self):
        return self.early_minutes > 0


class AttendanceCorrection(models.Model):
    """Every manual change to a record is kept here with who/why."""
    record = models.ForeignKey(AttendanceRecord, on_delete=models.CASCADE, related_name="corrections")
    corrected_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    reason = models.CharField(max_length=255)
    old_check_in = models.DateTimeField(null=True, blank=True)
    old_check_out = models.DateTimeField(null=True, blank=True)
    old_status = models.CharField(max_length=10, blank=True)
    new_check_in = models.DateTimeField(null=True, blank=True)
    new_check_out = models.DateTimeField(null=True, blank=True)
    new_status = models.CharField(max_length=10, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class OfflineScan(models.Model):
    """One scan captured on a phone without a connection and sent later.

    The client generates `client_id`, so a retried upload can never record the same scan twice.
    Rejected scans are kept too, so HR can see what was attempted and why it was refused.
    """

    class Outcome(models.TextChoices):
        ACCEPTED = "accepted", "Recorded"
        REJECTED = "rejected", "Rejected"

    client_id = models.UUIDField(unique=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="offline_scans")
    captured_at_device = models.DateTimeField(help_text="Time on the phone's clock when the QR was scanned.")
    captured_at = models.DateTimeField(null=True, blank=True, help_text="Device time after clock-skew correction.")
    clock_offset_s = models.IntegerField(default=0, help_text="Server time minus phone time when the batch was sent.")
    received_at = models.DateTimeField(auto_now_add=True)
    outcome = models.CharField(max_length=10, choices=Outcome.choices)
    code = models.CharField(max_length=30, blank=True, help_text="ok, or the reason the scan was refused.")
    message = models.CharField(max_length=255, blank=True)
    record = models.ForeignKey(AttendanceRecord, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-received_at"]

    def __str__(self):
        return f"{self.user_id} {self.captured_at_device:%Y-%m-%d %H:%M} {self.outcome}"
