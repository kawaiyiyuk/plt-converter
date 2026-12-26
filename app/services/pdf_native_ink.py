"""保留原生剪裁后的可见笔画，不向用户裁边或白色遮挡区域扩线。"""


def paint_context(drawing, scopes, rotation, fitz):
    """透明组内先合成，再与外层叠加。保留发生遮挡的作用域。"""
    opaque = True
    group_ids = []
    for scope in scopes:
        if scope['type'] != 'group':
            continue
        mode = scope.get('blendmode')
        if mode == 'Normal' and scope.get('opacity') == 1:
            continue
        # Screen / Lighten 和纯白的合成结果仍为纯白，Multiply 等不能这样推断。
        if mode in ('Screen', 'Lighten') and scope.get('opacity') == 1:
            continue
        group_ids.append(id(scope))
        opaque = opaque and mode == 'Normal'
    if drawing.get('_uncertain_opacity'):
        drawing = {**drawing, '_paint_groups': tuple(group_ids)}
        if opaque:
            drawing['_white_scope'] = group_ids[-1] if group_ids else None
    if (drawing.get('type') in ('s', 'fs') and drawing.get('width', 0) > 0
            and drawing.get('stroke_opacity') and min(drawing.get('color') or (1,)) < 1):
        native = None
        for scope in scopes:
            if scope['type'] == 'clip':
                rect = fitz.Rect(scope['scissor'])
                native = rect if native is None else native & rect
        if native is not None:
            drawing = {**drawing, '_ink_window': native * rotation if rotation is not None else native}
    return drawing


def _flat_pen_fringe(drawing, item, rotation, fitz):
    """平行于矩形裁区的一条实笔浅弧，整条笔心在窗外，整条笔宽带伸入窗内。"""
    window = drawing['_ink_window']
    points = [fitz.Point(p) for p in item[1:]]
    from math import hypot
    from .pdf_to_plt import CROP_ROUNDING_PT, CURVE_ERROR_PT
    xx, xy, yx, yy, width = drawing['_fringe_pen']
    if rotation is not None:
        xx, xy, yx, yy = tuple(fitz.Matrix(xx, xy, yx, yy, 0, 0) * rotation)[:4]
        points = [p * rotation for p in points]
    a, b = points[0], points[-1]
    # 仅在等比变换下允许端点略有倾斜，斜切下仅处理共线的轴向笔画。
    uniform = xx * xy + yx * yy == 0 and hypot(xx, yx) == hypot(xy, yy)
    tolerance = CURVE_ERROR_PT if uniform and item[0] == 'c' else 0
    if abs(a.y - b.y) <= tolerance and abs(a.x - b.x) > tolerance:
        along, across = [p.x for p in points], [p.y for p in points]
        low, high, near, far = window.x0, window.x1, window.y0, window.y1
        normal = hypot(xy, yy)
    elif abs(a.x - b.x) <= tolerance and abs(a.y - b.y) > tolerance:
        along, across = [p.y for p in points], [p.x for p in points]
        low, high, near, far = window.y0, window.y1, window.x0, window.x1
        normal = hypot(xx, yx)
    else:
        return
    radius = normal * width / 2
    if radius <= 0 or xx * yy == xy * yx:
        return
    # 控制多边形限定整条曲线。禁止回折、端头碰窗、笔心入窗或在窗外只剩局部墨迹。
    if item[0] == 'c' and not (
            low <= min(along) < max(along) <= high and
            (along == sorted(along) or along == sorted(along, reverse=True))):
        return
    if max(across) - min(across) > min(2 * CURVE_ERROR_PT, radius / 4):
        return
    if not (near - radius < min(across) <= max(across) < near - CROP_ROUNDING_PT or
            far + CROP_ROUNDING_PT < min(across) <= max(across) < far + radius):
        return
    # 与直笔相同，沿整条弦一次计算可见笔宽中线，不逐小段补出伪端头。
    inverse = ~rotation if rotation is not None else None
    # 法向笔宽随斜切产生切向位移。先把窗口还原到笔段坐标，再把可见部分映回。
    shear = (xx * xy + yx * yy) / (normal * normal)
    polygon = None
    if shear:
        if min(across) != max(across):
            return
        from shapely import box
        from shapely.affinity import affine_transform
        if a.y == b.y:
            matrix = (1, -shear, 0, 1, shear * a.y, 0)
            def restore(p):
                return fitz.Point(p.x + shear * (p.y - a.y), p.y)
        else:
            matrix = (1, 0, -shear, 1, 0, shear * a.x)
            def restore(p):
                return fitz.Point(p.x, p.y + shear * (p.x - a.x))
        polygon = affine_transform(box(*window), matrix)
        window = fitz.Rect(polygon.bounds)
    for run in _pen_fringe(a, b, polygon, window, radius, fitz):
        if shear:
            run = [restore(p) for p in run]
        yield [p * inverse for p in run] if inverse is not None else run


def visible_pen_runs(paths, drawing, rotation, fitz, pen_paths=None):
    """保留笔心原线，按真实笔宽恢复被原生窗口截掉笔心的可见长段。"""
    from .pdf_to_plt import CROP_ROUNDING_PT

    window = drawing['_ink_window']
    radius = drawing['width'] / 2
    polygon = drawing.get('_ink_polygon')
    inverse = ~rotation if rotation is not None else None
    # 贝塞尔曲线已按真实剪裁交点加密，不能把离散后的每条弦当成独立直笔再延长。
    # 对能还原笔宽和裁区的实笔按原指令处理，其他路径仍仅恢复可确认的直段。
    straight = None
    extra_curves = None
    has_curves = any(item[0] == 'c' for item in drawing['items'])
    if has_curves and '_fringe_pen' in drawing and polygon is None:
        if drawing.get('dashes') not in (None, '', '[] 0'):
            # 按原虚线相位分好的落笔分别求交，点线的圆点轮廓不再补宽。
            for run in paths:
                yield run
                if len(run) == 2:
                    yield from _flat_pen_fringe(drawing, ('l', *run), rotation, fitz)
            return
        # 只有确有曲线需要恢复时才分开处理，其他图形的笔顺和提笔位置保持不变。
        extra_curves = (run for item in drawing['items'] if item[0] == 'c'
                        for run in _flat_pen_fringe(drawing, item, rotation, fitz))
        first_curve = next(extra_curves, None)
    if extra_curves is not None and first_curve is not None:
        from .pdf_to_plt import drawing_item_points
        yield from paths
        yield first_curve
        yield from extra_curves
        paths = ()
        pen_paths = (drawing_item_points(item, fitz) for item in drawing['items']
                     if item[0] in ('l', 'qu', 're'))
    elif has_curves:
        from shapely import LineString, STRtree
        from .pdf_to_plt import drawing_item_points
        lines = [LineString([tuple(p) for p in drawing_item_points(item, fitz)])
                 for item in drawing['items'] if item[0] in ('l', 'qu', 're')]
        if not lines:
            yield from paths
            return
        straight = STRtree(lines)
    if pen_paths is not None:
        yield from paths
    for points in paths if pen_paths is None else pen_paths:
        if pen_paths is None:
            yield points
        for start, end in zip(points, points[1:]):
            a, b = (start * rotation, end * rotation) if rotation is not None else (start, end)
            if polygon is None and '_fringe_pen' in drawing and (a.x == b.x or a.y == b.y):
                yield from _flat_pen_fringe(drawing, ('l', start, end), rotation, fitz)
                continue
            if polygon is None:
                if (window.x0 - CROP_ROUNDING_PT <= min(a.x, b.x)
                        and window.x1 + CROP_ROUNDING_PT >= max(a.x, b.x)
                        and window.y0 - CROP_ROUNDING_PT <= min(a.y, b.y)
                        and window.y1 + CROP_ROUNDING_PT >= max(a.y, b.y)):
                    continue
                if (max(a.x, b.x) <= window.x0 - radius or min(a.x, b.x) >= window.x1 + radius
                        or max(a.y, b.y) <= window.y0 - radius or min(a.y, b.y) >= window.y1 + radius):
                    continue
            if straight is not None:
                segment = LineString([tuple(start), tuple(end)])
                if not len(straight.query(segment, predicate='covered_by')):
                    continue
            for run in _pen_fringe(a, b, polygon, window, radius, fitz):
                yield [point * inverse for point in run] if inverse is not None else run


def _pen_fringe(a, b, polygon, window, radius, fitz):
    """在笔段局部坐标内，按裁切多边形顶点分段求可见笔宽的中线。"""
    import math
    from shapely import LineString, box, get_parts, get_coordinates
    from shapely.affinity import affine_transform
    from .pdf_to_plt import CROP_ROUNDING_PT

    length = math.hypot(b.x - a.x, b.y - a.y)
    if length <= CROP_ROUNDING_PT:
        return
    ux, uy = (b.x - a.x) / length, (b.y - a.y) / length
    if polygon is None:
        polygon = box(*window)
    else:
        line = LineString([tuple(a), tuple(b)])
        if polygon.covers(line) or line.distance(polygon) >= radius:
            return
        polygon = polygon.intersection(box(*window))
    local = affine_transform(polygon, (ux, uy, -uy, ux, -a.x * ux - a.y * uy, a.x * uy - a.y * ux))
    visible = local.intersection(box(0, -radius, length, radius))
    axis = LineString([(0, 0), (length, 0)])
    centered = visible.intersection(axis)
    if visible.area <= 0 or centered.length >= length - CROP_ROUNDING_PT:
        return

    def point(x, y):
        return fitz.Point(a.x + ux * x - uy * y, a.y + uy * x + ux * y)

    # 各段内部上下边皆为直线，用两处截面精确还原两端，避免顶点处相邻截面的干扰。
    for piece in get_parts(visible):
        if piece.area <= 0:
            continue
        cuts = sorted(set(get_coordinates(piece)[:, 0]) | set(get_coordinates(centered)[:, 0]))
        for left, right in zip(cuts, cuts[1:]):
            width = right - left
            if width <= CROP_ROUNDING_PT:
                continue
            def sections(x):
                vertical = LineString([(x, -radius), (x, radius)])
                return sorted((part.bounds[1], part.bounds[3]) for part in get_parts(piece.intersection(vertical))
                              if part.length > 0)
            first = sections(left + .25 * width)
            second = sections(left + .75 * width)
            for (low, high), (low2, high2) in zip(first, second):
                if min(low, low2) > CROP_ROUNDING_PT:
                    slope = low2 - low
                elif max(high, high2) < -CROP_ROUNDING_PT:
                    slope = high2 - high
                else:
                    continue
                # 不沿普通横穿裁边的短端头补画一条斜边。
                if abs(slope) * 2 > width or (width < radius and abs(slope) > CROP_ROUNDING_PT):
                    continue
                y1, y2 = (low + high) / 2, (low2 + high2) / 2
                start_y, end_y = 1.5 * y1 - .5 * y2, 1.5 * y2 - .5 * y1
                # 重新接回可见笔心时在同一个横截面会合，不能留下半个笔宽的断口。
                if 0 < left and min(abs(1.5 * low - .5 * low2), abs(1.5 * high - .5 * high2)) < 1e-7:
                    start_y = 0
                if right < length and min(abs(1.5 * low2 - .5 * low), abs(1.5 * high2 - .5 * high)) < 1e-7:
                    end_y = 0
                yield [point(left, start_y), point(right, end_y)]
