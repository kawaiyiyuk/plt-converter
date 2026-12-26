"""Evidence for isolating PDF image ink without mistaking furniture for patterns."""

from collections import defaultdict
from hashlib import sha256
from itertools import pairwise
from math import dist, hypot, isfinite


_IMAGE_ONLY_RESIDUE = frozenset({'fill-path', 'stroke-path', 'fill-text', 'stroke-text', 'fill-shade'})
_POINTS_PER_MM = 72 / 25.4


def has_visible_isolation_residue(page, fitz, rotation, *, images_only):
    """Check the ink bounds returned by MuPDF in the displayed sheet coordinates."""
    excluded = _IMAGE_ONLY_RESIDUE if images_only else {'fill-image'}
    paper = page.rect
    for kind, bounds, *_ in page.get_bboxlog():
        if kind not in excluded:
            continue
        if not all(isfinite(value) for value in bounds):
            return True
        box = fitz.Rect(bounds)
        if rotation is not None:
            box = box * rotation
        # A fill with no area has no ink. A stroke's painted bounds already
        # include width. Keep an ambiguous zero-size in-sheet stroke protected.
        if box.is_empty and kind == 'stroke-path':
            box = box.normalize() + (-0.5, -0.5, 0.5, 0.5)
        if box.intersects(paper):
            return True
    return False


def remove_isolation_text_residue(page, fitz, rotation):
    """Retry text-only removal when surviving glyph bounds straddle the sheet."""
    paper = page.rect if rotation is None else page.rect * ~rotation
    retry = fitz.Rect()
    for kind, bounds, *_ in page.get_bboxlog():
        if kind not in {'fill-text', 'stroke-text'} or not all(isfinite(value) for value in bounds):
            continue
        box = fitz.Rect(bounds)
        if box.intersects(paper) and not paper.contains(box):
            retry.include_rect(box)
    if retry.is_empty:
        return
    page.add_redact_annot(retry, fill=False, cross_out=False)
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                          text=fitz.PDF_REDACT_TEXT_REMOVE)


def _page_edges(sheet):
    margin = 15 * _POINTS_PER_MM
    return min(margin, 0.08 * sheet.width), min(margin, 0.08 * sheet.height)


def _is_frame(rect, sheet):
    margin_x, margin_y = _page_edges(sheet)
    return (abs(rect.x0 - sheet.x0) <= margin_x and abs(rect.x1 - sheet.x1) <= margin_x
            and abs(rect.y0 - sheet.y0) <= margin_y and abs(rect.y1 - sheet.y1) <= margin_y)


def _is_frame_side(line, sheet):
    left, top, right, bottom = line.bounds
    margin_x, margin_y = _page_edges(sheet)
    # 长水平线或竖直线紧贴纸边时可能是打印框，不能给开口裁线作证。
    return ((right - left <= 0.5 and (right <= sheet.x0 + margin_x or left >= sheet.x1 - margin_x))
            or (bottom - top <= 0.5 and (bottom <= sheet.y0 + margin_y or top >= sheet.y1 - margin_y)))


def _native_open_evidence(lines, sheet):
    from shapely import MultiLineString, line_merge

    minimum_span = max(18 * _POINTS_PER_MM, min(sheet.width, sheet.height) * 0.1)
    # 核对相邻线段时消化约 0.1mm 的坐标取整误差，实际输出仍用原坐标。
    candidates = []
    for line in lines:
        if line.length < 2 or _is_frame_side(line, sheet):
            continue
        snapped = [(round(x * 4) / 4, round(y * 4) / 4) for x, y in line.coords]
        if len(set(snapped)) > 1:
            candidates.append(snapped)
    merged = line_merge(MultiLineString(candidates))
    chains = [line for line in getattr(merged, 'geoms', (merged,)) if line.length >= minimum_span]
    for chain in chains:
        left, top, right, bottom = chain.bounds
        if min(right - left, bottom - top) < 2 * _POINTS_PER_MM:
            continue
        points = chain.simplify(0.75, preserve_topology=False).coords
        if len(points) < 3:
            continue
        # 斜线经过一段实长并伴随可辨拐弯，排除纸框、校准框、十字和纯网格。
        # 重复折返的重线也不应独立成立。
        diagonals = [
            abs(end[0] - start[0]) + abs(end[1] - start[1])
            for start, end in pairwise(points)
            if min(abs(end[0] - start[0]), abs(end[1] - start[1])) >= 1.5 * _POINTS_PER_MM
        ]
        confirmed = len(chains) >= 2 or (len(diagonals) >= 2 and sum(diagonals) >= 2 * minimum_span)
        if diagonals and confirmed and len(set(points)) >= 3:
            return True
    return False


def has_vector_pattern_evidence(page, crop, fitz, rotation, shapes, units_per_point, omitted, *, allow_open=False):
    """Require a plausible face, or corroborated open vector geometry when the scan is empty."""
    from shapely import LineString, Polygon, polygonize

    annotations = [
        (annotation.rect * rotation if rotation is not None else annotation.rect,
         max(2, annotation.border['width'] + 1))
        for annotation in page.annots(types=(fitz.PDF_ANNOT_SQUARE,))
    ]
    broad_images = [box for box in omitted if box.get_area() >= crop.get_area() / 2]

    def plausible(face):
        minimum_area = 6 ** 2
        if face.area < minimum_area:
            return False
        left, top, right, bottom = face.bounds
        box_area = (right - left) * (bottom - top)
        if face.area < box_area * 0.99:
            return True
        rect = fitz.Rect(left, top, right, bottom)
        # 整页图片未能描线时，四边页框、矩形批注及大图中的小框
        # 不能独立作为纸样主体的证据。独立小裁片仍可继续转换。
        if _is_frame(rect, page.rect):
            return False
        if any(all(abs(a - b) <= tolerance for a, b in zip(rect, bounds))
               for bounds, tolerance in annotations):
            return False
        return not any(
            rect.get_area() <= image.get_area() / 25 and (rect & image).get_area() >= rect.get_area() * 0.9
            for image in broad_images
        )

    lines = []
    for shape in shapes:
        path = [(crop.x0 + point['x'] / units_per_point, crop.y1 - point['y'] / units_per_point)
                for point in shape]
        if len(path) >= 4 and path[0] == path[-1]:
            if plausible(Polygon(path)):
                return True
        elif 1 < len(path) and len(lines) < 5000:
            lines.append(LineString(path))
    if any(plausible(face) for face in polygonize(lines).geoms):
        return True
    return allow_open and _native_open_evidence(lines, page.rect)


def has_closed_scan_pattern_evidence(paths, image_box, crop, scale, fitz, *, sample_origin):
    """Exclude paper frames when a scan contains other unconfirmed ink."""
    from shapely import LineString, Polygon, polygonize

    minimum_area = (6 * scale) ** 2
    origin_x, origin_y = sample_origin
    broad_image = image_box.get_area() >= crop.get_area() / 2

    def plausible(face):
        if face.area < minimum_area:
            return False
        left, top, right, bottom = face.bounds
        box_area = (right - left) * (bottom - top)
        if face.area < box_area * 0.98 and not _looks_like_scan_rectangle(face, scale):
            return True
        rect = fitz.Rect(origin_x + left / scale, origin_y + top / scale,
                         origin_x + right / scale, origin_y + bottom / scale)
        if _is_frame(rect, crop):
            return False
        return not broad_image or face.area / scale ** 2 > image_box.get_area() / 25

    lines = []
    for path in paths:
        if len(path) >= 4 and path[0] == path[-1]:
            if plausible(Polygon(path)):
                return True
        elif len(path) > 1:
            lines.append(LineString(path))
    return any(plausible(face) for face in polygonize(lines).geoms)



def _looks_like_scan_rectangle(face, scale):
    vertices = face.simplify(0.5 * scale, preserve_topology=True).exterior.coords
    if len(vertices) != 5:
        return False
    sides = [(end[0] - start[0], end[1] - start[1]) for start, end in pairwise(vertices)]
    for (ax, ay), (bx, by) in pairwise([*sides, sides[0]]):
        if abs(ax * bx + ay * by) > 0.08 * hypot(ax, ay) * hypot(bx, by):
            return False
    return True


def has_open_scan_evidence(paths, width, height, pixels_per_point):
    """Check separate networks of measured thin ink without adding joins to PLT."""
    from shapely import LineString

    if len(paths) < 2:
        return False
    endpoint_owner = {}
    parent = list(range(len(paths)))

    def root(index):
        while index != parent[index]:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    # 光栅描线已按深色可见墨迹提中心线。证据只连原有同点，
    # 不吸附断点，也不凭开放路径推导缺失的一段。
    for index, path in enumerate(paths):
        for endpoint in (path[0], path[-1]):
            other = endpoint_owner.setdefault(endpoint, index)
            parent[root(index)] = root(other)
    groups = defaultdict(list)
    for index, path in enumerate(paths):
        groups[root(index)].append(path)

    scale = pixels_per_point * _POINTS_PER_MM
    short = min(width, height)
    minimum_span = max(35 * scale, 0.23 * short)
    minimum_cross_span = max(12 * scale, 0.12 * short)
    minimum_angle_span = 2 * scale
    confirmed = 0
    for group in groups.values():
        left, right = min(p[0] for path in group for p in path), max(p[0] for path in group for p in path)
        top, bottom = min(p[1] for path in group for p in path), max(p[1] for path in group for p in path)
        span_x, span_y = right - left, bottom - top
        if max(span_x, span_y) < minimum_span or min(span_x, span_y) < minimum_cross_span:
            continue
        lengths = [sum(dist(start, end) for start, end in pairwise(path)) for path in group]
        # 密集的网纹和印花会在相同展幅里产生远多于少数裁线的总长度。
        if sum(lengths) > 4 * (span_x + span_y):
            continue
        if any(
            _has_diagonal_scan_run(LineString(path), scale, minimum_angle_span)
            for path, length in zip(group, lengths) if length >= 7 * scale
        ):
            confirmed += 1
            if confirmed >= 2:
                return True
    return False


def _has_diagonal_scan_run(line, scale, minimum_angle_span):
    simplified = line.simplify(0.5 * scale, preserve_topology=False)
    return any(
        min(abs(end[0] - start[0]), abs(end[1] - start[1])) >= minimum_angle_span
        and dist(start, end) >= 7 * scale
        for start, end in pairwise(simplified.coords)
    )


def matches_translucent_image_composite(scan, full, behind):
    """Check that the image behaves as thin ink on the measured native backdrop."""
    # 透明黑墨只能压暗底色。容许渲染器乘法取整的两级差异，
    # 不容许原有墨迹变浅，也不把遮住的线条从隔离底图重新引入。
    return all(composite <= base and abs(composite - (ink * base + 127) // 255) <= 2
               for ink, composite, base in zip(scan, full, behind))


def image_decoration_fingerprint(scan, image_box, scale, width, height):
    """Match both the isolated pixels and their original physical location."""
    return tuple(image_box), scale, width, height, sha256(scan).digest()


class RepeatedImageDecorations:
    """Keep evidence within a single extraction of the selected PDF pages."""

    def __init__(self):
        self.confirmed = {}
        self.pending = []

    def confirm(self, key, page_index):
        self.confirmed.setdefault(key, set()).add(page_index)

    def watch(self, key, page_index):
        self.pending.append((key, page_index))

    def first_unconfirmed_page(self):
        for key, page_index in self.pending:
            if not (self.confirmed.get(key, set()) - {page_index}):
                return page_index
        return None
