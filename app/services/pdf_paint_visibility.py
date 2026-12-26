"""Apply opaque PDF knockouts in original paint order."""
from collections import OrderedDict, defaultdict
from functools import lru_cache
import marshal

from .pdf_clip_contours import _MAX_CLIP_EDGES, rotated_area
from .pdf_fill_geometry import _check_intersections, fill_area, fill_paths
from .pdf_path_boundaries import white_pen
from .pdf_to_plt import PdfNativeClipError, adaptive_curve_points, drawing_item_points


# 精确命中的曲线遮盖可包含较多细分边。限制单次输入、交叉、输出及每页累计工作。
_MAX_MASK_OVERLAY_EDGES = 8 * _MAX_CLIP_EDGES
_MAX_MASK_OVERLAY_CROSSINGS = 4 * _MAX_CLIP_EDGES
_MAX_PAGE_DENSE_MASK_EDGES = 128 * _MAX_MASK_OVERLAY_EDGES
# 单页缓存只保存小填充的原始路径与画序记录，容量和单项大小都受限。
_MAX_KNOCKOUT_CACHE_ENTRIES = 256
_MAX_CACHED_MASK_ITEMS = 64
_MAX_CACHED_MASK_COORDINATES = 256


def _opaque_white(drawing):
    return (drawing.get('type') in ('f', 'fs') and (not drawing.get('_uncertain_opacity') or '_white_scope' in drawing)
            and drawing.get('fill_opacity') == 1 and tuple(drawing.get('fill') or ()) == (1, 1, 1))


def mergeable_fill_color(drawing):
    """Only fills that can be joined as one opaque color share their contour."""
    fill = drawing.get('fill')
    if (drawing.get('type') in ('f', 'fs') and fill is not None and min(fill) < 1
            and drawing.get('fill_opacity') == 1 and not drawing.get('_uncertain_opacity')
            and not drawing.get('_soft_mask_partial')
            and not (drawing['type'] == 'fs' and drawing.get('color') == (1, 1, 1)
                     and drawing.get('stroke_opacity', 0) > 0)):
        return tuple(fill)
    return None


def _knockouts(drawing, fitz, rotation, crop, contour):
    from shapely import box, get_parts

    items = drawing.get('items', ())
    if len(items) == 1 and items[0][0] == 're':
        rect = fitz.Rect(items[0][1]).normalize()
        rect = (rect * rotation if rotation is not None else rect) & crop
        if rect.is_empty:
            return
        mask = box(*rect)
    else:
        area = fill_area(drawing, fitz, precise=True)
        mask = rotated_area(area, rotation).intersection(box(*crop))
    if contour is not None:
        mask = mask.intersection(contour)
    opaque = drawing.get('_soft_mask_opaque')
    if opaque is not None:
        mask = mask.intersection(opaque)
    # Index separate letters / islands independently so a faraway contour
    # never uses up the clip budget of an unrelated stroke.
    for part in get_parts(mask):
        if part.area > 0:
            yield part


def _reusable_knockout_key(drawing, crop, contour):
    """没有额外裁剪或蒙版时，按原路径和填充规则复用遮盖几何。"""
    if contour is not None or drawing.get('_soft_mask_opaque') is not None:
        return None
    items = drawing.get('items', ())
    if len(items) == 1 and items[0][0] == 're':
        return None
    items = drawing.get('_fill_items', items)
    if len(items) > _MAX_CACHED_MASK_ITEMS:
        return None
    try:
        # 原样保存浮点坐标的符号位。GEOS 几何即使比较相等，正负零也可有不同散列。
        return marshal.dumps((tuple(crop), bool(drawing.get('even_odd')), tuple(items)), 2)
    except ValueError:
        return None


def _knockout_paints(drawing, fitz, rotation, crop, contour, cache, last_paint):
    """复用同页遮盖几何对应的画序记录。"""
    from shapely import get_num_coordinates

    key = _reusable_knockout_key(drawing, crop, contour)
    if key is None:
        return (last_paint[mask] for mask in _knockouts(drawing, fitz, rotation, crop, contour))
    if key in cache:
        cache.move_to_end(key)
        return cache[key]
    masks = tuple(_knockouts(drawing, fitz, rotation, crop, contour))
    paints = tuple(last_paint[mask] for mask in masks)
    if sum(get_num_coordinates(mask) for mask in masks) <= _MAX_CACHED_MASK_COORDINATES:
        cache[key] = paints
        if len(cache) > _MAX_KNOCKOUT_CACHE_ENTRIES:
            cache.popitem(last=False)
    return paints


def _pen_masks(drawing, fitz, rotation, crop, contour):
    """Stroke in source units, then apply the full (possibly anisotropic) CTM."""
    import math
    from shapely import LineString, Polygon, box, get_parts
    from shapely.affinity import affine_transform
    from .pdf_dash_geometry import _WorkBudget, _dash_subpath, _subpaths

    source = drawing.get('_white_stroke')
    if source is None:
        return
    a, b, c, d, e, f = source.matrix
    radius = source.line_width / 2
    if radius <= 0 or a * d == b * c:
        return
    # Approximate round caps to within .02 pt in displayed coordinates.
    scaled = radius * math.hypot(a, b, c, d)
    step = math.acos(max(0., 1 - .02 / scaled))
    if step == 0:
        raise PdfNativeClipError('PDF 白色描边尺寸异常，无法可靠提取裁线。')
    resolution = max(8, math.ceil(math.pi / (4 * step)))
    cap = (2, 1, 3)[source.cap]
    join = (2, 1, 3)[int(drawing.get('lineJoin', 0))]
    budget = _WorkBudget(_MAX_CLIP_EDGES * 8)
    pattern = source.pattern
    if pattern:
        if not sum(pattern):
            return
        phase = math.fmod(source.phase, sum(pattern))
        if len(pattern) % 2:
            pattern *= 2
    visible = box(*crop)
    if contour is not None:
        visible = visible.intersection(contour)
    opaque = drawing.get('_soft_mask_opaque')
    if opaque is not None:
        visible = visible.intersection(opaque)
    for points in _subpaths(source, budget):
        runs = _dash_subpath(points, pattern, phase, source, budget) if pattern else (points,)
        for run in runs:
            if len(run) < 2:
                continue
            if len(run) > _MAX_CLIP_EDGES or resolution > _MAX_CLIP_EDGES:
                raise PdfNativeClipError('PDF 白色描边过于复杂，无法可靠提取裁线。')
            if pattern and 0 in pattern[::2] and run[0] == run[-1] and len(run) >= 4:
                # The dash engine returns the actual outline of zero-length dots.
                pen = Polygon(run)
            else:
                pen = LineString(run).buffer(radius, quad_segs=resolution, cap_style=cap,
                                             join_style=join, mitre_limit=drawing['_miter_limit'])
            pen = affine_transform(pen, (a, c, b, d, e, f))
            mask = rotated_area(pen, rotation).intersection(visible)
            for part in get_parts(mask):
                if part.area > 0:
                    yield part


def _ink_paths(drawing, fitz):
    if drawing.get('type') in ('f', 'fs') and not _opaque_white(drawing):
        yield from fill_paths(drawing, fitz)
    if drawing.get('type') != 'f':
        for item in drawing.get('items', ()):
            yield adaptive_curve_points(item, fitz) if item[0] == 'c' else drawing_item_points(item, fitz)


def _ink_colors(drawing):
    colors = set()
    for color, opacity in (('color', 'stroke_opacity'), ('fill', 'fill_opacity')):
        value = drawing.get(color)
        if drawing.get(opacity) and value is not None and min(value) < 1:
            colors.add(tuple(value))
    return colors


def _touching_masks(drawing, fitz, rotation, crop, contour, tree, applies, max_hits):
    """Refine a large envelope query against the same paths the plotter uses."""
    from shapely import LineString, box

    visible = box(*crop)
    if contour is not None:
        visible = visible.intersection(contour)
    hits = set()
    for points in _ink_paths(drawing, fitz):
        if len(points) < 2:
            continue
        path = LineString([tuple(p * rotation if rotation is not None else p) for p in points])
        if '_ink_window' in drawing:
            path = path.buffer(drawing['width'] / 2, cap_style='flat')
        for i in tree.query(path.intersection(visible), predicate='intersects'):
            if applies(i):
                hits.add(i)
                if len(hits) > max_hits:
                    return None
    return tuple(sorted(hits))


class InkCover:
    """For large fills, intersect only plotted ink with the later covers."""
    def __init__(self, masks):
        from shapely import STRtree, prepare

        self.tree = STRtree(masks)
        prepare(self.tree.geometries)

    def touches(self, bounds):
        return len(self.tree.query(bounds)) > 0

    def clips(self, paths, fitz):
        from shapely import LineString, get_parts, union_all

        for path in paths:
            if len(path) < 2:
                continue
            line = LineString([tuple(point) for point in path])
            hits = self.tree.query(line, predicate='intersects')
            if not len(hits):
                yield path
                continue
            obscured = [line.intersection(self.tree.geometries[i]) for i in hits]
            # 先求被遮住的原线段，只在线上求差，避免构造与原笔迹无关的大片遮盖面。
            remaining = line.difference(obscured[0] if len(obscured) == 1 else union_all(obscured))
            for segment in get_parts(remaining):
                if segment.geom_type == 'LineString' and segment.length:
                    yield [fitz.Point(x, y) for x, y in segment.coords]


def visible_paint(regions, fitz, rotation, *, advisory=False):
    """Yield the original ink regions, minus later opaque paint."""
    from shapely import STRtree, box, get_num_coordinates, union_all

    # Keep references for one page only. Equal masks need just the last paint
    # position. A white background before the first mark has nothing to hide.
    ink = []
    prior_colors = set()
    unmerged_colors = set()
    has_strokes = False
    last_paint = defaultdict(dict)
    knockout_cache = OrderedDict()
    for region in regions:
        drawing, crop, contour = region
        white_fill = _opaque_white(drawing)
        white_stroke = white_pen(drawing)
        fill = drawing.get('fill')
        color = tuple(fill) if fill is not None else None
        # 同色半透明填充仍能被实色盖住。只有可合并的不透明填充共用可见外沿。
        tint = (not white_fill and drawing.get('type') in ('f', 'fs')
                and not drawing.get('_uncertain_opacity') and drawing.get('fill_opacity') == 1
                and color is not None and prior_colors
                and (has_strokes or color in unmerged_colors or len(prior_colors) > 1
                     or color not in prior_colors))
        if white_fill or white_stroke or tint:
            if ink:
                try:
                    if white_fill or tint:
                        owner = drawing.get('_white_scope'), color if tint else None
                        paints = _knockout_paints(drawing, fitz, rotation, crop, contour, knockout_cache, last_paint)
                        for paint in paints:
                            paint[owner] = len(ink)
                    if white_stroke:
                        for mask in _pen_masks(drawing, fitz, rotation, crop, contour):
                            last_paint[mask][drawing.get('_white_scope'), None] = len(ink)
                except ValueError as error:
                    if not advisory:
                        raise PdfNativeClipError('PDF 遮盖区域过于复杂，无法可靠提取裁线。') from error
                    # An unknown cover invalidates seam evidence below it.
                    ink.clear()
                    last_paint.clear()
                    knockout_cache.clear()
                    prior_colors.clear()
                    unmerged_colors.clear()
                    has_strokes = False
            if not tint and (drawing['type'] != 'fs' or (white_fill and white_stroke)):
                continue
        colors = _ink_colors(drawing)
        prior_colors.update(colors)
        if drawing.get('type') != 's' and mergeable_fill_color(drawing) is None:
            unmerged_colors.update(colors)
        has_strokes |= drawing.get('type') == 's' and bool(drawing.get('stroke_opacity'))
        ink.append(region)  # Keep the stroke of a fill-and-stroke operation.

    knockout_cache.clear()
    if not last_paint:
        yield from ink
        return
    # 排版叠印常把同一遮盖重画多次；空间索引和布尔运算只需同一份几何。
    masks = tuple(last_paint)
    has_tint = tuple(any(color is not None for _scope, color in paint) for paint in last_paint.values())
    paints = tuple(tuple(paint.items()) for paint in last_paint.values())
    last = max(position for paint in last_paint.values() for position in paint.values())
    tree = STRtree(masks)
    left, top, right, bottom = masks[0].bounds

    # 每个页面的精确回退共享额度，缓存命中不会重复计入。
    dense_edges_left = _MAX_PAGE_DENSE_MASK_EDGES

    @lru_cache(maxsize=64)
    def remaining(bounds, contour, hits, *, dense=False):
        """返回当前绘制的剩余可见面，几何预算不足时返回 False。"""
        nonlocal dense_edges_left
        from shapely.errors import GEOSException

        parts = [masks[i] for i in hits]
        cover_edges = sum(get_num_coordinates(part) - 1 for part in parts)
        limit = _MAX_MASK_OVERLAY_EDGES if dense else _MAX_CLIP_EDGES
        if cover_edges > limit:
            return False
        area = box(*bounds) if contour is None else contour
        try:
            if dense:
                from shapely import get_parts
                edges = cover_edges + get_num_coordinates(area)
                if edges > limit or edges > dense_edges_left:
                    return False
                dense_edges_left -= edges
                rings = [ring.coords for polygon in (*parts, *get_parts(area))
                         if polygon.geom_type == 'Polygon'
                         for ring in (polygon.exterior, *polygon.interiors)]
                _check_intersections(rings, _MAX_MASK_OVERLAY_CROSSINGS)
            mask = parts[0] if len(parts) == 1 else union_all(parts)
            result = area.difference(mask)
            return result if get_num_coordinates(result) <= limit + 1 else False
        except (GEOSException, ValueError):
            return False

    @lru_cache(maxsize=64)
    def ink_cover(hits):
        nonlocal dense_edges_left

        parts = [masks[i] for i in hits]
        edges = sum(get_num_coordinates(part) for part in parts)
        if edges > dense_edges_left:
            return None
        dense_edges_left -= edges
        return InkCover(parts)

    for index, region in enumerate(ink):
        if index >= last:
            yield region
            continue
        drawing, crop, contour = region
        # Horizontal and vertical segments have zero-area bounds. A Rect
        # intersection would discard both, so use an inclusive envelope query.
        rect = fitz.Rect(drawing['rect']) if drawing.get('rect') is not None else None
        if rect is not None and rotation is not None:
            rect = rect * rotation
        if rect is not None and '_ink_window' in drawing:
            radius = drawing['width'] / 2
            rect = fitz.Rect(rect.x0 - radius, rect.y0 - radius, rect.x1 + radius, rect.y1 + radius)
        bounds = rect if rect is not None else crop
        if len(masks) == 1:
            if bounds.x1 < left or bounds.x0 > right or bounds.y1 < top or bounds.y0 > bottom:
                yield region
                continue
            candidates = (0,)
        else:
            candidates = tree.query(box(*bounds))
        # Interior labels should not change an enclosing frame's clip or
        # exhaust the edge budget for a long diagonal or compound path.
        items = drawing.get('items', ())
        # A typical tiled sheet has four white strips around tens of
        # thousands of primitives. Use the cached mask for complex paths,
        # unless the envelope itself may exhaust the clip edge budget.
        # Refine simple frame candidates to keep inner labels off the frame.
        ink_colors = _ink_colors(drawing)
        groups = drawing.get('_paint_groups', ())
        merge_color = mergeable_fill_color(drawing)
        separate_ink = drawing.get('type') == 's' or merge_color is None or len(ink_colors) > 1

        def applies(i):
            return any(position > index and (scope is None or scope in groups)
                       and (color is None or separate_ink or color != merge_color)
                       for (scope, color), position in paints[i])

        candidates = tuple(i for i in candidates if applies(i))
        if not candidates:
            yield region
            continue
        # 大量低边数色块可以安全进入现有高边数回退。纯白遮盖保留原候选数约束。
        max_hits = (_MAX_MASK_OVERLAY_EDGES if any(has_tint[i] for i in candidates) else _MAX_CLIP_EDGES) // 3
        if (len(candidates) > _MAX_CLIP_EDGES // 4 or
                (len(items) <= 4 and (len(candidates) > 1 or (items and items[0][0] == 're')))):
            hits = _touching_masks(drawing, fitz, rotation, crop, contour, tree, applies, max_hits)
        else:
            hits = candidates
        if hits == ():
            yield region
            continue
        if drawing.get('type') == 'f' and hits:
            envelope = box(*bounds)
            if any(masks[i].covers(envelope) for i in hits):
                # 完全遮住的填充不会分隔两次同色绘制，但序号仍属于原画序。
                yield {**drawing, 'fill_opacity': 0}, crop, contour
                continue
        visible = remaining(tuple(crop), contour, hits) if hits is not None else False
        if visible is False and hits is candidates:
            # Even a few intersecting strips can create hundreds of holes
            # inside a bounding box without touching any plotted segment.
            hits = _touching_masks(drawing, fitz, rotation, crop, contour, tree, applies, max_hits)
            if hits == ():
                yield region
                continue
            if hits:
                visible = remaining(tuple(crop), contour, hits)
        if visible is False and hits:
            # 只有已根据实际笔迹筛过的遮盖才进入高边数回退。
            visible = remaining(tuple(crop), contour, hits, dense=True)
        if visible is False:
            if advisory:
                continue
            if hits and any(has_tint[i] for i in hits):
                cover = ink_cover(hits)
                if cover is not None:
                    yield {**drawing, '_ink_covers': (cover,)}, crop, contour
                    continue
            raise PdfNativeClipError('PDF 遮盖区域过于复杂，无法可靠提取裁线。请改用 PDF 纸张转换。')
        if not visible.is_empty:
            if drawing.get('type') == 'f' and len(items) == 1 and items[0][0] == 're':
                # 闭合可见面会保留相切边。异色矩形共边由后画色块决定，
                # 不重复输出旧填充完全共线的原边，描边仍走原有逻辑。
                bx0, by0, bx1, by1 = bounds
                edges = []
                for i in hits:
                    x0, y0, x1, y1 = masks[i].bounds
                    aligned = bx0 in (x0, x1) or bx1 in (x0, x1) or by0 in (y0, y1) or by1 in (y0, y1)
                    if aligned and any(color is not None and position > index
                                       and (scope is None or scope in groups)
                                       and (separate_ink or color != merge_color)
                                       for (scope, color), position in paints[i]):
                        overlap = envelope.boundary.intersection(masks[i].boundary)
                        if overlap.length > 0:
                            edges.append(overlap)
                if edges:
                    drawing = {**drawing, '_covered_fill_edges': edges[0] if len(edges) == 1 else union_all(edges)}
            yield drawing, crop, visible
        elif drawing.get('type') == 'f':
            yield {**drawing, 'fill_opacity': 0}, crop, contour
