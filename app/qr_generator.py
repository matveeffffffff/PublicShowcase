from __future__ import annotations

import io
from dataclasses import dataclass
from xml.etree import ElementTree as ET

import qrcode
from qrcode.constants import ERROR_CORRECT_H


@dataclass(frozen=True)
class QRSpec:
    canvas_size: int = 2048
    quiet_zone: int = 4
    module_size: int = 0
    background: str = "#070A16"
    module_color: str = "#F5F7FF"


def _make_matrix(url: str) -> list[list[bool]]:
    if not url.startswith(("https://", "http://")):
        raise ValueError("QR content must be an HTTP(S) URL")
    qr = qrcode.QRCode(
        version=None,
        error_correction=ERROR_CORRECT_H,
        box_size=1,
        border=4,
    )
    qr.add_data(url)
    qr.make(fit=True)
    return qr.get_matrix()


def _layout(matrix: list[list[bool]], spec: QRSpec) -> tuple[int, int, int]:
    modules = len(matrix)
    module_size = spec.module_size or max(1, spec.canvas_size // modules)
    total = modules * module_size
    margin = (spec.canvas_size - total) // 2
    return module_size, margin, margin


def generate_qr_svg(url: str, spec: QRSpec = QRSpec()) -> str:
    """Return a valid vector SVG containing the real QR matrix and quiet zone."""
    matrix = _make_matrix(url)
    module_size, left, top = _layout(matrix, spec)
    size = max(spec.canvas_size, len(matrix) * module_size + 2 * left)
    root = ET.Element("svg", {
        "xmlns": "http://www.w3.org/2000/svg",
        "width": str(size),
        "height": str(size),
        "viewBox": f"0 0 {size} {size}",
        "role": "img",
        "aria-label": "Telegram QR code",
    })
    ET.SubElement(root, "rect", {"width": str(size), "height": str(size), "fill": spec.background})
    qr_size = len(matrix) * module_size
    ET.SubElement(root, "rect", {
        "x": str(left), "y": str(top), "width": str(qr_size), "height": str(qr_size),
        "fill": "#FFFFFF",
    })
    # Glow stays outside the QR data area and cannot merge QR modules.
    defs = ET.SubElement(root, "defs")
    filter_node = ET.SubElement(defs, "filter", {"id": "neon", "x": "-20%", "y": "-20%", "width": "140%", "height": "140%"})
    ET.SubElement(filter_node, "feGaussianBlur", {"stdDeviation": "18"})
    ET.SubElement(root, "rect", {
        "x": str(left - 12), "y": str(top - 12),
        "width": str(len(matrix) * module_size + 24),
        "height": str(len(matrix) * module_size + 24),
        "rx": "18", "fill": "none", "stroke": "#7A35FF", "stroke-width": "10",
        "opacity": "0.28", "filter": "url(#neon)",
    })
    group = ET.SubElement(root, "g", {"shape-rendering": "crispEdges"})
    for row, values in enumerate(matrix):
        for column, active in enumerate(values):
            if active:
                x = left + column * module_size
                y = top + row * module_size
                ET.SubElement(group, "rect", {
                    "x": str(x), "y": str(y),
                    "width": str(module_size), "height": str(module_size),
                    "fill": "#080B16",
                })
    return ET.tostring(root, encoding="unicode")


def generate_qr_png(url: str, spec: QRSpec = QRSpec()) -> bytes:
    """Return a high-resolution PNG rendered from the same square QR matrix."""
    from PIL import Image, ImageDraw

    matrix = _make_matrix(url)
    module_size, left, top = _layout(matrix, spec)
    size = max(spec.canvas_size, len(matrix) * module_size + 2 * left)
    image = Image.new("RGB", (size, size), spec.background)
    draw = ImageDraw.Draw(image)
    # Draw glow only in the dark area outside the QR bounding box.
    qr_right = left + len(matrix) * module_size
    qr_bottom = top + len(matrix) * module_size
    draw.rectangle((left - 4, top - 4, qr_right + 4, qr_bottom + 4), outline="#5224A8", width=4)
    draw.rectangle((left, top, qr_right - 1, qr_bottom - 1), fill="#FFFFFF")
    for row, values in enumerate(matrix):
        for column, active in enumerate(values):
            if active:
                x = left + column * module_size
                y = top + row * module_size
                draw.rectangle((x, y, x + module_size - 1, y + module_size - 1), fill="#080B16")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=False)
    return buffer.getvalue()


def generate_qr_code_bytes(url: str, bg_template_path: str = "qr_template.png") -> bytes:
    """Compatibility entry point used by the bot; template is intentionally ignored."""
    del bg_template_path
    return generate_qr_png(url)


def validate_qr_url(url: str) -> bool:
    """Decode the generated PNG and require an exact URL round trip."""
    import cv2
    import numpy as np

    image = cv2.imdecode(np.frombuffer(generate_qr_png(url), dtype=np.uint8), cv2.IMREAD_COLOR)
    decoded, points, _ = cv2.QRCodeDetector().detectAndDecode(image)
    return points is not None and decoded == url


def svg_bytes(url: str) -> bytes:
    return generate_qr_svg(url).encode("utf-8")
