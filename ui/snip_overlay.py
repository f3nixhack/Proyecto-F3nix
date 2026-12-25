"""
F3NIX Screen Snip & Ask Overlay (Ctrl + Alt + R)
Selector visual de región de pantalla estilo Herramienta Recortes:
- Congela la pantalla actual y permite arrastrar un rectángulo neón sobre código, errores, tablas o texto.
- Extrae el texto al instante (< 100ms) con winocr (Windows OCR nativo) y también provee base64 JPEG
  por si la región es puramente visual (gráfico/imagen sin texto).
"""

import io
import base64
import logging
from typing import Optional
from PyQt6.QtCore import Qt, QRect, QPoint, pyqtSignal
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QPixmap, QFont, QGuiApplication
from PyQt6.QtWidgets import QWidget

logger = logging.getLogger(__name__)


def extract_text_from_pil(pil_image) -> str:
    """Ejecuta OCR nativo ultrarrápido de Windows (winocr) en español con fallback inglés."""
    if pil_image is None:
        return ""
    try:
        import winocr
        for lang in ("es", "en"):
            try:
                res = winocr.recognize_pil_sync(pil_image, lang)
                txt = (res.get("text", "") if isinstance(res, dict) else "").strip()
                if txt:
                    return txt
            except Exception:
                continue
    except Exception as e:
        logger.warning(f"winocr no disponible para recorte: {e}")
    return ""


def pil_to_base64_jpeg(pil_image, quality: int = 85) -> str:
    buf = io.BytesIO()
    pil_image.convert("RGB").save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


class ScreenSnipOverlay(QWidget):
    """Overlay fullscreen para recortar un área de pantalla y analizarla en ~1s con F3NIX."""
    # Emite: (ocr_text, image_base64)
    snip_completed = pyqtSignal(str, str)
    snip_cancelled = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool
        )
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMouseTracking(True)

        self._screenshot_pixmap: Optional[QPixmap] = None
        self._origin = QPoint()
        self._current = QPoint()
        self._selecting = False
        self._dpr = 1.0

    def start_snip(self):
        """Captura la pantalla actual y muestra el selector fullscreen."""
        screen = QGuiApplication.primaryScreen()
        if not screen:
            self.snip_cancelled.emit()
            return

        self._dpr = float(screen.devicePixelRatio() or 1.0)
        self._screenshot_pixmap = screen.grabWindow(0)
        geom = screen.geometry()
        self.setGeometry(geom)
        self._selecting = False
        self._origin = QPoint()
        self._current = QPoint()
        self.showFullScreen()
        self.raise_()
        self.activateWindow()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._selecting = False
            self.hide()
            self.snip_cancelled.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._origin = event.pos()
            self._current = event.pos()
            self._selecting = True
            self.update()
            event.accept()
        elif event.button() == Qt.MouseButton.RightButton:
            self._selecting = False
            self.hide()
            self.snip_cancelled.emit()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._selecting:
            self._current = event.pos()
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._selecting:
            self._selecting = False
            self._current = event.pos()
            rect = QRect(self._origin, self._current).normalized()
            self.hide()

            if rect.width() < 12 or rect.height() < 12 or self._screenshot_pixmap is None:
                self.snip_cancelled.emit()
                return

            self._process_cropped_region(rect)
            event.accept()

    def _process_cropped_region(self, rect: QRect):
        """Recorta la región del QPixmap, ejecuta winocr y emite el resultado."""
        try:
            # Escalar coordenadas al tamaño físico real del pixmap (DPI scaling)
            scaled_rect = QRect(
                int(rect.x() * self._dpr),
                int(rect.y() * self._dpr),
                int(rect.width() * self._dpr),
                int(rect.height() * self._dpr)
            )
            cropped_pix = self._screenshot_pixmap.copy(scaled_rect)

            # Convertir QPixmap -> PIL Image en memoria
            from PyQt6.QtCore import QBuffer, QIODevice
            from PIL import Image
            qbuf = QBuffer()
            qbuf.open(QIODevice.OpenModeFlag.ReadWrite)
            cropped_pix.save(qbuf, "PNG")
            pil_img = Image.open(io.BytesIO(bytes(qbuf.data())))

            ocr_text = extract_text_from_pil(pil_img)
            img_b64 = pil_to_base64_jpeg(pil_img, quality=85)
            self.snip_completed.emit(ocr_text, img_b64)
        except Exception as e:
            logger.error(f"Error procesando recorte de pantalla: {e}")
            self.snip_cancelled.emit()

    def paintEvent(self, event):
        painter = QPainter(self)
        if self._screenshot_pixmap:
            painter.drawPixmap(self.rect(), self._screenshot_pixmap)

        # Velo oscuro translúcido sobre toda la pantalla
        painter.fillRect(self.rect(), QColor(6, 10, 20, 135))

        # Banner superior de ayuda
        banner_rect = QRect((self.width() - 520) // 2, 22, 520, 38)
        painter.setPen(QPen(QColor(0, 229, 255, 190), 1.5))
        painter.setBrush(QBrush(QColor(10, 16, 30, 220)))
        painter.drawRoundedRect(banner_rect, 10, 10)
        painter.setPen(QColor("#F8FAFC"))
        painter.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
        painter.drawText(
            banner_rect,
            Qt.AlignmentFlag.AlignCenter,
            "✂️ F3NIX Recorte IA — Arrastra sobre el error, texto o tabla  •  ESC para cancelar"
        )

        # Región seleccionada brillante sin velo
        if self._selecting:
            sel = QRect(self._origin, self._current).normalized()
            if sel.width() > 2 and sel.height() > 2 and self._screenshot_pixmap:
                src = QRect(
                    int(sel.x() * self._dpr),
                    int(sel.y() * self._dpr),
                    int(sel.width() * self._dpr),
                    int(sel.height() * self._dpr)
                )
                painter.drawPixmap(sel, self._screenshot_pixmap, src)
                painter.setPen(QPen(QColor("#00E5FF"), 2.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(sel)

                # Etiqueta con dimensiones
                dim_txt = f"{sel.width()} × {sel.height()} px"
                painter.setPen(QColor("#00E5FF"))
                painter.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
                painter.drawText(sel.x() + 4, max(16, sel.y() - 6), dim_txt)

        painter.end()
