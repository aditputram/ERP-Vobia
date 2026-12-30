from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from accounts.access import can_access_tab, module_level
from audit.services import record_audit

from ..models import PPICRequirement


def can_delete_requirement(actor):
    return actor.is_authenticated and actor.is_active and (
        actor.is_superuser or (
            module_level(actor, "operation") == "approve"
            and can_access_tab(actor, "operation", "ppic_requirement")
        )
    )


def deletion_blocker(row):
    # Any linked PO line also covers partial, legacy and cancelled receipts.
    if row.po_lines.exists():
        return "Ada riwayat PO"
    if row.production_plan_lines.exists():
        return "Ada Production Plan"
    if row.incoming_plan_id:
        return "Terhubung ke Planning Builder"
    return ""


def _identity(row, actor):
    return [
        str(actor.pk), str(row.pk), str(row.sku_id), row.sku.sku, row.need_month.isoformat(),
        str(row.approved_qty), row.revision, row.updated_at.isoformat(),
    ]


def deletion_confirmation(row, actor):
    return signing.dumps(_identity(row, actor), salt="ppic.delete_requirement")


@transaction.atomic
def delete_requirement(requirement_id, actor, confirmation):
    if not can_delete_requirement(actor):
        raise PermissionDenied
    row = (
        PPICRequirement.objects.select_for_update().select_related("sku")
        .filter(pk=requirement_id).first()
    )
    if row is None:
        raise ValidationError("Requirement sudah tidak tersedia.")
    try:
        expected = signing.loads(confirmation, salt="ppic.delete_requirement", max_age=900)
    except signing.BadSignature:
        raise ValidationError("Konfirmasi tidak valid atau kedaluwarsa. Periksa ulang requirement.")
    if expected != _identity(row, actor):
        raise ValidationError("Requirement berubah. Periksa ulang sebelum menghapus.")
    blocker = deletion_blocker(row)
    if blocker:
        raise ValidationError(f"Requirement terkunci. {blocker}.")

    history = row.revisions.select_for_update().order_by("revision")
    record_audit(
        actor=actor, action="ppic_requirement_deleted", entity_type="purchasing.ppicrequirement",
        entity_id=row.pk, reason="Hapus requirement tanpa sumber aktif dan tanpa alokasi.",
        before_values={
            "sku": row.sku.sku, "sku_id": str(row.sku_id), "need_month": row.need_month.isoformat(),
            "approved_qty": str(row.approved_qty), "revision": row.revision, "incoming_plan_id": None,
            "created_by_id": str(row.created_by_id), "created_at": row.created_at.isoformat(),
            "updated_at": row.updated_at.isoformat(),
            "revisions": [
                {
                    "id": str(item.pk), "revision": item.revision, "previous_qty": str(item.previous_qty),
                    "approved_qty": str(item.approved_qty), "reason": item.reason,
                    "changed_at": item.changed_at.isoformat(), "changed_by_id": str(item.changed_by_id),
                }
                for item in history
            ],
        },
        after_values={"deleted": True},
    )
    history.delete()
    row.delete()
    return row.sku.sku
