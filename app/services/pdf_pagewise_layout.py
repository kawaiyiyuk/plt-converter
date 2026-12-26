"""Independent, original-order page placement when stitching is inconclusive."""
import math
import os
from itertools import groupby
from typing import NamedTuple

from .pdf_renderer import MM_TO_PT, PAPER_SIZES_MM, PDF_MAX_PAGE_POINTS
from .pdf_to_plt import load_fitz, open_pdf_document


# A4 is commonly encoded as 595 x 842 points. Preserve those fractional
# edges instead of making a new sheet for less than half a PDF point.
_PAPER_TOLERANCE_PT = 0.5


def _axis(length, paper, margin):
    if length <= paper + _PAPER_TOLERANCE_PT:
        actual = max(length, paper)
        return 1, length, (actual - length) / 2, actual
    printable = paper - 2 * margin
    # MuPDF stores page boxes as float32. At an exact multiple, a rounded
    # width can otherwise trigger a nearly zero extra tile with an empty clip.
    count = math.ceil((length - length * 1e-7) / printable)
    return count, printable, margin, paper


def _paper_grid(width, height, target):
    short, long = PAPER_SIZES_MM[target['paper_size']]
    margin = target['margin_mm'] * MM_TO_PT
    def grid(w, h):
        return _axis(width, w * MM_TO_PT, margin), _axis(height, h * MM_TO_PT, margin)
    candidates = [grid(short, long), grid(long, short)]
    # Each source page may have its own orientation. Never put material from
    # another source page into spare space and never scale a page down.
    return min(candidates, key=lambda pair: (
        pair[0][0] * pair[1][0], (width > height) != (pair[0][3] > pair[1][3])))


def pagewise_sheets(source, target, *, add_single_margin=False):
    """Return (source index, visible crop, left, top, paper width/height) in pt."""
    fitz = load_fitz()
    sheets = []
    max_pages = max(1, int(os.getenv('PLT_MAX_OUTPUT_PAGES', '80')))
    with open_pdf_document(source, fitz) as doc:
        for index, page in enumerate(doc):
            width, height = page.rect.width, page.rect.height
            if not all(math.isfinite(v) and v > 0 for v in (width, height)):
                raise ValueError('原 PDF 页面尺寸无效')
            if target['single_page_output']:
                margin = target['margin_mm'] * MM_TO_PT if add_single_margin else 0
                page_width, page_height = width + 2 * margin, height + 2 * margin
                if max(page_width, page_height) > PDF_MAX_PAGE_POINTS + 1e-7:
                    if add_single_margin:
                        raise ValueError('单页 PDF 单边最多 5080mm（含页边距），请改选 A0–A4 分页输出')
                    raise ValueError('图纸无法自动排版，原页单边超过 5080mm，请改选 A0–A4 分页输出')
                sheets.append((index, (0, 0, width, height), margin, margin, page_width, page_height))
                continue
            horizontal, vertical = _paper_grid(width, height, target)
            columns, across, left, paper_width = horizontal
            rows, down, top, paper_height = vertical
            if len(sheets) + rows * columns > max_pages:
                raise ValueError(f'图纸无法自动排版，逐页转换将超过 {max_pages} 页，请选择更大的纸张或分批转换')
            for r in range(rows):
                for c in range(columns):
                    # Keep the source's true final edge, including any roundoff.
                    clip = (c * across, r * down,
                            width if c + 1 == columns else (c + 1) * across,
                            height if r + 1 == rows else (r + 1) * down)
                    sheets.append((index, clip, left, top, paper_width, paper_height))
    return sheets


class SheetPosition(NamedTuple):
    source_page: int
    row: int
    column: int
    rows: int
    columns: int


def split_sheet_positions(sheets):
    """Label only source pages that were split, using their actual tile bounds."""
    positions = {}
    for index, entries in groupby(enumerate(sheets), key=lambda entry: entry[1][0]):
        group = list(entries)
        if len(group) < 2:
            continue
        rows = {y: row for row, y in enumerate(sorted({sheet[1][1] for _, sheet in group}), 1)}
        columns = {x: column for column, x in enumerate(sorted({sheet[1][0] for _, sheet in group}), 1)}
        for ordinal, sheet in group:
            x, y = sheet[1][:2]
            positions[ordinal] = SheetPosition(index + 1, rows[y], columns[x], len(rows), len(columns))
    return positions


def physical_page_coordinates(source, *, verify_layer_images=False):
    """Normalize rotated /UserUnit pages only for the new repagination path.

    Some MuPDF versions report physical dimensions but a rotation translation
    in raw PDF units. Wrap affected pages at their actual visible size before
    extracting signatures. Keep the source byte stream unchanged on disk.
    """
    fitz = load_fitz()
    with open_pdf_document(source, fitz) as original:
        affected = set()
        for i, page in enumerate(original):
            if not page.rotation:
                continue
            matrix = page.rotation_matrix
            if ((page.rotation in (90, 180) and abs(matrix.e - page.rect.width) > .001)
                    or (page.rotation in (180, 270) and abs(matrix.f - page.rect.height) > .001)):
                affected.add(i)
        if not affected:
            return source
        if original.xref_get_key(original.pdf_catalog(), 'OCProperties')[0] != 'null':
            # Wrapping just one page would detach it from the layer defaults
            # in its catalog. Use the visible page graphics for analysis.
            for page in original:
                original.xref_set_key(page.xref, 'Annots', 'null')
            with fitz.open('pdf', original.convert_to_pdf()) as normalized:
                if verify_layer_images:
                    from .pdf_pagewise_render import check_flattened_images
                    check_flattened_images(original, normalized)
                normalized.set_metadata({'subject': (original.metadata or {}).get('subject', '')})
                return normalized.tobytes(garbage=3, deflate=True)
        with fitz.open() as normalized:
            first = 0
            for i in sorted(affected):
                if i > first:
                    normalized.insert_pdf(original, from_page=first, to_page=i-1)
                page = original[i]
                rect, angle = page.rect, page.rotation
                page.set_rotation(0)
                dest = normalized.new_page(width=rect.width, height=rect.height)
                if page.get_contents():
                    dest.show_pdf_page(dest.rect, original, i, rotate=-angle)
                first = i + 1
            if first < len(original):
                normalized.insert_pdf(original, from_page=first)
            normalized.set_metadata({'subject': (original.metadata or {}).get('subject', '')})
            return normalized.tobytes(garbage=3, deflate=True)
