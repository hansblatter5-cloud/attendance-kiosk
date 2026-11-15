"""Attendance business rules: scan processing, late/early detection, location checks."""
import math
import uuid
from datetime import datetime, timedelta

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from accounts import qr
from accounts.audit import audit, notify, notify_many
from accounts.models import User, WorkShift

from .models import AttendanceRecord, Holiday, OfficeLocation, SiteSettings

R = AttendanceRecord


class ScanError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def haversine_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(a))


def _at(day, t):
    return timezone.make_aware(datetime.combine(day, t))


def is_holiday(day):
    return Holiday.objects.filter(date=day).exists()


def apply_times(rec, shift):
    """(Re)calculate late and early-departure minutes from the record's times."""
    works = shift.works_on(rec.date) and not is_holiday(rec.date)
    rec.late_minutes = 0
    rec.early_minutes = 0
    if rec.check_in and works:
        start = _at(rec.date, shift.start_time)
        if rec.check_in > start + timedelta(minutes=shift.grace_minutes):
            rec.late_minutes = int((rec.check_in - start).total_seconds() // 60)
    if rec.check_out and works:
        end = _at(rec.date, shift.end_time)
        if rec.check_out < end - timedelta(minutes=shift.early_leave_minutes):
            rec.early_minutes = int((end - rec.check_out).total_seconds() // 60)


def managers_for(employee):
    """Supervisor, department head/managers and HR managers who should be told about an employee."""
    ids = set()
    if employee.supervisor_id:
        ids.add(employee.supervisor_id)
    if employee.department_id:
        if employee.department.head_id:
            ids.add(employee.department.head_id)
        ids |= set(User.objects.filter(
            role=User.Role.DEPT_MANAGER, department_id=employee.department_id, is_active=True
        ).values_list("pk", flat=True))
    ids |= set(User.objects.filter(role=User.Role.HR_MANAGER, is_active=True).values_list("pk", flat=True))
    ids.discard(employee.pk)
    return User.objects.filter(pk__in=ids)


def check_location(lat, lng, accuracy, site_location, require):
    """Return (location, distance_m). Raises ScanError if policy requires a verified location."""
    candidates = [site_location] if site_location else list(OfficeLocation.objects.filter(is_active=True))
    if lat is None or lng is None:
        if require and candidates:
            raise ScanError("location_required", "Turn on location (GPS) and allow it for this site, then scan again.")
        return None, None
    if not candidates:
        return None, None
    dist, loc = min(((haversine_m(lat, lng, float(c.latitude), float(c.longitude)), c) for c in candidates), key=lambda x: x[0])
    tolerance = min(accuracy or 0, 100)
    if dist <= loc.radius_m + tolerance:
        return loc, round(dist, 1)
    if require:
        raise ScanError("outside_location",
                        f"You appear to be {int(dist)} m from {loc.name}. Move closer to the office and scan again.")
    return None, round(dist, 1)


def _result(rec, employee, action, message):
    when = rec.check_in if action == "check_in" else rec.check_out
    return {
        "action": action,
        "message": message,
        "employee_id": employee.employee_id,
        "name": employee.display_name,
        "department": employee.department.name if employee.department_id else "",
        "date": rec.date.isoformat(),
        "time": timezone.localtime(when).strftime("%H:%M"),
        "late_minutes": rec.late_minutes,
        "early_minutes": rec.early_minutes,
        "worked": rec.worked_display,
    }


def process_scan(*, employee, source, recorded_by=None, location=None, lat=None, lng=None,
                 accuracy=None, now=None, request=None):
    """Clock `employee` in or out. Returns a result dict or raises ScanError."""
    now = (now or timezone.now()).replace(microsecond=0)
    today = timezone.localtime(now).date()

    if not employee.is_active or employee.status != User.Status.ACTIVE:
        raise ScanError("inactive", "This account is not active, so attendance cannot be recorded.", 403)
    if not employee.track_attendance:
        raise ScanError("not_tracked", "Attendance is not tracked for this account.", 403)

    config = SiteSettings.get()
    shift = employee.shift or WorkShift.default()
    loc, distance = check_location(lat, lng, accuracy, location, config.require_location)

    with transaction.atomic():
        rec = R.objects.select_for_update().filter(user=employee, date=today).first()

        if rec is None or (rec.check_in is None and rec.status == R.Status.ABSENT):
            if rec is None:
                rec = R(user=employee, date=today)
            rec.status = R.Status.PRESENT
            rec.check_in = now
            rec.source_in = source
            rec.recorded_by = recorded_by
            rec.in_location, rec.in_lat, rec.in_lng, rec.in_accuracy, rec.in_distance_m = loc, lat, lng, accuracy, distance
            apply_times(rec, shift)
            rec.save()
            action = "check_in"
            if rec.late_minutes:
                msg = f"Clocked in at {timezone.localtime(now):%H:%M}. You are {rec.late_minutes} minutes late."
            else:
                msg = f"Clocked in at {timezone.localtime(now):%H:%M}. Have a productive day."

        elif rec.status == R.Status.LEAVE and rec.check_in is None:
            raise ScanError("on_leave", "You are recorded as on leave today. Contact HR if this is wrong.", 409)

        elif rec.check_out is None:
            seconds = (now - rec.check_in).total_seconds()
            if seconds < config.duplicate_scan_seconds:
                raise ScanError(
                    "duplicate",
                    f"Already clocked in at {timezone.localtime(rec.check_in):%H:%M}. "
                    f"Wait a few minutes before clocking out.", 409)
            rec.check_out = now
            rec.source_out = source
            rec.out_lat, rec.out_lng, rec.out_accuracy, rec.out_distance_m = lat, lng, accuracy, distance
            apply_times(rec, shift)
            rec.save()
            action = "check_out"
            msg = f"Clocked out at {timezone.localtime(now):%H:%M}. Worked {rec.worked_display}."
            if rec.early_minutes:
                msg += f" Left {rec.early_minutes} minutes early."
        else:
            raise ScanError(
                "completed",
                f"Attendance for today is already complete (in {timezone.localtime(rec.check_in):%H:%M}, "
                f"out {timezone.localtime(rec.check_out):%H:%M}).", 409)

        audit(request, f"attendance.{action}", rec,
              f"{employee.employee_id} via {source}; late={rec.late_minutes}; early={rec.early_minutes}",
              actor=recorded_by or employee)
        notify(employee, "Attendance confirmed", msg, "success", reverse("my_attendance"))
        if action == "check_in" and rec.late_minutes and config.notify_late:
            notify_many(managers_for(employee), f"Late arrival: {employee.display_name}",
                        f"{employee.display_name} ({employee.employee_id}) clocked in at "
                        f"{timezone.localtime(now):%H:%M}, {rec.late_minutes} minutes late.",
                        "warning", reverse("records") + f"?start={today}&end={today}")

    return _result(rec, employee, action, msg)


def _float(value):
    try:
        f = float(value)
        return f if f == f and abs(f) != float("inf") else None  # reject NaN/inf
    except (TypeError, ValueError):
        return None


def scan_from_code(request, data, *, now=None, self_source=R.Source.SELF):
    """Handle one scanned QR code for request.user. `data` holds code, mode, lat, lng, accuracy.

    Shared by the live scan endpoint and the offline sync endpoint. `now` is the (already
    validated) time of the scan; `self_source` is recorded when an employee scans the office QR.
    """
    code = str(data.get("code", "")).strip()
    mode = data.get("mode", "self")
    lat, lng, acc = _float(data.get("lat")), _float(data.get("lng")), _float(data.get("accuracy"))
    if lat is not None and not -90 <= lat <= 90 or lng is not None and not -180 <= lng <= 180:
        lat = lng = None

    if code.startswith(qr.SITE_PREFIX):
        if mode != "self":
            raise ScanError("wrong_qr", "That is the office QR code. Employees scan it from their own phone.")
        try:
            token = uuid.UUID(code[len(qr.SITE_PREFIX):])
        except ValueError:
            raise ScanError("invalid_qr", "This QR code is not valid.")
        location = OfficeLocation.objects.filter(qr_token=token, is_active=True).first()
        if location is None:
            raise ScanError("invalid_qr", "This office QR code is not recognised or has been disabled.")
        return process_scan(employee=request.user, source=self_source, recorded_by=request.user,
                            location=location, lat=lat, lng=lng, accuracy=acc, now=now, request=request)
    if code.startswith(qr.USER_PREFIX):
        if mode != "kiosk":
            raise ScanError("wrong_qr", "That is a personal badge. Scan the office QR code instead, "
                                        "or use the kiosk at reception.")
        if not request.user.can_use_kiosk:
            raise ScanError("forbidden", "You are not allowed to scan badges.", 403)
        try:
            token = uuid.UUID(code[len(qr.USER_PREFIX):])
        except ValueError:
            raise ScanError("invalid_qr", "This badge is not valid.")
        employee = User.objects.select_related("department", "supervisor").filter(qr_token=token).first()
        if employee is None:
            raise ScanError("invalid_qr", "Badge not recognised. It may have been replaced.")
        return process_scan(employee=employee, source=R.Source.KIOSK, recorded_by=request.user,
                            lat=lat, lng=lng, accuracy=acc, now=now, request=request)
    raise ScanError("invalid_qr", "This is not a Malkia Konnect QR code.")
