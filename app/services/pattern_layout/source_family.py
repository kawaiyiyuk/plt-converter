"""追加可独立保存的原线组合。已有裁片、轮廓、摆放和原件均不改写。"""
from collections import defaultdict
from itertools import combinations

from shapely import STRtree
from shapely.geometry import LineString, Polygon

from .closed_loop import merge_intervals


PRIMARY = {'closed_shell', 'multi_path_closed_shell_needs_review'}
ALTERNATIVE = 'independent_source_contour_needs_review'


def _shared_ink(large, small):
    """两圈必须共同引用一组完整内部笔画。仅共享轮廓或一个接点不能说明同片。"""
    boundary = set(large['source_closed_path_ids']) | set(small['source_closed_path_ids'])
    def strokes(candidate):
        return {(f['path_id'], f['segment_index']) for f in candidate['fragments']
                if f['path_id'] not in boundary and f['t0'] == 0 and f['t1'] == 1}
    inside = strokes(small)
    common = inside & strokes(large)
    return (len(common) >= 8 and len(common) >= .9 * len(inside)
            and len({path for path, _ in common}) >= 3)


def _uncontested(large, small, overlap, candidates):
    """新并入的部分不能穿进另一片，也不能把另一片的独立外框当成标注。"""
    used = {f['path_id'] for f in small['fragments']}
    for other in candidates:
        if other is large or other is small or len(other.get('outer') or ()) < 4:
            continue
        if used.intersection(other.get('source_closed_path_ids', ())):
            return False
        if not overlap.is_empty:
            neighbour = Polygon(other['outer'])
            if not neighbour.is_valid or overlap.intersection(neighbour).area > 1e-8:
                return False
    return True


def source_families(candidates, neighbours_index=None):
    """只接受一对一近包含且共用边线或真实闭环的组合。竞争轮廓保留给人工判断。"""
    eligible = []
    for p in candidates:
        if (p['status'] not in PRIMARY or not p.get('source_closed_path_ids')
                or len(p.get('outer') or ()) < 4):
            continue
        poly = Polygon(p['outer'])
        if poly.is_valid and poly.area > 0:
            eligible.append((p, poly, poly.area, poly.bounds))
    eligible.sort(key=lambda row: -row[2])
    neighbours = defaultdict(set)
    matches = {}
    for (large, outer, area, a), (small, inner, size, b) in combinations(eligible, 2):
        if size < .5 * area or any(a[i] > b[i]+6 or b[i+2] > a[i+2]+6 for i in (0, 1)):
            continue
        if outer.intersection(inner).area < size * .995:
            continue
        left, right = large['id'], small['id']
        # 有第三个近似尺码时，即使只有一对共享文字，也不自动吃掉其中的一片。
        neighbours[left].add(right)
        neighbours[right].add(left)
        if size >= .999 * area or set(large.get('text_ids', ())) != set(small.get('text_ids', ())):
            continue
        if not _shared_ink(large, small):
            continue
        shared = set(large['source_closed_path_ids']).intersection(small['source_closed_path_ids'])
        # 独立闭合笔画还需有实质贴边，避免合并内含的小裁片、套码或图框。
        if not shared and inner.boundary.intersection(outer.boundary.buffer(.05)).length < .1 * inner.length:
            continue
        if not outer.buffer(6).covers(inner):
            continue
        protrusion = inner.difference(outer)
        if neighbours_index and neighbours_index.conflicts(large, outer, protrusion, small):
            continue
        if _uncontested(large, small, protrusion, candidates):
            matches[left] = right
    return {a:b for a,b in matches.items() if len(neighbours[a]) == len(neighbours[b]) == 1}


def union_fragments(path_map, fragments, complete):
    """沿原始落笔顺序合并同一源段上的区间。保留不同原笔、断口、笔号和线型。"""
    ranges = defaultdict(list)
    for f in fragments:
        ranges[f['path_id'], f['segment_index']].append((f['t0'], f['t1']))
    for pid in complete:
        points = path_map[pid][1]['points']
        for i, (a, b) in enumerate(zip(points, points[1:])):
            if a != b:
                ranges[pid, i] = [(0., 1.)]
    result = []
    for pid, i in sorted(ranges, key=lambda key: (path_map[key[0]][0], key[1])):
        path = path_map[pid][1]
        a, b = path['points'][i:i+2]
        def point(t):
            return [x + t*(y-x) for x,y in zip(a,b)]
        for lo, hi in merge_intervals(ranges[pid, i], eps=0):
            if hi > lo:
                result.append(dict(path_id=pid, segment_index=i, t0=lo, t1=hi,
                                   a=point(lo), b=point(hi), style=path['segment_styles'][i]))
    return result


def _restored_groups(candidates, groups):
    """为自动找回的独立外圈核对越界笔画。互相竞争的备选不能互相提供证据。"""
    options = [p for p in candidates if p['status'] == ALTERNATIVE and p.get('outer')
               and any(i['code'] in ('source_outer_boundary_recovered', 'relaxed_stroke_join_needs_review')
                       for i in p.get('issues', ()))]
    if not options:
        return [], []
    shapes = [(p, Polygon(p['outer'])) for p in options]
    shapes = [(p, shape) for p, shape in shapes if shape.is_valid and shape.area > 0]
    kept = [(p, shape) for p, shape in shapes
            if all(other is p or not shape.intersects(poly) or shape.intersection(poly).area < 1e-8
                   for other, poly in shapes)]
    if not kept:
        return [], []
    # 该片完整覆盖的小片与它表示同一位置。其余主片仍作为邻片参与排除。
    context = []
    for group in groups:
        boundary = Polygon(group['outer'])
        if not any(ring.covers(boundary) for p, ring in kept):
            context.append(group)
    return [p for p, ring in kept], context


class _NeighbourIndex:
    """主片与找回的备选统一做邻片保护，箭轴、箭翼和内圈在认领之前检查。"""
    def __init__(self, candidates, paths=(), protected=()):
        self.polygons = []
        self.owners = []
        self.nearby = {}
        for p in candidates:
            if p['status'] not in PRIMARY | {ALTERNATIVE} or len(p.get('outer') or ()) < 4:
                continue
            poly = Polygon(p['outer'])
            if poly.is_valid and poly.area > 0:
                self.polygons.append(poly)
                self.owners.append(p)
        self.index = STRtree(self.polygons)
        # 未闭合的邻片没有候选身份。长笔自身可以阻止越界延伸，不能据此生成新轮廓。
        self.open_lines = []
        for p in paths:
            if p['id'] in protected or len(p['points']) < 2:
                continue
            line = LineString(p['points'])
            if line.length >= 15:
                self.open_lines.append(line)
        self.open_index = STRtree(self.open_lines) if self.open_lines else None

    def conflicts(self, owner, region, geometry, inner=None):
        if geometry.is_empty:
            return False
        if self.open_index is not None and not region.covers(geometry):
            for i in self.open_index.query(geometry, predicate='crosses'):
                if region.intersection(self.open_lines[i]).length <= 1e-8:
                    return True
        for i in self.index.query(geometry, predicate='intersects'):
            other = self.polygons[i]
            candidate = self.owners[i]
            if candidate['id'] == owner['id'] or candidate is inner:
                continue
            pair = owner['id'], inner and inner['id'], int(i)
            if pair not in self.nearby:
                # 仅放行同源轮廓、完全在本片内部的轮廓及明显更大的包围框。
                # 仅依靠两块面积相近不能证明它们来自同一片。
                paths = set(candidate.get('source_closed_path_ids', ()))
                owned = set(owner.get('source_closed_path_ids', ()))
                if inner:
                    owned.update(inner.get('source_closed_path_ids', ()))
                same = (paths and paths <= owned
                        and region.intersection(other).area >= .995*min(region.area, other.area))
                frame = (other.area >= 2*region.area and other.area >= .9*other.envelope.area
                         and other.buffer(.05 + 1e-8).covers(region))
                self.nearby[pair] = not (same or frame or region.covers(other))
            if self.nearby[pair] and geometry.intersection(other).length > 1e-8:
                return True
        return False


def add_source_choices(result):
    """仅自动识别后追加。预算不足时不改变既有识别与选片结果。"""
    from .crossing_marks import crossing_mark_paths

    candidates = result['pieces']
    paths = result['paths']
    count = sum(len(p.get('fragments', ())) for p in candidates)
    vertices = sum(len(p.get('outer') or ()) for p in candidates)
    if len(candidates) >= 400 or count >= 120000 or vertices >= 30000:
        return
    main = {p['id']: p for p in candidates if p['status'] in PRIMARY and p.get('outer')}
    protected = {pid for p in candidates + result.get('auxiliary', [])
                 for pid in p.get('source_closed_path_ids', ())}
    neighbours = _NeighbourIndex(candidates, paths, protected)
    pairs = source_families(main.values(), neighbours)
    nested = set(pairs.values())
    groups = []
    path_map = {p['id']:(i,p) for i,p in enumerate(paths)}
    for key, p in main.items():
        if key in nested:
            continue
        if key in pairs:
            inner = main[pairs[key]]
            p = dict(p, fragments=union_fragments(path_map, p['fragments'] + inner['fragments'], set()),
                     source_closed_path_ids=sorted(set(p['source_closed_path_ids']+inner['source_closed_path_ids'])))
        groups.append(p)
    marks = crossing_mark_paths(paths, groups, protected, conflicts=neighbours.conflicts)
    restored, context = _restored_groups(candidates, groups)
    if restored:
        extra = crossing_mark_paths(paths, restored + context, protected, conflicts=neighbours.conflicts)
        for candidate in restored:
            key = candidate['id']
            if key in extra:
                marks[key] = extra[key]
                groups.append(candidate)
    for group in groups:
        key = group['id']
        complete = marks.get(key, set()) - protected
        if key not in pairs and not complete:
            continue
        merged = group['fragments']
        if complete:
            merged = union_fragments(path_map, merged, complete)
        # 保留原裁片轮廓。越界箭头属于墨迹，不能改写裁边或伪造外接矩形。
        choice = dict(id='SF-'+key, parent_candidate_id=key, status=ALTERNATIVE,
                      outer=group['outer'], bounds=group['bounds'], fragments=merged,
                      source_closed_path_ids=group.get('source_closed_path_ids', []),
                      text_ids=group.get('text_ids', []), semantic_piece_verified=False,
                      issues=list(group.get('issues', ())))
        if key in pairs:
            choice['inner_candidate_id'] = pairs[key]
            choice['issues'].append({'code':'source_nested_ink_combined'})
        if complete:
            choice['issues'].append({'code':'source_crossing_mark_retained'})
        count += len(merged)
        vertices += len(choice['outer'])
        if len(candidates) >= 400 or count > 120000 or vertices > 30000:
            break
        candidates.append(choice)
