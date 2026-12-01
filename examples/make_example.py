"""Generate a realistic zoomed comparison screenshot for pdf-compress.

Builds a high-resolution synthetic cut/fill map with fine red/blue/black
engineering callout text, embeds it losslessly in a PDF (like a bloated
TBC/Bluebeam export), compresses it with ``compress_pdf.py`` (q90, 4:4:4
chroma) vs. typical aggressive PDF compression (q60, 4:2:0 chroma), and writes
a side-by-side 300% zoomed comparison to ``docs/compression_comparison.png``.

Usage::

    python examples/make_example.py
"""
from __future__ import annotations

import io
import math
import subprocess
import sys
import tempfile
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pikepdf
from PIL import Image, ImageDraw, ImageFont

REPO = Path(__file__).resolve().parents[1]
DOCS = REPO / "docs"


def _make_synthetic_cf_image(w: int = 2400, h: int = 1600) -> Image.Image:
    """Create a realistic high-res TBC-style cut/fill map with fine text & colored callouts."""
    xs = np.linspace(0, 40, w)
    zs = np.linspace(140, 160, h)
    XX, ZZ = np.meshgrid(xs, zs)

    # Multi-scale undulating cut/fill surface
    rng = np.random.default_rng(19)
    val = (
        0.18 * np.sin(XX * 0.24) * np.cos(ZZ * 0.28)
        + 0.14 * np.sin(XX * 0.55 + ZZ * 0.42 + 0.8)
        + 0.22 * np.exp(-(((XX - 11.0) / 5.0) ** 2 + ((ZZ - 150.0) / 4.2) ** 2))
        - 0.24 * np.exp(-(((XX - 25.0) / 6.0) ** 2 + ((ZZ - 149.0) / 4.5) ** 2))
        + rng.normal(0.0, 0.015, (h, w))
    )

    # TBC-like stepped cut/fill palette blended over light grey mesh
    breaks = [-0.25, -0.15, -0.05, 0.05, 0.15, 0.25]
    colors = np.array([
        [0, 60, 210],     # deep fill (blue)
        [35, 145, 245],   # med fill (cyan-blue)
        [30, 175, 70],    # light fill (green)
        [235, 238, 242],  # on grade (neutral)
        [250, 225, 45],   # light cut (yellow)
        [245, 145, 25],   # med cut (orange)
        [220, 35, 35],    # deep cut (red)
    ], dtype=float)
    idx = np.digitize(val, breaks)
    rgb = colors[idx] * 0.58 + 240.0 * 0.42
    # Subtle scan-mesh grain so Flate/PNG doesn't over-compress artificially
    rgb += rng.normal(0.0, 6.5, (h, w, 3))
    rgb = np.clip(np.rint(rgb), 0, 255).astype(np.uint8)
    img = Image.fromarray(rgb, mode="RGB")
    draw = ImageDraw.Draw(img)

    # Crisp thin gridlines
    for x in range(0, w, 160):
        draw.line([(x, 0), (x, h)], fill=(120, 128, 138), width=1)
    for y in range(0, h, 160):
        draw.line([(0, y), (w, y)], fill=(120, 128, 138), width=1)

    try:
        f_sm = ImageFont.truetype("arial.ttf", 18)
        f_bold = ImageFont.truetype("arialbd.ttf", 20)
        f_hdr = ImageFont.truetype("arialbd.ttf", 26)
    except OSError:
        f_sm = f_bold = f_hdr = ImageFont.load_default()

    # White header banner & red/blue engineering callouts (the exact things 4:2:0 ruins!)
    draw.rectangle([30, 28, 920, 145], fill=(255, 255, 255), outline=(40, 50, 65), width=2)
    draw.text((48, 42), "CUT / FILL MAP - WEST ROCK WALL  (STA 0+005 TO 0+045)", fill=(20, 30, 45), font=f_hdr)
    draw.text((48, 78), "RED = TIGHT ROCK TO EXCAVATE (CUT)   |   BLUE = OVERBREAK (FILL)", fill=(195, 24, 24), font=f_bold)
    draw.text((48, 108), "TOLERANCE: +/-0.050 m   |   SYNTHETIC DEMO SHEET (LOCAL GRID)", fill=(25, 75, 165), font=f_sm)

    # Dense fine TBC-style point labels across the map (black, red, and blue text)
    for gy in range(220, h - 100, 110):
        for gx in range(110, w - 120, 175):
            v = float(val[gy, gx])
            lbl = f"{abs(v):.3f}{'C' if v >= 0 else 'F'}"
            # Small cross marker
            draw.line([(gx - 6, gy), (gx + 6, gy)], fill=(30, 30, 30), width=1)
            draw.line([(gx, gy - 6), (gx, gy + 6)], fill=(30, 30, 30), width=1)
            tcol = (185, 15, 15) if v > 0.15 else ((15, 55, 175) if v < -0.15 else (25, 25, 25))
            draw.text((gx + 9, gy - 11), lbl, fill=tcol, font=f_sm)

    # Add a crisp Bluebeam-style red callout box right in our zoom region
    bx0, by0, bx1, by1 = 560, 470, 930, 585
    draw.rectangle([bx0, by0, bx1, by1], fill=(255, 255, 255), outline=(210, 25, 25), width=2)
    draw.text((bx0 + 14, by0 + 14), "HIGH SPOT: +0.342C (RE-BLAST)", fill=(205, 18, 18), font=f_bold)
    draw.text((bx0 + 14, by0 + 44), "STA 0+012.40  |  EL 148.650 m", fill=(25, 35, 50), font=f_sm)
    draw.text((bx0 + 14, by0 + 72), "CHECK TOE CLEARANCE: 0.050 m MIN", fill=(22, 85, 185), font=f_sm)
    draw.line([(bx1, by0 + 55), (bx1 + 65, by0 + 95)], fill=(210, 25, 25), width=3)

    return img


def _save_pdf_with_image(pdf_path: Path, img: Image.Image, jpeg_quality: int | None = None, subsampling: int = 0) -> None:
    """Write a single-page PDF containing img as either Flate (uncompressed/lossless) or JPEG."""
    pdf = pikepdf.Pdf.new()
    w, h = img.size
    if jpeg_quality is None:
        raw = img.tobytes()
        stream = pikepdf.Stream(pdf, raw)
        stream["/Type"] = pikepdf.Name("/XObject")
        stream["/Subtype"] = pikepdf.Name("/Image")
        stream["/Width"] = w
        stream["/Height"] = h
        stream["/ColorSpace"] = pikepdf.Name("/DeviceRGB")
        stream["/BitsPerComponent"] = 8
    else:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=jpeg_quality, subsampling=subsampling, optimize=True)
        stream = pikepdf.Stream(pdf, buf.getvalue())
        stream["/Type"] = pikepdf.Name("/XObject")
        stream["/Subtype"] = pikepdf.Name("/Image")
        stream["/Width"] = w
        stream["/Height"] = h
        stream["/ColorSpace"] = pikepdf.Name("/DeviceRGB")
        stream["/BitsPerComponent"] = 8
        stream["/Filter"] = pikepdf.Name("/DCTDecode")

    pw, ph = 1224.0, 792.0  # 11x17 landscape
    content = f"q {pw} 0 0 {ph} 0 0 cm /Im0 Do Q".encode("ascii")
    page = pikepdf.Dictionary(
        Type=pikepdf.Name("/Page"),
        MediaBox=pikepdf.Array([0, 0, pw, ph]),
        Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=stream)),
        Contents=pikepdf.Stream(pdf, content),
    )
    pdf.pages.append(pikepdf.Page(page))
    pdf.save(pdf_path)


def _extract_first_image(pdf_path: Path) -> Image.Image:
    with pikepdf.open(pdf_path) as pdf:
        xobj = next(iter(pdf.pages[0].Resources.XObject.values()))
        return pikepdf.PdfImage(xobj).as_pil_image().convert("RGB")


def main() -> int:
    DOCS.mkdir(exist_ok=True)
    orig_img = _make_synthetic_cf_image()

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        orig_pdf = tmp / "cut_fill_map.pdf"
        agg_pdf = tmp / "cut_fill_map_aggressive.pdf"
        out_pdf = tmp / "cut_fill_map_compressed.pdf"

        # 1. Bloated original (lossless Flate image in PDF, typical TBC/Bluebeam export)
        _save_pdf_with_image(orig_pdf, orig_img, jpeg_quality=None)

        # 2. Typical aggressive PDF compression (q55, 4:2:0 chroma subsampling)
        _save_pdf_with_image(agg_pdf, orig_img, jpeg_quality=55, subsampling=2)

        # 3. Actual pdf-compress default (q90, 4:4:4 chroma)
        subprocess.run([sys.executable, str(REPO / "compress_pdf.py"), str(orig_pdf), "-o", str(out_pdf)], check=True)

        sz_orig = orig_pdf.stat().st_size / (1024 * 1024)
        sz_agg = agg_pdf.stat().st_size / (1024 * 1024)
        sz_ours = out_pdf.stat().st_size / (1024 * 1024)
        pct_ours = (1.0 - sz_ours / sz_orig) * 100.0
        pct_agg = (1.0 - sz_agg / sz_orig) * 100.0

        img_orig = _extract_first_image(orig_pdf)
        img_agg = _extract_first_image(agg_pdf)
        img_ours = _extract_first_image(out_pdf)

    # Crop a 460x280 detail covering the red callout box + fine cut/fill labels and scale 2.5x (nearest)
    # so pixel-level JPEG chroma artifacts vs crisp 4:4:4 text are unmistakably visible
    crop_box = (545, 455, 975, 705)  # 430 x 250
    zoom = 2
    cw = (crop_box[2] - crop_box[0]) * zoom
    ch = (crop_box[3] - crop_box[1]) * zoom

    c_orig = img_orig.crop(crop_box).resize((cw, ch), Image.NEAREST)
    c_agg = img_agg.crop(crop_box).resize((cw, ch), Image.NEAREST)
    c_ours = img_ours.crop(crop_box).resize((cw, ch), Image.NEAREST)

    pad = 22
    hdr = 64
    w_tot = pad * 4 + cw * 3
    h_tot = pad * 2 + hdr + ch
    canvas = Image.new("RGB", (w_tot, h_tot), (241, 245, 249))
    draw = ImageDraw.Draw(canvas)

    try:
        f_title = ImageFont.truetype("arialbd.ttf", 21)
        f_sub = ImageFont.truetype("arial.ttf", 16)
    except OSError:
        f_title = f_sub = ImageFont.load_default()

    panels = [
        (c_orig, "Original PDF (lossless Flate)", f"{sz_orig:.1f} MB  (100%)  -  200% zoom", (30, 41, 59), (148, 163, 184)),
        (c_agg, "Typical aggressive PDF compress (q55, 4:2:0)", f"{sz_agg:.2f} MB  (-{pct_agg:.0f}%)  -  blurry halos & muddy red text", (185, 28, 28), (220, 38, 38)),
        (c_ours, "pdf-compress default (q90, 4:4:4)", f"{sz_ours:.2f} MB  (-{pct_ours:.0f}%)  -  crisp text, no color bleed", (21, 128, 61), (22, 163, 74)),
    ]
    for i, (im, t1, t2, col, bcol) in enumerate(panels):
        x = pad + i * (cw + pad)
        y = pad + hdr
        draw.text((x, pad + 4), t1, fill=col, font=f_title)
        draw.text((x, pad + 32), t2, fill=(71, 85, 105), font=f_sub)
        canvas.paste(im, (x, y))
        draw.rectangle([x, y, x + cw, y + ch], outline=bcol, width=2)

    out_png = DOCS / "compression_comparison.png"
    canvas.save(out_png, format="PNG", optimize=True)
    print(f"wrote {out_png}  (orig={sz_orig:.2f} MB, agg={sz_agg:.2f} MB, pdf-compress={sz_ours:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
