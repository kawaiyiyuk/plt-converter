"""用当前片内原线证据找回越界的原始笔画。"""

from collections import defaultdict
from dataclasses import dataclass
import math

from shapely import STRtree
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import substring

# 按纸样毫米限定证据范围。只有带成对箭翼的原始箭轴使用独立的尺度。
_MIN_INSIDE_MM = .25
_NUMERIC_EPSILON_MM = 1e-7
_COMPACT_LENGTH_MM = 28
_COMPACT_SPAN_MM = 15
_COMPACT_REACH_MM = 6
_LOCAL_STROKE_GAP_MM = 3.3
_CONTACT_MM = .10
_ARROW_MAX_SHAFT_MM = 240
_ARROW_MAX_REACH_MM = 35
_ARROW_MAX_ARM_MM = 26
# 密集端点无法证明唯一箭翼组合，同时限制配对开销。
_MAX_WING_ARM_CANDIDATES = 24
_MAX_WING_CONTACTS = 96


@dataclass(frozen=True)
class _Stroke:
    """仅用于分析，认领返回原路径 ID 和现有原线区间。"""

    id: str
    order: int
    line: LineString
    style: tuple

    @property
    def is_compact(self):
        x0, y0, x1, y1 = self.line.bounds
        return self.line.length <= _COMPACT_LENGTH_MM and max(x1 - x0, y1 - y0) <= _COMPACT_SPAN_MM


def _style(path):
    """以笔号、笔宽和线型校验独立笔画的连接。"""
    ids = path.get('segment_style_ids')
    arguments = (set(ids) if ids is not None else
                 {style.get('lt_argument', '') for style in path.get('segment_styles', ())})
    return path.get('pen'), path.get('line_width_units'), frozenset(arguments)


def _selected_runs(line, fragments):
    """把已选原线区间换算为沿原路径的连续长度，重叠区间只算一次。"""
    offsets = [0.]
    points = list(line.coords)
    for a, b in zip(points, points[1:]):
        offsets.append(offsets[-1] + math.dist(a, b))
    intervals = []
    for f in fragments:
        index = f['segment_index']
        start, end = offsets[index:index + 2]
        intervals.append((start + (end - start) * f['t0'], start + (end - start) * f['t1']))
    runs = []
    for start, end in sorted(intervals):
        if runs and start <= runs[-1][1] + 1e-8:
            runs[-1] = (runs[-1][0], max(runs[-1][1], end))
        elif end > start:
            runs.append((start, end))
    return runs


def _longest_line(geometry):
    """从相交结果取最长连续线段，排除接触点与分离的短段叠加。"""
    if geometry.geom_type == 'LineString':
        return geometry.length
    return max((_longest_line(part) for part in getattr(geometry, 'geoms', ())), default=0.)


def _inside_support(stroke, runs, polygon, boundary):
    """已选片内部分须具有连续实线，合组继承的圈外区间和贴边线不作支持。"""
    support = 0.
    for start, end in runs:
        if end - start < _MIN_INSIDE_MM:
            continue
        selected = substring(stroke.line, start, end)
        inner = selected.intersection(polygon).difference(boundary)
        support = max(support, _longest_line(inner))
    return support


def _boundary_notch(stroke, polygon, boundary):
    """双端准确接到同一条边，尖端和两翼确实在裁片外的小 V 口。"""
    line = stroke.line
    if len(line.coords) != 3 or line.length > 14:
        return False
    first, tip, last = line.coords
    width = math.dist(first, last)
    if not 1 <= width <= 8:
        return False
    end_a, end_b = Point(first), Point(last)
    if max(boundary.distance(end_a), boundary.distance(end_b)) > _NUMERIC_EPSILON_MM:
        return False
    base = LineString([first, last])
    vertex = Point(tip)
    if not (.25 <= base.project(vertex) / width <= .75 and .6 <= base.distance(vertex) <= 5):
        return False
    if not boundary.buffer(_NUMERIC_EPSILON_MM).covers(base):
        return False
    return line.intersection(polygon).length <= _NUMERIC_EPSILON_MM


def _arm_angle(tip, end, axis):
    """计算翼沿轴指向片内的有符号夹角，与全图旋转无关。"""
    x, y = end[0] - tip[0], end[1] - tip[1]
    length = math.hypot(x, y)
    if not 4 <= length <= _ARROW_MAX_ARM_MM:
        return None
    along = x * axis[0] + y * axis[1]
    across = y * axis[0] - x * axis[1]
    angle = math.degrees(math.atan2(across, along))
    return (angle, length) if 8 <= abs(angle) <= 60 else None


def _arrow_head(tip, other, shaft, wings, wing_index):
    """查找唯一对称翼组合，并保留可供单翼规则检查的候选。"""
    x, y = tip
    length = math.dist(tip, other)
    axis = ((other[0] - x) / length, (other[1] - y) / length)
    arms = []
    contacts = wing_index.query(box(x - _CONTACT_MM, y - _CONTACT_MM,
                                    x + _CONTACT_MM, y + _CONTACT_MM))
    if len(contacts) > _MAX_WING_CONTACTS:
        return None, []
    for index in contacts:
        stroke = wings[index]
        if stroke.id == shaft.id or stroke.style != shaft.style:
            continue
        points = list(stroke.line.coords)
        if len(points) == 2 and math.dist(points[-1], tip) <= _CONTACT_MM:
            points.reverse()
        if len(points) == 2 and math.dist(points[0], tip) <= _CONTACT_MM:
            endpoints = [points[1]]
        elif len(points) == 3 and math.dist(points[1], tip) <= _CONTACT_MM:
            endpoints = [points[0], points[2]]
        else:
            continue
        matches = [_arm_angle(tip, end, axis) for end in endpoints]
        if all(matches):
            arms.extend((stroke.id, angle, arm_length, len(endpoints))
                        for angle, arm_length in matches)
            if len(arms) > _MAX_WING_ARM_CANDIDATES:
                return None, []
    pairs = set()
    for left_id, left_angle, left_length, left_count in arms:
        if left_angle < 17:
            continue
        for right_id, right_angle, right_length, right_count in arms:
            if right_angle > -17 or abs(left_angle + right_angle) > 12:
                continue
            if max(left_length, right_length) > 1.35 * min(left_length, right_length):
                continue
            if left_id == right_id or left_count == right_count == 1:
                pairs.add(frozenset((left_id, right_id)))
                if len(pairs) > 1:
                    return None, []
    return next(iter(pairs), frozenset()), [arm[:3] for arm in arms if arm[3] == 1]


def _single_arrow_head(tip, other, shaft, arms, lookup, refs, polygon, boundary):
    """单翼需有相邻落笔、共尖端、片内独立支撑和更短的轴越界。"""
    remote = Point(other)
    if (len(arms) != 1 or polygon.covers(Point(tip)) or not polygon.contains(remote)
            or boundary.distance(remote) < 1.5):
        return None
    pid, angle, arm_length = arms[0]
    arm = lookup[pid]
    if (abs(angle) > 25 or arm_length > 9 or abs(arm.order - shaft.order) != 1
            or pid not in refs):
        return None
    arm_support = _inside_support(arm, _selected_runs(arm.line, refs[pid]), polygon, boundary)
    return (arm, angle) if arm_support >= max(.75, .25 * arm_length) else None


def _small_arrow_note(tip, other, shaft, arm, angle, order_lookup, polygon):
    """同笔原稿上一两笔中的小字，须在尖端投影附近且与箭翼同侧。"""
    axis_length = math.dist(tip, other)
    axis = ((other[0] - tip[0]) / axis_length, (other[1] - tip[1]) / axis_length)
    candidates = set()
    for index in (min(shaft.order, arm.order) - 1, max(shaft.order, arm.order) + 1):
        note = order_lookup.get(index)
        if (note is None or note.style != shaft.style or not 4 <= len(note.line.coords) <= 12
                or note.line.length > 10 or note.line.intersects(polygon)):
            continue
        offsets = [(p[0] - tip[0], p[1] - tip[1]) for p in note.line.coords]
        along = [x * axis[0] + y * axis[1] for x, y in offsets]
        lateral = [math.copysign(1, angle) * (y * axis[0] - x * axis[1]) for x, y in offsets]
        if (max(map(abs, along)) <= 1.6 and .45 <= min(lateral) <= 2.2
                and max(lateral) <= 3.6 and max(along) - min(along) >= .6
                and max(lateral) - min(lateral) >= .6):
            candidates.add(note.id)
    return candidates if len(candidates) == 1 else set()


def _arrow_strokes(shaft, refs, polygon, boundary, reach, wings, lookup, wing_index, order_lookup):
    """只有轴的真实已选片内部分与可复核的箭翼同时成立才恢复箭头。"""
    line = shaft.line
    if line.length < 22 or line.length > 1.0001 * math.dist(line.coords[0], line.coords[-1]):
        return set(), set()
    if not reach.covers(line):
        return set(), set()
    support = _inside_support(shaft, _selected_runs(line, refs[shaft.id]), polygon, boundary)
    outside = line.difference(polygon).length
    if support < max(12, .35 * line.length) or outside > 60:
        return set(), set()
    first, last = line.coords[0], line.coords[-1]
    start, start_arms = _arrow_head(first, last, shaft, wings, wing_index)
    end, end_arms = _arrow_head(last, first, shaft, wings, wing_index)
    if start is None or end is None:
        return set(), set()
    heads = start | end
    if heads:
        # 单端箭头的远端必须已在片内，避免把另一头的长线也带入。
        if bool(start) != bool(end):
            remote = Point(last if start else first)
            if not polygon.contains(remote) or boundary.distance(remote) < 3:
                return set(), set()
        if not all(reach.covers(lookup[pid].line) for pid in heads):
            return set(), set()
        return {shaft.id, *heads}, set()
    if not .1 < outside <= 3.5 or support < .88 * line.length:
        return set(), set()
    for tip, other, arms in ((first, last, start_arms), (last, first, end_arms)):
        proof = _single_arrow_head(tip, other, shaft, arms, lookup, refs, polygon, boundary)
        if proof:
            arm, angle = proof
            return {shaft.id, arm.id}, _small_arrow_note(tip, other, shaft, arm, angle, order_lookup, polygon)
    return set(), set()


def _compact_neighbors(stroke, order_lookup, support, gap):
    """只检查原件前后各六笔，再校验线型和几何邻域。"""
    for order in range(stroke.order - 6, stroke.order + 7):
        other = order_lookup.get(order)
        if (other is not None and other.id != stroke.id and other.id in support
                and other.style == stroke.style and other.line.distance(stroke.line) <= gap):
            yield other


def crossing_mark_paths(paths, groups, protected_ids, *, conflicts=None):
    """返回各裁片可额外带入的完整原路径 ID，坐标和已有原线引用不改动。

    groups 传入已归并的主片与已有原线区间。短笔画须有实际片内支持，
    箭翼或间断字笔须能追溯到这种支持，外凸刀口须在同一边上有两个真实接点。
    任何其他主片的实质交叠会阻止归属。
    """
    if not groups or not paths:
        return {}
    protected = set(protected_ids)
    protected.update(pid for group in groups for pid in group.get('source_closed_path_ids', ()))
    strokes = []
    for order, path in enumerate(paths):
        if path['id'] in protected or len(path['points']) < 2:
            continue
        line = LineString(path['points'])
        if .12 <= line.length <= _ARROW_MAX_SHAFT_MM:
            strokes.append(_Stroke(path['id'], order, line, _style(path)))
    if not strokes:
        return {}
    lookup = {stroke.id: stroke for stroke in strokes}
    order_lookup = {stroke.order: stroke for stroke in strokes}
    tree = STRtree([stroke.line for stroke in strokes])
    wings, contacts = [], []
    for stroke in strokes:
        if not 4 <= stroke.line.length <= 2 * _ARROW_MAX_ARM_MM:
            continue
        points = list(stroke.line.coords)
        if len(points) not in (2, 3):
            continue
        tips = points if len(points) == 2 else points[1:2]
        for tip in tips:
            wings.append(stroke)
            contacts.append(Point(tip))
    wing_index = STRtree(contacts)
    group_polygons = [Polygon(group['outer']) for group in groups]
    if not all(polygon.is_valid and not polygon.is_empty for polygon in group_polygons):
        return {}
    piece_index = STRtree(group_polygons)

    # 已有其他主片明确引用，或笔画实际进入了其他主片，均保留现有区间。
    assigned = defaultdict(set)
    refs_by_group = []
    for owner, group in enumerate(groups):
        refs = defaultdict(list)
        for fragment in group['fragments']:
            pid = fragment['path_id']
            if pid in lookup:
                refs[pid].append(fragment)
                if fragment['t1'] - fragment['t0'] > _NUMERIC_EPSILON_MM:
                    assigned[pid].add(owner)
        refs_by_group.append(refs)

    def uncontested(stroke, owner):
        owners = assigned.get(stroke.id, ())
        if len(owners) > 1 or (owners and owner not in owners):
            return False
        if conflicts and conflicts(groups[owner], group_polygons[owner], stroke.line):
            return False
        return not any(index != owner
                       and stroke.line.intersection(group_polygons[index]).length > _NUMERIC_EPSILON_MM
                       for index in piece_index.query(stroke.line))

    claims = defaultdict(set)
    for owner, (group, polygon) in enumerate(zip(groups, group_polygons)):
        refs = refs_by_group[owner]
        boundary = polygon.boundary
        # 只对轮廓附近的短路径求交。片内邻笔用于确认跨边文字。
        reach = polygon.buffer(_COMPACT_REACH_MM)
        band = boundary.buffer(_COMPACT_REACH_MM)
        arrow_reach = None
        paths_with_inside = set()
        crossing = {}
        compact_outside = []
        recovered = set()
        x0, y0, x1, y1 = polygon.bounds
        for idx in tree.query(box(x0 - _COMPACT_REACH_MM, y0 - _COMPACT_REACH_MM,
                                  x1 + _COMPACT_REACH_MM, y1 + _COMPACT_REACH_MM)):
            stroke = strokes[idx]
            line = stroke.line
            if stroke.is_compact:
                if not band.intersects(line) or not reach.covers(line):
                    continue
                if not uncontested(stroke, owner):
                    continue
                if polygon.covers(line):
                    if stroke.id in refs and not boundary.intersects(line):
                        paths_with_inside.add(stroke.id)
                    continue
                compact_outside.append(stroke)
                if _boundary_notch(stroke, polygon, boundary):
                    recovered.add(stroke.id)
                if stroke.id in refs:
                    runs = _selected_runs(line, refs[stroke.id])
                    support = _inside_support(stroke, runs, polygon, boundary)
                    if support >= _MIN_INSIDE_MM:
                        paths_with_inside.add(stroke.id)
                        crossing[stroke.id] = support
                continue
            if stroke.id not in refs or line.length < 22:
                continue
            if not boundary.intersects(line) and all(
                    boundary.distance(Point(point)) > _ARROW_MAX_ARM_MM
                    for point in (line.coords[0], line.coords[-1])):
                continue
            if not uncontested(stroke, owner):
                continue
            if arrow_reach is None:
                arrow_reach = polygon.buffer(_ARROW_MAX_REACH_MM)
            arrow, notes = _arrow_strokes(stroke, refs, polygon, boundary, arrow_reach,
                                          wings, lookup, wing_index, order_lookup)
            if all(uncontested(lookup[pid], owner) for pid in arrow):
                recovered.update(arrow)
                recovered.update(pid for pid in notes if uncontested(lookup[pid], owner))

        for stroke in compact_outside:
            support = crossing.get(stroke.id, 0.)
            if (support >= max(.45, .40 * stroke.line.length) or
                    support >= 2.5 or
                    (support >= .95 and stroke.line.length <= 6 and len(stroke.line.coords) >= 3) or
                    (support >= _MIN_INSIDE_MM and
                     any(_compact_neighbors(stroke, order_lookup, paths_with_inside, _LOCAL_STROKE_GAP_MM)))):
                recovered.add(stroke.id)

        # 无片内片段的字笔须由至少两条已有局部实线支持，避免只因贴着外框而带入。
        companions = set()
        for stroke in compact_outside:
            if stroke.id in recovered or stroke.line.length > 10:
                continue
            nearby = list(_compact_neighbors(stroke, order_lookup, paths_with_inside, _LOCAL_STROKE_GAP_MM))
            if len(nearby) >= 2 and any(other.id in crossing for other in nearby):
                companions.add(stroke.id)
        for stroke in compact_outside:
            if stroke.id in recovered or stroke.line.length > 8:
                continue
            # 只跟随上一步确认的直接接笔，不递归沿文字串或其他轮廓扩展。
            if any(_compact_neighbors(stroke, order_lookup, companions, _CONTACT_MM)):
                recovered.add(stroke.id)
        recovered.update(companions)

        for pid in recovered:
            stroke = lookup[pid]
            runs = _selected_runs(stroke.line, refs.get(pid, ()))
            if not (len(runs) == 1 and runs[0][0] <= 1e-8 and runs[0][1] >= stroke.line.length - 1e-8):
                claims[pid].add(group['id'])

    result = defaultdict(set)
    for path_id, owners in claims.items():
        if len(owners) == 1:
            result[next(iter(owners))].add(path_id)
    return dict(result)
