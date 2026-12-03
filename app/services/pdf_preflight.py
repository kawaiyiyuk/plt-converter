"""Advisory facts about a PDF page for the manual PDF → PLT workbench."""
import math
from collections import defaultdict

from .pdf_to_plt import BEZIER_STEPS, MM_TO_PT, iter_native_clipped_drawings


def page_preflight(page, drawings, fitz, output_limit):
    weights = {'c': BEZIER_STEPS, 'l': 1, 're': 4, 'qu': 4}
    total = 0
    repeated = False
    seen = set()
    has_vector = False
    for drawing in drawings:
        if drawing.get('type') in ('group', 'clip'):
            continue
        has_vector = True
        for item in drawing.get('items', ()):
            total += weights.get(item[0], 0)
            if not repeated and item[0] in weights:
                if item in seen:
                    repeated = True
                    seen.clear()
                elif len(seen) < 4096:
                    # This is only a positive hint, not an exhaustive uniqueness test.
                    seen.add(item)
    result = {'vector_segment_upper_bound': total if has_vector else None,
              'has_repeated_geometry': repeated, 'output_segment_limit': output_limit}
    frame = page_frame_margins(page, drawings, fitz)
    if frame is not None:
        result['frame_margins_mm'] = frame
    return result


def page_frame_margins(page, drawings, fitz):
    """Find one complete visible stroked inner rectangle close to all four edges."""
    rect = page.rect
    band = 15 * MM_TO_PT
    horizontal = defaultdict(set)
    vertical = set()
    candidates = set()
    rotation = page.rotation_matrix

    def candidate(left, top, right, bottom):
        margins = (left, top, rect.width - right, rect.height - bottom)
        if (left < rect.width / 2 < right and top < rect.height / 2 < bottom
                and all(0 < inset <= band for inset in margins)):
            candidates.add(margins)

    for drawing, visible in iter_native_clipped_drawings(page, drawings, fitz, rect):
        ink = drawing.get('color')
        items = drawing.get('items', ())
        if (not ink or min(ink) >= 1 or not drawing.get('stroke_opacity', 1)
                or len(items) > 4):
            continue
        for item in items:
            if item[0] == 're':
                box = fitz.Rect(item[1]).normalize() * rotation
                if visible.contains(box):
                    candidate(*box)
            elif item[0] == 'l':
                a, b = (fitz.Point(p) * rotation for p in item[1:3])
                if not all(visible.x0 <= p.x <= visible.x1 and visible.y0 <= p.y <= visible.y1
                           for p in (a, b)):
                    continue
                if a.y == b.y and min(a.x, b.x) < rect.width / 2 < max(a.x, b.x):
                    if 0 < min(a.y, rect.height - a.y) <= band:
                        horizontal[(min(a.x, b.x), max(a.x, b.x))].add(a.y)
                if a.x == b.x and min(a.y, b.y) < rect.height / 2 < max(a.y, b.y):
                    if 0 < min(a.x, rect.width - a.x) <= band:
                        vertical.add((a.x, min(a.y, b.y), max(a.y, b.y)))
    for (left, right), ends in horizontal.items():
        if len(ends) != 2:
            continue
        top, bottom = sorted(ends)
        if (left, top, bottom) in vertical and (right, top, bottom) in vertical:
            candidate(left, top, right, bottom)
    if len(candidates) == 1:
        return dict(zip(('left', 'top', 'right', 'bottom'),
                        (v / MM_TO_PT for v in candidates.pop())))
    return None


def common_frame_margins(pages, indexes):
    """Only share measurements when every participating page has the same frame."""
    selected = None if indexes is None else set(indexes)
    hints = []
    for page in pages:
        if selected is not None and page.get('index') not in selected:
            continue
        preflight = page.get('preflight')
        frame = preflight.get('frame_margins_mm') if isinstance(preflight, dict) else None
        if not isinstance(frame, dict) or any(
            type(frame.get(side)) not in (int, float)
            or not math.isfinite(frame[side]) or not 0 < frame[side] <= 15
            for side in ('left', 'right', 'top', 'bottom')
        ):
            return None
        hints.append(frame)
    if len(hints) < 2 or (selected is not None and len(hints) != len(selected)):
        return None
    return hints[0] if all(hint == hints[0] for hint in hints) else None
