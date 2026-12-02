"""
Standalone 60-second non-blocking PyQt6 email-address input dialog for BUDDHA.

Launched as an isolated subprocess so typed input works on Windows without a
terminal and without blocking SpeechToText or conflicting with Qt threads.
Prints ONLY the submitted text to stdout and exits 0 (empty stdout on cancel/timeout).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from typing import Optional

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def prompt_email_dialog(
    prompt_text: str,
    title: str = "BUDDHA — Enter Email Address",
    timeout_seconds: int = 60,
) -> Optional[str]:
    """Blocking helper (intended for a daemon worker thread) that shows the Qt dialog."""
    try:
        proc = subprocess.run(
            [
                sys.executable,
                os.path.abspath(__file__),
                "--title", title,
                "--prompt", prompt_text,
                "--timeout", str(int(timeout_seconds)),
            ],
            capture_output=True,
            text=True,
            timeout=int(timeout_seconds) + 5,
        )
        val = (proc.stdout or "").strip()
        return val if val else None
    except Exception:
        return None


def _run_qt_dialog(title: str, prompt_text: str, timeout_seconds: int):
    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtWidgets import (
        QApplication,
        QDialog,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPushButton,
        QVBoxLayout,
    )

    class EmailPromptDialog(QDialog):
        def __init__(self):
            super().__init__()
            self.setWindowTitle(title)
            self.setWindowFlags(
                Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Dialog
            )
            self.setFixedWidth(430)
            self.setStyleSheet(
                "QDialog { background-color: #141824; color: #f1f5f9; font-family: 'Segoe UI'; }"
                "QLabel { color: #e2e8f0; font-size: 13px; }"
                "QLineEdit { background: #1e293b; color: #ffffff; border: 1px solid #6366f1; "
                "border-radius: 6px; padding: 8px 10px; font-size: 13px; }"
                "QPushButton { background: #4f46e5; color: #ffffff; border: none; border-radius: 6px; padding: 7px 16px; font-weight: 600; }"
                "QPushButton:hover { background: #6366f1; }"
                "QPushButton#cancelBtn { background: #334155; }"
                "QPushButton#cancelBtn:hover { background: #475569; }"
            )

            self._remaining = max(5, int(timeout_seconds))
            self._result_value = ""

            layout = QVBoxLayout(self)
            layout.setContentsMargins(18, 16, 18, 16)
            layout.setSpacing(10)

            self._lbl = QLabel(prompt_text)
            self._lbl.setWordWrap(True)
            layout.addWidget(self._lbl)

            self._input = QLineEdit()
            self._input.setPlaceholderText("name@example.com")
            self._input.returnPressed.connect(self._on_submit)
            layout.addWidget(self._input)

            self._err = QLabel("")
            self._err.setStyleSheet("color: #f87171; font-size: 12px;")
            layout.addWidget(self._err)

            row = QHBoxLayout()
            self._countdown = QLabel(f"Times out in {self._remaining}s")
            self._countdown.setStyleSheet("color: #94a3b8; font-size: 11px;")
            row.addWidget(self._countdown)
            row.addStretch()

            cancel_btn = QPushButton("Cancel")
            cancel_btn.setObjectName("cancelBtn")
            cancel_btn.clicked.connect(self.reject)
            ok_btn = QPushButton("Confirm")
            ok_btn.clicked.connect(self._on_submit)
            row.addWidget(cancel_btn)
            row.addWidget(ok_btn)
            layout.addLayout(row)

            self._timer = QTimer(self)
            self._timer.timeout.connect(self._tick)
            self._timer.start(1000)

        def _tick(self):
            self._remaining -= 1
            if self._remaining <= 0:
                self.reject()
                return
            self._countdown.setText(f"Times out in {self._remaining}s")

        def _on_submit(self):
            val = self._input.text().strip()
            if not _EMAIL_RE.match(val):
                self._err.setText("Please enter a valid email address (e.g. name@example.com).")
                return
            self._result_value = val
            self.accept()

        @property
        def submitted_email(self) -> str:
            return self._result_value

    app = QApplication(sys.argv)
    dlg = EmailPromptDialog()
    dlg.activateWindow()
    dlg.raise_()
    if dlg.exec() == QDialog.DialogCode.Accepted and dlg.submitted_email:
        print(dlg.submitted_email, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--title", default="BUDDHA — Enter Email Address")
    parser.add_argument("--prompt", default="Type the recipient's email address:")
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()
    _run_qt_dialog(args.title, args.prompt, args.timeout)
