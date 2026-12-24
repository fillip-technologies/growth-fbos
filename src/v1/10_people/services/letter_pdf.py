"""
HR letters as PDFs on the company letterhead, drawn by WeasyPrint. The letterhead layout is the one of
Money's proforma PDFs (`11_finance/services/pdf_render.py`); a company without images gets its name as heading.
Every value is escaped and nothing but embedded images can be loaded.
"""

from dataclasses import dataclass
from datetime import date
from html import escape
import re
from typing import Optional

from anyio import to_thread

from services.letter_types import format_date

STYLE = """
@page {
  size: A4;
  margin: 22mm 20mm 20mm;
  @bottom-center { content: "Page " counter(page) " of " counter(pages); font-size: 8pt; color: #64748b; }
}
body { font-family: "DejaVu Sans", sans-serif; font-size: 10pt; color: #0f172a; line-height: 1.55; }
.org { font-size: 15pt; font-weight: bold; border-bottom: 2px solid #0f172a; padding-bottom: 8px; margin-bottom: 18px; }
.meta { display: flex; justify-content: space-between; margin-bottom: 16px; }
.to { margin-bottom: 16px; }
.subject { font-weight: bold; margin-bottom: 14px; }
p { margin: 0 0 11px; overflow-wrap: anywhere; orphans: 2; widows: 2; }
.draft { position: fixed; top: 42%; left: 0; right: 0; text-align: center; font-size: 76pt; color: rgba(220, 38, 38, .12); transform: rotate(-30deg); font-weight: bold; }
"""

# Each image spans the 180 mm text width and keeps its shape up to a height limit; the page margins grow to
# fit it. Values in mm.
TEXT_WIDTH = 180.0
MAX_HEADER = 45.0
MAX_FOOTER = 40.0
HEADER_TOP = 9.0
FOOTER_BOTTOM = 5.0
PAGE_NO = 6.0
GAP = 6.0


@dataclass(frozen=True)
class LetterPage:
    """Everything printed on a letter."""

    company_name: str
    to_lines: tuple[str, ...]
    subject: str
    body: str
    dated: date
    number: Optional[str] = None
    images: Optional[dict] = None  # the letterhead, as the CRM answers it
    draft: bool = False


def _height(ratio: float, limit: float) -> float:
    return round(min(TEXT_WIDTH * ratio, limit), 1) or limit


def _image(images: Optional[dict], part: str) -> Optional[tuple[str, float]]:
    image = (images or {}).get(part)
    if not image or not image.get("uri"):
        return None
    return escape(str(image["uri"])), float(image.get("ratio") or 0.0)


def _letterhead(images: Optional[dict]) -> tuple[str, str]:
    style, parts = "", ""
    header, footer = _image(images, "header"), _image(images, "footer")
    if header:
        height = _height(header[1], MAX_HEADER)
        style += (
            f"@page {{ margin-top: {HEADER_TOP + height + GAP}mm; margin-left: 15mm; margin-right: 15mm;"
            f" @top-center {{ content: element(lh-header); vertical-align: top; padding-top: {HEADER_TOP}mm; }} }}"
            ".lh-header { position: running(lh-header); }"
            f".lh-header img {{ display: block; width: {TEXT_WIDTH}mm; height: {height}mm; object-fit: contain; }}"
        )
        parts += f'<div class="lh-header"><img src="{header[0]}" alt=""></div>'
    if footer:
        height = _height(footer[1], MAX_FOOTER)
        style += (
            f"@page {{ margin-bottom: {FOOTER_BOTTOM + PAGE_NO + height + GAP}mm; margin-left: 15mm; margin-right: 15mm;"
            f" @bottom-center {{ content: element(lh-footer); vertical-align: bottom; padding-bottom: {FOOTER_BOTTOM}mm; }} }}"
            ".lh-footer { position: running(lh-footer); }"
            f".lh-footer img {{ display: block; width: {TEXT_WIDTH}mm; height: {height}mm; object-fit: contain; }}"
            f".lh-footer .page-no {{ height: {PAGE_NO}mm; padding-top: 1.5mm; text-align: center; font-size: 8pt; color: #64748b; }}"
            '.lh-footer .page-no::after { content: "Page " counter(page) " of " counter(pages); }'
        )
        parts += f'<div class="lh-footer"><img src="{footer[0]}" alt=""><div class="page-no"></div></div>'
    return style, parts


def _paragraphs(text: str) -> str:
    blocks = [block for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip()) if block.strip()]
    return "".join("<p>" + "<br>".join(escape(line) for line in block.split("\n")) + "</p>" for block in blocks)


def letter_html(page: LetterPage) -> str:
    style, parts = _letterhead(page.images)
    heading = "" if _image(page.images, "header") else f'<div class="org">{escape(page.company_name)}</div>'
    reference = f"Ref: {escape(page.number)}" if page.number else ""
    watermark = '<div class="draft">DRAFT</div>' if page.draft else ""
    to_lines = "<br>".join(escape(line) for line in page.to_lines if line)
    return (
        f'<!doctype html><html><head><meta charset="utf-8"><title>{escape(page.subject)}</title>'
        f"<style>{STYLE}{style}</style></head><body>{parts}{watermark}{heading}"
        f'<div class="meta"><div>{reference}</div><div>Date: {format_date(page.dated)}</div></div>'
        f'<div class="to">To,<br>{to_lines}</div>'
        f'<div class="subject">Subject: {escape(page.subject)}</div>'
        f"{_paragraphs(page.body)}</body></html>"
    )


def _write_pdf(html: str) -> bytes:
    # Imported here: WeasyPrint loads Pango when imported, which only letters need.
    from weasyprint import HTML
    from weasyprint.urls import URLFetcher

    return HTML(string=html, url_fetcher=URLFetcher(allowed_protocols={"data"})).write_pdf()


async def draw(page: LetterPage) -> bytes:
    """Drawing a PDF takes CPU: run WeasyPrint off the event loop."""
    return await to_thread.run_sync(_write_pdf, letter_html(page))
