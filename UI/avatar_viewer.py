"""
PyQt6 Avatar / GIF Popup Viewer for BUDDHA ("show yourself").

Supports both animated GIFs (via QMovie) and static images (PNG/JPG/WEBP).
Checks DATA/buddha_avatar.gif first so dropping in the original animated GIF
works automatically without any code changes.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from typing import Optional

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CANDIDATE_PATHS = [
    os.path.join(_ROOT_DIR, "DATA", "buddha_avatar.gif"),
    os.path.join(_ROOT_DIR, "DATA", "buddha_avatar.webp"),
    os.path.join(_ROOT_DIR, "DATA", "buddha_avatar.png"),
    os.path.join(_ROOT_DIR, "DATA", "buddha_avatar.jpg"),
    os.path.join(_ROOT_DIR, "image.png"),
]


def resolve_avatar_path() -> Optional[str]:
    """Return the highest-priority existing avatar image/GIF path."""
    for p in _CANDIDATE_PATHS:
        if os.path.isfile(p):
            return p
    return None


def show_avatar_popup(duration_ms: int = 8000, path: Optional[str] = None) -> dict:
    """Launch the floating PyQt6 avatar/GIF card in a non-blocking child process."""
    target = path or resolve_avatar_path()
    if not target or not os.path.isfile(target):
        return {"success": False, "message": "No avatar image or GIF found in DATA/."}

    try:
        cmd = [
            sys.executable,
            os.path.abspath(__file__),
            "--path", target,
            "--duration", str(max(1500, int(duration_ms))),
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(cmd, creationflags=creationflags)
        return {"success": True, "path": target, "message": "Here I am."}
    except Exception as exc:
        return {"success": False, "message": f"Could not display avatar: {exc}"}


def _run_viewer(img_path: str, duration_ms: int):
    from PyQt6.QtCore import Qt, QSize, QTimer
    from PyQt6.QtGui import QMovie, QPixmap
    from PyQt6.QtWidgets import QApplication, QFrame, QLabel, QPushButton, QVBoxLayout, QHBoxLayout, QWidget

    class AvatarPopup(QWidget):
        def __init__(self):
            super().__init__()
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

            outer = QVBoxLayout(self)
            outer.setContentsMargins(12, 12, 12, 12)

            card = QFrame(self)
            card.setObjectName("card")
            card.setStyleSheet(
                "#card { background-color: rgba(15, 18, 30, 240); "
                "border: 2px solid rgba(168, 85, 247, 220); "
                "border-radius: 16px; }"
            )
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(14, 10, 14, 14)
            card_layout.setSpacing(8)

            header = QHBoxLayout()
            title = QLabel("BUDDHA")
            title.setStyleSheet("color: #d8b4fe; font-family: 'Segoe UI'; font-size: 13px; font-weight: bold; letter-spacing: 2px;")
            close_btn = QPushButton("×")
            close_btn.setFixedSize(24, 24)
            close_btn.setStyleSheet(
                "QPushButton { background: rgba(255,255,255,20); color: #e2e8f0; border: none; border-radius: 12px; font-size: 15px; }"
                "QPushButton:hover { background: rgba(239,68,68,180); color: white; }"
            )
            close_btn.clicked.connect(QApplication.quit)
            header.addWidget(title)
            header.addStretch()
            header.addWidget(close_btn)
            card_layout.addLayout(header)

            media_label = QLabel()
            media_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

            ext = os.path.splitext(img_path)[1].lower()
            self._movie = None
            if ext == ".gif":
                movie = QMovie(img_path)
                movie.jumpToFrame(0)
                sz = movie.currentImage().size()
                if not sz.isEmpty():
                    w = min(560, max(360, sz.width()))
                    h = int(w * (sz.height() / max(1, sz.width())))
                    movie.setScaledSize(QSize(w, h))
                media_label.setMovie(movie)
                movie.start()
                self._movie = movie
            else:
                pix = QPixmap(img_path)
                if not pix.isNull():
                    if pix.width() < 520:
                        pix = pix.scaledToWidth(520, Qt.TransformationMode.SmoothTransformation)
                    elif pix.width() > 640:
                        pix = pix.scaledToWidth(640, Qt.TransformationMode.SmoothTransformation)
                    media_label.setPixmap(pix)

            card_layout.addWidget(media_label)
            outer.addWidget(card)
            self.adjustSize()

            # Center cleanly on primary screen
            screen = QApplication.primaryScreen()
            if screen:
                geom = screen.availableGeometry()
                self.move(
                    geom.x() + (geom.width() - self.width()) // 2,
                    geom.y() + (geom.height() - self.height()) // 2,
                )

            QTimer.singleShot(duration_ms, QApplication.quit)

        def keyPressEvent(self, event):
            if event.key() == Qt.Key.Key_Escape:
                QApplication.quit()

        def mousePressEvent(self, event):
            QApplication.quit()

    app = QApplication(sys.argv)
    win = AvatarPopup()
    win.show()
    app.exec()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", default=resolve_avatar_path() or "")
    parser.add_argument("--duration", type=int, default=8000)
    args = parser.parse_args()
    if args.path and os.path.isfile(args.path):
        _run_viewer(args.path, args.duration)
