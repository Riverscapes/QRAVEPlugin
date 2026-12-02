"""Tools -> "Diagnose Connection to Data Exchange": a support tool with a copy button.

The dialog exists so that a user who cannot upload can produce a report the team
can actually read, without a screen-share.  It:

* runs the probes in :mod:`src.classes.diagnostics` (off the GUI thread, so the
  window stays responsive),
* streams each result as it arrives,
* renders the final report as plain text, and
* offers **Copy report** (the whole thing onto the clipboard, ready to paste into
  an email) and **Save as .txt**.

The QGIS/Qt network probe is the one part that must run on the GUI thread, so the
dialog performs it up front and hands the runner a cache lookup.
"""

from __future__ import annotations

import os
import threading
import time

from qgis.core import Qgis
from qgis.PyQt.QtCore import QEventLoop, QTimer, QUrl, pyqtSignal, pyqtSlot
from qgis.PyQt.QtGui import QFont, QGuiApplication
from qgis.PyQt.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from .classes.diagnostics import (
    API_URI,
    FAIL,
    REQUEST_TIMEOUT,
    WARN,
    Check,
    DiagnosticsReport,
    DiagnosticsRunner,
    QtProbeResult,
)
from .classes.settings import CONSTANTS
from .compat import CLIPBOARD_MODE, FONT_MONOSPACE, PLAINTEXT_NO_WRAP, TEXT_BROWSER_INTERACTION

# How long the Qt probe may take before it is abandoned.
QT_PROBE_TIMEOUT_MS = REQUEST_TIMEOUT * 1000


class NetworkDiagnosticsDialog(QDialog):
    """Dialog that runs the Data Exchange connectivity diagnostics and reports them.

    Args:
        iface: the QGIS interface, used for the message bar (may be None).
        parent: parent widget.
        log: optional ``(message, level)`` callable that writes to the QGIS message
            log; typically ``Settings().log``.
        extra_url: an initial value for the "extra URL" box (e.g. a presigned
            upload URL copied out of the upload log).
    """

    # Emitted from the worker thread; queued to the GUI thread.
    check_ready = pyqtSignal(object)
    run_finished = pyqtSignal(object)
    run_failed = pyqtSignal(str)

    def __init__(self, iface=None, parent=None, log=None, extra_url: str = ""):
        super().__init__(parent)
        self.iface = iface
        self.log = log
        self.setWindowTitle("Diagnose Connection to the Data Exchange")
        self.setMinimumSize(900, 640)

        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._report: DiagnosticsReport | None = None
        self._qt_probe_cache: dict[str, QtProbeResult | None] = {}
        self._auto_run_done = False

        self.setupUi()
        self.extraUrl.setText(extra_url or "")

        self.check_ready.connect(self._on_check_ready)
        self.run_finished.connect(self._on_run_finished)
        self.run_failed.connect(self._on_run_failed)

    # ── UI ───────────────────────────────────────────────────────────────────
    def setupUi(self) -> None:
        """Build the widget tree (mirrors the AboutDialog convention)."""
        layout = QVBoxLayout(self)

        title = QLabel(self)
        font = QFont()
        font.setPointSize(13)
        font.setBold(True)
        title.setFont(font)
        title.setText("Data Exchange connectivity report")
        layout.addWidget(title)

        blurb = QLabel(self)
        blurb.setWordWrap(True)
        blurb.setText(
            "Runs a series of read-only connection checks against the Riverscapes Data Exchange, Auth0 and the "
            "upload host. Nothing is uploaded and no project is modified. When it finishes, press "
            "<b>Copy report</b> and paste the result into an email to the Riverscapes team."
        )
        layout.addWidget(blurb)

        url_row = QHBoxLayout()
        url_label = QLabel("Extra URL (optional):", self)
        url_row.addWidget(url_label)
        self.extraUrl = QLineEdit(self)
        self.extraUrl.setPlaceholderText("Paste a presigned upload URL from the upload log to test the exact host the file bytes go to")
        url_row.addWidget(self.extraUrl, 1)
        layout.addLayout(url_row)

        # Results
        self.output = QPlainTextEdit(self)
        self.output.setReadOnly(True)
        self.output.setLineWrapMode(PLAINTEXT_NO_WRAP)
        mono = QFont("Courier New")
        mono.setStyleHint(FONT_MONOSPACE)
        mono.setPointSize(max(9, mono.pointSize()))
        self.output.setFont(mono)
        self.output.setTextInteractionFlags(TEXT_BROWSER_INTERACTION)
        layout.addWidget(self.output, 1)

        # Status line
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        self.status.setText("Not run yet.")
        layout.addWidget(self.status)

        self.progress = QProgressBar(self)
        self.progress.setRange(0, 0)  # indeterminate
        self.progress.setVisible(False)
        self.progress.setFixedHeight(6)
        layout.addWidget(self.progress)

        # Buttons
        buttons = QHBoxLayout()
        self.runBtn = QPushButton("Run diagnostics", self)
        self.runBtn.clicked.connect(self.run_diagnostics)
        buttons.addWidget(self.runBtn)

        self.copyBtn = QPushButton("Copy report", self)
        self.copyBtn.setToolTip("Copy the entire report to the clipboard so it can be pasted into an email")
        self.copyBtn.setEnabled(False)
        self.copyBtn.clicked.connect(self.copy_report)
        buttons.addWidget(self.copyBtn)

        self.saveBtn = QPushButton("Save as .txt", self)
        self.saveBtn.setEnabled(False)
        self.saveBtn.clicked.connect(self.save_report)
        buttons.addWidget(self.saveBtn)

        buttons.addStretch(1)

        self.closeBtn = QPushButton("Close", self)
        self.closeBtn.clicked.connect(self.close)
        buttons.addWidget(self.closeBtn)
        layout.addLayout(buttons)

    def showEvent(self, event) -> None:
        """Kick off the first run automatically: the user already asked for it."""
        super().showEvent(event)
        if not self._auto_run_done:
            self._auto_run_done = True
            QTimer.singleShot(50, self.run_diagnostics)

    # ── running the diagnostics ──────────────────────────────────────────────
    def run_diagnostics(self) -> None:
        """Start a run: Qt probe here, everything else on a worker thread."""
        if self._thread is not None and self._thread.is_alive():
            return

        self._cancel.clear()
        self._report = None
        self.output.setPlainText("")
        self.runBtn.setEnabled(False)
        self.copyBtn.setEnabled(False)
        self.saveBtn.setEnabled(False)
        self.progress.setVisible(True)
        self.status.setText("Testing the QGIS/Qt network stack first (this is the one check that must run on the GUI thread)...")
        QGuiApplication.processEvents()

        # The Qt probe must run on the GUI thread; do it now and hand the runner a
        # cache so its callable is thread-safe and non-blocking.
        qt_url = f"{API_URI}/auth/poll/{'A' * 24}"
        self._qt_probe_cache = {qt_url: self._probe_with_qt(qt_url)}

        self.status.setText("Running connection checks...")
        self._thread = threading.Thread(target=self._worker, name="qrave-diagnostics", daemon=True)
        self._thread.start()

    def _worker(self) -> None:
        """Body of the diagnostics thread."""
        try:
            runner = DiagnosticsRunner(
                on_check=self.check_ready.emit,
                extra_url=self._extra_url_value(),
                qt_probe=lambda url, timeout_ms: self._qt_probe_cache.get(url),
                log=self.log,
                cancel_check=self._cancel.is_set,
            )
            report = runner.run()
        except Exception as exc:  # a crash here would be invisible
            self.run_failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.run_finished.emit(report)

    def _extra_url_value(self) -> str:
        """Read the extra-URL box safely (it is touched from the worker thread)."""
        try:
            return self.extraUrl.text().strip()
        except Exception:
            return ""

    @pyqtSlot(object)
    def _on_check_ready(self, check: Check) -> None:
        """Append one completed check to the visible output."""
        self._append_check(check)

    @pyqtSlot(object)
    def _on_run_finished(self, report: DiagnosticsReport) -> None:
        """Show the canonical report text and re-enable the actions."""
        self._report = report
        self.output.setPlainText(report.text())
        self._scroll_to_top()
        self.progress.setVisible(False)
        self.runBtn.setEnabled(True)
        self.runBtn.setText("Run again")
        self.copyBtn.setEnabled(True)
        self.saveBtn.setEnabled(True)

        counts = report.counts()
        self.status.setText(f"{report.headline()}  ({counts[FAIL]} failed, {counts[WARN]} warning(s), {counts['PASS']} passed). Use 'Copy report' to paste this into an email.")
        self._notify(f"Diagnostics finished: {report.headline()}", Qgis.Warning if counts[FAIL] else Qgis.Info)

    @pyqtSlot(str)
    def _on_run_failed(self, message: str) -> None:
        """Report an unexpected failure of the tool itself."""
        self.progress.setVisible(False)
        self.runBtn.setEnabled(True)
        self.status.setText(f"The diagnostics tool itself failed: {message}")
        self.output.appendPlainText(f"\n*** The diagnostics tool failed unexpectedly: {message}")
        self._notify("Diagnostics tool failed unexpectedly", Qgis.Critical)

    def _append_check(self, check: Check) -> None:
        """Write a single streamed check result into the output pane."""
        self.output.appendPlainText(f"[{check.status:<4}] {check.name} -- {check.detail}")
        if check.status in (FAIL, WARN) and check.advice:
            for line in check.advice.splitlines():
                self.output.appendPlainText(f"         {line}")
        self._scroll_to_bottom()

    def _scroll_to_bottom(self) -> None:
        bar = self.output.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _scroll_to_top(self) -> None:
        self.output.verticalScrollBar().setValue(0)

    # ── the Qt-side network probe ────────────────────────────────────────────
    def _probe_with_qt(self, url: str, timeout_ms: int = QT_PROBE_TIMEOUT_MS) -> QtProbeResult | None:
        """Perform one GET through the QGIS network stack on the GUI thread.

        Uses :class:`QgsNetworkAccessManager`, which is the same stack the file
        uploader uses -- including the QGIS proxy settings and the platform's
        certificate handling.  Comparing this against the ``requests`` checks is
        what localises a corporate-network failure.

        Returns:
            A :class:`QtProbeResult`, or None if the Qt network classes are not
            importable in this build.
        """
        try:
            from qgis.core import QgsNetworkAccessManager
            from qgis.PyQt.QtNetwork import QNetworkRequest

            from .compat import NET_HTTP_STATUS_ATTRIBUTE, NET_NO_ERROR
        except Exception:
            return None

        try:
            try:
                nam = QgsNetworkAccessManager.instance()
            except Exception:  # fall back to a plain manager
                from qgis.PyQt.QtNetwork import QNetworkAccessManager

                nam = QNetworkAccessManager()

            request = QNetworkRequest(QUrl(url))
            started = time.time()
            loop = QEventLoop()
            reply = nam.get(request)
            timer = QTimer()
            timer.setSingleShot(True)

            def _abort() -> None:
                reply.abort()

            timer.timeout.connect(_abort)
            reply.finished.connect(loop.quit)
            timer.start(timeout_ms)
            loop.exec()
            timer.stop()

            elapsed_ms = int((time.time() - started) * 1000)
            status = reply.attribute(NET_HTTP_STATUS_ATTRIBUTE)
            status = int(status) if status is not None else None
            error_code = reply.error()
            error = "" if error_code == NET_NO_ERROR else reply.errorString()
            body = bytes(reply.readAll()).decode("utf-8", "replace")[:400]
            reply.deleteLater()
            return QtProbeResult(status=status, error=error, body=body, elapsed_ms=elapsed_ms)
        except Exception as exc:
            return QtProbeResult(status=None, error=f"{type(exc).__name__}: {exc}")

    # ── copying / saving ─────────────────────────────────────────────────────
    def report_text(self) -> str:
        """Return the best available report text (the last full report, or what is shown)."""
        if self._report is not None:
            return self._report.text()
        return self.output.toPlainText()

    def copy_report(self) -> None:
        """Copy the report to the clipboard, ready to paste into an email."""
        text = self.report_text()
        if not text.strip():
            self.status.setText("There is nothing to copy yet -- run the diagnostics first.")
            return
        clipboard = QGuiApplication.clipboard()
        if clipboard is None:  # pragma: no cover - only when there is no GUI
            self.status.setText("Could not access the clipboard.")
            return
        clipboard.setText(text, CLIPBOARD_MODE)

        in_progress = self._thread is not None and self._thread.is_alive()
        suffix = " (the run is still in progress; press 'Copy report' again at the end for the complete report)" if in_progress else ""
        self.status.setText(f"Copied {len(text):,} characters to the clipboard. Paste it into an email to the Riverscapes team.{suffix}")
        self._notify("Diagnostics report copied to the clipboard", Qgis.Info)

    def save_report(self) -> None:
        """Save the report next to the project (or wherever the user chooses)."""
        from qgis.PyQt.QtWidgets import QFileDialog

        text = self.report_text()
        if not text.strip():
            self.status.setText("There is nothing to save yet -- run the diagnostics first.")
            return
        stamp = time.strftime("%Y%m%d-%H%M%S")
        default_name = os.path.join(os.path.expanduser("~"), f"RiverscapesViewer-Diagnostics-{stamp}.txt")
        path, _filter = QFileDialog.getSaveFileName(self, "Save diagnostics report", default_name, "Text files (*.txt);;All files (*)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError as exc:
            self.status.setText(f"Could not write {path}: {exc}")
            return
        self.status.setText(f"Report saved to {path}")
        self._notify(f"Diagnostics report saved to {path}", Qgis.Info)

    # ── misc ─────────────────────────────────────────────────────────────────
    def _notify(self, message: str, level: int = Qgis.Info) -> None:
        """Log to the QGIS message log and (if possible) the message bar."""
        if self.log is not None:
            try:
                self.log(message, level)
            except Exception:
                pass
        else:
            try:
                from qgis.core import QgsMessageLog

                QgsMessageLog.logMessage(message, CONSTANTS["logCategory"], level=level)
            except Exception:
                pass
        try:
            if self.iface is not None:
                self.iface.messageBar().pushMessage("Riverscapes Viewer", message, level=level, duration=8)
        except Exception:
            pass

    def closeEvent(self, event) -> None:
        """Ask the worker to stop before closing (it is a daemon thread)."""
        self._cancel.set()
        super().closeEvent(event)


__all__ = ["NetworkDiagnosticsDialog"]
