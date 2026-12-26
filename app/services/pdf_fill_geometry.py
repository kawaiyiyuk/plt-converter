"""PDF fill, clipping and knockout geometry in unrotated page coordinates."""
from collections import Counter, defaultdict
from itertools import chain
import math

from .pdf_to_plt import PdfNativeClipError, adaptive_curve_points, drawing_item_points


# Only used for non-trivial overlays. Bound the work *before* GEOS nodes all
# crossings (a grid of tall and wide rectangles can create O(n²) faces).
_MAX_EDGES = 300_000
_MAX_CROSSINGS = 120_000
_MAX_WINDING_TESTS = 8_000_000


def _rings(items, fitz, precise, limit, *, refine=None):
    """Yield closed rings, preserving the winding encoded by compact MuPDF."""
    current = []
    curves = {}
    for item in items:
        kind = item[0]
        if kind == 'm':
            if len(current) >= 3:
                yield (*current, current[0])
            current = []
            continue
        if kind == 're':
            # Negative widths keep reversed x coordinates. The direction
            # flag encodes which horizontal edge was traversed first.
            x0, y0, x1, y1 = item[1]
            if len(item) < 3 or item[2] == 1:
                y0, y1 = y1, y0
            points = ((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0))
        elif kind == 'qu':
            points = tuple(tuple(p) for p in reversed(drawing_item_points(item, fitz)))
        elif kind == 'l':
            points = (tuple(item[1]), tuple(item[2]))
        elif kind == 'c':
            key = tuple(tuple(p) for p in item[1:])
            points = curves.get(key)
            if points is None:
                # A near-tangent knockout needs finer accuracy than a plotted curve.
                curve = (adaptive_curve_points(item, fitz, tolerance_pt=.02) if precise
                         else adaptive_curve_points(item, fitz, refine=refine))
                points = tuple(tuple(p) for p in curve)
                if len(curves) < 256 and len(points) <= 256:
                    curves[key] = points
        else:
            raise ValueError('unsupported PDF fill item')
        if current and (kind in ('re', 'qu') or points[0] != current[-1]):
            if len(current) >= 3:
                yield (*current, current[0])
            current = []
        current.extend(points[1:] if current else points)
        if len(current) > limit + 1:
            raise ValueError('fill exceeds geometry budget')
        if current[0] == current[-1]:
            if len(current) >= 4:
                yield tuple(current)
            current = []
    if len(current) >= 3:
        yield (*current, current[0])


def _check_intersections(rings, crossing_limit=_MAX_CROSSINGS):
    from shapely import STRtree, linestrings

    # Query in bounded batches, even when all envelopes overlap. Pairs of
    # neighbouring edges and each edge's own envelope are expected.
    edges = linestrings([edge for ring in rings for edge in zip(ring, ring[1:])])
    index = STRtree(edges)
    remaining = 3 * len(edges) + 2 * crossing_limit
    chunk = max(1, min(256, 500_000 // len(edges)))
    for i in range(0, len(edges), chunk):
        remaining -= index.query(edges[i:i + chunk]).shape[1]
        if remaining < 0:
            raise ValueError('excessive PDF fill intersections')


def _coalesce_rectangle_bands(rectangles):
    """合并同一横带内重合或贴边的矩形，返回原坐标边界。"""
    bands = defaultdict(list)
    for left, top, right, bottom in rectangles:
        bands[top, bottom].append((left, right))
    for (top, bottom), spans in bands.items():
        spans.sort()
        left, right = spans[0]
        for start, end in spans[1:]:
            if start > right:
                yield left, top, right, bottom
                left, right = start, end
            else:
                right = max(right, end)
        yield left, top, right, bottom


def _uniform_rectangle_area(rings):
    """仅对同向轴对齐矩形求精确并集，其他非零绕向路径走通用算法。"""
    import numpy as np
    from shapely import STRtree, box, get_num_coordinates, union_all

    rectangles = []
    winding = None
    for ring in rings:
        if len(ring) != 5:
            return None
        (x0, y0), (x1, y1), (x2, y2), (x3, y3), _ = ring
        horizontal = y0 == y1 and x1 == x2 and y2 == y3 and x3 == x0
        vertical = x0 == x1 and y1 == y2 and x2 == x3 and y3 == y0
        if not (horizontal or vertical) or x0 == x2 or y0 == y2:
            return None
        direction = ((x0 < x2) == (y0 < y2)) == horizontal
        if winding is not None and direction != winding:
            return None
        winding = direction
        rectangles.append((min(x0, x2), min(y0, y2), max(x0, x2), max(y0, y2)))

    # 先按行再按列消去规则拼块的内部接缝，保留原坐标及空隙。
    rows = _coalesce_rectangle_bands(rectangles)
    columns = _coalesce_rectangle_bands((t, l, b, r) for l, t, r, b in rows)
    bounds = np.asarray([(l, t, r, b) for t, l, b, r in columns])
    areas = box(*bounds.T)
    if len(areas) == 1:
        return areas[0]

    # 共享边不产生面积交叉。真实重叠矩形对最多可产生四个交点，
    # 另限制所有包围盒候选的工作量，覆盖大量贴边和 T 形接缝。
    tree = STRtree(areas)
    candidate_budget = 4 * len(areas) + _MAX_CROSSINGS
    crossing_budget = _MAX_CROSSINGS // 4
    chunk = min(1024, max(1, 250_000 // len(areas)))
    for offset in range(0, len(areas), chunk):
        i, j = tree.query(areas[offset:offset + chunk])
        i += offset
        unique = i < j
        i, j = i[unique], j[unique]
        candidate_budget -= len(i)
        overlaps = ((np.maximum(bounds[i, 0], bounds[j, 0]) < np.minimum(bounds[i, 2], bounds[j, 2]))
                    & (np.maximum(bounds[i, 1], bounds[j, 1]) < np.minimum(bounds[i, 3], bounds[j, 3])))
        crossing_budget -= int(overlaps.sum())
        if candidate_budget < 0 or crossing_budget < 0:
            raise ValueError('excessive PDF fill intersections')

    area = union_all(areas)
    if get_num_coordinates(area) > _MAX_EDGES:
        raise ValueError('fill exceeds geometry budget')
    return area


def _overlay(counts, even_odd):
    from shapely import (MultiLineString, Polygon, STRtree, coverage_union_all,
                         get_parts, node, polygonize)

    if not counts:
        return Polygon()
    rings = list(counts)
    if len(rings) == 1:
        polygon = Polygon(rings[0])
        if polygon.is_valid:
            return polygon

    if sum(map(len, rings)) > 512:
        _check_intersections(rings)
    # Noding splits overlaps and self-crossings. A representative point of
    # each resulting face has constant winding w.r.t. the input subpaths.
    lines = MultiLineString(rings)
    faces = get_parts(polygonize(get_parts(node(lines))))
    if not len(faces):
        return Polygon()
    tree = STRtree(get_parts(lines)) if len(rings) > 8 else None
    tests_left = _MAX_WINDING_TESTS
    selected = []
    for face in faces:
        point = face.representative_point()
        x, y = point.coords[0]
        winding = 0
        candidates = (rings[i] for i in tree.query(point)) if tree is not None else rings
        for ring in candidates:
            tests_left -= len(ring)
            if tests_left < 0:
                raise ValueError('excessive PDF winding operations')
            weight = counts[ring]
            for (x0, y0), (x1, y1) in zip(ring, ring[1:]):
                if y0 <= y < y1 or y1 <= y < y0:
                    if x0 + (y - y0) * (x1 - x0) / (y1 - y0) > x:
                        winding += weight if y1 > y0 else -weight
        if (winding % 2 if even_odd else winding != 0):
            selected.append(face)
    # All faces come from the same noded graph, so their interiors are
    # disjoint and their shared boundaries match exactly.
    return coverage_union_all(selected) if selected else Polygon()


def _simple_boundaries(counts, even_odd):
    """Bulk fast path for disjoint and nested glyphs without edge crossings."""
    import numpy as np
    import shapely

    rings = list(counts)
    if not rings:
        return []
    if len(rings) == 1:
        return rings if shapely.Polygon(rings[0]).is_valid else None

    coords = np.asarray(list(chain.from_iterable(rings)), dtype=float)
    offsets = np.cumsum([0, *map(len, rings)])
    polygons = shapely.from_ragged_array(
        shapely.GeometryType.POLYGON, coords, (offsets, np.arange(len(rings) + 1)))
    lines = shapely.get_exterior_ring(polygons)
    if not shapely.is_valid(polygons).all():
        return None
    tree = shapely.STRtree(lines)
    weights = np.asarray(list(counts.values())) * np.where(shapely.is_ccw(lines), 1, -1)
    winding = np.zeros(len(lines), dtype=np.int64)
    # A non-touching ring is entirely inside or outside each neighbour.
    # Probe its first vertex only after ruling out intersections.
    chunk = min(2048, max(1, 250_000 // len(lines)))
    pairs_left = _MAX_CROSSINGS
    for start in range(0, len(lines), chunk):
        i, j = tree.query(lines[start:start + chunk])
        i += start
        different = i != j
        i, j = i[different], j[different]
        if not len(i):
            continue
        pairs_left -= len(i)
        if pairs_left < 0 or shapely.intersects(lines[i], lines[j]).any():
            return None
        if not even_odd:
            x, y = coords[offsets[i]].T
            inside = shapely.contains_xy(polygons[j], x, y)
            np.add.at(winding, i[inside], weights[j[inside]])
    if even_odd:
        return rings
    # A ring changes the boundary only when crossing into or out of zero.
    keep = (winding == 0) != (winding + weights == 0)
    return [ring for ring, visible in zip(rings, keep) if visible]


def _geometry(drawing, fitz, *, outlines=False, precise=False, limit=_MAX_EDGES):
    from shapely import get_parts
    from shapely.errors import GEOSException

    try:
        counts = Counter()
        total = 0
        items = drawing.get('_fill_items', drawing.get('items', ()))
        for ring in _rings(items, fitz, precise, limit, refine=drawing.get('_curve_refine')):
            if ring not in counts:
                if not all(math.isfinite(x) and math.isfinite(y) for x, y in ring):
                    raise ValueError('non-finite PDF coordinates')
                total += len(ring) - 1
                if total > limit:
                    raise ValueError('fill exceeds geometry budget')
            counts[ring] += 1
        even_odd = drawing.get('even_odd', False)
        if even_odd:
            counts = {ring: 1 for ring, n in counts.items() if n % 2}
        area = _uniform_rectangle_area(counts) if not even_odd and total > 512 else None
        if area is None:
            if outlines:
                rings = _simple_boundaries(counts, even_odd)
                if rings is not None:
                    return rings
            area = _overlay(counts, even_odd)
        if not outlines:
            return area
        return [ring.coords for polygon in get_parts(area) if not polygon.is_empty
                for ring in (polygon.exterior, *polygon.interiors)]
    except (GEOSException, OverflowError, ValueError) as error:
        raise PdfNativeClipError('PDF 填充区域过于复杂或无法可靠还原，请改用 PDF 纸张转换。') from error


def fill_area(drawing, fitz, *, precise=False, limit=_MAX_EDGES):
    """Find the actual filled area without creating edges on a crop box."""
    return _geometry(drawing, fitz, precise=precise, limit=limit)


def fill_paths(drawing, fitz):
    """Return closed outlines, including holes, before rotation or clipping."""
    items = drawing.get('items', ())
    if len(items) == 1 and items[0][0] == 're':
        rect = fitz.Rect(items[0][1]).normalize()
        return [] if rect.is_empty else [[rect.tl, rect.tr, rect.br, rect.bl, rect.tl]]
    return [[fitz.Point(*point) for point in ring]
            for ring in _geometry(drawing, fitz, outlines=True)]
