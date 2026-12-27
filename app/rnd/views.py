from datetime import timedelta
from io import BytesIO
from mimetypes import guess_type
from re import findall
from uuid import UUID, uuid4

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Case, Count, Exists, IntegerField, OuterRef, Prefetch, Q, Value, When
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_POST
from django.views.decorators.clickjacking import xframe_options_sameorigin

from accounts.access import can_access_tab
from audit.models import AuditEvent
from audit.services import record_audit
from config.image_files import card_image

from .forms import (
    CollectionForm,
    DesignAssetForm,
    DesignAssetCommentForm,
    DevelopmentProductForm,
    DevelopmentProductMaterialFormSet,
    DevelopmentStageDateForm,
    DevelopmentStageMaterialForm,
    MarketingRecommendationForm,
    OfficialDecisionForm,
    PrototypeSampleReportForm,
)
from .documents import build_combined_document
from .models import (
    Collection,
    DesignAsset,
    DesignAssetComment,
    DevelopmentProduct,
    DevelopmentProductDocumentRevision,
    DevelopmentProductStageAttachment,
    DevelopmentProductStageDate,
    MarketingRecommendation,
    PrototypeSampleReport,
    RndNotification,
)
from .prototype_reports import build_prototype_sample_pdf
from .services import (
    approve_collection_commercially,
    approve_product_document,
    can_approve_module,
    can_edit_module,
    can_supervise_module,
    delete_collection,
    delete_rejected_product,
    duplicate_product,
    handover_to_marketing,
    publish_marketing_preview,
    reject_product_document,
    request_product_document_revision,
    start_collection_development,
    submit_product_document,
    sync_collection_status,
    transition_product_development,
)


def _validation_message(exc):
    return "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)


def _can_edit_rnd(user):
    return can_edit_module(user, "rnd")


@login_required
def notification_open(request, notification_id):
    notification = get_object_or_404(
        RndNotification,
        id=notification_id,
        recipient=request.user,
    )
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save(update_fields=("read_at", "updated_at"))
    target_url = notification.target_url
    if not target_url.startswith("/") or target_url.startswith("//"):
        target_url = reverse("rnd:dashboard")
    return redirect(target_url)


@login_required
@require_POST
def notifications_mark_all_read(request):
    RndNotification.objects.filter(recipient=request.user, read_at__isnull=True).update(
        read_at=timezone.now()
    )
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return HttpResponse(status=204)
    return redirect("rnd:dashboard")


DESIGN_RETENTION = timedelta(days=180)


def _private_file_cache(request):
    return "private, max-age=28800, immutable" if request.GET.get("v") else "private, no-store"


def _delete_design_asset(design, *, actor, action):
    image_storage = design.image.storage
    image_name = design.image.name
    record_audit(
        actor=actor,
        action=action,
        entity_type="rnd.design_asset",
        entity_id=design.id,
        before_values={
            "original_name": design.original_name,
            "uploaded_by_id": str(design.uploaded_by_id) if design.uploaded_by_id else None,
            "created_at": design.created_at.isoformat(),
        },
    )
    design.delete()
    transaction.on_commit(
        lambda storage=image_storage, name=image_name: storage.delete(name),
        robust=True,
    )


def _set_design_category(design, category, *, actor):
    if design.category == category:
        return
    previous_category = design.category
    design.category = category
    design.save(update_fields=("category", "updated_at"))
    record_audit(
        actor=actor,
        action="rnd_design_category_set",
        entity_type="rnd.design_asset",
        entity_id=design.id,
        before_values={"category": previous_category},
        after_values={"category": design.category},
    )


def _purge_expired_designs():
    cutoff = timezone.now() - DESIGN_RETENTION
    for design in DesignAsset.objects.select_for_update().filter(created_at__lt=cutoff):
        _delete_design_asset(design, actor=None, action="rnd_design_expired")


def _product_search_filter(query):
    return Q(name__icontains=query) | Q(working_code__icontains=query)


def _search_collections(collections, query):
    if not query:
        return collections
    matching_products = DevelopmentProduct.objects.filter(collection_id=OuterRef("pk")).filter(
        _product_search_filter(query)
    )
    return collections.annotate(matches_product=Exists(matching_products)).filter(
        Q(name__icontains=query) | Q(code__icontains=query) | Q(matches_product=True)
    )


@login_required
def dashboard(request):
    request.session["active_module"] = "rnd"
    collections = Collection.objects.prefetch_related(
        Prefetch(
            "products",
            queryset=DevelopmentProduct.objects.exclude(product_cover="").only(
                "id", "collection_id", "name", "product_cover", "updated_at"
            ),
            to_attr="cover_products",
        )
    ).annotate(
        product_count=Count("products"),
        final_count=Count(
            "products",
            filter=Q(products__development_stage=DevelopmentProduct.DevelopmentStage.FINAL),
        ),
    )
    collection_count = collections.count()
    developing_collections = collections.filter(status__in=(
        Collection.Status.DEVELOPMENT, Collection.Status.FINAL_DEVELOPMENT,
    ))
    development_count = developing_collections.count()
    marketing_review_count = collections.filter(status=Collection.Status.MARKETING_REVIEW).count()
    tabs = {
        "all": ("All Collection", collections),
        "drafting": (
            "Drafting Collection",
            collections.filter(status__in=(Collection.Status.DRAFT, Collection.Status.READY_FOR_DEVELOPMENT)),
        ),
        "development": ("Collection on Development", developing_collections),
        "active": ("Active Collection", collections.filter(status=Collection.Status.COMMERCIAL_APPROVED)),
    }
    active_tab = request.GET.get("tab", "all")
    if active_tab not in tabs:
        active_tab = "all"

    search_query = request.GET.get("q", "").strip()
    collections = sorted(
        _search_collections(tabs[active_tab][1], search_query),
        key=lambda collection: tuple(map(int, findall(r"\d+", collection.code))) or (0,),
        reverse=True,
    )
    return render(
        request,
        "rnd/dashboard.html",
        {
            "collections": collections,
            "collection_tabs": [(key, label) for key, (label, _) in tabs.items()],
            "active_tab": active_tab,
            "search_query": search_query,
            "collection_count": collection_count,
            "development_count": development_count,
            "marketing_review_count": marketing_review_count,
        },
    )


@login_required
@transaction.atomic
def designing(request):
    request.session["active_module"] = "rnd"
    _purge_expired_designs()
    active_tab = "recommendation" if request.GET.get("tab") == "recommendation" else "design"
    can_edit_designs = _can_edit_rnd(request.user)
    form = DesignAssetForm(request.POST or None, request.FILES or None)
    if request.method == "POST":
        if not can_edit_designs:
            return HttpResponseForbidden("Upload Design memerlukan akses Edit atau Approve R&D.")
        if form.is_valid():
            design = form.save(commit=False)
            design.original_name = form.cleaned_data["image"].name[:255]
            design.uploaded_by = request.user
            design.save()
            record_audit(
                actor=request.user,
                action="rnd_design_uploaded",
                entity_type="rnd.design_asset",
                entity_id=design.id,
                after_values={"original_name": design.original_name, "category": design.category},
            )
            messages.success(request, "Foto Design berhasil di-upload.")
            return redirect("rnd:designing")

    designs = DesignAsset.objects.all()
    category = request.GET.get("category", "")
    if category == "uncategorized":
        designs = designs.filter(category="")
    elif category in DesignAsset.Category.values:
        designs = designs.filter(category=category)
    else:
        category = ""
    if active_tab == "recommendation":
        designs = designs.filter(recommended_at__isnull=False).order_by("-recommended_at")
    return render(
        request,
        "rnd/designing.html",
        {
            "form": form,
            "can_edit_designs": can_edit_designs,
            "can_bulk_categorize": can_edit_designs and category == "uncategorized",
            "active_tab": active_tab,
            "category_choices": DesignAsset.Category.choices,
            "selected_category": category,
            "designs": designs,
        },
    )


@login_required
@require_POST
@transaction.atomic
def design_set_category(request, design_id):
    if not _can_edit_rnd(request.user):
        return HttpResponseForbidden("Perubahan kategori memerlukan akses Edit R&D.")
    category = request.POST.get("category")
    if category not in DesignAsset.Category.values:
        return JsonResponse({"error": "Pilih kategori yang tersedia."}, status=400)

    design = get_object_or_404(DesignAsset.objects.select_for_update(), id=design_id)
    _set_design_category(design, category, actor=request.user)

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse({
            "category": design.category,
            "label": design.get_category_display(),
        })
    return redirect("rnd:designing")


@login_required
@require_POST
@transaction.atomic
def design_bulk_set_category(request):
    if not _can_edit_rnd(request.user):
        return HttpResponseForbidden("Perubahan kategori memerlukan akses Edit R&D.")

    tab = "recommendation" if request.POST.get("tab") == "recommendation" else "design"
    gallery_url = f'{reverse("rnd:designing")}?tab={tab}&category=uncategorized'
    category = request.POST.get("category")
    if category not in DesignAsset.Category.values:
        messages.warning(request, "Pilih kategori yang tersedia.")
        return redirect(gallery_url)

    try:
        design_ids = {UUID(value) for value in request.POST.getlist("design_ids")}
    except ValueError:
        messages.warning(request, "Pilihan desain tidak valid.")
        return redirect(gallery_url)
    if not design_ids:
        messages.warning(request, "Centang desain yang ingin diberi kategori.")
        return redirect(gallery_url)

    eligible = DesignAsset.objects.select_for_update().filter(
        pk__in=design_ids, category="", created_at__gte=timezone.now() - DESIGN_RETENTION,
    )
    if tab == "recommendation":
        eligible = eligible.filter(recommended_at__isnull=False)
    designs = list(eligible.order_by("pk"))
    for design in designs:
        _set_design_category(design, category, actor=request.user)

    if designs:
        messages.success(request, f"Kategori {DesignAsset.Category(category).label} disimpan untuk {len(designs)} desain.")
    skipped = len(design_ids) - len(designs)
    if skipped:
        messages.warning(request, f"{skipped} desain dilewati karena sudah berkategori atau tidak tersedia di tab ini.")
    return redirect(gallery_url)


@login_required
def design_detail(request, design_id):
    request.session["active_module"] = "rnd"
    design = get_object_or_404(
        DesignAsset.objects.select_related("uploaded_by", "recommended_by").prefetch_related(
            Prefetch("comments", queryset=DesignAssetComment.objects.select_related("author"))
        ),
        id=design_id,
    )
    comment_form = DesignAssetCommentForm(request.POST or None)
    if request.method == "POST" and comment_form.is_valid():
        comment = comment_form.save(commit=False)
        comment.design = design
        comment.author = request.user
        comment.save()
        record_audit(
            actor=request.user,
            action="rnd_design_commented",
            entity_type="rnd.design_asset_comment",
            entity_id=comment.id,
            after_values={"design_id": str(design.id), "body": comment.body},
        )
        messages.success(request, "Komentar berhasil ditambahkan.")
        return redirect(f'{reverse("rnd:design_detail", args=[design.id])}#design-comments')
    previous_design = (
        DesignAsset.objects.filter(
            Q(created_at__gt=design.created_at)
            | Q(created_at=design.created_at, id__gt=design.id)
        )
        .order_by("created_at", "id")
        .first()
    )
    next_design = (
        DesignAsset.objects.filter(
            Q(created_at__lt=design.created_at)
            | Q(created_at=design.created_at, id__lt=design.id)
        )
        .order_by("-created_at", "-id")
        .first()
    )
    return render(
        request,
        "rnd/design_detail.html",
        {
            "design": design,
            "previous_design": previous_design,
            "next_design": next_design,
            "expires_at": design.created_at + DESIGN_RETENTION,
            "can_recommend": can_approve_module(request.user, "rnd"),
            "comment_form": comment_form,
        },
    )


@login_required
def design_file(request, design_id):
    design = get_object_or_404(DesignAsset, id=design_id)
    if request.GET.get("size") == "card":
        file_handle, served_name = card_image(
            design.image,
            namespace="rnd-design",
            object_id=design.id,
        )
    else:
        file_handle, served_name = design.image.open("rb"), design.image.name
    response = FileResponse(
        file_handle,
        as_attachment=False,
        filename=served_name.rsplit("/", 1)[-1],
        content_type=guess_type(served_name)[0] or "application/octet-stream",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = _private_file_cache(request)
    return response


@login_required
@require_POST
@transaction.atomic
def design_recommend(request, design_id):
    if not can_approve_module(request.user, "rnd"):
        return HttpResponseForbidden("Rekomendasi Design memerlukan akses Approve R&D.")
    design = get_object_or_404(DesignAsset.objects.select_for_update(), id=design_id)
    if not design.recommended_at:
        design.recommended_at = timezone.now()
        design.recommended_by = request.user
        design.save(update_fields=("recommended_at", "recommended_by", "updated_at"))
        record_audit(
            actor=request.user,
            action="rnd_design_recommended",
            entity_type="rnd.design_asset",
            entity_id=design.id,
            after_values={"recommended_at": design.recommended_at.isoformat()},
        )
    messages.success(request, "Design direkomendasikan untuk Collection baru.")
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return HttpResponse(status=204)
    return redirect("rnd:design_detail", design_id=design.id)


@login_required
@require_POST
@transaction.atomic
def design_unrecommend(request, design_id):
    if not can_approve_module(request.user, "rnd"):
        return HttpResponseForbidden("Pembatalan rekomendasi memerlukan akses Approve R&D.")
    design = get_object_or_404(DesignAsset.objects.select_for_update(), id=design_id)
    if design.recommended_at:
        design.recommended_at = None
        design.recommended_by = None
        design.save(update_fields=("recommended_at", "recommended_by", "updated_at"))
        record_audit(
            actor=request.user,
            action="rnd_design_recommendation_cancelled",
            entity_type="rnd.design_asset",
            entity_id=design.id,
        )
    messages.success(request, "Rekomendasi Design dibatalkan.")
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return HttpResponse(status=204)
    return redirect("rnd:design_detail", design_id=design.id)


@login_required
@require_POST
@transaction.atomic
def design_delete(request, design_id):
    if not can_approve_module(request.user, "rnd"):
        return HttpResponseForbidden("Hapus Design memerlukan akses Approve R&D.")
    design = get_object_or_404(DesignAsset.objects.select_for_update(), id=design_id)
    original_name = design.original_name
    _delete_design_asset(design, actor=request.user, action="rnd_design_deleted")
    messages.success(request, f"Design {original_name} berhasil dihapus.")
    return redirect("rnd:designing")


@login_required
@transaction.atomic
def collection_create(request):
    form = CollectionForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        collection = form.save(commit=False)
        collection.created_by = request.user
        collection.save()
        record_audit(
            actor=request.user,
            action="rnd_collection_created",
            entity_type="rnd.collection",
            entity_id=collection.id,
            after_values={"code": collection.code, "name": collection.name, "status": collection.status},
        )
        messages.success(request, "Collection R&D berhasil dibuat.")
        return redirect("rnd:collection_detail", collection_id=collection.id)
    return render(request, "rnd/collection_form.html", {"form": form})


@login_required
@transaction.atomic
def collection_edit(request, collection_id):
    if not can_edit_module(request.user, "rnd"):
        return HttpResponseForbidden("Edit Collection memerlukan akses Edit, Supervisor, atau Approve R&D.")
    collection = get_object_or_404(Collection.objects.select_for_update(), id=collection_id)
    if collection.handed_over_at or collection.commercial_approved_at:
        return HttpResponseForbidden("Collection sudah dikunci setelah handover ke Marketing.")
    before_values = {
        "code": collection.code,
        "name": collection.name,
        "objective": collection.objective,
    }
    form = CollectionForm(request.POST or None, instance=collection)
    if request.method == "POST" and form.is_valid():
        collection = form.save()
        record_audit(
            actor=request.user,
            action="rnd_collection_updated",
            entity_type="rnd.collection",
            entity_id=collection.id,
            before_values=before_values,
            after_values={
                "code": collection.code,
                "name": collection.name,
                "objective": collection.objective,
            },
        )
        messages.success(request, "Collection berhasil diperbarui.")
        return redirect("rnd:collection_detail", collection_id=collection.id)
    return render(
        request,
        "rnd/collection_form.html",
        {"form": form, "collection": collection},
    )


@login_required
@transaction.atomic
def collection_detail(request, collection_id):
    request.session["active_module"] = "rnd"
    collection = get_object_or_404(
        Collection.objects.select_related("handed_over_by", "marketing_previewed_by"),
        id=collection_id,
    )
    editable = not (collection.handed_over_at or collection.commercial_approved_at)
    product = DevelopmentProduct(collection=collection)
    product_form = DevelopmentProductForm(request.POST or None, request.FILES or None, instance=product)
    material_formset = DevelopmentProductMaterialFormSet(
        request.POST or None,
        instance=product,
        prefix="materials",
    )
    if request.method == "POST":
        if not editable:
            return HttpResponseForbidden(
                "Product baru tidak dapat ditambahkan setelah handover ke Marketing."
            )
        if product_form.is_valid() and material_formset.is_valid():
            product = product_form.save(commit=False)
            product.collection = collection
            product.working_code = f"RND-{str(uuid4()).upper()}"
            product.save()
            material_formset.instance = product
            material_formset.save()
            sync_collection_status(collection=collection, actor=request.user)
            record_audit(
                actor=request.user,
                action="rnd_product_created",
                entity_type="rnd.development_product",
                entity_id=product.id,
                after_values={"collection_id": str(collection.id), "product_name": product.name},
            )
            messages.success(request, "Product berhasil ditambahkan ke Collection.")
            return redirect("rnd:collection_detail", collection_id=collection.id)
    products = (
        collection.products.select_related("rnd_approved_by")
        .annotate(
            material_count=Count("materials"),
            approval_order=Case(
                When(
                    document_status=DevelopmentProduct.DocumentStatus.APPROVED,
                    then=Value(0),
                ),
                default=Value(1),
                output_field=IntegerField(),
            ),
        )
        .order_by("approval_order", "created_at")
    )
    product_count = products.count()
    approved_document_count = products.filter(
        document_status=DevelopmentProduct.DocumentStatus.APPROVED
    ).count()
    all_documents_approved = product_count > 0 and approved_document_count == product_count
    search_query = request.GET.get("q", "").strip()
    return render(
        request,
        "rnd/collection_detail.html",
        {
            "collection": collection,
            "products": products.filter(_product_search_filter(search_query)) if search_query else products,
            "product_count": product_count,
            "search_query": search_query,
            "product_form": product_form,
            "material_formset": material_formset,
            "editable": editable,
            "approved_document_count": approved_document_count,
            "all_documents_approved": all_documents_approved,
            "can_start_development": _can_edit_rnd(request.user),
            "can_edit_collection": can_edit_module(request.user, "rnd")
            and not collection.handed_over_at
            and not collection.commercial_approved_at,
            "can_delete": can_supervise_module(request.user, "rnd")
            and not collection.handed_over_at
            and not collection.commercial_approved_at,
            "can_delete_products": can_supervise_module(request.user, "rnd")
            and not collection.handed_over_at
            and not collection.commercial_approved_at,
            "all_final": product_count > 0
            and not products.exclude(
                development_stage=DevelopmentProduct.DevelopmentStage.FINAL
            ).exists(),
            "can_handover": can_approve_module(request.user, "rnd"),
            "can_publish_marketing_preview": can_approve_module(request.user, "rnd"),
        },
    )


@login_required
def development_list(request):
    request.session["active_module"] = "rnd"
    collections = (
        Collection.objects.filter(development_started_at__isnull=False)
        .select_related("development_started_by")
        .annotate(
            product_count=Count("products"),
            final_count=Count(
                "products",
                filter=Q(products__development_stage=DevelopmentProduct.DevelopmentStage.FINAL),
            ),
        )
    )
    search_query = request.GET.get("q", "").strip()
    return render(
        request,
        "rnd/development_list.html",
        {
            "collections": _search_collections(collections, search_query),
            "search_query": search_query,
        },
    )


@login_required
def development_detail(request, collection_id):
    request.session["active_module"] = "rnd"
    collection = get_object_or_404(
        Collection.objects.filter(development_started_at__isnull=False).select_related(
            "development_started_by"
        ),
        id=collection_id,
    )
    products = collection.products.select_related("rnd_approved_by").annotate(
        purchased_material_count=Count(
            "stage_dates__purchased_materials",
            filter=Q(stage_dates__stage_key="material_purchase"),
            distinct=True,
        )
    )
    material_count = sum(
        bool(product.purchased_material_count or product.material_provided_by_vendor)
        for product in products
    )
    sampling_count = sum(
        product.development_stage == DevelopmentProduct.DevelopmentStage.SAMPLING
        for product in products
    )
    prototype_count = sum(
        product.development_stage
        in {
            DevelopmentProduct.DevelopmentStage.PROTOTYPE,
            DevelopmentProduct.DevelopmentStage.RESAMPLING,
        }
        for product in products
    )
    final_count = sum(
        product.development_stage == DevelopmentProduct.DevelopmentStage.FINAL
        for product in products
    )
    search_query = request.GET.get("q", "").strip()
    return render(
        request,
        "rnd/development_detail.html",
        {
            "collection": collection,
            "products": products.filter(_product_search_filter(search_query)) if search_query else products,
            "product_count": len(products),
            "search_query": search_query,
            "material_count": material_count,
            "sampling_count": sampling_count,
            "prototype_count": prototype_count,
            "final_count": final_count,
            "can_progress": can_edit_module(request.user, "rnd"),
            "can_decide": can_approve_module(request.user, "rnd"),
        },
    )


def _development_timeline(product):
    stage = product.development_stage
    prototype_revisions = {
        item.stage_key: item.document_revision
        for item in product.stage_dates.all()
        if item.stage_key.startswith("prototype_") and item.document_revision is not None
    }
    timeline = [
        {
            "key": "material_purchase",
            "label": "Material Development" if product.material_provided_by_vendor else "Pembelian Material",
            "state": (
                "active"
                if stage == DevelopmentProduct.DevelopmentStage.MATERIAL_PURCHASE
                else "pending"
                if stage == DevelopmentProduct.DevelopmentStage.NOT_STARTED
                else "done"
            ),
            "detail": (
                "Sedang berjalan"
                if stage == DevelopmentProduct.DevelopmentStage.MATERIAL_PURCHASE
                else "Menunggu Development dimulai"
                if stage == DevelopmentProduct.DevelopmentStage.NOT_STARTED
                else "Material disediakan vendor"
                if product.material_provided_by_vendor
                else "Selesai"
            ),
        },
        {
            "key": "sampling",
            "label": "Sampling",
            "state": (
                "active"
                if stage == DevelopmentProduct.DevelopmentStage.SAMPLING
                else "pending"
                if stage
                in {
                    DevelopmentProduct.DevelopmentStage.NOT_STARTED,
                    DevelopmentProduct.DevelopmentStage.MATERIAL_PURCHASE,
                }
                else "done"
            ),
            "detail": (
                "Sedang berjalan"
                if stage == DevelopmentProduct.DevelopmentStage.SAMPLING
                else "Menunggu pembelian material selesai"
                if stage
                in {
                    DevelopmentProduct.DevelopmentStage.NOT_STARTED,
                    DevelopmentProduct.DevelopmentStage.MATERIAL_PURCHASE,
                }
                else "Selesai"
            ),
        },
    ]
    if not product.prototype_number:
        timeline.append(
            {
                "key": "prototype_1",
                "label": "Prototype 1",
                "state": "pending",
                "detail": "Menunggu Sampling selesai",
            }
        )
    else:
        for number in range(1, product.prototype_number + 1):
            is_active = (
                stage == DevelopmentProduct.DevelopmentStage.PROTOTYPE
                and number == product.prototype_number
            )
            timeline.append(
                {
                    "key": f"prototype_{number}",
                    "label": f"Prototype {number}",
                    "state": "active" if is_active else "done",
                    "detail": "Menunggu keputusan Approve R&D" if is_active else "Selesai",
                    "document_revision_label": (
                        f'{prototype_revisions[f"prototype_{number}"]:03d}'
                        if f"prototype_{number}" in prototype_revisions
                        else ""
                    ),
                    "is_current_prototype": is_active,
                    "report_number": number,
                }
            )
            if number < product.prototype_number:
                timeline.extend(
                    (
                        {
                            "key": f"revision_{number}",
                            "label": f"Revisi Prototype {number}",
                            "state": "done",
                            "detail": "Diputuskan perlu revisi",
                        },
                        {
                            "key": f"resampling_{number}",
                            "label": f"Resampling {number}",
                            "state": "done",
                            "detail": "Selesai",
                        },
                    )
                )
        if stage == DevelopmentProduct.DevelopmentStage.RESAMPLING:
            number = product.prototype_number
            timeline.extend(
                (
                    {
                        "key": f"revision_{number}",
                        "label": f"Revisi Prototype {number}",
                        "state": "done",
                        "detail": "Diputuskan perlu revisi",
                    },
                    {
                        "key": f"resampling_{number}",
                        "label": f"Resampling {number}",
                        "state": "active",
                        "detail": f"Sedang diproses menuju Prototype {number + 1}",
                    },
                    {
                        "key": f"prototype_{number + 1}",
                        "label": f"Prototype {number + 1}",
                        "state": "pending",
                        "detail": "Menunggu Resampling selesai",
                    },
                )
            )
    timeline.append(
        {
            "key": "final_development",
            "label": "Final Development",
            "state": "active" if stage == DevelopmentProduct.DevelopmentStage.FINAL else "pending",
            "detail": "Product sudah disetujui" if stage == DevelopmentProduct.DevelopmentStage.FINAL else "Menunggu Prototype disetujui",
        }
    )
    return timeline


@login_required
@transaction.atomic
def development_product_detail(request, product_id):
    request.session["active_module"] = "rnd"
    products = DevelopmentProduct.objects.select_related("collection").prefetch_related(
        "stage_dates__attachments", "stage_dates__purchased_materials"
    ).filter(collection__development_started_at__isnull=False)
    adding_material = request.method == "POST" and request.POST.get("action") == "add_material"
    copy_final = request.method == "POST" and request.POST.get("action") == "copy_final_development"
    if request.method == "POST":
        products = products.select_for_update(of=("self",))
    product = get_object_or_404(products, id=product_id)
    can_progress = _can_edit_rnd(request.user)
    can_use_vendor_material = (
        can_progress
        and product.collection.status == Collection.Status.DEVELOPMENT
        and product.development_stage == DevelopmentProduct.DevelopmentStage.MATERIAL_PURCHASE
        and product.document_status == DevelopmentProduct.DocumentStatus.APPROVED
    )
    timeline = _development_timeline(product)
    if request.method == "POST":
        if product.development_stage == DevelopmentProduct.DevelopmentStage.NOT_STARTED:
            return HttpResponseForbidden("Dokumen Product wajib Approved sebelum proses Development diisi.")
        if not can_progress:
            return HttpResponseForbidden("Tanggal Development memerlukan akses Edit atau Approve R&D.")
        if copy_final:
            source = product.stage_dates.filter(stage_key=f"prototype_{product.prototype_number}").first() if product.prototype_number else None
            final = product.stage_dates.filter(stage_key="final_development").first()
            if not source:
                messages.error(request, "Prototype terakhir belum tersedia.")
            elif final and (final.target_date or final.actual_date or final.notes or final.document_revision is not None or final.attachments.exists() or final.purchased_materials.exists()):
                messages.error(request, "Final Development sudah berisi data dan tidak ditimpa.")
            else:
                final, _ = DevelopmentProductStageDate.objects.update_or_create(
                    product=product, stage_key="final_development", defaults={
                        "target_date": source.target_date, "actual_date": source.actual_date,
                        "notes": source.notes, "updated_by": request.user,
                    },
                )
                for attachment in source.attachments.all():
                    with attachment.image.open("rb") as image:
                        copied = DevelopmentProductStageAttachment(stage=final, original_name=attachment.original_name, uploaded_by=request.user)
                        copied.image.save(attachment.original_name, ContentFile(image.read()), save=True)
                record_audit(actor=request.user, action="rnd_final_development_copied", entity_type="rnd.development_product_stage_date", entity_id=final.id, after_values={"product_id": str(product.id), "source_stage": source.stage_key})
                messages.success(request, "Detail Prototype terakhir disalin ke Final Development.")
            return redirect(f'{reverse("rnd:development_product_detail", args=[product.id])}#development-timeline')
        stage_key = request.POST.get("stage_key", "")
        if stage_key not in {step["key"] for step in timeline}:
            messages.error(request, "Tahap Development tidak valid.")
        else:
            if adding_material:
                if stage_key != "material_purchase":
                    messages.error(request, "Material hanya dapat ditambahkan pada tahap Pembelian Material.")
                elif product.material_provided_by_vendor:
                    messages.error(request, "Material untuk produk ini sudah tercatat disediakan vendor.")
                else:
                    form = DevelopmentStageMaterialForm(request.POST)
                    if form.is_valid():
                        stage_date, _ = DevelopmentProductStageDate.objects.get_or_create(
                            product=product,
                            stage_key=stage_key,
                            defaults={"updated_by": request.user},
                        )
                        material = form.save(commit=False)
                        material.stage = stage_date
                        material.save()
                        record_audit(
                            actor=request.user,
                            action="rnd_product_development_material_added",
                            entity_type="rnd.development_product_stage_material",
                            entity_id=material.id,
                            after_values={
                                "product_id": str(product.id),
                                "material": material.material,
                                "purchase_price": str(material.purchase_price),
                            },
                        )
                        messages.success(request, "Material pembelian berhasil ditambahkan.")
                    else:
                        messages.error(request, "Nama material atau harga beli tidak valid.")
            else:
                form = DevelopmentStageDateForm(request.POST, request.FILES)
                if form.is_valid():
                    previous = product.stage_dates.filter(stage_key=stage_key).first()
                    stage_date, _ = DevelopmentProductStageDate.objects.update_or_create(
                        product=product,
                        stage_key=stage_key,
                        defaults={
                            "target_date": form.cleaned_data["target_date"],
                            "actual_date": form.cleaned_data["actual_date"],
                            "notes": form.cleaned_data["notes"],
                            "updated_by": request.user,
                        },
                    )
                    image = form.cleaned_data.get("image")
                    if image:
                        DevelopmentProductStageAttachment.objects.create(
                            stage=stage_date,
                            image=image,
                            original_name=request.FILES["image"].name[:255],
                            uploaded_by=request.user,
                        )
                    record_audit(
                        actor=request.user,
                        action="rnd_product_development_stage_updated",
                        entity_type="rnd.development_product_stage_date",
                        entity_id=stage_date.id,
                        before_values={
                            "target_date": previous.target_date.isoformat() if previous and previous.target_date else None,
                            "actual_date": previous.actual_date.isoformat() if previous and previous.actual_date else None,
                            "notes": previous.notes if previous else "",
                        },
                        after_values={
                            "product_id": str(product.id),
                            "stage_key": stage_key,
                            "target_date": stage_date.target_date.isoformat() if stage_date.target_date else None,
                            "actual_date": stage_date.actual_date.isoformat() if stage_date.actual_date else None,
                            "notes": stage_date.notes,
                            "attachment_added": bool(image),
                        },
                    )
                    messages.success(request, "Detail tahap Development berhasil disimpan.")
                else:
                    messages.error(request, "Tanggal, notes, atau gambar tidak valid.")
        return redirect(
            f'{reverse("rnd:development_product_detail", args=[product.id])}#development-timeline'
        )

    dates_by_stage = {item.stage_key: item for item in product.stage_dates.all()}
    for step in timeline:
        stage_date = dates_by_stage.get(step["key"])
        step["target_date"] = stage_date.target_date if stage_date else None
        step["actual_date"] = stage_date.actual_date if stage_date else None
        step["notes"] = stage_date.notes if stage_date else ""
        step["attachments"] = list(stage_date.attachments.all()) if stage_date else []
        step["purchased_materials"] = list(stage_date.purchased_materials.all()) if stage_date else []
    return render(
        request,
        "rnd/development_product_detail.html",
        {
            "product": product,
            "timeline": timeline,
            "can_edit_details": can_progress
            and product.development_stage != DevelopmentProduct.DevelopmentStage.NOT_STARTED,
            "can_progress": can_progress,
            "can_use_vendor_material": can_use_vendor_material,
            "can_decide": can_approve_module(request.user, "rnd"),
            "can_request_mdr_revision": (
                request.user.is_superuser
                and product.document_status == DevelopmentProduct.DocumentStatus.APPROVED
                and product.development_stage == DevelopmentProduct.DevelopmentStage.PROTOTYPE
            ),
        },
    )


@login_required
def prototype_sample_report(request, product_id, prototype_number):
    products = DevelopmentProduct.objects.select_related("collection").filter(
        collection__development_started_at__isnull=False,
        prototype_number__gte=prototype_number,
    )
    if prototype_number < 1:
        raise Http404
    product = get_object_or_404(products, pk=product_id)
    stage_key = f"prototype_{prototype_number}"
    stage = product.stage_dates.filter(stage_key=stage_key).select_related("sample_report").first()
    existing_report = getattr(stage, "sample_report", None)
    has_report = existing_report is not None
    report = existing_report or PrototypeSampleReport()
    can_edit = _can_edit_rnd(request.user)
    checker = request.user.get_full_name() or request.user.get_username()
    form = PrototypeSampleReportForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        instance=report,
        initial={"checked_by": checker} if not has_report and can_edit else None,
    )
    if request.method == "POST":
        if not can_edit:
            return HttpResponseForbidden("Sample Report memerlukan akses Edit R&D.")
        if form.is_valid():
            saved_files = []
            try:
                with transaction.atomic():
                    product = get_object_or_404(products.select_for_update(), pk=product_id)
                    stage, _ = DevelopmentProductStageDate.objects.get_or_create(
                        product=product, stage_key=stage_key, defaults={"updated_by": request.user},
                    )
                    draft = form.save(commit=False)
                    values = {field: getattr(draft, field) for field in form.Meta.fields}
                    saved_report, _ = PrototypeSampleReport.objects.update_or_create(
                        stage=stage, defaults={**values, "checks": draft.checks},
                    )
                    for original_name, image in form.cleaned_data["photos"]:
                        attachment = DevelopmentProductStageAttachment(
                            stage=stage, original_name=original_name[:255], uploaded_by=request.user,
                        )
                        attachment.image.save(image.name, image, save=False)
                        saved_files.append((attachment.image.storage, attachment.image.name))
                        attachment.save()
                    record_audit(
                        actor=request.user,
                        action="rnd_prototype_sample_report_saved",
                        entity_type="rnd.prototype_sample_report",
                        entity_id=saved_report.id,
                        after_values={
                            "product_id": str(product.id),
                            "prototype_number": prototype_number,
                            "photos_added": len(saved_files),
                        },
                    )
            except Exception:
                for storage, name in saved_files:
                    storage.delete(name)
                raise
            messages.success(request, "Prototype Sample Report berhasil disimpan.")
            return redirect("rnd:prototype_sample_report", product.id, prototype_number)
    elif not can_edit:
        for field in form.fields.values():
            field.disabled = True

    events = AuditEvent.objects.filter(
        entity_type="rnd.development_product",
        entity_id=str(product.id),
        after_values__prototype_number=prototype_number,
    )
    decision_event = events.filter(action__in=(
        "rnd_product_development_prototype_final", "rnd_product_development_prototype_resampling",
    )).select_related("actor").first()
    approved_by = ""
    official_decision = ""
    if decision_event:
        official_decision = (
            PrototypeSampleReport.Decision.FINAL.label
            if decision_event.action == "rnd_product_development_prototype_final"
            else PrototypeSampleReport.Decision.RESAMPLE.label
        )
        if decision_event.actor:
            approved_by = decision_event.actor.get_full_name() or decision_event.actor.get_username()
    revision = stage.document_revision if stage else None
    if revision is None:
        revision = events.filter(action__in=(
            "rnd_product_development_sampling_completed", "rnd_product_development_resampling_completed",
        )).values_list("after_values__document_revision", flat=True).first()
    revision_label = str(revision).zfill(3) if revision is not None else ""
    attachments = list(stage.attachments.all()) if stage else []
    if request.method == "GET" and request.GET.get("download") == "pdf":
        if not has_report:
            raise Http404("Simpan Prototype Sample Report sebelum mengunduh PDF.")
        content = build_prototype_sample_pdf(
            product=product, report=report, prototype_number=prototype_number,
            revision_label=revision_label, approved_by=approved_by,
            official_decision=official_decision, attachments=attachments,
        )
        filename = f"prototype-sample-report-{slugify(product.name)[:70] or 'product'}-{prototype_number}.pdf"
        response = FileResponse(content, as_attachment=True, filename=filename, content_type="application/pdf")
        response["Cache-Control"] = "private, no-store"
        return response
    return render(request, "rnd/prototype_sample_report.html", {
        "product": product,
        "prototype_number": prototype_number,
        "revision_label": revision_label,
        "approved_by": approved_by,
        "official_decision": official_decision,
        "attachments": attachments,
        "form": form,
        "can_edit": can_edit,
        "has_report": has_report,
    })


@login_required
def development_stage_attachment_file(request, attachment_id):
    if not can_access_tab(request.user, "rnd", "development"):
        raise Http404
    attachment = get_object_or_404(
        DevelopmentProductStageAttachment.objects.select_related("stage__product__collection"),
        id=attachment_id,
        stage__product__collection__development_started_at__isnull=False,
    )
    response = FileResponse(
        attachment.image.open("rb"),
        as_attachment=False,
        filename=attachment.image.name.rsplit("/", 1)[-1],
        content_type="image/webp",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = _private_file_cache(request)
    return response


@login_required
@require_POST
@transaction.atomic
def development_stage_attachment_delete(request, attachment_id):
    if not can_edit_module(request.user, "rnd"):
        return HttpResponseForbidden("Lampiran Development memerlukan akses Edit atau Approve R&D.")
    attachment = get_object_or_404(
        DevelopmentProductStageAttachment.objects.select_related("stage__product__collection"),
        id=attachment_id,
        stage__product__collection__development_started_at__isnull=False,
    )
    product = attachment.stage.product
    image_name = attachment.image.name
    storage = attachment.image.storage
    record_audit(
        actor=request.user,
        action="rnd_product_development_attachment_deleted",
        entity_type="rnd.development_product_stage_attachment",
        entity_id=attachment.id,
        before_values={
            "product_id": str(product.id),
            "stage_key": attachment.stage.stage_key,
            "original_name": attachment.original_name,
        },
    )
    attachment.delete()
    transaction.on_commit(lambda: storage.delete(image_name))
    messages.success(request, "Foto Development berhasil dihapus. Silakan attach ulang jika diperlukan.")
    return redirect(
        f'{reverse("rnd:development_product_detail", args=[product.id])}#development-timeline'
    )


@login_required
@require_POST
def collection_start_development(request, collection_id):
    collection = get_object_or_404(Collection, id=collection_id)
    try:
        start_collection_development(collection=collection, actor=request.user)
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
        return redirect("rnd:collection_detail", collection_id=collection.id)
    except PermissionDenied:
        return HttpResponseForbidden("Lanjut Development memerlukan akses Edit atau Approve R&D.")
    messages.success(request, "Collection berhasil masuk ke tab Development.")
    return redirect("rnd:development_detail", collection_id=collection.id)


@login_required
@require_POST
def product_development_transition(request, product_id):
    product = get_object_or_404(DevelopmentProduct.objects.select_related("collection"), id=product_id)
    try:
        transition_product_development(
            product=product,
            actor=request.user,
            action=request.POST.get("action", ""),
        )
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
    except PermissionDenied:
        return HttpResponseForbidden("Aksi ini tidak tersedia untuk permission akun Anda.")
    else:
        messages.success(request, "Tahap Development Product berhasil diperbarui.")
    if request.POST.get("next") == "product":
        return redirect("rnd:development_product_detail", product_id=product.id)
    return redirect("rnd:development_detail", collection_id=product.collection_id)


@login_required
@transaction.atomic
def product_detail(request, product_id):
    request.session["active_module"] = "rnd"
    product = get_object_or_404(DevelopmentProduct.objects.select_related("collection"), id=product_id)
    development_revision_editable = (
        product.collection.development_started_at
        and product.collection.status == Collection.Status.DEVELOPMENT
        and product.development_stage
        in {
            DevelopmentProduct.DevelopmentStage.NOT_STARTED,
            DevelopmentProduct.DevelopmentStage.PROTOTYPE,
            DevelopmentProduct.DevelopmentStage.RESAMPLING,
        }
    )
    editable = (
        (not product.collection.development_started_at or development_revision_editable)
        and not product.collection.handed_over_at
        and not product.collection.commercial_approved_at
        and product.document_status
        in {
            DevelopmentProduct.DocumentStatus.DRAFT,
            DevelopmentProduct.DocumentStatus.REJECTED,
            DevelopmentProduct.DocumentStatus.REVISION_REQUESTED,
        }
    )
    revision_requested = product.document_status == DevelopmentProduct.DocumentStatus.REVISION_REQUESTED
    revision_request = (
        product.document_revisions.filter(revision=product.document_revision).first()
        if revision_requested
        else None
    )
    form = DevelopmentProductForm(request.POST or None, request.FILES or None, instance=product)
    material_formset = DevelopmentProductMaterialFormSet(
        request.POST or None,
        instance=product,
        prefix="materials",
    )
    if request.method == "POST":
        if not editable:
            return HttpResponseForbidden("Product sudah dikunci setelah handover ke Marketing.")
        if product.status == DevelopmentProduct.Status.FINAL_APPROVED and not can_approve_module(request.user, "rnd"):
            return HttpResponseForbidden("Product Final R&D hanya dapat diubah oleh approver.")
        form_is_valid = form.is_valid()
        if revision_requested and form_is_valid:
            if not revision_request or not revision_request.revision_target:
                form.add_error(None, "Target revisi belum dipilih oleh approver.")
                form_is_valid = False
            else:
                target = revision_request.revision_target
                if target in {
                    DevelopmentProductDocumentRevision.RevisionTarget.MOCKUP,
                    DevelopmentProductDocumentRevision.RevisionTarget.BOTH,
                } and "mockup" not in request.FILES:
                    form.add_error("mockup", "Upload Mockup baru sesuai permintaan revisi.")
                    form_is_valid = False
                if target in {
                    DevelopmentProductDocumentRevision.RevisionTarget.TECHNICAL_DRAWING,
                    DevelopmentProductDocumentRevision.RevisionTarget.BOTH,
                } and "technical_drawing" not in request.FILES:
                    form.add_error(
                        "technical_drawing",
                        "Upload Technical Drawing baru sesuai permintaan revisi.",
                    )
                    form_is_valid = False
        if form_is_valid and material_formset.is_valid():
            updated = form.save(commit=False)
            updated.rnd_approved_at = None
            updated.rnd_approved_by = None
            if revision_requested:
                updated.document_revision += 1
                updated.document_status = DevelopmentProduct.DocumentStatus.DRAFT
                updated.status = DevelopmentProduct.Status.REVISION
                updated.submitted_document = ""
                updated.approved_document = ""
                updated.submitted_at = None
                updated.submitted_by = None
            updated.save()
            material_formset.save()
            sync_collection_status(collection=updated.collection, actor=request.user)
            record_audit(
                actor=request.user,
                action="rnd_product_updated",
                entity_type="rnd.development_product",
                entity_id=updated.id,
                after_values={
                    "status": updated.status,
                    "product_name": updated.name,
                    "revision": f"{updated.document_revision:03d}",
                },
            )
            if revision_requested:
                messages.success(
                    request,
                    f"Draft revisi {updated.document_revision:03d} berhasil dibuat.",
                )
            else:
                messages.success(request, "Product R&D berhasil diperbarui.")
            return redirect("rnd:product_detail", product_id=updated.id)

    revision_records = list(
        product.document_revisions.select_related(
            "submitted_by",
            "approved_by",
            "revision_requested_by",
        )
    )
    revisions_by_number = {item.revision: item for item in revision_records}
    revision_numbers = sorted({product.document_revision, *revisions_by_number.keys()})
    try:
        requested_revision = int(request.GET.get("revision", product.document_revision))
    except (TypeError, ValueError):
        requested_revision = product.document_revision
    selected_revision = (
        requested_revision if requested_revision in revision_numbers else product.document_revision
    )
    selected_revision_record = revisions_by_number.get(selected_revision)
    live_preview = (
        selected_revision == product.document_revision
        and product.document_status
        in {
            DevelopmentProduct.DocumentStatus.DRAFT,
            DevelopmentProduct.DocumentStatus.REJECTED,
        }
        and product.mockup
        and product.technical_drawing
    )
    if live_preview:
        viewer_url = reverse("rnd:product_file", args=(product.id, "combined-preview"))
        viewer_version = product.updated_at
    elif selected_revision_record:
        viewer_url = reverse(
            "rnd:product_revision_file",
            args=(product.id, selected_revision),
        )
        viewer_version = selected_revision_record.updated_at
    elif selected_revision == product.document_revision and product.mockup and product.technical_drawing:
        viewer_url = reverse("rnd:product_file", args=(product.id, "combined-preview"))
        viewer_version = product.updated_at
    else:
        viewer_url = ""
        viewer_version = None
    if viewer_url and viewer_version:
        viewer_url = f"{viewer_url}?v={int(viewer_version.timestamp() * 1_000_000)}"
    return render(
        request,
        "rnd/product_detail.html",
        {
            "product": product,
            "form": form,
            "material_formset": material_formset,
            "editable": editable,
            "show_edit": request.method == "POST" or request.GET.get("edit") == "1",
            "can_approve": can_approve_module(request.user, "rnd"),
            "can_officially_approve": request.user.is_superuser,
            "can_request_mdr_revision": (
                request.user.is_superuser
                and product.document_status == DevelopmentProduct.DocumentStatus.APPROVED
                and product.development_stage == DevelopmentProduct.DevelopmentStage.PROTOTYPE
            ),
            "can_delete_product": (
                can_supervise_module(request.user, "rnd")
                and not product.collection.handed_over_at
                and not product.collection.commercial_approved_at
            )
            or (
                product.document_status == DevelopmentProduct.DocumentStatus.REJECTED
                and can_edit_module(request.user, "rnd")
                and not product.collection.development_started_at
            ),
            "can_duplicate_product": (
                can_edit_module(request.user, "rnd")
                and not product.collection.development_started_at
                and not product.collection.handed_over_at
                and not product.collection.commercial_approved_at
            ),
            "revision_requested": revision_requested,
            "revision_request": revision_request,
            "revision_options": [
                {
                    "number": number,
                    "label": f"{number:03d}",
                    "selected": number == selected_revision,
                }
                for number in revision_numbers
            ],
            "selected_revision": selected_revision,
            "selected_revision_record": selected_revision_record,
            "selected_is_current": selected_revision == product.document_revision,
            "viewer_url": viewer_url,
        },
    )


@login_required
@xframe_options_sameorigin
def product_file(request, product_id, file_kind):
    product = get_object_or_404(DevelopmentProduct.objects.select_related("collection"), id=product_id)
    if request.path.startswith("/marketing/"):
        is_handed_over = product.collection.status in {
            Collection.Status.MARKETING_REVIEW,
            Collection.Status.COMMERCIAL_APPROVED,
        }
        is_previewed = (
            product.collection.marketing_previewed_at
            and product.document_status == DevelopmentProduct.DocumentStatus.APPROVED
        )
        if not is_handed_over and not is_previewed:
            raise Http404
        if not is_handed_over and file_kind != "product-cover":
            raise Http404
    if file_kind == "combined-preview":
        try:
            document = build_combined_document(product=product)
        except ValidationError as exc:
            raise Http404 from exc
        response = FileResponse(
            BytesIO(document),
            as_attachment=False,
            filename=f"{slugify(product.collection.code)}-{slugify(product.name)}-preview.pdf",
            content_type="application/pdf",
        )
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = _private_file_cache(request)
        return response
    field = {
        "product-cover": product.product_cover,
        "mockup": product.mockup,
        "technical-drawing": product.technical_drawing,
        "submitted-document": product.submitted_document,
        "approved-document": product.approved_document,
    }.get(file_kind)
    if not field:
        raise Http404
    if file_kind == "product-cover" and request.GET.get("size") == "card":
        file_handle, served_name = card_image(
            field,
            namespace="rnd-product-cover",
            object_id=product.id,
        )
    else:
        file_handle, served_name = field.open("rb"), field.name
    response = FileResponse(
        file_handle,
        as_attachment=False,
        filename=served_name.rsplit("/", 1)[-1],
        content_type=guess_type(served_name)[0] or "application/octet-stream",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = _private_file_cache(request)
    return response


@login_required
@xframe_options_sameorigin
def product_revision_file(request, product_id, revision):
    document_revision = get_object_or_404(
        DevelopmentProductDocumentRevision.objects.select_related("product", "product__collection"),
        product_id=product_id,
        revision=revision,
    )
    field = document_revision.approved_document or document_revision.submitted_document
    if not field:
        raise Http404
    response = FileResponse(
        field.open("rb"),
        as_attachment=False,
        filename=field.name.rsplit("/", 1)[-1],
        content_type="application/pdf",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = _private_file_cache(request)
    return response


@login_required
@require_POST
def product_submit_approval(request, product_id):
    product = get_object_or_404(DevelopmentProduct, id=product_id)
    try:
        submit_product_document(product=product, actor=request.user)
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
    else:
        messages.success(
            request,
            "Mockup, Technical Drawing, dan Bill of Material berhasil digabung menjadi MDR dan diajukan.",
        )
    return redirect("rnd:product_detail", product_id=product.id)


@login_required
@require_POST
def product_approve(request, product_id):
    product = get_object_or_404(DevelopmentProduct, id=product_id)
    try:
        approve_product_document(product=product, actor=request.user)
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
    except PermissionDenied:
        return HttpResponseForbidden("Approval dokumen R&D hanya dapat dilakukan Super Admin.")
    else:
        messages.success(request, "Dokumen Product sudah di-approve dan memenuhi gate Development.")
    return redirect("rnd:product_detail", product_id=product.id)


@login_required
@require_POST
def product_reject(request, product_id):
    product = get_object_or_404(DevelopmentProduct, id=product_id)
    try:
        reject_product_document(product=product, actor=request.user)
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
    except PermissionDenied:
        return HttpResponseForbidden("Reject dokumen R&D hanya dapat dilakukan Super Admin.")
    else:
        messages.success(
            request,
            f"Dokumen Product ditolak. Rev {product.document_revision:03d} tetap dan Product dapat diedit atau dihapus.",
        )
    return redirect("rnd:product_detail", product_id=product.id)


@login_required
@require_POST
def product_delete(request, product_id):
    product = get_object_or_404(DevelopmentProduct, id=product_id)
    collection_id = product.collection_id
    product_name = product.name
    try:
        delete_rejected_product(product=product, actor=request.user)
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
        return redirect("rnd:product_detail", product_id=product.id)
    except PermissionDenied:
        return HttpResponseForbidden("Delete Product memerlukan akses Edit, Supervisor, atau Approve R&D.")
    messages.success(request, f"Product {product_name} berhasil dihapus dari Collection.")
    return redirect("rnd:collection_detail", collection_id=collection_id)


@login_required
@require_POST
def product_duplicate(request, product_id):
    product = get_object_or_404(DevelopmentProduct, id=product_id)
    try:
        duplicate = duplicate_product(product=product, actor=request.user)
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
        return redirect("rnd:product_detail", product_id=product.id)
    except PermissionDenied:
        return HttpResponseForbidden("Duplicate Product memerlukan akses Edit atau Approve R&D.")
    messages.success(
        request,
        f"Product {product.name} berhasil diduplikat. Ganti nama, Product Cover, dan Mockup sesuai warna baru.",
    )
    return redirect(f'{reverse("rnd:product_detail", args=[duplicate.id])}?edit=1#edit-product')


@login_required
@require_POST
def product_request_revision(request, product_id):
    product = get_object_or_404(DevelopmentProduct, id=product_id)
    try:
        request_product_document_revision(
            product=product,
            actor=request.user,
            note=request.POST.get("revision_note"),
            target=request.POST.get("revision_target"),
        )
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
    except PermissionDenied:
        return HttpResponseForbidden("Revisi dokumen R&D hanya dapat diminta oleh Super Admin.")
    else:
        messages.success(
            request,
            f"Revisi {product.document_revision:03d} diminta. Upload file sesuai target revisi.",
        )
    return redirect("rnd:product_detail", product_id=product.id)


@login_required
@require_POST
def collection_handover(request, collection_id):
    collection = get_object_or_404(Collection, id=collection_id)
    try:
        handover_to_marketing(collection=collection, actor=request.user)
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
    except PermissionDenied:
        return HttpResponseForbidden("Handover Collection memerlukan akses Approve R&D.")
    else:
        messages.success(request, "Collection berhasil di-handover ke Marketing Upcoming Collection.")
    return redirect("rnd:collection_detail", collection_id=collection.id)


@login_required
@require_POST
def collection_marketing_preview(request, collection_id):
    collection = get_object_or_404(Collection, id=collection_id)
    try:
        publish_marketing_preview(collection=collection, actor=request.user)
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
    except PermissionDenied:
        return HttpResponseForbidden("Tampilkan ke Marketing memerlukan akses Approve R&D.")
    else:
        messages.success(request, "Collection tersedia sebagai R&D Preview di Upcoming Collection Marketing.")
    return redirect("rnd:collection_detail", collection_id=collection.id)


@login_required
@require_POST
def collection_delete(request, collection_id):
    collection = get_object_or_404(Collection, id=collection_id)
    collection_name = collection.name
    try:
        delete_collection(collection=collection, actor=request.user)
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
        return redirect("rnd:collection_detail", collection_id=collection.id)
    except PermissionDenied:
        return HttpResponseForbidden("Delete Collection memerlukan akses Supervisor atau Approve R&D.")
    messages.success(request, f"Collection {collection_name} beserta seluruh Product berhasil dihapus.")
    return redirect("rnd:dashboard")


@login_required
def upcoming_collection_list(request):
    request.session["active_module"] = "marketing"
    collections = list(
        Collection.objects.filter(
            Q(marketing_previewed_at__isnull=False)
            | Q(status__in=(Collection.Status.MARKETING_REVIEW, Collection.Status.COMMERCIAL_APPROVED))
        ).prefetch_related(
            Prefetch(
                "products",
                queryset=DevelopmentProduct.objects.filter(
                    document_status=DevelopmentProduct.DocumentStatus.APPROVED
                ).exclude(product_cover="").only(
                    "id", "collection_id", "name", "product_cover", "updated_at"
                ),
                to_attr="cover_products",
            )
        ).annotate(
            product_count=Count(
                "products",
                filter=Q(products__document_status=DevelopmentProduct.DocumentStatus.APPROVED),
            )
        )
    )
    for collection in collections:
        collection.is_preview = collection.status not in {
            Collection.Status.MARKETING_REVIEW,
            Collection.Status.COMMERCIAL_APPROVED,
        }
    return render(request, "rnd/upcoming_list.html", {"collections": collections})


@login_required
def upcoming_collection_detail(request, collection_id):
    request.session["active_module"] = "marketing"
    collection = get_object_or_404(
        Collection.objects.filter(
            Q(marketing_previewed_at__isnull=False)
            | Q(status__in=(Collection.Status.MARKETING_REVIEW, Collection.Status.COMMERCIAL_APPROVED))
        ).select_related(
            "handed_over_by", "marketing_previewed_by", "commercial_approved_by"
        ),
        id=collection_id,
    )
    is_preview = collection.status not in {
        Collection.Status.MARKETING_REVIEW,
        Collection.Status.COMMERCIAL_APPROVED,
    }
    products = collection.products.select_related("marketing_recommendation").filter(
        document_status=DevelopmentProduct.DocumentStatus.APPROVED
    )
    rows = []
    for product in products:
        try:
            recommendation = product.marketing_recommendation
        except MarketingRecommendation.DoesNotExist:
            recommendation = None
        rows.append({"product": product, "recommendation": recommendation})
    return render(
        request,
        "rnd/upcoming_detail.html",
        {"collection": collection, "rows": rows, "is_preview": is_preview},
    )


@login_required
@transaction.atomic
def upcoming_collection_recommend(request, product_id):
    request.session["active_module"] = "marketing"
    product = get_object_or_404(DevelopmentProduct.objects.select_related("collection"), id=product_id)
    if product.collection.status != Collection.Status.MARKETING_REVIEW:
        return HttpResponseForbidden("Rekomendasi sudah dikunci setelah Commercial Approval.")
    try:
        recommendation = product.marketing_recommendation
    except MarketingRecommendation.DoesNotExist:
        recommendation = MarketingRecommendation(product=product)
    form = MarketingRecommendationForm(request.POST or None, instance=recommendation)
    if request.method == "POST" and form.is_valid():
        recommendation = form.save(commit=False)
        recommendation.product = product
        recommendation.recommended_by = request.user
        recommendation.recommended_at = timezone.now()
        recommendation.official_decision = ""
        recommendation.official_quantity = None
        recommendation.official_note = ""
        recommendation.approved_by = None
        recommendation.approved_at = None
        recommendation.save()
        record_audit(
            actor=request.user,
            action="rnd_marketing_recommendation_saved",
            entity_type="rnd.marketing_recommendation",
            entity_id=recommendation.id,
            after_values={
                "product_id": str(product.id),
                "recommendation": recommendation.recommendation,
                "recommended_quantity": recommendation.recommended_quantity,
            },
        )
        messages.success(request, "Rekomendasi Marketing berhasil disimpan.")
        return redirect("dashboard:upcoming_collection_detail", collection_id=product.collection_id)
    return render(request, "rnd/recommendation_form.html", {"product": product, "form": form})


@login_required
@transaction.atomic
def upcoming_collection_official_approve(request, product_id):
    if not request.user.is_superuser:
        return HttpResponseForbidden("Official Decision hanya dapat dilakukan Super Admin.")
    request.session["active_module"] = "marketing"
    product = get_object_or_404(DevelopmentProduct.objects.select_related("collection"), id=product_id)
    if product.collection.status != Collection.Status.MARKETING_REVIEW:
        return HttpResponseForbidden("Official Decision sudah dikunci.")
    recommendation = get_object_or_404(MarketingRecommendation, product=product)
    form = OfficialDecisionForm(request.POST or None, instance=recommendation)
    if request.method == "POST" and form.is_valid():
        recommendation = form.save(commit=False)
        recommendation.approved_by = request.user
        recommendation.approved_at = timezone.now()
        recommendation.save()
        record_audit(
            actor=request.user,
            action="rnd_product_official_decision_saved",
            entity_type="rnd.marketing_recommendation",
            entity_id=recommendation.id,
            after_values={
                "official_decision": recommendation.official_decision,
                "official_quantity": recommendation.official_quantity,
            },
        )
        messages.success(request, "Official Decision Product berhasil disimpan.")
        return redirect("dashboard:upcoming_collection_detail", collection_id=product.collection_id)
    return render(request, "rnd/official_form.html", {"product": product, "recommendation": recommendation, "form": form})


@login_required
@require_POST
def upcoming_collection_commercial_approve(request, collection_id):
    collection = get_object_or_404(Collection, id=collection_id)
    try:
        approve_collection_commercially(collection=collection, actor=request.user)
    except ValidationError as exc:
        messages.error(request, _validation_message(exc))
    except PermissionDenied:
        return HttpResponseForbidden("Commercial Approval hanya dapat dilakukan Super Admin.")
    else:
        messages.success(request, "Collection sudah mendapat Official Commercial Approval.")
    return redirect("dashboard:upcoming_collection_detail", collection_id=collection.id)
