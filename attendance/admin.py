from django.contrib import admin

from .models import (AttendanceCorrection, AttendanceRecord, Holiday, OfficeLocation, OfflineScan,
                     SiteSettings)


class ReadOnlyAdmin(admin.ModelAdmin):
    """Attendance evidence is never edited or deleted through the admin site."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AttendanceRecord)
class AttendanceRecordAdmin(ReadOnlyAdmin):
    list_display = ("date", "user", "check_in", "check_out", "status", "late_minutes", "early_minutes")
    list_filter = ("status", "date")
    search_fields = ("user__first_name", "user__last_name", "user__employee_id")


@admin.register(AttendanceCorrection)
class AttendanceCorrectionAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "record", "corrected_by", "reason")


@admin.register(OfflineScan)
class OfflineScanAdmin(ReadOnlyAdmin):
    list_display = ("received_at", "user", "captured_at_device", "captured_at", "clock_offset_s", "outcome", "code")
    list_filter = ("outcome", "code")
    search_fields = ("user__first_name", "user__last_name", "user__employee_id")


admin.site.register(Holiday)
admin.site.register(OfficeLocation)
admin.site.register(SiteSettings)
