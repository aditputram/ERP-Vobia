from django.urls import path

from . import historical_views, views


app_name = "inventory"

urlpatterns = [
    path("inbound/history/", historical_views.historical, name="historical"),
    path("inbound/history/<uuid:batch_id>/", historical_views.historical, name="historical_detail"),
    path("inbound/history/<uuid:batch_id>/approve/", historical_views.historical_approve, name="historical_approve"),
    path("", views.overview, name="overview"),
    path("turnover/", views.turnover, name="turnover"),
    path("inbound/", views.inbound, name="inbound"),
    path("inbound/po/<uuid:po_id>/receipt-report.pdf", views.inbound_po_receipt_pdf, name="inbound_po_receipt_pdf"),
    path("inbound/po/<uuid:po_id>/checklist.pdf", views.inbound_po_checklist_pdf, name="inbound_po_checklist_pdf"),
    path("inbound/pending-report.pdf", views.inbound_pending_report_pdf, name="inbound_pending_report_pdf"),
    path("inbound/completed-report.pdf", views.inbound_completed_report_pdf, name="inbound_completed_report_pdf"),
    path("returns/", views.return_log, name="return_log"),
    path("outbound/", views.outbound, name="outbound"),
    path("production/", views.production, name="production"),
    path("opening/", views.opening_import_list, name="opening_list"),
    path("opening/upload/", views.opening_import_upload, name="opening_upload"),
    path("opening/<uuid:batch_id>/", views.opening_import_detail, name="opening_detail"),
    path("opening/<uuid:batch_id>/approve/", views.opening_import_approve, name="opening_approve"),
]
