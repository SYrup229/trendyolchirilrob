"""
Sending invoices to SmartBill: checking stock for the whole batch, issuing them one by one,
and finding out whether an invoice exists after SmartBill's answer to it got lost.

SmartBill doesn't recognise a repeated request, so sending the same invoice twice issues two
of them. That's why every send is first noted on its row (`send_attempt`), and why a row that
still has such a note is looked up in SmartBill before it's sent again.
"""
import json
import time
from collections import defaultdict
from dataclasses import dataclass, field, fields
from datetime import date, datetime
from typing import Any, Callable

from src.api.smartbill import (
    ISSUE_TIMEOUT, SmartBillClient, SmartBillError, SmartBillHalt, SmartBillNoAnswer, pdf_link,
)
from src.logging_setup import get_app_logger
from src.services.invoicing import (
    InvoicePreview, InvoicePreviewLine, build_preview, build_smartbill_payload, invoice_record,
    notify_trendyol_of_invoice, refresh_local_drafts,
)
from src.services.sync import build_smartbill_client
from src.storage.repo import Repo


# Seconds to wait before each look for an invoice whose answer got lost: SmartBill may still
# be busy issuing it.
_LOOKUP_PAUSES = (3, 5, 10)

# With more unknown invoices than this to go through, the user is asked instead.
_MAX_LOOKUPS = 50

# Stop the batch after this many invoices in a row that got no answer.
_MAX_NO_ANSWERS = 3

# The longest that sending one invoice can take, waiting for the rate limit included.
_IN_FLIGHT = sum(ISSUE_TIMEOUT) + 20

# Trendyol refuses a link within a moment. A failure that took longer than this many seconds
# means it isn't answering properly, and every invoice after it would wait just as long.
_TRENDYOL_PATIENCE = 3.0


@dataclass
class BatchResult:
    """How a batch went. Issued invoices are named "ECH 0057 (comanda 11610137720)", the
    others by their local number."""
    sent: list[str] = field(default_factory=list)
    # Of those sent:
    without_stock: list[str] = field(default_factory=list)  # stock wasn't deducted
    without_link: list[str] = field(default_factory=list)   # SmartBill's answer got lost
    not_notified: list[str] = field(default_factory=list)   # Trendyol doesn't have the link yet
    other_total: list[str] = field(default_factory=list)    # the total isn't the order's
    # Of those not sent, each with the reason:
    held: list[tuple[str, str]] = field(default_factory=list)  # not enough stock
    failed: list[tuple[str, str]] = field(default_factory=list)
    # Ids of those that may have been issued already; only the user can tell.
    uncertain: list[int] = field(default_factory=list)
    # How many weren't there to send any more: sent, or replaced by a new draft, meanwhile.
    gone: int = 0
    # How many weren't even tried, because the batch had to stop.
    left: int = 0

    def add(self, other: "BatchResult") -> None:
        for f in fields(self):
            setattr(self, f.name, getattr(self, f.name) + getattr(other, f.name))


def send_batch(repo: Repo, invoice_ids: list[int], progress: Callable[[str], None],
               dry_run: bool = False, force_resend: bool = False,
               sure_not_issued: bool = False) -> BatchResult:
    """
    Send invoices to SmartBill. What goes wrong with one is stamped on its row
    (`last_send_error`) and doesn't keep the others from going out, unless they would all
    run into it.

    `dry_run` (Settings → Dry run) builds and LOGS what would be sent, but sends nothing.

    `force_resend` also takes invoices that were sent before: the "Retrimite" button, after
    the user confirmed that the previous one was cancelled. A NEW invoice (new number) is
    issued and takes its place on the row.

    `sure_not_issued` skips looking for an earlier send that got no answer: the user checked
    in SmartBill that it left nothing behind.
    """
    batch = _Batch(repo, build_smartbill_client(repo), dry_run, force_resend, sure_not_issued)
    return batch.run(invoice_ids, progress)


class _Held(Exception):
    """Not sent for now: SmartBill doesn't have enough stock."""


class _Uncertain(Exception):
    """An earlier send may have issued this invoice already."""


class _Batch:
    def __init__(self, repo: Repo, client: SmartBillClient, dry_run: bool, force_resend: bool,
                 sure_not_issued: bool) -> None:
        self.repo = repo
        self.client = client
        self.dry_run = dry_run
        self.force_resend = force_resend
        self.sure_not_issued = sure_not_issued
        self.send_short = repo.send_without_stock()
        self.next_number: dict[str, int] = {}  # by series
        self.no_answers = 0                    # in a row
        self.trendyol_answers = True
        self.result = BatchResult()
        self.log = get_app_logger()

    def run(self, invoice_ids: list[int], progress: Callable[[str], None]) -> BatchResult:
        # Rebuild any draft whose inputs changed (mapping edits, remaps…), so that the table
        # shows the same thing that is being sent.
        progress("Actualizez facturile după mapările curente…")
        refresh_local_drafts(self.repo)

        progress("Verific stocul în SmartBill…")
        self._read_next_numbers()
        self.stock = _Stock(self.client, self.repo.smartbill_warehouse())

        for i, invoice_id in enumerate(invoice_ids, 1):
            progress(f"Trimitere factura {i} din {len(invoice_ids)}…")
            inv = self.repo.get_invoice(invoice_id)
            if inv is None or (inv["smartbill_sent_at"] and not self.force_resend):
                self.result.gone += 1
                continue
            halt = False
            try:
                self._send(inv)
            except Exception as e:
                self._not_sent(inv, e)
                halt = isinstance(e, SmartBillHalt)
            if halt or self.no_answers >= _MAX_NO_ANSWERS:
                self.result.left = len(invoice_ids) - i
                break
        return self.result

    def _not_sent(self, inv: dict[str, Any], e: Exception) -> None:
        self.log.error("send: invoice %s (order %s) not sent: %s", inv["id"], inv["order_number"], e)
        self.repo.record_invoice_send_error(inv["id"], str(e))
        if isinstance(e, _Uncertain):
            self.result.uncertain.append(inv["id"])
        elif isinstance(e, _Held):
            self.result.held.append((inv["number"], str(e)))
        else:
            self.result.failed.append((inv["number"], str(e)))

    # ---- one invoice ----

    def _send(self, inv: dict[str, Any]) -> None:
        order = self.repo.get_order(inv["order_id"])
        # Someone else already invoiced the order (by hand in SmartBill, another app). On a
        # resend, the link on the order is our own previous one.
        external = (order["tr_invoice_link"] or "").strip()
        if external and not self.force_resend:
            raise RuntimeError(
                f"Comanda are deja pe Trendyol o factură emisă în afara aplicației "
                f"({order['tr_invoice_number'] or external}). Nu am trimis-o, ca să nu fie dublată.")

        preview = build_preview(self.repo, inv["order_id"])
        if not preview.lines:
            raise RuntimeError("Comanda nu are produse de facturat.")
        if not preview.all_mapped:
            raise RuntimeError("Comanda are produse nemapate. Mapează-le, apoi reîncearcă.")

        if inv["send_attempt"] and not self.dry_run:
            attempt = json.loads(inv["send_attempt"])
            # Another running copy of the app is sending it, or the app was closed halfway.
            if 0 < attempt["open_until"] - time.time() <= _IN_FLIGHT:
                raise RuntimeError("Factura a fost trimisă acum câteva momente și răspunsul de la "
                                   "SmartBill încă nu a venit. Reîncearcă peste 3 minute.")
            if not self.sure_not_issued:
                self._read_next_numbers()
                number = self._find_issued(inv["id"], attempt)
                if number is not None:
                    self._issued(inv, preview, {"series": attempt["series"], "number": number})
                    return

        plan = self.stock.plan(preview.lines)
        if plan.shortages:
            self.log.info("send: order %s is short on stock: %s", preview.order_number,
                          "; ".join(plan.shortages))
            if not self.send_short and not self.dry_run:
                raise _Held("Amânată — stoc SmartBill insuficient: " + "; ".join(plan.shortages)
                            + ". Adaugă NIR în SmartBill și retrimite.")
        # SmartBill only offers this per invoice, so it covers every line on it.
        use_stock = self.stock.active and not (plan.shortages and self.send_short)

        payload = build_smartbill_payload(self.repo, preview, self.client, use_stock, plan.warehouses)
        if payload["seriesName"] not in self.next_number:
            raise RuntimeError(f"Seria „{payload['seriesName']}” nu există în SmartBill. "
                               "Alege alta în Setări, apoi reîncearcă.")
        if self.dry_run:
            self.log.warning("DRY-RUN send for invoice %s (order %s): payload=%s", inv["id"],
                             preview.order_number, json.dumps(payload, ensure_ascii=False)[:4000])
            self.stock.take(plan)
            self.result.sent.append(f"{inv['number']} (comanda {preview.order_number})")
            return

        try:
            answer = self._post(inv, payload, preview)
        except SmartBillNoAnswer:
            raise
        except SmartBillError as e:
            if not (use_stock and self.send_short and e.says("stoc insuficient", "nicio achizitie")):
                raise
            # Short after all, e.g. sold somewhere else since the check.
            self.log.warning("send: order %s, issuing without stock deduction: %s",
                             preview.order_number, e)
            use_stock = payload["useStock"] = False
            answer = self._post(inv, payload, preview)

        label = self._issued(inv, preview, answer)
        if use_stock:
            self.stock.take(plan)
        elif self.stock.active:
            self.result.without_stock.append(label)

    def _post(self, inv: dict[str, Any], payload: dict[str, Any],
              preview: InvoicePreview) -> dict[str, Any]:
        """Issue the invoice. Returns SmartBill's answer, or just the series and number when
        the answer got lost but the invoice is there."""
        series = payload["seriesName"]
        attempt = {
            "at": datetime.now().strftime("%d.%m.%Y %H:%M"),
            "order_number": preview.order_number,
            "series": series,
            "next_number": self.next_number[series],
            "last_issued_id": self.repo.last_issued_id(),
            "total": preview.total_gross,
            "open_until": time.time() + _IN_FLIGHT,
        }
        if not self.repo.note_send(inv, attempt):
            raise RuntimeError("Lista de facturi s-a actualizat între timp. Reîncearcă.")
        try:
            answer = self.client.create_invoice(payload)
        except SmartBillNoAnswer as e:
            self.no_answers += 1
            self.log.warning("send: no answer for order %s, looking for the invoice: %s",
                             preview.order_number, e)
            # The attempt stays noted: should it turn up later, the next send finds it.
            self.repo.note_send(inv, {**attempt, "open_until": 0})
            number = self._look_for(inv["id"], attempt)
            if number is None:
                raise SmartBillNoAnswer(
                    f"{e} Factura nu apare în SmartBill, deci nu a fost emisă. Trimite-o din nou.") from e
            return {"series": series, "number": number}
        except SmartBillError:
            self.no_answers = 0
            self.repo.note_send(inv, None)
            raise
        self.no_answers = 0
        return {"series": series, **answer}

    def _issued(self, inv: dict[str, Any], preview: InvoicePreview, answer: dict[str, Any]) -> str:
        """Record an invoice that SmartBill issued, tell Trendyol, and check its total.
        Returns the label it has in the result."""
        series, number = answer["series"], str(answer["number"])
        link = pdf_link(answer.get("documentViewUrl"))
        self.repo.mark_sent_to_smartbill(
            inv["id"], invoice_record(preview, series, number, date.today()), link, answer)
        if number.isdigit():
            self.next_number[series] = max(self.next_number.get(series, 0), int(number) + 1)
        label = f"{series} {number} (comanda {preview.order_number})"
        self.log.info("send: order %s issued as %s %s", preview.order_number, series, number)
        self.result.sent.append(label)

        warnings = []
        if link:
            if not self._notify_trendyol(inv["id"]):
                self.result.not_notified.append(label)
        else:
            self.result.without_link.append(label)
            warnings.append(
                f"Emisă ca {series} {number}, dar răspunsul SmartBill s-a pierdut și lipsește "
                "link-ul. Descarcă PDF-ul din SmartBill și încarcă-l manual în Trendyol.")

        total = self._total_in_smartbill(series, number)
        if total is not None:
            self.repo.set_invoice_total(inv["id"], total)
            if abs(total - preview.total_gross) >= 0.005:
                self.result.other_total.append(
                    f"{label}: {total:.2f} în loc de {preview.total_gross:.2f} {preview.currency}")
                warnings.append(f"Totalul din SmartBill este {total:.2f} {preview.currency}, "
                                f"dar comanda are {preview.total_gross:.2f}. Verifică factura.")
        if warnings:
            self.repo.record_invoice_send_error(inv["id"], " ".join(warnings))
        return label

    def _notify_trendyol(self, invoice_id: int) -> bool:
        """Best-effort: a failure is stamped on the row, and the poller tries again."""
        if not self.trendyol_answers:
            return False
        started = time.monotonic()
        try:
            notify_trendyol_of_invoice(self.repo, invoice_id)
            return True
        except Exception as e:
            self.log.warning("send: SmartBill OK but Trendyol notification failed for "
                             "invoice %s: %s", invoice_id, e)
            self.trendyol_answers = time.monotonic() - started < _TRENDYOL_PATIENCE
            return False

    def _total_in_smartbill(self, series: str, number: str) -> float | None:
        """None when SmartBill won't tell; the invoice is issued either way."""
        try:
            return self.client.invoice_total(series, number)
        except SmartBillError as e:
            self.log.warning("send: could not read the total of %s %s: %s", series, number, e)
            return None

    # ---- after a lost answer ----

    def _read_next_numbers(self) -> None:
        self.next_number = {s["name"]: int(s.get("nextNumber") or 0) for s in self.client.list_series()}

    def _look_for(self, invoice_id: int, attempt: dict[str, Any]) -> str | None:
        """_find_issued() for a send that got no answer just now. Looks a few times, since
        SmartBill may still be busy with it; the last look counts."""
        uncertain: _Uncertain | None = None
        for pause in _LOOKUP_PAUSES:
            time.sleep(pause)
            try:
                self._read_next_numbers()
                number = self._find_issued(invoice_id, attempt)
            except _Uncertain as e:
                uncertain = e
            except SmartBillError as e:
                raise SmartBillHalt(
                    "SmartBill nu a răspuns și nu pot verifica dacă factura a fost emisă. Trimite-o "
                    "din nou mai târziu: aplicația o caută întâi în SmartBill.") from e
            else:
                uncertain = None
                if number is not None:
                    return number
        if uncertain:
            raise uncertain
        return None

    def _find_issued(self, invoice_id: int, attempt: dict[str, Any]) -> str | None:
        """
        The number that the invoice of an unanswered send got; None when it wasn't issued.
        Raises _Uncertain when that can't be told, because asking the user once too often is
        better than issuing an invoice twice.

        SmartBill tells what number a series is at, and the total of any invoice in it. So ours
        is the one with its total, among the numbers given out since that aren't accounted for.
        """
        series, first = attempt["series"], attempt["next_number"]
        following = self.next_number.get(series)
        if following == first:
            return None
        if following is not None and following > first:
            ours = self.repo.issued_numbers(series, attempt["last_issued_id"])
            unknown = [n for n in range(first, following) if n not in ours]
            if not unknown:
                return None
            if len(unknown) <= _MAX_LOOKUPS:
                # SmartBill only knows them with their zeros: "0057", not "57".
                matches = [number for number in (f"{n:04d}" for n in unknown)
                           if self._same(self.client.invoice_total(series, number), attempt["total"])]
                # Another unanswered send with the same total could just as well be its owner.
                rivals = [other for other in self.repo.other_send_attempts(invoice_id)
                          if other["series"] == series and self._same(other["total"], attempt["total"])]
                if len(matches) == 1 and not rivals:
                    return matches[0]
        raise _Uncertain(
            f"SmartBill nu a răspuns la trimiterea din {attempt['at']}, iar factura poate fi deja "
            f"emisă. Caută în SmartBill, în seria {series} de la numărul {first}, "
            f"mențiunea „Trendyol order {attempt['order_number']}”.")

    @staticmethod
    def _same(total: float | None, other: float) -> bool:
        return total is not None and abs(total - other) < 0.005


_Key = tuple[str, str]  # ("code", "ABC-1") or ("name", "Tigaie 28 cm")


@dataclass
class _StockPlan:
    """Where the products of one invoice come from."""
    warehouses: dict[int, str] = field(default_factory=dict)  # line position → gestiune
    takes: list[tuple[_Key, str, float]] = field(default_factory=list)
    shortages: list[str] = field(default_factory=list)


class _Stock:
    """
    What SmartBill has in stock, read once per batch, minus what the batch has taken since.

    SmartBill refuses invoices for more than there is, and a batch can DRAIN a product
    halfway: the first invoices pass, the rest fail although the product "had stock" when
    the user looked. Keeping count finds those before they're sent.
    """

    def __init__(self, client: SmartBillClient, warehouse: str) -> None:
        self.warehouse = warehouse  # the gestiune chosen in Settings; "" = wherever there's stock
        self.active = True          # whether the account has stock management at all
        self._had: dict[_Key, dict[str, float]] = {}
        self._left: dict[_Key, dict[str, float]] = {}
        try:
            rows = client.list_stock()
        except SmartBillError as e:
            if not e.says("modulul stoc nu este activ"):
                raise
            self.active = False
            return
        for r in rows:
            key = ("code", r["code"]) if r["code"] else ("name", r["name"])
            had = self._had.setdefault(key, defaultdict(float))
            had[r["warehouse"]] += r["quantity"]
        self._left = {key: dict(had) for key, had in self._had.items()}

        # An empty gestiune isn't in the list either, so ask before calling it missing.
        if (warehouse and all(r["warehouse"] != warehouse for r in rows)
                and all(w.get("name") != warehouse for w in client.list_warehouses())):
            raise RuntimeError(f"Gestiunea „{warehouse}” nu există în SmartBill. Alege alta în Setări.")

    def plan(self, lines: list[InvoicePreviewLine]) -> _StockPlan:
        """Pick a gestiune for each product and find those that are short. Takes nothing yet."""
        plan = _StockPlan()
        if not self.active:
            return plan
        positions: dict[_Key, list[int]] = defaultdict(list)
        for i, line in enumerate(lines):
            if not line.is_service:
                positions[self._key(line)].append(i)
        for key, where in positions.items():
            line = lines[where[0]]
            need = float(sum(lines[i].quantity for i in where))
            left = self._left.get(key, {})
            if self.warehouse:
                left = {self.warehouse: left.get(self.warehouse, 0.0)}
            fullest = max(left, key=left.get, default=None)
            if fullest is not None:
                plan.warehouses.update({i: fullest for i in where})
            if fullest is None or left[fullest] < need - 1e-6:
                plan.shortages.append(self._describe(line, key, need, left))
            else:
                plan.takes.append((key, fullest, need))
        return plan

    def take(self, plan: _StockPlan) -> None:
        for key, warehouse, quantity in plan.takes:
            self._left[key][warehouse] -= quantity

    def _key(self, line: InvoicePreviewLine) -> _Key:
        """Codes say which product it is. Names only do for stock that has no code: catalogues
        collect near-identical names."""
        code, name = line.mapped_smartbill_code, line.mapped_smartbill_name or ""
        if code and (("code", code) in self._had or ("name", name) not in self._had):
            return "code", code
        return "name", name

    def _describe(self, line: InvoicePreviewLine, key: _Key, need: float,
                  left: dict[str, float]) -> str:
        """Says what SmartBill had when the batch started, not what the batch left of it: a
        bare "0" would read as if SmartBill had none."""
        had = self._had.get(key, {})
        amount = had.get(self.warehouse, 0.0) if self.warehouse else sum(had.values())
        taken = amount - sum(left.values())
        code = f" [{line.mapped_smartbill_code}]" if line.mapped_smartbill_code else ""
        text = (f"{line.mapped_smartbill_name}{code}: factura cere {need:g}, SmartBill avea {amount:g}"
                + (f" în gestiunea {self.warehouse}" if self.warehouse else "") + " la verificare")
        if taken > 1e-6:
            text += f", din care {taken:g} deja alocate facturilor anterioare din batch"
        if sum(left.values()) >= need - 1e-6:
            text += " (împărțite: " + ", ".join(f"{w} {q:g}" for w, q in left.items() if q > 0) + ")"
        return text
