"""Run with:  DB_ENGINE=sqlite DJANGO_DEBUG=1 python manage.py test"""
import json
import tempfile
import uuid
from datetime import datetime, time, timedelta

from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts import qr
from accounts.audit import audit
from accounts.models import AuditLog, Department, Notification, User, WorkShift
from accounts.permissions import attendance_scope

from . import reports
from .models import AttendanceRecord, Holiday, OfficeLocation, OfflineScan, SiteSettings
from .services import ScanError, apply_times, process_scan
from .stats import absences_between, dashboard_stats

R = AttendanceRecord
PASSWORD = "Pass-12345-x"


def prev_monday():
    today = timezone.localdate()
    return today - timedelta(days=today.weekday() + 7)  # a past Monday: always a working day


def at(day, h, m=0):
    return timezone.make_aware(datetime.combine(day, time(h, m)))


def mk(username, role="employee", dept=None, **kw):
    fields = dict(first_name=username.title(), last_name="Test", must_change_password=False,
                  date_joined=timezone.now() - timedelta(days=90))
    fields.update(kw)
    u = User(username=username, role=role, department=dept, **fields)
    u.set_password(PASSWORD)
    u.save()
    return u


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.it = Department.objects.create(name="Information Technology", code="IT")
        cls.sales = Department.objects.create(name="Sales", code="SAL")
        cls.shift = WorkShift.objects.create(name="Standard", is_default=True)  # 08:00-17:00, 15 min grace
        cls.admin = mk("admin", "super_admin", track_attendance=False)
        cls.hr = mk("hr", "hr_manager")
        cls.dm = mk("dm", "dept_manager", cls.it)
        cls.emp = mk("emp", "employee", cls.it)
        cls.other = mk("other", "employee", cls.sales)
        cls.day = prev_monday()


class ScanRuleTests(Base):
    def scan(self, h, m=0, who=None, **kw):
        return process_scan(employee=who or self.emp, source="kiosk", now=at(self.day, h, m), **kw)

    def test_on_time_checkin(self):
        r = self.scan(8, 10)
        self.assertEqual(r["action"], "check_in")
        self.assertEqual(r["late_minutes"], 0)
        self.assertEqual(r["employee_id"], self.emp.employee_id)

    def test_late_checkin_alerts_managers(self):
        r = self.scan(8, 30)
        self.assertEqual(r["late_minutes"], 30)
        self.assertTrue(Notification.objects.filter(user=self.hr, title__startswith="Late arrival").exists())
        self.assertTrue(Notification.objects.filter(user=self.dm, title__startswith="Late arrival").exists())
        self.assertTrue(Notification.objects.filter(user=self.emp, title="Attendance confirmed").exists())

    def test_duplicate_scan_blocked(self):
        self.scan(8, 10)
        with self.assertRaises(ScanError) as ctx:
            self.scan(8, 12)
        self.assertEqual(ctx.exception.code, "duplicate")
        self.assertEqual(R.objects.filter(user=self.emp).count(), 1)

    def test_checkout_early_then_complete(self):
        self.scan(8, 0)
        r = self.scan(16, 0)
        self.assertEqual(r["action"], "check_out")
        self.assertEqual(r["early_minutes"], 60)
        with self.assertRaises(ScanError) as ctx:
            self.scan(17, 30)
        self.assertEqual(ctx.exception.code, "completed")

    def test_inactive_account_cannot_scan(self):
        self.other.status = User.Status.SUSPENDED
        self.other.save()
        with self.assertRaises(ScanError) as ctx:
            self.scan(8, 0, who=self.other)
        self.assertEqual(ctx.exception.code, "inactive")

    def test_location_enforced_when_required(self):
        loc = OfficeLocation.objects.create(name="HQ", latitude="-6.792400", longitude="39.208300", radius_m=150)
        cfg = SiteSettings.get()
        cfg.require_location = True
        cfg.save()
        with self.assertRaises(ScanError) as ctx:
            self.scan(8, 0, lat=-6.9, lng=39.3, accuracy=10)
        self.assertEqual(ctx.exception.code, "outside_location")
        with self.assertRaises(ScanError) as ctx:
            self.scan(8, 0)
        self.assertEqual(ctx.exception.code, "location_required")
        self.scan(8, 5, lat=-6.7925, lng=39.2083, accuracy=10)
        rec = R.objects.get(user=self.emp, date=self.day)
        self.assertEqual(rec.in_location, loc)

    def test_integrity_hash_detects_tampering(self):
        self.scan(8, 0)
        rec = R.objects.get(user=self.emp, date=self.day)
        self.assertTrue(rec.is_intact)
        R.objects.filter(pk=rec.pk).update(check_in=at(self.day, 7, 0))  # direct DB edit
        rec.refresh_from_db()
        self.assertFalse(rec.is_intact)

    def test_holiday_means_no_late_flag(self):
        Holiday.objects.create(date=self.day, name="Test holiday")
        rec = R(user=self.emp, date=self.day, check_in=at(self.day, 9, 30))
        apply_times(rec, self.shift)
        self.assertEqual(rec.late_minutes, 0)
        self.assertEqual(absences_between([self.emp], self.day, self.day), [])


class ApiTests(Base):
    def post(self, user, payload):
        self.client.force_login(user)
        return self.client.post(reverse("api_scan"), json.dumps(payload), content_type="application/json")

    def test_self_scan_with_office_qr_then_duplicate(self):
        loc = OfficeLocation.objects.create(name="HQ", latitude="-6.7924", longitude="39.2083")
        resp = self.post(self.emp, {"code": qr.site_payload(loc), "mode": "self"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()["ok"])
        again = self.post(self.emp, {"code": qr.site_payload(loc), "mode": "self"})
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["code"], "duplicate")

    def test_badge_rejected_in_self_mode(self):
        resp = self.post(self.emp, {"code": qr.user_payload(self.other), "mode": "self"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "wrong_qr")

    def test_kiosk_requires_privileged_role(self):
        denied = self.post(self.emp, {"code": qr.user_payload(self.other), "mode": "kiosk"})
        self.assertEqual(denied.status_code, 403)
        self.assertFalse(R.objects.filter(user=self.other).exists())
        ok = self.post(self.hr, {"code": qr.user_payload(self.other), "mode": "kiosk"})
        self.assertEqual(ok.status_code, 200, ok.content)
        rec = R.objects.get(user=self.other)
        self.assertEqual(rec.source_in, "kiosk")
        self.assertEqual(rec.recorded_by, self.hr)

    def test_garbage_and_replaced_codes(self):
        self.assertEqual(self.post(self.hr, {"code": "hello", "mode": "kiosk"}).status_code, 400)
        old = qr.user_payload(self.other)
        import uuid
        self.other.qr_token = uuid.uuid4()
        self.other.save()
        self.assertEqual(self.post(self.hr, {"code": old, "mode": "kiosk"}).status_code, 400)

    def test_login_required(self):
        self.client.logout()
        resp = self.client.post(reverse("api_scan"), "{}", content_type="application/json")
        self.assertEqual(resp.status_code, 302)


class PermissionTests(Base):
    def test_scope_by_role(self):
        self.assertIn(self.emp, attendance_scope(self.dm))
        self.assertNotIn(self.other, attendance_scope(self.dm))
        self.assertEqual(list(attendance_scope(self.emp)), [self.emp])
        self.assertIn(self.other, attendance_scope(self.hr))

    def test_employee_cannot_open_management_pages(self):
        self.client.force_login(self.emp)
        for name in ("records", "reports", "employee_list", "department_list", "shifts", "audit_log", "backups", "kiosk"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 403, name)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_dept_manager_sees_only_department_records(self):
        today = timezone.localdate()
        for u in (self.emp, self.other):
            R.objects.create(user=u, date=today, check_in=timezone.now())
        self.client.force_login(self.dm)
        resp = self.client.get(reverse("records"), {"start": today, "end": today})
        self.assertEqual(resp.status_code, 200)
        ids = {r.user_id for r in resp.context["page"]}
        self.assertEqual(ids, {self.emp.pk})
        rec_other = R.objects.get(user=self.other)
        self.assertEqual(self.client.get(reverse("record_detail", args=[rec_other.pk])).status_code, 403)

    def test_employee_qr_png_privacy(self):
        self.client.force_login(self.emp)
        own = self.client.get(reverse("employee_qr", args=[self.emp.pk]))
        self.assertEqual(own.status_code, 200)
        self.assertTrue(own.content.startswith(b"\x89PNG"))
        self.assertEqual(self.client.get(reverse("employee_qr", args=[self.other.pk])).status_code, 403)

    def test_hr_registers_employee_but_cannot_make_super_admin(self):
        self.client.force_login(self.hr)
        data = {"username": "newbie", "first_name": "New", "last_name": "Hire", "role": "employee",
                "status": "active", "track_attendance": "on"}
        resp = self.client.post(reverse("employee_create"), data)
        self.assertEqual(resp.status_code, 302, getattr(resp, "context", None) and resp.context["form"].errors)
        u = User.objects.get(username="newbie")
        self.assertTrue(u.employee_id.startswith("MK-"))
        self.assertTrue(u.must_change_password)
        resp = self.client.post(reverse("employee_create"), dict(data, username="sneaky", role="super_admin"))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(username="sneaky").exists())

    def test_temporary_password_forces_change(self):
        u = mk("temp", must_change_password=True)
        self.client.force_login(u)
        resp = self.client.get(reverse("dashboard"))
        self.assertRedirects(resp, reverse("password_change"), fetch_redirect_response=False)

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_login_lockout_after_failures(self):
        for _ in range(5):
            self.client.post(reverse("login"), {"username": "emp", "password": "wrong"})
        resp = self.client.post(reverse("login"), {"username": "emp", "password": PASSWORD})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Too many failed attempts")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_audit_log_is_append_only(self):
        entry = audit(None, "test.event", details="x")
        entry.details = "changed"
        with self.assertRaises(PermissionDenied):
            entry.save()
        with self.assertRaises(PermissionDenied):
            entry.delete()
        self.assertTrue(AuditLog.objects.filter(action="test.event").exists())

    def test_backups_page_admin_only(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(BACKUP_DIR=tmp):
            self.client.force_login(self.hr)
            self.assertEqual(self.client.get(reverse("backups")).status_code, 403)
            self.client.force_login(self.admin)
            self.assertEqual(self.client.get(reverse("backups")).status_code, 200)


class CorrectionTests(Base):
    def make_record(self):
        return R.objects.create(user=self.emp, date=self.day, check_in=at(self.day, 9, 0), late_minutes=60)

    def test_correction_requires_reason_and_is_logged(self):
        rec = self.make_record()
        self.client.force_login(self.hr)
        url = reverse("record_correct", args=[rec.pk])
        form = {"status": "present", "check_in": f"{self.day}T08:05", "check_out": f"{self.day}T17:00"}
        self.assertEqual(self.client.post(url, form).status_code, 200)  # missing reason
        self.assertEqual(rec.corrections.count(), 0)
        resp = self.client.post(url, dict(form, reason="Forgot to scan, confirmed by supervisor"))
        self.assertEqual(resp.status_code, 302)
        rec.refresh_from_db()
        self.assertEqual(rec.late_minutes, 0)
        self.assertTrue(rec.is_intact)
        self.assertEqual(rec.corrections.count(), 1)
        self.assertTrue(AuditLog.objects.filter(action="attendance.corrected").exists())

    def test_only_hr_or_admin_can_correct(self):
        rec = self.make_record()
        for u in (self.dm, self.emp):
            self.client.force_login(u)
            self.assertEqual(self.client.get(reverse("record_correct", args=[rec.pk])).status_code, 403)


class DashboardAndReportTests(Base):
    def setUp(self):
        self.e1 = mk("e1", dept=self.it)
        self.e2 = mk("e2", dept=self.it)
        self.e3 = mk("e3", dept=self.sales)
        self.e4 = mk("e4", dept=self.sales, status=User.Status.ON_LEAVE)
        for u, hh, mm in ((self.e1, 8, 0), (self.e2, 8, 40)):
            rec = R(user=u, date=self.day, check_in=at(self.day, hh, mm))
            apply_times(rec, self.shift)
            rec.save()
        self.users = User.objects.filter(pk__in=[self.e1.pk, self.e2.pk, self.e3.pk, self.e4.pk])

    def test_dashboard_counts(self):
        c = dashboard_stats(self.users, self.day)["counts"]
        self.assertEqual(c["total"], 4)
        self.assertEqual(c["present"], 2)
        self.assertEqual(c["late"], 1)
        self.assertEqual(c["on_time"], 1)
        self.assertEqual(c["absent"], 1)
        self.assertEqual(c["not_checked_in"], 1)
        self.assertEqual(c["on_leave"], 1)
        self.assertEqual(c["at_work"], 2)
        self.assertEqual(c["rate"], 67)

    def test_all_report_types_build(self):
        params = {"date": self.day, "month": self.day.replace(day=1), "start": self.day, "end": self.day}
        for kind, _label in reports.REPORT_TYPES:
            rep = reports.build_report(kind, self.users, params)
            self.assertTrue(rep.headers, kind)
        daily = reports.build_report("daily", self.users, params)
        self.assertEqual(len(daily.rows), 4)
        late = reports.build_report("late", self.users, params)
        self.assertEqual(len(late.rows), 1)
        absence = reports.build_report("absence", self.users, params)
        self.assertEqual([r[3] for r in absence.rows], ["E3 Test"])

    def test_exports(self):
        self.client.force_login(self.admin)
        base = {"type": "daily", "date": str(self.day)}
        pdf = self.client.get(reverse("reports"), dict(base, format="pdf"))
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        xlsx = self.client.get(reverse("reports"), dict(base, format="xlsx"))
        self.assertIn("spreadsheetml", xlsx["Content-Type"])
        self.assertTrue(xlsx.content.startswith(b"PK"))
        for kind, _ in reports.REPORT_TYPES:
            self.assertEqual(self.client.get(reverse("reports"), {"type": kind}).status_code, 200, kind)

    def test_management_dashboard_renders(self):
        self.client.force_login(self.hr)
        resp = self.client.get(reverse("dashboard"), {"date": str(self.day)})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Roll call")

    def test_mark_absences_command_is_idempotent(self):
        call_command("mark_absences", date=str(self.day), verbosity=0)
        self.assertTrue(R.objects.filter(user=self.e3, date=self.day, status="absent").exists())
        self.assertFalse(R.objects.filter(user=self.e4, date=self.day).exists())  # on leave
        before = R.objects.count()
        call_command("mark_absences", date=str(self.day), verbosity=0)
        self.assertEqual(R.objects.count(), before)
        self.assertTrue(Notification.objects.filter(user=self.e3, title="Marked absent").exists())

    def test_daily_summary_command(self):
        call_command("send_daily_summary", date=str(self.day), verbosity=0)
        self.assertTrue(Notification.objects.filter(user=self.hr, title__startswith="Attendance summary").exists())


def ms(dt):
    """Milliseconds since 1970, like JavaScript's Date.now()."""
    return int(dt.timestamp() * 1000)


@override_settings(OFFLINE_SCAN_MAX_AGE_HOURS=24 * 30)  # the tests use a past Monday as "the day it was scanned"
class OfflineSyncTests(Base):
    def setUp(self):
        self.loc = OfficeLocation.objects.create(name="HQ", latitude="-6.792400", longitude="39.208300", radius_m=150)
        self.code = qr.site_payload(self.loc)

    def item(self, when, cid=None, **extra):
        data = {"id": str(cid or uuid.uuid4()), "code": self.code, "mode": "self", "captured_at": ms(when)}
        data.update(extra)
        return data

    def sync(self, items, user=None, sent_at=None):
        self.client.force_login(user or self.emp)
        body = {"sent_at": sent_at if sent_at is not None else ms(timezone.now()), "items": items}
        return self.client.post(reverse("api_sync"), json.dumps(body), content_type="application/json")

    def test_scan_is_recorded_at_the_time_it_was_captured(self):
        resp = self.sync([self.item(at(self.day, 8, 30))])
        self.assertEqual(resp.status_code, 200, resp.content)
        result = resp.json()["results"][0]
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["time"], "08:30")
        self.assertEqual(result["late_minutes"], 30)
        rec = R.objects.get(user=self.emp, date=self.day)
        self.assertEqual(rec.source_in, R.Source.OFFLINE)
        scan = OfflineScan.objects.get()
        self.assertEqual(scan.outcome, OfflineScan.Outcome.ACCEPTED)
        self.assertEqual(scan.record, rec)
        self.assertTrue(AuditLog.objects.filter(action="attendance.offline_synced").exists())
        self.assertTrue(Notification.objects.filter(user=self.hr, title__startswith="Late arrival").exists())

    def test_in_then_out_replayed_in_the_order_they_happened(self):
        out = self.item(at(self.day, 17, 5))
        first = self.item(at(self.day, 8, 5))
        results = self.sync([out, first]).json()["results"]  # sent in the wrong order on purpose
        self.assertEqual([r["action"] for r in results], ["check_in", "check_out"])
        rec = R.objects.get(user=self.emp, date=self.day)
        self.assertEqual(rec.source_in, R.Source.OFFLINE)
        self.assertEqual(rec.source_out, R.Source.OFFLINE)
        self.assertEqual(timezone.localtime(rec.check_out).strftime("%H:%M"), "17:05")

    def test_sending_the_same_scan_twice_records_it_once(self):
        cid = uuid.uuid4()
        a = self.item(at(self.day, 8, 5), cid)
        self.assertTrue(self.sync([a]).json()["results"][0]["ok"])
        again = self.sync([a]).json()["results"][0]
        self.assertTrue(again["ok"])
        self.assertEqual(OfflineScan.objects.count(), 1)
        rec = R.objects.get(user=self.emp, date=self.day)
        self.assertIsNone(rec.check_out)  # the replay did not turn the check-in into a check-out

    def test_wrong_phone_clock_is_corrected(self):
        behind = timedelta(hours=3)  # the phone thinks it is 3 hours earlier than it really is
        item = self.item(at(self.day, 8, 10) - behind)
        resp = self.sync([item], sent_at=ms(timezone.now() - behind))
        self.assertTrue(resp.json()["results"][0]["ok"], resp.content)
        rec = R.objects.get(user=self.emp, date=self.day)
        self.assertLessEqual(abs((rec.check_in - at(self.day, 8, 10)).total_seconds()), 5)
        self.assertAlmostEqual(OfflineScan.objects.get().clock_offset_s, 3 * 3600, delta=5)

    def test_scan_older_than_the_limit_is_refused(self):
        with override_settings(OFFLINE_SCAN_MAX_AGE_HOURS=24):
            result = self.sync([self.item(timezone.now() - timedelta(days=3))]).json()["results"][0]
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "too_old")
        self.assertFalse(R.objects.filter(user=self.emp).exists())
        self.assertTrue(Notification.objects.filter(user=self.emp, title="Offline clock-in not recorded").exists())
        self.assertEqual(OfflineScan.objects.get().outcome, OfflineScan.Outcome.REJECTED)

    def test_scan_from_the_future_is_refused(self):
        result = self.sync([self.item(timezone.now() + timedelta(hours=1))]).json()["results"][0]
        self.assertEqual((result["ok"], result["code"]), (False, "in_future"))
        self.assertFalse(R.objects.filter(user=self.emp).exists())

    def test_invalid_codes_are_refused_not_recorded(self):
        bad = self.item(at(self.day, 8, 0), code="MKSITE:" + str(uuid.uuid4()))  # unknown office
        badge = self.item(at(self.day, 8, 1), code=qr.user_payload(self.other))  # badges only work at the kiosk
        results = self.sync([bad, badge]).json()["results"]
        self.assertEqual([r["code"] for r in results], ["invalid_qr", "wrong_qr"])
        self.assertFalse(R.objects.exists())
        self.assertEqual(OfflineScan.objects.filter(outcome="rejected").count(), 2)

    def test_gps_saved_at_scan_time_is_checked_when_required(self):
        cfg = SiteSettings.get()
        cfg.require_location = True
        cfg.save()
        far = self.item(at(self.day, 8, 0), lat=-6.9, lng=39.3, accuracy=10)
        near = self.item(at(self.day, 8, 5), lat=-6.7925, lng=39.2083, accuracy=10)
        none = self.item(at(self.day, 8, 3))
        results = self.sync([far, none, near]).json()["results"]
        self.assertEqual([r["code"] for r in results], ["outside_location", "location_required", "ok"])
        self.assertEqual(R.objects.get(user=self.emp).in_location, self.loc)

    def test_cannot_replay_or_claim_someone_elses_scan(self):
        cid = uuid.uuid4()
        self.assertTrue(self.sync([self.item(at(self.day, 8, 5), cid)]).json()["results"][0]["ok"])
        stolen = self.sync([self.item(at(self.day, 8, 5), cid)], user=self.other).json()["results"][0]
        self.assertEqual((stolen["ok"], stolen["code"]), (False, "forbidden"))
        self.assertFalse(R.objects.filter(user=self.other).exists())

    def test_signed_out_gets_401_json_and_bad_batches_get_400(self):
        self.client.logout()
        resp = self.client.post(reverse("api_sync"), "{}", content_type="application/json")
        self.assertEqual((resp.status_code, resp.json()["code"]), (401, "auth"))
        item = self.item(at(self.day, 8, 0))
        for body in ({"items": []}, {"items": "x"}, {"items": [{"id": "nope", "captured_at": 1}]},
                     {"items": [{"id": str(uuid.uuid4()), "captured_at": "yesterday"}]},
                     {"items": [item] * 26}):
            self.client.force_login(self.emp)
            resp = self.client.post(reverse("api_sync"), json.dumps(body), content_type="application/json")
            self.assertEqual(resp.status_code, 400, body)
        self.assertFalse(R.objects.exists())

    def test_offline_shell_is_public_and_the_service_worker_serves_it(self):
        self.client.logout()
        page = self.client.get(reverse("scan_shell"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'id="scanner"')
        self.assertNotContains(page, self.emp.display_name)
        sw = self.client.get(reverse("sw")).content.decode()
        self.assertIn(reverse("scan_shell"), sw)

    def test_pages_carry_what_the_offline_queue_needs(self):
        self.client.force_login(self.emp)
        page = self.client.get(reverse("scan"))
        self.assertContains(page, f'data-uid="{self.emp.pk}"')
        self.assertContains(page, "js/offline-queue.js")
        self.assertContains(page, "vendor/jsQR.js")  # the scanner library is served locally, not from a CDN
        self.assertNotContains(page, "cdnjs.cloudflare.com/ajax/libs/jsQR")
        self.client.logout()
        self.assertNotContains(self.client.get(reverse("login")), "data-uid")
