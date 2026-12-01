"""
PyQt6 Transparent Click-Through UI Highlight Overlay for BUDDHA.

Highlights any UI control bounding box on screen with a glowing purple frame
and a floating tooltip instruction (inspired by FRIDAY's visual guidance mode).
Runs safely in an isolated child process so any thread can trigger it without
Qt event-loop conflicts.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from typing import Optional


def show_highlight(
    x: int,
    y: int,
    width: int,
    height: int,
    label: str = "",
    instruction: str = "",
    duration_ms: int = 7500,
) -> bool:
    """Spawn the click-through PyQt6 highlight overlay without blocking."""
    try:
        cmd = [
            sys.executable,
            os.path.abspath(__file__),
            "--x", str(int(x)),
            "--y", str(int(y)),
            "--w", str(max(24, int(width))),
            "--h", str(max(20, int(height))),
            "--label", str(label or "Here"),
            "--instruction", str(instruction or f"Click {label or 'here'}"),
            "--duration", str(max(1500, int(duration_ms))),
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(cmd, creationflags=creationflags)
        return True
    except Exception as exc:
        print(f"[UIOverlay] Failed to launch overlay: {exc}")
        return False


def _run_overlay(x: int, y: int, width: int, height: int, label: str, instruction: str, duration_ms: int):
    from PyQt6.QtCore import Qt, QRect, QTimer
    from PyQt6.QtGui import QColor, QFont, QPainter, QPen
    from PyQt6.QtWidgets import QApplication, QWidget

    class HighlightOverlay(QWidget):
        def __init__(self):
            super().__init__()
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowTransparentForInput
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

            screen = QApplication.primaryScreen()
            geom = screen.virtualGeometry() if screen else QRect(0, 0, 1920, 1080)
            self.setGeometry(geom)
            self._vleft = geom.left()
            self._vtop = geom.top()

            self._pulse = True
            self._timer = QTimer(self)
            self._timer.timeout.connect(self._toggle_pulse)
            self._timer.start(420)

            QTimer.singleShot(duration_ms, QApplication.quit)

        def _toggle_pulse(self):
            self._pulse = not self._pulse
            self.update()

        def paintEvent(self, event):
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            rx = x - self._vleft
            ry = y - self._vtop
            pad = 6
            box = QRect(rx - pad, ry - pad, width + pad * 2, height + pad * 2)

            # Outer soft glow
            glow_color = QColor(168, 85, 247, 110 if self._pulse else 55)
            painter.setPen(QPen(glow_color, 8))
            painter.setBrush(QColor(168, 85, 247, 22))
            painter.drawRoundedRect(box, 10, 10)

            # Crisp purple neon border
            border_color = QColor(192, 132, 252, 245 if self._pulse else 185)
            painter.setPen(QPen(border_color, 3))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(box, 8, 8)

            # Tooltip bubble positioned below (or above if near bottom edge)
            tip_w = min(420, max(240, len(instruction) * 8 + 36))
            tip_h = 68
            tip_x = max(12, min(self.width() - tip_w - 12, rx - 4))
            below_y = ry + height + 16
            tip_y = below_y if (below_y + tip_h < self.height() - 16) else max(12, ry - tip_h - 16)

            tip_rect = QRect(tip_x, tip_y, tip_w, tip_h)
            painter.setPen(QPen(QColor(168, 85, 247, 220), 2))
            painter.setBrush(QColor(17, 17, 27, 235))
            painter.drawRoundedRect(tip_rect, 10, 10)

            # Title pill text
            painter.setPen(QColor(216, 180, 254))
            painter.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            painter.drawText(tip_x + 12, tip_y + 22, f"{label}")

            # Guidance text
            painter.setPen(QColor(244, 244, 245))
            painter.setFont(QFont("Segoe UI", 9))
            text_rect = QRect(tip_x + 12, tip_y + 26, tip_w - 24, tip_h - 32)
            painter.drawText(text_rect, Qt.TextFlag.TextWordWrap, instruction)

    app = QApplication(sys.argv)
    win = HighlightOverlay()
    win.show()
    app.exec()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--x", type=int, required=True)
    parser.add_argument("--y", type=int, required=True)
    parser.add_argument("--w", type=int, required=True)
    parser.add_argument("--h", type=int, required=True)
    parser.add_argument("--label", default="Target")
    parser.add_argument("--instruction", default="Click here")
    parser.add_argument("--duration", type=int, default=7500)
    args = parser.parse_args()
    _run_overlay(args.x, args.y, args.w, args.h, args.label, args.instruction, args.duration)
