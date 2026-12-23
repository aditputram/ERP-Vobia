from django.urls import path

from . import views


app_name = "imports"

urlpatterns = [
    path("master/", views.master_import_list, name="master_list"),
    path("master/upload/", views.master_import_upload, name="master_upload"),
    path("master/<uuid:batch_id>/", views.master_import_detail, name="master_detail"),
    path("master/<uuid:batch_id>/approve/", views.master_import_approve, name="master_approve"),
    path("master/<uuid:batch_id>/cancel/", views.master_import_cancel, name="master_cancel"),
    path("sales/", views.sales_import_list, name="sales_list"),
    path("sales/store-traffic/", views.sales_store_traffic, name="sales_store_traffic"),
    path("sales/store-traffic/template/", views.sales_store_traffic_template, name="sales_store_traffic_template"),
    path("sales/upload/", views.sales_import_upload, name="sales_upload"),
    path("sales/website/template/", views.sales_website_template, name="sales_website_template"),
    path("sales/website/pull/", views.sales_website_upload_redirect, name="sales_website_upload_redirect"),
    path("sales/<uuid:batch_id>/", views.sales_import_detail, name="sales_detail"),
    path("sales/<uuid:batch_id>/reparse/", views.sales_import_reparse, name="sales_reparse"),
    path("sales/<uuid:batch_id>/approve/", views.sales_import_approve, name="sales_approve"),
]
