from __future__ import annotations

import io
import os
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

import qrcode
from qrcode.constants import ERROR_CORRECT_H
from qrcode.image.styledpil import StyledPilImage
from qrcode.image.styles.moduledrawers.pil import RoundedModuleDrawer
from qrcode.image.styles.colormasks import SolidFillColorMask


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _resolve_logo(spec_path: str | None) -> Path | None:
    candidates: list[str] = []
    if spec_path:
        candidates.append(spec_path)
    env = os.getenv("QR_LOGO_PATH")
    if env:
        candidates.append(env)
    here = Path(__file__).resolve().parent
    candidates += [
        str(here / "logo_clean.png"),
        str(here / "assets" / "logo_clean.png"),
        str(here.parent / "logo_clean.png"),
        str(here.parent / "assets" / "logo_clean.png"),
    ]
    for c in candidates:
        p = Path(c)
        if p.is_file():
            return p
    return None


@dataclass(frozen=True)
class QRSpec:
    canvas_size: int = 1280
    quiet_zone: int = 2
    background: str = "#1a1a2e"
    module_color: str = "#FFFFFF"
    logo_ratio: float = 0.20
    gap_px: int = 6
    logo_path: str | None = None
    rounded: bool = True          # скруглённые модули как в тесте
    radius_ratio: float = 0.9     # 0.9 — сильно скруглённые «пилюли»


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


def generate_qr_png(url: str, spec: QRSpec = QRSpec()) -> bytes:
    from PIL import Image, ImageDraw

    fg = _hex_to_rgb(spec.module_color)
    bg = _hex_to_rgb(spec.background)

    # box_size рассчитываем так, чтобы итог был ~spec.canvas_size
    matrix_probe = _make_matrix(url)
    modules = len(matrix_probe) + spec.quiet_zone * 2  # + border
    box_size = max(4, spec.canvas_size // modules)

    qr = qrcode.QRCode(
        error_correction=ERROR_CORRECT_H,
        box_size=box_size,
        border=spec.quiet_zone,
    )
    qr.add_data(url)
    qr.make(fit=True)

    if spec.rounded:
        image = qr.make_image(
            image_factory=StyledPilImage,
            module_drawer=RoundedModuleDrawer(radius_ratio=spec.radius_ratio),
            color_mask=SolidFillColorMask(front_color=fg, back_color=bg),
        ).convert("RGBA")
    else:
        image = qr.make_image(
            image_factory=StyledPilImage,
            color_mask=SolidFillColorMask(front_color=fg, back_color=bg),
        ).convert("RGBA")

    # ресайз до ровно canvas_size, чтобы Telegram не пережимал
    if image.size != (spec.canvas_size, spec.canvas_size):
        image = image.resize(
            (spec.canvas_size, spec.canvas_size), Image.LANCZOS
        )

    w, h = image.size
    logo_path = _resolve_logo(spec.logo_path)
    if logo_path is not None:
        logo_size = int(w * spec.logo_ratio)
        clear_size = logo_size + spec.gap_px * 2
        cx, cy = w // 2, h // 2

        # выемка под лого — цветом фона, круглая
        ImageDraw.Draw(image).ellipse(
            (cx - clear_size // 2, cy - clear_size // 2,
             cx + clear_size // 2, cy + clear_size // 2),
            fill=bg + (255,),
        )

        logo = Image.open(logo_path).convert("RGBA")
        bbox = logo.getbbox()
        if bbox:
            logo = logo.crop(bbox)
        logo = logo.resize((logo_size, logo_size), Image.LANCZOS)

        mask = Image.new("L", (logo_size, logo_size), 0)
        ImageDraw.Draw(mask).ellipse(
            (0, 0, logo_size - 1, logo_size - 1), fill=255
        )
        image.paste(logo, (cx - logo_size // 2, cy - logo_size // 2), mask)

    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def generate_qr_code_bytes(url: str, bg_template_path: str = "qr_template.png") -> bytes:
    del bg_template_path
    return generate_qr_png(url)


def generate_qr_svg(url: str, spec: QRSpec = QRSpec()) -> str:
    matrix = _make_matrix(url)
    modules = len(matrix)
    module_size = max(1, spec.canvas_size // modules)
    total = modules * module_size
    margin = (spec.canvas_size - total) // 2

    root = ET.Element("svg", {
        "xmlns": "http://www.w3.org/2000/svg",
        "width": str(spec.canvas_size), "height": str(spec.canvas_size),
        "viewBox": f"0 0 {spec.canvas_size} {spec.canvas_size}",
    })
    ET.SubElement(root, "rect", {
        "width": str(spec.canvas_size), "height": str(spec.canvas_size),
        "fill": spec.background,
    })
    group = ET.SubElement(root, "g", {"shape-rendering": "geometricPrecision"})
    for row, values in enumerate(matrix):
        for col, active in enumerate(values):
            if active:
                ET.SubElement(group, "rect", {
                    "x": str(margin + col * module_size),
                    "y": str(margin + row * module_size),
                    "width": str(module_size), "height": str(module_size),
                    "fill": spec.module_color,
                })
    return ET.tostring(root, encoding="unicode")


def svg_bytes(url: str) -> bytes:
    return generate_qr_svg(url).encode("utf-8")


def validate_qr_url(url: str) -> bool:
    import cv2
    import numpy as np

    image = cv2.imdecode(
        np.frombuffer(generate_qr_png(url), dtype=np.uint8),
        cv2.IMREAD_COLOR,
    )
    decoded, points, _ = cv2.QRCodeDetector().detectAndDecode(image)
    return points is not None and decoded == url


def generate_qr_thumbnail(url: str, size: int = 320, spec: QRSpec = QRSpec()) -> bytes:
    from PIL import Image

    png = generate_qr_png(url, spec)
    img = Image.open(io.BytesIO(png)).convert("RGB")
    img.thumbnail((size, size), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90, optimize=True)
    return buf.getvalue()
