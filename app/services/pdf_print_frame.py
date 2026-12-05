"""Recognize repeated page-registration marks on a tiled PDF."""

from collections import defaultdict
from statistics import median


def _ink(drawing):
    color = drawing.get("fill") or drawing.get("color")
    return tuple(round(float(value), 3) for value in color) if color and len(color) == 3 else None


def _axis_bar(drawing, width, height):
    x0, y0, x1, y1 = drawing["rect"]
    band = 15 * 72 / 25.4
    if y1 - y0 <= 1.5 and x0 <= width * 0.1 and x1 >= width * 0.9:
        position = (y0 + y1) / 2
        if 0 < position < height and min(position, height - position) <= band:
            return "h", position
    if x1 - x0 <= 1.5 and y0 <= height * 0.1 and y1 >= height * 0.9:
        position = (x0 + x1) / 2
        if 0 < position < width and min(position, width - position) <= band:
            return "v", position
    return None


def _filled_dashes(drawing):
    """Return a track only when every primitive is a regular separate rectangle."""
    x0, y0, x1, y1 = drawing["rect"]
    axis = 0 if x1 - x0 > y1 - y0 else 1
    rectangles, path = [], []
    for item in drawing.get("items", ()):
        if item[0] == "re" and not path:
            rectangles.append(item[1])
            continue
        if item[0] != "l":
            return None
        if not path:
            path = [item[1]]
        elif path[-1] != item[1]:
            return None
        path.append(item[2])
        if path[0] == path[-1]:
            xs, ys = zip(*path)
            rect = (min(xs), min(ys), max(xs), max(ys))
            # A clip boundary can produce a zero-length rectangle. It has no ink.
            if rect[0] == rect[2] or rect[1] == rect[3]:
                if len(path) != 3:
                    return None
            elif (
                len(path) != 5
                or len(set(path[:-1])) != 4
                or any(a[0] != b[0] and a[1] != b[1] for a, b in zip(path, path[1:]))
            ):
                return None
            else:
                rectangles.append(rect)
            path = []
    if path or len(rectangles) < 20:
        return None
    boxes = sorted((r[axis], r[axis + 2], r[1 - axis], r[3 - axis]) for r in rectangles)
    starts = [box[0] for box in boxes]
    lengths = [box[1] - box[0] for box in boxes]
    widths = [box[3] - box[2] for box in boxes]
    pitch = median(b - a for a, b in zip(starts, starts[1:]))
    length, width = median(lengths), median(widths)
    if not (length > 0 and width > 0 and pitch > length * 1.2):
        return None
    # A boundary-clipped leading block starts at the page edge, so its first
    # spacing is shorter. Its end must still precede the next normal block by
    # the same gap as the remaining track.
    differences = [b - a for a, b in zip(starts, starts[1:])]
    if lengths[0] < length - max(0.2, length * 0.1):
        if abs((starts[1] - boxes[0][1]) - (pitch - length)) > max(0.2, pitch * 0.06):
            return None
        differences = differences[1:]
    if any(abs(value - pitch) > max(0.2, pitch * 0.06) for value in differences):
        return None
    # Only the very first and last block may be clipped by the page boundary.
    if any(abs(value - length) > max(0.2, length * 0.1) for value in lengths[1:-1]):
        return None
    if any(abs(value - width) > max(0.2, width * 0.2) for value in widths):
        return None
    center = median((box[2] + box[3]) / 2 for box in boxes)
    if any(abs((box[2] + box[3]) / 2 - center) > 0.2 for box in boxes):
        return None
    return {"axis": axis, "boxes": boxes, "pitch": pitch, "length": length, "width": width}


def _dashed(drawing):
    if drawing.get("type") == "f":
        return _filled_dashes(drawing) is not None
    return drawing.get("type") == "s" and (drawing.get("dashes") or "") not in (
        "",
        "[] 0",
        "[] 0.0",
    )


def _solid_bar(drawing):
    items = drawing.get("items", ())
    if drawing.get("type") == "f":
        return len(items) == 1 and items[0][0] == "re"
    if drawing.get("type") != "s" or not 1 <= len(items) <= 2:
        return False
    if any(item[0] != "l" for item in items):
        return False
    if len(items) == 2 and (items[0][1], items[0][2]) != (items[1][2], items[1][1]):
        return False
    start, end = items[0][1:]
    return start[0] == end[0] or start[1] == end[1]


def _end_caps(drawings, sides, width, height):
    by_sequence = {
        drawing.get("seqno"): drawing for drawing in drawings if drawing.get("type") == "f"
    }
    caps = {}
    for axis_sides in sides:
        for side, (_, _, track) in enumerate(axis_sides):
            if track.get("type") != "f":
                continue
            info = _filled_dashes(track)
            if info is None:
                continue
            axis, boxes = info["axis"], info["boxes"]
            dimension = (width, height)[axis]
            for neighbor in (track["seqno"] - 1, track["seqno"] + 1):
                cap = by_sequence.get(neighbor)
                if not cap or _ink(cap) != _ink(track) or len(cap["items"]) != 1:
                    continue
                if cap["items"][0][0] != "re":
                    continue
                rect = cap["rect"]
                start, end = rect[axis], rect[axis + 2]
                cross_start, cross_end = rect[1 - axis], rect[3 - axis]
                if abs((cross_end - cross_start) - info["width"]) > 0.2:
                    continue
                if abs((cross_start + cross_end) / 2 - (boxes[0][2] + boxes[0][3]) / 2) > 0.2:
                    continue
                if start <= 0.15 and end > 0:
                    expected_end = boxes[0][0] - info["pitch"] + info["length"]
                    if abs(end - expected_end) <= 0.25:
                        caps[(axis, side, "start")] = neighbor
                if end >= dimension - 0.15 and start < dimension:
                    expected_start = boxes[-1][0] + info["pitch"]
                    if abs(start - expected_start) <= 0.25:
                        caps[(axis, side, "end")] = neighbor
    return caps


def _glyph_signature(drawing):
    x0, y0, x1, y1 = drawing["rect"]
    result = [(x1 - x0, y1 - y0)]
    for item in drawing["items"]:
        kind = item[0]
        if kind == "re":
            a, b, c, d = item[1]
            result.append((kind, a - x0, b - y0, c - x0, d - y0, item[2]))
        elif kind in ("l", "c"):
            result.append(
                (kind, *(coordinate for x, y in item[1:] for coordinate in (x - x0, y - y0)))
            )
        else:
            return None
    return result


def _same_glyph(first, second):
    return (
        first is not None
        and second is not None
        and len(first) == len(second)
        and all(
            len(a) == len(b)
            and all((x == y if isinstance(x, str) else abs(x - y) <= 0.3) for x, y in zip(a, b))
            for a, b in zip(first, second)
        )
    )


def _page_number_candidate(drawings, frame_seqnos, ink, width, height):
    """Find a three-glyph row-column label immediately after a registration frame."""
    by_sequence = {
        drawing.get("seqno"): drawing for drawing in drawings if drawing.get("type") in ("f", "s")
    }
    last = max(frame_seqnos)
    glyphs = [by_sequence.get(last + offset) for offset in (1, 2, 3)]
    if any(g is None or g.get("type") != "f" or _ink(g) != ink for g in glyphs):
        return None
    glyphs.sort(key=lambda g: g["rect"][0])
    first, dash, second = glyphs
    a, m, b = [g["rect"] for g in glyphs]
    widths = [rect[2] - rect[0] for rect in (a, m, b)]
    heights = [rect[3] - rect[1] for rect in (a, m, b)]
    if not (
        10 <= heights[0] <= height * 0.1
        and 10 <= heights[2] <= height * 0.1
        and heights[1] < min(heights[0], heights[2]) * 0.2
        and widths[1] >= heights[1] * 2
        and widths[1] > 1
        and a[2] < m[0] < m[2] < b[0]
        and abs(a[1] - b[1]) <= 2
        and abs(a[3] - b[3]) <= 2
        and a[1] < m[1] < m[3] < a[3]
        and a[0] > width * 0.25
        and b[2] < width * 0.75
        and a[1] > height * 0.65
        and a[3] < height * 0.95
    ):
        return None
    first_signature, second_signature = _glyph_signature(first), _glyph_signature(second)
    if first_signature is None or second_signature is None:
        return None
    return {
        "glyphs": (first_signature, second_signature),
        "dash": _glyph_signature(dash),
        "center_y": (m[1] + m[3]) / 2,
        "seqnos": {g["seqno"] for g in glyphs},
    }


def inspect_print_frame(page, drawings, cell):
    """Collect candidates only; the user's selected grid cell is zero based."""
    if page.rotation or len(cell) != 2:
        return None
    width, height = page.rect.width, page.rect.height
    grouped = defaultdict(list)
    for drawing in drawings:
        if drawing.get("type") not in ("f", "s") or _ink(drawing) is None:
            continue
        bar = _axis_bar(drawing, width, height)
        if bar:
            dashed = _dashed(drawing)
            if dashed or _solid_bar(drawing):
                grouped[(_ink(drawing), dashed)].append((bar[0], bar[1], drawing))

    def four_sides(bars):
        h = sorted((entry for entry in bars if entry[0] == "h"), key=lambda entry: entry[1])
        v = sorted((entry for entry in bars if entry[0] == "v"), key=lambda entry: entry[1])
        if len(h) != 2 or len(v) != 2:
            return None
        if not (h[0][1] < height / 2 < h[1][1] and v[0][1] < width / 2 < v[1][1]):
            return None
        return h, v

    complete = [(style, four_sides(bars)) for style, bars in grouped.items()]
    complete = [(style, sides) for style, sides in complete if sides is not None]
    candidates = []
    for style, sides in complete:
        if not all(_dashed(entry[2]) for axis in sides for entry in axis):
            continue
        for base_style, base in complete:
            if base_style == style or any(_dashed(entry[2]) for axis in base for entry in axis):
                continue
            if all(
                abs(sides[axis][side][1] - base[axis][side][1]) <= 1
                for axis in range(2)
                for side in range(2)
            ):
                candidates.append((style, sides, base_style, base))
    if len(candidates) != 1:
        return None
    style, sides, base_style, base = candidates[0]
    seqnos = {entry[2]["seqno"] for group in (sides, base) for axis in group for entry in axis}
    top, bottom = (entry[1] for entry in sides[0])
    left, right = (entry[1] for entry in sides[1])
    label = _page_number_candidate(drawings, seqnos, base_style[0], width, height)
    caps = _end_caps(drawings, sides, width, height)
    return {
        "index": page.number,
        "cell": tuple(cell),
        "page_size": (width, height),
        "frame_size": (right - left, bottom - top),
        "styles": (style, base_style),
        "seqnos": seqnos,
        "first_seqno": min(seqnos),
        "frame": (left, top, right, bottom),
        "label": label,
        "caps": caps,
    }


def confirmed_print_furniture(candidates):
    """Require four matching selected cells with horizontal and vertical adjacency."""
    records = [candidate for candidate in candidates if candidate is not None]
    if len(records) < 4 or len({item["cell"] for item in records}) != len(records):
        return {}
    first = records[0]
    compatible = [
        item
        for item in records
        if item["styles"] == first["styles"]
        and all(
            abs(a - b) <= 1
            for key in ("page_size", "frame_size")
            for a, b in zip(item[key], first[key])
        )
    ]
    if len(compatible) < 4:
        return {}
    cells = {item["cell"] for item in compatible}
    if not any((row, col + 1) in cells for row, col in cells):
        return {}
    if not any((row + 1, col) in cells for row, col in cells):
        return {}
    result = {item["index"]: {seqno: "frame" for seqno in item["seqnos"]} for item in compatible}
    cap_frequency = defaultdict(int)
    for item in compatible:
        for key in item["caps"]:
            cap_frequency[key] += 1
    for item in compatible:
        result[item["index"]].update(
            {seqno: "frame" for key, seqno in item["caps"].items() if cap_frequency[key] >= 4}
        )
    labels = [item for item in compatible if item["label"] is not None]
    if len(labels) != len(compatible):
        return result
    if (
        len({item["cell"][0] for item in labels}) < 2
        or len({item["cell"][1] for item in labels}) < 2
    ):
        return result
    expected = {}
    counts = defaultdict(int)
    initial = labels[0]["label"]
    for item in labels:
        label = item["label"]
        if abs(label["center_y"] - initial["center_y"]) > 2 or not _same_glyph(
            label["dash"], initial["dash"]
        ):
            return result
        for value, glyph in zip((item["cell"][0] + 1, item["cell"][1] + 1), label["glyphs"]):
            if value in expected and not _same_glyph(expected[value], glyph):
                return result
            expected[value] = glyph
            counts[value] += 1
    if any(count < 2 for count in counts.values()):
        return result
    for value, glyph in expected.items():
        if any(
            other != value and _same_glyph(glyph, other_glyph)
            for other, other_glyph in expected.items()
        ):
            return result
    for item in labels:
        result[item["index"]].update({seqno: "page_number" for seqno in item["label"]["seqnos"]})
    return result
