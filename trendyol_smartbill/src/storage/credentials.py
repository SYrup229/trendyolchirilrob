import base64
import sqlite3
import sys
from contextlib import closing

try:
    import win32crypt  # type: ignore
    _HAS_DPAPI = True
except ImportError:
    _HAS_DPAPI = False

from src.config import APPDATA
from src.logging_setup import get_app_logger
from src.storage.db import get_conn, tx

_ENTROPY = b"TrendyolSmartBill.v1"

# The Oblio version of this app: its database, and what its keys are encrypted with.
_OBLIO_APP_DB = APPDATA / "TrendyolFull" / "trendyol_full.sqlite3"
_OBLIO_APP_ENTROPY = b"TrendyolFull.v1"


def _encrypt(plaintext: str) -> bytes:
    if _HAS_DPAPI:
        blob = win32crypt.CryptProtectData(plaintext.encode("utf-8"), None, _ENTROPY, None, None, 0)
        return blob
    return base64.b64encode(plaintext.encode("utf-8"))


def _decrypt(ciphertext: bytes, entropy: bytes = _ENTROPY) -> str:
    if _HAS_DPAPI:
        _, data = win32crypt.CryptUnprotectData(ciphertext, entropy, None, None, 0)
        return data.decode("utf-8")
    return base64.b64decode(ciphertext).decode("utf-8")


def set_secret(key: str, value: str) -> None:
    ct = _encrypt(value)
    with tx() as conn:
        conn.execute(
            "INSERT INTO secrets(key, ciphertext) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET ciphertext = excluded.ciphertext",
            (key, ct),
        )


def get_secret(key: str) -> str | None:
    row = get_conn().execute("SELECT ciphertext FROM secrets WHERE key = ?", (key,)).fetchone()
    if not row:
        return None
    return _decrypt(row["ciphertext"])


def delete_secret(key: str) -> None:
    with tx() as conn:
        conn.execute("DELETE FROM secrets WHERE key = ?", (key,))


def trendyol_from_oblio_app() -> dict[str, str]:
    """
    The Trendyol connection saved in the Oblio version of this app, by setting name. Empty
    when that app isn't on this PC or was never connected. Its database is only read.
    """
    if not _OBLIO_APP_DB.exists():
        return {}
    try:
        with closing(sqlite3.connect(f"{_OBLIO_APP_DB.as_uri()}?mode=ro", uri=True)) as conn:
            found = dict(conn.execute(
                "SELECT key, value FROM settings WHERE key IN "
                "('trendyol_base_url', 'trendyol_seller_id', 'trendyol_integration_ref')"))
            for key, ciphertext in conn.execute(
                    "SELECT key, ciphertext FROM secrets WHERE key IN "
                    "('trendyol_api_key', 'trendyol_api_secret')"):
                found[key] = _decrypt(ciphertext, _OBLIO_APP_ENTROPY)
        return found
    except Exception as e:
        get_app_logger().warning("can't read the Trendyol connection of the Oblio app: %s", e)
        return {}
