from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_POST

from .models import HistoricalInboundBatch
from .services.historical import approve, may_import, review, stage


@login_required
@require_http_methods(["GET", "POST"])
def historical(request, batch_id=None):
    batch = get_object_or_404(HistoricalInboundBatch, pk=batch_id) if batch_id else None
    if request.method == "POST":
        try:
            if "workbook" not in request.FILES or request.POST.get("scale") not in {"1", "1000"}:
                raise ValidationError("Pilih XLSX dan satuan COGS.")
            batch = stage(request.FILES["workbook"], int(request.POST["scale"]), request.user)
            return redirect("inventory:historical_detail", batch_id=batch.pk)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
    rows = review(batch) if batch else []
    ready = [row for row in rows if not row["blocked"] and not row["posted"]]
    return render(request, "inventory/historical.html", {
        "batch": batch, "rows": rows, "batches": HistoricalInboundBatch.objects.select_related("uploaded_by"),
        "can_stage": may_import(request.user), "can_post": may_import(request.user, approve=True),
        "total": sum(r["qty"] for r in rows), "ready": sum(r["qty"] for r in ready if not r["warnings"]),
        "check": sum(r["qty"] for r in ready if r["warnings"]),
        "held": sum(r["qty"] for r in rows if r["blocked"] and not r["posted"]),
        "posted": sum(r["qty"] for r in rows if r["posted"]),
    })


@login_required
@require_POST
def historical_approve(request, batch_id):
    get_object_or_404(HistoricalInboundBatch, pk=batch_id)
    try:
        qty = approve(batch_id, request.POST.getlist("selection"), request.user, request.POST.get("evidence", ""),
                      request.POST.get("confirmed") == "yes", request.POST.get("reviewed") == "yes",
                      distinct=request.POST.get("distinct") == "yes")
        messages.success(request, f"{qty} pcs masuk ke gudang utama. FIFO dan Incoming sudah diperbarui.")
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    return redirect("inventory:historical_detail", batch_id=batch_id)
