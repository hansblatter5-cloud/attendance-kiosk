import json
import uuid
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from accounts import qr
from accounts.audit import audit, notify
from accounts.models import Department, User, WorkShift
from accounts.permissions import attendance_scope, property_required
from accounts.utils import paginate

from . import reports as report_lib
from .forms import (HolidayForm, LocationForm, ManualRecordForm, RecordEditForm, ShiftForm,
                    SiteSettingsForm)
from .models import (AttendanceCorrection, AttendanceRecord, Holiday, OfficeLocation, SiteSettings)
from .offline import sync_offline_scans
from .services import ScanError, apply_times, process_scan, scan_from_code
from .stats import absences_between, dashboard_stats, month_bounds, personal_summary

R = AttendanceRecord


# ------------------------------------------------------------ dashboards
@login_required
def dashboard(request):
    user = request.user
    today = timezone.localdate()
    mine = R.objects.filter(user=user, date=today).first()
    start, end = month_bounds(today)
    ctx = {
        "today": today, "mine": mine, "my_summary": personal_summary(user, start, end),
        "month_label": start.strftime("%B %Y"),
        "recent": R.objects.filter(user=user).order_by("-date")[:7],
        "shift": user.shift or WorkShift.default(),
    }
    if not user.sees_management_views:
        return render(request, "attendance/dashboard_employee.html", ctx)

    day = parse_date(request.GET.get("date", "")) or today
    if day > today:
        day = today
    stats = dashboard_stats(attendance_scope(user), day)
    c = stats["counts"]
    total = max(c["total"], 1)
    other = c["total"] - (c["on_time"] + c["late"] + c["waiting"] + c["absent"] + c["on_leave"])
    segments = [  # the roll-call bar: every employee in exactly one segment
        ("on-time", "On time", c["on_time"]), ("late", "Late", c["late"]),
        ("waiting", "Not in yet", c["waiting"]), ("absent", "Absent", c["absent"]),
        ("leave", "On leave", c["on_leave"]), ("off", "Not scheduled", max(other, 0)),
    ]
    stats["segments"] = [{"key": k, "label": l, "n": n, "pct": round(100 * n / total, 1)} for k, l, n in segments if n]
    chart = {
        "depts": {"labels": [d["name"] for d in stats["departments"]],
                  "present": [d["present"] - d["late"] for d in stats["departments"]],
                  "late": [d["late"] for d in stats["departments"]],
                  "absent": [d["absent"] for d in stats["departments"]],
                  "waiting": [d["waiting"] for d in stats["departments"]]},
        "trend": stats["trend"],
    }
    ctx.update({"stats": stats, "chart": chart, "is_today": day == today, "scope_label": (
        "the whole company" if user.can_view_all else "your department" if user.role == User.Role.DEPT_MANAGER else "your team")})
    return render(request, "attendance/dashboard_management.html", ctx)


# -------------------------------------------------------------- scanning
@login_required
def scan_page(request):
    today = timezone.localdate()
    return render(request, "attendance/scan.html", {
        "mode": "self", "mine": R.objects.filter(user=request.user, date=today).first(),
        "locations": OfficeLocation.objects.filter(is_active=True),
    })


@property_required("can_use_kiosk")
def kiosk_page(request):
    return render(request, "attendance/scan.html", {"mode": "kiosk"})


@require_POST
@login_required
def api_scan(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"ok": False, "code": "bad_request", "error": "Invalid request."}, status=400)
    try:
        result = scan_from_code(request, data)
    except ScanError as exc:
        return JsonResponse({"ok": False, "code": exc.code, "error": exc.message}, status=exc.status)
    return JsonResponse({"ok": True, **result})


@require_POST
def api_sync(request):
    """Receive scans a phone captured while offline. Answers JSON even when signed out (401)."""
    if not request.user.is_authenticated:
        return JsonResponse({"ok": False, "code": "auth", "error": "Sign in to send your saved scans."}, status=401)
    try:
        payload = json.loads(request.body or b"{}")
        results = sync_offline_scans(request, payload)
    except (ValueError, TypeError):
        return JsonResponse({"ok": False, "code": "bad_request", "error": "Invalid request."}, status=400)
    return JsonResponse({"ok": True, "results": results})


@never_cache
def scan_shell(request):
    """Sign-in-free scanner page. The service worker keeps a copy so the phone can scan with no signal."""
    return render(request, "attendance/scan_shell.html", {"mode": "self"})


# ------------------------------------------------------------- records
@login_required
def my_attendance(request):
    today = timezone.localdate()
    month = request.GET.get("month", "")
    try:
        year, mon = (int(x) for x in month.split("-"))
        start, end = month_bounds(today.replace(year=year, month=mon, day=1))
    except (ValueError, TypeError):
        start, end = month_bounds(today)
    records = R.objects.filter(user=request.user, date__range=(start, end)).order_by("-date")
    absent_days = sorted(d for _u, d in absences_between([request.user], start, end))
    return render(request, "attendance/my_attendance.html", {
        "records": records, "summary": personal_summary(request.user, start, end),
        "absent_days": absent_days, "month_value": start.strftime("%Y-%m"), "month_label": start.strftime("%B %Y"),
    })


@login_required
def records(request):
    if not request.user.sees_management_views:
        raise PermissionDenied
    today = timezone.localdate()
    start = parse_date(request.GET.get("start", "")) or today.replace(day=1)
    end = parse_date(request.GET.get("end", "")) or today
    dept, flag, q = request.GET.get("department", ""), request.GET.get("flag", ""), request.GET.get("q", "").strip()
    qs = (R.objects.filter(user__in=attendance_scope(request.user), date__range=(start, end))
          .select_related("user", "user__department"))
    if dept.isdigit():
        qs = qs.filter(user__department_id=int(dept))
    if q:
        qs = qs.filter(Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q) | Q(user__employee_id__icontains=q))
    if flag == "late":
        qs = qs.filter(late_minutes__gt=0)
    elif flag == "early":
        qs = qs.filter(early_minutes__gt=0)
    elif flag == "open":
        qs = qs.filter(check_in__isnull=False, check_out__isnull=True)
    elif flag in ("absent", "leave"):
        qs = qs.filter(status=flag)
    page, qstr = paginate(request, qs.order_by("-date", "user__first_name"), 25)
    return render(request, "attendance/records.html", {
        "page": page, "qs": qstr, "start": start, "end": end, "departments": Department.objects.all(),
        "filters": {"department": dept, "flag": flag, "q": q},
    })


@login_required
def record_detail(request, pk):
    rec = get_object_or_404(R.objects.select_related("user", "user__department", "in_location", "recorded_by"), pk=pk)
    if not attendance_scope(request.user).filter(pk=rec.user_id).exists():
        raise PermissionDenied
    return render(request, "attendance/record_detail.html", {"rec": rec, "corrections": rec.corrections.select_related("corrected_by")})


def _apply_edit(request, rec, data):
    old = (rec.check_in, rec.check_out, rec.status)
    rec.status = data["status"]
    rec.check_in = data.get("check_in") if rec.status == R.Status.PRESENT else None
    rec.check_out = data.get("check_out") if rec.status == R.Status.PRESENT else None
    rec.note = data["reason"]
    rec.recorded_by = request.user
    apply_times(rec, rec.user.shift or WorkShift.default())
    rec.save()
    AttendanceCorrection.objects.create(
        record=rec, corrected_by=request.user, reason=data["reason"],
        old_check_in=old[0], old_check_out=old[1], old_status=old[2],
        new_check_in=rec.check_in, new_check_out=rec.check_out, new_status=rec.status)
    audit(request, "attendance.corrected", rec, f"{rec.user.employee_id} {rec.date}: {data['reason']}")
    notify(rec.user, "Attendance record updated", f"HR updated your attendance for {rec.date:%d %b %Y}: {data['reason']}",
           "info", "/attendance/me/")


@property_required("can_correct_attendance")
def record_correct(request, pk):
    rec = get_object_or_404(R.objects.select_related("user"), pk=pk)
    initial = {"status": rec.status, "check_in": rec.check_in, "check_out": rec.check_out}
    form = RecordEditForm(request.POST or None, initial=initial, record_date=rec.date)
    if request.method == "POST" and form.is_valid():
        _apply_edit(request, rec, form.cleaned_data)
        messages.success(request, "Attendance record corrected and logged.")
        return redirect("record_detail", pk=rec.pk)
    return render(request, "form.html", {
        "title": f"Correct attendance: {rec.user.display_name}, {rec.date:%d %b %Y}", "form": form,
        "back_url": "records", "submit_label": "Save correction", "colw": 6})


@property_required("can_correct_attendance")
def record_add(request):
    form = ManualRecordForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        rec = R(user=d["employee"], date=d["date"], source_in=R.Source.MANUAL)
        rec.source_out = R.Source.MANUAL if d.get("check_out") else ""
        _apply_edit(request, rec, d)
        messages.success(request, "Manual attendance record added and logged.")
        return redirect("record_detail", pk=rec.pk)
    return render(request, "form.html", {
        "title": "Add attendance record manually", "form": form, "back_url": "records",
        "submit_label": "Add record", "colw": 6})


# --------------------------------------------------------------- reports
@login_required
def reports(request):
    if not request.user.sees_management_views:
        raise PermissionDenied
    g = request.GET
    kind = g.get("type", "daily")
    if kind not in dict(report_lib.REPORT_TYPES):
        kind = "daily"
    today = timezone.localdate()
    params = {"date": parse_date(g.get("date", "")) or today}
    try:
        year, mon = (int(x) for x in g.get("month", "").split("-"))
        params["month"] = today.replace(year=year, month=mon, day=1)
    except (ValueError, TypeError):
        params["month"] = today.replace(day=1)
    params["start"] = parse_date(g.get("start", "")) or today - timedelta(days=29)
    params["end"] = parse_date(g.get("end", "")) or today

    users = attendance_scope(request.user)
    dept = g.get("department", "")
    if dept.isdigit():
        users = users.filter(department_id=int(dept))
    rep = report_lib.build_report(kind, users, params)

    fmt = g.get("format", "")
    if fmt in ("pdf", "xlsx"):
        audit(request, "report.exported", details=f"{kind} as {fmt}")
        return report_lib.export_pdf(rep) if fmt == "pdf" else report_lib.export_xlsx(rep)

    export_qs = g.copy()
    export_qs.pop("format", None)
    return render(request, "attendance/reports.html", {
        "rep": rep, "kind": kind, "types": report_lib.REPORT_TYPES, "params": params,
        "departments": Department.objects.all(), "dept": dept, "export_qs": export_qs.urlencode(),
        "month_value": params["month"].strftime("%Y-%m"),
    })


# ---------------------------------------------------- configuration pages
@property_required("can_configure")
def shifts(request):
    return render(request, "attendance/shifts.html", {"shifts": WorkShift.objects.all()})


def _simple_form(request, form, title, back, label, success_msg, action, obj_for_audit=None, **extra):
    if request.method == "POST" and form.is_valid():
        obj = form.save()
        audit(request, action, obj)
        messages.success(request, success_msg)
        return redirect(back)
    return render(request, "form.html", {"title": title, "form": form, "back_url": back, "submit_label": label, **extra})


@property_required("can_configure")
def shift_create(request):
    return _simple_form(request, ShiftForm(request.POST or None), "New work shift", "shifts", "Create shift",
                        "Shift created.", "shift.created", colw=6)


@property_required("can_configure")
def shift_edit(request, pk):
    obj = get_object_or_404(WorkShift, pk=pk)
    return _simple_form(request, ShiftForm(request.POST or None, instance=obj), f"Edit {obj.name}", "shifts",
                        "Save changes", "Shift updated.", "shift.updated", colw=6)


@property_required("can_configure")
def holidays(request):
    form = HolidayForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        obj = form.save()
        audit(request, "holiday.created", obj, str(obj.date))
        messages.success(request, "Holiday added. Nobody is marked absent on that day.")
        return redirect("holidays")
    return render(request, "attendance/holidays.html", {
        "form": form, "holidays": Holiday.objects.filter(date__gte=timezone.localdate() - timedelta(days=365))})


@require_POST
@property_required("can_configure")
def holiday_delete(request, pk):
    obj = get_object_or_404(Holiday, pk=pk)
    audit(request, "holiday.deleted", obj, str(obj.date))
    obj.delete()
    messages.success(request, "Holiday removed.")
    return redirect("holidays")


@property_required("can_configure")
def locations(request):
    return render(request, "attendance/locations.html", {"locations": OfficeLocation.objects.all()})


@property_required("can_configure")
def location_create(request):
    return _simple_form(request, LocationForm(request.POST or None), "New office location", "locations",
                        "Add location", "Location added.", "location.created", colw=6)


@property_required("can_configure")
def location_edit(request, pk):
    obj = get_object_or_404(OfficeLocation, pk=pk)
    return _simple_form(request, LocationForm(request.POST or None, instance=obj), f"Edit {obj.name}", "locations",
                        "Save changes", "Location updated.", "location.updated", colw=6)


@property_required("can_configure")
def location_qr(request, pk):
    obj = get_object_or_404(OfficeLocation, pk=pk)
    return HttpResponse(qr.make_qr_png(qr.site_payload(obj), box_size=14), content_type="image/png",
                        headers={"Cache-Control": "private, no-store"})


@property_required("can_configure")
def location_poster(request, pk):
    obj = get_object_or_404(OfficeLocation, pk=pk)
    audit(request, "location.poster_viewed", obj)
    return render(request, "attendance/location_poster.html", {"loc": obj})


@require_POST
@property_required("can_configure")
def location_regenerate_qr(request, pk):
    obj = get_object_or_404(OfficeLocation, pk=pk)
    obj.qr_token = uuid.uuid4()
    obj.save(update_fields=["qr_token"])
    audit(request, "location.qr_regenerated", obj)
    messages.success(request, "New office QR issued. Print and replace the old poster.")
    return redirect("locations")


@property_required("is_admin")
def site_settings(request):
    obj = SiteSettings.get()
    form = SiteSettingsForm(request.POST or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        form.save()
        audit(request, "settings.updated", obj, ", ".join(form.changed_data))
        messages.success(request, "Settings saved.")
        return redirect("site_settings")
    return render(request, "form.html", {"title": "Attendance settings", "form": form, "back_url": "dashboard",
                                         "submit_label": "Save settings", "colw": 6})
