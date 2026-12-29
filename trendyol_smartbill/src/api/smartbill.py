"""
SmartBill Cloud API client (docs: https://api.smartbill.ro).

SmartBill has two APIs, each with its own key, both found in SmartBill under
Contul meu → Integrări:

  V1  {base}/…                      email + token     invoices, series, stock
  V3  {base}/v3/companies/{cif}/…   Bearer token      products, gestiuni, VAT rates

Worth knowing before changing anything here:
  - V1 allows 30 calls in 10 seconds and BLOCKS the token for 10 minutes when that's
    exceeded, for every program using the same token. _V1Gate keeps us below it.
  - Issuing the same invoice twice gives two invoices: SmartBill doesn't recognise a
    repeated request. So create_invoice() never retries, and it tells "SmartBill said no"
    (SmartBillError) apart from "no idea whether it was issued" (SmartBillNoAnswer).
  - V1 explains a refusal in `errorText`, sometimes with HTML in it. A request it can't
    make sense of gets an `errors` list instead, which is also what V3 always uses.
"""
import html
import itertools
import json
import re
import threading
import time
import unicodedata
import uuid
from collections import deque
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import requests
from requests.auth import AuthBase, HTTPBasicAuth
from urllib3.exceptions import NewConnectionError

from src.api._retry import with_retries
from src.config import SMARTBILL_BASE_URL
from src.logging_setup import get_smartbill_logger, redact_pii


def without_diacritics(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))


class SmartBillError(Exception):
    """SmartBill refused the request. Nothing was issued."""

    def says(self, *fragments: str) -> bool:
        """Whether the reason contains one of these texts (lower case, no diacritics)."""
        reason = without_diacritics(str(self)).lower()
        return any(f in reason for f in fragments)


class SmartBillHalt(SmartBillError):
    """Refused for a reason that every other request would hit too (wrong key, temporary
    block, plan used up, no connection), so a batch should stop here."""


class SmartBillNoAnswer(SmartBillError):
    """The request went out, but no usable answer came back: it may or may not have been
    carried out."""


# Connect / read timeouts in seconds. Issuing gets longer: giving up early on an invoice
# means having to find out whether it was issued.
_READ_TIMEOUT = (10, 60)
ISSUE_TIMEOUT = (10, 120)

# 429 is left out on purpose: on V1 it means a 10-minute block.
_V1_RETRY_STATUS = frozenset({500, 502, 503, 504})
# On V3 it means waiting `Retry-After`: 5 s at first, up to 10 minutes when ignored.
_V3_RETRY_STATUS = _V1_RETRY_STATUS | {429}
_MAX_WAIT = 60.0

_PLAN_USED_UP = "numarul maxim de documente"

_INVOICE_PAGE = re.compile(r"(https://[^/]+/documente)/extern/(?:pf/)?factura/([^/?]+)/?\?srvid=(\d+)")


def pdf_link(view_url: str | None) -> str | None:
    """
    The public link to an invoice's PDF, made from the `documentViewUrl` SmartBill gives.

    That one opens a page which shows the invoice and, on top, calls it unpaid. This is where
    the page's own "Exporta ca PDF" button leads. SmartBill doesn't document it, so a link
    that looks any different is used the way it came.
    """
    m = _INVOICE_PAGE.fullmatch(view_url or "")
    return f"{m[1]}/external_pdf/factura/{m[2]}/?srvid={m[3]}" if m else view_url or None

# SmartBill's V3 errors are in English; the ones a user can do something about, by code.
_V3_MESSAGES = {
    "invalid_api_key": "Tokenul API V3 nu este valid.",
    "invalid_authorization_format": "Tokenul API V3 nu este valid.",
    "missing_authorization": "Lipsește tokenul API V3.",
    "wrong_environment": "Tokenul API V3 este pentru mediul de test SmartBill, nu pentru contul real.",
    "insufficient_permissions": "Utilizatorul SmartBill nu are drepturi pentru această operație.",
    "subscription_expired": "Abonamentul SmartBill a expirat.",
    "subscription_not_found": "Firma nu are un abonament SmartBill activ.",
    "subscription_not_valid": "Abonamentul SmartBill nu include accesul prin API V3.",
    "company_not_found": "SmartBill nu găsește firma cu acest CIF. Scrie-l exact ca în SmartBill.",
    "rate_limit_exceeded": "SmartBill limitează cererile. Reîncearcă peste câteva minute.",
}

_req_counter = itertools.count(1)


class _V1Gate:
    """Paces all V1 calls made with one token, and remembers when SmartBill blocked it."""

    MAX_CALLS = 25  # of the 30 allowed: other programs may be using the same token
    WINDOW = 10.0
    BLOCK = 600.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: deque[float] = deque()
        self._resume_at = 0.0
        self._blocked_until = 0.0

    def enter(self) -> None:
        """Wait until one more call fits. Raises while the token is blocked."""
        while True:
            with self._lock:
                now = time.monotonic()
                if now < self._blocked_until:
                    raise SmartBillHalt(self._blocked_message(self._blocked_until - now))
                while self._calls and now - self._calls[0] >= self.WINDOW:
                    self._calls.popleft()
                if len(self._calls) >= self.MAX_CALLS:
                    wait = self._calls[0] + self.WINDOW - now
                elif now < self._resume_at:
                    wait = self._resume_at - now
                else:
                    self._calls.append(now)
                    return
            time.sleep(wait)

    def note(self, resp: requests.Response) -> None:
        """Take in what SmartBill says about the limit in its answer."""
        with self._lock:
            now = time.monotonic()
            if resp.status_code == 429:
                self._blocked_until = now + self.BLOCK
                return
            try:
                remaining = int(resp.headers["X-RateLimit-Remaining"])
            except (KeyError, ValueError):
                return
            if remaining <= 2:
                self._resume_at = now + self.WINDOW

    @staticmethod
    def _blocked_message(seconds: float) -> str:
        until = datetime.now() + timedelta(seconds=seconds + 59)  # shown without seconds
        return (f"SmartBill a blocat accesul pentru 10 minute (prea multe cereri într-un timp "
                f"scurt). Reîncearcă după ora {until:%H:%M}.")


_v1_gates: dict[str, _V1Gate] = {}


class _BearerAuth(AuthBase):
    def __init__(self, token: str) -> None:
        self._token = token

    def __call__(self, request):
        request.headers["Authorization"] = f"Bearer {self._token}"
        return request


class SmartBillClient:
    """Meant to live for one job (a sync, a batch of invoices); see vat_rates()."""

    def __init__(self, email: str, token: str, token_v3: str, cif: str,
                 base_url: str = SMARTBILL_BASE_URL):
        self.cif = cif
        self.base_url = base_url.rstrip("/")
        self._v1_auth = HTTPBasicAuth(email, token)
        self._v1_gate = _v1_gates.setdefault(token, _V1Gate())
        self._v3_auth = _BearerAuth(token_v3)
        self._session = requests.Session()
        self._headers = {"Accept": "application/json", "User-Agent": "TrendyolSmartBill"}
        self._vat_rates: list[dict[str, Any]] | None = None
        self._log = get_smartbill_logger()

    # ---- reading ----

    def list_series(self) -> list[dict[str, Any]]:
        """Invoice series: [{"name": "ECH", "nextNumber": 57, "type": "f"}, …]."""
        return self._get_v1("/series", type="f").get("list") or []

    def list_stock(self, on: date | None = None) -> list[dict[str, Any]]:
        """One row per product and gestiune:
        {"warehouse", "code", "name", "quantity"}."""
        body = self._get_v1("/stocks", date=(on or date.today()).isoformat())
        return [
            {
                "warehouse": (entry.get("warehouse") or {}).get("warehouseName") or "",
                "code": (p.get("productCode") or "").strip(),
                "name": (p.get("productName") or "").strip(),
                "quantity": float(p.get("quantity") or 0),
            }
            for entry in body.get("list") or []
            for p in entry.get("products") or []
        ]

    def invoice_total(self, series: str, number: str) -> float | None:
        """The total of an issued invoice, in its own currency; None when that invoice
        doesn't exist. `number` is the way SmartBill writes it: "0057"."""
        try:
            body = self._get_v1("/invoice/paymentstatus", seriesname=series, number=number)
        except SmartBillError as e:
            if e.says("factura nu a fost gasita"):
                return None
            raise
        return float(body["invoiceTotalAmount"])

    def list_products(self) -> list[dict[str, Any]]:
        return self._list_v3("products")

    def list_warehouses(self) -> list[dict[str, Any]]:
        return self._list_v3("warehouses")

    def vat_rates(self) -> list[dict[str, Any]]:
        """The account's VAT rates: [{"name": "Normala", "percentage": 21.0, …}, …]. Asked
        once per client, so a rate added in SmartBill is seen by the next job."""
        if self._vat_rates is None:
            self._vat_rates = self._list_v3("vat-rates")
        return self._vat_rates

    # ---- issuing ----

    def create_invoice(self, payload: dict[str, Any]) -> dict[str, Any]:
        """
        Issue one invoice. Returns SmartBill's answer, with `series`, `number` and
        `documentViewUrl` (see pdf_link).

        Raises SmartBillNoAnswer when it can't be told whether the invoice was issued, any
        other SmartBillError when it surely wasn't.
        """
        url = f"{self.base_url}/invoice/v2"
        req_id = _req_id()
        self._log.debug("[%s] POST %s body=%s", req_id, url,
                        json.dumps({**payload, "client": "<redacted>"}, ensure_ascii=False))
        self._v1_gate.enter()
        try:
            # A connection of its own, never one kept open from an earlier call: those can
            # die just as the request goes out, which looks like a lost answer.
            resp = requests.post(url, json=payload, auth=self._v1_auth, headers=self._headers,
                                 timeout=ISSUE_TIMEOUT)
        except requests.RequestException as e:
            self._log.error("[%s] POST %s failed: %s", req_id, url, e)
            if _never_connected(e):
                raise SmartBillHalt(_NO_CONNECTION) from e
            raise SmartBillNoAnswer("SmartBill nu a răspuns.") from e
        self._v1_gate.note(resp)
        body = self._read(resp, req_id)

        if resp.status_code >= 500:
            reason = _plain(str((body or {}).get("errorText") or ""))
            raise SmartBillNoAnswer(
                f"SmartBill a răspuns cu eroarea {resp.status_code}" + (f": {reason}" if reason else "."))
        if resp.ok and body is None:
            raise SmartBillNoAnswer("Răspunsul primit de la SmartBill nu poate fi citit.")
        self._raise_v1(resp, body)
        if not str(body.get("number") or "").strip():
            raise SmartBillNoAnswer("SmartBill nu a spus ce număr are factura.")
        return body

    # ---- plumbing ----

    def _get_v1(self, path: str, **params: Any) -> dict[str, Any]:
        def call() -> requests.Response:
            self._v1_gate.enter()
            resp = self._session.get(self.base_url + path, params={"cif": self.cif, **params},
                                     auth=self._v1_auth, headers=self._headers, timeout=_READ_TIMEOUT)
            self._v1_gate.note(resp)
            return resp

        resp, body = self._read_with_retries(call, path, _V1_RETRY_STATUS)
        self._raise_v1(resp, body)
        return body

    def _list_v3(self, resource: str) -> list[dict[str, Any]]:
        """Every item of a V3 list, all pages."""
        url = f"{self.base_url}/v3/companies/{quote(self.cif, safe='')}/{resource}"
        items: list[dict[str, Any]] = []
        after: str | None = None
        while True:
            params = {"limit": 100, "after": after} if after else {"limit": 100}

            def call(params=params) -> requests.Response:
                return self._session.get(url, params=params, auth=self._v3_auth,
                                         headers=self._headers, timeout=_READ_TIMEOUT)

            resp, body = self._read_with_retries(call, f"/v3/{resource}", _V3_RETRY_STATUS)
            if not resp.ok or body is None or "items" not in body:
                raise _v3_error(resp, body)
            items.extend(body["items"])
            following = (body.get("pagination") or {}).get("next")
            if not following:
                return items
            # `next` is a complete URL. Take only the cursor out of it: the key must never
            # follow an address from an answer to some other server.
            cursor = (parse_qs(urlsplit(following).query).get("after") or [None])[0]
            if not cursor or cursor == after:
                raise SmartBillError("SmartBill a trimis o listă incompletă. Reîncearcă.")
            after = cursor

    def _read_with_retries(self, call, what: str, retry_status: frozenset[int],
                           ) -> tuple[requests.Response, dict[str, Any] | None]:
        req_id = _req_id()
        try:
            resp = with_retries(call, retry_status=retry_status, max_retry_after=_MAX_WAIT,
                                logger=self._log, op=f"SB[{req_id}] GET {what}")
        except requests.RequestException as e:
            self._log.error("[%s] GET %s failed after retries: %s", req_id, what, e)
            raise SmartBillHalt(_NO_CONNECTION) from e
        return resp, self._read(resp, req_id)

    def _read(self, resp: requests.Response, req_id: str) -> dict[str, Any] | None:
        """Log an answer and return its JSON object, None when it isn't one."""
        level = self._log.debug if resp.ok else self._log.warning
        level("[%s] <- %s body[:800]=%s", req_id, resp.status_code, redact_pii(resp.text[:800]))
        try:
            body = resp.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    @staticmethod
    def _raise_v1(resp: requests.Response, body: dict[str, Any] | None) -> None:
        error = _v1_error(resp, body)
        if error is None:
            return
        if resp.status_code == 429:
            raise SmartBillHalt(_V1Gate._blocked_message(_V1Gate.BLOCK))
        refusal = SmartBillError(f"SmartBill: {error}")
        if resp.status_code == 401 or refusal.says(_PLAN_USED_UP):
            raise SmartBillHalt(str(refusal))
        raise refusal


_NO_CONNECTION = "Nu mă pot conecta la SmartBill. Verifică internetul și reîncearcă."


def _never_connected(e: requests.RequestException) -> bool:
    """Whether not even a connection was made, so SmartBill can't have got the request."""
    if isinstance(e, requests.ConnectTimeout):
        return True
    cause = getattr(e.args[0], "reason", None) if e.args else None
    return isinstance(cause, NewConnectionError)


def _v1_error(resp: requests.Response, body: dict[str, Any] | None) -> str | None:
    """The reason a V1 request was refused, None when it wasn't. `errorText` decides, even on
    a 200."""
    if body is not None:
        if body.get("errorText"):
            return _plain(str(body["errorText"]))
        if body.get("errors"):
            return _error_list(body)
        if resp.ok:
            return None
    return f"răspuns neașteptat ({resp.status_code})."


def _v3_error(resp: requests.Response, body: dict[str, Any] | None) -> SmartBillError:
    codes = [e.get("code") for e in (body or {}).get("errors") or []]
    known = next((_V3_MESSAGES[c] for c in codes if c in _V3_MESSAGES), None)
    text = known or (_error_list(body) if codes else f"răspuns neașteptat ({resp.status_code}).")
    kind = SmartBillHalt if resp.status_code in (401, 403, 429) else SmartBillError
    return kind(f"SmartBill (API V3): {text}")


def _error_list(body: dict[str, Any]) -> str:
    return "; ".join(
        f"{e.get('message') or e.get('code')}" + (f" [{e['param']}]" if e.get("param") else "")
        for e in body["errors"]
    )


def _plain(text: str) -> str:
    """An errorText without its HTML. Some carry a hidden <div> with help for SmartBill's own
    pages; that part is dropped."""
    text = re.split(r"<div\b", text, maxsplit=1, flags=re.I)[0]
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", text)).split())


def _req_id() -> str:
    return f"{next(_req_counter):04d}-{uuid.uuid4().hex[:6]}"
