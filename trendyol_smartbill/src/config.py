import os
from pathlib import Path

APP_NAME = "Trendyol ↔ SmartBill"
ORG_NAME = "TrendyolSmartBill"

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
ICON_PATH = ASSETS / "icon.ico"

# Own data folder: this app and the Oblio one (%APPDATA%\TrendyolFull) can be installed
# side by side, each with its own database, keys and logs. The setup copies the Trendyol
# connection from there, without changing anything (credentials.trendyol_from_oblio_app).
APPDATA = Path(os.environ.get("APPDATA", str(Path.home())))
DATA_DIR = APPDATA / "TrendyolSmartBill"
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "trendyol_smartbill.sqlite3"

DEFAULT_POLL_SECONDS = 600
DEFAULT_VAT_PERCENT = 21
DEFAULT_INVOICE_LANGUAGE = "RO"
DEFAULT_INVOICE_CURRENCY = "RON"

SMARTBILL_BASE_URL = "https://ws.smartbill.ro/SBORO/api"
