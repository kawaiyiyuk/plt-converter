"""Plot paths in unrotated physical coordinates before any page or seam clipping."""
from .pdf_to_plt import CURVE_ERROR_PT, MM_TO_PT, adaptive_curve_points, drawing_item_points


# GEOS 交点在斜边上可能出现浮点舍入，只用于合并轮廓的重边识别。
_MERGED_BOUNDARY_EPS = 1e-8


def clip_refiner(crop, rotation, contour, fitz, covers=()):
    """Test the control envelope only when the basic chord is already flat."""
    boundary = contour.boundary if contour is not None else None
    if boundary is not None:
        from shapely import prepare

        # 多条曲线反复查询同一遮盖边，不重复遍历全部边段。
        prepare(boundary)
    rotate = rotation and tuple(rotation) != (1, 0, 0, 1, 0, 0)

    def intersects(x0, y0, x1, y1):
        if rotate:
            x0, y0, x1, y1 = fitz.Rect(x0, y0, x1, y1) * rotation
        if x0 > crop.x1 or y0 > crop.y1 or x1 < crop.x0 or y1 < crop.y0:
            return False
        if x0 < crop.x0 or x1 > crop.x1 or y0 < crop.y0 or y1 > crop.y1:
            return True
        if boundary is not None or covers:
            from shapely import box
            envelope = box(x0, y0, x1, y1)
            return ((boundary is not None and boundary.intersects(envelope))
                    or any(cover.touches(envelope) for cover in covers))
        return False

    return intersects


class CurveBudget:
    """Relax only strokes that cannot touch a clip or a page seam."""

    def __init__(self, units_per_inch):
        self.relaxed = False
        self.merged = False
        self.can_relax = False
        self.ceiling = min(.85, .95 - 18 / units_per_inch) * MM_TO_PT

    def stroke(self, item, fitz, crop, rotation, contour, refine):
        if item[0] != 'c':
            return drawing_item_points(item, fitz)
        tolerance = CURVE_ERROR_PT
        if self.ceiling > tolerance and contour is None:
            points = (fitz.Point(xy) for xy in item[1:])
            if all(crop.contains(p * rotation if rotation is not None else p) for p in points):
                self.can_relax = True
                if self.relaxed:
                    tolerance = self.ceiling
        return adaptive_curve_points(item, fitz, tolerance, refine=refine)



def has_ink(drawing, part):
    color = drawing.get(part)
    opacity = 'stroke_opacity' if part == 'color' else 'fill_opacity'
    return bool(color and min(color) < 1 and drawing.get(opacity, 1) > 0)


def _boundary_subpaths(stroke, outlines, fitz, refine):
    """Recognize complete border subpaths before dashing a compound B path.

    The same cubic flattened for dash phase will have different vertices
    from its solid fill edge. Compare the source curve before splitting it.
    """
    edges = set()
    for path in outlines:
        for a, b in zip(path, path[1:]):
            edges.add(tuple(sorted((tuple(a), tuple(b)))))
    covered = set()
    index = -1
    matrix = fitz.Matrix(*stroke.matrix)
    current = start = None
    for kind, *coords in stroke.commands:
        points = [fitz.Point(p) * matrix for p in coords]
        if kind == 'm':
            index += 1
            covered.add(index)
            current = start = points[0]
            continue
        if kind == 'h':
            points = [start]
        if index in covered:
            path = (adaptive_curve_points(('c', current, *points), fitz, refine=refine)
                    if kind == 'c' else [current, points[0]])
            if any(tuple(sorted((tuple(a), tuple(b)))) not in edges
                   for a,b in zip(path, path[1:]) if a != b):
                covered.discard(index)
        current = points[-1]
    return covered


def _extra_strokes(paths, fills, fitz, *, merged=False):
    """Don't plot the same boundary twice for a fill-and-stroke operation."""
    from shapely import LineString, MultiLineString, get_parts, snap

    rings = [[tuple(p) for p in path] for path in fills]
    edges = {min((a,b), (b,a)) for ring in rings for a,b in zip(ring, ring[1:])}
    boundaries = None
    for path in paths:
        if len(path) < 2:
            continue
        xy = [tuple(p) for p in path]
        if all(min((a,b), (b,a)) in edges for a,b in zip(xy, xy[1:])):
            continue
        if boundaries is None:
            boundaries = MultiLineString(rings)
        line = LineString(xy)
        if merged:
            line = snap(line, boundaries, _MERGED_BOUNDARY_EPS)
        remaining = line.difference(boundaries)
        for part in get_parts(remaining):
            if part.geom_type == 'LineString' and part.length:
                yield [fitz.Point(*p) for p in part.coords]


class PlotPaths:
    def __init__(self, page, drawings, fitz, curve_budget):
        self.curve_budget = curve_budget
        self.page = page
        self.drawings = drawings
        self.fitz = fitz
        self.dashes = None
        self.fills = {}
        self.cached_points = 0
        self.seen = set()

    def paths(self, drawing, clip_key, crop, rotation, contour):
        # A fill has implicit closure and a winding rule. Never filter out
        # a repeated primitive until it has contributed to the complete area.
        items = drawing['items']
        fill = has_ink(drawing, 'fill')
        # 合并后的填充轮廓已经输出，此处只用于去除重合的描边。
        merged_outlines = drawing.get('_union_stroke_outlines')
        stroke = has_ink(drawing, 'color')
        dashed = False
        if stroke and drawing.get('dashes') not in (None, '', '[] 0'):
            from .pdf_dash_geometry import has_dash
            dashed = has_dash(drawing)
        key = None
        covers = drawing.get('_ink_covers', ())
        if merged_outlines is None and not dashed and (clip_key is not None or fill and len(items) > 1):
            key = (tuple(items), drawing.get('_fill_items'), drawing.get('even_odd', False),
                   fill, stroke, tuple(crop), contour, covers)
            if clip_key is not None:
                # Only on capacity retry. Include the entire drawing and its
                # clip, never collapse distinct dash phases or partial paths.
                seen_key = (key, clip_key)
                if seen_key in self.seen:
                    self.curve_budget.merged = True
                    return
                if len(self.seen) >= 4096:
                    self.seen.clear()
                self.seen.add(seen_key)
        refine = clip_refiner(crop, rotation, contour, self.fitz, covers)
        outlines = merged_outlines or []
        if fill:
            from .pdf_fill_geometry import fill_paths
            outlines = self.fills.get(key)
            if outlines is None:
                outlines = fill_paths({**drawing, '_curve_refine': refine}, self.fitz)
                if key is not None and len(items) > 1:
                    self.cached_points += len(items) + sum(map(len, outlines))
                    if self.cached_points <= 100000 and len(self.fills) < 1024:
                        self.fills[key] = outlines
            yield from outlines
        if not stroke:
            return
        def solid():
            for item in items:
                if (fill or merged_outlines is not None) and item[0] == 'c':
                    yield adaptive_curve_points(item, self.fitz, refine=refine)
                else:
                    yield self.curve_budget.stroke(item, self.fitz, crop, rotation, contour, refine)

        if dashed:
            if outlines and not any(_extra_strokes(solid(), outlines, self.fitz, merged=merged_outlines is not None)):
                # The entire stroke already lies on the filled boundary.
                # Flattening its dashes independently would create a second
                # almost parallel path along a curved edge.
                return
            from .pdf_dash_geometry import dash_sources, dash_paths
            if self.dashes is None:
                self.dashes = dash_sources(self.page, self.drawings, self.fitz)
            source = self.dashes.get(drawing.get('seqno'))
            skip = (_boundary_subpaths(source, outlines, self.fitz, refine)
                    if source is not None and outlines else frozenset())
            strokes = dash_paths(drawing, self.dashes, self.fitz, refine=refine, skip_subpaths=skip)
        else:
            strokes = solid()
        if outlines:
            yield from _extra_strokes(strokes, outlines, self.fitz, merged=merged_outlines is not None)
        else:
            yield from strokes
