"""Start or stop the read-only web view, and hand over the two things needed
to reach it from somewhere else: the URL, and the ``tailscale serve`` command
that publishes it to the tailnet.

Running it is one press, but never on the GUI thread: the first serve waits on
a certificate, and blocking here froze the whole application for as long as it
took. Publishing stays an explicit press either way -- putting a machine on a
network is the user's decision, not something to do on their behalf.
"""

from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import PLUGIN_VERSION
from .tasks import run_async
from .web_monitor import (
    serve_on_tailnet,
    served_on_tailnet,
    stop_serving_on_tailnet,
    tailscale_available,
    tailscale_command,
    tailscale_dns_name,
)


class _CopyRow(QWidget):
    """A read-only field with a Copy button, for something meant to be pasted."""

    def __init__(self, text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.field = QLineEdit(text)
        self.field.setReadOnly(True)
        # Selectable but not editable: someone will try to select it by hand
        # anyway, and a field that looks typeable but silently discards the
        # typing is worse than one that is plainly read-only.
        layout.addWidget(self.field, 1)
        self.button = QPushButton("Copy")
        self.button.clicked.connect(self._copy)
        layout.addWidget(self.button)
        self._layout = layout

    def add_button(self, button: QPushButton) -> None:
        """Put another action on this row, to the right of Copy."""
        self._layout.addWidget(button)

    def set_text(self, text: str) -> None:
        self.field.setText(text)

    def _copy(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.field.text())
        self.button.setText("Copied")
        # Reverts on the next paint the user causes; a timer here would be one
        # more thing to cancel when the dialog closes under it.
        self.button.setToolTip(self.field.text())


class WebMonitorDialog(QDialog):
    """Reached from Settings. ``web`` is the service's
    :class:`~job_manager.web_service.WebService`."""

    def __init__(self, web, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.web = web
        #: Whether Tailscale publishes this view's port. Asked at open, so a
        #: publish from an earlier window can still be withdrawn here.
        self._served = False
        self._dns = None
        #: A Tailscale call is in flight; the buttons stay off until it lands.
        self._busy = False
        self.setWindowTitle(f"Job Manager {PLUGIN_VERSION} - Web Monitor")
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        self.lbl_state = QLabel()
        self.lbl_state.setWordWrap(True)
        layout.addWidget(self.lbl_state)

        layout.addWidget(QLabel("On this machine:"))
        self.row_url = _CopyRow()
        layout.addWidget(self.row_url)

        hint = QLabel(
            "From a phone or another machine, publish it to your tailnet with "
            "Tailscale. The page stays bound to 127.0.0.1 -- Tailscale is what "
            "carries it, with its own identity check in front:"
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.row_cmd = _CopyRow()
        # Run it here rather than only offering it to be pasted: the command is
        # fixed and the only variable in it is the port this dialog just bound,
        # so retyping it in a terminal is a step that can only go wrong.
        self.btn_serve = QPushButton("Run")
        self.btn_serve.setToolTip("Run this command now, and publish the page to your tailnet.")
        self.btn_serve.clicked.connect(self._serve_on_tailnet)
        self.row_cmd.add_button(self.btn_serve)
        self.btn_unserve = QPushButton("Unpublish")
        self.btn_unserve.setToolTip(
            "Withdraw this page from your tailnet. Anything else Tailscale serves is left alone."
        )
        self.btn_unserve.clicked.connect(self._stop_tailnet)
        self.row_cmd.add_button(self.btn_unserve)
        layout.addWidget(self.row_cmd)

        layout.addWidget(QLabel("From your phone or another device on the tailnet:"))
        # A field with a Copy button, not a label: this is the one string that
        # has to reach another device, and a label cannot be copied from a
        # dialog whose text is not selectable.
        self.row_tailnet = _CopyRow()
        layout.addWidget(self.row_tailnet)

        self.lbl_tailnet = QLabel()
        self.lbl_tailnet.setWordWrap(True)
        layout.addWidget(self.lbl_tailnet)

        self.lbl_note = QLabel(
            "The view is read-only: it shows hosts and job states, and has no "
            "route that cancels, submits or downloads anything."
        )
        self.lbl_note.setWordWrap(True)
        layout.addWidget(self.lbl_note)

        buttons = QHBoxLayout()
        self.btn_toggle = QPushButton()
        self.btn_toggle.clicked.connect(self._toggle)
        buttons.addWidget(self.btn_toggle)
        self.btn_renew = QPushButton("New link...")
        self.btn_renew.setToolTip(
            "Replace the token, so every link and cookie already handed out stops working."
        )
        self.btn_renew.clicked.connect(self._renew)
        buttons.addWidget(self.btn_renew)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(self.reject)
        layout.addWidget(box)

        self._refresh()
        self._ask_whether_served()

    # ------------------------------------------------------------------

    def _ask_whether_served(self) -> None:
        if not tailscale_available():
            return
        port = self.web.tailnet_port

        def done(served) -> None:
            self._served = bool(served)
            self._refresh()

        run_async(
            self.web.service.pool,
            lambda: served_on_tailnet(port),
            on_success=done,
            on_error=lambda _message: None,
            quiet=True,
            owner=self,
        )

    def _server(self):
        return self.web.server

    def _running(self) -> bool:
        return self.web.running

    def _toggle(self) -> None:
        if self._running():
            self.web.stop()
        elif not self.web.start():
            QMessageBox.warning(self, "Web Monitor", f"Could not start: {self.web.error}")
        self._refresh()

    def _run_off_thread(self, work, done) -> None:
        """Run a Tailscale call on the pool and answer back on the GUI thread.

        Never inline: the first serve waits on a certificate, and even the
        quick failures are a subprocess. Doing that here froze the whole
        application -- window unredrawable, no cancel -- for as long as it took,
        which is what "the Run button hangs" was.
        """
        self._busy = True
        self._refresh()

        def finished(result) -> None:
            self._busy = False
            done(*result)

        def failed(message: str) -> None:
            self._busy = False
            self._refresh()
            QMessageBox.warning(self, "Tailscale", message)

        run_async(
            self.web.service.pool,
            work,
            on_success=finished,
            on_error=failed,
            quiet=True,
            owner=self,
        )

    def _serve_on_tailnet(self) -> None:
        """One click: run the command shown, then say what happened."""
        if not self._running() or self._busy:
            return
        port = self._server().port

        def done(ok: bool, message: str) -> None:
            if ok:
                self._served = True
            self._refresh()
            if ok:
                QMessageBox.information(
                    self,
                    "Published",
                    "The monitor is now on your tailnet.\n\n"
                    "Open the link below on any device signed in to the same "
                    "tailnet. Use Unpublish to withdraw it.",
                )
            else:
                QMessageBox.warning(self, "Tailscale", message)

        self._run_off_thread(lambda: serve_on_tailnet(port), done)

    def _stop_tailnet(self) -> None:
        if self._busy:
            return
        port = self.web.tailnet_port

        def done(ok: bool, message: str) -> None:
            if ok:
                self._served = False
            self._refresh()
            if not ok:
                QMessageBox.warning(self, "Tailscale", message)

        self._run_off_thread(lambda: stop_serving_on_tailnet(port), done)

    def _renew(self) -> None:
        confirm = QMessageBox.question(
            self,
            "New link",
            "Replace the token?\n\n"
            "Every link already saved on another device, and every browser "
            "still holding the cookie, stops working at once. You will need to "
            "copy the new link across again.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        try:
            self.web.renew_token()
        except OSError as exc:
            logging.warning("Job Manager: renewing the web monitor token failed: %s", exc)
            QMessageBox.warning(self, "New link", f"Could not write the new token: {exc}")
        self._refresh()

    def _refresh(self) -> None:
        server = self._server()
        running = self._running()
        available = tailscale_available()
        if running:
            port = server.port
            self.lbl_state.setText(f"Serving on 127.0.0.1:{port}, read-only.")
            self.row_url.set_text(server.url())
            self.row_cmd.set_text(tailscale_command(port))
            # The real name where Tailscale will tell us, the placeholder only
            # where it will not: a link that has to be hand-edited on a phone
            # before it works is not much of a link.
            self.row_tailnet.set_text(server.tailscale_url(self._dns_name()))
            self.lbl_tailnet.setText(
                "The token is in the link, and is kept as a cookie after the "
                "first load, so a reload does not need it again."
            )
            self.btn_toggle.setText("Stop serving")
        else:
            self.lbl_state.setText("Not serving. Nothing is listening.")
            for row in (self.row_url, self.row_cmd, self.row_tailnet):
                row.set_text("")
            self.lbl_tailnet.setText("")
            self.btn_toggle.setText("Start serving")
        for row in (self.row_url, self.row_cmd, self.row_tailnet):
            # The field and its Copy, not the row: Unpublish sits on the
            # command's row and has to stay usable with the server stopped.
            row.field.setEnabled(running)
            row.button.setEnabled(running)
            row.button.setText("Copy")
        self.btn_serve.setEnabled(running and available and not self._busy)
        # Not tied to running: a stopped server can still be published, to a
        # port nothing answers on, and that is exactly when it wants withdrawing.
        self.btn_unserve.setEnabled(available and self._served and not self._busy)
        self.btn_serve.setText("Working..." if self._busy else "Run")
        self.btn_renew.setEnabled(running and not self._busy)
        if not available:
            self.lbl_tailnet.setText(
                (self.lbl_tailnet.text() + "\n\n" if running else "")
                + "Tailscale was not found on PATH, so Run is unavailable. The "
                "command above still applies once it is installed; nothing here "
                "needs it to serve on this machine."
            )

    def _dns_name(self) -> str:
        """Asked once per dialog: it shells out, and the answer does not move
        while a window is open."""
        if self._dns is None:
            # Set the cache before dispatch: refresh can run again while pending.
            self._dns = ""
            if tailscale_available():

                def done(name):
                    self._dns = name or ""
                    self._refresh()

                run_async(
                    self.web.service.pool,
                    tailscale_dns_name,
                    on_success=done,
                    on_error=lambda _message: None,
                    quiet=True,
                    owner=self,
                )
        return self._dns


__all__ = ["WebMonitorDialog"]
