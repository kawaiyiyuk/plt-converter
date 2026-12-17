"""多笔近接端点拼环：识别外壳只用于几何判断，导出仍用原始线段。"""
import math
from collections import ChainMap
from functools import cache
from shapely.geometry import LineString, Point, Polygon
from shapely.strtree import STRtree
from .closed_loop import bounds_of_points, interval_parts, polygon_coords
from .fragment_index import PathSpatialIndex, collect_region_fragments

JOINED_ISSUE = 'source_strokes_joined_for_recognition'
RECOVERED_OUTER_ISSUE = 'source_outer_boundary_recovered'


def _endpoints(paths, excluded_path_ids):
    endpoints = []
    for path in paths:
        if path['id'] in excluded_path_ids:
            continue
        points = path['points']
        if len(points) < 2 or points[0] == points[-1]:
            continue
        for side, point in (('start', points[0]), ('end', points[-1])):
            endpoints.append({'index': len(endpoints), 'path_id': path['id'], 'side': side,
                              'point': (float(point[0]), float(point[1]))})
    return endpoints


def _unique_endpoint_pairs(endpoints, tolerance):
    """只保留互为唯一近邻的跨笔画端点；遇第二个候选项立即判歧义。"""
    if not endpoints:
        return {}
    tree = STRtree([Point(item['point']) for item in endpoints])
    unique = {}
    for local_i, item in enumerate(endpoints):
        found = None
        ambiguous = False
        for raw_index in tree.query(Point(item['point']), predicate='dwithin', distance=tolerance):
            local_j = int(raw_index)
            if endpoints[local_j]['path_id'] == item['path_id']:
                continue
            if found is None:
                found = local_j
            elif local_j != found:
                ambiguous = True
                break
        unique[local_i] = None if ambiguous else found
    pairs = {}
    for local_i, candidate in unique.items():
        if candidate is not None and unique.get(candidate) == local_i:
            idx_a = endpoints[local_i]['index']
            idx_b = endpoints[candidate]['index']
            pairs[idx_a] = idx_b
            pairs[idx_b] = idx_a
    return pairs


def _tiered_endpoint_pairs(endpoints, tiers, epsilon):
    """按递增容差逐层锁定唯一跨笔画配对，避免较远相邻轮廓拆散近邻接缝。"""
    clean_tiers = []
    for tier in tiers:
        value = float(tier)
        if not clean_tiers or value > clean_tiers[-1]:
            clean_tiers.append(value)
    if not clean_tiers:
        return {}
    if len(clean_tiers) == 1:
        return _unique_endpoint_pairs(endpoints, clean_tiers[0] + epsilon)
    pairs = {}
    remaining = list(endpoints)
    for tier in clean_tiers:
        if len(remaining) < 2:
            break
        layer_pairs = _unique_endpoint_pairs(remaining, tier + epsilon)
        if layer_pairs:
            pairs.update(layer_pairs)
            matched = set(layer_pairs)
            remaining = [item for item in remaining if item['index'] not in matched]
    return pairs


def _rings_without_spurs(endpoints, pairs, tiers, epsilon):
    """Retain locked joins. A dangling pen stroke cannot take part in a ring.

    Look only at still-unmatched ends. Omit strokes whose opposite end has
    nowhere to go, then require the remaining joins to be mutually unique.
    No nearest-branch guesses, no new drawing strokes.
    """
    pending = [e for e in endpoints if e['index'] not in pairs]
    if len(pending) < 3:
        return
    points = [Point(e['point']) for e in pending]
    tree = STRtree(points)
    dangling = set()
    for item, point in zip(pending, points):
        nearby = tree.query(point, predicate='dwithin', distance=tiers[-1] + epsilon)
        if not any(pending[i]['path_id'] != item['path_id'] for i in nearby):
            dangling.add(item['path_id'])
    if not dangling:
        return
    additions = _tiered_endpoint_pairs(
        [item for item in pending if item['path_id'] not in dangling], tiers, epsilon)
    if not additions:
        return
    combined = {**pairs, **additions}
    graph, _ = _endpoint_graph(endpoints, combined)
    for component in _cycles(graph):
        if any(i in additions for i in component):
            yield component, combined


def _self_closing_chains(adjacency, endpoints, tolerance):
    """找出无分叉且首尾在容差内的多笔开链，供宽松模式局部闭合识别。"""
    seen = set()
    chains = []
    for start in sorted(adjacency):
        if start in seen:
            continue
        component = []
        stack = [start]
        seen.add(start)
        while stack:
            node = stack.pop()
            component.append(node)
            for neighbour in adjacency[node]:
                if neighbour not in seen:
                    seen.add(neighbour)
                    stack.append(neighbour)
        ends = [node for node in component if len(adjacency[node]) == 1]
        if len(component) >= 4 and len(ends) == 2 and all(len(adjacency[node]) in (1, 2) for node in component):
            a, b = ends[0], ends[1]
            if endpoints[a]['path_id'] != endpoints[b]['path_id'] and math.dist(endpoints[a]['point'], endpoints[b]['point']) <= tolerance:
                chains.append((component, a, b))
    return chains


def _near_endpoint_chains(endpoints, paths_by_id, tolerance, epsilon):
    """只补唯一链的闭合，以及有重合原线证据的共边。"""
    if not endpoints:
        return
    pairs = _unique_endpoint_pairs(endpoints, tolerance + epsilon)
    graph, path_ends = _endpoint_graph(endpoints, pairs)
    chains = _self_closing_chains(graph, endpoints, math.inf)
    other_chain_end = {i: j for _, a, b in chains for i, j in ((a, b), (b, a))}
    points = [Point(end['point']) for end in endpoints]
    tree = STRtree(points)

    @cache
    def neighbours(idx):
        return frozenset(map(int, tree.query(points[idx], predicate='dwithin', distance=tolerance + epsilon)))

    @cache
    def tangent(idx):
        endpoint = endpoints[idx]
        path = paths_by_id[endpoint['path_id']]['points']
        points_inward = iter(path) if endpoint['side'] == 'start' else reversed(path)
        origin = next(points_inward)
        for point in points_inward:
            length = math.dist(origin, point)
            if length > epsilon:
                return ((point[0] - origin[0]) / length, (point[1] - origin[1]) / length)
        return (0, 0)

    def equivalent_direction(left, right):
        ax, ay = tangent(left)
        bx, by = tangent(right)
        # 比较单位向量，原直线多一个共线点时方向应相同。
        return ax * bx + ay * by > 0 and abs(ax * by - ay * bx) <= 1e-9

    def matching_chain_ends(a, b):
        near_a, near_b = neighbours(a), neighbours(b)
        return {i for i in near_a if other_chain_end.get(i) in near_b} | {
            i for i in near_b if other_chain_end.get(i) in near_a
        }

    def supported_junction(a, b, supported):
        return all(idx in (a, b) or (idx in supported
                                   and (equivalent_direction(idx, a) or equivalent_direction(idx, b)))
                   for idx in neighbours(a) | neighbours(b))

    def shared_edge_between(a, b):
        near_b = neighbours(b)
        edges = []
        for first in neighbours(a):
            endpoint = endpoints[first]
            if first in (a, b) or first in pairs or endpoint['path_id'] == endpoints[b]['path_id']:
                continue
            last = path_ends[endpoint['path_id']]['end' if endpoint['side'] == 'start' else 'start']
            if last in pairs or last not in near_b or last in (a, b):
                continue
            edges.append((first, last))
        if len(edges) < 2:
            return None
        original = LineString(paths_by_id[endpoints[edges[0][0]]['path_id']]['points'])
        if any(not original.equals(LineString(paths_by_id[endpoints[first]['path_id']]['points']))
               for first, _ in edges[1:]):
            return None
        # 初段同向不能证明接合。竞争端点须属于同两端的整链，或整条重合的共边。
        supported = matching_chain_ends(a, b) | {end for pair in edges for end in pair}
        first, last = min(edges)
        if supported_junction(a, first, supported) and supported_junction(b, last, supported):
            return first, last
        return None

    for component, a, b in chains:
        if math.dist(endpoints[a]['point'], endpoints[b]['point']) <= tolerance + epsilon:
            if supported_junction(a, b, matching_chain_ends(a, b)):
                yield component, ChainMap({a: b, b: a}, pairs)
            continue
        edge = shared_edge_between(a, b)
        if edge is not None:
            first, last = edge
            yield component + [first, last], ChainMap({a: first, first: a, b: last, last: b}, pairs)


def _endpoint_graph(endpoints, pairs):
    path_ends = {}
    for item in endpoints:
        path_ends.setdefault(item['path_id'], {})[item['side']] = item['index']
    adjacency = {item['index']: [] for item in endpoints}
    for item in endpoints:
        sibling = path_ends[item['path_id']]['end' if item['side'] == 'start' else 'start']
        adjacency[item['index']].append(sibling)
    for first, second in pairs.items():
        if first < second:
            adjacency[first].append(second)
            adjacency[second].append(first)
    return adjacency, path_ends


def _cycles(adjacency):
    seen = set()
    cycles = []
    for start in sorted(adjacency):
        if start in seen:
            continue
        component = []
        stack = [start]
        seen.add(start)
        while stack:
            node = stack.pop()
            component.append(node)
            for neighbour in adjacency[node]:
                if neighbour not in seen:
                    seen.add(neighbour)
                    stack.append(neighbour)
        if len(component) >= 4 and all(len(adjacency[node]) == 2 for node in component):
            cycles.append(component)
    return cycles


def _walk_cycle(start, endpoints, pairs, path_ends):
    node = start
    ordered = []
    used = set()
    while True:
        item = endpoints[node]
        path_id = item['path_id']
        if path_id in used:
            return None
        used.add(path_id)
        sibling = path_ends[path_id]['end' if item['side'] == 'start' else 'start']
        ordered.append({'path_id': path_id, 'forward': item['side'] == 'start'})
        node = sibling
        next_node = pairs.get(node)
        if next_node is None:
            return None
        node = next_node
        if node == start:
            return ordered
        if len(ordered) > len(endpoints) // 2:
            return None


def _ring_for_cycle(ordered, paths_by_id):
    ring = []
    for step in ordered:
        points = paths_by_id[step['path_id']]['points']
        sequence = points if step['forward'] else list(reversed(points))
        ring.extend((float(point[0]), float(point[1])) for point in sequence)
    seams = []
    for index, step in enumerate(ordered):
        points = paths_by_id[step['path_id']]['points']
        exit_point = points[-1] if step['forward'] else points[0]
        following = ordered[(index + 1) % len(ordered)]
        next_points = paths_by_id[following['path_id']]['points']
        entry_point = next_points[0] if following['forward'] else next_points[-1]
        seams.append(math.dist(exit_point, entry_point))
    return ring, seams


def _order_overlapping_seams(ring, ordered, paths_by_id, seams, epsilon):
    """仅将识别环上相邻两笔的微小共线回折 A-B-C-D 排为 A-C-B-D。"""
    def strictly_inside(point, start, end):
        dx, dy = end[0] - start[0], end[1] - start[1]
        px, py = point[0] - start[0], point[1] - start[1]
        return (0 < dx * px + dy * py < dx * dx + dy * dy and
                abs(dx * py - dy * px) <= epsilon * math.hypot(dx, dy))

    # 只检查真正的换笔处。即使在自动模式，也不放宽重叠范围。
    result = list(ring)
    offset = 0
    for step, gap in zip(ordered, seams):
        offset += len(paths_by_id[step['path_id']]['points'])
        if not epsilon < gap <= 0.1 + epsilon:
            continue
        i, j = offset - 1, offset % len(ring)
        a, b, c, d = ring[i - 1], ring[i], ring[j], ring[j + 1]
        if strictly_inside(c, a, b) and strictly_inside(b, c, d):
            result[i], result[j] = c, b
    return result


def _dedupe_ring(ring, epsilon):
    result = []
    for point in ring:
        if not result or math.dist(point, result[-1]) > epsilon:
            result.append(point)
    if len(result) > 1 and math.dist(result[0], result[-1]) <= epsilon:
        result.pop()
    return result


def _inside_segment(point, start, end, tolerance):
    dx, dy = end[0] - start[0], end[1] - start[1]
    px, py = point[0] - start[0], point[1] - start[1]
    return (0 < dx * px + dy * py < dx * dx + dy * dy
            and abs(dx * py - dy * px) <= tolerance * math.hypot(dx, dy))


def _remove_retraced_marks(sequence, tolerance):
    """只剥离同点回程：原线的往返或量化后近共线的三笔折返。"""
    reduced = []
    removed = []
    for point in sequence:
        if reduced and point == reduced[-1]:
            continue
        if len(reduced) >= 2 and point == reduced[-2]:
            removed.append(LineString([*reduced[-2:], point]))
            reduced.pop()
        elif (len(reduced) >= 3 and point == reduced[-3]
              and _inside_segment(point, *reduced[-2:], tolerance)):
            removed.append(LineString([*reduced[-3:], point]))
            del reduced[-2:]
        else:
            reduced.append(point)
    return reduced, removed


def _short_overlap_junction(a, b, c, d, tolerance, epsilon):
    # A-B 与 C-D 至少有一个端点已落在另一笔上，交点来自原线。
    if not epsilon < math.dist(b, c) <= tolerance + epsilon:
        return None
    if _inside_segment(b, c, d, epsilon):
        return b
    if _inside_segment(c, a, b, epsilon):
        return c
    return None


def recover_source_shell(sequences, tolerance, epsilon):
    """建立用于选区的简单外壳，全量原线仍由成员 source refs 保留。"""
    parts = []
    removed = []
    for sequence in sequences:
        part, marks = _remove_retraced_marks(sequence, tolerance)
        if len(part) < 2:
            return None
        parts.append(part)
        removed.extend(marks)
    # 保留原笔画的局部换笔接点，只修已有短重叠。
    for i, part in enumerate(parts):
        following = parts[(i + 1) % len(parts)]
        if math.dist(part[-1], following[0]) > tolerance + epsilon:
            return None
        if len(parts) == 1:
            continue
        a, b = part[-2:]
        c, d = following[:2]
        point = _short_overlap_junction(a, b, c, d, tolerance, epsilon)
        if point is not None:
            part[-1] = following[0] = point
    combined, seam_marks = _remove_retraced_marks([point for part in parts for point in part], epsilon)
    removed.extend(seam_marks)
    ring = _dedupe_ring(combined, epsilon)
    if len(ring) < 3:
        return None
    polygon = Polygon(ring)
    if not polygon.is_valid:
        return None
    if removed:
        region = polygon.buffer(epsilon)
        if any(not region.covers(mark) for mark in removed):
            return None
    return polygon


def source_contour_fragments(paths, member_ids, polygon, epsilon, *, path_index=None):
    """单笔与多笔候选共用的源片段提取；只在成员笔画上取完整原段。"""
    index = path_index if path_index is not None else PathSpatialIndex(paths)
    return collect_region_fragments(index, member_ids, polygon, epsilon)


def recovered_contour_fragments(member_ids, polygon, epsilon, plotter_unit_mm, path_index):
    fragments = collect_region_fragments(path_index, member_ids, polygon, epsilon)
    # 有完整内段或重合边证据的路径若整体贴边，保留原线；不收进独立外部线。
    touched = {}
    for fragment in fragments:
        path_id = fragment['path_id']
        if path_id not in member_ids:
            whole_segment = fragment['t0'] == 0 and fragment['t1'] == 1
            touched[path_id] = touched.get(path_id, False) or whole_segment
    retained = set()
    band = None
    for path_id, whole_segment in touched.items():
        line = path_index.lines[path_index.path_index_by_id[path_id]]
        if polygon.covers(line):
            retained.add(path_id)
        elif whole_segment:
            if band is None:
                band = polygon.buffer(plotter_unit_mm + epsilon)
            if band.covers(line):
                retained.add(path_id)
    if not retained:
        return fragments
    return collect_region_fragments(path_index, member_ids | retained, polygon, epsilon)


def discover_multi_stroke_alternatives(paths, excluded_path_ids, epsilon, params, *, skip_identities=frozenset(), path_index=None):
    """返回 (候选, 多边形) 列表；不生成任何合成 path 或 fragment。"""
    tolerance = params['multi_stroke_join_tolerance_mm'] + epsilon
    tiers = params.get('multi_stroke_join_tiers_mm')
    allow_self_closing = bool(params.get('allow_self_closing_chains', False))
    paths_by_id = {path['id']: path for path in paths}
    path_order = {path['id']: index for index, path in enumerate(paths)}
    index = path_index if path_index is not None else PathSpatialIndex(paths)
    endpoints = _endpoints(paths, excluded_path_ids)
    pairs = _tiered_endpoint_pairs(endpoints, tiers, epsilon) if tiers else _unique_endpoint_pairs(endpoints, tolerance)
    adjacency, path_ends = _endpoint_graph(endpoints, pairs)
    tasks = [(component, pairs, 'paired') for component in _cycles(adjacency)]
    if allow_self_closing:
        tasks.extend((component, ChainMap({a: b, b: a}, pairs), 'chain')
                     for component, a, b in _self_closing_chains(adjacency, endpoints, tolerance))
        if tiers:
            tasks.extend((component, combined, 'branch')
                         for component, combined in _rings_without_spurs(endpoints, pairs, tiers, epsilon))
    alternatives = []
    used = set(skip_identities)
    for component, cycle_pairs, kind in tasks:
        ordered = _walk_cycle(min(component), endpoints, cycle_pairs, path_ends)
        if ordered is None or len(ordered) != len(component) // 2:
            continue
        member_ids = sorted(step['path_id'] for step in ordered)
        if len(member_ids) < 2 or len(set(member_ids)) != len(member_ids):
            continue
        if frozenset(member_ids) in used:
            continue
        raw_ring, seams = _ring_for_cycle(ordered, paths_by_id)
        if not seams:
            continue
        if kind == 'paired' and max(seams) <= epsilon:
            continue
        if any(seam > tolerance for seam in seams):
            continue
        ring = _dedupe_ring(raw_ring, epsilon)
        if len(ring) < 3:
            continue
        polygon = Polygon(ring)
        reordered_overlap = not polygon.is_valid
        if reordered_overlap:
            reordered = _order_overlapping_seams(raw_ring, ordered, paths_by_id, seams, epsilon)
            if reordered == raw_ring:
                continue
            ring = _dedupe_ring(reordered, epsilon)
            if len(ring) < 3:
                continue
            polygon = Polygon(ring)
            if not polygon.is_valid:
                continue
        if polygon.area < params['min_candidate_area_mm2']:
            continue
        used.add(frozenset(member_ids))
        prefix = 'SJ-branch-' if kind == 'branch' else 'SJ-'
        candidate = {'id': prefix + min(member_ids, key=path_order.__getitem__),
                     'status': 'independent_source_contour_needs_review',
                     'bounds': bounds_of_points(ring), 'outer': polygon_coords(polygon),
                     'fragments': source_contour_fragments(paths, set(member_ids), polygon, epsilon, path_index=index),
                     'source_closed_path_ids': member_ids, 'semantic_piece_verified': False,
                     'content_complete_for_region': True,
                     'issues': [{'code': JOINED_ISSUE, 'seam_count': len(seams),
                                 'max_seam_mm': max(seams)},
                                {'code': 'interior_geometry_may_include_other_real_pieces_or_sizes'},
                                {'code': 'not_semantic_piece_truth_no_exclusive_owner_assumed'}]}
        if reordered_overlap:
            candidate['issues'][0]['seam_overlap_reordered'] = True
        if kind == 'branch':
            candidate['issues'].insert(0, {'code': 'branch_ring_needs_review'})
        alternatives.append((candidate, polygon))
    return sorted(alternatives, key=lambda item: item[0]['id'])


def discover_recovered_outer_alternatives(paths, excluded_path_ids, epsilon, plotter_unit_mm, params, *,
                                          skip_identities, path_index):
    """自动模式补查严格局部接缝；首先锁定唯一的零距离配对。"""
    tolerance = params['multi_stroke_join_tolerance_mm']
    endpoints = _endpoints(paths, excluded_path_ids)
    paths_by_id = {path['id']: path for path in paths}
    path_order = {path['id']: i for i, path in enumerate(paths)}
    pairs = _tiered_endpoint_pairs(endpoints, (0.0, tolerance), epsilon)
    graph, path_ends = _endpoint_graph(endpoints, pairs)
    tasks = [(component, pairs) for component in _cycles(graph)]
    tasks.extend((component, ChainMap({a: b, b: a}, pairs))
                 for component, a, b in _self_closing_chains(graph, endpoints, tolerance + epsilon))
    tasks.extend(_near_endpoint_chains(endpoints, paths_by_id, tolerance, epsilon))
    used = set(skip_identities)
    recovered = []
    used_candidate_ids = set()
    for component, cycle_pairs in tasks:
        ordered = _walk_cycle(min(component), endpoints, cycle_pairs, path_ends)
        if ordered is None or len(ordered) != len(component) // 2:
            continue
        member_ids = [step['path_id'] for step in ordered]
        identity = frozenset(member_ids)
        if identity in used:
            continue
        sequences = []
        for step in ordered:
            points = paths_by_id[step['path_id']]['points']
            sequences.append(points if step['forward'] else points[::-1])
        polygon = recover_source_shell(sequences, tolerance, epsilon)
        if polygon is None or polygon.area < params['min_candidate_area_mm2']:
            continue
        seams = [math.dist(part[-1], sequences[(i + 1) % len(sequences)][0])
                 for i, part in enumerate(sequences)]
        candidate_id = 'SOR-' + min(member_ids, key=path_order.__getitem__)
        while candidate_id in used_candidate_ids:
            candidate_id += '-r'
        used_candidate_ids.add(candidate_id)
        candidate = {
            'id': candidate_id,
            'status': 'independent_source_contour_needs_review',
            'bounds': bounds_of_points(polygon.exterior.coords), 'outer': polygon_coords(polygon),
            'fragments': recovered_contour_fragments(identity, polygon, epsilon, plotter_unit_mm, path_index),
            'source_closed_path_ids': sorted(member_ids), 'semantic_piece_verified': False,
            'content_complete_for_region': True,
            'issues': [{'code': RECOVERED_OUTER_ISSUE},
                       {'code': JOINED_ISSUE, 'seam_count': len(seams), 'max_seam_mm': max(seams)},
                       {'code': 'interior_geometry_may_include_other_real_pieces_or_sizes'},
                       {'code': 'not_semantic_piece_truth_no_exclusive_owner_assumed'}],
        }
        used.add(identity)
        recovered.append((candidate, polygon))
    return recovered
