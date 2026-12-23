from django.db.models.functions import Lower

from sales.models import SalesOrder, WebsiteOrderReference


WEBSITE_TEMPLATE_HEADERS = (
    "No. Pesanan", "Status Pesanan", "SKU", "Qty", "Harga Net per Unit",
    "Tanggal Pesanan", "Tanggal Kirim", "No. Faktur", "No. Referensi",
    "Sumber", "Status Pembayaran",
)

WEBSITE_SOURCE_NAMES = {
    "website", "webstore", "online store", "jubelio store", "vobia.id",
    "www.vobia.id", "vobia store",
}


VOBIA_WEBSITE_STORES = {"vobia", "vobia.id", "www.vobia.id", "vobia store"}

JUBELIO_PRODUCT_REPORT_HEADERS = {
    "sku", "no pesanan", "no invoice", "sumber", "tanggal", "qty", "amount", "nama toko", "status",
}


def is_jubelio_product_report(headers):
    return JUBELIO_PRODUCT_REPORT_HEADERS.issubset(
        " ".join(header.casefold().split()) for header in headers
    )


def is_website_source(value):
    return value.casefold().removeprefix("https://").removeprefix("http://").rstrip("/") in WEBSITE_SOURCE_NAMES


def _identifier(value):
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        text = str(value).strip()
        if text and text not in {"0", "-", "[auto]"} and len(text) <= 160:
            return text
    return ""


def website_reference_keys(values):
    keys = {text.casefold().removeprefix("#").strip() for value in values if (text := _identifier(value))}
    keys.discard("")
    return keys


def website_orders_by_reference(keys, *, lock=False):
    if not keys:
        return {}
    codes = keys | {f"#{key}" for key in keys}
    orders = SalesOrder.objects.filter(
        source=SalesOrder.Source.OTHER, source_label__iexact="Website",
    ).annotate(reference=Lower("order_number")).filter(reference__in=codes)
    if lock:
        orders = orders.select_for_update().order_by("pk")
    aliases = WebsiteOrderReference.objects.select_related("order").filter(reference__in=keys)
    if lock:
        aliases = aliases.select_for_update(of=("self", "order")).order_by("pk")
    matches = {}
    for order in orders:
        key = order.reference.removeprefix("#")
        matches.setdefault(key, []).append(order)
    for alias in aliases:
        matches.setdefault(alias.reference, []).append(alias.order)
    return matches


def website_matching_orders(index, keys):
    return {order.pk: order for key in keys for order in index.get(key, ())}



def save_website_order_references(order, keys):
    existing = set(order.website_references.filter(reference__in=keys).values_list("reference", flat=True))
    WebsiteOrderReference.objects.bulk_create([
        WebsiteOrderReference(reference=key, order=order) for key in sorted(keys - existing)
    ])
