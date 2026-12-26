"""仅在分支和墨迹同时可核对时恢复局部的深色交点。"""

import math


def recover_junctions(dark, box, width, height, solid_run, dark_mask, scan):
    """返回原坐标的骨架线；遇到读不清的实心区域返回 None。

    dark 是本连通域的可见深墨，box 是调用方已找到的实心矩形。
    其它实心区域也逐一核对，不能用本连通域另一处闭环替代。
    与原描线入口兼容，墨迹可见性已经由 dark_mask 核验。
    """
    from shapely import LineString, polygonize

    from .pdf_mixed_visibility import _ink_bounds, _skeleton_paths, _thin

    left, top, right, bottom = _ink_bounds(dark, width)
    if len(dark) * 4 >= (right - left) * (bottom - top):
        return None
    if max(box[2] - box[0], box[3] - box[1]) > 3 * solid_run:
        return None
    cores = _solid_cores(dark, width, height, solid_run)
    if not cores:
        return None

    skeleton = _thin(dark.copy(), width, height, solid_run)
    if not skeleton:
        return None
    graph = _ink_graph(skeleton, width, height)
    paths = list(_skeleton_paths(skeleton, width, height, dark_mask, solid_run))
    lines = [LineString(path) for path in paths]
    closed = any(
        min(polygon.bounds[2] - polygon.bounds[0], polygon.bounds[3] - polygon.bounds[1]) >= 8 * solid_run
        and polygon.area >= (12 * solid_run) ** 2
        for polygon in polygonize(lines).geoms
    )
    reversed_skeleton = None
    modified = False
    for core in cores:
        verified = _confirm_junction(core, graph, lines, dark, width, height, solid_run) if closed else None
        if verified is None:
            # 不强配相交的各路笔画。原笔迹在两个细化方向下均有局部证据时，
            # 才允许保留完整的可见分支；不生成连接线段。
            if reversed_skeleton is None:
                last = width * height - 1
                reverse = _thin({last - k for k in dark}, width, height, solid_run)
                if not reverse:
                    return None
                reversed_skeleton = {last - k for k in reverse}
            if not _stable_crossing(core, graph, reversed_skeleton, dark, width, height, solid_run):
                return None
            continue
        original, measured = verified
        if original != measured:
            skeleton.difference_update(original)
            skeleton.update(measured)
            modified = True
    return list(_skeleton_paths(skeleton, width, height, dark_mask, solid_run)) if modified else paths


def _solid_cores(dark, width, height, run):
    """把相接的实心方窗归到同一处，避免只认第一个方窗。"""
    from .pdf_mixed_visibility import _adjacent, _ink_bounds

    rows = {}
    for index in dark:
        y, x = divmod(index, width)
        rows[y] = rows.get(y, 0) | (1 << x)
    # 行首位标记连续 run+1 个深墨像素的起点。
    starts = {}
    for y, row in rows.items():
        start = row
        for offset in range(1, run + 1):
            start &= row >> offset
            if not start:
                break
        if start:
            starts[y] = start
    covered = {}
    for y, start in starts.items():
        square = start
        for offset in range(1, run + 1):
            square &= starts.get(y + offset, 0)
            if not square:
                break
        if square:
            stripe = square
            for offset in range(1, run + 1):
                stripe |= square << offset
            for row in range(y, y + run + 1):
                covered[row] = covered.get(row, 0) | stripe
    if sum(row.bit_count() for row in covered.values()) > 24 * run * run:
        return ()
    pixels = set()
    for y, row in covered.items():
        while row:
            first = row & -row
            pixels.add(y * width + first.bit_length() - 1)
            row ^= first
    cores = []
    while pixels:
        seed = pixels.pop()
        region = [seed]
        for index in region:
            for neighbor in _adjacent(index, width, height):
                if neighbor in pixels:
                    pixels.remove(neighbor)
                    region.append(neighbor)
        bounds = _ink_bounds(region, width)
        if max(bounds[2] - bounds[0], bounds[3] - bounds[1]) > 3 * run:
            return ()
        cores.append(bounds)
    return cores


def _ink_graph(skeleton, width, height):
    """沿用现有描线的邻接规则，避免为拐点再添对角短路。"""
    return {index: _ink_neighbors(index, skeleton, width, height) for index in skeleton}


def _ink_neighbors(index, skeleton, width, height):
    from .pdf_mixed_visibility import _adjacent

    adjacent = _adjacent(index, width, height)
    return [
        other for i, other in enumerate(adjacent)
        if other in skeleton and (
            i % 2 == 0 or (adjacent[i - 1] not in skeleton and adjacent[(i + 1) % 8] not in skeleton)
        )
    ]


def _xy(index, width):
    return index % width, index // width


def _confirm_junction(core, graph, lines, dark, width, height, run):
    """检查墨核内是单一的分支树，且与外围各路中心线相符。"""
    from shapely import LineString, box as pixel_box, hausdorff_distance, union_all

    left, top, right, bottom = core
    interior = {index for index in graph if left <= index % width < right and top <= index // width < bottom}
    exits = [(index, other) for index in interior for other in graph[index] if other not in interior]
    if len(exits) not in (3, 4) or not _branch_tree(interior, graph, exits):
        return None
    arms = [_measured_arm(graph, inside, outside, interior, width, run) for inside, outside in exits]
    if not all(arms):
        return None
    region = pixel_box(left - 0.5, top - 0.5, right - 0.5, bottom - 0.5)
    junctions = [_xy(index, width) for index in interior if len(graph[index]) >= 3]
    matched = _guides(arms, junctions, region, run)
    if not matched:
        return None
    guides, exits_by_guide = matched
    # 由 96 dpi 下 run=8 按比例得到约 0.90 mm，给 PLT 取整留余量。
    inside_lines = union_all([line.intersection(region) for line in lines if line.intersects(region)])
    centered = True
    meeting = None
    if len(arms) == 3:
        # 分别按两侧实测方向核对交点。合并方向可能把斜支附近的拐角推偏。
        third = exits_by_guide[2]
        locations = [_line_cross(side, third) for side in exits_by_guide[:2]]
        if any(point is None or math.dist(point, guides[1][1]) > .38 * run for point in locations):
            return None
        from shapely import Point
        if (math.dist(*locations) > .4 * run or not all(region.covers(Point(q)) for q in locations)):
            return None
        meeting = tuple((x + y) / 2 for x, y in zip(*locations))
        # 折角两侧的直线可能并非严格对向。以独立测得的共同交点
        # 验证每一路，不能拿跨过整个墨核的一根长弦当作裁线。
        guides = [(arm[1], meeting) for arm in exits_by_guide]
        centered = all(math.dist(point, junctions[0]) <= .25 * run for point in locations)
    expected = union_all([LineString(pair) for pair in guides]).intersection(region)
    if centered and not inside_lines.is_empty and hausdorff_distance(inside_lines, expected, densify=0.25) <= 0.41 * run:
        return interior, interior
    if len(arms) != 3:
        return None
    measured = _measured_replacement(exits_by_guide, meeting, region, dark, width, run)
    if not measured:
        return None
    nearby = {
        index for index in graph
        if index not in interior and left - 1 <= index % width <= right and top - 1 <= index // width <= bottom
    }
    ink = measured | nearby
    updated = {index: _ink_neighbors(index, ink, width, height) for index in measured}
    new_exits = [(index, other) for index in measured for other in updated[index] if other not in measured]
    if sorted(other for _, other in exits) != sorted(other for _, other in new_exits):
        return None
    return (interior, measured) if _branch_tree(measured, updated, new_exits) else None


def _branch_tree(interior, graph, exits):
    """保留每个可见出口，拒绝内部死路或闭环被当成单个交点。"""
    if any(len(graph[index]) < 2 for index in interior):
        return False
    if sum(len(graph[index]) for index in interior) - len(exits) != 2 * (len(interior) - 1):
        return False
    seen = {exits[0][0]}
    pending = list(seen)
    for index in pending:
        for other in graph[index]:
            if other in interior and other not in seen:
                seen.add(other)
                pending.append(other)
    return len(seen) == len(interior)


def _measured_replacement(arms, cross, region, dark, width, run):
    """沿可测的两条近直方向限位，所有替代像素必须仍在可见深墨上。"""
    from shapely import LineString, Point

    if cross is None or not region.covers(Point(cross)):
        return None
    meeting = tuple(round(value) for value in cross)
    measured = set()
    for start, far in arms:
        guide = LineString((far, meeting))
        if guide.distance(Point(start)) > max(1.1, 0.19 * run):
            return None
        x, y = start
        dx, dy = meeting[0] - x, meeting[1] - y
        steps = max(abs(dx), abs(dy))
        for step in range(1, steps + 1):
            px, py = round(x + step * dx / steps), round(y + step * dy / steps)
            index = py * width + px
            if index not in dark or not region.covers(Point(px, py)):
                return None
            measured.add(index)
    return measured




def _measured_arm(graph, previous, current, interior, width, run):
    """从每个出墨核位置沿原像素量取一段独立、近直的细线。"""
    from shapely import LineString, Point

    points = [_xy(current, width)]
    for _ in range(run):
        others = [other for other in graph[current] if other != previous]
        if len(others) != 1 or others[0] in interior:
            break
        previous, current = current, others[0]
        points.append(_xy(current, width))
    length = math.dist(points[0], points[-1])
    if length < 0.48 * run:
        return None
    line = LineString((points[0], points[-1]))
    if any(line.distance(Point(point)) > max(1.25, 0.17 * run) for point in points[1:-1]):
        return None
    return points[0], points[-1]


def _line_cross(first, second):
    """两路近直趋势的交点。近平行时缺少可辨交点。"""
    (x, y), (tx, ty) = first
    (u, v), (su, sv) = second
    dx, dy, ex, ey = tx - x, ty - y, su - u, sv - v
    cross = dx * ey - dy * ex
    if abs(cross) < 0.35 * math.hypot(dx, dy) * math.hypot(ex, ey):
        return None
    ratio = ((u - x) * ey - (v - y) * ex) / cross
    return x + ratio * dx, y + ratio * dy


def _is_through(arm, other, run):
    """贯穿墨核的方向由两侧共同测得，拒绝将折角当直线。"""
    from shapely import LineString, Point

    start, far = arm
    end, other_far = other
    if math.dist(far, other_far) <= math.dist(start, end):
        return False
    line = LineString((far, other_far))
    return all(line.distance(Point(point)) <= max(1.1, 0.19 * run) for point in (start, end))


def _guides(arms, junctions, region, run):
    """给三路或四路交点找唯一的外围走向，走向只供验证。"""
    from shapely import LineString, Point

    matches = []
    for i, first in enumerate(arms[:-1]):
        for j in range(i + 1, len(arms)):
            opposite = arms[j]
            leftover = [arm for n, arm in enumerate(arms) if n not in (i, j)]
            if len(leftover) == 2 and i != 0:
                continue
            if not _is_through(first, opposite, run):
                continue
            trunk = first[1], opposite[1]
            if len(leftover) == 2:
                if not _is_through(*leftover, run):
                    continue
                branch = leftover[0][1], leftover[1][1]
                cross = _line_cross(trunk, branch)
                if cross is None or not region.covers(Point(cross)):
                    continue
                if not all(LineString(pair).distance(Point(cross)) <= 0.01 for pair in (trunk, branch)):
                    continue
            else:
                start, far = leftover[0]
                if len(junctions) != 1:
                    continue
                cross = _line_cross(trunk, (start, far))
                if cross is None or not region.covers(Point(cross)):
                    continue
                branch = far, cross
                if math.dist(cross, far) <= math.dist(start, far):
                    continue
                if LineString(branch).distance(Point(start)) > 0.19 * run:
                    continue
            matches.append(([trunk, branch], [first, opposite, *leftover]))
    return matches[0] if len(matches) == 1 else None

def _stable_crossing(core, graph, reverse, ink, width, height, run):
    """验证多路交汇点，而不臆测每一笔应穿过的方向。"""
    from shapely import STRtree, points
    from .pdf_mixed_visibility import _adjacent

    left, top, right, bottom = core
    if max(right - left, bottom - top) > 2 * run:
        return False
    region = {y * width + x for y in range(top, bottom) for x in range(left, right)}
    inside = region.intersection(graph)
    exits = {q for k in inside for q in graph[k] if q not in region}
    if not 4 <= len(exits) <= 8 or not any(len(graph[k]) >= 3 for k in inside):
        return False
    if any(len(graph[k]) == 1 for k in inside):
        return False
    # 不重新描画墨核。检验反向细化是否给出相同位置，并核对外侧可见笔宽
    # 能否解释全部深墨；两项阈值均低于 1 mm，预留输出量化误差。
    patch = {y * width + x for y in range(max(0, top - run), min(height, bottom + run))
             for x in range(max(0, left - run), min(width, right + run))}
    outside = [k for k in patch.intersection(graph) - inside if len(graph[k]) == 2]
    if len(outside) < run:
        return False
    def distances(source, target):
        if not source or not target:
            return [float('inf')]
        tree = STRtree(points([_xy(k, width) for k in target]))
        return tree.query_nearest(points([_xy(k, width) for k in source]),
                                  return_distance=True, all_matches=False)[1]

    reverse_graph = _ink_graph(patch.intersection(reverse), width, height)
    if any(len(reverse_graph[k]) == 1 for k in region.intersection(reverse_graph)):
        return False
    tolerance = .38 * run
    if max(distances(inside, patch.intersection(reverse))) > tolerance:
        return False
    if max(distances(region.intersection(reverse), patch.intersection(graph))) > tolerance:
        return False
    white = {j for k in patch.intersection(ink) for j in _adjacent(k, width, height)
             if j >= 0 and j not in ink}
    if not white:
        return False
    radii = sorted(distances(outside, white))
    radius = min(radii[int(.9 * len(radii))], .65 * run)
    return max(distances(region.intersection(ink), patch.intersection(graph))) <= radius + tolerance
