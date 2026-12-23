from calendar import monthrange
from datetime import timedelta

from django.db.models import Max, OuterRef, Q, Subquery
from django.utils import timezone

from imports.models import SalesImportBatch, StagedSalesRow
from imports.services.website_sales import website_orders_by_reference, website_reference_keys
from sales.models import SalesOrder


IMPORT_SOURCES = (
    SalesImportBatch.Source.SHOPEE,
    SalesImportBatch.Source.TIKTOK,
    SalesImportBatch.Source.WEBSITE,
)
SOURCE_ORDER = {source: index for index, source in enumerate(IMPORT_SOURCES)}


def summarize_import_requirements(requirements, as_of_date=None):
    """Show one export range per source, covering both new and unfinished orders."""
    yesterday = (as_of_date or timezone.localdate()) - timedelta(days=1)
    summaries = {}
    for item in requirements:
        source = item["source"]
        summary = summaries.setdefault(
            source,
            {
                "source": source,
                "period_start": item["period_start"],
                "period_end": yesterday,
            },
        )
        summary["period_start"] = min(summary["period_start"], item["period_start"])
        summary["period_end"] = max(summary["period_end"], item["period_end"])
    return sorted(summaries.values(), key=lambda item: SOURCE_ORDER.get(item["source"], 99))


def _pending_website_orders(as_of_date):
    # Unpaid orders are previewed but are not posted to Sales.
    committed = StagedSalesRow.objects.filter(
        batch__source=SalesImportBatch.Source.WEBSITE,
        batch__status=SalesImportBatch.Status.COMMITTED,
    )
    latest = committed.filter(order_number=OuterRef("order_number")).order_by(
        "-batch__committed_at", "-batch_id", "row_number",
    )
    unpaid = list(
        committed.filter(proposed_action=StagedSalesRow.ProposedAction.UNPAID)
        .filter(pk=Subquery(latest.values("pk")[:1]), order_datetime__date__lte=as_of_date)
        .values_list("order_number", "order_datetime", "source_status", "selected_source_data")
    )
    references_by_order = {
        order_number: website_reference_keys([order_number, *data.get("website_references", [])])
        for order_number, _, _, data in unpaid
    }
    known_references = website_orders_by_reference(set().union(*references_by_order.values()))
    for order_number, order_datetime, status, _ in unpaid:
        if not references_by_order[order_number].intersection(known_references):
            yield timezone.localtime(order_datetime).date(), status


def import_requirements(as_of_date=None):
    as_of_date = as_of_date or timezone.localdate()
    yesterday = as_of_date - timedelta(days=1)
    requirements = {}
    import_state = {}
    for source in IMPORT_SOURCES:
        history = SalesImportBatch.objects.filter(
            source=source, status=SalesImportBatch.Status.COMMITTED,
        ).aggregate(last_import=Max("committed_at"), last_order=Max("data_end"))
        last_cutoff = timezone.localtime(history["last_order"]).date() if history["last_order"] else None
        import_state[source] = {
            "last_successful_import": history["last_import"],
            "last_cutoff": last_cutoff,
        }
        if last_cutoff is None or last_cutoff < yesterday:
            start = last_cutoff + timedelta(days=1) if last_cutoff else yesterday.replace(day=1)
            requirements[(source, start.year, start.month)] = {
                "source": source,
                "period_start": start,
                "period_end": yesterday,
                "reasons": ["Transaksi baru sampai kemarin"],
                "nonfinal_count": 0,
                "nonfinal_statuses": set(),
                **import_state[source],
            }

    def add_nonfinal(source, order_date, status):
        month_end = order_date.replace(day=monthrange(order_date.year, order_date.month)[1])
        review_end = min(month_end, as_of_date if order_date == as_of_date else yesterday)
        key = (source, order_date.year, order_date.month)
        item = requirements.setdefault(
            key,
            {
                "source": source,
                "period_start": order_date,
                "period_end": review_end,
                "reasons": [],
                "nonfinal_count": 0,
                "nonfinal_statuses": set(),
                **import_state[source],
            },
        )
        if "Status pesanan belum final" not in item["reasons"]:
            item["reasons"].append("Status pesanan belum final")
        item["period_start"] = min(item["period_start"], order_date)
        item["period_end"] = max(item["period_end"], review_end)
        item["nonfinal_count"] += 1
        if status:
            item["nonfinal_statuses"].add(status)

    nonfinal = SalesOrder.objects.filter(
        Q(source__in=(SalesOrder.Source.SHOPEE, SalesOrder.Source.TIKTOK))
        | Q(
            source=SalesOrder.Source.OTHER,
            source_label__iexact=SalesImportBatch.Source.WEBSITE,
            import_origin=SalesOrder.ImportOrigin.OPERATIONAL,
        ),
        is_final=False,
        order_date__lte=as_of_date,
    ).values_list("source", "order_date", "current_status")
    for source, order_date, status in nonfinal:
        add_nonfinal(SalesImportBatch.Source.WEBSITE if source == SalesOrder.Source.OTHER else source, order_date, status)

    for order_date, status in _pending_website_orders(as_of_date):
        add_nonfinal(SalesImportBatch.Source.WEBSITE, order_date, status)

    result = sorted(requirements.values(), key=lambda item: (SOURCE_ORDER[item["source"]], item["period_start"]))
    for item in result:
        item["nonfinal_statuses"] = ", ".join(sorted(item["nonfinal_statuses"])) or "—"
        item["reason"] = " + ".join(item["reasons"])
    return result
