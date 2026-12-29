import hashlib

from PySide6.QtWidgets import (
    QFormLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout, QWizard, QWizardPage,
)

from src.api.smartbill import SmartBillClient
from src.api.trendyol import TrendyolClient
from src.config import APP_NAME
from src.i18n import t
from src.services import sync as sync_svc
from src.storage import credentials
from src.storage.repo import Repo
from src.ui.smartbill_options import SmartBillOptions
from src.ui.style import APP_STYLESHEET
from src.ui.widgets import BusyDialog, TaskRunner


def _fp(parts: list[str]) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


class SetupWizard(QWizard):
    def __init__(self, repo: Repo, parent=None):
        super().__init__(parent)
        self.repo = repo
        self.setWindowTitle(f"{APP_NAME} — Configurare")
        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)
        self.resize(720, 560)
        self.setStyleSheet(APP_STYLESHEET)
        self.setOption(QWizard.WizardOption.NoBackButtonOnStartPage, True)
        # Qt's stock wizard buttons render in English (no Qt translations loaded).
        self.setButtonText(QWizard.WizardButton.NextButton, "Înainte >")
        self.setButtonText(QWizard.WizardButton.BackButton, "< Înapoi")
        self.setButtonText(QWizard.WizardButton.FinishButton, "Finalizează")
        self.setButtonText(QWizard.WizardButton.CancelButton, t("Cancel"))

        self.page_welcome = WelcomePage()
        self.page_smartbill = SmartBillPage(repo)
        self.page_options = SmartBillOptionsPage(repo, self.page_smartbill)
        self.page_trendyol = TrendyolPage(repo)
        self.page_sync = InitialSyncPage(repo)

        self.addPage(self.page_welcome)
        self.addPage(self.page_smartbill)
        self.addPage(self.page_options)
        self.addPage(self.page_trendyol)
        self.addPage(self.page_sync)


class WelcomePage(QWizardPage):
    def __init__(self):
        super().__init__()
        self.setTitle(t("Welcome"))
        self.setSubTitle(t("Let's connect your SmartBill account and Trendyol seller account."))
        layout = QVBoxLayout(self)
        msg = QLabel(
            "Acest wizard:\n"
            "  1. Cere datele de conectare la SmartBill: email, cele două tokenuri API și CIF-ul.\n"
            "  2. Te lasă să alegi seriile de facturi și gestiunea.\n"
            "  3. Cere credențialele Trendyol International API și URL-ul de bază.\n"
            "  4. Importă produsele SmartBill și anunțurile Trendyol.\n\n"
            "Îl poți rula din nou oricând, din Setări."
        )
        msg.setWordWrap(True)
        layout.addWidget(msg)


class SmartBillPage(QWizardPage):
    def __init__(self, repo: Repo):
        super().__init__()
        self.repo = repo
        # What the last test found in the account; None when it wasn't tested in this run.
        self.account: sync_svc.SmartBillAccount | None = None
        self.setTitle(t("SmartBill connection"))
        self.setSubTitle(t("Credentials are stored locally, encrypted."))

        self.email = QLineEdit(repo.smartbill_email() or "")
        self.token = QLineEdit(repo.smartbill_token() or "")
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_v3 = QLineEdit(repo.smartbill_token_v3() or "")
        self.token_v3.setEchoMode(QLineEdit.EchoMode.Password)
        self.cif = QLineEdit(repo.smartbill_cif() or "")
        self.status = QLabel("")
        self.status.setWordWrap(True)

        form = QFormLayout()
        form.addRow(t("Account email"), self.email)
        form.addRow("Token API V1", self.token)
        form.addRow("Token API V3", self.token_v3)
        form.addRow(t("Company CIF"), self.cif)

        hint = QLabel(
            "Le găsești în SmartBill, la Contul meu → Integrări, secțiunea API: emailul, tokenul V1 "
            "și CIF-ul sunt afișate acolo, iar tokenul V3 se generează tot de acolo."
        )
        hint.setWordWrap(True)
        hint.setObjectName("subtitle")

        test_btn = QPushButton(t("Test connection"))
        test_btn.clicked.connect(self._test)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(hint)
        layout.addWidget(test_btn)
        layout.addWidget(self.status)
        layout.addStretch(1)

        # If the current credentials match the last successfully-tested fingerprint,
        # don't force the user to click "Test connection" again.
        self._tested = self._fingerprint() == repo.get_setting("smartbill_tested_fp")
        if self._tested:
            self.status.setText(t("Connected previously — Next to continue, or re-test if anything changed."))
            self.status.setObjectName("badge-ok")
        # any field edit invalidates the cached pass
        for w in (self.email, self.token, self.token_v3, self.cif):
            w.textChanged.connect(self._mark_untested)

    def _values(self) -> list[str]:
        return [w.text().strip() for w in (self.email, self.token, self.token_v3, self.cif)]

    def _fingerprint(self) -> str:
        return _fp(self._values())

    def _show_status(self, text: str, badge: str) -> None:
        self.status.setText(text)
        self.status.setObjectName(badge)
        self.style().polish(self.status)

    def _mark_untested(self) -> None:
        if self._tested:
            self._tested = False
            self.account = None
            self._show_status(t("Credentials changed — please re-test."), "badge-warn")
            self.completeChanged.emit()

    def _test(self) -> None:
        email, token, token_v3, cif = self._values()
        if not (email and token and token_v3 and cif):
            self._show_status("Completează emailul, ambele tokenuri și CIF-ul.", "badge-err")
            return
        client = SmartBillClient(email=email, token=token, token_v3=token_v3, cif=cif)
        dlg = BusyDialog(t("Test connection"), "Mă conectez la SmartBill…", self, closable=False)
        runner = TaskRunner(lambda progress: sync_svc.read_smartbill_account(client), self)

        def on_done(account):
            self.account = account
            self._tested = True
            self.repo.set_setting("smartbill_tested_fp", self._fingerprint())
            self._show_status(t("Connected successfully."), "badge-ok")
            dlg.accept()

        def on_failed(msg):
            self._show_status(f"Conectare eșuată: {msg}", "badge-err")
            dlg.accept()

        runner.done.connect(on_done)
        runner.failed.connect(on_failed)
        runner.start()
        dlg.exec()
        self.completeChanged.emit()

    def isComplete(self) -> bool:  # noqa: N802
        return self._tested

    def validatePage(self) -> bool:  # noqa: N802
        email, token, token_v3, cif = self._values()
        self.repo.set_setting("smartbill_email", email)
        self.repo.set_setting("smartbill_cif", cif)
        self.repo.set_smartbill_token(token)
        self.repo.set_smartbill_token_v3(token_v3)
        return True


class SmartBillOptionsPage(QWizardPage):
    def __init__(self, repo: Repo, connection: SmartBillPage):
        super().__init__()
        self.repo = repo
        self._connection = connection
        self.setTitle("Serii de facturi și gestiune")
        self.setSubTitle("Alege seria pe care se emit facturile pentru fiecare țară și gestiunea din care "
                         "se scade stocul. Seria pentru România este obligatorie.")
        self.options = SmartBillOptions(repo, self)
        self.options.changed.connect(self.completeChanged)
        form = QFormLayout(self)
        self.options.add_to(form)

    def initializePage(self) -> None:  # noqa: N802
        if self._connection.account is not None:
            self.options.show_account(self._connection.account)
        else:
            self.options.load()

    def isComplete(self) -> bool:  # noqa: N802
        return self.options.is_complete()

    def validatePage(self) -> bool:  # noqa: N802
        if self.options.save():
            self.repo.mark_drafts_stale()
        return True


class TrendyolPage(QWizardPage):
    def __init__(self, repo: Repo):
        super().__init__()
        self.repo = repo
        self.setTitle(t("Trendyol connection"))
        self.setSubTitle(t("Enter the base URL and your seller credentials for Trendyol International."))

        # Nothing saved here yet: start with the connection from the Oblio app, if there is one.
        oblio_app = {} if repo.trendyol_api_key() else credentials.trendyol_from_oblio_app()

        self.base_url = QLineEdit(repo.trendyol_base_url() or oblio_app.get("trendyol_base_url")
                                  or "https://apigw.trendyol.com/integration")
        self.seller_id = QLineEdit(repo.trendyol_seller_id() or oblio_app.get("trendyol_seller_id", ""))
        self.integration_ref = QLineEdit(repo.trendyol_integration_ref()
                                         or oblio_app.get("trendyol_integration_ref", ""))
        self.api_key = QLineEdit(repo.trendyol_api_key() or oblio_app.get("trendyol_api_key", ""))
        self.api_secret = QLineEdit(repo.trendyol_api_secret() or oblio_app.get("trendyol_api_secret", ""))
        self.api_secret.setEchoMode(QLineEdit.EchoMode.Password)
        self.status = QLabel("")
        self.status.setWordWrap(True)

        form = QFormLayout()
        form.addRow(t("Base URL"), self.base_url)
        form.addRow(t("Seller ID (ID entitate)"), self.seller_id)
        form.addRow(t("Integration reference (Cod referință)"), self.integration_ref)
        form.addRow(t("API key (Cheie API)"), self.api_key)
        form.addRow(t("API secret (Secret API)"), self.api_secret)

        hint = QLabel(
            "Sfat: Trendyol International (RO/GR/BG) folosește prefixul <b>/integration/international</b>. "
            "Trendyol Turcia folosește <b>/integration</b>. Dacă primești eroarea 556 'Service Unavailable' "
            "de la Cloudflare, ai nimerit tenant-ul greșit — verifică să ai <b>/international</b> în URL."
        )
        hint.setWordWrap(True)
        hint.setObjectName("subtitle")

        test_btn = QPushButton(t("Test connection"))
        test_btn.clicked.connect(self._test)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(hint)
        layout.addWidget(test_btn)
        layout.addWidget(self.status)
        layout.addStretch(1)

        self._tested = self._fingerprint() == repo.get_setting("trendyol_tested_fp")
        if self._tested:
            self.status.setText(t("Connected previously — Next to continue, or re-test if anything changed."))
            self.status.setObjectName("badge-ok")
        elif oblio_app:
            self.status.setText("Datele au fost preluate din aplicația „Trendyol ↔ Oblio”. "
                                "Testează conexiunea pentru a continua.")
        for w in (self.base_url, self.seller_id, self.integration_ref, self.api_key, self.api_secret):
            w.textChanged.connect(self._mark_untested)

    def _fingerprint(self) -> str:
        return _fp([
            self.base_url.text().strip(), self.seller_id.text().strip(),
            self.integration_ref.text().strip(),
            self.api_key.text().strip(), self.api_secret.text().strip(),
        ])

    def _mark_untested(self) -> None:
        if self._tested:
            self._tested = False
            self.status.setText(t("Credentials changed — please re-test."))
            self.status.setObjectName("badge-warn")
            self.style().polish(self.status)
            self.completeChanged.emit()

    def _test(self) -> None:
        base = self.base_url.text().strip()
        sid = self.seller_id.text().strip()
        key = self.api_key.text().strip()
        sec = self.api_secret.text().strip()
        ref = self.integration_ref.text().strip() or None
        if not (base and sid and key and sec):
            self.status.setText(t("Please fill all fields (integration reference is optional for Trendyol TR)."))
            self.status.setObjectName("badge-err")
            self.style().polish(self.status)
            return
        try:
            client = TrendyolClient(base_url=base, seller_id=sid, api_key=key, api_secret=sec, integration_ref=ref)
            client.test_connection()
        except Exception as e:
            self.status.setText(f"Conectare eșuată: {e}")
            self.status.setObjectName("badge-err")
            self.style().polish(self.status)
            return
        self.status.setText(t("Connected successfully."))
        self.status.setObjectName("badge-ok")
        self.style().polish(self.status)
        self.repo.set_setting("trendyol_tested_fp", self._fingerprint())
        self._tested = True
        self.completeChanged.emit()

    def isComplete(self) -> bool:  # noqa: N802
        return self._tested

    def validatePage(self) -> bool:  # noqa: N802
        self.repo.set_setting("trendyol_base_url", self.base_url.text().strip())
        self.repo.set_setting("trendyol_seller_id", self.seller_id.text().strip())
        self.repo.set_setting("trendyol_integration_ref", self.integration_ref.text().strip())
        self.repo.set_trendyol_api_key(self.api_key.text().strip())
        self.repo.set_trendyol_api_secret(self.api_secret.text().strip())
        return True


class InitialSyncPage(QWizardPage):
    def __init__(self, repo: Repo):
        super().__init__()
        self.repo = repo
        self.setTitle(t("Initial sync"))
        self.setSubTitle(t("Pull your SmartBill products and Trendyol listings now."))

        self.status = QLabel(t("Ready to sync."))
        self.status.setWordWrap(True)
        self.sync_btn = QPushButton(t("Run initial sync"))
        self.sync_btn.setObjectName("primary")
        self.sync_btn.clicked.connect(self._run_sync)

        layout = QVBoxLayout(self)
        layout.addWidget(self.sync_btn)
        layout.addWidget(self.status)
        layout.addStretch(1)

        self._done = False

    def initializePage(self) -> None:  # noqa: N802
        # When the setup is run again, the products of the same company are here already.
        self._done = (self.repo.has_smartbill_products()
                      and self.repo.get_setting("synced_cif") == self.repo.smartbill_cif())
        if self._done:
            self.status.setText("Produsele sunt deja importate. Poți finaliza sau le poți sincroniza din nou.")

    def isComplete(self) -> bool:  # noqa: N802
        return self._done

    def _run_sync(self) -> None:
        repo = self.repo
        dlg = BusyDialog(t("Initial sync"), "Pornire…", self)

        def job(progress):
            n_smartbill = sync_svc.sync_smartbill_products(repo, progress=progress)
            n_tr = sync_svc.sync_trendyol_listings(repo, progress=progress)
            return n_smartbill, n_tr

        runner = TaskRunner(job, self)
        runner.progress.connect(dlg.set_message)

        def on_done(result):
            n_smartbill, n_tr = result
            dlg.accept()
            self.status.setText(f"Importate: {n_smartbill} produse SmartBill și {n_tr} anunțuri Trendyol.")
            self.status.setObjectName("badge-ok")
            self.style().polish(self.status)
            self._done = True
            self.completeChanged.emit()

        def on_failed(msg):
            dlg.reject()
            QMessageBox.critical(self, "Sincronizare eșuată", msg)
            self.status.setText(f"Sincronizare eșuată: {msg}")
            self.status.setObjectName("badge-err")
            self.style().polish(self.status)

        runner.done.connect(on_done)
        runner.failed.connect(on_failed)
        runner.start()
        dlg.exec()
