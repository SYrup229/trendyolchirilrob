import json
from datetime import datetime, timezone
from typing import Any, Iterable

from src.config import (
    DEFAULT_INVOICE_CURRENCY,
    DEFAULT_INVOICE_LANGUAGE,
    DEFAULT_POLL_SECONDS,
    DEFAULT_VAT_PERCENT,
)
from src.domain.order_status import InvoiceState
from src.storage.db import get_conn, tx
from src.storage import credentials


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SETUP_KEY = "setup_complete"

# Countries that can have their own invoice series; SERIES_OTHER covers all the rest.
SERIES_COUNTRIES = ("RO", "BG", "GR", "HU", "HR")
SERIES_OTHER = "OTHER"

# An invoice nobody has started sending, so still free to be rebuilt or dropped. One with a
# send in doubt is not: its attempt is all we know about an invoice that may exist.
_UNTOUCHED = "smartbill_sent_at IS NULL AND send_attempt IS NULL"


class Repo:
    # ---------- settings ----------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = get_conn().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with tx() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def is_setup_complete(self) -> bool:
        return self.get_setting(SETUP_KEY) == "1"

    def mark_setup_complete(self) -> None:
        self.set_setting(SETUP_KEY, "1")

    # ---------- configured values ----------
    def poll_seconds(self) -> int:
        return int(self.get_setting("poll_seconds", str(DEFAULT_POLL_SECONDS)))

    def default_vat(self) -> float:
        return float(self.get_setting("default_vat", str(DEFAULT_VAT_PERCENT)))

    def own_series(self, country: str) -> str:
        """What Settings has for exactly this entry (a SERIES_COUNTRIES code or
        SERIES_OTHER); "" when nothing was chosen."""
        return self.get_setting(f"series_{country}") or ""

    def series_for_country(self, country: str | None) -> str:
        """The SmartBill series an invoice to `country` goes on: the country's own one, else
        the one for "alte țări"; "" when neither was chosen in Settings."""
        code = (country or "").strip().upper()
        own = self.own_series(code) if code in SERIES_COUNTRIES else ""
        return own or self.own_series(SERIES_OTHER)

    def invoice_language(self) -> str:
        return self.get_setting("invoice_language", DEFAULT_INVOICE_LANGUAGE)

    def invoice_currency(self) -> str:
        return self.get_setting("invoice_currency", DEFAULT_INVOICE_CURRENCY)

    def trendyol_base_url(self) -> str | None:
        return self.get_setting("trendyol_base_url")

    def trendyol_seller_id(self) -> str | None:
        return self.get_setting("trendyol_seller_id")

    def trendyol_integration_ref(self) -> str | None:
        return self.get_setting("trendyol_integration_ref")

    def smartbill_email(self) -> str | None:
        return self.get_setting("smartbill_email")

    def smartbill_cif(self) -> str | None:
        return self.get_setting("smartbill_cif")

    def smartbill_warehouse(self) -> str:
        """The gestiune stock is taken from; "" = wherever the product has stock."""
        return self.get_setting("smartbill_warehouse") or ""

    def smartbill_dry_run(self) -> bool:
        return self.get_setting("smartbill_dry_run", "0") == "1"

    def invoice_all_statuses(self) -> bool:
        """Settings → "Facturează comenzile cu orice status" (off by default)."""
        return self.get_setting("invoice_all_statuses", "0") == "1"

    def send_without_stock(self) -> bool:
        """Settings → "Trimite facturile și fără stoc în SmartBill" (off by default)."""
        return self.get_setting("send_without_stock", "0") == "1"

    # ---------- secrets ----------
    def set_trendyol_api_key(self, value: str) -> None: credentials.set_secret("trendyol_api_key", value)
    def set_trendyol_api_secret(self, value: str) -> None: credentials.set_secret("trendyol_api_secret", value)
    def set_smartbill_token(self, value: str) -> None: credentials.set_secret("smartbill_token", value)
    def set_smartbill_token_v3(self, value: str) -> None: credentials.set_secret("smartbill_token_v3", value)

    def trendyol_api_key(self) -> str | None: return credentials.get_secret("trendyol_api_key")
    def trendyol_api_secret(self) -> str | None: return credentials.get_secret("trendyol_api_secret")
    def smartbill_token(self) -> str | None: return credentials.get_secret("smartbill_token")
    def smartbill_token_v3(self) -> str | None: return credentials.get_secret("smartbill_token_v3")

    # ---------- smartbill products ----------
    def save_smartbill_products(self, products: Iterable[dict[str, Any]]) -> int:
        """
        Store the COMPLETE product list of the SmartBill account (API V3 shape). Products
        are matched by SmartBill's own id, so mappings survive renames and code changes.
        A product that no longer exists in SmartBill goes away too, unless it's mapped.
        """
        now = _now()
        seen: list[tuple[str]] = []
        with tx() as conn:
            for p in products:
                price = _to_float(p.get("price")) or 0.0
                if not p.get("isVatIncluded"):
                    price *= 1 + (_to_float(p.get("vatPercentage")) or 0.0) / 100
                conn.execute(
                    "INSERT INTO smartbill_products(smartbill_id, code, name, measuring_unit, "
                    "  is_service, price_gross, raw_json, synced_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(smartbill_id) DO UPDATE SET code = excluded.code, "
                    "  name = excluded.name, measuring_unit = excluded.measuring_unit, "
                    "  is_service = excluded.is_service, price_gross = excluded.price_gross, "
                    "  raw_json = excluded.raw_json, synced_at = excluded.synced_at",
                    (
                        str(p["id"]),
                        (p.get("code") or "").strip() or None,
                        p.get("name") or "(fără nume)",
                        p.get("measuringUnitName") or None,
                        1 if p.get("isService") else 0,
                        round(price, 4),
                        json.dumps(p, ensure_ascii=False),
                        now,
                    ),
                )
                seen.append((str(p["id"]),))
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS _seen(id TEXT PRIMARY KEY)")
            conn.execute("DELETE FROM _seen")
            conn.executemany("INSERT OR IGNORE INTO _seen(id) VALUES(?)", seen)
            conn.execute(
                "DELETE FROM smartbill_products "
                "WHERE smartbill_id NOT IN (SELECT id FROM _seen) "
                "  AND id NOT IN (SELECT smartbill_product_id FROM variant_mappings) "
                "  AND id NOT IN (SELECT smartbill_product_id FROM bundle_mappings)"
            )
            # Drafts carry the product's name, code and unit: have them rebuilt.
            self._bump_mappings_rev(conn)
        return len(seen)

    def list_smartbill_products(self, search: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM smartbill_products"
        params: list[Any] = []
        if search:
            q += " WHERE name LIKE ? OR code LIKE ?"
            like = f"%{search}%"
            params.extend([like, like])
        q += " ORDER BY name COLLATE NOCASE"
        return [dict(r) for r in get_conn().execute(q, params).fetchall()]

    def has_smartbill_products(self) -> bool:
        return get_conn().execute("SELECT 1 FROM smartbill_products LIMIT 1").fetchone() is not None

    # ---------- trendyol listings ----------
    def upsert_trendyol_listings(self, listings: Iterable[dict[str, Any]]) -> int:
        """Upsert listings by stable key (product_main_id first, else barcode).
        Existing rows keep their id so mappings survive re-syncs."""
        now = _now()
        written = 0
        with tx() as conn:
            for l in listings:
                product_main_id = l.get("productMainId") or None
                barcode = l.get("barcode") or None
                stock_code = l.get("stockCode") or None

                existing = None
                if product_main_id:
                    existing = conn.execute(
                        "SELECT id FROM trendyol_listings WHERE product_main_id = ? LIMIT 1",
                        (str(product_main_id),),
                    ).fetchone()
                if not existing and barcode:
                    existing = conn.execute(
                        "SELECT id FROM trendyol_listings WHERE barcode = ? LIMIT 1",
                        (str(barcode),),
                    ).fetchone()

                payload = (
                    str(barcode) if barcode else None,
                    str(stock_code) if stock_code else None,
                    str(product_main_id) if product_main_id else None,
                    l.get("title") or l.get("productName") or "(untitled)",
                    l.get("brand"),
                    _to_float(l.get("listPrice")),
                    _to_float(l.get("salePrice")),
                    l.get("currencyType") or l.get("currency"),
                    json.dumps(l, ensure_ascii=False),
                    now,
                )
                if existing:
                    conn.execute(
                        "UPDATE trendyol_listings SET barcode=?, stock_code=?, product_main_id=?, "
                        "title=?, brand=?, list_price=?, sale_price=?, currency=?, raw_json=?, synced_at=? "
                        "WHERE id=?",
                        payload + (existing["id"],),
                    )
                else:
                    conn.execute(
                        "INSERT INTO trendyol_listings(barcode, stock_code, product_main_id, title, brand, list_price, sale_price, currency, raw_json, synced_at) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        payload,
                    )
                written += 1
        return written

    def list_trendyol_listings(self, search: str | None = None, unmapped_only: bool = False,
                                exclude_for_smartbill_id: int | None = None) -> list[dict[str, Any]]:
        """
        `unmapped_only=True`: listing has NO mappings (neither variant nor bundle).
        `exclude_for_smartbill_id=N`: listing has no variant mapping to SmartBill N (used by
        the Variants pair dialog).
        """
        q = "SELECT t.* FROM trendyol_listings t"
        params: list[Any] = []
        conds: list[str] = []
        if unmapped_only:
            q += (
                " LEFT JOIN variant_mappings vm ON vm.trendyol_listing_id = t.id"
                " LEFT JOIN bundle_mappings  bm ON bm.trendyol_listing_id = t.id"
            )
            conds.append("vm.id IS NULL AND bm.id IS NULL")
        elif exclude_for_smartbill_id is not None:
            q += (
                " LEFT JOIN variant_mappings vm "
                "        ON vm.trendyol_listing_id = t.id AND vm.smartbill_product_id = ?"
            )
            params.append(exclude_for_smartbill_id)
            conds.append("vm.id IS NULL")
        if search:
            conds.append("(t.title LIKE ? OR t.barcode LIKE ? OR t.stock_code LIKE ? OR t.product_main_id LIKE ?)")
            like = f"%{search}%"
            params.extend([like, like, like, like])
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY t.title COLLATE NOCASE"
        return [dict(r) for r in get_conn().execute(q, params).fetchall()]

    # ---------- variant mappings (SmartBill → many Trendyol) ----------
    def get_variants_for_smartbill(self, smartbill_product_id: int) -> list[dict[str, Any]]:
        rows = get_conn().execute(
            "SELECT vm.*, t.title, t.barcode, t.stock_code, t.product_main_id "
            "FROM variant_mappings vm JOIN trendyol_listings t ON t.id = vm.trendyol_listing_id "
            "WHERE vm.smartbill_product_id = ? ORDER BY t.title COLLATE NOCASE",
            (smartbill_product_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _bump_mappings_rev(conn) -> None:
        """Increment the mappings revision counter (a settings row). The invoice
        draft-refresh includes this in each draft's build_sig, so bumping it here
        marks every unsent draft stale exactly once per mapping change."""
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('mappings_rev', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)"
        )

    def mappings_rev(self) -> str:
        return self.get_setting("mappings_rev", "0")

    def mark_drafts_stale(self) -> None:
        """Have every unsent draft rebuilt, e.g. after another series was chosen."""
        with tx() as conn:
            self._bump_mappings_rev(conn)

    def add_variant_mappings(self, smartbill_product_id: int, trendyol_listing_ids: Iterable[int],
                              units_per_listing: int = 1) -> int:
        """One SmartBill + many Trendyol listings.
        A listing can be a variant of at most one SmartBill (UNIQUE constraint), so adding
        the same listing under a different SmartBill MOVES it. Also clears any bundle
        rows for the listing — a listing is variant OR bundle, never both."""
        now = _now()
        added = 0
        units = max(1, int(units_per_listing or 1))
        with tx() as conn:
            for lid in trendyol_listing_ids:
                conn.execute("DELETE FROM bundle_mappings WHERE trendyol_listing_id = ?", (lid,))
                try:
                    conn.execute(
                        "INSERT INTO variant_mappings(smartbill_product_id, trendyol_listing_id, units_per_listing, created_at) "
                        "VALUES(?, ?, ?, ?)",
                        (smartbill_product_id, lid, units, now),
                    )
                except Exception:
                    # listing already a variant — move/refresh.
                    conn.execute(
                        "UPDATE variant_mappings SET smartbill_product_id=?, units_per_listing=? "
                        "WHERE trendyol_listing_id=?",
                        (smartbill_product_id, units, lid),
                    )
                added += 1
            self._bump_mappings_rev(conn)
        return added

    def remove_variant_mapping(self, mapping_id: int) -> None:
        with tx() as conn:
            conn.execute("DELETE FROM variant_mappings WHERE id = ?", (mapping_id,))
            self._bump_mappings_rev(conn)

    def update_variant_units(self, mapping_id: int, units_per_listing: int) -> None:
        units = max(1, int(units_per_listing or 1))
        with tx() as conn:
            conn.execute("UPDATE variant_mappings SET units_per_listing = ? WHERE id = ?",
                         (units, mapping_id))
            self._bump_mappings_rev(conn)

    def count_variants_per_smartbill(self) -> dict[int, int]:
        rows = get_conn().execute(
            "SELECT smartbill_product_id, COUNT(*) AS cnt FROM variant_mappings GROUP BY smartbill_product_id"
        ).fetchall()
        return {r["smartbill_product_id"]: r["cnt"] for r in rows}

    # ---------- bundle mappings (Trendyol → many SmartBill) ----------
    def get_bundle_components(self, trendyol_listing_id: int) -> list[dict[str, Any]]:
        rows = get_conn().execute(
            "SELECT bm.*, op.code AS smartbill_code, op.name AS smartbill_name "
            "FROM bundle_mappings bm JOIN smartbill_products op ON op.id = bm.smartbill_product_id "
            "WHERE bm.trendyol_listing_id = ? ORDER BY op.name COLLATE NOCASE",
            (trendyol_listing_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def add_bundle_components(self, trendyol_listing_id: int, smartbill_product_ids: Iterable[int],
                               units_per_listing: int = 1) -> int:
        """One Trendyol listing + many SmartBill components.
        Also clears any variant row for the listing — variant OR bundle, never both."""
        now = _now()
        added = 0
        units = max(1, int(units_per_listing or 1))
        with tx() as conn:
            conn.execute("DELETE FROM variant_mappings WHERE trendyol_listing_id = ?",
                         (trendyol_listing_id,))
            for oid in smartbill_product_ids:
                try:
                    conn.execute(
                        "INSERT INTO bundle_mappings(trendyol_listing_id, smartbill_product_id, units_per_listing, created_at) "
                        "VALUES(?, ?, ?, ?)",
                        (trendyol_listing_id, oid, units, now),
                    )
                except Exception:
                    conn.execute(
                        "UPDATE bundle_mappings SET units_per_listing=? "
                        "WHERE trendyol_listing_id=? AND smartbill_product_id=?",
                        (units, trendyol_listing_id, oid),
                    )
                added += 1
            self._bump_mappings_rev(conn)
        return added

    def remove_bundle_component(self, mapping_id: int) -> None:
        with tx() as conn:
            conn.execute("DELETE FROM bundle_mappings WHERE id = ?", (mapping_id,))
            self._bump_mappings_rev(conn)

    def update_bundle_units(self, mapping_id: int, units_per_listing: int) -> None:
        units = max(1, int(units_per_listing or 1))
        with tx() as conn:
            conn.execute("UPDATE bundle_mappings SET units_per_listing = ? WHERE id = ?",
                         (units, mapping_id))
            self._bump_mappings_rev(conn)

    def count_components_per_listing(self) -> dict[int, int]:
        rows = get_conn().execute(
            "SELECT trendyol_listing_id, COUNT(*) AS cnt FROM bundle_mappings GROUP BY trendyol_listing_id"
        ).fetchall()
        return {r["trendyol_listing_id"]: r["cnt"] for r in rows}

    # ---------- combined helpers ----------
    def list_all_mappings_with_smartbill(self) -> list[dict[str, Any]]:
        """Combined view (variants + bundles) used by the Trendyol products view to
        show what an unmapped/mapped listing links to. Each row has `mapping_type`
        of 'variant' or 'bundle'."""
        rows = get_conn().execute(
            "SELECT 'variant' AS mapping_type, vm.id AS mapping_id, vm.trendyol_listing_id, "
            "       vm.units_per_listing, op.id AS smartbill_product_id, "
            "       op.code AS smartbill_code, op.name AS smartbill_name "
            "FROM variant_mappings vm JOIN smartbill_products op ON op.id = vm.smartbill_product_id "
            "UNION ALL "
            "SELECT 'bundle' AS mapping_type, bm.id AS mapping_id, bm.trendyol_listing_id, "
            "       bm.units_per_listing, op.id AS smartbill_product_id, "
            "       op.code AS smartbill_code, op.name AS smartbill_name "
            "FROM bundle_mappings bm JOIN smartbill_products op ON op.id = bm.smartbill_product_id"
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_all_mappings(self) -> int:
        """Wipe every mapping (variants AND bundles). Returns total removed."""
        with tx() as conn:
            n_v = conn.execute("SELECT COUNT(*) FROM variant_mappings").fetchone()[0]
            n_b = conn.execute("SELECT COUNT(*) FROM bundle_mappings").fetchone()[0]
            conn.execute("DELETE FROM variant_mappings")
            conn.execute("DELETE FROM bundle_mappings")
            self._bump_mappings_rev(conn)
            return n_v + n_b

    # Placeholder values Trendyol fills in when a seller didn't provide a real SKU — these
    # are shared across many unrelated listings and must NOT be used for matching.
    _GARBAGE_KEYS = {"", "merchantsku", "stockcode", "productcode", "null", "none"}

    def _is_usable_key(self, value: str | None) -> bool:
        if value is None:
            return False
        v = str(value).strip().lower()
        return bool(v) and v not in self._GARBAGE_KEYS

    def resolve_line_mappings(self, barcode: str | None, stock_code: str | None,
                                product_main_id: str | None) -> list[dict[str, Any]]:
        """
        Find the SmartBill mapping(s) for a single order line.
        Bundle wins over variant (a listing should be in only one of the two,
        but if both somehow exist, bundle is the more specific case).

        Returns a list. For variants it's always length 1; for bundles it's the
        number of components.
        """
        conn = get_conn()

        # Collect EVERY listing row matching any identifier, strongest key first.
        # Historic syncs can leave duplicate rows for the same physical product
        # (e.g. two rows sharing a barcode); with the old LIMIT-1 lookup, a
        # mapping edited on one twin was invisible when order lines resolved to
        # the other — the classic "I remapped it but it still uses the old
        # product" bug. Now the first candidate that actually HAS a mapping wins,
        # in deterministic id order.
        candidate_ids: list[int] = []
        for column, value in (("product_main_id", product_main_id),
                              ("barcode", barcode),
                              ("stock_code", stock_code)):
            if not self._is_usable_key(value):
                continue
            for row in conn.execute(
                f"SELECT id FROM trendyol_listings WHERE {column} = ? ORDER BY id",
                (str(value),),
            ).fetchall():
                if row["id"] not in candidate_ids:
                    candidate_ids.append(row["id"])
        if not candidate_ids:
            return []

        for listing_id in candidate_ids:
            # Bundle first (deterministic order so the last-row rounding remainder is stable).
            rows = conn.execute(
                "SELECT op.*, bm.vat_percent AS override_vat, bm.units_per_listing AS units_per_listing "
                "FROM bundle_mappings bm JOIN smartbill_products op ON op.id = bm.smartbill_product_id "
                "WHERE bm.trendyol_listing_id = ? ORDER BY bm.id",
                (listing_id,),
            ).fetchall()
            if rows:
                return [dict(r) for r in rows]
            rows = conn.execute(
                "SELECT op.*, vm.vat_percent AS override_vat, vm.units_per_listing AS units_per_listing "
                "FROM variant_mappings vm JOIN smartbill_products op ON op.id = vm.smartbill_product_id "
                "WHERE vm.trendyol_listing_id = ? LIMIT 1",
                (listing_id,),
            ).fetchall()
            if rows:
                return [dict(r) for r in rows]
        return []

    # ---------- orders ----------
    def upsert_order(self, order: dict[str, Any]) -> int:
        """
        Insert or update an order row — keyed by SHIPMENT PACKAGE id, since a
        Trendyol order can be split into several packages that each carry their
        own status/lines and get invoiced separately.

        The DO UPDATE is guarded by a WHERE that skips the write when the
        payload is byte-identical — so `fetched_at` means "when the package's
        content last CHANGED", not "when we last polled". The invoice
        draft-refresh uses that timestamp to skip untouched orders. (raw_json
        alone is a sufficient change proxy: every other stored column is
        derived from it.)
        """
        now = _now()
        with tx() as conn:
            cur = conn.execute(
                "INSERT INTO orders(package_id, order_number, status, buyer_name, buyer_email, "
                "  ship_address, ship_city, ship_country, currency, total_amount, "
                "  order_date, raw_json, fetched_at, "
                "  tr_invoice_link, tr_invoice_link_date_ms, tr_invoice_number) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(package_id) DO UPDATE SET "
                "    status = excluded.status, "
                "    raw_json = excluded.raw_json, "
                "    fetched_at = excluded.fetched_at, "
                "    tr_invoice_link = excluded.tr_invoice_link, "
                "    tr_invoice_link_date_ms = excluded.tr_invoice_link_date_ms, "
                "    tr_invoice_number = excluded.tr_invoice_number "
                "WHERE orders.raw_json IS NOT excluded.raw_json "
                "RETURNING id",
                (
                    order["package_id"],
                    order["order_number"],
                    order["status"],
                    order.get("buyer_name"),
                    order.get("buyer_email"),
                    order.get("ship_address"),
                    order.get("ship_city"),
                    order.get("ship_country"),
                    order.get("currency"),
                    _to_float(order.get("total_amount")),
                    order.get("order_date"),
                    json.dumps(order.get("raw", {}), ensure_ascii=False),
                    now,
                    order.get("tr_invoice_link"),
                    int(order["tr_invoice_link_date_ms"]) if order.get("tr_invoice_link_date_ms") else None,
                    order.get("tr_invoice_number"),
                ),
            )
            row = cur.fetchone()
            if row is not None:
                return row[0]
            # Conflict + unchanged payload → the guarded UPDATE was skipped and
            # RETURNING produced no row; the package already exists untouched.
            existing = conn.execute(
                "SELECT id FROM orders WHERE package_id = ?", (order["package_id"],)
            ).fetchone()
            return existing[0]

    def list_orders(self, state: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM orders"
        params: list[Any] = []
        if state:
            q += " WHERE invoice_state = ?"
            params.append(state)
        q += " ORDER BY order_date DESC, id DESC"
        return [dict(r) for r in get_conn().execute(q, params).fetchall()]

    def get_order(self, order_id: int) -> dict[str, Any] | None:
        row = get_conn().execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row) if row else None

    # ---------- invoices ----------
    def record_draft(self, order_id: int, series: str, number: str, total: float | None,
                     currency: str | None, draft: dict[str, Any], build_sig: str) -> int:
        with tx() as conn:
            cur = conn.execute(
                "INSERT INTO invoices(order_id, series, number, total, currency, issued_at, "
                "  draft_json, build_sig) VALUES(?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (order_id, series, number, total, currency, _now(),
                 json.dumps(draft, ensure_ascii=False), build_sig),
            )
            invoice_id = cur.fetchone()[0]
            conn.execute(
                "UPDATE orders SET invoice_state = ? WHERE id = ?",
                (InvoiceState.INVOICED.value, order_id),
            )
            return invoice_id

    def refresh_local_draft(
        self,
        invoice_id: int,
        series: str,
        total: float | None,
        currency: str | None,
        draft: dict[str, Any],
        build_sig: str,
    ) -> bool:
        """
        Overwrite the content of a LOCAL draft. No-op if the row has already been sent to
        SmartBill — the WHERE clause guards against a race where a send lands between the
        caller's check and the update. Returns True if the row was updated.
        """
        with tx() as conn:
            cur = conn.execute(
                "UPDATE invoices SET series = ?, total = ?, currency = ?, draft_json = ?, "
                "build_sig = ? WHERE id = ? AND smartbill_sent_at IS NULL",
                (series, total, currency, json.dumps(draft, ensure_ascii=False),
                 build_sig, invoice_id),
            )
            return cur.rowcount > 0

    def patch_draft_buyer(self, invoice_id: int, buyer: dict[str, Any]) -> bool:
        """
        Overwrite ONLY the `buyer` block inside a LOCAL draft —
        used when the full rebuild is impossible (order no longer fully mapped)
        but the buyer address (județ!) can still be corrected. Lines, totals and
        build_sig are deliberately left untouched so a later mapping fix still
        triggers the full refresh_local_drafts rebuild.
        No-op (returns False) if the draft was already sent to SmartBill, its record
        is unparseable, or the buyer block already matches.
        """
        with tx() as conn:
            row = conn.execute(
                "SELECT draft_json FROM invoices WHERE id = ? AND smartbill_sent_at IS NULL",
                (invoice_id,),
            ).fetchone()
            if not row:
                return False
            try:
                record = json.loads(row["draft_json"])
            except ValueError:
                return False
            if not isinstance(record, dict):
                return False
            if record.get("buyer") == buyer:
                return False  # already up to date — don't rewrite every tick
            record["buyer"] = buyer
            cur = conn.execute(
                "UPDATE invoices SET draft_json = ? WHERE id = ? AND smartbill_sent_at IS NULL",
                (json.dumps(record, ensure_ascii=False), invoice_id),
            )
            return cur.rowcount > 0

    def list_stale_drafts(self, builder_rev: str, mappings_rev: str) -> list[dict[str, Any]]:
        """
        Unsent drafts whose build_sig no longer matches the current inputs
        (builder revision, mappings revision, or the order's content timestamp).
        The comparison runs entirely in SQL so unchanged drafts cost nothing —
        no JSON parsing, no preview rebuild.
        """
        q = (
            "SELECT i.id, i.series, i.number, i.order_id, o.fetched_at AS order_fetched_at "
            "FROM invoices i JOIN orders o ON o.id = i.order_id "
            "WHERE i.smartbill_sent_at IS NULL "
            "  AND (i.build_sig IS NULL "
            "       OR i.build_sig != (? || ':' || ? || ':' || o.fetched_at))"
        )
        return [dict(r) for r in get_conn().execute(q, (builder_rev, mappings_rev)).fetchall()]

    def next_local_invoice_seq(self, date_part: str) -> int:
        """Next sequence number for LOC-<date>- local invoice numbers. MAX-based so
        deleting drafts can never reissue a previously-used number the same day."""
        prefix = f"LOC-{date_part}-"
        row = get_conn().execute(
            "SELECT MAX(CAST(substr(number, ?) AS INTEGER)) FROM invoices WHERE number LIKE ?",
            (len(prefix) + 1, prefix + "%"),
        ).fetchone()
        return int(row[0] or 0) + 1

    # ---- sending ----
    def note_send(self, inv: dict[str, Any], attempt: dict[str, Any] | None) -> bool:
        """
        Note on an invoice what is about to be asked of SmartBill or what became of that;
        None once it's answered. False when the invoice is no longer as `inv` has it: a
        changed mapping replaced it, or another running copy of the app is sending it.
        """
        noted = json.dumps(attempt, ensure_ascii=False) if attempt else None
        with tx() as conn:
            cur = conn.execute(
                "UPDATE invoices SET send_attempt = ? "
                "WHERE id = ? AND smartbill_sent_at IS ? AND send_attempt IS ?",
                (noted, inv["id"], inv["smartbill_sent_at"], inv["send_attempt"]),
            )
            if cur.rowcount == 0:
                return False
        inv["send_attempt"] = noted
        return True

    def other_send_attempts(self, invoice_id: int) -> list[dict[str, Any]]:
        """The sends of all other invoices whose outcome isn't known either."""
        rows = get_conn().execute(
            "SELECT send_attempt FROM invoices WHERE send_attempt IS NOT NULL AND id != ?",
            (invoice_id,),
        ).fetchall()
        return [json.loads(r["send_attempt"]) for r in rows]

    def mark_sent_to_smartbill(self, invoice_id: int, record: dict[str, Any], link: str | None,
                               response: dict[str, Any]) -> None:
        """
        SmartBill issued the invoice: store it as it was issued (`record`, see
        invoicing.invoice_record) and clear the send in progress and any earlier error.

        Also resets the Trendyol notification: the new link is by definition not on Trendyol
        yet. On a first send that changes nothing; on a RE-send it lets the new link be pushed.
        """
        with tx() as conn:
            conn.execute(
                "UPDATE invoices SET smartbill_sent_at = ?, series = ?, number = ?, total = ?, "
                "currency = ?, draft_json = ?, smartbill_link = ?, smartbill_response = ?, "
                "send_attempt = NULL, last_send_error = NULL, trendyol_link_sent_at = NULL, "
                "trendyol_link_error = NULL WHERE id = ?",
                (_now(), record["series"], record["number"], record["total_gross"],
                 record["currency"], json.dumps(record, ensure_ascii=False), link or None,
                 json.dumps(response, ensure_ascii=False), invoice_id),
            )
            conn.execute(
                "INSERT INTO issued_invoices(series, number, link) VALUES(?, ?, ?)",
                (record["series"], record["number"], link or None),
            )

    def set_invoice_total(self, invoice_id: int, total: float) -> None:
        with tx() as conn:
            conn.execute("UPDATE invoices SET total = ? WHERE id = ?", (total, invoice_id))

    def last_issued_id(self) -> int:
        """Marks this moment, for issued_numbers()."""
        return get_conn().execute("SELECT COALESCE(MAX(id), 0) FROM issued_invoices").fetchone()[0]

    def issued_numbers(self, series: str, since_id: int) -> set[int]:
        """The numbers SmartBill gave our invoices in `series` since then. Older ones don't
        count: a number comes back when its invoice is deleted in SmartBill."""
        rows = get_conn().execute(
            "SELECT number FROM issued_invoices WHERE series = ? AND id > ?", (series, since_id)
        ).fetchall()
        return {int(r["number"]) for r in rows if r["number"].isdigit()}

    def mark_invoice_trendyol_link_sent(self, invoice_id: int) -> None:
        """Stamp the row as 'invoice link posted to Trendyol' and clear any
        previous Trendyol error."""
        with tx() as conn:
            conn.execute(
                "UPDATE invoices SET trendyol_link_sent_at = ?, trendyol_link_error = NULL "
                "WHERE id = ?",
                (_now(), invoice_id),
            )

    def record_invoice_trendyol_link_error(self, invoice_id: int, error: str) -> None:
        with tx() as conn:
            conn.execute(
                "UPDATE invoices SET trendyol_link_error = ? WHERE id = ?",
                (error[:1000], invoice_id),
            )

    def record_invoice_send_error(self, invoice_id: int, error: str) -> None:
        with tx() as conn:
            conn.execute(
                "UPDATE invoices SET last_send_error = ? WHERE id = ?",
                (error[:1000], invoice_id),  # cap to keep DB row small
            )

    def get_invoice(self, invoice_id: int) -> dict[str, Any] | None:
        row = get_conn().execute(
            "SELECT i.*, o.order_number FROM invoices i JOIN orders o ON o.id = i.order_id "
            "WHERE i.id = ?", (invoice_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_invoices(self) -> list[dict[str, Any]]:
        # Pull order_date + status + tr_invoice_link alongside; the Invoices tab
        # needs them for display + sorting + the externally-invoiced filter.
        # tr_link_is_ours: the link on Trendyol is of an invoice this app issued, be it the
        # row's own or one that was replaced since.
        q = ("SELECT i.*, o.order_number, o.buyer_name, o.order_date, "
             "       o.status AS order_status, o.tr_invoice_link, o.tr_invoice_number, "
             "       EXISTS(SELECT 1 FROM issued_invoices x WHERE x.link = o.tr_invoice_link) "
             "         AS tr_link_is_ours "
             "FROM invoices i JOIN orders o ON o.id = i.order_id "
             "ORDER BY COALESCE(o.order_date, i.issued_at) DESC")
        return [dict(r) for r in get_conn().execute(q).fetchall()]

    def cleanup_externally_invoiced_drafts(self) -> int:
        """For every order that now has a Trendyol-side invoiceLink set, delete any
        LOCAL invoice we'd drafted and never sent.
        Drafts where we already sent to SmartBill are left alone (a real fiscal invoice
        exists on SmartBill's side, the user must reconcile manually).
        Returns the number of drafts dropped."""
        with tx() as conn:
            rows = conn.execute(
                "SELECT i.id FROM invoices i JOIN orders o ON o.id = i.order_id "
                f"WHERE {_UNTOUCHED} "
                "  AND o.tr_invoice_link IS NOT NULL AND o.tr_invoice_link <> ''"
            ).fetchall()
            if not rows:
                return 0
            ids = [r["id"] for r in rows]
            placeholders = ",".join("?" * len(ids))
            order_ids = [r["order_id"] for r in conn.execute(
                f"SELECT order_id FROM invoices WHERE id IN ({placeholders})", ids
            ).fetchall()]
            conn.execute(f"DELETE FROM invoices WHERE id IN ({placeholders})", ids)
            if order_ids:
                o_placeholders = ",".join("?" * len(order_ids))
                conn.execute(
                    f"UPDATE orders SET invoice_state = 'pending' WHERE id IN ({o_placeholders})",
                    order_ids,
                )
            return len(ids)

    def invalidate_local_invoices(self) -> int:
        """Delete every LOCAL invoice and reset the related order's invoice_state back to
        PENDING so the auto-invoice loop can rebuild them with the latest mappings.
        Invoices issued in SmartBill, or that may have been, stay.
        Returns how many local invoices were dropped."""
        with tx() as conn:
            order_ids = [r["order_id"] for r in conn.execute(
                f"SELECT order_id FROM invoices WHERE {_UNTOUCHED}"
            ).fetchall()]
            if not order_ids:
                return 0
            conn.execute(f"DELETE FROM invoices WHERE {_UNTOUCHED}")
            placeholders = ",".join("?" * len(order_ids))
            conn.execute(
                f"UPDATE orders SET invoice_state = ? WHERE id IN ({placeholders})",
                [InvoiceState.PENDING.value, *order_ids],
            )
            return len(order_ids)

    def invalidate_local_invoices_for_listing(self, trendyol_listing_id: int) -> int:
        """
        Targeted variant of invalidate_local_invoices(): only invoices generated from
        orders that include the given Trendyol listing in their line items. Much
        cheaper than nuking everything when a single mapping changes.

        We match on the listing's `barcode` / `stock_code` / `product_main_id` against
        the order's raw JSON (LIKE search). False positives are possible but harmless —
        they get correctly rebuilt by auto_create_local_invoices().
        """
        listing = self.get_trendyol_listing(trendyol_listing_id)
        if not listing:
            return 0
        # json.dumps() emits "key": "value" with a space after the colon, but the
        # raw Trendyol payload stored unchanged uses "key":"value". Match both forms
        # so we don't miss either source.
        def _both(key: str, value: str, quoted: bool = True) -> list[str]:
            v = f'"{value}"' if quoted else value
            return [f'%"{key}":{v}%', f'%"{key}": {v}%']

        needles: list[str] = []
        if listing.get("barcode"):
            needles.extend(_both("sku", listing["barcode"]))
            needles.extend(_both("barcode", listing["barcode"]))
        if listing.get("stock_code"):
            needles.extend(_both("stockCode", listing["stock_code"]))
        if listing.get("product_main_id"):
            pmi = listing["product_main_id"]
            needles.extend(_both("productCode", pmi))            # quoted
            needles.extend(_both("productCode", pmi, quoted=False))  # bare numeric
        if not needles:
            return 0
        where = " OR ".join(["o.raw_json LIKE ?"] * len(needles))
        with tx() as conn:
            order_ids = [r["id"] for r in conn.execute(
                f"SELECT DISTINCT o.id FROM orders o JOIN invoices i ON i.order_id = o.id "
                f"WHERE {_UNTOUCHED} AND ({where})",
                needles,
            ).fetchall()]
            if not order_ids:
                return 0
            placeholders = ",".join("?" * len(order_ids))
            conn.execute(
                f"DELETE FROM invoices WHERE {_UNTOUCHED} AND order_id IN ({placeholders})",
                order_ids,
            )
            conn.execute(
                f"UPDATE orders SET invoice_state = ? WHERE id IN ({placeholders})",
                [InvoiceState.PENDING.value, *order_ids],
            )
            return len(order_ids)

    def get_trendyol_listing(self, listing_id: int) -> dict[str, Any] | None:
        row = get_conn().execute(
            "SELECT * FROM trendyol_listings WHERE id = ?", (listing_id,)
        ).fetchone()
        return dict(row) if row else None


def _to_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
