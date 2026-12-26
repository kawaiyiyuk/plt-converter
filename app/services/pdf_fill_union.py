"""把连续、同色的不透明填充还原为共同的可见外沿和孔边。"""
from collections import defaultdict
import math

from .pdf_clip_contours import rotated_area
from .pdf_fill_geometry import _MAX_EDGES, _check_intersections, fill_area
from .pdf_paint_visibility import mergeable_fill_color
from .pdf_plot_paths import _MERGED_BOUNDARY_EPS, clip_refiner, has_ink
from .pdf_to_plt import PdfNativeClipError


# 按包围盒建连通组时限制候选对数量，避免密集叠加耗尽内存。
_MAX_CANDIDATE_PAIRS = 400_000
# 每个填充连通组最多为这些绘制位置建立裁剪索引，每个位置最多三份几何。
_MAX_GEOMETRY_CACHE_REGIONS = 4096
_COMPLEX_FILL = 'PDF 相交填充区域过于复杂，无法可靠提取裁线。请改用 PDF 纸张转换。'


def _fill_key(region):
    """返回可安全合并的颜色和可见范围，其他绘制操作返回 None。"""
    drawing = region[0]
    color = mergeable_fill_color(drawing)
    return None if color is None else (color, drawing.get('_paint_groups', ()), drawing.get('_ink_covers', ()))


def _components(positions, fitz):
    """用未旋转的保守包围盒找到可能共享边界的填充组。"""
    from shapely import STRtree, box

    by_bounds = defaultdict(list)
    for position, drawing in positions:
        bounds = drawing.get('rect')
        if bounds is None:
            continue
        rect = fitz.Rect(bounds).normalize()
        if not rect.is_empty and not rect.is_infinite:
            by_bounds[tuple(rect)].append(position)
    if not by_bounds:
        return
    boxes = [box(*bounds) for bounds in by_bounds]
    root = list(range(len(boxes)))

    def find(index):
        """沿已连接包围盒查找组头，并压缩经过的父节点。"""
        while root[index] != index:
            root[index] = root[root[index]]
            index = root[index]
        return index

    if len(boxes) > 1:
        tree = STRtree(boxes)
        remaining = _MAX_CANDIDATE_PAIRS
        chunk = min(512, max(1, 250_000 // len(boxes)))
        for offset in range(0, len(boxes), chunk):
            left, right = tree.query(boxes[offset:offset + chunk])
            unique = left + offset < right
            indices = zip(left[unique] + offset, right[unique])
            remaining -= int(unique.sum())
            if remaining < 0:
                raise PdfNativeClipError(_COMPLEX_FILL)
            for a, b in indices:
                root[find(b)] = find(a)
    groups = defaultdict(list)
    for i, group in enumerate(by_bounds.values()):
        groups[find(i)].extend(group)
    for group in groups.values():
        if len(group) > 1:
            yield sorted(group)


def _stroke_replacements(group, positions, boundaries, fitz):
    """在原位置保留描边，并提供已输出的附近轮廓用于去重。"""
    from shapely import STRtree, box, linestrings

    strokes = [i for i in positions if has_ink(group[i][0], 'color')]
    if not strokes:
        return
    points = [[fitz.Point(x, y) for x, y in line.coords] for line in boundaries]
    index = None
    if len(strokes) > 1 and sum(map(len, points)) > 512:
        # 大连通区域可能有很多小描边，按局部边查询免去反复扫描整圈。
        edges = [edge for line in boundaries for edge in zip(line.coords, line.coords[1:])]
        index = STRtree(linestrings(edges))
    cache = {}
    for i in strokes:
        drawing, crop, contour = group[i]
        nearby = points
        if index is not None:
            bounds = tuple(fitz.Rect(drawing['rect']).normalize())
            if bounds not in cache:
                hits = index.query(box(*bounds), predicate='intersects')
                cache[bounds] = [[fitz.Point(x, y) for x, y in line.coords] for line in index.geometries[hits]]
            nearby = cache[bounds]
        stroke = {**drawing, 'type': 's', 'fill': None, '_union_stroke_outlines': nearby}
        yield i, (stroke, crop, contour)


class _InterveningFills:
    """Index opaque paint only for components that actually share a same-color border."""
    def __init__(self, group, fitz, rotation):
        from shapely import STRtree, box

        self.group = group
        self.fitz = fitz
        self.inverse = ~rotation if rotation is not None else None
        shapes = [(position, fitz.Rect(region[0]['rect']).normalize(), key[:2])
                  for position, region in enumerate(group)
                  if (key := _fill_key(region)) is not None and region[0].get('rect') is not None]
        self.positions = [(position, key) for position, _bounds, key in shapes]
        self.tree = STRtree([box(*bounds) for _position, bounds, _key in shapes])
        self.areas = {}
        self.pairs_left = _MAX_CANDIDATE_PAIRS
        self.edges_left = _MAX_EDGES

    def _area(self, position):
        from shapely import box, get_num_coordinates

        if position not in self.areas:
            drawing, crop, contour = self.group[position]
            window = box(*crop)
            if contour is not None:
                window = window.intersection(contour)
            window = rotated_area(window, self.inverse)
            area = fill_area(drawing, self.fitz, precise=True).intersection(window)
            self.edges_left -= get_num_coordinates(area)
            if self.edges_left < 0:
                raise PdfNativeClipError(_COMPLEX_FILL)
            self.areas[position] = area
        return self.areas[position]

    def for_component(self, positions, key):
        from shapely import box, union_all

        covered = {}
        for position in positions[:-1]:
            if positions[-1] - position < 2:
                continue
            drawing = self.group[position][0]
            bounds = self.fitz.Rect(drawing['rect']).normalize()
            nearby = self.tree.query(box(*bounds))
            self.pairs_left -= len(nearby)
            if self.pairs_left < 0:
                raise PdfNativeClipError(_COMPLEX_FILL)
            intervening = [self._area(index) for hit in nearby for index, owner in (self.positions[hit],)
                           if position < index < positions[-1] and owner != key[:2]]
            if intervening:
                covered[position] = intervening[0] if len(intervening) == 1 else union_all(intervening)
        return covered


def _component_geometry(group, positions, fitz, rotation, mixed_clips, covered):
    """以未旋转坐标计算填充面，按各自裁剪求可见面和原生边。"""
    import shapely
    from shapely import MultiPolygon, box, get_num_coordinates, get_parts

    exact_match = getattr(shapely, 'equals_identical', None)
    use_geometry_keys = exact_match is not None and len(positions) <= _MAX_GEOMETRY_CACHE_REGIONS
    # 仅在当前连通组内复用编号。组里的输入和遮挡表持有几何对象，地址不会复用。
    geometry_keys, geometry_buckets = {}, {}

    def geometry_key(geometry):
        """为类型、坐标及顺序完全相同的裁剪几何复用编号。"""
        if geometry is None:
            return None
        identity = id(geometry)
        if identity in geometry_keys:
            return geometry_keys[identity]
        # 散列仅用于缩小比较范围。直接精确比较可省去逐个包装多部件下的子几何。
        bucket = geometry_buckets.setdefault(hash(geometry), [])
        for representative, key in bucket:
            if type(geometry) is type(representative) and exact_match(geometry, representative):
                break
        else:
            key = len(geometry_keys)
            bucket.append((geometry, key))
        geometry_keys[identity] = key
        return key

    clips, inputs = {}, {}
    shapes = []
    edges = 0
    for i in positions:
        drawing, crop, contour = group[i]
        covers = drawing.get('_ink_covers', ())
        occlusion = covered.get(i)
        covered_edges = drawing.get('_covered_fill_edges')
        if use_geometry_keys:
            clip_key = (tuple(crop), geometry_key(contour), covers,
                        geometry_key(occlusion), geometry_key(covered_edges))
        else:
            clip_key = tuple(crop), contour, covers, occlusion, covered_edges
        if clip_key not in clips:
            clip = None
            refine_contour = contour
            if mixed_clips:
                inverse = ~rotation if rotation is not None else None
                clip = rotated_area(box(*crop) if contour is None else contour.intersection(box(*crop)), inverse)
                if occlusion is not None:
                    # 异色在原轮廓内部也能遮住旧填充面。交界只从可见原边输出。
                    clip = clip.difference(occlusion)
                    refine_contour = rotated_area(clip, rotation)
            clips[clip_key] = (clip, clip_refiner(crop, rotation, refine_contour, fitz, covers))
        clip, refine = clips[clip_key]
        # 重复的纸样填充常见于拼版或 Illustrator 的导出。
        items = drawing.get('_fill_items', drawing['items'])
        key = (tuple(items), bool(drawing.get('even_odd')), clip_key)
        if key not in inputs:
            area = fill_area({**drawing, '_curve_refine': refine}, fitz)
            visible = area
            native = None
            if clip is not None and not clip.covers(area):
                visible = area.intersection(clip)
                if visible.geom_type == 'GeometryCollection':
                    visible = MultiPolygon([part for part in get_parts(visible) if part.area > 0])
                native = area.boundary.intersection(clip)
            if covered_edges is not None:
                inverse = ~rotation if rotation is not None else None
                original_edges = area.boundary if native is None else native
                native = original_edges.difference(rotated_area(covered_edges, inverse))
            if visible.area > 0:
                edges += get_num_coordinates(visible)
                if native is not None:
                    edges += get_num_coordinates(native)
                if edges > _MAX_EDGES:
                    raise PdfNativeClipError(_COMPLEX_FILL)
            inputs[key] = (visible, native)
        visible, _ = inputs[key]
        if visible.area > 0:
            shapes.append(i)
    return shapes, list(inputs.values())


def _region_replacements(group, key, positions, fitz, rotation, intervening):
    """合并可见填充面，并仅输出沿原填充边的轮廓。"""
    from shapely import MultiLineString, get_num_coordinates, get_parts, line_merge, snap, union_all
    from shapely.errors import GEOSException

    _, crop, contour = group[positions[0]]
    try:
        covered = intervening.for_component(positions, key) if intervening is not None else {}
        mixed_clips = (bool(covered)
                       or any(group[i][0].get('_covered_fill_edges') is not None for i in positions)
                       or any(group[i][1:] != (crop, contour) for i in positions[1:]))
        positions, geometries = _component_geometry(group, positions, fitz, rotation, mixed_clips, covered)
        if len(positions) < 2:
            return {}
        painted = list(dict.fromkeys(area for area, _ in geometries if area.area > 0))
        if len(painted) > 1 and sum(get_num_coordinates(area) for area in painted) > 512:
            rings = [ring.coords for area in painted for polygon in get_parts(area)
                     for ring in (polygon.exterior, *polygon.interiors)]
            _check_intersections(rings)
        merged = union_all(painted) if len(painted) > 1 else painted[0]
        if get_num_coordinates(merged) > _MAX_EDGES:
            raise PdfNativeClipError(_COMPLEX_FILL)
        boundary = merged.boundary
        if mixed_clips:
            crop = fitz.Rect(crop)
            for i in positions:
                crop.include_rect(group[i][1])
            contour = None
            if any(native is not None for area, native in geometries if area.area > 0):
                # 裁框限定墨迹的可见范围，沿裁框新增的边不能当作原裁线。
                visible_edges = [part for area, native in geometries if area.area > 0
                                 for part in get_parts(area.boundary if native is None else native)
                                 if not part.is_empty and part.geom_type in ('LineString', 'LinearRing')]
                original = MultiLineString(visible_edges)
                boundary = line_merge(snap(original, boundary, _MERGED_BOUNDARY_EPS).intersection(boundary))
        linework = [line for line in get_parts(boundary) if not line.is_empty]
        if sum(get_num_coordinates(line) for line in linework) > _MAX_EDGES:
            raise PdfNativeClipError(_COMPLEX_FILL)
        paths = [[fitz.Point(x, y) for x, y in line.coords] for line in linework]
        replacements = {i: [] for i in positions}
        covers = tuple(dict.fromkeys(cover for i in positions for cover in group[i][0].get('_ink_covers', ())))
        replacements[positions[0]].append(({'_merged_fill_paths': paths, '_ink_covers': covers}, crop, contour))
        for i, stroke_region in _stroke_replacements(group, positions, linework, fitz):
            replacements[i].append(stroke_region)
        return replacements
    except PdfNativeClipError:
        raise
    except (GEOSException, OverflowError, TypeError, ValueError) as error:
        raise PdfNativeClipError(_COMPLEX_FILL) from error


def _merge_group(group, fitz, rotation):
    """同一绘制段中的各颜色独立并面，保留原位置上各自的描边。"""
    by_color = defaultdict(list)
    for i, region in enumerate(group):
        key = _fill_key(region)
        if key is not None:
            by_color[key].append((i, region[0]))
    intervening = None
    replacements = {}
    for key, positions in by_color.items():
        if len(positions) < 2:
            continue
        for component in _components(positions, fitz):
            component.sort()
            if intervening is None and len(by_color) > 1 and component[-1] - component[0] > 1:
                intervening = _InterveningFills(group, fitz, rotation)
            replacements.update(_region_replacements(group, key, component, fitz, rotation, intervening))
    for i, region in enumerate(group):
        yield from replacements.get(i, (region,))


def merge_fill_regions(regions, fitz, rotation, *, page=None):
    """接收已处理裁剪和遮盖的三元组，输出同格式的绘制区域。"""
    group = []
    next_seqno = span = None
    paint_log = text_opacity = None

    def gap_is_clear(seqno):
        """只跨过能证明对此前填充无影响的隐藏绘制。"""
        nonlocal paint_log, text_opacity
        if seqno is None or seqno < next_seqno:
            return False
        if seqno == next_seqno:
            return True
        if page is None or span is None or not hasattr(page, 'get_bboxlog'):
            return False
        if paint_log is None:
            paint_log = page.get_bboxlog()
        if seqno > len(paint_log):
            return False
        for index in range(next_seqno, seqno):
            kind, (left, top, right, bottom) = paint_log[index][:2]
            if kind == 'ignore-text':
                continue
            if all(math.isfinite(n) for n in (left, top, right, bottom)) and (
                    right < span.x0 or left > span.x1 or bottom < span.y0 or top > span.y1):
                continue
            if kind in ('fill-text', 'stroke-text') and hasattr(page, 'get_texttrace'):
                if text_opacity is None:
                    text_opacity = {}
                    for text in page.get_texttrace():
                        position = text['seqno']
                        text_opacity[position] = max(text_opacity.get(position, 0), text.get('opacity', 1))
                if text_opacity.get(index) == 0:
                    continue
            return False
        return True

    for region in regions:
        drawing = region[0]
        fill_key = _fill_key(region)
        seqno = drawing.get('seqno')
        kind = drawing['type']
        known = not drawing.get('_uncertain_opacity')
        invisible = (known and kind in ('f', 'fs', 's')
                     and (kind == 's' or drawing.get('fill_opacity') == 0)
                     and (kind == 'f' or drawing.get('stroke_opacity') == 0))
        harmless = invisible or (kind == 's' and known)
        if group and ((fill_key is None and not harmless) or not gap_is_clear(seqno)):
            yield from _merge_group(group, fitz, rotation)
            group = []
        if invisible:
            if group:
                next_seqno = seqno + (2 if kind == 'fs' else 1)
            continue
        if not group and (fill_key is None or seqno is None):
            yield region
            continue
        if not group:
            span = fitz.Rect()
        if fill_key is not None and span is not None:
            bounds = drawing.get('rect')
            if bounds is None:
                span = None
            else:
                span.include_rect(fitz.Rect(bounds).normalize())
        group.append(region)
        next_seqno = seqno + (2 if kind == 'fs' else 1)
    if group:
        yield from _merge_group(group, fitz, rotation)
