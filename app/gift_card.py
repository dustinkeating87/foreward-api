"""Printable gift card (PDF, US Letter portrait) in the site's board look.

The board shows example rows: five courses stamped SOLD OUT, then the one
that OPENED. Courses are real registry courses (app/util/courses.py), as the
ad uses. Colours and type follow the locked "Reserved" look: white, ink
#151515, accent #FF6700 for selection only, Archivo.
"""

import io
import os
from typing import Optional

from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

INK = HexColor("#151515")
ACCENT = HexColor("#FF6700")
MUTED = HexColor("#606060")
RULE = HexColor("#CCCCCC")
PALE = HexColor("#F0F0F0")

_FONT_DIR = os.path.join(os.path.dirname(__file__), "assets", "fonts")
_fonts_loaded = False

# Shorter than the email's steps: three narrow columns on the card.
CARD_STEPS = [
    ("Claim your year", "Sign up with your mobile number. The texts go there."),
    ("Set an alert", "Courses, a day, a window, how many players."),
    ("Get the text", "A matching time opens, your phone goes off."),
]

BOARD_ROWS = [
    # (course, day, time, opened)
    ("Glen Abbey", "Sat 15 May", "07:10", False),
    ("Eagles Nest", "Sat 15 May", "07:20", False),
    ("Angus Glen", "Sat 15 May", "07:30", False),
    ("Royal Woodbine", "Sat 15 May", "07:30", False),
    ("Wooden Sticks", "Sat 15 May", "07:40", False),
    ("Lakeview", "Sat 15 May", "07:40", True),
]


def _load_fonts() -> None:
    global _fonts_loaded
    if _fonts_loaded:
        return
    for name, file in (("Archivo", "Archivo-Regular.ttf"),
                       ("Archivo-Bold", "Archivo-Bold.ttf"),
                       ("Archivo-ExtraBold", "Archivo-ExtraBold.ttf")):
        pdfmetrics.registerFont(TTFont(name, os.path.join(_FONT_DIR, file)))
    _fonts_loaded = True


def _tracked(c: canvas.Canvas, x: float, y: float, text: str, font: str, size: float,
             tracking: float = 0.08, color=MUTED, align: str = "left") -> None:
    """Uppercase label with letter spacing (tracking in em)."""
    text = text.upper()
    c.saveState()
    t = c.beginText()
    t.setFont(font, size)
    t.setCharSpace(size * tracking)
    width = pdfmetrics.stringWidth(text, font, size) + size * tracking * (len(text) - 1)
    if align == "right":
        x -= width
    t.setTextOrigin(x, y)
    t.setFillColor(color)
    t.textOut(text)
    c.drawText(t)
    c.restoreState()


def _fit(text: str, font: str, size: float, max_w: float, min_size: float = 10) -> float:
    while size > min_size and pdfmetrics.stringWidth(text, font, size) > max_w:
        size -= 0.5
    return size


def _wrap(text: str, font: str, size: float, max_w: float) -> list[str]:
    out: list[str] = []
    for para in text.split("\n"):
        line = ""
        for word in para.split():
            trial = f"{line} {word}".strip()
            if pdfmetrics.stringWidth(trial, font, size) <= max_w:
                line = trial
            else:
                if line:
                    out.append(line)
                line = word
        out.append(line)
    return out


def _flap(c: canvas.Canvas, x: float, y: float, w: float, h: float, text: str,
          fill=INK, text_color=white, stroke=None, size: float = 13) -> None:
    """One word flap: rounded cell, hinge shown as small notches on the edges."""
    if fill is None:
        c.setStrokeColor(stroke or MUTED)
        c.setLineWidth(1)
        c.roundRect(x, y, w, h, 3, stroke=1, fill=0)
    else:
        c.setFillColor(fill)
        c.roundRect(x, y, w, h, 3, stroke=0, fill=1)
        # hinge notches
        c.setFillColor(white)
        c.rect(x - 0.5, y + h / 2 - 0.75, 2.2, 1.5, stroke=0, fill=1)
        c.rect(x + w - 1.7, y + h / 2 - 0.75, 2.2, 1.5, stroke=0, fill=1)
    c.setFillColor(text_color)
    c.setFont("Archivo-Bold", size)
    c.drawString(x + 7, y + (h - size * 0.72) / 2, text)


def render_gift_card_pdf(gift: dict, year_line: Optional[str] = None) -> bytes:
    """gift needs: code, recipient_name, buyer_name, message (optional)."""
    from app.gift import claim_url, clean_line, clean_message, year_line as _year_line

    _load_fonts()
    buf = io.BytesIO()
    W, H = letter
    c = canvas.Canvas(buf, pagesize=letter)
    c.setTitle("Good Lie gift card")
    c.setAuthor("Good Lie")

    code = gift["code"]
    recipient = clean_line(gift.get("recipient_name"), 40) or "you"
    buyer = clean_line(gift.get("buyer_name"), 40)
    message = clean_message(gift.get("message"), 280)
    if year_line is None:
        year_line = _year_line("your")

    # Card frame
    m = 0.55 * inch
    cx, cy, cw, ch = m, m, W - 2 * m, H - 2 * m
    c.setFillColor(white)
    c.setStrokeColor(HexColor("#E6E6E6"))
    c.setLineWidth(0.8)
    c.roundRect(cx, cy, cw, ch, 4, stroke=1, fill=1)
    c.setFillColor(INK)
    c.rect(cx, cy + ch - 8, cw, 8, stroke=0, fill=1)

    pad = 0.5 * inch
    left = cx + pad
    right = cx + cw - pad
    inner_w = right - left
    y = cy + ch - 8 - 0.45 * inch

    # Masthead
    _tracked(c, left, y, "Good Lie", "Archivo-ExtraBold", 11, color=INK)
    _tracked(c, right, y, "Gift  ·  One year", "Archivo-Bold", 9, align="right")
    y -= 0.55 * inch

    # Headline
    head = f"For {recipient}."
    size = _fit(head, "Archivo-ExtraBold", 44, inner_w, 22)
    c.setFillColor(INK)
    c.setFont("Archivo-ExtraBold", size)
    c.drawString(left, y, head)
    y -= 0.36 * inch
    c.setFont("Archivo", 16)
    c.setFillColor(INK)
    c.drawString(left, y, "A year of tee time texts.")
    y -= 0.55 * inch

    # Board
    c.setFillColor(INK)
    c.rect(left, y, inner_w, 3, stroke=0, fill=1)
    y -= 0.2 * inch
    col_course, col_day, col_time, col_status = 0, 0.42, 0.64, 0.79
    for label, frac in (("Course", col_course), ("Day", col_day), ("Time", col_time), ("Status", col_status)):
        _tracked(c, left + inner_w * frac, y, label, "Archivo-Bold", 7.5)
    y -= 0.12 * inch
    row_h, flap_h = 0.42 * inch, 0.31 * inch
    for course, day, tee, opened in BOARD_ROWS:
        y -= row_h
        fy = y + (row_h - flap_h) / 2
        _flap(c, left, fy, inner_w * (col_day - 0.015), flap_h, course)
        _flap(c, left + inner_w * col_day, fy, inner_w * (col_time - col_day - 0.015), flap_h, day)
        _flap(c, left + inner_w * col_time, fy, inner_w * (col_status - col_time - 0.015), flap_h, tee)
        sw = inner_w * (1 - col_status)
        if opened:
            _flap(c, left + inner_w * col_status, fy, sw, flap_h, "OPENED", fill=ACCENT, text_color=INK)
        else:
            _flap(c, left + inner_w * col_status, fy, sw, flap_h, "SOLD OUT", fill=None,
                  text_color=MUTED, stroke=RULE)
        c.setStrokeColor(RULE)
        c.setLineWidth(0.6)
        c.line(left, y, right, y)
    y -= 0.16 * inch
    _tracked(c, left, y, "Example board", "Archivo", 7)
    y -= 0.5 * inch

    # The explainer sits on a fixed band just above the code block; the note
    # gets whatever room is left between the board and that band.
    base = cy + 0.5 * inch
    explainer_top = base + 1.55 * inch + 0.3 * inch + 1.45 * inch
    room_lines = max(1, int((y - explainer_top - 0.45 * inch) // 18))

    # Note from the buyer
    if message:
        lines = _wrap(message, "Archivo", 13, inner_w - 16)
        if len(lines) > room_lines:
            lines = lines[:room_lines]
            lines[-1] = lines[-1].rstrip(" .,") + "..."
        block_h = len(lines) * 18 + (20 if buyer else 0)
        c.setFillColor(ACCENT)
        c.rect(left, y - block_h + 12, 3, block_h, stroke=0, fill=1)
        c.setFillColor(INK)
        c.setFont("Archivo", 13)
        ty = y
        for line in lines:
            c.drawString(left + 14, ty, line)
            ty -= 18
        if buyer:
            c.setFillColor(MUTED)
            c.setFont("Archivo", 10.5)
            c.drawString(left + 14, ty - 2, f"From {buyer}")
        y -= block_h + 0.3 * inch
    elif buyer:
        c.setFillColor(MUTED)
        c.setFont("Archivo", 12)
        c.drawString(left, y, f"From {buyer}")
        y -= 0.4 * inch

    # What this is: the golfer may never have heard of Good Lie.
    from app.gift import EXPLAINER
    y = explainer_top
    c.setFillColor(INK)
    c.rect(left, y, inner_w, 2, stroke=0, fill=1)
    y -= 0.2 * inch
    _tracked(c, left, y, "What this is", "Archivo-Bold", 8, color=INK)
    y -= 0.22 * inch
    c.setFillColor(INK)
    c.setFont("Archivo", 11.5)
    for line in _wrap(EXPLAINER, "Archivo", 11.5, inner_w)[:3]:
        c.drawString(left, y, line)
        y -= 15
    y -= 8
    col_w = (inner_w - 2 * 12) / 3
    for i, (title, desc) in enumerate(CARD_STEPS):
        x = left + i * (col_w + 12)
        c.setFillColor(INK)
        c.roundRect(x, y - 4, 15, 15, 2, stroke=0, fill=1)
        c.setFillColor(white)
        c.setFont("Archivo-ExtraBold", 9)
        c.drawCentredString(x + 7.5, y + 0.5, str(i + 1))
        c.setFillColor(INK)
        c.setFont("Archivo-Bold", 10.5)
        c.drawString(x + 21, y, title)
        c.setFont("Archivo", 9.5)
        c.setFillColor(MUTED)
        ty = y - 14
        for line in _wrap(desc, "Archivo", 9.5, col_w)[:2]:
            c.drawString(x, ty, line)
            ty -= 12

    # Code block, pinned to the bottom of the card
    c.setFillColor(INK)
    c.rect(left, base + 1.55 * inch, inner_w, 3, stroke=0, fill=1)
    _tracked(c, left, base + 1.3 * inch, "Your gift code", "Archivo-Bold", 8)
    c.saveState()
    ct = c.beginText()
    ct.setFont("Archivo-ExtraBold", 30)
    ct.setCharSpace(2.5)
    ct.setFillColor(INK)
    ct.setTextOrigin(left, base + 0.88 * inch)
    ct.textOut(code)
    c.drawText(ct)
    c.restoreState()
    c.setFont("Archivo-Bold", 12)
    c.drawString(left, base + 0.6 * inch, "Claim it at goodlie.golf/gift/claim")
    c.setFont("Archivo", 9.5)
    c.setFillColor(MUTED)
    qr_size = 1.25 * inch
    text_w = inner_w - qr_size - 0.2 * inch
    yl = base + 0.32 * inch
    for line in _wrap(year_line, "Archivo", 9.5, text_w)[:2]:
        c.drawString(left, yl, line)
        yl -= 13
    c.drawString(left, yl - 2, "We watch the tee sheet. You get the text.")

    qr = QrCodeWidget(claim_url(code))
    qr.barFillColor = INK
    x1, y1, x2, y2 = qr.getBounds()
    d = Drawing(qr_size, qr_size, transform=[qr_size / (x2 - x1), 0, 0, qr_size / (y2 - y1), 0, 0])
    d.add(qr)
    renderPDF.draw(d, c, right - qr_size + 6, base + 0.02 * inch)

    c.showPage()
    c.save()
    return buf.getvalue()
