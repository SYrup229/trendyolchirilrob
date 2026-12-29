import json
import threading
import traceback
import zlib
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from src.api.smartbill import SmartBillClient, without_diacritics
from src.domain.order_status import InvoiceState, is_invoiceable_status
from src.logging_setup import get_app_logger
from src.services.sync import build_trendyol_client
from src.storage.repo import Repo


# Bump when invoice-BUILDING logic changes (VAT map, price split, what a draft holds…).
# Any unsent draft whose build_sig carries an older rev gets rebuilt on the next poller
# tick; matching drafts are skipped entirely.
BUILDER_REV = "1"


def _build_sig(repo: Repo, order_fetched_at: str | None) -> str:
    return f"{BUILDER_REV}:{repo.mappings_rev()}:{order_fetched_at or ''}"


# Destination-country → invoice VAT rate. Each rate here MUST also exist as a "cotă TVA" in
# the user's SmartBill account (Configurare → Cote TVA), otherwise the invoice can't be sent.
#
# The rate a product has in SmartBill is NOT used: every product there has one, the
# Romanian one, and it would end up on the invoices to other countries too. A listing that
# needs another rate gets it on its mapping.
COUNTRY_VAT: dict[str, float] = {
    "RO": 21.0,
    "BG": 20.0,
    "GR": 24.0,
    "HU": 27.0,
    "HR": 25.0,
}


def _vat_for_country(country: str | None, fallback: float) -> float:
    if not country:
        return fallback
    return COUNTRY_VAT.get(country.strip().upper(), fallback)


@dataclass
class InvoicePreviewLine:
    listing_title: str
    barcode: str | None
    mapped_smartbill_name: str | None
    mapped_smartbill_code: str | None
    quantity: int
    list_unit_price_gross: float       # what the listing was priced at before discount
    discount_per_unit: float            # discount applied per unit
    unit_price_gross: float             # what the customer paid per unit (= list - discount)
    vat_percent: float
    line_total_gross: float             # qty * unit_price_gross
    is_mapped: bool
    measuring_unit: str | None = None   # as SmartBill has it for this product
    is_service: bool = False            # services have no stock to deduct
    reason: str | None = None


@dataclass
class InvoicePreview:
    order_id: int
    order_number: str
    order_status: str | None
    order_date: str | None
    buyer_name: str
    buyer_email: str | None
    ship_address: str | None
    ship_city: str | None
    ship_state: str | None      # județ / county / region — required on RO invoices
    ship_country: str | None
    currency: str
    lines: list[InvoicePreviewLine]
    shipping_amount: float              # 0 if Trendyol bundles shipping into line prices
    shipping_vat: float
    total_gross: float                  # sum of line totals + shipping; what customer paid
    all_mapped: bool


def _resolve_billing_address(raw: dict[str, Any], order: dict[str, Any]) -> tuple[str | None, str | None, str | None, str | None]:
    """
    (address, city/localitate, state/județ, country) for the invoice's buyer.

    Prefers the customer's BILLING address (invoiceAddress) over the shipment
    one; falls back per-field to the stored order columns for legacy rows.
    County: RO fills `countyName` ("Dolj"), BG/GR fill `stateName`.
    Bucharest rule: județ = "București" and localitate = "Sector N" — the raw
    data has city="Bucuresti", countyName="București"/"Bucuresti" and a bare
    digit in `sector` (invoiceAddress only).
    """
    addr = raw.get("invoiceAddress") or {}
    if not (addr.get("address1") or addr.get("city")):
        addr = raw.get("shipmentAddress") or {}

    address = " ".join(filter(None, [addr.get("address1"), addr.get("address2")])).strip() \
        or order.get("ship_address")
    city = (addr.get("city") or "").strip() or order.get("ship_city")
    state = (addr.get("countyName") or addr.get("stateName") or "").strip() or None
    country = (addr.get("countryCode") or "").strip() or order.get("ship_country")

    if (country or "").upper() == "RO" and "bucure" in f"{city} {state or ''}".lower():
        state = "București"
        # e-Factura only takes "Sector 1" … "Sector 6" here.
        sector = next((ch for ch in str(addr.get("sector") or "") if ch in "123456"), None)
        if sector is None:
            # Customer didn't fill in a sector. Per the user's rule, assign one
            # 1-6 — deterministically from the order number, so draft rebuilds
            # never reshuffle it (preview, payload and export always agree).
            key = str(order.get("order_number") or order.get("id") or "")
            sector = str(1 + zlib.crc32(key.encode()) % 6)
        city = f"Sector {sector}"
    return address, city, state, country


def build_preview(repo: Repo, order_id: int) -> InvoicePreview:
    order = repo.get_order(order_id)
    if not order:
        raise ValueError(f"Order {order_id} not found")
    raw = json.loads(order["raw_json"])
    # Pick VAT by destination country, falling back to the Settings "Default VAT"
    # when the ship country isn't in COUNTRY_VAT. A mapping's own VAT still wins
    # on a per-line basis below.
    country_vat = _vat_for_country(order.get("ship_country"), repo.default_vat())

    # Buyer address for the INVOICE: the customer's billing address
    # (invoiceAddress), with the shipment address only as fallback. They differ
    # on real orders, and the Bucharest `sector` exists only on invoiceAddress.
    bill_address, bill_city, bill_state, bill_country = _resolve_billing_address(raw, order)

    lines: list[InvoicePreviewLine] = []
    total_gross = 0.0
    all_mapped = True
    currency = order.get("currency") or raw.get("currencyCode") or repo.invoice_currency()

    for item in _order_lines(raw):
        # Trendyol order lines: `sku` holds the actual GTIN/barcode; `productCode` is the
        # numeric listing ID (== our product_main_id); `stockCode` / `merchantSku` are often
        # the literal placeholder "merchantSku" and must NOT be treated as a real stock code.
        barcode = item.get("sku") or item.get("barcode")
        stock_code = item.get("stockCode") or item.get("merchantSku")
        product_main_id = item.get("productCode") or item.get("contentId") or item.get("productMainId")
        order_qty = max(int(item.get("quantity") or 1), 1)
        title = item.get("productName") or item.get("title") or "(untitled)"

        # Trendyol's pricing fields per line:
        #   price            — per-unit gross (post-discount), when present
        #   amount           — line total gross (post-discount), pre-VAT split
        #   lineGrossAmount  — same as amount in current API responses
        #   discount         — line-level discount amount (total, not per-unit)
        # Trendyol-funded portion (totalTyDiscount / tyDiscount) is NOT subtracted from
        # the customer-facing price; it's a post-hoc reimbursement to the seller.
        line_total_gross_raw = _f(item.get("amount")) or _f(item.get("lineGrossAmount")) or 0.0
        per_unit_price = _f(item.get("price"))
        if per_unit_price is None and order_qty > 0:
            per_unit_price = line_total_gross_raw / order_qty
        per_unit_price = per_unit_price or 0.0

        # Customer-borne discount only — exclude TY-covered amounts.
        line_discount_total = _line_seller_discount(item)
        discount_per_trendyol_unit = (line_discount_total / order_qty) if order_qty > 0 else 0.0

        mappings = repo.resolve_line_mappings(barcode, stock_code, product_main_id)
        is_mapped = bool(mappings)
        if not is_mapped:
            all_mapped = False
            # Unmapped: a placeholder line so the UI can show what's blocking.
            lines.append(InvoicePreviewLine(
                listing_title=title,
                barcode=barcode,
                mapped_smartbill_name=None,
                mapped_smartbill_code=None,
                quantity=order_qty,
                list_unit_price_gross=round(per_unit_price + discount_per_trendyol_unit, 2),
                discount_per_unit=round(discount_per_trendyol_unit, 2),
                unit_price_gross=round(per_unit_price, 2),
                vat_percent=country_vat,
                line_total_gross=round(per_unit_price * order_qty, 2),
                is_mapped=False,
                reason="Anunțul nu e mapat.",
            ))
            continue

        # Customer-paid totals for this Trendyol order line.
        customer_paid_total = round(per_unit_price * order_qty, 2)
        customer_discount_total = round(line_discount_total, 2)

        # Weights for splitting across N SmartBill components: catalogue price × buc
        # per row. When any of them has no price in SmartBill, all get an equal share —
        # otherwise the ones without a price would be invoiced at 0.
        units = [max(1, int(m.get("units_per_listing") or 1)) for m in mappings]
        by_price = [float(m.get("price_gross") or 0.0) * buc for m, buc in zip(mappings, units)]
        if min(by_price) <= 0:
            by_price = [1.0] * len(mappings)
        weights = list(zip(mappings, units, by_price))
        weights_total = sum(by_price)

        distributed_total = 0.0
        distributed_disc = 0.0
        for i, (m, buc, w) in enumerate(weights):
            is_last = (i == len(weights) - 1)
            if is_last:
                line_share = round(customer_paid_total - distributed_total, 2)
                disc_share = round(customer_discount_total - distributed_disc, 2)
            else:
                ratio = w / weights_total
                line_share = round(customer_paid_total * ratio, 2)
                disc_share = round(customer_discount_total * ratio, 2)
                distributed_total += line_share
                distributed_disc += disc_share

            invoice_qty = order_qty * buc
            if invoice_qty <= 0:
                invoice_qty = 1
            # Work in whole bani. A line total that doesn't divide by the quantity
            # (76.70 / 4 = 19.175) has no exact 2-decimal unit price, and rounding
            # the unit price then multiplying back drifts the total over OR under.
            # So round the LIST unit price UP and let the discount — sent to SmartBill
            # as one line-level amount — absorb the remainder:
            # list × qty − discount == line_share exactly, and discount stays ≥ 0.
            paid_cents = round(line_share * 100)
            list_total_cents = paid_cents + max(round(disc_share * 100), 0)
            list_unit_cents = -(-list_total_cents // invoice_qty)
            disc_line_cents = list_unit_cents * invoice_qty - paid_cents

            unit_price_gross = round(line_share / invoice_qty, 2)
            # Unrounded on purpose: the SmartBill payload multiplies it back by qty
            # and rounds to 2 decimals, which must land exactly on disc_line_cents.
            discount_per_unit = disc_line_cents / 100 / invoice_qty
            list_unit_price_gross = list_unit_cents / 100

            override = m.get("override_vat")
            vat = float(override) if override is not None else country_vat

            line_total = paid_cents / 100
            total_gross += line_total
            lines.append(InvoicePreviewLine(
                listing_title=title,
                barcode=barcode,
                mapped_smartbill_name=m.get("name"),
                mapped_smartbill_code=m.get("code"),
                quantity=invoice_qty,
                list_unit_price_gross=list_unit_price_gross,
                discount_per_unit=discount_per_unit,
                unit_price_gross=unit_price_gross,
                vat_percent=vat,
                line_total_gross=line_total,
                is_mapped=True,
                measuring_unit=m.get("measuring_unit"),
                is_service=bool(m.get("is_service")),
            ))

    shipping_amount = _detect_shipping(raw)
    total_gross = round(total_gross + shipping_amount, 2)

    return InvoicePreview(
        order_id=order["id"],
        order_number=order["order_number"],
        order_status=order.get("status"),
        order_date=order.get("order_date"),
        buyer_name=order["buyer_name"] or "Client Trendyol",
        buyer_email=order["buyer_email"],
        ship_address=bill_address,
        ship_city=bill_city,
        ship_state=bill_state,
        ship_country=bill_country,
        currency=currency,
        lines=lines,
        shipping_amount=shipping_amount,
        shipping_vat=country_vat,
        total_gross=total_gross,
        all_mapped=all_mapped and len(lines) > 0,
    )


def _line_seller_discount(item: dict[str, Any]) -> float:
    """
    Customer-facing discount on this line, excluding any portion Trendyol covers.
    Trendyol API uses `discount` for the total discount and `tyDiscount` /
    `totalTyDiscount` for the part Trendyol funded; the seller-borne portion is the
    difference. If both are absent, fall back to 0.
    """
    total_disc = _f(item.get("discount")) or _f(item.get("lineTotalDiscount")) or 0.0
    ty_disc = _f(item.get("tyDiscount")) or _f(item.get("totalTyDiscount")) or 0.0
    return max(0.0, total_disc - ty_disc)


def _detect_shipping(raw: dict[str, Any]) -> float:
    """
    Trendyol generally rolls shipping into line prices for the customer. If a
    separate shipping/cargo charge is present in the order payload, return it so
    we can list it explicitly on the invoice. Otherwise return 0.0.
    """
    for key in ("cargoFee", "shippingPrice", "deliveryPrice", "shippingAmount", "cargoPrice"):
        v = _f(raw.get(key))
        if v and v > 0:
            return round(v, 2)
    return 0.0


def auto_create_local_invoices(repo: Repo) -> tuple[int, int]:
    """
    For every pending order with all lines mapped AND a dispatched status
    (Shipped, AtCollectionPoint, Delivered, UnDelivered, Returned — see
    INVOICEABLE_TRENDYOL_STATUSES), create a LOCAL invoice (no SmartBill POST) using
    SmartBill product names/codes/VAT in place of the raw Trendyol line data.

    Earlier statuses (Created, Picking, ...) are skipped — the order may still be
    cancelled before shipping, and we don't want to issue invoices we'd have to
    credit-note immediately. Settings → "Facturează comenzile cu orice status"
    lifts that: every status except Cancelled, UnPacked (a split order's dead
    original package) and Awaiting (payment not yet confirmed) is invoiced
    (is_invoiceable_status).
    Returns (created, still_pending).
    """
    log = get_app_logger()
    created = 0
    still_pending = 0
    all_statuses = repo.invoice_all_statuses()
    for o in repo.list_orders(state=InvoiceState.PENDING.value):
        status = (o.get("status") or "").strip()
        if not is_invoiceable_status(status, all_statuses):
            still_pending += 1
            continue
        # Skip orders that already have a Trendyol-side invoice link (someone else
        # — by hand in SmartBill, another app, a prior install — already invoiced
        # this). We only push our own link for orders that have an invoice row, so
        # a link on a still-PENDING order is by definition external.
        if (o.get("tr_invoice_link") or "").strip():
            log.info("auto-invoice: skipping order %s — externally invoiced (link=%s)",
                     o.get("order_number"), o.get("tr_invoice_link"))
            still_pending += 1
            continue
        try:
            preview = build_preview(repo, o["id"])
        except Exception as e:
            log.error("auto-invoice: build_preview failed for order %s: %s\n%s",
                      o.get("order_number"), e, traceback.format_exc())
            still_pending += 1
            continue
        if not preview.all_mapped:
            still_pending += 1
            continue
        try:
            _save_local_invoice(repo, preview)
            created += 1
        except Exception as e:
            log.error("auto-invoice: save failed for order %s: %s\n%s",
                      o.get("order_number"), e, traceback.format_exc())
            still_pending += 1
    return created, still_pending


def refresh_local_drafts(repo: Repo) -> int:
    """
    Rebuild content + total for LOCAL drafts (not sent yet) whose inputs
    changed since they were built — order content updated, mappings edited, or
    the builder logic itself revised (BUILDER_REV). Unchanged drafts are skipped
    via a pure-SQL build_sig comparison, so the steady-state cost per poll tick
    is one indexed query, not N× build_preview.
    Rows already sent to SmartBill are never touched.
    Returns the number of drafts actually rewritten.
    """
    log = get_app_logger()
    mappings_rev = repo.mappings_rev()
    stale = repo.list_stale_drafts(BUILDER_REV, mappings_rev)
    if not stale:
        return 0
    log.info("refresh-local-drafts: %d stale draft(s) to rebuild", len(stale))
    refreshed = 0
    for inv in stale:
        try:
            preview = build_preview(repo, inv["order_id"])
        except Exception as e:
            log.warning("refresh-local-drafts: build_preview failed for invoice %s: %s",
                        inv.get("number"), e)
            continue
        if not preview.all_mapped:
            # Order has become unmappable since the draft was written — we can't
            # rebuild lines/totals, so leave those (and last_send_error) alone for
            # triage. But the buyer ADDRESS needs no mappings: patch just the
            # buyer block so address fixes (e.g. a corrected județ)
            # reach every unsent draft. build_sig stays stale on purpose — once
            # the mappings are repaired, the full rebuild still happens.
            if repo.patch_draft_buyer(inv["id"], _buyer(preview)):
                log.info("refresh-local-drafts: patched buyer block only for "
                         "invoice %s (order not fully mapped)", inv.get("number"))
                refreshed += 1
            continue
        series = repo.series_for_country(preview.ship_country)
        if repo.refresh_local_draft(
            invoice_id=inv["id"],
            series=series,
            total=preview.total_gross,
            currency=preview.currency,
            draft=invoice_record(preview, series, inv.get("number") or "", _order_day(preview)),
            build_sig=_build_sig(repo, inv.get("order_fetched_at")),
        ):
            refreshed += 1
    return refreshed


def _save_local_invoice(repo: Repo, preview: InvoicePreview) -> None:
    number = _next_local_number(repo, datetime.now())
    series = repo.series_for_country(preview.ship_country)
    order_row = repo.get_order(preview.order_id) or {}
    repo.record_draft(
        order_id=preview.order_id,
        series=series,
        number=number,
        total=preview.total_gross,
        currency=preview.currency,
        draft=invoice_record(preview, series, number, _order_day(preview)),
        build_sig=_build_sig(repo, order_row.get("fetched_at")),
    )


def _order_day(preview: InvoicePreview) -> date:
    """A draft shows the Trendyol order date as its date; "today" for orders without one.
    (What SmartBill issues always has the date of the day it's sent.)"""
    try:
        # order_date is stored as ISO-8601 UTC (see sync._ms_to_iso).
        return datetime.fromisoformat((preview.order_date or "").replace("Z", "+00:00")).date()
    except ValueError:
        return date.today()


def _next_local_number(repo: Repo, now: datetime) -> str:
    date_part = now.strftime("%Y%m%d")
    seq = repo.next_local_invoice_seq(date_part)
    return f"LOC-{date_part}-{seq:04d}"


def _buyer(preview: InvoicePreview) -> dict[str, Any]:
    return {
        "name": preview.buyer_name,
        "email": preview.buyer_email,
        "address": preview.ship_address,
        "city": preview.ship_city,
        "state": preview.ship_state,
        "country": preview.ship_country,
    }


def invoice_record(preview: InvoicePreview, series: str, number: str, day: date) -> dict[str, Any]:
    """What the invoices table keeps of an invoice, for the details window and the export."""
    return {
        "issue_date": day.isoformat(),
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "series": series,
        "number": number,
        "order_number": preview.order_number,
        "order_status": preview.order_status,
        "buyer": _buyer(preview),
        "currency": preview.currency,
        "shipping_amount": preview.shipping_amount,
        "shipping_vat": preview.shipping_vat,
        "total_gross": preview.total_gross,
        "lines": [
            {
                "original_title": l.listing_title,
                "original_barcode": l.barcode,
                "smartbill_name": l.mapped_smartbill_name,
                "smartbill_code": l.mapped_smartbill_code,
                "quantity": l.quantity,
                "list_unit_price_gross": l.list_unit_price_gross,
                "discount_per_unit": l.discount_per_unit,
                "unit_price_gross": l.unit_price_gross,
                "vat_percent": l.vat_percent,
                "line_total_gross": l.line_total_gross,
            }
            for l in preview.lines
        ],
    }


# SmartBill prints the country as text on the invoice.
_COUNTRY_NAMES: dict[str, str] = {
    "RO": "Romania",
    "BG": "Bulgaria",
    "GR": "Grecia",
    "HU": "Ungaria",
    "HR": "Croatia",
}

# What e-Factura wants as CNP for a private customer who didn't give one.
_NO_CNP = "0000000000000"

# Unit for lines whose product has none in SmartBill.
_DEFAULT_UNIT = "buc"

# With "Folosește cod produs" on, SmartBill refuses lines without a code.
SHIPPING_CODE = "SHIPPING"
_DISCOUNT_CODE = "DISCOUNT"


def build_smartbill_payload(repo: Repo, preview: InvoicePreview, client: SmartBillClient,
                            use_stock: bool, warehouses: dict[int, str]) -> dict[str, Any]:
    """
    The body of a POST /invoice/v2 for this order. `warehouses` says which gestiune each
    line comes from, by its position in preview.lines.
    """
    series = repo.series_for_country(preview.ship_country)
    if not series:
        raise RuntimeError(
            f"Nu este aleasă o serie de facturi pentru țara {preview.ship_country or '?'}. "
            "Alege-o în Setări, apoi reîncearcă.")

    products: list[dict[str, Any]] = []
    for i, l in enumerate(preview.lines):
        vat = {
            "isTaxIncluded": True,
            "taxName": _vat_name(client, l.vat_percent),
            "taxPercentage": l.vat_percent,
        }
        unit = l.measuring_unit or _DEFAULT_UNIT
        line: dict[str, Any] = {
            "name": l.mapped_smartbill_name or l.listing_title,
            # Keep the name SmartBill has. Without this it would be overwritten there by
            # ours, which is as old as the last product sync.
            "useSBProductName": True,
            "measuringUnitName": unit,
            "quantity": l.quantity,
            "price": l.list_unit_price_gross,
            "currency": preview.currency,
            **vat,
        }
        if l.mapped_smartbill_code:
            line["code"] = l.mapped_smartbill_code
        if l.is_service:
            line["isService"] = True
        if i in warehouses:
            line["warehouseName"] = warehouses[i]
        products.append(line)

        # A discount is a line of its own, applied to the `numberOfItems` lines before it.
        # SmartBill silently ignores one without numberOfItems, and ADDS a positive value.
        discount = round(l.discount_per_unit * l.quantity, 2)
        if discount > 0:
            products.append({
                "name": "Discount",
                "code": _DISCOUNT_CODE,
                "isDiscount": True,
                "numberOfItems": 1,
                "discountType": 1,
                "discountValue": -discount,
                "measuringUnitName": unit,
                "currency": preview.currency,
                **vat,
            })

    if preview.shipping_amount > 0:
        products.append({
            "name": "Transport",
            "code": SHIPPING_CODE,
            "isService": True,
            "measuringUnitName": _DEFAULT_UNIT,
            "quantity": 1,
            "price": preview.shipping_amount,
            "currency": preview.currency,
            "isTaxIncluded": True,
            "taxName": _vat_name(client, preview.shipping_vat),
            "taxPercentage": preview.shipping_vat,
        })

    return {
        "companyVatCode": repo.smartbill_cif(),
        "client": _client_block(preview),
        "issueDate": date.today().isoformat(),
        "seriesName": series,
        "language": repo.invoice_language(),
        "currency": preview.currency,
        "useStock": use_stock,
        "products": products,
        "mentions": f"Trendyol order {preview.order_number}",
    }


def _client_block(preview: InvoicePreview) -> dict[str, Any]:
    country = (preview.ship_country or "").strip().upper()
    county = preview.ship_state or ""
    if country == "RO":
        county = without_diacritics(county)  # the way SmartBill has them: "Bucuresti"
    block = {
        "name": preview.buyer_name,
        "address": preview.ship_address or "",
        "city": preview.ship_city or "",
        "county": county,
        "country": _COUNTRY_NAMES.get(country, country),
    }
    if country == "RO":
        block["vatCode"] = _NO_CNP
    if preview.buyer_email:
        block["email"] = preview.buyer_email
    return block


def _vat_name(client: SmartBillClient, percent: float) -> str:
    """The name the account has for a VAT rate; SmartBill wants it next to the percentage."""
    for rate in client.vat_rates():
        if not rate.get("isReverseCharge") and abs(float(rate.get("percentage") or 0) - percent) < 0.01:
            return str(rate["name"])
    raise RuntimeError(
        f"Cota TVA {percent:g}% nu există în SmartBill. Adaug-o acolo "
        f"(Configurare → Cote TVA), apoi reîncearcă.")


# The poller and a send in progress may both want to notify Trendyol of the same invoice.
_notify_lock = threading.Lock()


def notify_trendyol_of_invoice(repo: Repo, invoice_id: int) -> None:
    """
    POST the SmartBill invoice link back to Trendyol, so the customer can download the PDF
    from their Trendyol account.

    Idempotent: if `trendyol_link_sent_at` is already set, returns without re-POSTing.
    When that fails: stamps `trendyol_link_error` and re-raises.
    """
    with _notify_lock:
        inv = repo.get_invoice(invoice_id)
        if not inv:
            raise RuntimeError(f"Factura {invoice_id} nu mai există.")
        if inv.get("trendyol_link_sent_at"):
            get_app_logger().info("notify-trendyol: invoice %s already notified, skipping", invoice_id)
            return
        if not inv.get("smartbill_sent_at"):
            raise RuntimeError("Factura nu a fost încă trimisă la SmartBill.")
        if not inv.get("smartbill_link"):
            raise RuntimeError("Factura nu are link, deci Trendyol nu poate fi notificat. "
                               "Descarcă PDF-ul din SmartBill și încarcă-l manual în Trendyol.")
        try:
            _post_link_to_trendyol(repo, inv)
        except Exception as e:
            get_app_logger().error("notify-trendyol: invoice %s failed: %s", invoice_id, e)
            repo.record_invoice_trendyol_link_error(invoice_id, str(e))
            raise
        repo.mark_invoice_trendyol_link_sent(invoice_id)


def _post_link_to_trendyol(repo: Repo, inv: dict[str, Any]) -> None:
    order = repo.get_order(inv["order_id"])
    raw = json.loads(order["raw_json"])
    shipment_package_id = raw.get("shipmentPackageId") or raw.get("id")
    if not shipment_package_id:
        raise RuntimeError("Comanda Trendyol nu are shipmentPackageId, deci nu poate fi notificată.")
    build_trendyol_client(repo).send_invoice_link(
        invoice_link=inv["smartbill_link"],
        shipment_package_id=shipment_package_id,
        invoice_number=f"{inv['series']} {inv['number']}".strip(),
        invoice_date_ms=_to_epoch_ms(inv["smartbill_sent_at"]),
        currency=inv.get("currency") or order.get("currency") or "RON",
    )


def _to_epoch_ms(iso_string: str) -> int:
    return int(datetime.fromisoformat(iso_string).timestamp() * 1000)


def auto_notify_trendyol_pending(repo: Repo) -> tuple[int, int]:
    """Retry Trendyol notification for every SmartBill-sent invoice that hasn't yet
    been pushed to Trendyol. Called from the poll loop."""
    log = get_app_logger()
    sent = 0
    failed = 0
    for inv in repo.list_invoices():
        if not inv.get("smartbill_sent_at") or inv.get("trendyol_link_sent_at"):
            continue
        if not inv.get("smartbill_link"):
            continue  # issued, but its link got lost: there's nothing to push
        try:
            notify_trendyol_of_invoice(repo, inv["id"])
            sent += 1
        except Exception as e:
            log.error("auto-notify-trendyol: invoice %s failed: %s", inv.get("number"), e)
            failed += 1
    return sent, failed


def _order_lines(raw: dict[str, Any]) -> list[dict[str, Any]]:
    lines = raw.get("lines") or raw.get("orderLines") or raw.get("packages") or []
    if isinstance(lines, list) and lines and "lines" in (lines[0] or {}):
        flat = []
        for pkg in lines:
            flat.extend(pkg.get("lines") or [])
        return flat
    return lines or []


def _f(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
