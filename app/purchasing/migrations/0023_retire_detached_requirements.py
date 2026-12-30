"""One approved batch only. No inference from product or month alone."""
from datetime import date
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

from django.db import migrations, transaction


# Pin the deleted scenario and the complete reviewed id/SKU/quantity set
# without publishing operational identifiers in the repository.
SOURCE = "66d40cc84ce90074128dba037d4e1d4746a8bddd5a53e34553cf8e570653cbbe"
BATCH = "95101160d4158d2978c8d6e3424b6b25d16108864141e8baec96a3b6f64a878f"
NEED_MONTH = date(2026, 10, 1)
REMOVED = "detached_requirements_retired"
RESTORED = "detached_requirements_restored"
ENTITY = "purchasing.ppicrequirement"


def digest(value):
    return sha256(value.encode()).hexdigest()


def snapshot(rows):
    def encode(value):
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, (UUID, Decimal)):
            return str(value)
        return value

    return [
        {f.attname: encode(getattr(row, f.attname)) for f in row._meta.concrete_fields}
        for row in rows
    ]


def retire(apps, schema_editor):
    db = schema_editor.connection.alias
    events = apps.get_model("audit", "AuditEvent").objects.using(db)
    sources = events.filter(
        action="projection_scenario_revision_deleted",
        entity_type="merchandising.projectionscenario",
    )
    matches = [pk for pk, key in sources.values_list("id", "entity_id") if digest(key) == SOURCE]
    if len(matches) != 1:
        return
    event = sources.get(pk=matches[0])
    data = event.before_values
    links = data.get("ppic_links")
    if (not links or data.get("po_lines") != [] or event.after_values.get("deleted") is not True
            or data.get("status") != "REVISION_DRAFT"
            or apps.get_model("merchandising", "ProjectionScenario").objects.using(db)
            .filter(pk=event.entity_id).exists()):
        return
    # Saving an edited revision resets final_approved_incoming. Verify
    # the last approved amounts captured when that revision was opened.
    opened = events.filter(
        entity_type=event.entity_type, entity_id=event.entity_id,
        action="projection_scenario_revision_opened", occurred_at__lt=event.occurred_at,
    ).order_by("-occurred_at").first()
    if not opened:
        return
    original = {item["id"]: item for item in opened.before_values["incoming_plans"]}
    plans = {item["id"]: item for item in data["incoming"]}
    sales = {item["id"]: item for item in data["sales"]}
    reqs = apps.get_model("purchasing", "PPICRequirement").objects.using(db)
    versions = apps.get_model("purchasing", "PPICRequirementRevision").objects.using(db)
    with transaction.atomic(using=db):
        selected = reqs.filter(pk__in=list(links))
        rows = list(selected.select_related("sku").order_by("pk").select_for_update())
        if len(rows) != len(links):
            return
        lines = []
        for row in rows:
            plan = plans.get(links[str(row.pk)], {})
            prior = original.get(plan.get("id"), {})
            sale = sales.get(plan.get("projection_id"), {})
            if (row.need_month != NEED_MONTH or row.incoming_plan_id or row.updated_at > event.occurred_at
                    or sale.get("sku_id") != str(row.sku_id)
                    or sale.get("month") != row.need_month.isoformat()
                    or prior.get("sku") != row.sku.sku or prior.get("month") != sale["month"]
                    or prior.get("final_approved_incoming") in (None, "None")
                    or Decimal(prior["final_approved_incoming"]) != row.approved_qty
                    or (plan.get("approved") is not None and Decimal(plan["approved"]) != row.approved_qty)
                    or row.approved_qty != int(row.approved_qty)):
                return
            lines.append(f"{row.pk}|{row.sku.sku}|{int(row.approved_qty)}")
        if digest("\n".join(sorted(lines))) != BATCH:
            return
        # Any PO (including cancelled and partly received) or production
        # allocation blocks the entire batch. Receipts are keyed by PO line.
        for model in ("PurchaseOrderLine", "PPICProductionPlanLine"):
            if apps.get_model("purchasing", model).objects.using(db).filter(
                requirement_id__in=list(links)
            ).exists():
                return
        history = versions.filter(requirement_id__in=list(links))
        revisions = list(history.select_for_update().order_by("pk"))
        if any(item.changed_at > event.occurred_at for item in revisions):
            return
        events.create(
            action=REMOVED, entity_type=ENTITY, entity_id=BATCH,
            reason="Retire unallocated requirements from the deleted planning revision.",
            before_values={"source": str(event.pk), "rows": snapshot(rows), "history": snapshot(revisions)},
            after_values={"removed": len(rows)},
        )
        history.delete()
        count, _ = selected.delete()
        if count != len(rows):
            raise RuntimeError("Unexpected requirement deletion count")


def restore(apps, schema_editor):
    db = schema_editor.connection.alias
    events = apps.get_model("audit", "AuditEvent").objects.using(db)
    with transaction.atomic(using=db):
        last = events.filter(entity_type=ENTITY, entity_id=BATCH, action__in=[REMOVED, RESTORED]).first()
        if not last or last.action != REMOVED:
            return
        for model, key in (("PPICRequirement", "rows"), ("PPICRequirementRevision", "history")):
            cls = apps.get_model("purchasing", model)
            for values in last.before_values[key]:
                # Preserve original timestamps. Uniqueness conflicts abort the rollback.
                row = cls(**values)
                row.save_base(raw=True, using=db, force_insert=True)
        events.create(
            action=RESTORED, entity_type=ENTITY, entity_id=BATCH,
            reason="Revert detached requirement cleanup.", after_values={"archive": str(last.pk)},
        )


class Migration(migrations.Migration):
    atomic = True
    dependencies = [
        ("audit", "0001_initial"),
        ("merchandising", "0010_cleanup_remaining_planning_uat"),
        ("purchasing", "0022_backfill_fpp_ppo"),
    ]
    operations = [migrations.RunPython(retire, restore)]
