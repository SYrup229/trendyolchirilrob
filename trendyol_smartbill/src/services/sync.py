from dataclasses import dataclass
from typing import Any, Callable

from src.api.smartbill import SmartBillClient
from src.api.trendyol import TrendyolClient
from src.storage.repo import Repo


def build_smartbill_client(repo: Repo) -> SmartBillClient:
    email = repo.smartbill_email()
    token = repo.smartbill_token()
    token_v3 = repo.smartbill_token_v3()
    cif = repo.smartbill_cif()
    if not (email and token and token_v3 and cif):
        raise RuntimeError("Datele de conectare la SmartBill nu sunt complete.")
    return SmartBillClient(email=email, token=token, token_v3=token_v3, cif=cif)


@dataclass
class SmartBillAccount:
    """What a SmartBill account has configured, for the user to choose from."""
    series: list[str]          # invoice series
    warehouses: list[str]      # gestiuni
    vat_percents: list[float]


def read_smartbill_account(client: SmartBillClient) -> SmartBillAccount:
    """Reads through both APIs, so it also proves that every connection detail is right."""
    return SmartBillAccount(
        series=[str(s["name"]) for s in client.list_series() if s.get("name")],
        warehouses=[str(w["name"]) for w in client.list_warehouses() if w.get("name")],
        vat_percents=sorted({
            float(r.get("percentage") or 0) for r in client.vat_rates()
            if not r.get("isReverseCharge")
        }, reverse=True),
    )


def build_trendyol_client(repo: Repo) -> TrendyolClient:
    base_url = repo.trendyol_base_url()
    seller_id = repo.trendyol_seller_id()
    api_key = repo.trendyol_api_key()
    api_secret = repo.trendyol_api_secret()
    integration_ref = repo.trendyol_integration_ref()
    if not (base_url and seller_id and api_key and api_secret):
        raise RuntimeError("Datele de conectare la Trendyol nu sunt complete.")
    return TrendyolClient(
        base_url=base_url, seller_id=seller_id, api_key=api_key, api_secret=api_secret,
        integration_ref=integration_ref,
    )


def sync_smartbill_products(repo: Repo, progress: Callable[[str], None] | None = None) -> int:
    if progress: progress("Preiau produsele din SmartBill…")
    products = build_smartbill_client(repo).list_products()
    if progress: progress(f"Salvez {len(products)} produse SmartBill…")
    saved = repo.save_smartbill_products(products)
    repo.set_setting("synced_cif", repo.smartbill_cif() or "")
    return saved


def sync_trendyol_listings(repo: Repo, progress: Callable[[str], None] | None = None) -> int:
    """
    Discover Trendyol listings from the seller's order history.

    Trendyol International's /product/sellers/{id}/products endpoint is empty for many
    international sellers, but /order/sellers/{id}/v2/orders returns everything sold with
    full line metadata (productCode, sku, stockCode, productName). We build the listing
    catalog from there, upserting by stable keys so mappings survive re-syncs.

    Walks the orders endpoint in fixed WEEKLY windows for the past 24 months — without
    explicit date ranges, Trendyol caps the result set to the last 7 days,
    and even with explicit dates it SILENTLY truncates ranges much over a week (a
    30-day window measured ~30% order loss), so the slices must stay small.
    """
    if progress: progress("Mă conectez la Trendyol…")
    client = build_trendyol_client(repo)
    if progress: progress("Caut anunțuri în comenzile din ultimele 24 de luni…")

    seen: dict[str, dict[str, Any]] = {}
    order_count = 0
    for raw in client.iter_orders_extended(months_back=24, window_days=7):
        order_count += 1
        if progress and order_count % 200 == 0:
            progress(f"{order_count} comenzi parcurse, {len(seen)} anunțuri găsite până acum…\n"
                     "Pot apărea pauze de până la un minut (limita Trendyol).")
        for line in _raw_order_lines(raw):
            key = str(line.get("productCode") or line.get("contentId") or line.get("sku") or line.get("stockCode") or "").strip()
            if not key or key in seen:
                continue
            seen[key] = {
                "productMainId": str(line.get("productCode") or line.get("contentId") or "") or None,
                "barcode": str(line.get("sku") or "") or None,
                "stockCode": str(line.get("stockCode") or line.get("merchantSku") or "") or None,
                "title": line.get("productName") or "(untitled)",
                "brand": line.get("brand"),
                "listPrice": line.get("price") or line.get("amount"),
                "salePrice": line.get("price") or line.get("amount"),
                "currencyType": raw.get("currencyCode") or raw.get("currency"),
            }

    if progress: progress(f"Salvez {len(seen)} anunțuri…")
    return repo.upsert_trendyol_listings(seen.values())


def _raw_order_lines(raw: dict[str, Any]) -> list[dict[str, Any]]:
    lines = raw.get("lines") or raw.get("orderLines") or []
    if not lines:
        packages = raw.get("packages") or []
        for pkg in packages:
            lines.extend(pkg.get("lines") or [])
    return lines


def fetch_and_store_orders(repo: Repo, status: str | None = None) -> int:
    client = build_trendyol_client(repo)
    orders = client.list_orders(status=status)
    stored = 0
    # Also collect listings inline so the catalog auto-grows with new sales —
    # the alternative ("only the manual Settings → Re-sync touches listings")
    # left top-selling new products invisible until a manual re-sync.
    new_listings: dict[str, dict[str, Any]] = {}
    for raw in orders:
        normalized = _normalize_order(raw)
        if not normalized:
            continue
        repo.upsert_order(normalized)
        stored += 1
        for line in _raw_order_lines(raw):
            key = str(line.get("productCode") or line.get("contentId")
                      or line.get("sku") or line.get("stockCode") or "").strip()
            if not key or key in new_listings:
                continue
            new_listings[key] = {
                "productMainId": str(line.get("productCode") or line.get("contentId") or "") or None,
                "barcode": str(line.get("sku") or "") or None,
                "stockCode": str(line.get("stockCode") or line.get("merchantSku") or "") or None,
                "title": line.get("productName") or "(untitled)",
                "brand": line.get("brand"),
                "listPrice": line.get("price") or line.get("amount"),
                "salePrice": line.get("price") or line.get("amount"),
                "currencyType": raw.get("currencyCode") or raw.get("currency"),
            }
    if new_listings:
        # upsert is idempotent and FK-preserving — existing rows keep their id so
        # mappings tied to them survive.
        repo.upsert_trendyol_listings(new_listings.values())
    return stored


def _normalize_order(raw: dict[str, Any]) -> dict[str, Any] | None:
    order_number = raw.get("orderNumber") or raw.get("orderId")
    if not order_number:
        return None
    addr = raw.get("shipmentAddress") or raw.get("invoiceAddress") or {}
    customer_first = raw.get("customerFirstName") or addr.get("firstName") or ""
    customer_last = raw.get("customerLastName") or addr.get("lastName") or ""
    buyer_name = (f"{customer_first} {customer_last}").strip() or raw.get("customerEmail") or "Client Trendyol"
    return {
        # One row per shipment package: split orders produce several packages
        # sharing the orderNumber, each with its own status/lines/invoice.
        "package_id": str(raw.get("id") or order_number),
        "order_number": str(order_number),
        "status": raw.get("status") or raw.get("shipmentPackageStatus") or "Unknown",
        "buyer_name": buyer_name,
        "buyer_email": raw.get("customerEmail"),
        "ship_address": " ".join(filter(None, [addr.get("address1"), addr.get("address2")])) or None,
        "ship_city": addr.get("city"),
        "ship_country": addr.get("countryCode") or addr.get("country"),
        "currency": raw.get("currencyCode") or raw.get("currency"),
        "total_amount": raw.get("totalPrice") or raw.get("grossAmount"),
        "order_date": _ms_to_iso(raw.get("orderDate")),
        # External invoice attached to the order on Trendyol's side — captured every
        # poll, used by the Invoices tab to hide externally-issued invoices and by
        # auto_create_local_invoices to avoid double-issuing.
        "tr_invoice_link": raw.get("invoiceLink") or None,
        "tr_invoice_link_date_ms": raw.get("invoiceLinkSentDate"),
        "tr_invoice_number": raw.get("invoiceNumber") or None,
        "raw": raw,
    }


def _ms_to_iso(ms: Any) -> str | None:
    if not ms:
        return None
    try:
        from datetime import datetime, timezone
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return None
