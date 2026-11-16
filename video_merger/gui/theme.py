from __future__ import annotations

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

# Surfaces step up in lightness: window < panel < raised < hover.
BG = "#0f1217"
PANEL = "#161a21"
RAISED = "#1d222b"
HOVER = "#262c37"
BORDER = "#252b36"
BORDER_STRONG = "#333b49"
TEXT = "#e7eaf0"
MUTED = "#8a93a4"
ACCENT = "#5b8cff"
ACCENT_HOVER = "#7aa1ff"
ACCENT_SOFT = "#1b2a4d"
DANGER = "#ff6b6b"
OK = "#4cc38a"
# Colour-blind-friendly series colours for per-video identity.
SERIES = ["#5b8cff", "#f2a33c", "#4cc38a", "#e5619b", "#a07bff", "#2fc4d8", "#e8d44d", "#ff7b54"]

FONT_FAMILY = '"Segoe UI Variable Text", "Segoe UI", "Inter", "SF Pro Text", sans-serif'
CONTROL_HEIGHT = 28

STYLESHEET = f"""
* {{ font-family: {FONT_FAMILY}; font-size: 12px; }}
QMainWindow, QDialog {{ background: {BG}; }}
QWidget {{ color: {TEXT}; }}
QToolTip {{ background: {RAISED}; color: {TEXT}; border: 1px solid {BORDER_STRONG}; padding: 4px 6px; }}

QMenuBar {{ background: {BG}; padding: 2px 6px; }}
QMenuBar::item {{ padding: 4px 8px; border-radius: 4px; background: transparent; color: {MUTED}; }}
QMenuBar::item:selected {{ background: {RAISED}; color: {TEXT}; }}
QMenu {{ background: {RAISED}; border: 1px solid {BORDER_STRONG}; padding: 4px; border-radius: 6px; }}
QMenu::item {{ padding: 5px 22px 5px 12px; border-radius: 4px; }}
QMenu::item:selected {{ background: {ACCENT}; color: white; }}
QMenu::separator {{ height: 1px; background: {BORDER}; margin: 4px 6px; }}

QFrame#panel, QWidget#panel {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 10px; }}
QFrame#footer {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 10px; }}
QFrame#header {{ background: transparent; border: none; }}
QLabel {{ background: transparent; }}
QLabel#brand {{ font-size: 14px; font-weight: 700; letter-spacing: 0.3px; }}
QLabel#heading {{ font-size: 10px; font-weight: 700; color: {MUTED}; letter-spacing: 1.2px; }}
QLabel#muted {{ color: {MUTED}; }}
QLabel#hint {{ color: {MUTED}; font-size: 11px; }}
QLabel#error {{ color: {DANGER}; }}
QLabel#pill {{ background: {RAISED}; border: 1px solid {BORDER}; border-radius: 9px; padding: 1px 8px; color: {MUTED}; }}

QPushButton, QToolButton {{
  background: {RAISED}; border: 1px solid {BORDER}; border-radius: 6px; padding: 4px 11px;
  min-height: {CONTROL_HEIGHT - 10}px;
}}
QPushButton:hover, QToolButton:hover {{ background: {HOVER}; border-color: {BORDER_STRONG}; }}
QPushButton:pressed, QToolButton:pressed {{ background: {BORDER}; }}
QPushButton:focus, QToolButton:focus {{ border-color: {ACCENT}; }}
QPushButton:disabled, QToolButton:disabled {{ color: {MUTED}; background: {PANEL}; border-color: {BORDER}; }}
QPushButton#primary {{ background: {ACCENT}; border-color: {ACCENT}; color: white; font-weight: 600; padding: 4px 18px; }}
QPushButton#primary:hover {{ background: {ACCENT_HOVER}; border-color: {ACCENT_HOVER}; }}
QPushButton#primary:disabled {{ background: {RAISED}; border-color: {BORDER}; color: {MUTED}; }}
QPushButton#danger {{ background: transparent; border-color: {DANGER}; color: {DANGER}; font-weight: 600; padding: 4px 18px; }}
QPushButton#danger:hover {{ background: {DANGER}; color: white; }}
QToolButton#flat, QPushButton#flat {{ background: transparent; border: none; padding: 4px 8px; color: {MUTED}; }}
QToolButton#flat:hover, QPushButton#flat:hover {{ color: {TEXT}; background: {RAISED}; }}
QToolButton#flat:checked, QPushButton#flat:checked {{ color: {TEXT}; background: {ACCENT_SOFT}; }}
QToolButton#icon, QPushButton#icon {{ padding: 3px; min-width: {CONTROL_HEIGHT - 8}px; max-width: {CONTROL_HEIGHT - 2}px; }}

QFrame#segmented {{ background: {RAISED}; border: 1px solid {BORDER}; border-radius: 8px; }}
QPushButton#segment {{
  background: transparent; border: none; border-radius: 6px; margin: 2px; padding: 3px 12px; color: {MUTED};
  font-weight: 600;
}}
QPushButton#segment:hover {{ color: {TEXT}; background: {HOVER}; }}
QPushButton#segment:checked {{ background: {ACCENT}; color: white; }}

QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QTextEdit {{
  background: {BG}; border: 1px solid {BORDER}; border-radius: 6px; padding: 3px 8px;
  min-height: {CONTROL_HEIGHT - 8}px; selection-background-color: {ACCENT};
}}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover {{ border-color: {BORDER_STRONG}; }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus,
QPlainTextEdit:focus, QTextEdit:focus {{ border-color: {ACCENT}; }}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{ color: {MUTED}; background: {PANEL}; }}
QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {{ width: 0; height: 0; border: none; background: transparent; }}
/* The editor inside a spin box must not draw a second border and padding. */
QAbstractSpinBox QLineEdit {{ border: none; background: transparent; padding: 0; margin: 0; min-height: 0; }}
QComboBox {{ padding-right: 4px; }}
QComboBox::drop-down {{ border: none; width: 20px; }}
QComboBox QAbstractItemView {{
  background: {RAISED}; border: 1px solid {BORDER_STRONG}; border-radius: 6px; padding: 3px;
  selection-background-color: {ACCENT}; outline: 0;
}}

QListWidget {{ background: transparent; border: none; outline: 0; }}
QListWidget::item {{ border-radius: 8px; padding: 0; margin: 1px 0; }}
QListWidget::item:hover {{ background: {RAISED}; }}
QListWidget::item:selected {{ background: {ACCENT_SOFT}; border: 1px solid {ACCENT}; }}

QTabWidget::pane {{ border: none; top: -1px; }}
QTabBar {{ qproperty-drawBase: 0; }}
QTabBar::tab {{
  background: transparent; color: {MUTED}; padding: 7px 10px; margin-right: 2px;
  border-bottom: 2px solid transparent; font-weight: 600;
}}
QTabBar::tab:selected {{ color: {TEXT}; border-bottom-color: {ACCENT}; }}
QTabBar::tab:hover:!selected {{ color: {TEXT}; }}

QSlider::groove:horizontal {{ height: 4px; background: {BORDER_STRONG}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {TEXT}; width: 12px; height: 12px; margin: -4px 0; border-radius: 6px; }}
QSlider::handle:horizontal:hover {{ background: white; }}
QProgressBar {{ background: {RAISED}; border: none; border-radius: 3px; max-height: 6px; text-align: center; color: transparent; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 3px; }}

QScrollArea {{ border: none; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px 0; }}
QScrollBar::handle:vertical {{ background: {BORDER_STRONG}; border-radius: 4px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: {MUTED}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QScrollBar:horizontal {{ background: transparent; height: 8px; margin: 0 2px; }}
QScrollBar::handle:horizontal {{ background: {BORDER_STRONG}; border-radius: 4px; min-width: 30px; }}
QScrollBar::handle:horizontal:hover {{ background: {MUTED}; }}

QSplitter::handle {{ background: transparent; }}
QSplitter::handle:horizontal {{ width: 8px; }}
QSplitter::handle:vertical {{ height: 8px; }}
QSplitter::handle:hover {{ background: {BORDER}; border-radius: 3px; }}

QCheckBox, QRadioButton {{ spacing: 8px; }}
QCheckBox::indicator, QRadioButton::indicator {{
  width: 15px; height: 15px; border: 1px solid {BORDER_STRONG}; background: {BG}; border-radius: 4px;
}}
QCheckBox::indicator:hover, QRadioButton::indicator:hover {{ border-color: {ACCENT}; }}
QRadioButton::indicator {{ border-radius: 8px; }}
QCheckBox::indicator:checked, QRadioButton::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
QStatusBar {{ background: {BG}; }}
QDialog QLabel {{ color: {TEXT}; }}
"""


def apply_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    palette = QPalette()
    for role, value in (
        (QPalette.Window, BG), (QPalette.WindowText, TEXT), (QPalette.Base, BG),
        (QPalette.AlternateBase, PANEL), (QPalette.Text, TEXT), (QPalette.Button, RAISED),
        (QPalette.ButtonText, TEXT), (QPalette.Highlight, ACCENT),
        (QPalette.HighlightedText, "#ffffff"), (QPalette.ToolTipBase, RAISED),
        (QPalette.ToolTipText, TEXT), (QPalette.PlaceholderText, MUTED),
    ):
        palette.setColor(role, QColor(value))
    palette.setColor(QPalette.Disabled, QPalette.Text, QColor(MUTED))
    palette.setColor(QPalette.Disabled, QPalette.ButtonText, QColor(MUTED))
    app.setPalette(palette)
    app.setStyleSheet(STYLESHEET)
