"""Validate an explicitly numbered overlapping-sheet pattern."""

import re

MM_PER_PT = 25.4 / 72
LABEL = re.compile(r"\btile\s+C(\d{1,2})\s*/\s*R(\d{1,2})\s*-\s*PRINT\s+100%", re.I)
OVERLAP = re.compile(r"\boverlap\s+(\d+(?:\.\d+)?)\s*mm\b", re.I)
FINGERPRINT = re.compile(r"\b([a-f0-9]{16,64})\s*-\s*overlap\b", re.I)
MAP = re.compile(r"\b(\d{1,3})\s+C(\d{1,2})\s*/\s*R(\d{1,2})\b", re.I)


def registered_suggestion(document, indexes, fitz):
    """Return a proven whole-sheet translation, or None when evidence is incomplete."""
    if len(document) < 5 or indexes not in (list(range(len(document))), list(range(1, len(document)))):
        return None
    cover = document[0]
    if cover.rotation or cover.get_image_info() or next(iter(cover.annots() or ()), None):
        return None
    drawings = cover.get_cdrawings()
    if len(drawings) != 1 or len(drawings[0]["items"]) != 1 or drawings[0]["items"][0][0] != "re":
        return None
    square = fitz.Rect(drawings[0]["items"][0][1]).normalize()
    if abs(square.width * MM_PER_PT - 100) > 0.05 or abs(square.height * MM_PER_PT - 100) > 0.05:
        return None
    text = cover.get_text()
    page_range = re.search(r"PATTERN\s+PAGES\s+(\d+)\s*[-–]\s*(\d+)", text, re.I)
    overlap = re.search(r"(\d+(?:\.\d+)?)\s*mm\s+overlap", text, re.I)
    if (page_range is None or overlap is None
            or tuple(map(int, page_range.groups())) != (2, len(document))
            or not re.search(r"ASSEMBLY\s+MAP", text, re.I)
            or not re.search(r"100\s*mm\s*x\s*100\s*mm", text, re.I)):
        return None
    for block in cover.get_text("dict")["blocks"]:
        for line in block.get("lines", ()):
            if fitz.Rect(line["bbox"]).intersects(square):
                return None
    mapped_entries = MAP.findall(text)
    mapped = {int(number) - 1: (int(column), int(row)) for number, column, row in mapped_entries}
    if len(mapped_entries) != len(document) - 1 or set(mapped) != set(range(1, len(document))):
        return None
    overlap_pt = float(overlap.group(1)) / MM_PER_PT
    entries, box, fingerprint = {}, None, None
    reference = reference_styles = None
    for i in range(1, len(document)):
        page = document[i]
        content = page.get_text()
        label, margin, key = (
            LABEL.findall(content),
            OVERLAP.findall(content),
            FINGERPRINT.findall(content),
        )
        drawings = page.get_cdrawings(extended=True)
        clips = [drawing for drawing in drawings if drawing["type"] == "clip"]
        if (
            page.rotation
            or list(page.annots() or [])
            or page.get_image_info()
            or len(label) != 1
            or len(margin) != 1
            or len(key) != 1
            or len(clips) != 1
            or len(clips[0]["items"]) != 1
            or clips[0]["items"][0][0] != "re"
            or abs(float(margin[0]) / MM_PER_PT - overlap_pt) > 0.01
        ):
            return None
        position = tuple(map(int, label[0]))
        if position != mapped[i] or position in entries:
            return None
        if fingerprint is not None and fingerprint != key[0].lower():
            return None
        fingerprint = key[0].lower()
        rect = fitz.Rect(clips[0]["items"][0][1]).normalize()
        if not page.rect.contains(rect):
            return None
        if box is None:
            box = rect
        elif any(abs(a - b) > 0.1 for a, b in zip(rect, box)):
            return None
        # The complete, clipped master drawing must be an identical translated
        # copy on every tile. Compare geometry in master coordinates.
        row, col = position[1], position[0]
        step_x, step_y = box.width - overlap_pt, box.height - overlap_pt
        if (
            step_x <= 0
            or step_y <= 0
            or overlap_pt <= 0
            or overlap_pt >= min(rect.width, rect.height) / 2
        ):
            return None
        sequence, styles = [], []
        for drawing in drawings:
            if drawing["type"] == "clip":
                continue
            if drawing.get("level", 0) <= clips[0].get("level", 0):
                continue
            styles.append(
                tuple(
                    drawing.get(field)
                    for field in (
                        "type",
                        "color",
                        "fill",
                        "stroke_opacity",
                        "fill_opacity",
                        "dashes",
                        "width",
                        "closePath",
                        "even_odd",
                        "layer",
                    )
                )
            )
            for item in drawing.get("items", ()):
                if item[0] == "re":
                    x0, y0, x1, y1 = item[1]
                    points = ((x0, y0), (x1, y1))
                elif item[0] in ("l", "c"):
                    points = item[1:]
                else:
                    return None
                sequence.append(
                    (
                        item[0],
                        *(
                            value + delta
                            for point in points
                            for value, delta in zip(point, ((col - 1) * step_x, (row - 1) * step_y))
                        ),
                    )
                )
        if (
            not sequence
            or reference is not None
            and (
                styles != reference_styles
                or len(sequence) != len(reference)
                or any(
                    a[0] != b[0]
                    or len(a) != len(b)
                    or any(abs(x - y) > 0.1 for x, y in zip(a[1:], b[1:]))
                    for a, b in zip(sequence, reference)
                )
            )
        ):
            return None
        reference, reference_styles = sequence, styles
        lines = [
            item
            for draw in drawings
            if draw["type"] == "s"
            and draw.get("level", 0) <= clips[0].get("level", 0)
            and draw.get("color")
            and min(draw["color"]) < 1
            and draw.get("stroke_opacity", 1) > 0
            for item in draw["items"]
            if item[0] == "l"
        ]
        for x in (rect.x0, rect.x0 + step_x):
            for y in (rect.y0, rect.y0 + step_y):
                h = any(
                    abs(a[1] - y) < 0.35
                    and abs(b[1] - y) < 0.35
                    and min(a[0], b[0]) < x - 1 < max(a[0], b[0])
                    and abs(a[0] - b[0]) < 20
                    for _, a, b in lines
                )
                v = any(
                    abs(a[0] - x) < 0.35
                    and abs(b[0] - x) < 0.35
                    and min(a[1], b[1]) < y - 1 < max(a[1], b[1])
                    and abs(a[1] - b[1]) < 20
                    for _, a, b in lines
                )
                if not h or not v:
                    return None
        entries[position] = i
    columns = max(c for c, r in entries)
    rows = max(r for c, r in entries)
    if rows > 24 or columns > 24 or len(entries) != rows * columns:
        return None
    slots = [entries.get((c, r)) for r in range(1, rows + 1) for c in range(1, columns + 1)]
    if None in slots:
        return None
    rectangles = [
        {
            "page_index": entries[(c, r)],
            "x_mm": box.x0 * MM_PER_PT,
            "y_mm": box.y0 * MM_PER_PT,
            "width_mm": (step_x + (overlap_pt if c == columns else 0)) * MM_PER_PT,
            "height_mm": (step_y + (overlap_pt if r == rows else 0)) * MM_PER_PT,
        }
        for r in range(1, rows + 1)
        for c in range(1, columns + 1)
    ]
    return {
        "rows": rows,
        "columns": columns,
        "order": "row",
        "page_slots": slots,
        "included_page_indexes": slots,
        "excluded_pages": [{"index": 0, "reason": "calibration", "label": "校准说明"}],
        "source_rects_mm": rectangles,
        "crop_margins_mm": dict.fromkeys(("left", "right", "top", "bottom"), 0),
        "confidence": "high",
        "confidence_score": 1.0,
        "source": "registered_vector_master",
        "output_rotation": 0,
        "preserve_outer_edges": False,
    }
