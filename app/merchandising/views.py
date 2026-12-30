from calendar import month_abbr, month_name
from datetime import date
from decimal import Decimal
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.db.models.deletion import ProtectedError
from django.db.models.functions import TruncMonth
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from inventory.services.fifo import inventory_balance
from master_data.models import Category, Product, ProductStatus, SKU, Subcategory
from sales.models import SalesOrderLine, SalesPlan

from .forms import IncomingMonthCloseForm, ProjectionBuilderForm, ProjectionScenarioForm
from .models import (
    IncomingCarryover,
    IncomingMonthClose,
    IncomingPlan,
    MerchandisingMonthlySnapshot,
    MerchandisingSnapshotBatch,
    ProjectionScenario,
    SalesProjection,
)
from .services.builder import (
    aggregate_draft_by_parent,
    aggregate_preview_by_parent,
    apply_rule,
    build_draft_matrix,
    drafted_product_ids,
    historical_sales_qty_for_skus,
    next_month,
    preview_rule,
    previous_month,
    refresh_scenario_stock_chain,
    summarize_preview,
    summarize_draft,
)
from .services.calculations import planning_buffer_incoming
from .services.official_projection import (
    official_current_month_values,
    official_planning_state,
    received_return_values,
)
from .services.incoming_actuals import (
    carryover_totals,
    close_incoming_month,
    closed_cost_actuals,
    incoming_comparison,
    official_incoming_actuals,
)
from .services.planning_activity import (
    filter_products_by_planning_activity,
    planning_activity_snapshot,
)
from .services.planning_reporting import current_month_target_sales, future_planning_values
from .services.workflows import (
    approve_incoming_plan,
    approve_sales_projection,
    approve_scenario,
    can_delete_revision,
    create_incoming_plan,
    delete_draft_scenario,
    delete_draft_scenario_items,
    inbound_lines,
    open_scenario_revision,
    po_locked_projection_ids,
    save_scenario_draft,
    update_draft_scenario,
)


SNAPSHOT_SUMMARY_METRICS = (
    ("incoming_cogs", "Incoming COGS", "money"),
    ("incoming_gross", "Incoming Gross", "money"),
    ("beginning_gross", "Beginning Gross", "money"),
    ("sales_gross", "Sales Gross", "money"),
    ("sales_net", "Sales Net", "money"),
    ("sales_cogs", "Sales COGS", "money"),
    ("ending_gross", "Ending Stock Gross", "money"),
    ("ending_cogs", "Ending Stock COGS", "money"),
)

SUMMARY_METRICS = (
    *SNAPSHOT_SUMMARY_METRICS[:4],
    ("sales_discount", "Discount", "money"),
    ("sales_return", "Return", "money"),
    *SNAPSHOT_SUMMARY_METRICS[4:],
)

PROJECTION_METRIC_GROUPS = (
    ("incoming", "Incoming"),
    ("beginning", "Beginning"),
    ("sales", "Sales"),
    ("ending", "Ending"),
    ("stock_ratio", "Stock Ratio"),
    ("mos", "MOS"),
)

PROJECTION_SUBMETRICS = (
    ("qty", "QTY"),
    ("cogs", "COGS"),
    ("gross", "Gross"),
    ("net", "Net"),
)

PROJECTION_DETAIL_COLUMNS = (
    ("status", "Status"),
    ("variant", "Variant"),
    ("category", "Category"),
    ("subcategory", "Sub Category"),
    ("size", "Size"),
    ("cogs", "COGS"),
    ("retail_price", "Retail Price"),
)

DRAFT_METRIC_OPTIONS = (
    ("baseline", "Baseline"),
    ("beginning", "Beginning"),
    ("sales", "Sales Projection"),
    ("ending", "Ending"),
    ("stock_ratio", "Stock Ratio"),
    ("incoming_recommendation", "Incoming Plan"),
)

DRAFT_SUBMETRIC_OPTIONS = PROJECTION_SUBMETRICS

PROJECTION_FIELD_MAP = {
    "incoming": {"qty": "incoming_qty", "cogs": "incoming_cogs", "gross": "incoming_gross"},
    "beginning": {"qty": "beginning_qty", "cogs": "beginning_cogs", "gross": "beginning_gross"},
    "sales": {"qty": "sales_qty", "cogs": "sales_cogs", "gross": "sales_gross", "net": "sales_net"},
    "ending": {"qty": "ending_qty", "cogs": "ending_cogs", "gross": "ending_gross"},
}

PROJECTION_FIELD_META = {
    "incoming_qty": ("Incoming QTY", "number"),
    "incoming_cogs": ("Incoming COGS", "money"),
    "incoming_gross": ("Incoming Gross", "money"),
    "beginning_qty": ("Beginning QTY", "number"),
    "beginning_cogs": ("Beginning COGS", "money"),
    "beginning_gross": ("Beginning Gross", "money"),
    "sales_qty": ("Sales QTY", "number"),
    "sales_cogs": ("Sales COGS", "money"),
    "sales_gross": ("Sales Gross", "money"),
    "sales_net": ("Sales Net", "money"),
    "ending_qty": ("Ending QTY", "number"),
    "ending_cogs": ("Ending COGS", "money"),
    "ending_gross": ("Ending Gross", "money"),
    "ratio": ("Stock Ratio", "ratio"),
    "mos": ("MOS", "ratio"),
}


def _active_batch():
    return MerchandisingSnapshotBatch.objects.filter(is_active=True).first()


def _getlist(request, key):
    return [value for value in request.GET.getlist(key) if value]


def _latest_sales_target_qty(projections):
    """Return Sales targets at their authoritative Parent SKU grain."""
    projections = list(projections)
    product_ids = {row.sku.product_variant.product_id for row in projections}
    months = {row.month for row in projections}
    targets = {}
    rows = SalesPlan.objects.filter(
        product_id__in=product_ids,
        month__in=months,
    ).select_related("product").order_by(
        "month",
        "-updated_at",
        "-created_at",
        "-pk",
    )
    for row in rows:
        parent_sku = row.product.parent_sku or row.product.code
        key = (parent_sku, row.month)
        targets[key] = targets.get(key, Decimal("0")) + Decimal(row.quantity_target)
    return targets


def _active_skus():
    return SKU.objects.filter(
        is_active=True,
        product_variant__is_active=True,
        product_variant__product__is_active=True,
    ).select_related(
        "product_variant__product__status",
        "product_variant__product__category",
        "product_variant__product__subcategory",
    )


def _filtered_skus(request):
    rows = _active_skus()
    selected = {
        "status": _getlist(request, "status"),
        "category": _getlist(request, "category"),
        "product": _getlist(request, "product"),
    }
    if selected["status"]:
        rows = rows.filter(product_variant__product__status__name__in=selected["status"])
    if selected["category"]:
        rows = rows.filter(product_variant__product__category__name__in=selected["category"])
    if selected["product"]:
        rows = rows.filter(product_variant__product__name__in=selected["product"])
    query = request.GET.get("q", "").strip()
    if query:
        rows = rows.filter(
            Q(sku__icontains=query)
            | Q(product_variant__product__name__icontains=query)
            | Q(product_variant__name__icontains=query)
        )
    return rows, selected, query


def _filter_options(batch):
    if not batch:
        return {"statuses": [], "categories": [], "products": []}
    rows = _active_skus()
    return {
        "statuses": sorted(set(rows.values_list("product_variant__product__status__name", flat=True))),
        "categories": sorted(set(rows.values_list("product_variant__product__category__name", flat=True))),
        "products": sorted(set(rows.values_list("product_variant__product__name", flat=True))),
    }


def _cascading_projection_skus(request):
    """Filter Projection rows and keep every downstream option within its parent scope."""
    base_rows = _active_skus()
    status_options = sorted(set(
        base_rows.values_list("product_variant__product__status__name", flat=True)
    ))
    selected_statuses = [
        value for value in _getlist(request, "status") if value in status_options
    ]

    category_rows = base_rows
    if selected_statuses:
        category_rows = category_rows.filter(
            product_variant__product__status__name__in=selected_statuses
        )
    category_options = sorted(set(
        category_rows.values_list("product_variant__product__category__name", flat=True)
    ))
    selected_categories = [
        value for value in _getlist(request, "category") if value in category_options
    ]

    product_rows = category_rows
    if selected_categories:
        product_rows = product_rows.filter(
            product_variant__product__category__name__in=selected_categories
        )
    product_options = sorted(set(
        product_rows.values_list("product_variant__product__name", flat=True)
    ))
    selected_products = [
        value for value in _getlist(request, "product") if value in product_options
    ]

    rows = product_rows
    if selected_products:
        rows = rows.filter(product_variant__product__name__in=selected_products)
    query = request.GET.get("q", "").strip()
    if query:
        rows = rows.filter(
            Q(sku__icontains=query)
            | Q(product_variant__product__name__icontains=query)
            | Q(product_variant__name__icontains=query)
        )
    return (
        rows,
        {
            "status": selected_statuses,
            "category": selected_categories,
            "product": selected_products,
        },
        query,
        {
            "statuses": status_options,
            "categories": category_options,
            "products": product_options,
        },
    )


def _divide(numerator, denominator):
    return numerator / denominator if denominator else None


def _present(values):
    return [value for value in values if value is not None]


def _sum_present(values):
    return sum(_present(values), Decimal("0"))


def _last_present(values):
    present = _present(values)
    return present[-1] if present else None


def _partial_selling_rows(current_values, cutoff_date):
    if not cutoff_date:
        return []
    month_start = cutoff_date.replace(day=1)
    products = {}
    for values in current_values.values():
        product_id = values.get("product_id")
        if not product_id:
            continue
        row = products.setdefault(
            product_id,
            {
                "article": values.get("article") or values.get("product_name") or "—",
                "status": values.get("product_status") or "—",
                "sku_count": 0,
                "partial_sku_count": 0,
                "start_dates": [],
                "selling_days": [],
                "launch_date_missing": False,
                "actual_qty": Decimal("0"),
                "actual_gross": Decimal("0"),
                "projected_gross": Decimal("0"),
                "reasons": set(),
            },
        )
        row["sku_count"] += 1
        row["actual_qty"] += values["actual_sales_qty"]
        row["actual_gross"] += values["actual_sales_gross"]
        row["projected_gross"] += values["sales_gross"]
        start_date = values.get("selling_start_date")
        is_partial = (
            values.get("launch_date_missing")
            or (start_date and start_date > month_start)
            or (not start_date and values["actual_sales_qty"] > 0)
        )
        if is_partial:
            row["partial_sku_count"] += 1
            row["launch_date_missing"] |= values.get("launch_date_missing", False)
            if start_date:
                row["start_dates"].append(start_date)
            row["selling_days"].append(values.get("selling_days", 0))
            row["reasons"].add(values.get("selling_start_reason") or "Periode jual parsial")

    rows = []
    for row in products.values():
        if not row["partial_sku_count"] or row["actual_qty"] <= 0:
            continue
        row["start_date_min"] = min(row["start_dates"]) if row["start_dates"] else None
        row["start_date_max"] = max(row["start_dates"]) if row["start_dates"] else None
        row["selling_days_min"] = min(row["selling_days"]) if row["selling_days"] else 0
        row["selling_days_max"] = max(row["selling_days"]) if row["selling_days"] else 0
        row["reason"] = ", ".join(sorted(row.pop("reasons")))
        row.pop("start_dates")
        row.pop("selling_days")
        row.pop("actual_qty")
        rows.append(row)
    return sorted(rows, key=lambda row: (row["launch_date_missing"], row["article"].casefold()), reverse=True)


def _completed_month_sales_actuals(sku_ids, *, year, current_month, include_unmapped):
    lines = SalesOrderLine.objects.filter(
        is_counted=True,
        order__order_date__year=year,
        order__order_date__month__lt=current_month,
    )
    if not include_unmapped:
        lines = lines.filter(sku_id__in=sku_ids)
    return {
        row["month"].month: row
        for row in lines.annotate(month=TruncMonth("order__order_date"))
        .values("month")
        .annotate(
            sales_gross=Sum("total_gross_sales"),
            sales_net=Sum("total_net_sales"),
            sales_cogs=Sum("total_cogs"),
        )
    }


def _excel_text(value):
    value = str(value or "")
    return f"'{value}" if value.startswith(("=", "+", "-", "@")) else value


def _style_export_sheet(sheet, header_row, *, freeze_panes):
    sheet.sheet_view.showGridLines = False
    header_fill = PatternFill("solid", fgColor="161814")
    for cell in sheet[header_row]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    sheet.freeze_panes = freeze_panes
    sheet.auto_filter.ref = f"A{header_row}:{get_column_letter(sheet.max_column)}{sheet.max_row}"
    for column in sheet.columns:
        values = [len(str(cell.value or "")) for cell in column]
        sheet.column_dimensions[get_column_letter(column[0].column)].width = min(max(values, default=10) + 2, 34)


def _workbook_response(workbook, filename):
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    response = HttpResponse(
        output.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def _export_dashboard(context):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Dashboard"
    sheet.append(("VOBIA MERCHANDISING DASHBOARD",))
    sheet["A1"].font = Font(bold=True, size=16)
    sheet.append(("Source", _excel_text(context["batch"].source_file_name)))
    sheet.append(("SKU sesuai filter", context["filtered_count"]))
    sheet.append(("Incoming current month", context["incoming_mode"].title()))
    sheet.append(("Sales current month", context["sales_mode"].title()))
    sheet.append(("Status Product", _excel_text(", ".join(context["selected"]["status"]) or "All")))
    sheet.append(("Category", _excel_text(", ".join(context["selected"]["category"]) or "All")))
    sheet.append(("Product", _excel_text(", ".join(context["selected"]["product"]) or "All")))
    sheet.append(())
    header_row = sheet.max_row + 1
    sheet.append(("Indicator", *context["months"], "Total"))
    for row in context["table_rows"]:
        sheet.append((row["label"], *row["values"], row["total"]))
        number_format = {
            "money": '"Rp" #,##0',
            "percent": "0.0%",
            "ratio2": "0.00",
        }.get(row["kind"], "#,##0.0")
        for cell in sheet[sheet.max_row][1:]:
            cell.number_format = number_format
    _style_export_sheet(sheet, header_row, freeze_panes=f"B{header_row + 1}")
    return _workbook_response(
        workbook,
        f"VOBIA-Merchandising-Dashboard-{timezone.localdate():%Y-%m-%d}.xlsx",
    )


def _export_projection(context):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Projection"
    sheet.append(("VOBIA MERCHANDISING PROJECTION",))
    sheet["A1"].font = Font(bold=True, size=16)
    sheet.append(("Source", _excel_text(context["batch"].source_file_name)))
    sheet.append(("Grain", context["row_identity_label"]))
    sheet.append(("Incoming current month", context["incoming_mode"].title()))
    sheet.append(("Status Product", _excel_text(", ".join(context["selected"]["status"]) or "All")))
    sheet.append(("Category", _excel_text(", ".join(context["selected"]["category"]) or "All")))
    sheet.append(("Product", _excel_text(", ".join(context["selected"]["product"]) or "All")))
    sheet.append(("Pencarian", _excel_text(context["query"]) or "—"))
    sheet.append(())
    detail_labels = dict(PROJECTION_DETAIL_COLUMNS)
    headers = [context["row_identity_label"], "Product"]
    headers.extend(detail_labels[value] for value in context["selected_detail_columns"])
    headers.extend(f'{header["month"]} · {header["label"]}' for header in context["dynamic_headers"])
    header_row = sheet.max_row + 1
    sheet.append(headers)

    for row in context["table_rows"]:
        identity = row["identity"]
        identity_values = [
            _excel_text(identity["sku__sku"]),
            _excel_text(identity["product_snapshot"]),
        ]
        for detail in context["selected_detail_columns"]:
            if detail == "status":
                value = identity["status_snapshot"]
            elif detail == "variant":
                value = identity["variant_snapshot"]
            elif detail == "category":
                value = identity["category_snapshot"]
            elif detail == "subcategory":
                value = identity["subcategory_snapshot"]
            elif detail == "size":
                value = identity["size_snapshot"]
            elif identity.get("is_parent"):
                value = "Per SKU"
            elif detail == "cogs":
                value = identity["cogs_snapshot"]
            else:
                value = identity["retail_price_snapshot"]
            identity_values.append(_excel_text(value) if isinstance(value, str) else value)
        sheet.append((*identity_values, *(cell["value"] for cell in row["cells"])))
        data_start = 2 + len(context["selected_detail_columns"])
        for cell, data in zip(sheet[sheet.max_row][data_start:], row["cells"]):
            cell.number_format = "0.00" if data["kind"] == "ratio" else ('"Rp" #,##0' if data["kind"] == "money" else "#,##0")

    if context["table_summary"]:
        summary = context["table_summary"]
        prefix = ["TOTAL FILTER", f'{summary["sku_count"]} SKU']
        prefix.extend("" for _ in context["selected_detail_columns"])
        sheet.append((*prefix, *(cell["value"] for cell in summary["cells"])))
        sheet[sheet.max_row][0].font = Font(bold=True)
        data_start = 2 + len(context["selected_detail_columns"])
        for cell, data in zip(sheet[sheet.max_row][data_start:], summary["cells"]):
            cell.font = Font(bold=True)
            cell.number_format = "0.00" if data["kind"] == "ratio" else ('"Rp" #,##0' if data["kind"] == "money" else "#,##0")

    _style_export_sheet(sheet, header_row, freeze_panes=f"C{header_row + 1}")
    return _workbook_response(
        workbook,
        f"VOBIA-Merchandising-Projection-{timezone.localdate():%Y-%m-%d}.xlsx",
    )


@login_required
def dashboard(request):
    batch = _active_batch()
    table_rows = []
    filtered_count = 0
    source_range_exceptions = 0
    selected = {"status": [], "category": [], "product": []}
    query = ""
    planning_state = None
    incoming_mode = request.GET.get("incoming_mode", "projection")
    if incoming_mode not in {"projection", "actual", "comparison"}:
        incoming_mode = "projection"
    incoming_comparison_summary = None
    sales_mode = request.GET.get("sales_mode", "projection")
    if sales_mode not in {"projection", "actual", "comparison"}:
        sales_mode = "projection"
    sales_comparison_summary = None
    partial_selling_rows = []
    planning_preview = {"draft_scenario_count": 0, "draft_scenarios": [], "draft_projection_count": 0}
    if batch:
        skus, selected, query = _filtered_skus(request)
        sku_rows = list(skus.order_by("sku"))
        sku_ids = [sku.id for sku in sku_rows]
        snapshots = MerchandisingMonthlySnapshot.objects.filter(
            batch=batch,
            sku_id__in=sku_ids,
        )
        filtered_count = len(sku_ids)
        source_range_exceptions = snapshots.filter(source_row__gt=693).values("sku_id").distinct().count()
        planning_state = official_planning_state(batch)
        planning_state["current_month"] = month_name[planning_state["current_month_number"]]
        current_values = official_current_month_values(batch, sku_ids, planning_state)
        partial_selling_rows = _partial_selling_rows(
            current_values, planning_state["cutoff_date"]
        )
        current_month_date = date(planning_state["year"], planning_state["current_month_number"], 1)
        current_snapshots = {
            row.sku_id: row
            for row in MerchandisingMonthlySnapshot.objects.filter(
                batch=batch,
                sku_id__in=sku_ids,
                month=current_month_date,
            )
        }
        prior_ending_by_sku = {
            sku_id: current_values.get(sku_id, {}).get(
                "ending_qty",
                current_snapshots.get(sku_id).ending_qty if current_snapshots.get(sku_id) else Decimal("0"),
            )
            for sku_id in sku_ids
        }
        price_by_sku = {}
        for sku in sku_rows:
            snapshot = current_snapshots.get(sku.id)
            price_by_sku[sku.id] = {
                "cogs": (
                    sku.current_master_cogs
                    if sku.current_master_cogs is not None
                    else snapshot.cogs_snapshot if snapshot else Decimal("0")
                ),
                "retail": (
                    sku.current_retail_price
                    if sku.current_retail_price is not None
                    else snapshot.retail_price_snapshot if snapshot else Decimal("0")
                ),
            }
        future_values, planning_preview = future_planning_values(
            sku_ids=sku_ids,
            planning_year=planning_state["year"],
            current_month_number=planning_state["current_month_number"],
            prior_ending_by_sku=prior_ending_by_sku,
            price_by_sku=price_by_sku,
        )
        aggregates = {
            row["month"].month: row
            for row in snapshots.values("month").annotate(
                **{field: Sum(field) for field, _, _ in SNAPSHOT_SUMMARY_METRICS},
                prior_year_ending_cogs=Sum("prior_year_ending_cogs"),
            )
        }
        month_values = {month: aggregates.get(month, {}) for month in range(1, 13)}
        current_month = planning_state["current_month_number"]
        completed_month_sales = _completed_month_sales_actuals(
            sku_ids,
            year=planning_state["year"],
            current_month=current_month,
            include_unmapped=not any(selected.values()) and not query,
        )
        for month in range(1, current_month):
            actual = completed_month_sales.get(month, {})
            for field in ("sales_gross", "sales_net", "sales_cogs"):
                month_values[month][field] = actual.get(field) or Decimal("0")
        received_returns = received_return_values(
            sku_ids,
            planning_state["year"],
            through_date=planning_state["run_date"],
        )
        for month, values in month_values.items():
            gross = values.get("sales_gross")
            net = values.get("sales_net")
            return_value = (
                sum(
                    (received_returns.get((sku_id, month), Decimal("0")) for sku_id in sku_ids),
                    Decimal("0"),
                )
                if 7 < month <= current_month
                else Decimal("0")
            )
            values["sales_discount"] = gross - net if gross is not None and net is not None else None
            values["sales_return"] = return_value if gross is not None and net is not None else None
            if net is not None:
                values["sales_net"] = net - return_value
        current_aggregate = month_values[current_month]
        for field in (
            "beginning_gross", "sales_gross", "sales_discount", "sales_return",
            "sales_net", "sales_cogs",
            "ending_gross", "ending_cogs",
        ):
            current_aggregate[field] = sum(
                (values[field] for values in current_values.values()), Decimal("0")
            )
        projected_sales_gross = current_aggregate["sales_gross"]
        actual_sales_gross = sum(
            (values["actual_sales_gross"] for values in current_values.values()),
            Decimal("0"),
        )
        sales_comparison_summary = {
            "projected_gross": projected_sales_gross,
            "actual_gross": actual_sales_gross,
            "variance_gross": actual_sales_gross - projected_sales_gross,
            "achievement_rate": _divide(actual_sales_gross, projected_sales_gross),
            "cutoff_date": planning_state["cutoff_date"],
        }
        if sales_mode == "actual":
            for field in (
                "sales_gross", "sales_discount", "sales_return", "sales_net", "sales_cogs"
            ):
                current_aggregate[field] = sum(
                    (values[f"actual_{field}"] for values in current_values.values()),
                    Decimal("0"),
                )
        comparison = incoming_comparison(batch, date(planning_state["year"], current_month, 1), sku_ids)
        projected_incoming = sum((row["projection"]["incoming_qty"] for row in comparison.values()), Decimal("0"))
        actual_incoming = sum((row["actual"]["incoming_qty"] for row in comparison.values()), Decimal("0"))
        incoming_comparison_summary = {
            "projected_qty": projected_incoming,
            "actual_qty": actual_incoming,
            "variance_qty": actual_incoming - projected_incoming,
            "is_closed": IncomingMonthClose.objects.filter(month=date(planning_state["year"], current_month, 1)).exists(),
        }
        if incoming_mode == "actual":
            current_actuals = official_incoming_actuals(date(planning_state["year"], current_month, 1), sku_ids)
            for field in ("incoming_qty", "incoming_cogs", "incoming_gross"):
                current_aggregate[field] = sum((values[field] for values in current_actuals.values()), Decimal("0"))
        closed_values = closed_cost_actuals(planning_state["year"], sku_ids)
        closed_month_numbers = sorted({month for _, month in closed_values})
        for closed_month in closed_month_numbers:
            closed_rows = [
                values
                for (sku_id, month_number), values in closed_values.items()
                if month_number == closed_month
            ]
            for field in ("incoming_cogs", "incoming_gross", "ending_cogs"):
                actuals = [row[field] for row in closed_rows if field in row]
                if actuals:
                    month_values[closed_month][field] = sum(actuals, Decimal("0"))
        for future_month in range(current_month + 1, 13):
            month_values[future_month] = {
                **month_values[future_month],
                **{field: None for field, _, _ in SUMMARY_METRICS},
            }
            future_rows = [
                values
                for (sku_id, month_number), values in future_values.items()
                if month_number == future_month
            ]
            if future_rows:
                for field, _, _ in SUMMARY_METRICS:
                    present = [row[field] for row in future_rows if row.get(field) is not None]
                    month_values[future_month][field] = (
                        sum(present, Decimal("0")) if present else None
                    )

        for field, label, kind in SUMMARY_METRICS:
            values = [month_values[month].get(field) for month in range(1, 13)]
            total = _last_present(values) if field.startswith("ending_") else _sum_present(values)
            if field == "beginning_gross":
                available = _present(values)
                total = _divide(sum(available, Decimal("0")), Decimal(len(available)))
            table_rows.append({"label": label, "kind": kind, "values": values, "total": total})

        beginning = [month_values[m].get("beginning_gross") for m in range(1, 13)]
        sales_gross = [month_values[m].get("sales_gross") for m in range(1, 13)]
        sales_net = [month_values[m].get("sales_net") for m in range(1, 13)]
        sales_cogs = [month_values[m].get("sales_cogs") for m in range(1, 13)]
        ending_cogs = [month_values[m].get("ending_cogs") for m in range(1, 13)]
        incoming_cogs = [month_values[m].get("incoming_cogs") for m in range(1, 13)]
        previous_cogs = month_values[1].get("prior_year_ending_cogs", Decimal("0")) or Decimal("0")
        stock_ratio = [
            _divide(beginning[i], sales_gross[i])
            if beginning[i] is not None and sales_gross[i] is not None else None
            for i in range(12)
        ]
        cumulative_cogs = Decimal("0")
        ito = []
        for index in range(12):
            if sales_cogs[index] is None or ending_cogs[index] is None:
                ito.append(None)
                continue
            cumulative_cogs += sales_cogs[index]
            ito.append(_divide(cumulative_cogs, (previous_cogs + ending_cogs[index]) / 2))
        gpm = [
            sales_net[i] - sales_cogs[i]
            if sales_net[i] is not None and sales_cogs[i] is not None else None
            for i in range(12)
        ]
        gpm_rate = [
            _divide(sales_net[i] - sales_cogs[i], sales_gross[i])
            if None not in (sales_net[i], sales_cogs[i], sales_gross[i]) else None
            for i in range(12)
        ]
        margin = [
            _divide(sales_net[i], sales_cogs[i])
            if sales_net[i] is not None and sales_cogs[i] is not None else None
            for i in range(12)
        ]
        roi = [
            _divide(sales_gross[i], incoming_cogs[i])
            if sales_gross[i] is not None and incoming_cogs[i] is not None else None
            for i in range(12)
        ]
        beginning_total = _sum_present(beginning)
        sales_gross_total = _sum_present(sales_gross)
        gpm_total = _sum_present(gpm)
        gpm_gross_total = sum(
            (sales_gross[i] for i in range(12) if gpm[i] is not None and sales_gross[i] is not None),
            Decimal("0"),
        )
        margin_net_total = sum(
            (sales_net[i] for i in range(12) if margin[i] is not None), Decimal("0")
        )
        margin_cogs_total = sum(
            (sales_cogs[i] for i in range(12) if margin[i] is not None), Decimal("0")
        )
        roi_sales_total = sum(
            (sales_gross[i] for i in range(12) if roi[i] is not None), Decimal("0")
        )
        roi_incoming_total = sum(
            (incoming_cogs[i] for i in range(12) if roi[i] is not None), Decimal("0")
        )
        calculated = (
            ("Stock Value Ratio", "ratio2", stock_ratio, _divide(beginning_total, sales_gross_total)),
            ("ITO (YTD)", "ratio2", ito, _last_present(ito)),
            ("GPM", "money", gpm, gpm_total),
            ("GPM Rate", "percent", gpm_rate, _divide(gpm_total, gpm_gross_total)),
            ("Margin Ratio", "ratio2", margin, _divide(margin_net_total, margin_cogs_total)),
            ("Incoming Capital Turnover", "ratio2", roi, _divide(roi_sales_total, roi_incoming_total)),
            ("Ending COGS (Last Year)", "money", [previous_cogs] * 12, previous_cogs),
        )
        table_rows.extend(
            {"label": label, "kind": kind, "values": values, "total": total}
            for label, kind, values, total in calculated
        )

    context = {
        "batch": batch,
        "months": [month_name[m] for m in range(1, 13)],
        "table_rows": table_rows,
        "filtered_count": filtered_count,
        "source_range_exceptions": source_range_exceptions,
        "selected": selected,
        "query": query,
        "planning_state": planning_state,
        "incoming_mode": incoming_mode,
        "incoming_comparison_summary": incoming_comparison_summary,
        "sales_mode": sales_mode,
        "sales_comparison_summary": sales_comparison_summary,
        "partial_selling_rows": partial_selling_rows,
        "planning_preview": planning_preview,
        "closed_month_numbers": closed_month_numbers if batch else [],
        **_filter_options(batch),
    }
    if batch and request.GET.get("export") == "xlsx":
        return _export_dashboard(context)
    return render(request, "merchandising/dashboard.html", context)


@login_required
def overview(request):
    return dashboard(request)


def _form_error_text(form):
    return " ".join(message for messages_list in form.errors.values() for message in messages_list)


@login_required
def planning_filter_options(request):
    product_status_id = request.GET.get("product_status", "").strip()
    category_id = request.GET.get("category", "").strip()
    subcategory_id = request.GET.get("subcategory", "").strip()
    planning_activity = request.GET.get("planning_activity", "ACTIVE").strip()
    target_month = None
    raw_target_month = request.GET.get("target_month", "").strip()
    if raw_target_month:
        try:
            target_month = date.fromisoformat(f"{raw_target_month}-01")
        except ValueError:
            target_month = None
    if planning_activity not in {"ACTIVE", "INACTIVE", "ALL"}:
        planning_activity = "ACTIVE"
    products = filter_products_by_planning_activity(
        Product.objects.filter(is_active=True),
        planning_activity,
        planning_activity_snapshot(target_month=target_month),
    ).exclude(id__in=drafted_product_ids(target_month))
    if product_status_id and ProductStatus.objects.filter(pk=product_status_id).exists():
        products = products.filter(status_id=product_status_id)

    categories = Category.objects.filter(
        is_active=True,
        products__in=products,
    ).distinct().order_by("name")
    valid_category_ids = {str(value) for value in categories.values_list("id", flat=True)}
    selected_category_valid = bool(category_id and category_id in valid_category_ids)
    if selected_category_valid:
        products = products.filter(category_id=category_id)

    subcategories = Subcategory.objects.filter(
        is_active=True,
        products__in=products,
    ).distinct().order_by("name")
    valid_subcategory_ids = {str(value) for value in subcategories.values_list("id", flat=True)}
    selected_subcategory_valid = bool(
        subcategory_id
        and subcategory_id in valid_subcategory_ids
        and (not category_id or selected_category_valid)
    )
    if selected_subcategory_valid:
        products = products.filter(subcategory_id=subcategory_id)

    return JsonResponse(
        {
            "categories": list(categories.values("id", "name")),
            "subcategories": list(subcategories.values("id", "name")),
            "products": list(products.order_by("name", "code").values("id", "name")),
            "selected_category_valid": selected_category_valid,
            "selected_subcategory_valid": selected_subcategory_valid,
        }
    )


@login_required
def planning_builder(request):
    preview_rows = []
    preview_parent_rows = []
    preview_totals = None
    preview_errors = []
    preview_product_count = 0
    preview_target_month = None
    preview_previous_month = None
    preview_history_months = []
    preview_grain = request.POST.get("preview_grain", "sku") if request.method == "POST" else "sku"
    if preview_grain not in {"sku", "parent_sku"}:
        preview_grain = "sku"
    activity_snapshot = planning_activity_snapshot()
    if request.method == "POST" and request.POST.get("form_name") == "scenario":
        scenario_form = ProjectionScenarioForm(request.POST)
        builder_form = ProjectionBuilderForm()
        if scenario_form.is_valid():
            scenario = scenario_form.save(commit=False)
            scenario.created_by = request.user
            scenario.full_clean()
            scenario.save()
            messages.success(request, "Scenario projection berhasil dibuat.")
            return redirect("merchandising:planning_builder")
    elif request.method == "POST" and request.POST.get("form_name") == "builder":
        if request.POST.get("action") == "cancel":
            messages.info(request, "Preview dibatalkan. Tidak ada Draft Projection yang disimpan.")
            return redirect("merchandising:planning_builder")
        scenario_form = ProjectionScenarioForm()
        builder_form = ProjectionBuilderForm(request.POST)
        if builder_form.is_valid():
            data = builder_form.cleaned_data
            activity_snapshot = planning_activity_snapshot(target_month=data["target_month"])
            preview_target_month = data["target_month"]
            preview_previous_month = previous_month(preview_target_month)
            selected_products = list(data["product"]) if data["scope_type"] == "PRODUCT" else [None]
            scoped_product_status = data["product_status"] if data["scope_type"] == "PRODUCT_STATUS" else None
            scoped_category = data["category"] if data["scope_type"] == "CATEGORY" else None
            rule_data = {
                "scenario": data["scenario"],
                "target_month": data["target_month"],
                "scope_type": data["scope_type"],
                "method": data["method"],
                "parameter": data["parameter"],
                "product_status": scoped_product_status,
                "category": scoped_category,
                "reason": data["reason"],
            }
            preview_data = {key: value for key, value in rule_data.items() if key != "reason"}
            try:
                for product in selected_products:
                    product_rows, product_errors = preview_rule(product=product, **preview_data)
                    preview_rows.extend(product_rows)
                    preview_errors.extend(product_errors)
                for row in preview_rows:
                    sku_id = row["sku"].id
                    row["sales_30d"] = activity_snapshot["sales_by_sku"].get(sku_id, Decimal("0"))
                    row["inbound_30d"] = activity_snapshot["inbound_by_sku"].get(sku_id, Decimal("0"))
                    row["activity_ending_qty"] = activity_snapshot["ending_by_sku"].get(sku_id, Decimal("0"))
                baseline_by_sku = {
                    row["sku"].id: row["baseline_qty"]
                    for row in preview_rows
                    if row.get("baseline_month")
                    and row["baseline_month"].replace(day=1) == preview_previous_month
                }
                preview_history_months, history_by_sku = historical_sales_qty_for_skus(
                    [row["sku"] for row in preview_rows],
                    preview_target_month,
                    scenario=data["scenario"],
                    baseline_by_sku=baseline_by_sku,
                )
                for row in preview_rows:
                    row["history_cells"] = [
                        {
                            "month": month,
                            "value": history_by_sku[row["sku"].id][month],
                            "is_baseline": month == preview_previous_month,
                        }
                        for month in preview_history_months
                    ]
                preview_product_count = len({
                    row["sku"].product_variant.product_id for row in preview_rows
                })
                preview_parent_rows = aggregate_preview_by_parent(preview_rows)
                preview_totals = summarize_preview(preview_rows)
                if request.POST.get("action") in {"apply", "draft"}:
                    if preview_errors:
                        raise ValidationError(preview_errors)
                    adjustments = {}
                    incoming_adjustments = {}
                    for row in preview_rows:
                        field_name = f"projection_qty_{row['sku'].id}"
                        raw_value = request.POST.get(field_name, str(row["recommendation"]))
                        try:
                            adjusted_qty = Decimal(raw_value)
                        except (ArithmeticError, TypeError, ValueError):
                            raise ValidationError(f"{row['sku'].sku}: Sales Projection harus berupa angka.")
                        if adjusted_qty < 0 or adjusted_qty != adjusted_qty.to_integral_value():
                            raise ValidationError(f"{row['sku'].sku}: Sales Projection harus bilangan bulat dan tidak boleh negatif.")
                        adjustments[str(row["sku"].id)] = adjusted_qty
                        minimum_incoming = planning_buffer_incoming(
                            adjusted_qty,
                            row["beginning_qty"],
                            incoming_allowed=row["incoming_allowed"],
                        )
                        incoming_field_name = f"incoming_qty_{row['sku'].id}"
                        incoming_raw_value = request.POST.get(
                            incoming_field_name,
                            str(minimum_incoming),
                        )
                        try:
                            adjusted_incoming = Decimal(incoming_raw_value)
                        except (ArithmeticError, TypeError, ValueError):
                            raise ValidationError(
                                f"{row['sku'].sku}: Incoming Recommendation harus berupa angka."
                            )
                        if (
                            adjusted_incoming < 0
                            or adjusted_incoming != adjusted_incoming.to_integral_value()
                        ):
                            raise ValidationError(
                                f"{row['sku'].sku}: Incoming Recommendation harus bilangan bulat dan tidak boleh negatif."
                            )
                        incoming_adjustments[str(row["sku"].id)] = adjusted_incoming
                    counts = {"applied": 0, "overridden": 0, "rules": 0}
                    with transaction.atomic():
                        for product in selected_products:
                            _, product_counts = apply_rule(
                                actor=request.user,
                                product=product,
                                adjustments=adjustments,
                                incoming_adjustments=incoming_adjustments,
                                **rule_data,
                            )
                            counts["applied"] += product_counts["applied"]
                            counts["overridden"] += product_counts["overridden"]
                            counts["rules"] += 1
                    messages.success(request, f"Draft Projection disimpan: {counts['rules']} rule untuk {counts['applied']} SKU; {counts['overridden']} SKU tetap memakai rule prioritas lebih tinggi.")
                    draft_url = reverse("merchandising:planning_builder")
                    return redirect(f"{draft_url}?view_draft={data['scenario'].id}#draft-projection")
            except ValidationError as exc:
                builder_form.add_error(None, exc)
    else:
        scenario_form = ProjectionScenarioForm()
        builder_form = ProjectionBuilderForm()
    viewed_draft_scenario = None
    draft_projections = []
    draft_parent_rows = []
    draft_totals = None
    draft_month_options = []
    selected_draft_months = []
    selected_draft_metrics = []
    selected_draft_submetrics = []
    draft_matrix_headers = []
    draft_sku_matrix_rows = []
    draft_parent_matrix_rows = []
    draft_matrix_summary = None
    draft_current_month = ""
    draft_history_months = []
    draft_history_by_sku = {}
    draft_product_count = 0
    draft_incoming_plans = []
    draft_missing_months = []
    draft_po_locked_projection_ids = set()
    view_draft_id = request.GET.get("view_draft", "").strip()
    if view_draft_id:
        viewed_draft_scenario = ProjectionScenario.objects.filter(pk=view_draft_id).first()
        if viewed_draft_scenario:
            draft_po_locked_projection_ids = po_locked_projection_ids(viewed_draft_scenario)
            draft_projections = list(SalesProjection.objects.filter(
                scenario=viewed_draft_scenario,
            ).select_related(
                "scenario",
                "sku__product_variant__product__status",
                "sku__product_variant__product__category",
            ).order_by(
                "month", "sku__product_variant__product__name", "sku__sku"
            ))
            draft_product_count = len({
                row.sku.product_variant.product_id for row in draft_projections
            })
            draft_incoming_plans = list(IncomingPlan.objects.filter(
                scenario=viewed_draft_scenario,
            ).select_related("sales_projection"))
            draft_today = timezone.localdate()
            draft_current_month = draft_today.strftime("%Y-%m")
            refresh_scenario_stock_chain(
                draft_projections,
                draft_incoming_plans,
                today=draft_today,
            )
            draft_sales_target_qty = _latest_sales_target_qty(draft_projections)
            draft_skus = list({row.sku_id: row.sku for row in draft_projections}.values())
            draft_baseline_by_sku = {
                row.sku_id: row.baseline_qty
                for row in draft_projections
                if row.month == viewed_draft_scenario.start_month
                and row.baseline_month
                and row.baseline_month.replace(day=1)
                == previous_month(viewed_draft_scenario.start_month)
            }
            draft_history_months, draft_history_by_sku = historical_sales_qty_for_skus(
                draft_skus,
                viewed_draft_scenario.start_month,
                scenario=viewed_draft_scenario,
                baseline_by_sku=draft_baseline_by_sku,
                today=draft_today,
            )
            draft_parent_rows = aggregate_draft_by_parent(draft_projections)
            draft_totals = summarize_draft(draft_projections, draft_parent_rows)
            month_cursor = viewed_draft_scenario.start_month
            while month_cursor <= viewed_draft_scenario.end_month:
                draft_month_options.append((month_cursor, month_cursor.strftime("%b %Y")))
                month_cursor = next_month(month_cursor)
            valid_months = {month.strftime("%Y-%m"): month for month, _ in draft_month_options}
            selected_draft_months = [
                valid_months[value]
                for value in _getlist(request, "draft_month")
                if value in valid_months
            ]
            if not selected_draft_months:
                selected_draft_months = [month for month, _ in draft_month_options]
            valid_metrics = {value for value, _ in DRAFT_METRIC_OPTIONS}
            selected_draft_metrics = [
                value for value in _getlist(request, "draft_metric") if value in valid_metrics
            ]
            if not selected_draft_metrics:
                selected_draft_metrics = [value for value, _ in DRAFT_METRIC_OPTIONS]
            valid_submetrics = {value for value, _ in DRAFT_SUBMETRIC_OPTIONS}
            selected_draft_submetrics = [
                value
                for value in _getlist(request, "draft_submetric")
                if value in valid_submetrics
            ]
            if not selected_draft_submetrics:
                selected_draft_submetrics = ["qty"]
            draft_sku_matrix_rows, draft_matrix_headers, draft_matrix_summary = build_draft_matrix(
                draft_projections,
                selected_draft_months,
                selected_draft_metrics,
                grain="sku",
                incoming_plans=draft_incoming_plans,
                selected_submetrics=selected_draft_submetrics,
                history_months=draft_history_months,
                history_by_sku=draft_history_by_sku,
                sales_target_by_parent_month=draft_sales_target_qty,
                po_locked_projection_ids=draft_po_locked_projection_ids,
            )
            draft_parent_matrix_rows, _, _ = build_draft_matrix(
                draft_projections,
                selected_draft_months,
                selected_draft_metrics,
                grain="parent_sku",
                incoming_plans=draft_incoming_plans,
                selected_submetrics=selected_draft_submetrics,
                history_months=draft_history_months,
                history_by_sku=draft_history_by_sku,
                sales_target_by_parent_month=draft_sales_target_qty,
                po_locked_projection_ids=draft_po_locked_projection_ids,
            )
            projected_months = {row.month for row in draft_projections}
            draft_missing_months = [
                (month, label)
                for month, label in draft_month_options
                if month not in projected_months
            ]
    return render(
        request,
        "merchandising/planning_builder.html",
        {
            "scenario_form": scenario_form,
            "builder_form": builder_form,
            "preview_rows": preview_rows,
            "preview_parent_rows": preview_parent_rows,
            "preview_totals": preview_totals,
            "preview_errors": preview_errors,
            "preview_product_count": preview_product_count,
            "preview_target_month": preview_target_month,
            "preview_previous_month": preview_previous_month,
            "preview_history_months": preview_history_months,
            "preview_grain": preview_grain,
            "activity_window_start": activity_snapshot["window_start"],
            "activity_as_of_date": activity_snapshot["as_of_date"],
            "activity_prior_month": activity_snapshot["prior_month"],
            "viewed_draft_scenario": viewed_draft_scenario,
            "draft_projections": draft_projections,
            "draft_parent_rows": draft_parent_rows,
            "draft_totals": draft_totals,
            "draft_month_options": draft_month_options,
            "selected_draft_months": selected_draft_months,
            "draft_metric_options": DRAFT_METRIC_OPTIONS,
            "selected_draft_metrics": selected_draft_metrics,
            "draft_submetric_options": DRAFT_SUBMETRIC_OPTIONS,
            "selected_draft_submetrics": selected_draft_submetrics,
            "draft_matrix_headers": draft_matrix_headers,
            "draft_sku_matrix_rows": draft_sku_matrix_rows,
            "draft_parent_matrix_rows": draft_parent_matrix_rows,
            "draft_matrix_summary": draft_matrix_summary,
            "draft_current_month": draft_current_month,
            "has_closed_sales": any(row.actual_sales_qty is not None for row in draft_projections),
            "draft_product_count": draft_product_count,
            "draft_missing_months": draft_missing_months,
            "draft_po_locked_count": len(draft_po_locked_projection_ids),
            "can_delete_revision": can_delete_revision(request.user),
            "scenarios": ProjectionScenario.objects.annotate(
                projection_count=Count("projections"),
                has_inbound=Exists(inbound_lines().filter(
                    requirement__incoming_plan__scenario_id=OuterRef("pk")
                )),
                has_ppic=Exists(IncomingPlan.objects.filter(
                    scenario_id=OuterRef("pk"), ppic_requirements__isnull=False
                )),
                referenced=Exists(ProjectionScenario.objects.filter(superseded_by_id=OuterRef("pk"))),
            )[:50],
            "projections": SalesProjection.objects.select_related("scenario", "sku")[:200],
            "incoming_plans": IncomingPlan.objects.select_related("sku", "scenario")[:200],
        },
    )


@login_required
@require_POST
def update_scenario_draft(request, scenario_id):
    scenario = get_object_or_404(ProjectionScenario, pk=scenario_id)
    sales_values = {
        key.removeprefix("sales_qty_"): value
        for key, value in request.POST.items()
        if key.startswith("sales_qty_")
    }
    incoming_values = {
        key.removeprefix("incoming_qty_"): value
        for key, value in request.POST.items()
        if key.startswith("incoming_qty_")
    }
    reason = request.POST.get("reason", "").strip()
    action = request.POST.get("action", "save")
    if action == "save":
        current_sales = {
            str(projection.id): projection.proposed_qty
            for projection in SalesProjection.objects.filter(scenario=scenario)
        }
        current_incoming = {
            str(plan.sales_projection_id): plan.proposed_incoming
            for plan in IncomingPlan.objects.filter(scenario=scenario)
        }

        def changed_values(posted, current):
            changed = {}
            for key, value in posted.items():
                try:
                    unchanged = key in current and Decimal(value) == current[key]
                except (ArithmeticError, TypeError, ValueError):
                    unchanged = False
                if not unchanged:
                    changed[key] = value
            return changed

        sales_values = changed_values(sales_values, current_sales)
        incoming_values = changed_values(incoming_values, current_incoming)
        if not sales_values and not incoming_values:
            messages.info(request, "Tidak ada perubahan pada Scenario Draft.")
            draft_url = reverse("merchandising:planning_builder")
            return redirect(f"{draft_url}?view_draft={scenario.id}#draft-projection")
    draft_preserved_after_failed_approval = False
    try:
        if action == "approve":
            approve_scenario(
                scenario.id,
                request.user,
                sales_values=sales_values,
                incoming_values=incoming_values,
                reason=reason,
            )
            messages.success(
                request,
                "Satu Scenario berhasil di-approve. Seluruh Sales Projection dan Incoming Plan sudah final dan tersinkron ke PPIC.",
            )
        else:
            save_scenario_draft(
                scenario.id,
                request.user,
                sales_values=sales_values,
                incoming_values=incoming_values,
                reason=reason,
            )
            messages.success(
                request,
                "Scenario Draft tersimpan. Penyesuaian Sales dan Incoming tetap dapat diedit sebelum approval.",
            )
    except (ValidationError, ArithmeticError, TypeError, ValueError) as exc:
        error_message = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
        if action == "approve":
            try:
                save_scenario_draft(
                    scenario.id,
                    request.user,
                    sales_values=sales_values,
                    incoming_values=incoming_values,
                    reason=reason,
                )
                draft_preserved_after_failed_approval = True
            except (ValidationError, ArithmeticError, TypeError, ValueError):
                pass
        if draft_preserved_after_failed_approval:
            error_message += " Angka edit terakhir tetap tersimpan sebagai Draft."
        messages.error(request, error_message)
    draft_url = reverse("merchandising:planning_builder")
    return redirect(f"{draft_url}?view_draft={scenario.id}#draft-projection")


@login_required
@require_POST
def delete_scenario_draft_items(request, scenario_id):
    scenario = get_object_or_404(ProjectionScenario, pk=scenario_id)
    grain = request.POST.get("selection_grain", "sku")
    identifiers = request.POST.getlist("selected_item")
    try:
        deleted = delete_draft_scenario_items(
            scenario.id,
            request.user,
            grain=grain,
            identifiers=identifiers,
            reason=request.POST.get(
                "reason",
                "Baris dihapus dari Scenario Draft oleh user",
            ).strip(),
        )
        item_label = "Parent SKU" if grain == "parent_sku" else "SKU"
        messages.success(
            request,
            f"{len(identifiers)} {item_label} terpilih berhasil dihapus dari seluruh bulan Scenario Draft "
            f"({deleted['deleted_projection_count']} SKU-bulan).",
        )
    except (ValidationError, TypeError, ValueError) as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    draft_url = reverse("merchandising:planning_builder")
    return redirect(f"{draft_url}?view_draft={scenario.id}#draft-projection")


@login_required
@require_POST
def revise_scenario(request, scenario_id):
    scenario = get_object_or_404(ProjectionScenario, pk=scenario_id)
    try:
        open_scenario_revision(
            scenario.id,
            request.user,
            request.POST.get("reason", ""),
        )
        messages.success(
            request,
            "Revision Draft dibuka. Angka Approved lama tersimpan di audit trail; SKU-bulan yang sudah masuk PO tetap terkunci.",
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    draft_url = reverse("merchandising:planning_builder")
    return redirect(f"{draft_url}?view_draft={scenario.id}#draft-projection")


@login_required
@require_POST
def edit_scenario(request, scenario_id):
    scenario = get_object_or_404(ProjectionScenario, pk=scenario_id)
    if scenario.status != ProjectionScenario.Status.DRAFT:
        messages.error(request, "Scenario yang sudah Approved dikunci untuk menjaga audit trail.")
        return redirect("merchandising:planning_builder")
    form = ProjectionScenarioForm(request.POST, instance=scenario)
    if form.is_valid():
        try:
            update_draft_scenario(
                scenario.id,
                request.user,
                name=form.cleaned_data["name"],
                start_month=form.cleaned_data["start_month"],
                end_month=form.cleaned_data["end_month"],
            )
            messages.success(request, "Scenario Draft berhasil diperbarui.")
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
    else:
        messages.error(request, _form_error_text(form))
    return redirect("merchandising:planning_builder")


@login_required
@require_POST
def delete_scenario(request, scenario_id):
    scenario = get_object_or_404(ProjectionScenario, pk=scenario_id)
    try:
        deleted = delete_draft_scenario(
            scenario.id,
            request.user,
            request.POST.get("reason", "Scenario dihapus dari Planning Builder").strip(),
            expected_status=request.POST.get("expected_status", ProjectionScenario.Status.DRAFT),
            confirm_ppic=request.POST.get("confirm_ppic") == "1",
        )
        note = " Kebutuhan PPIC dan PO tetap ada." if deleted.get("ppic_links") else ""
        messages.success(request, f"Scenario {deleted['name']} berhasil dihapus dari Planning Builder.{note}")
    except (ProtectedError, ProjectionScenario.DoesNotExist):
        messages.error(request, "Scenario sudah berubah atau masih dirujuk. Periksa kembali daftar scenario.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("merchandising:planning_builder")


@login_required
def projection(request):
    batch = _active_batch()
    filter_options = _filter_options(batch)
    selected = {"status": [], "category": [], "product": []}
    query = ""
    visible_row_count = 0
    dynamic_headers = []
    table_rows = []
    table_summary = None
    planning_state = None
    incoming_mode = request.GET.get("incoming_mode", "projection")
    if incoming_mode not in {"projection", "actual", "comparison"}:
        incoming_mode = "projection"
    incoming_comparison_summary = None
    carryover_rows = []
    current_target_sales = {}
    planning_preview = {"draft_scenario_count": 0, "draft_scenarios": [], "draft_projection_count": 0}
    selected_months = sorted({int(value) for value in _getlist(request, "month") if value.isdigit() and 1 <= int(value) <= 12})
    selected_metrics = [value for value in _getlist(request, "metric") if value in {item[0] for item in PROJECTION_METRIC_GROUPS}]
    selected_submetrics = [value for value in _getlist(request, "submetric") if value in {item[0] for item in PROJECTION_SUBMETRICS}]
    requested_detail_columns = set(_getlist(request, "detail"))
    selected_detail_columns = [
        value
        for value, _ in PROJECTION_DETAIL_COLUMNS
        if value in requested_detail_columns
    ]
    sku_type = request.GET.get("sku_type", "sku")
    if sku_type not in {"sku", "parent"}:
        sku_type = "sku"
    if not selected_months:
        selected_months = [date.today().month]
    if not selected_metrics:
        selected_metrics = ["incoming", "beginning", "sales", "ending", "stock_ratio", "mos"]
    if not selected_submetrics:
        selected_submetrics = ["qty"]
    if batch:
        skus, selected, query, filter_options = _cascading_projection_skus(request)
        planning_state = official_planning_state(batch)
        current_month_number = planning_state["current_month_number"]
        planning_state["current_month"] = month_name[current_month_number]
        sku_rows = list(skus.order_by("sku"))
        sku_ids = [sku.id for sku in sku_rows]
        monthly_rows = list(
            MerchandisingMonthlySnapshot.objects.filter(
                batch=batch,
                sku_id__in=sku_ids,
            ).order_by("source_row", "month")
        )
        identity_snapshots = {}
        for snapshot in monthly_rows:
            identity_snapshots.setdefault(snapshot.sku_id, snapshot)
        by_sku_month = {(row.sku_id, row.month.month): row for row in monthly_rows}
        identity_rows = []
        for sku in sku_rows:
            product = sku.product_variant.product
            snapshot = (
                by_sku_month.get((sku.id, current_month_number))
                or identity_snapshots.get(sku.id)
            )
            identity_rows.append({
                "sku_id": sku.id,
                "sku__sku": sku.sku,
                "source_row": snapshot.source_row if snapshot else 0,
                "status_snapshot": product.status.name,
                "product_snapshot": product.name,
                "variant_snapshot": sku.product_variant.name,
                "category_snapshot": product.category.name,
                "subcategory_snapshot": product.subcategory.name if product.subcategory else "",
                "size_snapshot": sku.size,
                "cogs_snapshot": (
                    sku.current_master_cogs
                    if sku.current_master_cogs is not None
                    else snapshot.cogs_snapshot if snapshot else Decimal("0")
                ),
                "retail_price_snapshot": (
                    sku.current_retail_price
                    if sku.current_retail_price is not None
                    else snapshot.retail_price_snapshot if snapshot else Decimal("0")
                ),
                "sku__product_variant__product__parent_sku": product.parent_sku,
            })
        current_values = official_current_month_values(batch, sku_ids, planning_state)
        current_month_date = date(planning_state["year"], current_month_number, 1)
        current_target_sales, current_target_preview = current_month_target_sales(
            sku_ids=sku_ids,
            planning_year=planning_state["year"],
            current_month_number=current_month_number,
        )
        comparison = incoming_comparison(batch, current_month_date, sku_ids)
        projected_incoming = sum((row["projection"]["incoming_qty"] for row in comparison.values()), Decimal("0"))
        actual_incoming = sum((row["actual"]["incoming_qty"] for row in comparison.values()), Decimal("0"))
        incoming_comparison_summary = {
            "month": current_month_date,
            "projected_qty": projected_incoming,
            "actual_qty": actual_incoming,
            "variance_qty": actual_incoming - projected_incoming,
            "is_closed": IncomingMonthClose.objects.filter(month=current_month_date).exists(),
        }
        if incoming_mode == "actual":
            actual_values = official_incoming_actuals(current_month_date, sku_ids)
            zero_actual = {
                "incoming_qty": Decimal("0"),
                "incoming_cogs": Decimal("0"),
                "incoming_gross": Decimal("0"),
            }
            for sku_id in sku_ids:
                if sku_id in current_values:
                    current_values[sku_id].update(actual_values.get(sku_id, zero_actual))
        identity_value_map = {row["sku_id"]: row for row in identity_rows}
        prior_ending_by_sku = {}
        price_by_sku = {}
        for sku_id in sku_ids:
            prior_ending = current_values.get(sku_id, {}).get("ending_qty")
            if prior_ending is None:
                current_snapshot = by_sku_month.get((sku_id, current_month_number))
                prior_ending = current_snapshot.ending_qty if current_snapshot else Decimal("0")
            identity = identity_value_map[sku_id]
            prior_ending_by_sku[sku_id] = prior_ending
            price_by_sku[sku_id] = {
                "cogs": identity["cogs_snapshot"],
                "retail": identity["retail_price_snapshot"],
            }
        projection_year = planning_state["year"]
        future_values, planning_preview = future_planning_values(
            sku_ids=sku_ids,
            planning_year=planning_state["year"],
            current_month_number=current_month_number,
            prior_ending_by_sku=prior_ending_by_sku,
            price_by_sku=price_by_sku,
        )
        closed_values = closed_cost_actuals(projection_year, sku_ids)
        draft_scenarios = {
            str(row["id"]): row
            for row in [
                *planning_preview["draft_scenarios"],
                *current_target_preview["draft_scenarios"],
            ]
        }
        planning_preview["draft_scenarios"] = list(draft_scenarios.values())
        planning_preview["draft_scenario_count"] = len(draft_scenarios)
        planning_preview["draft_projection_count"] += current_target_preview[
            "draft_projection_count"
        ]
        carryover_rows = IncomingCarryover.objects.filter(
            target_month__gte=current_month_date,
            sku_id__in=sku_ids,
        ).select_related("source_close", "po_line__po", "sku")[:300]
        seen_columns = set()
        for month_number in selected_months:
            previous_month = 12 if month_number == 1 else month_number - 1
            previous_year = projection_year - 1 if month_number == 1 else projection_year
            for submetric in selected_submetrics:
                previous_field = PROJECTION_FIELD_MAP["ending"].get(submetric)
                if not previous_field:
                    continue
                key = (previous_year, previous_month, previous_field)
                if key not in seen_columns:
                    label, kind = PROJECTION_FIELD_META[previous_field]
                    dynamic_headers.append({
                        "year": previous_year,
                        "month_number": previous_month,
                        "month": f"{month_abbr[previous_month]} {previous_year}" if previous_year != projection_year else month_abbr[previous_month],
                        "metric": previous_field,
                        "label": label,
                        "kind": kind,
                        "is_auto_previous": True,
                    })
                    seen_columns.add(key)
            for metric_group in selected_metrics:
                if metric_group in {"stock_ratio", "mos"}:
                    field = "ratio" if metric_group == "stock_ratio" else "mos"
                    fields = [field]
                else:
                    fields = [
                        field
                        for submetric in selected_submetrics
                        if (field := PROJECTION_FIELD_MAP[metric_group].get(submetric))
                    ]
                for field in fields:
                    if (
                        metric_group == "sales"
                        and field == "sales_qty"
                        and month_number == current_month_number
                    ):
                        target_key = (
                            projection_year,
                            month_number,
                            "target_sales_qty",
                        )
                        if target_key not in seen_columns:
                            dynamic_headers.append({
                                "year": projection_year,
                                "month_number": month_number,
                                "month": month_abbr[month_number],
                                "metric": "target_sales_qty",
                                "label": "Target Sales QTY",
                                "kind": "number",
                                "is_auto_previous": False,
                            })
                            seen_columns.add(target_key)
                    if (
                        incoming_mode == "comparison"
                        and metric_group == "incoming"
                        and month_number == current_month_number
                    ):
                        label, kind = PROJECTION_FIELD_META[field]
                        for comparison_mode, comparison_label in (
                            ("projection", "Projection"),
                            ("actual", "Actual"),
                            ("variance", "Variance"),
                        ):
                            comparison_metric = f"{field}__{comparison_mode}"
                            key = (projection_year, month_number, comparison_metric)
                            if key in seen_columns:
                                continue
                            dynamic_headers.append({
                                "year": projection_year,
                                "month_number": month_number,
                                "month": month_abbr[month_number],
                                "metric": comparison_metric,
                                "label": f"{label} · {comparison_label}",
                                "kind": kind,
                                "is_auto_previous": False,
                                "comparison_mode": comparison_mode,
                            })
                            seen_columns.add(key)
                        continue
                    key = (projection_year, month_number, field)
                    if key in seen_columns:
                        continue
                    label, kind = PROJECTION_FIELD_META[field]
                    dynamic_headers.append({
                        "year": projection_year,
                        "month_number": month_number,
                        "month": month_abbr[month_number],
                        "metric": field,
                        "label": label,
                        "kind": kind,
                        "is_auto_previous": False,
                    })
                    seen_columns.add(key)
        def metric_value(sku_id, year, month_number, metric):
            if metric == "target_sales_qty":
                if year == projection_year and month_number == current_month_number:
                    return current_target_sales.get(sku_id)
                return None
            if "__" in metric:
                base_metric, comparison_mode = metric.split("__", 1)
                if year != projection_year or month_number != current_month_number:
                    return None
                values = comparison.get(sku_id, {})
                projection_value = values.get("projection", {}).get(base_metric, Decimal("0"))
                actual_value = values.get("actual", {}).get(base_metric, Decimal("0"))
                if comparison_mode == "projection":
                    return projection_value
                if comparison_mode == "actual":
                    return actual_value
                return actual_value - projection_value
            snapshot = by_sku_month.get((sku_id, month_number))
            if year < projection_year:
                january = by_sku_month.get((sku_id, 1))
                prior_field = metric.replace("ending_", "prior_year_ending_", 1)
                return getattr(january, prior_field, None) if january else None
            closed_value = closed_values.get((sku_id, month_number))
            if closed_value and metric in closed_value:
                return closed_value[metric]
            if month_number > current_month_number:
                return future_values.get((sku_id, month_number), {}).get(metric)
            if month_number == current_month_number and metric in current_values.get(sku_id, {}):
                return current_values[sku_id][metric]
            if not snapshot:
                return None
            return getattr(snapshot, metric)

        def aggregate_metric_for_ids(ids, header, metric):
            values = [
                metric_value(sku_id, header["year"], header["month_number"], metric)
                for sku_id in ids
            ]
            present = [value for value in values if value is not None]
            return sum(present, Decimal("0")) if present else None

        if sku_type == "parent":
            grouped_rows = {}
            for identity in identity_rows:
                parent_sku = identity["sku__product_variant__product__parent_sku"] or identity["sku__sku"]
                group = grouped_rows.setdefault(parent_sku, {"identities": [], "sku_ids": []})
                group["identities"].append(identity)
                group["sku_ids"].append(identity["sku_id"])

            for parent_sku, group in grouped_rows.items():
                first = group["identities"][0]

                def common_value(field, mixed="Mixed"):
                    values = {row[field] for row in group["identities"] if row[field]}
                    return next(iter(values)) if len(values) == 1 else mixed

                parent_identity = {
                    **first,
                    "sku__sku": parent_sku,
                    "status_snapshot": common_value("status_snapshot"),
                    "product_snapshot": common_value("product_snapshot"),
                    "variant_snapshot": "All variants",
                    "category_snapshot": common_value("category_snapshot"),
                    "subcategory_snapshot": common_value("subcategory_snapshot", "—"),
                    "size_snapshot": "All sizes",
                    "cogs_snapshot": None,
                    "retail_price_snapshot": None,
                    "is_parent": True,
                    "child_sku_count": len(group["sku_ids"]),
                }

                cells = []
                for header in dynamic_headers:
                    metric = header["metric"]
                    if metric == "ratio":
                        numerator = aggregate_metric_for_ids(group["sku_ids"], header, "beginning_qty")
                        denominator = aggregate_metric_for_ids(group["sku_ids"], header, "sales_qty")
                        value = numerator / denominator if numerator is not None and denominator else None
                    elif metric == "mos":
                        numerator = aggregate_metric_for_ids(group["sku_ids"], header, "ending_qty")
                        denominator = aggregate_metric_for_ids(group["sku_ids"], header, "sales_qty")
                        value = numerator / denominator if numerator is not None and denominator else None
                    else:
                        value = aggregate_metric_for_ids(group["sku_ids"], header, metric)
                    cells.append({"value": value, "kind": header["kind"]})
                table_rows.append({"identity": parent_identity, "cells": cells})
        else:
            for identity in identity_rows:
                cells = [
                    {
                        "value": metric_value(
                            identity["sku_id"], header["year"], header["month_number"], header["metric"]
                        ),
                        "kind": header["kind"],
                    }
                    for header in dynamic_headers
                ]
                table_rows.append({"identity": identity, "cells": cells})
        summary_cells = []
        for header in dynamic_headers:
            metric = header["metric"]
            if metric == "ratio":
                numerator = aggregate_metric_for_ids(sku_ids, header, "beginning_qty")
                denominator = aggregate_metric_for_ids(sku_ids, header, "sales_qty")
                value = numerator / denominator if numerator is not None and denominator else None
            elif metric == "mos":
                numerator = aggregate_metric_for_ids(sku_ids, header, "ending_qty")
                denominator = aggregate_metric_for_ids(sku_ids, header, "sales_qty")
                value = numerator / denominator if numerator is not None and denominator else None
            else:
                value = aggregate_metric_for_ids(sku_ids, header, metric)
            summary_cells.append({"value": value, "kind": header["kind"]})
        table_summary = {"cells": summary_cells, "sku_count": len(sku_ids)}
        visible_row_count = len(table_rows)

    context = {
        "batch": batch,
        "month_options": [(month, month_abbr[month]) for month in range(1, 13)],
        "metric_options": PROJECTION_METRIC_GROUPS,
        "submetric_options": PROJECTION_SUBMETRICS,
        "selected_months": selected_months,
        "selected_metrics": selected_metrics,
        "selected_submetrics": selected_submetrics,
        "detail_column_options": PROJECTION_DETAIL_COLUMNS,
        "selected_detail_columns": selected_detail_columns,
        "identity_summary_colspan": 1 + len(selected_detail_columns),
        "projection_table_colspan": (
            2 + len(selected_detail_columns) + len(dynamic_headers)
        ),
        "sku_type": sku_type,
        "row_identity_label": "Parent SKU" if sku_type == "parent" else "SKU",
        "selected": selected,
        "query": query,
        "visible_row_count": visible_row_count,
        "dynamic_headers": dynamic_headers,
        "table_rows": table_rows,
        "table_summary": table_summary,
        "planning_state": planning_state,
        "incoming_mode": incoming_mode,
        "incoming_comparison_summary": incoming_comparison_summary,
        "planning_preview": planning_preview,
        "carryover_rows": carryover_rows,
        "month_close_form": IncomingMonthCloseForm(),
        "month_closes": IncomingMonthClose.objects.prefetch_related(
            "actual_rows", "carryovers"
        )[:12],
        **filter_options,
    }
    if batch and request.GET.get("export") == "xlsx":
        return _export_projection(context)
    return render(request, "merchandising/projection.html", context)


@login_required
def approve_projection(request, projection_id):
    projection = get_object_or_404(SalesProjection, pk=projection_id)
    if request.method == "POST":
        try:
            if projection.month < timezone.localdate().replace(day=1):
                raise ValidationError("Sales bulan lalu mengikuti transaksi aktual dan tidak bisa diedit.")
            approve_sales_projection(projection.id, request.POST.get("final_qty", ""), request.user, request.POST.get("reason", ""))
        except (ValidationError, ArithmeticError) as exc:
            messages.error(request, " ".join(getattr(exc, "messages", [str(exc)])))
        else:
            messages.success(request, f"Projection {projection.sku.sku} disetujui.")
    return redirect("merchandising:planning_builder")


@login_required
def make_incoming(request, projection_id):
    projection = get_object_or_404(SalesProjection, pk=projection_id)
    if request.method == "POST":
        prior = request.POST.get("prior_ending_qty")
        ratio = request.POST.get("target_stock_ratio") or None
        try:
            create_incoming_plan(projection.id, prior, ratio)
        except (ValidationError, ArithmeticError) as exc:
            messages.error(request, " ".join(getattr(exc, "messages", [str(exc)])))
        else:
            messages.success(request, f"Incoming Plan {projection.sku.sku} dibuat.")
    return redirect("merchandising:planning_builder")


@login_required
def approve_incoming(request, plan_id):
    plan = get_object_or_404(IncomingPlan, pk=plan_id)
    if request.method == "POST":
        try:
            approve_incoming_plan(plan.id, request.POST.get("final_incoming", ""), request.user, request.POST.get("reason", ""))
        except (ValidationError, ArithmeticError) as exc:
            messages.error(request, " ".join(getattr(exc, "messages", [str(exc)])))
        else:
            messages.success(request, f"Incoming {plan.sku.sku} approved dan otomatis masuk PPIC.")
    return redirect("merchandising:planning_builder")


@login_required
def close_incoming(request):
    if request.method != "POST":
        return redirect("merchandising:projection")
    form = IncomingMonthCloseForm(request.POST)
    if form.is_valid():
        try:
            close = close_incoming_month(actor=request.user, **form.cleaned_data)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, f"Incoming {close.month:%B %Y} ditutup; actual snapshot dan carry-over PO telah dibekukan.")
    else:
        messages.error(request, "Month close belum valid. Isi bulan dan referensi bukti.")
    return redirect("merchandising:projection")
