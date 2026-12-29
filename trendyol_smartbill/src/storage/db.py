import sqlite3
import threading
from contextlib import contextmanager

from src.config import DB_PATH
from src.storage import migrations

_local = threading.local()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    # synchronous=NORMAL is safe with WAL on a single-user app and is much faster
    # for bulk INSERTs (SmartBill sync writes thousands of rows).
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def get_conn() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = _connect()
        _local.conn = conn
    return conn


@contextmanager
def tx():
    conn = get_conn()
    try:
        # Lock out other writers from the start. The poller and a send run on threads of their
        # own, and what one has just read must still be true when it writes.
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS secrets (
    key        TEXT PRIMARY KEY,
    ciphertext BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS smartbill_products (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    smartbill_id   TEXT NOT NULL UNIQUE,   -- SmartBill's own stable id ("prod_...")
    code           TEXT,
    name           TEXT NOT NULL,
    measuring_unit TEXT,                   -- kept exactly: SmartBill tells "buc" from "BUC"
    is_service     INTEGER NOT NULL DEFAULT 0,
    price_gross    REAL,                   -- incl. VAT; only weighs the components of a bundle
    raw_json       TEXT NOT NULL,
    synced_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_smartbill_products_code ON smartbill_products(code);
CREATE INDEX IF NOT EXISTS idx_smartbill_products_name ON smartbill_products(name);

CREATE TABLE IF NOT EXISTS trendyol_listings (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    barcode        TEXT,
    stock_code     TEXT,
    product_main_id TEXT,
    title          TEXT NOT NULL,
    brand          TEXT,
    list_price     REAL,
    sale_price     REAL,
    currency       TEXT,
    raw_json       TEXT NOT NULL,
    synced_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trendyol_listings_barcode ON trendyol_listings(barcode);
CREATE INDEX IF NOT EXISTS idx_trendyol_listings_stockcode ON trendyol_listings(stock_code);
CREATE INDEX IF NOT EXISTS idx_trendyol_listings_pmid ON trendyol_listings(product_main_id);
CREATE INDEX IF NOT EXISTS idx_trendyol_listings_title ON trendyol_listings(title);

-- "Variant" mapping: one SmartBill product is sold as several Trendyol listings
-- (the same physical item under different Trendyol titles). One listing belongs
-- to at most one variant chain.
CREATE TABLE IF NOT EXISTS variant_mappings (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    smartbill_product_id INTEGER NOT NULL REFERENCES smartbill_products(id) ON DELETE CASCADE,
    trendyol_listing_id INTEGER NOT NULL UNIQUE REFERENCES trendyol_listings(id) ON DELETE CASCADE,
    units_per_listing   INTEGER NOT NULL DEFAULT 1,
    vat_percent         REAL,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vm_smartbill ON variant_mappings(smartbill_product_id);

-- "Bundle" mapping: one Trendyol listing is a composite that contains several
-- SmartBill products (e.g. nailgun + nails). A listing can have many bundle
-- components, but the same (listing, smartbill) pair only once.
CREATE TABLE IF NOT EXISTS bundle_mappings (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    trendyol_listing_id INTEGER NOT NULL REFERENCES trendyol_listings(id) ON DELETE CASCADE,
    smartbill_product_id INTEGER NOT NULL REFERENCES smartbill_products(id) ON DELETE CASCADE,
    units_per_listing   INTEGER NOT NULL DEFAULT 1,
    vat_percent         REAL,
    created_at          TEXT NOT NULL,
    UNIQUE(trendyol_listing_id, smartbill_product_id)
);
CREATE INDEX IF NOT EXISTS idx_bm_listing ON bundle_mappings(trendyol_listing_id);
CREATE INDEX IF NOT EXISTS idx_bm_smartbill ON bundle_mappings(smartbill_product_id);

CREATE TABLE IF NOT EXISTS orders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    -- One row per Trendyol SHIPMENT PACKAGE (raw $.id). Orders can be split
    -- into several packages, each with its own status/lines/invoice.
    package_id    TEXT NOT NULL UNIQUE,
    order_number  TEXT NOT NULL,
    status        TEXT NOT NULL,
    buyer_name    TEXT,
    buyer_email   TEXT,
    ship_address  TEXT,
    ship_city     TEXT,
    ship_country  TEXT,
    currency      TEXT,
    total_amount  REAL,
    order_date    TEXT,
    raw_json      TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    invoice_state TEXT NOT NULL DEFAULT 'pending',
    -- External invoice attached to the order (might be ours after a successful
    -- seller-invoice-links POST, OR something attached outside this app — SmartBill
    -- web UI, a different install before DB wipe, etc).
    tr_invoice_link         TEXT,
    tr_invoice_link_date_ms INTEGER,
    tr_invoice_number       TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_state ON orders(invoice_state);
CREATE INDEX IF NOT EXISTS idx_orders_number ON orders(order_number);

CREATE TABLE IF NOT EXISTS invoices (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id                 INTEGER NOT NULL UNIQUE REFERENCES orders(id) ON DELETE CASCADE,
    series                   TEXT NOT NULL,
    number                   TEXT NOT NULL,   -- "LOC-..." while a draft, then SmartBill's number
    total                    REAL,
    currency                 TEXT,
    issued_at                TEXT NOT NULL,   -- when the local draft was created
    draft_json               TEXT NOT NULL,   -- the buyer and lines the invoice is made of
    -- Set once SmartBill has issued the invoice: THE marker for "sent". Not the link, which
    -- can be missing on a sent invoice (issued, but SmartBill's answer got lost).
    smartbill_sent_at        TEXT,
    smartbill_link           TEXT,            -- public PDF link; the one Trendyol gets
    smartbill_response       TEXT,
    -- JSON of a send whose outcome isn't known: written just before the request, cleared by
    -- its answer. As long as it's set, the invoice may already exist in SmartBill.
    send_attempt             TEXT,
    last_send_error          TEXT,
    trendyol_link_sent_at    TEXT,
    trendyol_link_error      TEXT,
    -- Fingerprint of the inputs this LOCAL draft was built from
    -- ("builderRev:mappingsRev:orderFetchedAt"); lets the poller skip drafts
    -- whose inputs didn't change. NULL forces a rebuild.
    build_sig                TEXT
);
CREATE INDEX IF NOT EXISTS idx_invoices_number ON invoices(number);

-- Every invoice SmartBill issued for us, in that order. The invoices table only knows the
-- latest one of each order, because "Retrimite" puts the new one in its place.
CREATE TABLE IF NOT EXISTS issued_invoices (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    series TEXT NOT NULL,
    number TEXT NOT NULL,
    link   TEXT              -- NULL when SmartBill's answer, with the link in it, got lost
);
CREATE INDEX IF NOT EXISTS idx_issued_invoices_link ON issued_invoices(link);
"""


def init_db() -> None:
    conn = get_conn()
    conn.executescript(SCHEMA)
    migrations.run(conn)
    conn.commit()
