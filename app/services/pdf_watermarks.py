"""Positive evidence for repeated vector print watermarks in a chosen layout.

Named watermark layers are explicit. For untagged, outlined print, learn the
whole repeating imprint from the document only when it contains a recognized
publisher mark. A colour or a commonly repeated sewing instruction is never
enough. Unknown imprints remain in the drawing.
"""

from collections import defaultdict
from dataclasses import dataclass
from math import ceil

# Normalized contour masks for the public platform name 小红书 in outlined
# print. These recognize the platform word, not a specific account or file.
PLATFORM_GLYPHS = (
    (
        0x1E21E21820C2062073C37E1FFDC1EE006007,
        0x180180FC1FC7DFDAF0CF0EF06F0380600C0,
        0x801800C606EF38C73EDF78C6FC0E60F00F0,
    ),
    (
        0x1E21E21820C2062073C37E19FDC1EE006007,
        0x180180FC1FC7DFDAF0CF0EF06F0380600C0,
        0x801C00C606EF38C736DF78C6FC0E60E00F0,
    ),
)
WATERMARK_LAYERS = {"水印", "watermark", "watermarks"}
GRID = 12


def outline_mask(items, box):
    """Rasterize only contour *coordinates* to a tiny translation-free signature."""
    x, y, right, bottom = box
    sx, sy = (GRID - 1) / (right - x), (GRID - 1) / (bottom - y)
    mask = 0
    for item in items:
        kind = item[0]
        if kind == "re":
            l, t, r, b = item[1]
            points = [(l, t), (r, t), (r, b), (l, b), (l, t)]
        elif kind == "l":
            points = item[1:]
        elif kind == "c":
            a, b, c, d = item[1:]
            points = [a]
            for u in (0.25, 0.5, 0.75):
                v = 1 - u
                points.append(
                    tuple(
                        v**3 * a[k] + 3 * v * v * u * b[k] + 3 * v * u * u * c[k] + u**3 * d[k]
                        for k in (0, 1)
                    )
                )
            points.append(d)
        else:
            return 0
        for a, b in zip(points, points[1:]):
            ax, ay = (a[0] - x) * sx, (a[1] - y) * sy
            dx, dy = (b[0] - a[0]) * sx, (b[1] - a[1]) * sy
            steps = max(1, min(2 * GRID, ceil(2 * max(abs(dx), abs(dy)))))
            for i in range(steps + 1):
                ix = round(ax + dx * i / steps)
                iy = round(ay + dy * i / steps)
                if ix < 0:
                    ix = 0
                elif ix >= GRID:
                    ix = GRID - 1
                if iy < 0:
                    iy = 0
                elif iy >= GRID:
                    iy = GRID - 1
                mask |= 1 << (iy * GRID + ix)
    return mask


def similar(a, b, threshold=0.87):
    return (a & b).bit_count() >= threshold * (a | b).bit_count()


@dataclass
class Glyph:
    seq: int
    box: tuple
    mask: int
    style: tuple

    @property
    def center(self):
        x, y, r, b = self.box
        return (x + r) / 2, (y + b) / 2


def continues(a, b):
    x, y = a.center
    X, Y = b.center
    h = max(a.box[3] - a.box[1], b.box[3] - b.box[1])
    return (
        0 < X - x < 2 * h and -0.15 * h < y - Y < 1.8 * h and abs(y - Y - 0.65 * (X - x)) < 0.48 * h
    )


def fits(reference, actual):
    """Match both each outline and its position in the original complete stamp."""
    if reference[0].style != actual[0].style:
        return False
    x, y = reference[0].center
    X, Y = actual[0].center
    for a, b in zip(reference, actual):
        if not similar(a.mask, b.mask, 0.78):
            return False
        if any(
            abs(i - j - delta) > 0.7
            for i, j, delta in zip(a.box, b.box, (x - X, y - Y, x - X, y - Y))
        ):
            return False
    return True


def matching_ids(reference, actual):
    """Corroborate each letter independently at the stamp's translation."""
    if len(reference) != len(actual) or reference[0].style != actual[0].style:
        return []
    middle = len(actual) // 2
    dx, dy = (a - b for a, b in zip(reference[middle].center, actual[middle].center))
    return [
        glyph.seq
        for ref, glyph in zip(reference, actual)
        if similar(ref.mask, glyph.mask, 0.78)
        and all(abs(a - b - d) <= 0.7 for a, b, d in zip(ref.box, glyph.box, (dx, dy, dx, dy)))
    ]


def publisher_word(run):
    for i in range(len(run) - 2):
        if any(
            all(similar(g.mask, mask) for g, mask in zip(run[i : i + 3], word))
            for word in PLATFORM_GLYPHS
        ):
            return True
    return False


def inspect_watermarks(page, drawings, first_frame):
    """Collect only bounded candidate evidence. On exhaustion retain that page."""
    runs, named = [], []
    current, last_style = [], None
    n = 0
    for dr in drawings:
        if dr.get("type") in ("clip", "group"):
            continue
        seq = dr.get("seqno")
        layer = (dr.get("layer") or "").strip().casefold()
        explicit = layer in WATERMARK_LAYERS
        ink = dr.get("fill")
        box = dr["rect"]
        width, height = box[2] - box[0], box[3] - box[1]
        if (
            seq is None
            or not (0 < width and 0 < height)
            or not 0 < len(dr["items"]) <= 256
            or not explicit
            and (
                layer
                or first_frame is None
                or seq >= first_frame
                or dr["type"] != "f"
                or not ink
                or max(ink) - min(ink) > 0.06
                or not 0.45 <= min(ink) < 0.95
                or not (1 <= width <= 60 and 1 <= height <= 60)
            )
        ):
            current = []
            continue
        n += 1
        if n > 512:
            return [], []
        style = (ink, dr.get("color"), dr.get("fill_opacity", 1), dr.get("stroke_opacity", 1))
        g = Glyph(seq, tuple(box), outline_mask(dr["items"], box), style)
        if not g.mask:
            current = []
            continue
        if explicit:
            named.append((layer, g))
            current = []
            continue
        if not current or style != last_style or not continues(current[-1], g):
            current = []
            runs.append(current)
        current.append(g)
        last_style = style
    return runs, named


def in_view(box, dx, dy, width, height):
    # Partial stamps must predict their missing neighbour outside the sheet.
    return (
        box[0] + dx >= 1
        and box[1] + dy >= 1
        and box[2] + dx <= width - 1
        and box[3] + dy <= height - 1
    )


def fragment_ids(template, run, size):
    """Only a verified, translated stamp, or its physically clipped ends."""
    if len(run) < 2 or len(run) > len(template) or run[0].style != template[0].style:
        return set()
    found = set()
    for start in range(len(template) - len(run) + 1):
        ref = template[start : start + len(run)]
        mid = len(run) // 2
        dx, dy = (b - a for a, b in zip(ref[mid].center, run[mid].center))
        end = start + len(run)
        if start and in_view(template[start - 1].box, dx, dy, *size):
            continue
        if end < len(template) and in_view(template[end].box, dx, dy, *size):
            continue
        matches = matching_ids(ref, run)
        if len(matches) >= 0.85 * len(run):
            found.update(matches)
    return found


def confirmed_watermarks(evidence, sizes):
    confirmed = defaultdict(set)
    # A named layer may contain different elements. Require the individual
    # shape to repeat on separate sheets, not just the layer name to recur.
    layers = defaultdict(dict)
    groups = []
    for page, (runs, named) in evidence.items():
        for layer, g in named:
            key = (layer, g.mask, round(g.box[2] - g.box[0], 1), round(g.box[3] - g.box[1], 1))
            layers[key].setdefault(page, []).append(g.seq)
        for run in runs:
            if not (8 <= len(run) <= 64 and publisher_word(run)):
                continue
            for exemplar, copies, variants in groups:
                if len(matching_ids(exemplar, run)) >= 0.85 * len(run):
                    break
            else:
                if len(groups) >= 64:
                    continue
                exemplar, copies, variants = run, defaultdict(list), []
                groups.append((exemplar, copies, variants))
            copies[page].append(run[0].center)
            for variant, variant_pages in variants:
                if fits(variant, run):
                    break
            else:
                if len(variants) >= 12:
                    continue
                variant_pages = set()
                variants.append((run, variant_pages))
            variant_pages.add(page)
    for pages in layers.values():
        if len(pages) >= 2:
            for page, ids in pages.items():
                confirmed[page].update(ids)
    templates = []
    for run, copies, variants in groups:
        if len(copies) >= 2 and any(
            max(p[1] for p in pts) - min(p[1] for p in pts) > 3 * (run[0].box[3] - run[0].box[1])
            for pts in copies.values()
        ):
            templates.extend(variant for variant, pages in variants if len(pages) >= 2)
    for page, (runs, _) in evidence.items():
        for run in runs:
            for template in templates:
                confirmed[page].update(fragment_ids(template, run, sizes[page]))
    return confirmed
