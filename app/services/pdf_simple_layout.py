"""Fast numbered-frame layout inference for optional simplified conversion."""
import itertools
import math
from statistics import median

from .pdf_print_frame import _same_glyph, confirmed_print_furniture, inspect_print_frame
from .pdf_to_plt import native_clip_drawings


def choose_numbered_layout(classes, signatures):
    """Use cross-seam line evidence to order rows and columns of a full grid."""
    from .pdf_layout_optimizer import _evaluate_layout, _rank_result

    rows = set(pair[0] for pair in classes)
    columns = set(pair[1] for pair in classes)
    if (not 2 <= len(rows) <= len(columns) <= 24 or not rows.issubset(columns)
            or len(classes) != len(rows) * len(columns) or len(set(classes)) != len(classes)):
        return None
    # This is a fast path. Larger permutation spaces keep the ordinary search.
    if math.factorial(len(rows)) * math.factorial(len(columns) - len(rows)) > 10000:
        return None
    page_by_class = {pair: index for index, pair in enumerate(classes)}
    candidates = []
    score_cache = {}
    for row_order in itertools.permutations(sorted(rows)):
        for remaining in itertools.permutations(sorted(columns - rows)):
            col_order = row_order + remaining
            slots = [page_by_class[(row, col)] for row in row_order for col in col_order]
            candidates.append(_evaluate_layout(len(rows), len(columns), 'row', slots, signatures, score_cache))
    candidates.sort(key=_rank_result, reverse=True)
    best = candidates[0]
    evidence = best['seam_evidence']
    minimum = max(6, min(20, len(classes) // 2))
    if (evidence < minimum or best['confidence_score'] < .92
            or best['matched_seams'] / evidence < .9 or best['perfect_seams'] / evidence < .7):
        return None
    for other in candidates[1:]:
        if (other['seam_evidence'] >= evidence * .9
                and other['confidence_score'] >= best['confidence_score'] - .02
                and other['matched_seams'] >= best['matched_seams'] * .98):
            return None
    return best


def _glyph_classes(frames):
    glyphs, classes = [], []
    for frame in frames:
        if frame is None or frame['label'] is None:
            return None
        pair = []
        for glyph in frame['label']['glyphs']:
            matches = [i for i, known in enumerate(glyphs) if _same_glyph(glyph, known)]
            if len(matches) > 1:
                return None
            if not matches:
                glyphs.append(glyph)
                matches = [len(glyphs) - 1]
            pair.append(matches[0])
        classes.append(tuple(pair))
    return classes


def _bounds(item):
    if item[0] == 're':
        return item[1]
    if item[0] not in ('l', 'c'):
        return None
    points = item[1:]
    return (min(p[0] for p in points), min(p[1] for p in points),
            max(p[0] for p in points), max(p[1] for p in points))


def _touches_boundary(bounds, frame):
    x, y, right, bottom = bounds
    left, top, frame_right, frame_bottom = frame
    return x <= left <= right or x <= frame_right <= right or y <= top <= bottom or y <= frame_bottom <= bottom


def _frame_segments(page, frame, fitz, *, exact_clips=False):
    """Take large dark drawing objects after the printed frame, near its sides."""
    rect = page.rect
    left, top, right, bottom = frame['frame']
    result = {}
    drawings = native_clip_drawings(page, getattr(page, 'get_cdrawings', page.get_drawings))
    excluded = frame['seqnos'] | frame['label']['seqnos'] | set(frame['caps'].values())
    from .pdf_layout_optimizer import seam_drawings, visible_seam_paths, seam_points
    for drawing, visible, contour in seam_drawings(page, drawings, fitz, exact_clips):
        if drawing.get('seqno') in excluded or drawing.get('seqno', -1) < frame['first_seqno']:
            continue
        if (drawing.get('layer') or '').strip().casefold() in {'水印', 'watermark', 'watermarks'}:
            continue
        ink = drawing.get('color') or drawing.get('fill')
        if not ink or max(ink) > .5:
            continue
        bounds = drawing.get('rect')
        if bounds is None or max(bounds[2] - bounds[0], bounds[3] - bounds[1]) < 72:
            continue
        if not _touches_boundary(bounds, frame['frame']):
            continue
        for item in drawing.get('items', ()):
            bounds = _bounds(item)
            if bounds is None or not _touches_boundary(bounds, frame['frame']):
                continue
            for points in visible_seam_paths(seam_points(item, fitz, exact_clips), rect, fitz, visible, contour):
                for a, b in itertools.pairwise(points):
                    result[((a.x - left, a.y - top), (b.x - left, b.y - top))] = None
    return list(result)


def simple_numbered_suggestion(document, selected_indexes, fitz, *, exact_clips=False):
    """Return a high-confidence numbered template, or defer to existing analysis."""
    from .pdf_layout_optimizer import MM_TO_PT, build_edge_signatures

    if len(selected_indexes) < 6:
        return None
    frames = [inspect_print_frame(document[index], document[index].get_cdrawings(), (0, 0))
              for index in selected_indexes]
    classes = _glyph_classes(frames)
    if classes is None:
        return None
    first = frames[0]
    if any(frame['page_size'] != first['page_size'] or frame['styles'] != first['styles']
           or any(abs(a - b) > .15 for a, b in zip(frame['frame_size'], first['frame_size']))
           for frame in frames):
        return None
    width = max(frame['frame_size'][0] for frame in frames)
    height = max(frame['frame_size'][1] for frame in frames)
    segments = [_frame_segments(document[frame['index']], frame, fitz, exact_clips=exact_clips) for frame in frames]
    signatures = build_edge_signatures(segments, width, height, 0)
    layout = choose_numbered_layout(classes, signatures)
    if layout is None:
        return None
    for position, local_index in enumerate(layout['page_slots']):
        frames[local_index]['cell'] = divmod(position, layout['columns'])
    furniture = confirmed_print_furniture(frames)
    if len(furniture) != len(frames) or any(
        not frame['label']['seqnos'].issubset({seq for seq, kind in furniture[frame['index']].items()
                                               if kind == 'page_number'})
        for frame in frames
    ):
        return None
    page_crops = {}
    for frame in frames:
        page_width, page_height = frame['page_size']
        left, top, right, bottom = frame['frame']
        page_crops[str(frame['index'])] = {
            'left': left / MM_TO_PT, 'top': top / MM_TO_PT,
            'right': (page_width - right) / MM_TO_PT, 'bottom': (page_height - bottom) / MM_TO_PT,
        }
    common = {side: median(crop[side] for crop in page_crops.values()) for side in ('left', 'top', 'right', 'bottom')}
    layout.update({
        'page_slots': [selected_indexes[index] for index in layout['page_slots']],
        'crop_margins_mm': common, 'page_crop_margins_mm': page_crops,
        'preserve_outer_edges': True, 'output_rotation': 0, 'rotation_basis': 'source_pages',
        'source': 'numbered_pattern_seams', 'confidence': 'high',
        'layout_ambiguous': False, 'blank_seam_conflict': False, 'blank_seam_conflict_count': 0,
    })
    return layout
