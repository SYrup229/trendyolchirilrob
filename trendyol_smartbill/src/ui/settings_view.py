import os
import subprocess
import sys

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QScrollArea, QVBoxLayout, QWidget,
)

from src.config import DEFAULT_INVOICE_CURRENCY, DEFAULT_INVOICE_LANGUAGE
from src.i18n import t
from src.logging_setup import log_dir
from src.services import sync as sync_svc
from src.storage.repo import Repo
from src.ui.setup_wizard import SetupWizard
from src.ui.smartbill_options import SmartBillOptions
from src.ui.widgets import BusyDialog, DoubleSpinBox, SpinBox, TaskRunner


class SettingsView(QWidget):
    poll_changed = Signal()
    data_synced = Signal()       # fired after SmartBill/Trendyol re-sync completes
    mappings_reset = Signal(int) # fired after wiping mappings; payload = # removed
    invoicing_changed = Signal() # saved something that decides which orders get drafts, or what's in them

    def __init__(self, repo: Repo):
        super().__init__()
        self.repo = repo

        title = QLabel(t("Settings"))
        title.setObjectName("title")

        self.poll = SpinBox()
        self.poll.setRange(60, 24 * 3600)
        self.poll.setSuffix(" secunde")
        self.poll.setSingleStep(30)
        self.poll.setValue(int(repo.poll_seconds()))

        self.vat = DoubleSpinBox()
        self.vat.setRange(0.0, 100.0)
        self.vat.setDecimals(2)
        self.vat.setSuffix(" %")
        self.vat.setValue(float(repo.default_vat()))

        self.options = SmartBillOptions(repo, self)
        self.language = QLineEdit(repo.invoice_language())
        self.language.setToolTip("RO, EN, DE, FR, IT, ES sau o limbă definită în SmartBill "
                                 "(Configurare → Limbi). Una necunoscută dă facturi în română.")
        self.currency = QLineEdit(repo.invoice_currency())

        self.company_name = QLineEdit(repo.get_setting("company_name") or "")
        self.company_address = QLineEdit(repo.get_setting("company_address") or "")
        self.company_extra = QLineEdit(repo.get_setting("company_extra") or "")

        self.smartbill_dry_run = QCheckBox(t("Dry run (don't actually POST to SmartBill)"))
        self.smartbill_dry_run.setChecked(repo.smartbill_dry_run())
        self.smartbill_dry_run.setToolTip(
            "Scrie payload-ul SmartBill în app.log fără a face cererea HTTP. "
            "Folosește pentru a verifica ce s-ar trimite, înainte de a trimite efectiv."
        )

        self.invoice_all_statuses = QCheckBox(
            "Facturează comenzile cu orice status (în afară de Cancelled, UnPacked și Awaiting)")
        self.invoice_all_statuses.setChecked(repo.invoice_all_statuses())
        self.invoice_all_statuses.setToolTip(
            "Bifat: se creează facturi și apar în tabul Facturi comenzile cu orice status "
            "(Created, Picking etc.), nu doar cele expediate. Excluse: Cancelled, Awaiting "
            "(plata nu e încă confirmată) și UnPacked (pachetul original al unei comenzi "
            "împărțite de Trendyol — părțile lui se facturează separat)."
        )

        self.send_without_stock = QCheckBox(
            "Trimite facturile și fără stoc în SmartBill (fără descărcare de gestiune)")
        self.send_without_stock.setChecked(repo.send_without_stock())
        self.send_without_stock.setToolTip(
            "Bifat: facturile cu produse fără stoc suficient în SmartBill nu mai sunt amânate, ci "
            "se trimit fără să scadă stocul. Celelalte facturi scad stocul ca până acum. "
            "După ce adaugi NIR-ul (cu data de cel târziu ziua facturii), descarcă gestiunea în "
            "SmartBill: Rapoarte → Documente fără descărcare de gestiune."
        )

        save_btn = QPushButton(t("Save settings"))
        save_btn.setObjectName("primary")
        save_btn.clicked.connect(self._save)

        form = QFormLayout()
        form.addRow(t("Poll interval"), self.poll)
        form.addRow(t("Default VAT"), self.vat)
        self.options.add_to(form)
        form.addRow(t("Invoice language"), self.language)
        form.addRow(t("Invoice currency"), self.currency)
        form.addRow(t("Company name"), self.company_name)
        form.addRow(t("Company address"), self.company_address)
        form.addRow(t("Reg Com / IBAN / phone (optional)"), self.company_extra)
        form.addRow("", self.smartbill_dry_run)
        form.addRow("", self.invoice_all_statuses)
        form.addRow("", self.send_without_stock)

        # --- sync buttons ---
        sync_label = QLabel(t("Re-sync data"))
        sync_label.setObjectName("title")
        sync_hint = QLabel(t(
            "Pull the latest products/listings from SmartBill and Trendyol. "
            "Existing mappings are preserved as long as the Trendyol listing keeps its ID."
        ))
        sync_hint.setObjectName("subtitle")
        sync_hint.setWordWrap(True)

        btn_sync_smartbill = QPushButton(t("Re-sync SmartBill products"))
        btn_sync_smartbill.clicked.connect(self._sync_smartbill)
        btn_sync_trendyol = QPushButton(t("Re-sync Trendyol listings"))
        btn_sync_trendyol.clicked.connect(self._sync_trendyol)
        btn_sync_both = QPushButton(t("Re-sync both"))
        btn_sync_both.setObjectName("primary")
        btn_sync_both.clicked.connect(self._sync_both)

        sync_row = QHBoxLayout()
        sync_row.addWidget(btn_sync_smartbill)
        sync_row.addWidget(btn_sync_trendyol)
        sync_row.addWidget(btn_sync_both)
        sync_row.addStretch(1)

        # --- connections ---
        connect_label = QLabel("Conexiuni")
        connect_label.setObjectName("title")
        connect_hint = QLabel("Pornește din nou configurarea inițială, de exemplu după ce ai generat "
                              "un token nou. Mapările și facturile rămân.")
        connect_hint.setObjectName("subtitle")
        connect_hint.setWordWrap(True)
        btn_reconfigure = QPushButton("Reconfigurează conexiunile…")
        btn_reconfigure.clicked.connect(self._reconfigure)
        connect_row = QHBoxLayout()
        connect_row.addWidget(btn_reconfigure)
        connect_row.addStretch(1)

        # --- diagnostics ---
        diag_label = QLabel(t("Diagnostics"))
        diag_label.setObjectName("title")
        diag_hint = QLabel(
            "Cererile către Trendyol și SmartBill sunt înregistrate (fără credențiale) în acest folder. "
            "Trimite <b>trendyol.log</b> și <b>smartbill.log</b> când ceri ajutor pentru o eroare de API."
        )
        diag_hint.setObjectName("subtitle")
        diag_hint.setWordWrap(True)

        path_label = QLabel(f"<code>{log_dir()}</code>")
        path_label.setTextFormat(Qt.TextFormat.RichText)
        path_label.setWordWrap(True)
        path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        btn_open_log = QPushButton(t("Open log folder"))
        btn_open_log.clicked.connect(self._open_log_folder)

        diag_row = QHBoxLayout()
        diag_row.addWidget(btn_open_log)
        diag_row.addStretch(1)

        # --- danger zone ---
        danger_label = QLabel(t("Reset"))
        danger_label.setObjectName("title")
        danger_hint = QLabel(t(
            "Wipe every mapping between Trendyol listings and SmartBill products. "
            "All local invoices that were generated from those mappings will be deleted too. "
            "Settings, credentials, orders and SmartBill/Trendyol catalogs are NOT touched."
        ))
        danger_hint.setObjectName("subtitle")
        danger_hint.setWordWrap(True)

        btn_reset_mappings = QPushButton(t("Reset all mappings…"))
        btn_reset_mappings.setObjectName("danger")
        btn_reset_mappings.clicked.connect(self._reset_mappings)

        danger_row = QHBoxLayout()
        danger_row.addWidget(btn_reset_mappings)
        danger_row.addStretch(1)

        # The page lives in a scroll area so it can never force the whole window
        # taller than a small laptop screen.
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.addWidget(title)
        layout.addLayout(form)
        layout.addWidget(save_btn)
        layout.addSpacing(20)
        layout.addWidget(sync_label)
        layout.addWidget(sync_hint)
        layout.addLayout(sync_row)
        layout.addSpacing(20)
        layout.addWidget(connect_label)
        layout.addWidget(connect_hint)
        layout.addLayout(connect_row)
        layout.addSpacing(20)
        layout.addWidget(diag_label)
        layout.addWidget(diag_hint)
        layout.addWidget(path_label)
        layout.addLayout(diag_row)
        layout.addSpacing(20)
        layout.addWidget(danger_label)
        layout.addWidget(danger_hint)
        layout.addLayout(danger_row)
        layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(content)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

    def refresh(self) -> None:
        self.poll.setValue(int(self.repo.poll_seconds()))
        self.vat.setValue(float(self.repo.default_vat()))
        self.options.reset()
        self.language.setText(self.repo.invoice_language())
        self.currency.setText(self.repo.invoice_currency())
        self.company_name.setText(self.repo.get_setting("company_name") or "")
        self.company_address.setText(self.repo.get_setting("company_address") or "")
        self.company_extra.setText(self.repo.get_setting("company_extra") or "")
        self.smartbill_dry_run.setChecked(self.repo.smartbill_dry_run())
        self.invoice_all_statuses.setChecked(self.repo.invoice_all_statuses())
        self.send_without_stock.setChecked(self.repo.send_without_stock())

    def _save(self) -> None:
        repo = self.repo
        currency = self.currency.text().strip() or DEFAULT_INVOICE_CURRENCY
        poll_changed = self.poll.value() != repo.poll_seconds()
        all_statuses_changed = self.invoice_all_statuses.isChecked() != repo.invoice_all_statuses()
        in_drafts_changed = self.vat.value() != repo.default_vat() or currency != repo.invoice_currency()
        in_drafts_changed |= self.options.save()

        repo.set_setting("poll_seconds", str(self.poll.value()))
        repo.set_setting("default_vat", f"{self.vat.value():g}")
        repo.set_setting("invoice_language", self.language.text().strip() or DEFAULT_INVOICE_LANGUAGE)
        repo.set_setting("invoice_currency", currency)
        repo.set_setting("company_name", self.company_name.text().strip())
        repo.set_setting("company_address", self.company_address.text().strip())
        repo.set_setting("company_extra", self.company_extra.text().strip())
        repo.set_setting("smartbill_dry_run", "1" if self.smartbill_dry_run.isChecked() else "0")
        repo.set_setting("invoice_all_statuses", "1" if self.invoice_all_statuses.isChecked() else "0")
        repo.set_setting("send_without_stock", "1" if self.send_without_stock.isChecked() else "0")
        if in_drafts_changed:
            repo.mark_drafts_stale()
        if poll_changed:
            self.poll_changed.emit()
        if in_drafts_changed or all_statuses_changed:
            self.invoicing_changed.emit()
        QMessageBox.information(self, "Salvat", "Setările au fost salvate.")

    def _reconfigure(self) -> None:
        SetupWizard(self.repo, self).exec()
        # Each page stores its part when it's passed, so even a wizard closed halfway may
        # have changed something.
        self.refresh()
        self.data_synced.emit()
        self.invoicing_changed.emit()

    def _sync_smartbill(self) -> None:
        self._run_sync(lambda p: (sync_svc.sync_smartbill_products(self.repo, progress=p), 0), "Sincronizare produse SmartBill…")

    def _sync_trendyol(self) -> None:
        self._run_sync(lambda p: (0, sync_svc.sync_trendyol_listings(self.repo, progress=p)), "Sincronizare produse Trendyol…")

    def _sync_both(self) -> None:
        def job(progress):
            a = sync_svc.sync_smartbill_products(self.repo, progress=progress)
            b = sync_svc.sync_trendyol_listings(self.repo, progress=progress)
            return a, b
        self._run_sync(job, "Sincronizare…")

    def _reset_mappings(self) -> None:
        # Count both tables — variants (SmartBill → many Trendyol) and bundles
        # (Trendyol → many SmartBill).
        n_v = sum(self.repo.count_variants_per_smartbill().values())
        n_b = sum(self.repo.count_components_per_listing().values())
        total = n_v + n_b
        if total == 0:
            QMessageBox.information(self, t("Reset"), "Nu există mapări de șters.")
            return
        confirmed = QMessageBox.warning(
            self,
            t("Reset"),
            f"Această acțiune șterge {n_v} variante + {n_b} componente de pachete "
            f"({total} mapări) și toate facturile locale derivate. Sigur continui?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirmed != QMessageBox.StandardButton.Yes:
            return
        removed = self.repo.delete_all_mappings()
        QMessageBox.information(self, t("Reset"), f"Șterse {removed} mapări (variante + pachete).")
        self.mappings_reset.emit(removed)

    def _open_log_folder(self) -> None:
        path = str(log_dir())
        try:
            if sys.platform.startswith("win"):
                os.startfile(path)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as e:
            QMessageBox.warning(self, "Nu pot deschide folderul", f"{path}\n\n{e}")

    def _run_sync(self, fn, start_msg: str) -> None:
        dlg = BusyDialog("Sincronizare", start_msg, self)
        runner = TaskRunner(fn, self)
        runner.progress.connect(dlg.set_message)

        def on_done(result):
            dlg.accept()
            n_smartbill, n_tr = result
            parts = []
            if n_smartbill: parts.append(f"{n_smartbill} produse SmartBill")
            if n_tr: parts.append(f"{n_tr} anunțuri Trendyol")
            QMessageBox.information(self, "Sincronizare finalizată",
                                    "Salvate: " + (", ".join(parts) if parts else "0 elemente") + ".")
            # Tell the main window the catalog has new data so it can refresh dependent views.
            self.data_synced.emit()

        def on_failed(msg):
            dlg.reject()
            QMessageBox.critical(self, "Sincronizare eșuată", msg)

        runner.done.connect(on_done)
        runner.failed.connect(on_failed)
        runner.start()
        dlg.exec()
