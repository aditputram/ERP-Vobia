from django.urls import path

from . import views


app_name = "rnd"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path(
        "notifications/<uuid:notification_id>/open/",
        views.notification_open,
        name="notification_open",
    ),
    path(
        "notifications/mark-all-read/",
        views.notifications_mark_all_read,
        name="notifications_mark_all_read",
    ),
    path("designing/", views.designing, name="designing"),
    path("designing/bulk-category/", views.design_bulk_set_category, name="design_bulk_set_category"),
    path("development/", views.development_list, name="development_list"),
    path(
        "development/<uuid:collection_id>/",
        views.development_detail,
        name="development_detail",
    ),
    path(
        "development/products/<uuid:product_id>/",
        views.development_product_detail,
        name="development_product_detail",
    ),
    path(
        "development/products/<uuid:product_id>/prototype/<int:prototype_number>/report/",
        views.prototype_sample_report,
        name="prototype_sample_report",
    ),
    path(
        "development/attachments/<uuid:attachment_id>/file/",
        views.development_stage_attachment_file,
        name="development_stage_attachment_file",
    ),
    path(
        "development/attachments/<uuid:attachment_id>/delete/",
        views.development_stage_attachment_delete,
        name="development_stage_attachment_delete",
    ),
    path("designing/<uuid:design_id>/", views.design_detail, name="design_detail"),
    path("designing/<uuid:design_id>/file/", views.design_file, name="design_file"),
    path("designing/<uuid:design_id>/category/", views.design_set_category, name="design_set_category"),
    path("designing/<uuid:design_id>/recommend/", views.design_recommend, name="design_recommend"),
    path(
        "designing/<uuid:design_id>/cancel-recommendation/",
        views.design_unrecommend,
        name="design_unrecommend",
    ),
    path("designing/<uuid:design_id>/delete/", views.design_delete, name="design_delete"),
    path("collections/new/", views.collection_create, name="collection_create"),
    path("collections/<uuid:collection_id>/", views.collection_detail, name="collection_detail"),
    path("collections/<uuid:collection_id>/edit/", views.collection_edit, name="collection_edit"),
    path("collections/<uuid:collection_id>/delete/", views.collection_delete, name="collection_delete"),
    path(
        "collections/<uuid:collection_id>/start-development/",
        views.collection_start_development,
        name="collection_start_development",
    ),
    path("collections/<uuid:collection_id>/handover/", views.collection_handover, name="collection_handover"),
    path(
        "collections/<uuid:collection_id>/marketing-preview/",
        views.collection_marketing_preview,
        name="collection_marketing_preview",
    ),
    path("products/<uuid:product_id>/", views.product_detail, name="product_detail"),
    path(
        "products/<uuid:product_id>/development-transition/",
        views.product_development_transition,
        name="product_development_transition",
    ),
    path("products/<uuid:product_id>/submit-approval/", views.product_submit_approval, name="product_submit"),
    path("products/<uuid:product_id>/approve/", views.product_approve, name="product_approve"),
    path("products/<uuid:product_id>/reject/", views.product_reject, name="product_reject"),
    path("products/<uuid:product_id>/duplicate/", views.product_duplicate, name="product_duplicate"),
    path("products/<uuid:product_id>/delete/", views.product_delete, name="product_delete"),
    path(
        "products/<uuid:product_id>/request-revision/",
        views.product_request_revision,
        name="product_request_revision",
    ),
    path(
        "products/<uuid:product_id>/revisions/<int:revision>/file/",
        views.product_revision_file,
        name="product_revision_file",
    ),
    path("products/<uuid:product_id>/files/<slug:file_kind>/", views.product_file, name="product_file"),
]
