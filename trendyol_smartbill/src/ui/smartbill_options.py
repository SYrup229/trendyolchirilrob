"""
Choosing the invoice series for each country and the gestiune, from what the SmartBill
account has. Used by the setup wizard and by Settings.
"""
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QFormLayout, QLabel, QMessageBox, QPushButton, QWidget

from src.i18n import t
from src.services.invoicing import COUNTRY_VAT
from src.services.sync import SmartBillAccount, build_smartbill_client, read_smartbill_account
from src.storage.repo import SERIES_COUNTRIES, SERIES_OTHER, Repo
from src.ui.widgets import BusyDialog, ComboBox, TaskRunner

_COUNTRY_LABELS = {
    "RO": "România", "BG": "Bulgaria", "GR": "Grecia", "HU": "Ungaria", "HR": "Croația",
    SERIES_OTHER: "alte țări",
}

# What the shop calls its series; suggested where the account has one by that name, in
# capitals or not.
_USUAL_SERIES = {"RO": "ECH", "BG": "BG", "GR": "GR", "HU": "UNG", "HR": "HR"}


class SmartBillOptions(QObject):
    """Rows for a QFormLayout: add_to(form), then load() or show_account() to fill them with
    the account's lists, and save() to store the choices."""

    changed = Signal()

    def __init__(self, repo: Repo, parent: QWidget):
        super().__init__(parent)
        self.repo = repo
        self.warehouse = ComboBox()
        self.series = {country: ComboBox() for country in (*SERIES_COUNTRIES, SERIES_OTHER)}
        # Only before the first choice: "as the other countries" is a choice too.
        self._suggest = not any(repo.own_series(country) for country in self.series)
        for combo in (self.warehouse, *self.series.values()):
            combo.setMinimumWidth(240)
            combo.currentIndexChanged.connect(self.changed)
        self.warehouse.setToolTip(
            "Gestiunea din care se scade stocul. „Automat” ia fiecare produs din gestiunea în care "
            "are cel mai mult stoc.")
        self.series[SERIES_OTHER].setToolTip(
            "Seria pentru țările care nu apar mai sus sau care nu au o serie aleasă.")

        self.load_btn = QPushButton(t("Refresh from SmartBill"))
        self.load_btn.clicked.connect(self.load)
        self.notice = QLabel("")
        self.notice.setObjectName("badge-warn")
        self.notice.setWordWrap(True)
        self.notice.setVisible(False)
        self.reset()

    def add_to(self, form: QFormLayout) -> None:
        for country, combo in self.series.items():
            form.addRow(f"Serie facturi — {_COUNTRY_LABELS[country]}", combo)
        form.addRow("Gestiune SmartBill", self.warehouse)
        form.addRow("", self.load_btn)
        form.addRow("", self.notice)

    def reset(self) -> None:
        """Back to what's saved. Without the account's lists, only the saved choice is there."""
        for country, combo in self.series.items():
            saved = self.repo.own_series(country)
            self._fill(combo, _no_series(country), [saved] if saved else [], saved)
        saved = self.repo.smartbill_warehouse()
        self._fill(self.warehouse, _ANY_WAREHOUSE, [saved] if saved else [], saved)

    def load(self) -> None:
        """Ask SmartBill what the account has, and offer that."""
        def job(progress):
            progress("Citesc seriile și gestiunile din SmartBill…")
            return read_smartbill_account(build_smartbill_client(self.repo))

        outcome: dict = {}
        dlg = BusyDialog("SmartBill", "Mă conectez…", self.parent(), closable=False)
        runner = TaskRunner(job, self)
        runner.progress.connect(dlg.set_message)
        runner.done.connect(lambda account: (outcome.update(account=account), dlg.accept()))
        runner.failed.connect(lambda msg: (outcome.update(error=msg), dlg.accept()))
        runner.start()
        dlg.exec()
        if "error" in outcome:
            QMessageBox.critical(self.parent(), t("Refresh from SmartBill"),
                                 f"Nu am putut citi seriile și gestiunile din SmartBill:\n{outcome['error']}")
            return
        self.show_account(outcome["account"])

    def show_account(self, account: SmartBillAccount) -> None:
        """Offer what the account has. What was chosen stays chosen, if it still exists."""
        gone = []
        for country, combo in self.series.items():
            chosen = combo.currentData()
            if chosen and chosen not in account.series:
                gone.append(f"seria {chosen}")
            if self._suggest and not chosen:
                chosen = next((s for s in account.series if s.upper() == _USUAL_SERIES.get(country)), "")
            self._fill(combo, _no_series(country), account.series, chosen)
        self._suggest = False
        chosen = self.warehouse.currentData()
        if chosen and chosen not in account.warehouses:
            gone.append(f"gestiunea {chosen}")
        self._fill(self.warehouse, _ANY_WAREHOUSE, account.warehouses, chosen)

        notes = []
        if gone:
            notes.append("Nu mai există în SmartBill: " + ", ".join(gone) + ". Alege din nou.")
        if not account.series:
            notes.append("Contul SmartBill nu are nicio serie de facturi. Adaug-o acolo "
                         "(Configurare → Serii), apoi apasă din nou „Încarcă din SmartBill”.")
        missing = [f"{vat:g}% ({_COUNTRY_LABELS[country]})" for country, vat in COUNTRY_VAT.items()
                   if not any(abs(vat - have) < 0.01 for have in account.vat_percents)]
        if missing:
            notes.append("Cote TVA care lipsesc din SmartBill: " + ", ".join(missing) + ". Facturile către "
                         "aceste țări pot fi trimise abia după ce le adaugi (Configurare → Cote TVA).")
        self.notice.setText("\n".join(notes))
        self.notice.setVisible(bool(notes))
        self.changed.emit()

    def is_complete(self) -> bool:
        """Whether invoices to Romania have a series; the other countries may not be used."""
        return bool(self.series["RO"].currentData() or self.series[SERIES_OTHER].currentData())

    def save(self) -> bool:
        """Store the choices. Returns whether a series changed, which drafts have to follow."""
        changed = False
        for country, combo in self.series.items():
            chosen = combo.currentData()
            if chosen != self.repo.own_series(country):
                self.repo.set_setting(f"series_{country}", chosen)
                changed = True
        self.repo.set_setting("smartbill_warehouse", self.warehouse.currentData())
        return changed

    @staticmethod
    def _fill(combo: ComboBox, none_label: str, names: list[str], chosen: str) -> None:
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(none_label, "")
        for name in names:
            combo.addItem(name, name)
        combo.setCurrentIndex(max(0, combo.findData(chosen)) if chosen else 0)
        combo.blockSignals(False)


_ANY_WAREHOUSE = "Automat (unde are stoc produsul)"


def _no_series(country: str) -> str:
    return "(nicio serie)" if country == SERIES_OTHER else "(ca la alte țări)"
