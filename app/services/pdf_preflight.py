"""Advisory facts about a PDF page for the manual PDF → PLT workbench."""
import math
from collections import defaultdict

from .pdf_to_plt import BEZIER_STEPS, MM_TO_PT, iter_native_clipped_drawings, physical_rotation_matrix


def page_preflight(page, drawings, fitz, output_limit, *, independent_tool=False):
    if independent_tool:
        from .pdf_path_boundaries import white_pen
    weights = {'c': BEZIER_STEPS, 'l': 1, 're': 4, 'qu': 4}
    total = 0
    estimable = True
    repeated = False
    seen = set()
    has_vector = False
    for drawing in drawings:
        if independent_tool and drawing.get('type') == 'clip':
            items = drawing.get('items', ())
            if len(items) != 1 or items[0][0] != 're':
                estimable = False
        if drawing.get('type') in ('group', 'clip'):
            continue
        has_vector = True
        if independent_tool and (
                white_pen(drawing) or drawing.get('dashes') not in (None, '', '[] 0') or
                drawing.get('fill') and (
                    min(drawing['fill']) >= 1 or len(drawing.get('items', ())) != 1
                    or drawing['items'][0][0] not in ('re', 'qu'))):
            # Intersections and dash phase change the number of visible
            # segments. Avoid a second geometry overlay during preview.
            estimable = False
        for item in drawing.get('items', ()):
            if estimable and independent_tool and item[0] == 'c':
                from .pdf_to_plt import adaptive_curve_points, OutputSegmentLimit
                try:
                    total += len(adaptive_curve_points(item, fitz)) - 1
                except OutputSegmentLimit:
                    estimable = False
            elif estimable:
                total += weights.get(item[0], 0)
            if not repeated and item[0] in weights:
                if item in seen:
                    repeated = True
                    seen.clear()
                elif len(seen) < 4096:
                    # This is only a positive hint, not an exhaustive uniqueness test.
                    seen.add(item)
    result = {'vector_segment_upper_bound': total if has_vector and estimable else None,
              'has_repeated_geometry': repeated, 'output_segment_limit': output_limit}
    if independent_tool and has_vector:
        from .pdf_mixed_visibility import intersects_page_images
        if intersects_page_images(page, page.rect, fitz, physical_rotation_matrix(page, fitz)):
            result.update(content_type='mixed', vector_segment_upper_bound=None)
    frame = page_frame_margins(page, drawings, fitz, independent_tool=independent_tool)
    if frame is not None:
        result['frame_margins_mm'] = frame
    return result


def _from_first_possible_edge(drawings, rect, rotation, band, fitz):
    """页框只能由横跨内页的单条边或矩形构成。其前的绘制不会遮住后画的框。"""
    minimum_width = rect.width - 2 * band
    minimum_height = rect.height - 2 * band
    started = False
    for drawing in drawings:
        if not started and drawing.get('type') not in ('clip', 'group'):
            ink = drawing.get('color')
            items = drawing.get('items', ())
            if (not ink or min(ink) >= 1 or not drawing.get('stroke_opacity', 1)
                    or len(items) > 4 or drawing.get('dashes') not in (None, '', '[] 0')):
                continue
            for item in items:
                if item[0] == 're':
                    bounds = fitz.Rect(item[1]).normalize() * rotation
                    if bounds.width >= minimum_width - .001 and bounds.height >= minimum_height - .001:
                        started = True
                        break
                elif item[0] == 'l':
                    a, b = (fitz.Point(p) * rotation for p in item[1:3])
                    if ((a.y == b.y and abs(a.x - b.x) >= minimum_width - .001
                         and 0 < min(a.y, rect.height - a.y) <= band)
                            or (a.x == b.x and abs(a.y - b.y) >= minimum_height - .001
                                and 0 < min(a.x, rect.width - a.x) <= band)):
                        started = True
                        break
            if not started:
                continue
        # 先前的剪裁窗口和透明组仍影响后续绘制，必须随原始层级保留。
        yield drawing


def page_frame_margins(page, drawings, fitz, *, independent_tool=False,
                       expected_margins_mm=None, tolerance_pt=0):
    """Find one complete visible stroked inner rectangle close to all four edges."""
    rect = page.rect
    sides = ('left', 'top', 'right', 'bottom')
    expected = (tuple(expected_margins_mm[side] * MM_TO_PT for side in sides)
                if expected_margins_mm is not None else None)
    band = max(expected) + tolerance_pt if expected is not None else 15 * MM_TO_PT
    horizontal = defaultdict(set)
    vertical = set()
    candidates = set()
    rotation = physical_rotation_matrix(page, fitz) if independent_tool else page.rotation_matrix
    if independent_tool:
        from .pdf_mixed_visibility import exact_native_regions
        visible_drawings = ((drawing, visible) for drawing, visible, contour in
                            exact_native_regions(
                                page, drawings, fitz, rect, rotation, advisory=True,
                                frame_candidates=lambda source: _from_first_possible_edge(
                                    source, rect, rotation, band, fitz),
                            )
                            if contour is None)
    else:
        visible_drawings = iter_native_clipped_drawings(page, drawings, fitz, rect)

    def candidate(left, top, right, bottom):
        margins = (left, top, rect.width - right, rect.height - bottom)
        if expected is not None and any(abs(actual - target) > tolerance_pt
                                        for actual, target in zip(margins, expected)):
            return
        if (left < rect.width / 2 < right and top < rect.height / 2 < bottom
                and all(0 < inset <= band for inset in margins)):
            candidates.add(margins)

    for drawing, visible in visible_drawings:
        if independent_tool and drawing.get('dashes') not in (None, '', '[] 0'):
            continue  # A dashed side does not prove a continuous page frame.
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
        return dict(zip(sides, (v / MM_TO_PT for v in candidates.pop())))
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
