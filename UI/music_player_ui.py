"""
PyQt6 Desktop Now-Playing Music Player Window for BUDDHA.

Runs in an isolated child process synced via DATA/music_state.json and
DATA/music_cmd.json so audio playback has a real desktop window with track
artwork, live progress, and working Play/Pause, Next, and Stop controls.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any, Dict, Optional

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DATA_DIR = os.path.join(_ROOT_DIR, "DATA")
_STATE_FILE = os.path.join(_DATA_DIR, "music_state.json")
_CMD_FILE = os.path.join(_DATA_DIR, "music_cmd.json")


def _fmt_time(sec: float) -> str:
    s = max(0, int(sec))
    m, rem = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{rem:02d}"
    return f"{m}:{rem:02d}"


def _send_command(action: str) -> None:
    try:
        os.makedirs(_DATA_DIR, exist_ok=True)
        tmp = f"{_CMD_FILE}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"action": action, "ts": time.time()}, f)
        os.replace(tmp, _CMD_FILE)
    except Exception:
        pass


def _read_state() -> Optional[Dict[str, Any]]:
    try:
        if not os.path.isfile(_STATE_FILE):
            return None
        with open(_STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _run_player_window(test_close_ms: int = 0) -> None:
    from PyQt6.QtCore import Qt, QTimer, pyqtSignal, QObject
    from PyQt6.QtGui import QPainter, QPainterPath, QPixmap
    from PyQt6.QtWidgets import (
        QApplication,
        QFrame,
        QHBoxLayout,
        QLabel,
        QProgressBar,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )

    class _ThumbBridge(QObject):
        loaded = pyqtSignal(str, bytes)

    def _rounded_pixmap(raw: bytes, size: int = 76) -> Optional[QPixmap]:
        pix = QPixmap()
        if not pix.loadFromData(raw):
            return None
        scaled = pix.scaled(
            size,
            size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        cx = max(0, (scaled.width() - size) // 2)
        cy = max(0, (scaled.height() - size) // 2)
        cropped = scaled.copy(cx, cy, size, size)

        out = QPixmap(size, size)
        out.fill(Qt.GlobalColor.transparent)
        painter = QPainter(out)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, size, size, 12, 12)
        painter.setClipPath(path)
        painter.drawPixmap(0, 0, cropped)
        painter.end()
        return out

    class MusicPlayerWindow(QWidget):
        def __init__(self):
            super().__init__()
            self._drag_pos = None
            self._pinned = False
            self._thumb_url = ""
            self._stopped_since: Optional[float] = None
            self._bridge = _ThumbBridge()
            self._bridge.loaded.connect(self._on_thumb_loaded)

            self.setWindowTitle("BUDDHA Music Player")
            self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setFixedSize(410, 176)

            outer = QVBoxLayout(self)
            outer.setContentsMargins(10, 10, 10, 10)

            card = QFrame(self)
            card.setObjectName("musicCard")
            card.setStyleSheet(
                "#musicCard {"
                "  background-color: rgba(15, 19, 32, 244);"
                "  border: 1.5px solid rgba(139, 92, 246, 200);"
                "  border-radius: 16px;"
                "}"
            )
            root = QVBoxLayout(card)
            root.setContentsMargins(14, 10, 14, 12)
            root.setSpacing(8)

            # Header bar
            header = QHBoxLayout()
            self._badge = QLabel("BUDDHA MUSIC  •  PLAYING")
            self._badge.setStyleSheet(
                "color: #c4b5fd; font-family: 'Segoe UI'; font-size: 11px; "
                "font-weight: 700; letter-spacing: 1px;"
            )

            self._pin_btn = QPushButton("Pin")
            self._pin_btn.setCheckable(True)
            self._pin_btn.setFixedHeight(22)
            self._pin_btn.setStyleSheet(
                "QPushButton { background: rgba(255,255,255,18); color: #cbd5e1; border: none; "
                "border-radius: 6px; padding: 0 8px; font-size: 11px; }"
                "QPushButton:checked { background: rgba(139,92,246,180); color: white; }"
                "QPushButton:hover { background: rgba(255,255,255,34); }"
            )
            self._pin_btn.clicked.connect(self._toggle_pin)

            min_btn = QPushButton("–")
            min_btn.setFixedSize(22, 22)
            min_btn.setStyleSheet(
                "QPushButton { background: rgba(255,255,255,18); color: #e2e8f0; border: none; border-radius: 11px; font-size: 14px; }"
                "QPushButton:hover { background: rgba(255,255,255,40); }"
            )
            min_btn.clicked.connect(self.showMinimized)

            close_btn = QPushButton("×")
            close_btn.setFixedSize(22, 22)
            close_btn.setStyleSheet(
                "QPushButton { background: rgba(255,255,255,18); color: #e2e8f0; border: none; border-radius: 11px; font-size: 14px; }"
                "QPushButton:hover { background: rgba(239,68,68,200); color: white; }"
            )
            close_btn.clicked.connect(self._stop_and_quit)

            header.addWidget(self._badge)
            header.addStretch()
            header.addWidget(self._pin_btn)
            header.addWidget(min_btn)
            header.addWidget(close_btn)
            root.addLayout(header)

            # Body: artwork + title/artist + progress
            body = QHBoxLayout()
            body.setSpacing(12)

            self._art = QLabel("♪")
            self._art.setFixedSize(76, 76)
            self._art.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._art.setStyleSheet(
                "background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #4c1d95, stop:1 #1e1b4b);"
                "color: #e9d5ff; font-size: 30px; font-weight: bold; border-radius: 12px;"
            )
            body.addWidget(self._art)

            meta = QVBoxLayout()
            meta.setSpacing(3)

            self._title_lbl = QLabel("Loading track...")
            self._title_lbl.setStyleSheet(
                "color: #f8fafc; font-family: 'Segoe UI'; font-size: 14px; font-weight: 700;"
            )
            self._artist_lbl = QLabel("BUDDHA Audio Stream")
            self._artist_lbl.setStyleSheet(
                "color: #94a3b8; font-family: 'Segoe UI'; font-size: 12px;"
            )

            self._progress = QProgressBar()
            self._progress.setRange(0, 1000)
            self._progress.setValue(0)
            self._progress.setTextVisible(False)
            self._progress.setFixedHeight(5)
            self._progress.setStyleSheet(
                "QProgressBar { background: rgba(255,255,255,25); border-radius: 2px; border: none; }"
                "QProgressBar::chunk { background: #a855f7; border-radius: 2px; }"
            )

            time_row = QHBoxLayout()
            self._time_lbl = QLabel("0:00 / 0:00")
            self._time_lbl.setStyleSheet("color: #94a3b8; font-family: 'Segoe UI'; font-size: 11px;")
            self._queue_lbl = QLabel("")
            self._queue_lbl.setStyleSheet("color: #64748b; font-family: 'Segoe UI'; font-size: 11px;")
            time_row.addWidget(self._time_lbl)
            time_row.addStretch()
            time_row.addWidget(self._queue_lbl)

            # Controls
            ctrls = QHBoxLayout()
            ctrls.setSpacing(8)
            btn_css = (
                "QPushButton { background: rgba(255,255,255,22); color: #f1f5f9; border: none; "
                "border-radius: 8px; padding: 5px 12px; font-family: 'Segoe UI'; font-size: 12px; font-weight: 600; }"
                "QPushButton:hover { background: rgba(168,85,247,160); color: white; }"
            )
            primary_css = (
                "QPushButton { background: #7c3aed; color: white; border: none; "
                "border-radius: 8px; padding: 5px 14px; font-family: 'Segoe UI'; font-size: 12px; font-weight: 700; }"
                "QPushButton:hover { background: #8b5cf6; }"
            )

            self._play_btn = QPushButton("⏸ Pause")
            self._play_btn.setStyleSheet(primary_css)
            self._play_btn.clicked.connect(lambda: _send_command("toggle"))

            next_btn = QPushButton("⏭ Next")
            next_btn.setStyleSheet(btn_css)
            next_btn.clicked.connect(lambda: _send_command("next"))

            stop_btn = QPushButton("⏹ Stop")
            stop_btn.setStyleSheet(btn_css)
            stop_btn.clicked.connect(self._stop_and_quit)

            ctrls.addWidget(self._play_btn)
            ctrls.addWidget(next_btn)
            ctrls.addWidget(stop_btn)
            ctrls.addStretch()

            meta.addWidget(self._title_lbl)
            meta.addWidget(self._artist_lbl)
            meta.addSpacing(2)
            meta.addWidget(self._progress)
            meta.addLayout(time_row)
            meta.addLayout(ctrls)
            body.addLayout(meta)
            root.addLayout(body)

            # Inline Favorite Suggestion Banner (shown after repeated plays)
            self._fav_bar = QFrame(card)
            self._fav_bar.setObjectName("favBar")
            self._fav_bar.setStyleSheet(
                "#favBar { background: rgba(124, 58, 237, 45); border: 1px solid rgba(168, 85, 247, 130); "
                "border-radius: 10px; }"
            )
            fav_layout = QHBoxLayout(self._fav_bar)
            fav_layout.setContentsMargins(10, 5, 8, 5)
            fav_layout.setSpacing(6)
            self._fav_lbl = QLabel("Add to favorites?")
            self._fav_lbl.setStyleSheet("color: #f3e8ff; font-family: 'Segoe UI'; font-size: 11px; font-weight: 600;")
            fav_yes = QPushButton("Yes")
            fav_yes.setStyleSheet(
                "QPushButton { background: #22c55e; color: #052e16; border: none; border-radius: 6px; "
                "padding: 3px 10px; font-size: 11px; font-weight: 700; }"
                "QPushButton:hover { background: #4ade80; }"
            )
            fav_yes.clicked.connect(lambda: _send_command("fav_yes"))
            fav_no = QPushButton("No")
            fav_no.setStyleSheet(
                "QPushButton { background: rgba(255,255,255,24); color: #e2e8f0; border: none; border-radius: 6px; "
                "padding: 3px 10px; font-size: 11px; font-weight: 600; }"
                "QPushButton:hover { background: rgba(239,68,68,180); color: white; }"
            )
            fav_no.clicked.connect(lambda: _send_command("fav_no"))
            fav_layout.addWidget(self._fav_lbl, 1)
            fav_layout.addWidget(fav_yes)
            fav_layout.addWidget(fav_no)
            self._fav_bar.hide()
            root.addWidget(self._fav_bar)

            outer.addWidget(card)

            # Position at bottom-right above taskbar
            screen = QApplication.primaryScreen()
            if screen:
                geo = screen.availableGeometry()
                self.move(geo.right() - self.width() - 20, geo.bottom() - self.height() - 20)

            self._poll_timer = QTimer(self)
            self._poll_timer.timeout.connect(self._refresh)
            self._poll_timer.start(250)
            self._refresh()

            if test_close_ms > 0:
                QTimer.singleShot(test_close_ms, self.close)

        def mousePressEvent(self, event):
            if event.button() == Qt.MouseButton.LeftButton:
                self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()

        def mouseMoveEvent(self, event):
            if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
                self.move(event.globalPosition().toPoint() - self._drag_pos)
                event.accept()

        def mouseReleaseEvent(self, event):
            self._drag_pos = None

        def _toggle_pin(self):
            self._pinned = self._pin_btn.isChecked()
            flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window
            if self._pinned:
                flags |= Qt.WindowType.WindowStaysOnTopHint
            self.setWindowFlags(flags)
            self.show()

        def _stop_and_quit(self):
            _send_command("stop")
            QApplication.quit()

        def _fetch_thumb(self, url: str):
            try:
                import requests
                r = requests.get(url, timeout=4)
                if r.status_code == 200 and r.content:
                    self._bridge.loaded.emit(url, r.content)
            except Exception:
                pass

        def _on_thumb_loaded(self, url: str, data: bytes):
            if url != self._thumb_url:
                return
            pix = _rounded_pixmap(data, 76)
            if pix is not None:
                self._art.setPixmap(pix)

        def _refresh(self):
            st = _read_state()
            if not st:
                return

            status = st.get("status", "stopped")
            fav_prompt = st.get("favorite_prompt")
            if fav_prompt:
                ftitle = fav_prompt.get("title") or st.get("title") or "this song"
                short_f = ftitle if len(ftitle) <= 22 else ftitle[:19] + "..."
                self._fav_lbl.setText(f"Add '{short_f}' to favorites?")
                if self._fav_bar.isHidden():
                    self._fav_bar.show()
                    self.setFixedSize(410, 222)
            else:
                if not self._fav_bar.isHidden():
                    self._fav_bar.hide()
                    self.setFixedSize(410, 176)

            if status == "stopped" and not fav_prompt:
                if self._stopped_since is None:
                    self._stopped_since = time.time()
                elif (time.time() - self._stopped_since) > 0.4:
                    self.close()
                    QApplication.quit()
                    return
                self._badge.setText("BUDDHA MUSIC  •  STOPPED")
                self._play_btn.setText("▶ Play")
                return

            self._stopped_since = None
            title = st.get("title") or (fav_prompt or {}).get("title") or "Unknown Track"
            artist = st.get("artist") or "YouTube Audio"
            duration = float(st.get("duration") or 0)
            elapsed = float(st.get("elapsed") or 0)
            updated_at = float(st.get("updated_at") or time.time())
            if status == "playing":
                elapsed += max(0.0, time.time() - updated_at)
                self._badge.setText("BUDDHA MUSIC  •  PLAYING")
                self._play_btn.setText("⏸ Pause")
            elif status == "prompt":
                self._badge.setText("BUDDHA MUSIC  •  ADD FAVORITE?")
                self._play_btn.setText("▶ Play")
            else:
                self._badge.setText("BUDDHA MUSIC  •  PAUSED")
                self._play_btn.setText("▶ Resume")

            if duration > 0:
                elapsed = min(elapsed, duration)
                self._progress.setValue(int((elapsed / duration) * 1000))
                self._time_lbl.setText(f"{_fmt_time(elapsed)} / {_fmt_time(duration)}")
            else:
                self._progress.setValue(0)
                self._time_lbl.setText(f"{_fmt_time(elapsed)}")

            q_rem = int(st.get("queue_remaining") or 0)
            self._queue_lbl.setText(f"+{q_rem} queued" if q_rem > 0 else "")

            elided_title = title if len(title) <= 34 else title[:31] + "..."
            elided_artist = artist if len(artist) <= 38 else artist[:35] + "..."
            self._title_lbl.setText(elided_title)
            self._title_lbl.setToolTip(title)
            self._artist_lbl.setText(elided_artist)

            thumb = st.get("thumbnail") or ""
            if thumb and thumb != self._thumb_url:
                self._thumb_url = thumb
                self._art.setPixmap(QPixmap())
                self._art.setText("♪")
                threading.Thread(target=self._fetch_thumb, args=(thumb,), daemon=True).start()

    app = QApplication(sys.argv)
    win = MusicPlayerWindow()
    win.show()
    app.exec()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--test-close-ms", type=int, default=0)
    args = parser.parse_args()
    _run_player_window(test_close_ms=args.test_close_ms)
