"""Offline clock-in: validate and replay scans that a phone captured without a connection.

The phone keeps each scan (QR text, GPS fix, device time, a random id) and sends the batch when it
is back online. Here every scan goes through the same rules as a live scan, using the time it was
captured rather than the time it arrived.

Trust model, in short:
* The QR text and GPS fix are checked at upload exactly as for a live scan.
* The phone's clock is not trusted blindly. The phone also reports its clock when it sends the batch;
  the difference from the server's clock is applied to every scan time, which fixes a phone whose
  clock is simply wrong. A scan older than OFFLINE_SCAN_MAX_AGE_HOURS, or in the future, is refused.
* Every scan is stored in OfflineScan (accepted or refused) with the raw and corrected times, and the
  resulting record is marked "saved offline", so HR can always see what happened.
"""
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from accounts.audit import audit, notify

from .models import AttendanceRecord as R, OfflineScan
from .services import ScanError, scan_from_code

MAX_BATCH = 25


def _from_ms(value):
    """Milliseconds since 1970 (what JavaScript's Date.now() gives) -> aware UTC datetime."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("not a number")
    return datetime.fromtimestamp(value / 1000, tz=dt_timezone.utc)  # raises on absurd values


def _outcome_payload(row, result=None):
    """What the phone is told about one scan. Both outcomes are final: the phone deletes its copy."""
    ok = row.outcome == OfflineScan.Outcome.ACCEPTED
    data = {"id": str(row.client_id), "ok": ok, "code": row.code or "ok"}
    if ok:
        data.update(result or {})
        data.setdefault("message", row.message)
    else:
        data["error"] = row.message
    return data


def _refuse(request, user, row, code, message):
    row.outcome, row.code, row.message = OfflineScan.Outcome.REJECTED, code, message[:255]
    row.save()
    when = timezone.localtime(row.captured_at_device).strftime("%d %b %H:%M")
    notify(user, "Offline clock-in not recorded",
           f"Your scan from {when} could not be recorded: {message}", "warning", reverse("my_attendance"))
    audit(request, "attendance.offline_rejected", None,
          f"client={row.client_id}; code={code}; device_time={row.captured_at_device:%Y-%m-%d %H:%M:%S}Z", actor=user)


def sync_offline_scans(request, payload):
    """Process a batch from request.user. Returns one result dict per well-formed item.

    Raises ValueError/TypeError for a malformed batch (the view turns that into HTTP 400).
    """
    user = request.user
    server_now = timezone.now()
    items = payload.get("items")
    if not isinstance(items, list) or not items or len(items) > MAX_BATCH:
        raise ValueError("bad batch")

    # How far the phone's clock is from ours, measured at the moment the batch was sent.
    try:
        offset = round((server_now - _from_ms(payload.get("sent_at"))).total_seconds())
    except (ValueError, OverflowError, OSError):
        offset = 0

    parsed = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("bad item")
        try:
            parsed.append((uuid.UUID(str(item.get("id"))), _from_ms(item.get("captured_at")), item))
        except (ValueError, OverflowError, OSError):
            raise ValueError("bad item")
    parsed.sort(key=lambda t: t[1])  # replay in the order they happened: first scan in, second out

    results = []
    for client_id, device_dt, item in parsed:
        existing = OfflineScan.objects.filter(client_id=client_id).first()
        if existing is not None:
            results.append(_replayed(existing, user))
            continue
        try:
            with transaction.atomic():
                results.append(_process_one(request, user, client_id, device_dt, item, offset, server_now))
        except IntegrityError:
            # Lost a race with an identical upload that was still being processed.
            existing = OfflineScan.objects.filter(client_id=client_id).first()
            if existing is not None:
                results.append(_replayed(existing, user))
    return results


def _process_one(request, user, client_id, device_dt, item, offset, server_now):
    max_age = timedelta(hours=settings.OFFLINE_SCAN_MAX_AGE_HOURS)
    grace = timedelta(seconds=settings.OFFLINE_SCAN_FUTURE_GRACE_SECONDS)
    corrected = device_dt + timedelta(seconds=offset)

    # Inserting the receipt first makes the unique client_id the lock: a second, simultaneous
    # upload of the same scan fails on this insert instead of recording the scan twice.
    row = OfflineScan.objects.create(
        client_id=client_id, user=user, captured_at_device=device_dt, captured_at=corrected,
        clock_offset_s=offset, outcome=OfflineScan.Outcome.REJECTED)

    if corrected > server_now + grace:
        _refuse(request, user, row, "in_future",
                "The time on your phone was ahead of the real time. Check that your phone "
                "uses automatic date and time.")
        return _outcome_payload(row)
    if corrected < server_now - max_age:
        _refuse(request, user, row, "too_old",
                f"It was saved more than {settings.OFFLINE_SCAN_MAX_AGE_HOURS} hours ago. "
                f"Ask HR to add it manually.")
        return _outcome_payload(row)

    data = {"code": item.get("code"), "mode": "self", "lat": item.get("lat"),
            "lng": item.get("lng"), "accuracy": item.get("accuracy")}
    try:
        result = scan_from_code(request, data, now=min(corrected, server_now), self_source=R.Source.OFFLINE)
    except ScanError as exc:
        _refuse(request, user, row, exc.code, exc.message)
        return _outcome_payload(row)

    record = R.objects.filter(user=user, date=result["date"]).first()
    row.outcome, row.code, row.message, row.record = OfflineScan.Outcome.ACCEPTED, "ok", result["message"][:255], record
    row.save()
    audit(request, "attendance.offline_synced", record,
          f"client={client_id}; device_time={device_dt:%Y-%m-%d %H:%M:%S}Z; clock_offset={offset}s; "
          f"recorded_as={timezone.localtime(corrected):%H:%M:%S}", actor=user)
    return _outcome_payload(row, result)


def _replayed(existing, user):
    """The same scan sent again: answer with what happened the first time, record nothing new."""
    if existing.user_id != user.pk:
        return {"id": str(existing.client_id), "ok": False, "code": "forbidden",
                "error": "This scan belongs to another account."}
    return _outcome_payload(existing)
