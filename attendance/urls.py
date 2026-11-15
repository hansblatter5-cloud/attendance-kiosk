from django.urls import path

from . import views

urlpatterns = [
    path("scan/", views.scan_page, name="scan"),
    path("kiosk/", views.kiosk_page, name="kiosk"),
    path("scan/offline/", views.scan_shell, name="scan_shell"),
    path("api/scan/", views.api_scan, name="api_scan"),
    path("api/sync/", views.api_sync, name="api_sync"),
    path("me/", views.my_attendance, name="my_attendance"),
    path("records/", views.records, name="records"),
    path("records/add/", views.record_add, name="record_add"),
    path("records/<int:pk>/", views.record_detail, name="record_detail"),
    path("records/<int:pk>/correct/", views.record_correct, name="record_correct"),
    path("reports/", views.reports, name="reports"),
    path("shifts/", views.shifts, name="shifts"),
    path("shifts/new/", views.shift_create, name="shift_create"),
    path("shifts/<int:pk>/edit/", views.shift_edit, name="shift_edit"),
    path("holidays/", views.holidays, name="holidays"),
    path("holidays/<int:pk>/delete/", views.holiday_delete, name="holiday_delete"),
    path("locations/", views.locations, name="locations"),
    path("locations/new/", views.location_create, name="location_create"),
    path("locations/<int:pk>/edit/", views.location_edit, name="location_edit"),
    path("locations/<int:pk>/qr.png", views.location_qr, name="location_qr"),
    path("locations/<int:pk>/poster/", views.location_poster, name="location_poster"),
    path("locations/<int:pk>/regenerate-qr/", views.location_regenerate_qr, name="location_regenerate_qr"),
    path("settings/", views.site_settings, name="site_settings"),
]
