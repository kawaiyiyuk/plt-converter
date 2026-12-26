"""Reusable evidence for numbered and registered PDF sheets."""

from bisect import bisect_left, bisect_right
import re

from . import pdf_layout_optimizer as engine


_MAX_PITCH_TOLERANCE_PT = 0.35
_FRAME_ENDPOINT_PRECISION_PT = 0.01
_MIN_FRAME_ENDPOINT_SLOPE = 0.1


def seams_prove_tile_pitch(document, layout, fitz):
    """Confirm the crop pitch separately from the order of the matched sheets."""
    rows, columns = layout['rows'], layout['columns']
    # Limit how much consecutive near-threshold seams can shift distant tiles.
    step_tolerance = min(_MAX_PITCH_TOLERANCE_PT, 0.6 * engine.MM_TO_PT / max(1, rows + columns - 2))
    slots = layout['page_slots']
    per_page = layout.get('page_crop_margins_mm', {})
    edges = {
        index: _seam_anchors(
            document[index], per_page.get(str(index), layout['crop_margins_mm']), fitz, step_tolerance,
        )
        for index in slots if index is not None
    }
    proven = {'right': 0, 'bottom': 0}
    for slot, neighbor, outgoing, incoming in engine._layout_adjacencies(rows, columns, layout['order']):
        first, second = slots[slot], slots[neighbor]
        if first is None or second is None:
            continue
        left, right = edges[first][outgoing], edges[second][incoming]
        agreement = _pitch_anchor_agreement(left, right, step_tolerance)
        if agreement is None:
            return False
        if agreement:
            proven[outgoing] += 1
    return (
        sum(proven.values()) >= layout['matched_seams'] > 0
        and (columns == 1 or proven['right'] > 0)
        and (rows == 1 or proven['bottom'] > 0)
    )


def _pitch_anchor_agreement(first, second, step_tolerance):
    if not first or not second:
        return False
    positions = [position for position, *_ in second]
    supported = False
    for position, frame_end, crosses_cut, points in first:
        start = bisect_left(positions, position - step_tolerance)
        stop = bisect_right(positions, position + step_tolerance)
        for _, other_frame_end, other_crosses_cut, other_points in second[start:stop]:
            if frame_end and other_frame_end:
                agreement = _frame_end_agreement(points, other_points, step_tolerance)
                if agreement is None:
                    return None
                supported |= agreement
            if not crosses_cut or not other_crosses_cut or len(points) != len(other_points):
                continue
            # Compare complete authored lines and curves beyond the page
            # clip. When matching raw copies disagree on the step, nearby
            # endpoint marks cannot prove that the tile has no overlap.
            offset = points[0][0] - other_points[0][0]
            if not all(abs(x - u - offset) <= step_tolerance and abs(y - v) <= step_tolerance
                       for (x, y), (u, v) in zip(points, other_points)):
                continue
            if all(abs(x - u) <= step_tolerance for (x, _), (u, _) in zip(points, other_points)):
                supported = True
            else:
                return None
    return supported


def _frame_end_agreement(points, other_points, step_tolerance):
    """Measure normal displacement from two oblique ends at the frame."""
    if len(points) != 2 or len(other_points) != 2:
        return False
    (x0, y0), (x1, y1) = points
    (u0, v0), (u1, v1) = other_points
    first_run, second_run = x1 - x0, u1 - u0
    first_rise, second_rise = y1 - y0, v1 - v0
    if (first_rise * second_rise <= 0
            or min(first_run, second_run, abs(first_rise), abs(second_rise)) <= step_tolerance):
        return False
    first_slope = first_rise / first_run
    second_slope = second_rise / second_run
    slope = min(abs(first_slope), abs(second_slope))
    # An almost perpendicular line can meet its neighbor for many distinct
    # overlaps within the coordinate precision of the source PDF.
    if slope < max(_MIN_FRAME_ENDPOINT_SLOPE, _FRAME_ENDPOINT_PRECISION_PT / step_tolerance):
        return False
    if abs(first_slope - second_slope) * max(first_run, second_run) > step_tolerance:
        return False
    tangential_gap = abs((y0 - first_slope * x0) - (v0 - second_slope * u0))
    if tangential_gap <= step_tolerance * min(1, slope):
        return True
    return None


def _seam_anchors(page, margins, fitz, step_tolerance):
    from .pdf_preflight import page_frame_margins
    from .pdf_to_plt import physical_rotation_matrix

    width, height = page.rect.width, page.rect.height
    left, top = margins['left'] * engine.MM_TO_PT, margins['top'] * engine.MM_TO_PT
    right = width - margins['right'] * engine.MM_TO_PT
    bottom = height - margins['bottom'] * engine.MM_TO_PT
    sides = (
        ('left', 0, left, top, bottom, 1),
        ('right', 0, right, top, bottom, -1),
        ('top', 1, top, left, right, 1),
        ('bottom', 1, bottom, left, right, -1),
    )
    anchors = {side: set() for side in engine.EDGE_NAMES}
    matrix = physical_rotation_matrix(page, fitz)
    drawings = engine.native_clip_drawings(page, page.get_cdrawings)
    endpoint_tolerance = step_tolerance / 2
    # Exporters can trim an overlapping pattern at the paper edge. Ending
    # on that edge is indistinguishable from a genuine zero-overlap tile.
    measured_frame = (
        min(margins.values()) * engine.MM_TO_PT > step_tolerance
        and page_frame_margins(page, drawings, fitz, independent_tool=True,
                               expected_margins_mm=margins, tolerance_pt=endpoint_tolerance) is not None
    )
    for drawing, clip, contour in engine.seam_drawings(page, drawings, fitz, True):
        color = drawing.get('color')
        if not color or drawing.get('dashes') not in (None, '', '[] 0'):
            continue
        bounds = drawing.get('rect')
        if bounds and not engine._bounds_cross_boundary_band(fitz.Rect(bounds) * matrix, page.rect, margins):
            continue
        for item in drawing.get('items', ()):
            if item[0] not in ('l', 'c'):
                continue
            raw = [tuple(fitz.Point(point) * matrix) for point in item[1:]]
            if engine._is_red_crop_guide_segment(raw[0], raw[-1], color, width, height):
                continue
            possible = [entry for entry in sides if
                        min(point[entry[1]] for point in raw) - step_tolerance <= entry[2]
                        <= max(point[entry[1]] for point in raw) + step_tolerance]
            if not possible:
                continue
            path = [point * matrix for point in engine.seam_points(item, fitz, True)]
            visible = [list(map(tuple, part)) for part in
                       engine.visible_seam_paths(path, page.rect, fitz, clip, contour)]
            for side, axis, boundary, start, stop, inward in possible:
                across = 1 - axis
                relative = [(point[axis] - boundary, point[across] - start) for point in raw]
                if all(abs(x) <= engine.BOUNDARY_EPS_PT for x, _ in relative):
                    continue
                frame_end = (
                    measured_frame
                    and any(abs(relative[end][0]) <= endpoint_tolerance for end in (0, -1))
                    and all(x * inward >= -endpoint_tolerance for x, _ in relative)
                )
                path_axis = [point[axis] - boundary for point in path]
                crosses_cut = min(path_axis) < -endpoint_tolerance and max(path_axis) > endpoint_tolerance
                # A reversed control-point sequence defines the same path.
                coordinates = tuple(min(relative, relative[::-1]))
                for part in visible:
                    for a, b in zip(part, part[1:]):
                        cross = engine._crossing_coordinate(a, b, axis, boundary)
                        if cross is None and frame_end:
                            cross = next((point[across] for point in (a, b)
                                          if abs(point[axis] - boundary) <= endpoint_tolerance), None)
                        if cross is not None and start + step_tolerance < cross < stop - step_tolerance:
                            anchors[side].add((cross - start, frame_end, crosses_cut, coordinates))
    return {side: sorted(values) for side, values in anchors.items()}


def _consecutive_pages(document, indexes):
    """Require one matching n/N label on each of all consecutively selected pages."""
    total = len(indexes)
    if total < 4 or indexes != list(range(indexes[0], indexes[0] + total)):
        return False
    for number, index in enumerate(indexes, 1):
        labels = re.findall(r"(?<!\d)(\d{1,3})\s*/\s*(\d{1,3})(?!\d)", document[index].get_text())
        if labels != [(str(number), str(total))]:
            return False
    return True


_PIECE_LABEL = re.compile(
    r"裁片|前片|后片|後片|袖片|领片|領片|袖口|袖笼|袖窿|袖山|袋片|腰头|门襟|"
    r"布纹|布紋|经向|对折|缝份|剪口|裁剪线|"
    r"sleeve|bodice|collar|cuff|pocket|waistband|grainline|cutonfold|seamallowance|"
    r"front|back|cut\d|patternpiece",
    re.I,
)


def _illustration_evidence(page, box, fitz, *, require_tones=False):
    """Return (substantial foreground, substantial colour) on a bounded sample."""
    if box.is_empty or not page.rect.contains(box):
        return False, False
    scale = min(1, 192 / max(box.width, box.height))
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=box, colorspace=fitz.csRGB)
    if not pix.width or not pix.height:
        return False, False
    samples = pix.samples
    channels = [samples[i::3] for i in range(3)]
    count = pix.width * pix.height
    # Contrast against the typical paper colour, including tinted or grey
    # scans. A dark background by itself is not evidence of an illustration.
    red, green, blue = (sorted(channel)[count // 2] for channel in channels)
    foreground = colourful = 0
    tones = [0] * 4
    for r, g, b in zip(*channels):
        tones[(r + g + b) // (3 * 64)] += 1
        if max(abs(r - red), abs(g - green), abs(b - blue)) >= 32:
            foreground += 1
            if max(r, g, b) - min(r, g, b) >= 16:
                colourful += 1
    # A title can accompany a single monochrome illustration. A two-tone
    # scan, even with heavy ink and antialiased edges, is too ambiguous.
    if require_tones and sum(n >= .04 * count for n in tones) < 3:
        return False, False
    return foreground >= count * .10, colourful >= count * .10


def _conversion_cover_evidence(page, images, lines, disclaimer, titles, fitz):
    if not lines or not images or page.rotation or _PIECE_LABEL.search(" ".join(lines)):
        return False
    explicit = lines[0] in (*titles, "cover", "coverpage")
    boxes = sorted((fitz.Rect(image["bbox"]) for image in images), key=lambda box: box.y0)
    if not explicit:
        # A separate catalogue title, size line and rights notice are needed
        # together. A rights notice alone is common on scanned pattern sheets.
        if not (disclaimer and len(lines) >= 3 and len(boxes) >= 3
                and re.fullmatch(r"[（(]\d{2,3}cm[-–—~～]\d{2,3}cm[）)]", lines[1])):
            return False
    if any(a.y1 > b.y0 for a, b in zip(boxes, boxes[1:])):
        return False
    has_colour = False
    for box in boxes:
        substantial, colourful = _illustration_evidence(page, box, fitz, require_tones=explicit)
        if not substantial:
            return False
        has_colour |= colourful
    return explicit or has_colour


def _looks_like_numbered_cover(document, fitz, *, strict_title=False):
    """Require evidence on the cover and on the following sheets."""
    if len(document) < 5:
        return False
    page = document[0]
    if page.get_cdrawings():
        return False
    images = page.get_image_info()
    plain_text = page.get_text()
    text = re.sub(r"\s+", "", plain_text)
    titles = ("封面", "效果图", "尺码表", "款式图")
    personal_disclaimer = "纸样" in text and "个人使用" in text and ("商用" in text or "传播" in text)
    if strict_title:
        lines = [re.sub(r"\s+", "", line).strip(":：").casefold()
                 for line in plain_text.splitlines() if line.strip()]
        if any(re.fullmatch(rf"\d{{1,3}}/(?:{len(document)}|{len(document) - 1})", line) for line in lines):
            return False
        if not _conversion_cover_evidence(page, images, lines, personal_disclaimer, titles, fitz):
            return False
    else:
        # Projection has its own page selection and recovery workflow.
        explicit_cover = any(word in text for word in titles)
        if not ((explicit_cover and images) or (personal_disclaimer and len(images) >= 2)):
            return False
    return _sequential_frame_for_document(document, list(range(1, len(document))), fitz, exact_clips=strict_title) is not None


def _frame_seam_segments(page, drawings, margins, fitz, *, exact_clips=False):
    """Extract original stroked segments crossing the proven page frame only."""
    rotation = page.rotation_matrix
    width, height = page.rect.width, page.rect.height
    edges = (
        (0, margins["left"] * engine.MM_TO_PT),
        (0, width - margins["right"] * engine.MM_TO_PT),
        (1, margins["top"] * engine.MM_TO_PT),
        (1, height - margins["bottom"] * engine.MM_TO_PT),
    )
    seen = set()
    segments = []
    for drawing, crop, contour in engine.seam_drawings(page, drawings, fitz, exact_clips):
        color = drawing.get("color")
        if (
            color is None
            or drawing.get("stroke_opacity", 1) <= 0
            or all(channel >= 1 for channel in color)
        ):
            continue
        red = engine._is_red_stroke(color)
        for item in drawing.get("items", ()):
            key = (item, tuple(crop), red, contour)
            if key in seen:
                continue
            if len(seen) >= 16384:
                seen.clear()
            seen.add(key)
            kind = item[0]
            if kind not in ("l", "c", "re", "qu"):
                continue
            if kind == "re":
                box = fitz.Rect(item[1]).normalize() * rotation
            elif kind == "qu":
                quad = fitz.Quad(item[1])
                box = quad.rect * rotation
            else:
                raw = [fitz.Point(p) * rotation for p in item[1:]]
                box = fitz.Rect(
                    min(p.x for p in raw),
                    min(p.y for p in raw),
                    max(p.x for p in raw),
                    max(p.y for p in raw),
                )
            # Bézier control bounds enclose the entire curve. The small margin
            # accounts for the analyzer's existing boundary tolerances.
            if not any(
                (box.x0 if axis == 0 else box.y0) - 1 <= value <= (box.x1 if axis == 0 else box.y1) + 1
                for axis, value in edges
            ):
                continue
            points = [p * rotation for p in engine.seam_points(item, fitz, exact_clips)]
            for a, b in zip(points, points[1:]):
                if red and engine._is_red_crop_guide_segment(
                    (a.x, a.y), (b.x, b.y), color, width, height
                ):
                    continue
                for visible in engine.visible_seam_paths([a, b], page.rect, fitz, crop, contour):
                    for first, second in zip(visible, visible[1:]):
                        segments.append(((first.x, first.y), (second.x, second.y)))
    return segments


def sequential_frame_suggestion(source, indexes):
    """Fast path for complete numbered sheets sharing one visible frame."""
    fitz = engine.load_fitz()
    with fitz.open(stream=source, filetype="pdf") as document:
        return _sequential_frame_for_document(document, indexes, fitz)


def _sequential_frame_for_document(document, indexes, fitz, *, exact_clips=False):
    from . import pdf_preflight as preflight

    indexes = engine.normalize_pdf_page_indexes(indexes, len(document))
    if not _consecutive_pages(document, indexes):
        return None
    pages, margins = [], None
    sizes = [
        (float(document[index].rect.width), float(document[index].rect.height)) for index in indexes
    ]
    if not engine._uniform_page_sizes(sizes):
        return None
    width, height = sizes[0]
    for index in indexes:
        page = document[index]
        drawings = engine.native_clip_drawings(page, page.get_cdrawings)
        frame = preflight.page_frame_margins(page, drawings, fitz, independent_tool=exact_clips)
        if frame is None or (margins is not None and frame != margins):
            return None
        margins = frame
        pages.append(_frame_seam_segments(page, drawings, margins, fitz, exact_clips=exact_clips))
    pages = engine.without_frame_sides(pages, width, height, margins)
    signatures = engine.build_edge_signatures(pages, width, height, margins)
    best = engine.choose_best_layout(
        signatures, len(indexes), engine.effective_pdf_layout_max_blank_cells()
    )
    if best["confidence"] != "high":
        return None
    best.update(
        page_slots=[indexes[i] if i is not None else None for i in best["page_slots"]],
        crop_margins_mm=margins,
        preserve_outer_edges=exact_clips,
        output_rotation=0,
        rotation_basis="source_pages",
        source="numbered_vector_seams",
    )
    return best


def detect_verified_cover(document, fitz, *, strict_title=False):
    from .pdf_registered_layout import registered_suggestion

    return registered_suggestion(
        document, list(range(len(document))), fitz
    ) is not None or _looks_like_numbered_cover(document, fitz, strict_title=strict_title)


def verified_stitch_suggestion(document, indexes, fitz, *, exact_clips=False):
    """Return an independently verified geometry, respecting the selected pages."""
    from .pdf_registered_layout import registered_suggestion
    from .pdf_simple_layout import simple_numbered_suggestion

    registered = registered_suggestion(document, list(range(len(document))), fitz)
    if registered is not None:
        if sorted(registered["included_page_indexes"]) != indexes:
            # Cover exclusion is offered separately during inspection. Never
            # silently remove a page that the user chose to include.
            return engine._insufficient_suggestion("参与页含校准说明，请在页面调整中确认正文页")
        return registered_conversion_layout(document, registered)
    sequential = _sequential_frame_for_document(document, indexes, fitz, exact_clips=exact_clips)
    return sequential if sequential is not None else simple_numbered_suggestion(document, indexes, fitz, exact_clips=exact_clips)


def registered_conversion_layout(document, registered):
    """Translate the proven PDF source rectangles to the converter crop contract."""
    crops = {}
    for rect in registered["source_rects_mm"]:
        idx = rect["page_index"]
        page = document[idx].rect
        left, top = rect["x_mm"], rect["y_mm"]
        crops[str(idx)] = {
            "left": left,
            "top": top,
            "right": max(0, page.width / engine.MM_TO_PT - left - rect["width_mm"]),
            "bottom": max(0, page.height / engine.MM_TO_PT - top - rect["height_mm"]),
        }
    return {**registered, "page_crop_margins_mm": crops, "fit_cropped_cells": True}
