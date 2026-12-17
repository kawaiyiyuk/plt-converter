"""Source-referenced experimental candidates and strict PLT fragment export.

Geometry is evidence, never a claim that a closed contour is a sewing piece.
The independent contour alternatives deliberately retain interior ambiguity.
"""
import copy
import hashlib
import math
from shapely.geometry import LineString, Polygon, Point
from shapely import make_valid, prepare
from shapely.ops import unary_union
from .pattern_layout.parse_source import layout_parse_flags, parse
from .pattern_layout.closed_loop import build_geometry, interval_parts, bounds_of_points, PARAMS
from .pattern_layout.fragment_index import PathSpatialIndex
from .pattern_layout.independent_shells import report_progress
from .pattern_layout.near_closed_strokes import (
    RECOVERED_OUTER_ISSUE, discover_multi_stroke_alternatives,
    discover_recovered_outer_alternatives, recover_source_shell, recovered_contour_fragments,
    source_contour_fragments,
)
from .pattern_layout.short_stroke_tips import short_tip_outline
from .pattern_layout.layout_marker_v5 import classify_layout_markers

ENGINE_VERSION='v6b-program-only-experimental-with-source-contour-alternatives'


def runtime_version():
    from .pattern_layout_fingerprint import recognition_runtime_version
    return recognition_runtime_version()


def source_paths(raw, *, apply_page_offsets=True, apply_command_boundaries=True, command_boundaries_version=2):
    parsed = parse(raw, apply_page_offsets=apply_page_offsets, apply_command_boundaries=apply_command_boundaries,
                   command_boundaries_version=command_boundaries_version)
    metrics = parsed['metrics']
    units = metrics['units_per_inch'] / 25.4
    paths = []
    for shape in parsed['shapes']:
        if 'points' not in shape:
            continue
        paths.append({'id': shape['id'], 'raw_points': [[p['x'], p['y']] for p in shape['points']],
                      'points': [[(p['x']-metrics['min_x'])/units, (metrics['max_y']-p['y'])/units] for p in shape['points']],
                      'pen': shape['pen'], 'segment_styles': shape['source_segment_styles'],
                      'line_width_units': shape.get('line_width_units')})
    return parsed, paths


def recognize_source(raw, name='source.plt', *, include_full_support_audit=True, include_research_audits=True, on_progress=None, recognition_mode='strict'):
    if recognition_mode not in ('strict', 'relaxed'):
        raise ValueError('未知识别模式')
    report_progress(on_progress, 'parsing', 0, 1)
    parsed, paths = source_paths(raw)
    report_progress(on_progress, 'parsing', 1, 1)
    m = parsed['metrics']
    units = m['units_per_inch']/25.4
    path_index = PathSpatialIndex(paths)
    result = build_geometry(paths, m['width_mm'], m['height_mm'], units,
                            include_full_support_audit=include_full_support_audit,
                            include_research_audits=include_research_audits,
                            on_progress=on_progress,
                            path_index=path_index)
    marker_audit = classify_layout_markers(result, paths, numeric_epsilon_mm=PARAMS['numeric_epsilon_plotter_units']/units,
                                           min_span_to_symbol_ratio=PARAMS['layout_marker_min_span_to_symbol_ratio'],
                                           apply=True, include_audit=include_research_audits)
    if include_research_audits:
        result['v5_layout_marker_audit'] = marker_audit
        # Keep the original experimental grouping intact for inspect/restore. A nested
        # loop or large rectangle may be a real piece; its full geometric alternative
        # includes exact clipped interior intervals, not an incomplete support outline.
        result['experimental_grouping'] = copy.deepcopy({'pieces': result['pieces'], 'auxiliary': result['auxiliary']})
    eps = PARAMS['numeric_epsilon_plotter_units']/units
    alternatives = []
    alternative_polys = {}
    report_progress(on_progress, 'alternatives', 0, len(paths))
    for path_index_pos, path in enumerate(paths):
        report_progress(on_progress, 'alternatives', path_index_pos, len(paths))
        if len(path['points'])<4 or math.dist(path['points'][0],path['points'][-1])>PARAMS['near_closed_tolerance_mm']:
            continue
        original_polygon=Polygon(path['points'])
        repaired=make_valid(original_polygon) if not original_polygon.is_valid else original_polygon
        def polygon_components(geometry):
            if geometry.geom_type=='Polygon':return [geometry]
            return [p for part in getattr(geometry,'geoms',()) for p in polygon_components(part)]
        poly=unary_union(polygon_components(repaired))
        if poly.is_empty or poly.area<=eps*eps:continue
        if poly.area<PARAMS['min_candidate_area_mm2']:
            result['small_candidate_filter']['ignored_source_contour_count']+=1
            continue
        contour_issues=[] if original_polygon.is_valid else [{'code':'source_self_intersection_region_ambiguous'}]
        if path['points'][0]!=path['points'][-1]:
            contour_issues=[{'code':'source_path_not_exactly_closed','gap_mm':math.dist(path['points'][0],path['points'][-1])}]+contour_issues
        fragments = source_contour_fragments(paths, {path['id']}, poly, eps, path_index=path_index)
        alternatives.append({'id': 'S-'+path['id'], 'status': 'independent_source_contour_needs_review',
                             'bounds': bounds_of_points(path['points']), 'outer': path['points'], 'fragments': fragments,
                             'source_closed_path_ids': [path['id']], 'semantic_piece_verified': False,
                             'content_complete_for_region': True,
                             'issues': contour_issues+[{'code': 'interior_geometry_may_include_other_real_pieces_or_sizes'},
                                        {'code': 'not_semantic_piece_truth_no_exclusive_owner_assumed'}]})
        alternative_polys[alternatives[-1]['id']] = poly
    frame_candidates = []
    main_frame_ids = set(result['geometry_audit']['frame_path_ids'])
    for candidate in alternatives:
        if candidate['source_closed_path_ids'][0] in main_frame_ids:
            continue
        poly = alternative_polys[candidate['id']]
        x0, y0, x1, y1 = poly.bounds
        if not (m['width_mm'] > 0 and m['height_mm'] > 0):
            continue
        if max(x0, m['width_mm'] - x1) > m['width_mm'] * PARAMS['frame_boundary_fraction'] or max(y0, m['height_mm'] - y1) > m['height_mm'] * PARAMS['frame_boundary_fraction']:
            continue
        envelope = Polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
        if envelope.area <= 0 or poly.area / envelope.area < PARAMS['frame_min_envelope_fill']:
            continue
        witnesses = [q for q in alternatives if q is not candidate and alternative_polys[q['id']].area >= PARAMS['frame_body_witness_area_mm2'] and alternative_polys[q['id']].area < poly.area and poly.covers(alternative_polys[q['id']].representative_point())]
        witness_polys = [alternative_polys[q['id']] for q in witnesses]
        independent = any(not a.covers(b) and not b.covers(a) and a.intersection(b).area <= eps * eps for i, a in enumerate(witness_polys) for b in witness_polys[:i])
        if independent:
            frame_candidates.append((candidate, len(witnesses)))
    for candidate, witness_count in frame_candidates:
        candidate['status'] = 'suspected_layout_frame'
        candidate['issues'] = [{'code': 'suspected_layout_frame_contains_other_pieces', 'witness_count': witness_count}] + candidate['issues']
        result['auxiliary'].append(candidate)
    moved = {id(candidate) for candidate, _ in frame_candidates}
    result['pieces'].extend(candidate for candidate in alternatives if id(candidate) not in moved)
    if include_research_audits:
        result['source_contour_frame_audit'] = {'frame_candidate_ids': [candidate['id'] for candidate, _ in frame_candidates],
                                                'min_envelope_fill': PARAMS['frame_min_envelope_fill'], 'boundary_fraction': PARAMS['frame_boundary_fraction'],
                                                'witness_area_mm2': PARAMS['frame_body_witness_area_mm2']}
    # 多笔备选独立追加；不重排、合并或替换既有候选和原路径。
    excluded = {path_id for candidate in alternatives for path_id in candidate.get('source_closed_path_ids', [])}
    strict_params = {**PARAMS, 'multi_stroke_join_tolerance_mm': .1}
    joined = discover_multi_stroke_alternatives(paths, excluded, eps, strict_params, path_index=path_index)

    # 微小回折找回的拼环只作追加，不参与既有的去重和短端线覆盖判断。
    def reordered_overlap(candidate):
        return any(issue.get('seam_overlap_reordered') for issue in candidate['issues'])

    if recognition_mode == 'relaxed':
        members = {frozenset(candidate['source_closed_path_ids']) for candidate, _ in joined}
        existing_polys = [poly for candidate, poly in joined if not reordered_overlap(candidate)]
        for existing in result['pieces']:
            outer = existing.get('outer')
            if isinstance(outer, list) and len(outer) >= 3:
                existing_poly = Polygon(outer)
                if not existing_poly.is_empty and existing_poly.is_valid and existing_poly.area > 0:
                    existing_polys.append(existing_poly)
        relaxed_params = {**PARAMS, 'multi_stroke_join_tolerance_mm': 1.0, 'multi_stroke_join_tiers_mm': (.1, .5, 1.0), 'allow_self_closing_chains': True}
        for candidate, poly in discover_multi_stroke_alternatives(paths, excluded, eps, relaxed_params, skip_identities=members, path_index=path_index):
            identity = frozenset(candidate['source_closed_path_ids'])
            if identity in members:
                continue
            join_issue = next((issue for issue in candidate.get('issues', []) if issue.get('code') == 'source_strokes_joined_for_recognition'), None)
            if join_issue and join_issue.get('max_seam_mm', 0) <= eps:
                if any(abs(existing_poly.area - poly.area) <= 0.02 * poly.area
                       and existing_poly.symmetric_difference(poly).area < 0.01 * poly.area
                       for existing_poly in existing_polys):
                    continue
            # 宽松新增轮廓使用独立身份，不覆盖严格模式中的同名裁片。
            candidate['id'] = candidate['id'].replace('SJ-', 'SJW-', 1)
            candidate['issues'].insert(0, {'code': 'relaxed_stroke_join_needs_review', 'tolerance_mm': 1.0})
            joined.append((candidate, poly))
            members.add(identity)
            if not reordered_overlap(candidate):
                existing_polys.append(poly)
    result['pieces'].extend(candidate for candidate, _ in joined if not reordered_overlap(candidate))
    # 兼容短端线作为新增备选追加，已有候选的分类、顺序与原段保持。
    def add_source_alternative(path, poly, outer, contour_issues, *, prefix='S-', bounds=None, fragments=None):
        if fragments is None:
            fragments = source_contour_fragments(paths, {path['id']}, poly, eps, path_index=path_index)
        candidate_id = prefix + path['id']
        alternatives.append({'id': candidate_id, 'status': 'independent_source_contour_needs_review',
                             'bounds': bounds_of_points(outer if bounds is None else bounds),
                             'outer': outer, 'fragments': fragments,
                             'source_closed_path_ids': [path['id']], 'semantic_piece_verified': False,
                             'content_complete_for_region': True,
                             'issues': contour_issues + [{'code': 'interior_geometry_may_include_other_real_pieces_or_sizes'},
                                        {'code': 'not_semantic_piece_truth_no_exclusive_owner_assumed'}]})
        alternative_polys[candidate_id] = poly

    previous_alternative_count = len(alternatives)
    covered_paths = {
        path_id
        for candidate in result['pieces'] + result['auxiliary'] + alternatives
        for path_id in candidate.get('source_closed_path_ids', ())
    }
    for path in paths:
        if path['id'] in covered_paths:
            continue
        recognized = short_tip_outline(path['points'], units, eps, PARAMS)
        if recognized is None:
            continue
        poly, gap, tip_sides = recognized
        add_source_alternative(path, poly, [list(point) for point in poly.exterior.coords], [{
            'code': 'source_short_tip_separated_for_recognition', 'sides': tip_sides, 'gap_mm': gap,
        }], bounds=path['points'])
    result['pieces'].extend(alternatives[previous_alternative_count:])
    result['pieces'].extend(candidate for candidate, _ in joined if reordered_overlap(candidate))
    if recognition_mode == 'relaxed':
        # 额外的识别轮廓独立追加，严格及既有宽松候选保留原顺序。
        old_candidates = list(result['pieces'])
        frame_or_auxiliary_ids = main_frame_ids | {
            pid for c in result['auxiliary'] for pid in c.get('source_closed_path_ids', ())
        }
        valid_polys = []
        for candidate in old_candidates:
            if candidate.get('outer') and len(candidate['outer']) >= 3:
                poly = Polygon(candidate['outer'])
                if poly.is_valid:
                    valid_polys.append(poly)

        def repeats_existing(poly):
            x0, y0, x1, y1 = poly.bounds
            return any(max(abs(a - b) for a, b in zip(existing.bounds, (x0, y0, x1, y1))) <= .1
                       and existing.hausdorff_distance(poly) <= .1 for existing in valid_polys)

        def has_frame_evidence(poly, all_polys):
            x0, y0, x1, y1 = poly.bounds
            width, height = m['width_mm'], m['height_mm']
            fraction = PARAMS['frame_boundary_fraction']
            if (max(x0, width - x1) > width * fraction
                    or max(y0, height - y1) > height * fraction
                    or poly.area < (x1 - x0) * (y1 - y0) * PARAMS['frame_min_envelope_fill']):
                return False
            witnesses = [p for p in all_polys if PARAMS['frame_body_witness_area_mm2'] <= p.area < poly.area
                         and poly.covers(p.representative_point())]
            return any(not a.covers(b) and not b.covers(a) and a.intersection(b).area <= eps * eps
                       for i, a in enumerate(witnesses) for b in witnesses[:i])

        recovered = discover_recovered_outer_alternatives(
            paths, excluded | frame_or_auxiliary_ids, eps, 1 / units, strict_params,
            skip_identities={frozenset(c.get('source_closed_path_ids', ())) for c in old_candidates},
            path_index=path_index,
        )
        for candidate, poly in recovered:
            candidate['issues'].insert(0, {'code': 'relaxed_stroke_join_needs_review', 'tolerance_mm': .1})

        old_contours = {candidate['id']: candidate for candidate in old_candidates}
        for path in paths:
            if path['id'] in frame_or_auxiliary_ids:
                continue
            old = old_contours.get('S-' + path['id'])
            if old is None or not any(issue['code'] == 'source_self_intersection_region_ambiguous'
                                      for issue in old['issues']):
                continue
            poly = recover_source_shell([path['points']], strict_params['multi_stroke_join_tolerance_mm'], eps)
            if poly is None or poly.area < PARAMS['min_candidate_area_mm2']:
                continue
            fragments = recovered_contour_fragments({path['id']}, poly, eps, 1 / units, path_index)
            add_source_alternative(path, poly, [list(point) for point in poly.exterior.coords],
                                   [{'code': RECOVERED_OUTER_ISSUE}], prefix='SOR-', fragments=fragments)
            recovered.append((alternatives[-1], poly))

        # 框线证据取自全部原有和新恢复的轮廓，避免按下笔顺序漏判。
        all_polys = valid_polys + [poly for _, poly in recovered]
        for candidate, poly in recovered:
            if repeats_existing(poly) or has_frame_evidence(poly, all_polys):
                continue
            result['pieces'].append(candidate)
            valid_polys.append(poly)
    result.update(schema_version=1, paths=paths,
                  source={'sha256': hashlib.sha256(raw).hexdigest(), 'name': name, 'width_mm': m['width_mm'], 'height_mm': m['height_mm'],
                          'units_per_mm': units, 'raw_bounds': [m['min_x'],m['min_y'],m['max_x'],m['max_y']], 'warnings': parsed['warnings'],
                          'engine_version': ENGINE_VERSION,
                          'algorithm_parameters': PARAMS, 'semantic_verified': False, 'runtime_version': runtime_version(),
                          'recognition_mode': recognition_mode,
                          'multi_stroke_join_tolerance_mm': 1.0 if recognition_mode == 'relaxed' else .1},
                  non_path_shapes=[s for s in parsed['shapes'] if 'points' not in s])
    result['source'].update(layout_parse_flags(parsed))
    text_points = [
        (s['id'], tx, ty, Point(tx, ty))
        for s in result['non_path_shapes'] if s['type'] == 'text'
        for tx, ty in [((s['point']['x'] - m['min_x']) / units, (m['max_y'] - s['point']['y']) / units)]
    ]
    for candidate in result['pieces']:
        if not text_points or not candidate.get('outer'):
            candidate['text_ids'] = []
            continue
        poly = make_valid(Polygon(candidate['outer']))
        if poly.is_empty:
            candidate['text_ids'] = []
            continue
        x0, y0, x1, y1 = poly.bounds
        prepare(poly)
        candidate['text_ids'] = [
            tid for tid, tx, ty, pt in text_points
            if x0 <= tx <= x1 and y0 <= ty <= y1 and poly.covers(pt)
        ]
    report_progress(on_progress, 'alternatives', len(paths), len(paths))
    return result


class PatternLayoutExportError(ValueError):
    MESSAGES={
        'invalid_source_identity':'原件与工程版本不一致，请保留草稿并重新读取原附件。',
        'invalid_source_fragment':'裁片片段引用无效，请保留草稿并重新读取原附件。',
        'invalid_numeric_value':'排版坐标或参数无效，请保留草稿并检查当前排版。',
        'source_warning_confirmation_required':'原文件存在待确认警告，请查看并确认后再导出。',
        'source_semantics_not_faithful':'原文件含暂时无法保真的内容，请保留草稿并反馈原文件。',
        'no_selected_fragments':'请先选择并放置至少一片裁片。',
        'label_pose_not_faithful':'设备文字旋转或镜像暂无法保真，请保留草稿并调整该片姿态后再试。',
        'line_type_phase_not_faithful':'该设备线型的截取相位暂无法保真，请保留草稿并反馈原文件。',
        'label_control_not_supported':'原件标注含分号或不支持的控制字符，无法保真导出。请保留原件和排版草稿。',
        'invalid_fold_edge':'折边无效或与当前裁片、布面不一致，请保留草稿并重新确认折边。',
    }
    def __init__(self,code):
        self.code=code
        super().__init__(self.MESSAGES[code])


def finite(value, name):
    if isinstance(value, bool) or not isinstance(value, (float,int)) or not math.isfinite(value):
        raise PatternLayoutExportError('invalid_numeric_value')
    return float(value)


def source_phase_prefixes(paths):
    """Linear source arclength since each LT command, shared by preview/export."""
    phase_prefix = {}
    for path in paths:
        offsets=[];distance=0.;previous_generation=object()
        for index,style in enumerate(path['segment_styles']):
            generation=style.get('lt_generation')
            if generation!=previous_generation:distance=0.
            offsets.append(distance)
            distance+=math.dist(*path['points'][index:index+2])
            previous_generation=generation
        phase_prefix[path['id']]=offsets
    return phase_prefix


def _phase_continuous(previous, path, index, t0, lt, style, chain):
    if previous is None or previous[6] != chain or previous[0] != path['id'] or previous[3] != lt or previous[4] != style.get('lt_generation'):
        return False
    prior_index, prior_t = previous[1], previous[2]
    if prior_index == index:
        if prior_t == t0:
            return True
        return abs(prior_t - t0) <= 4 * math.ulp(max(1.0, abs(prior_t), abs(t0))) and math.dist(
            _fold_interval_point(path, index, prior_t), _fold_interval_point(path, index, t0)
        ) <= 1e-9
    if prior_index + 1 != index:
        return False
    if prior_t == 1 and t0 == 0:
        return True
    if abs(prior_t - 1) > 4 * math.ulp(1.0) or abs(t0) > 4 * math.ulp(1.0):
        return False
    return math.dist(_fold_interval_point(path, prior_index, prior_t), _fold_interval_point(path, index, t0)) <= 1e-9


def hpgl_decimal(value):
    """Round-trip finite binary floats as plain HPGL decimals, never exponents."""
    from decimal import Decimal
    value=finite(value,'HPGL output number')
    if value==0:return '0'
    text=format(Decimal(repr(value)),'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


# Fold endpoints are compared as floating-point source coordinates. This is a
# numeric equality tolerance, not a claim about physical plotter or cutting
# accuracy; it is far below any meaningful millimetre measurement.
FOLD_NUMERIC_TOLERANCE_MM=1e-6
FOLD_PARAMETER_TOLERANCE=1e-9


def _fold_error():
    raise PatternLayoutExportError('invalid_fold_edge')


def _fold_number(value):
    if isinstance(value,bool) or not isinstance(value,(float,int)) or not math.isfinite(value):
        _fold_error()
    return float(value)


def _fold_point(value):
    if not isinstance(value,(list,tuple)) or len(value)!=2:
        _fold_error()
    return [_fold_number(value[0]),_fold_number(value[1])]


def _fold_tolerance(a,b,values=()):
    scale=max([1.,abs(a[0]),abs(a[1]),abs(b[0]),abs(b[1])]+[abs(v) for v in values])
    return max(FOLD_NUMERIC_TOLERANCE_MM,scale*1e-12)


def _fold_merge(parts,tolerance=FOLD_PARAMETER_TOLERANCE):
    merged=[]
    for start,end in sorted(parts):
        if merged and start<=merged[-1][1]+tolerance:
            merged[-1][1]=max(end,merged[-1][1])
        else:
            merged.append([start,end])
    return merged


def _fold_covered(parts,start,end):
    return any(lo<=start+FOLD_PARAMETER_TOLERANCE and hi>=end-FOLD_PARAMETER_TOLERANCE for lo,hi in parts)


def _fold_subtract(start,end,parts):
    """Remove exact source-parameter intervals from one candidate interval."""
    if not parts:return [(start,end)]
    remaining=[];cursor=start
    for lo,hi in parts:
        if hi<=cursor+FOLD_PARAMETER_TOLERANCE:continue
        if lo>=end-FOLD_PARAMETER_TOLERANCE:break
        if lo>cursor:remaining.append((cursor,min(lo,end)))
        cursor=max(cursor,hi)
        if cursor>=end-FOLD_PARAMETER_TOLERANCE:break
    if cursor<end-FOLD_PARAMETER_TOLERANCE:remaining.append((max(cursor,start),end))
    return [(lo,hi) for lo,hi in remaining if hi-lo>FOLD_PARAMETER_TOLERANCE]


def _fold_interval_point(path,index,t):
    a,b=path['points'][index:index+2]
    return [a[0]+(b[0]-a[0])*t,a[1]+(b[1]-a[1])*t]


def _fold_reflect(point,axis):
    origin,direction=axis
    vx,vy=point[0]-origin[0],point[1]-origin[1]
    projection=vx*direction[0]+vy*direction[1]
    # Reflect the offset from the axis origin, then restore that origin:
    # origin + 2*projection*direction - (point-origin).
    return [origin[0]+2*projection*direction[0]-vx,
            origin[1]+2*projection*direction[1]-vy]


def _fold_export_point(path,index,t,reflected,axis):
    point=_fold_interval_point(path,index,t)
    return _fold_reflect(point,axis) if reflected else point


def _fold_candidate_entries(candidate,lookup):
    entries=[]
    for fragment in candidate.get('fragments', []):
        if not isinstance(fragment,dict):raise PatternLayoutExportError('invalid_source_fragment')
        path=lookup.get(fragment.get('path_id'))
        index=fragment.get('segment_index')
        if path is None or isinstance(index,bool) or not isinstance(index,int) or not 0<=index<len(path['points'])-1:
            raise PatternLayoutExportError('invalid_source_fragment')
        t0,t1=fragment.get('t0'),fragment.get('t1')
        if (isinstance(t0,bool) or isinstance(t1,bool) or not isinstance(t0,(int,float)) or not isinstance(t1,(int,float))
                or not math.isfinite(t0) or not math.isfinite(t1) or not 0<=t0<t1<=1):
            raise PatternLayoutExportError('invalid_source_fragment')
        p0,p1=_fold_interval_point(path,index,t0),_fold_interval_point(path,index,t1)
        entries.append({'path_id':path['id'],'segment_index':index,'t0':float(t0),'t1':float(t1),'a':p0,'b':p1})
    return entries


# Default HPGL grid: 1016 units/inch = 40 units/mm. This allowance
# applies across an axis only, never between consecutive source endpoints.
_FOLD_GRID_MM = 0.025
_FOLD_GRID_ANGLE_SINE = math.sin(math.radians(1.5))


def _fold_chain_reaches(start, finish, segments, tolerance):
    """Follow directed source segments without joining nearby disconnected ends."""
    def cell(point):
        return (math.floor(point[0] / tolerance), math.floor(point[1] / tolerance))

    by_start = {}
    for index, (p0, p1) in enumerate(segments):
        by_start.setdefault(cell(p0), []).append((index, p0, p1))
    frontier = [start]
    queued = {tuple(start)}
    visited = set()
    while frontier:
        end = frontier.pop()
        if math.dist(end, finish) <= tolerance:
            return True
        cx, cy = cell(end)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for index, p0, p1 in by_start.get((cx + dx, cy + dy), ()):
                    if index in visited or math.dist(p0, end) > tolerance:
                        continue
                    visited.add(index)
                    key = tuple(p1)
                    if key not in queued:
                        queued.add(key)
                        frontier.append(p1)
    return False


def _validate_fold_edge_core(fold_edge,candidate,lookup,quantized=False,allow_markings=False):
    """Validate a confirmed source fold edge and return exact skip intervals.

    The edge must be the complete connected straight outer-boundary interval
    of this candidate, not a middle share of a longer collinear edge. Every
    declared fragment must be covered by this candidate's own source refs,
    follow the same axis and cover it without gaps. Coincident support that is
    not declared is rejected so no residual fold line remains in the output.
    """
    if not isinstance(fold_edge,dict):_fold_error()
    a=_fold_point(fold_edge.get('a'));b=_fold_point(fold_edge.get('b'))
    length=math.dist(a,b)
    entries=_fold_candidate_entries(candidate,lookup)
    tol=_fold_tolerance(a,b,[value for entry in entries for value in entry['a']+entry['b']])
    if length<=tol:_fold_error()
    direction=((b[0]-a[0])/length,(b[1]-a[1])/length)
    def signed(point):return -direction[1]*(point[0]-a[0])+direction[0]*(point[1]-a[1])
    def along(point):return direction[0]*(point[0]-a[0])+direction[1]*(point[1]-a[1])
    raw=fold_edge.get('fragments')
    if not isinstance(raw,list) or not raw:_fold_error()
    band = _FOLD_GRID_MM + tol if quantized else tol
    chain = []

    def supports_axis(p0,p1):
        if max(abs(signed(p0)),abs(signed(p1)))>band:return False
        if not quantized:return True
        vx,vy=p1[0]-p0[0],p1[1]-p0[1]
        return abs(vx*direction[1]-vy*direction[0])<=_FOLD_GRID_ANGLE_SINE*math.hypot(vx,vy)+tol

    candidate_intervals={}
    for entry in entries:
        # Never trim a tiny admissible-looking subinterval from a marking
        # whose actual candidate segment leaves the grid band.
        if quantized:
            p0, p1 = entry['a'], entry['b']
            if not supports_axis(p0, p1):
                continue
            lo, hi = sorted((along(p0), along(p1)))
            if (lo < -tol and hi >= -tol) or (hi > length + tol and lo <= length + tol):
                _fold_error()  # An eligible source edge continues outside the selected run.
        candidate_intervals.setdefault((entry['path_id'],entry['segment_index']),[]).append((entry['t0'],entry['t1']))
    candidate_intervals={key:_fold_merge(parts) for key,parts in candidate_intervals.items()}
    fragments=[];projected=[]
    for item in raw:
        if not isinstance(item,dict):_fold_error()
        path_id=item.get('path_id');index=item.get('segment_index')
        if not isinstance(path_id,str) or not path_id:_fold_error()
        path=lookup.get(path_id)
        if path is None or isinstance(index,bool) or not isinstance(index,int) or not 0<=index<len(path['points'])-1:_fold_error()
        t0,t1=_fold_number(item.get('t0')),_fold_number(item.get('t1'))
        if not 0<=t0<t1<=1:_fold_error()
        p0,p1=_fold_interval_point(path,index,t0),_fold_interval_point(path,index,t1)
        if math.dist(p0,p1)<=tol:_fold_error()
        if quantized:
            if max(abs(signed(p0)),abs(signed(p1)))>band:_fold_error()
            whole_a,whole_b=path['points'][index:index+2]
            vx,vy=whole_b[0]-whole_a[0],whole_b[1]-whole_a[1]
            if abs(vx*direction[1]-vy*direction[0])>_FOLD_GRID_ANGLE_SINE*math.hypot(vx,vy)+tol:_fold_error()
        elif abs(signed(p0))>tol or abs(signed(p1))>tol:_fold_error()
        u0,u1=along(p0)/length,along(p1)/length
        tol_u=tol/length
        if min(u0,u1)<-tol_u or max(u0,u1)>1+tol_u:_fold_error()
        if not _fold_covered(candidate_intervals.get((path_id,index),[]),t0,t1):_fold_error()
        fragments.append({'path_id':path_id,'segment_index':index,'t0':t0,'t1':t1})
        projected.append((max(0.,min(u0,u1)),min(1.,max(u0,u1))))
        if quantized:
            chain.append((p0, p1) if u0 <= u1 else (p1, p0))
    if quantized and not _fold_chain_reaches(a, b, chain, tol):
        # Split only at actual geometric intersections. In particular, two
        # collinear segments whose intervals overlap form a continuous edge
        # even when neither segment starts at the other segment's endpoint.
        noded = unary_union([LineString(segment) for segment in chain])
        lines = list(noded.geoms) if hasattr(noded, 'geoms') else [noded]
        split_chain = []
        for line in lines:
            if line.geom_type != 'LineString':
                _fold_error()
            for start, end in zip(line.coords, list(line.coords)[1:]):
                p0, p1 = list(start), list(end)
                if math.dist(p0, p1) <= tol:
                    continue
                split_chain.append((p0, p1) if along(p0) <= along(p1) else (p1, p0))
        if not _fold_chain_reaches(a, b, split_chain, tol):
            _fold_error()
    cursor=0.;tol_u=tol/length
    for lo,hi in _fold_merge(projected):
        if lo>cursor+tol_u:_fold_error()
        cursor=max(cursor,hi)
    if cursor<1-tol_u:_fold_error()
    skip={}
    for fragment in fragments:
        skip.setdefault((fragment['path_id'],fragment['segment_index']),[]).append((fragment['t0'],fragment['t1']))
    skip={key:_fold_merge(parts) for key,parts in skip.items()}
    # Any coincident candidate support inside this axis interval must be part
    # of the confirmed skip set; otherwise the exported fold line would retain
    # a residual duplicate or a different source path's edge.
    for entry in entries:
        if not supports_axis(entry['a'],entry['b']):continue
        dx,dy=entry['b'][0]-entry['a'][0],entry['b'][1]-entry['a'][1]
        segment_length=math.hypot(dx,dy)
        if segment_length<=tol:continue
        if quantized:
            u0,u1=along(entry['a']),along(entry['b'])
            if abs(u1-u0)<=tol:continue
            s0,s1=-u0/(u1-u0),(length-u0)/(u1-u0)
        else:
            s0=((a[0]-entry['a'][0])*dx+(a[1]-entry['a'][1])*dy)/(segment_length*segment_length)
            s1=((b[0]-entry['a'][0])*dx+(b[1]-entry['a'][1])*dy)/(segment_length*segment_length)
        lo,hi=max(0.,min(s0,s1)),min(1.,max(s0,s1))
        if hi-lo<=tol/segment_length:continue
        start=entry['t0']+(entry['t1']-entry['t0'])*lo
        end=entry['t0']+(entry['t1']-entry['t0'])*hi
        if not _fold_covered(skip.get((entry['path_id'],entry['segment_index']),[]),start,end):_fold_error()
    # The selected edge must be the complete connected collinear boundary
    # interval of this candidate. Evidence comes from the candidate's own
    # source refs, so a compact project without private outer geometry works.
    high=low=0.
    axis_intervals=[]
    for entry in entries:
        d0,d1=signed(entry['a']),signed(entry['b'])
        high=max(high,d0,d1);low=min(low,d0,d1)
        if not quantized and abs(d0)<=tol and abs(d1)<=tol:
            u0,u1=along(entry['a'])/length,along(entry['b'])/length
            axis_intervals.append((min(u0,u1),max(u0,u1)))
    if max(high,-low)<=band:_fold_error()
    subject = None
    if allow_markings:
        # A continuous source line that crosses the selected axis on both sides
        # is ambiguous even if an independent closed boundary can be recovered.
        for entry in entries:
            d0,d1=signed(entry['a']),signed(entry['b'])
            if (d0>band and d1<-band) or (d1>band and d0<-band):_fold_error()
        # Every complete closed source path carried by the candidate must
        # stay on the same side. A second closed body cannot be treated as a mark.
        closed_sides = []
        complete_intervals = {}
        for entry in entries:
            complete_intervals.setdefault((entry['path_id'],entry['segment_index']),[]).append((entry['t0'],entry['t1']))
        complete_intervals = {key:_fold_merge(parts) for key,parts in complete_intervals.items()}
        for path_id in {entry['path_id'] for entry in entries}:
            source = lookup[path_id]
            points = source['points']
            if len(points)<4 or math.dist(points[0],points[-1])>tol:
                continue
            if not all(math.dist(points[i],points[i+1])<=tol or
                       _fold_covered(complete_intervals.get((path_id,i),[]),0.,1.)
                       for i in range(len(points)-1)):
                continue
            polygon = Polygon(points)
            if polygon.is_empty or not polygon.is_valid or polygon.area<=tol*tol:
                continue
            distances = [signed(p) for p in points]
            if min(max(distances),-min(distances))>band:
                _fold_error()
            if max(distances)>band:closed_sides.append(1)
            if min(distances)<-band:closed_sides.append(-1)
        if 1 in closed_sides and -1 in closed_sides:
            _fold_error()
        # Prefer an actual closed source outline containing the selected edge.
        # Its endpoint neighbours must also belong to this candidate.
        for path_id in {fragment['path_id'] for fragment in fragments}:
            source=lookup[path_id]
            points=source['points']
            if len(points)<4 or math.dist(points[0],points[-1])>tol:continue
            polygon=Polygon(points)
            if polygon.is_empty or not polygon.is_valid:continue
            perimeter=LineString(polygon.exterior.coords)
            if LineString((a,b)).difference(perimeter.buffer(band)).length>tol:continue
            path_segments=[]
            for fragment in fragments:
                if fragment['path_id'] != path_id:continue
                idx=fragment['segment_index']
                p0=_fold_interval_point(source,idx,fragment['t0'])
                p1=_fold_interval_point(source,idx,fragment['t1'])
                path_segments.append((p0,p1) if along(p0)<=along(p1) else (p1,p0))
            if not _fold_chain_reaches(a,b,path_segments,tol):continue
            signs=[signed(p) for p in points]
            if min(max(signs),-min(signs))>band or max(max(signs),-min(signs))<=band:continue
            end_ok=[]
            for q in (a,b):
                witnessed=False
                for entry in entries:
                    if entry['path_id']!=path_id:continue
                    p0,p1=entry['a'],entry['b']
                    if math.dist(p0,q)<=tol:other=p1
                    elif math.dist(p1,q)<=tol:other=p0
                    else:continue
                    vx,vy=other[0]-q[0],other[1]-q[1]
                    n=math.hypot(vx,vy)
                    if n>tol and abs(vx*direction[1]-vy*direction[0])>_FOLD_GRID_ANGLE_SINE*n+tol:
                        witnessed=True;break
                end_ok.append(witnessed)
            if all(end_ok):subject=polygon;break
        if subject is None:
            # For outlines made of multiple source paths, prove a single
            # closed subject using only the actual referenced source lines.
            try:
                from shapely.ops import polygonize
                lines=[LineString((entry['a'],entry['b'])) for entry in entries if math.dist(entry['a'],entry['b'])>tol]
                candidate_polygon=unary_union(list(polygonize(unary_union(lines))))
            except Exception:
                candidate_polygon=None
            if candidate_polygon is not None and candidate_polygon.geom_type=='Polygon' and not candidate_polygon.is_empty and candidate_polygon.is_valid:
                perimeter=LineString(candidate_polygon.exterior.coords)
                if LineString((a,b)).difference(perimeter.buffer(band)).length<=tol:
                    coords=list(candidate_polygon.exterior.coords)[:-1]
                    witnessed=[]
                    for axis_end in (a,b):
                        i=min(range(len(coords)),key=lambda j:math.dist(coords[j],axis_end))
                        if math.dist(coords[i],axis_end)>band:
                            witnessed.append(False);continue
                        before,point,after=coords[i-1],coords[i],coords[(i+1)%len(coords)]
                        u=(point[0]-before[0],point[1]-before[1])
                        v=(after[0]-point[0],after[1]-point[1])
                        lu,lv=math.hypot(*u),math.hypot(*v)
                        witnessed.append(lu>tol and lv>tol and (u[0]*v[0]+u[1]*v[1]<=0 or abs(u[0]*v[1]-u[1]*v[0])>_FOLD_GRID_ANGLE_SINE*lu*lv))
                    if all(witnessed):subject=candidate_polygon
        if subject is None:_fold_error()
        signs=[signed(p) for p in subject.exterior.coords]
        if min(max(signs),-min(signs))>band or max(max(signs),-min(signs))<=band:_fold_error()
        # A run that fades smoothly into a curve ends on a sampled chord,
        # not at a true corner. Extrapolate the incoming tangent from three
        # successive turns of that same verified source boundary.
        # Polygon rings may repeat the closing vertex or consecutive points.
        # Remove zero-length chords before circular neighbour sampling.
        coords=[]
        for point in list(subject.exterior.coords)[:-1]:
            if not coords or math.dist(coords[-1],point)>tol:
                coords.append(point)
        while len(coords)>1 and math.dist(coords[0],coords[-1])<=tol:
            coords.pop()
        if len(coords)<3:_fold_error()
        for axis_end,axis_out in ((a,(-direction[0],-direction[1])),(b,direction)):
            vertex=min(range(len(coords)),key=lambda i:math.dist(coords[i],axis_end))
            if math.dist(coords[vertex],axis_end)>band:_fold_error()
            origin=coords[vertex]
            choices=[]
            for step in (-1,1):
                pt=coords[(vertex+step)%len(coords)]
                vec=(pt[0]-origin[0],pt[1]-origin[1])
                choices.append((vec[0]*axis_out[0]+vec[1]*axis_out[1],step))
            step=max(choices)[1]
            vectors=[]
            for i in range(3):
                p0=coords[(vertex+i*step)%len(coords)]
                p1=coords[(vertex+(i+1)*step)%len(coords)]
                v=(p1[0]-p0[0],p1[1]-p0[1])
                if math.hypot(*v)<=tol:break
                vectors.append(v)
            if len(vectors)<3:continue
            def signed_angle(u,v):return math.atan2(u[0]*v[1]-u[1]*v[0],u[0]*v[0]+u[1]*v[1])
            t1=signed_angle(axis_out,vectors[0])
            t2=signed_angle(vectors[0],vectors[1])
            t3=signed_angle(vectors[1],vectors[2])
            if (t1>0 and t2>0 and t3>0) or (t1<0 and t2<0 and t3<0):
                l1,l2=math.hypot(*vectors[0]),math.hypot(*vectors[1])
                tangent=t1-t2*l1/(l1+l2)
                if abs(tangent)<=math.radians(1.5):_fold_error()
    elif min(high,-low)>band:
        _fold_error()
    if not quantized:
        host=next(((lo,hi) for lo,hi in _fold_merge(axis_intervals,tol_u) if lo<=tol_u and hi>=1-tol_u),None)
        if host is None or host[0]<-tol_u or host[1]>1+tol_u:_fold_error()
    return {'a':a,'b':b,'axis':(a,direction),'tol':tol,'body_tol':band,'skip':skip,'fragments':fragments}


def _validate_fold_edge(fold_edge,candidate,lookup,allow_markings=False):
    try:
        return _validate_fold_edge_core(fold_edge,candidate,lookup,allow_markings=allow_markings)
    except PatternLayoutExportError as error:
        if error.code!='invalid_fold_edge':raise
        return _validate_fold_edge_core(fold_edge,candidate,lookup,quantized=True,allow_markings=allow_markings)


def _fabric_lay_mode(document):
    fabric=document.get('fabric')
    if not isinstance(fabric,dict):_fold_error()
    lay_mode=fabric.get('lay_mode')
    if lay_mode not in ('single','folded'):_fold_error()
    for name in ('width_mm','length_mm'):
        value=fabric.get(name)
        if value is None:_fold_error()
        value=_fold_number(value)
        if value<=0:_fold_error()
    return lay_mode


def _fabric_fold_side(document,schema):
    fabric=document.get('fabric')
    if isinstance(fabric,dict) and 'fold_side' in fabric:
        fold_side=fabric['fold_side']
    else:
        if schema==3:_fold_error()
        fold_side='top'
    if fold_side not in ('top','bottom'):_fold_error()
    return fold_side


def _placement_cut_mode(placement,lay_mode,schema):
    if schema==1:
        if 'cut_mode' in placement or 'fold_edge' in placement:_fold_error()
        return 'normal'
    cut_mode=placement.get('cut_mode','normal')
    if cut_mode not in ('normal','on_fold','unfolded'):_fold_error()
    if cut_mode=='on_fold':
        if lay_mode!='folded' or placement.get('fold_edge') is None:_fold_error()
    elif cut_mode=='unfolded':
        if lay_mode!='single' or placement.get('fold_edge') is None:_fold_error()
    return cut_mode


def _fold_survivors(fragments,skip):
    survivors=[]
    for fragment in fragments:
        key=(fragment['path_id'],fragment['segment_index'])
        t0,t1=fragment['t0'],fragment['t1']
        parts=_fold_subtract(float(t0),float(t1),skip.get(key,[])) if key in skip else [(t0,t1)]
        for start,end in parts:
            if start==t0 and end==t1:survivors.append(fragment)
            else:
                derived=dict(fragment);derived['t0']=start;derived['t1']=end;survivors.append(derived)
    return survivors


def _fold_export_fragments(candidate,cut_mode,fold):
    """Return exact fragments plus a chain id and source-reflection flag.

    on_fold keeps one open contour (the fold edge is not cut); unfolded adds
    the reflected non-fold geometry as the same instance transform. normal
    never changes the cut line even when it carries a confirmed fold edge.
    """
    fragments=candidate.get('fragments', [])
    if cut_mode=='normal' or fold is None:
        return [(fragment,0,False) for fragment in fragments]
    survivors=_fold_survivors(fragments,fold['skip'])
    export=[(fragment,0,False) for fragment in survivors]
    if cut_mode=='unfolded':export.extend((fragment,1,True) for fragment in survivors)
    return export


def export_project(source_bytes, document):
    """Export only exact referenced intervals; unknown/lossy semantics fail closed."""
    schema=document.get('schema_version')
    if (isinstance(schema,bool) or schema not in (1,2,3)
            or document.get('source_sha256') != hashlib.sha256(source_bytes).hexdigest()):
        raise PatternLayoutExportError('invalid_source_identity')
    placements=document.get('placements', [])
    if schema==1:
        # Legacy documents keep their exact output, including fabric width and
        # length metadata. Only v2 fold semantics cannot be silently ignored.
        fabric=document.get('fabric')
        if isinstance(fabric,dict) and 'lay_mode' in fabric:
            _fold_error()
        if any(isinstance(placement,dict) and ('cut_mode' in placement or 'fold_edge' in placement) for placement in placements):
            _fold_error()
        lay_mode=None
        fold_side=_fabric_fold_side(document,schema)
    else:
        lay_mode=_fabric_lay_mode(document)
        fold_side=_fabric_fold_side(document,schema)
        if lay_mode=='folded' and fold_side=='bottom' and schema!=3:_fold_error()
    # 旧工程按保存时的指令边界和坐标解释重建源线。
    flags = layout_parse_flags(document.get('source_metadata'))
    flags.update(layout_parse_flags(document))
    parsed, paths = source_paths(source_bytes,
                                 apply_page_offsets=flags.get('page_x_offsets_applied', False),
                                 apply_command_boundaries=flags.get('layout_command_boundaries_applied', False),
                                 command_boundaries_version=flags.get('layout_command_boundaries_version', 1))
    from .plt_parser import curve_approximation_warning
    acknowledged = document.get('acknowledged_source_warnings', [])
    unconfirmed=[];unsupported=[]
    for warning in parsed['warnings']:
        if '绘图速度 VS' in warning or 'LB 文字按固定 8pt 兼容显示' in warning:continue
        if ('已跳过未支持' in warning or '已跳过无法识别' in warning
                or warning == curve_approximation_warning(.05)):
            if warning not in acknowledged:unconfirmed.append(warning)
        else:unsupported.append(warning)
    if unsupported:raise PatternLayoutExportError('source_semantics_not_faithful')
    if unconfirmed:raise PatternLayoutExportError('source_warning_confirmation_required')
    m = parsed['metrics']; units = m['units_per_inch']/25.4
    lookup = {p['id']: p for p in paths}
    phase_prefix = source_phase_prefixes(paths)
    candidates = {p['id']: p for p in document.get('candidates', [])}
    if len(candidates) != len(document.get('candidates', [])):
        raise PatternLayoutExportError('invalid_source_fragment')
    output = ['IN;', 'PA;']
    expected = []
    expected_text = []
    text_by_id = {s['id']:s for s in parsed['shapes'] if s['type']=='text'}
    for placement in placements:
        candidate = candidates.get(placement['piece_id'])
        if candidate is None: raise PatternLayoutExportError('invalid_source_fragment')
        angle = finite(placement.get('rotation_deg',0), 'rotation_deg')
        rad = math.radians(angle); c,s = math.cos(rad), math.sin(rad)
        mirror = placement.get('mirror_x',False)
        if not isinstance(mirror,bool): raise PatternLayoutExportError('invalid_numeric_value')
        anchor = placement.get('anchor', {'x':0,'y':0})
        ax,ay = finite(anchor['x'],'anchor.x'),finite(anchor['y'],'anchor.y')
        dx,dy = finite(placement['x'],'x'), finite(placement['y'],'y')
        def layout_point(p):
            x,y = p[0]-ax,p[1]-ay
            if mirror: x=-x
            return c*x-s*y+dx, s*x+c*y+dy
        def transform(p):
            layout=layout_point(p)
            return [layout[0]*units, -layout[1]*units]
        cut_mode=_placement_cut_mode(placement,lay_mode,schema)
        fold=None
        if cut_mode != 'normal' and placement.get('fold_edge') is not None:
            fold=_validate_fold_edge(placement['fold_edge'],candidate,lookup,allow_markings=cut_mode=='unfolded')
        export_fragments=_fold_export_fragments(candidate,cut_mode,fold)
        if cut_mode=='on_fold':
            # Layout millimetres keep the recognition y-down convention; top
            # folds at y=0 with the piece on y>=0, bottom folds at half the
            # unfolded fabric width with the piece on y<=width_mm/2. Other
            # width/length bounds are intentionally not blocking here.
            fold_y=0
            if fold_side=='bottom':
                fold_y=_fold_number(document['fabric']['width_mm'])/2
            for edge_point in (fold['a'],fold['b']):
                if abs(layout_point(edge_point)[1]-fold_y)>fold['tol']:_fold_error()
            for fragment,_chain,reflected in export_fragments:
                path=lookup.get(fragment['path_id'])
                for t in (fragment['t0'],fragment['t1']):
                    y=layout_point(_fold_export_point(path,fragment['segment_index'],t,reflected,fold['axis']))[1]
                    if fold_side=='top':
                        if y<-fold['body_tol']:_fold_error()
                    elif y>fold_y+fold['body_tol']:_fold_error()
        previous = None
        for fragment,chain,reflected in export_fragments:
            path = lookup.get(fragment['path_id'])
            index = fragment['segment_index']
            if path is None or isinstance(index,bool) or not isinstance(index,int) or not 0<=index<len(path['points'])-1:
                raise PatternLayoutExportError('invalid_source_fragment')
            t0,t1 = finite(fragment['t0'],'t0'),finite(fragment['t1'],'t1')
            if not 0<=t0<t1<=1: raise PatternLayoutExportError('invalid_source_fragment')
            a,b = path['points'][index:index+2]
            pa,pb = transform(_fold_export_point(path,index,t0,reflected,fold['axis'] if fold is not None else None)),transform(_fold_export_point(path,index,t1,reflected,fold['axis'] if fold is not None else None))
            style = path['segment_styles'][index]
            lt = style['lt_argument'] or ''
            key = (path['id'],index,t1,lt,style.get('lt_generation'),style.get('line_width_units',path.get('line_width_units')),chain)
            continuous = _phase_continuous(previous, path, index, t0, lt, style, chain)
            if lt:
                try: lt_values=[float(v) for v in lt.replace(',', ' ').split()]
                except ValueError: lt_values=[]
                if len(lt_values)==3 and lt_values[0]==2 and lt_values[1]>0 and lt_values[2]==1:
                    # Explicit absolute LT2: each dash begins at a native pattern
                    # boundary. Keep LT2 commands and pen, split PU gaps in source
                    # arclength before applying rotation/mirror. Never infer other
                    # device-dependent LT tables/relative reference diagonals.
                    period=lt_values[1]; half=period/2
                    length=math.dist(a,b); prefix=phase_prefix[path['id']][index]
                    begin,end=prefix+t0*length,prefix+t1*length
                    cycle=math.floor(begin/period)
                    while cycle*period<end:
                        lo,hi=max(begin,cycle*period),min(end,cycle*period+half)
                        if hi>lo and length>0:
                            u0,u1=(lo-prefix)/length,(hi-prefix)/length
                            axis=fold['axis'] if fold is not None else None
                            da=transform(_fold_export_point(path,index,u0,reflected,axis))
                            db=transform(_fold_export_point(path,index,u1,reflected,axis))
                            output.extend(['PU;','IN;','PA;',f'SP{path["pen"]};','LT'+lt+';'])
                            width=style.get('line_width_units',path.get('line_width_units'))
                            if width is not None: output.append('PW'+hpgl_decimal(width)+';')
                            output.extend(['PU'+','.join(hpgl_decimal(v) for v in da)+';', 'PD'+','.join(hpgl_decimal(v) for v in db)+';'])
                            expected.append({'a':da,'b':db,'pen':path['pen'],'lt':lt,'width':width})
                        cycle+=1
                    previous=None
                    continue
                if not continuous and (index!=0 or t0!=0):
                    raise PatternLayoutExportError('line_type_phase_not_faithful')
            if not continuous:
                output.extend(['PU;','IN;','PA;',f'SP{path["pen"]};','LT'+lt+';'])
                width = style.get('line_width_units',path.get('line_width_units'))
                if width is not None: output.append('PW'+hpgl_decimal(width)+';')
                output.append('PU'+','.join(hpgl_decimal(v) for v in pa)+';')
            if continuous and previous[5]!=style.get('line_width_units',path.get('line_width_units')):
                width=style.get('line_width_units',path.get('line_width_units'))
                if width is None:raise PatternLayoutExportError('source_semantics_not_faithful')
                output.append('PW'+hpgl_decimal(width)+';')
            output.append('PD'+','.join(hpgl_decimal(v) for v in pb)+';')
            expected.append({'a':pa,'b':pb,'pen':path['pen'],'lt':lt,'width':style.get('line_width_units',path.get('line_width_units'))})
            previous=key
        output.append('PU;')
        for text_id in candidate.get('text_ids', []):
            if text_id not in text_by_id: raise PatternLayoutExportError('invalid_source_fragment')
            if mirror or angle%360: raise PatternLayoutExportError('label_pose_not_faithful')
            label=text_by_id[text_id]; txt=label['text']
            if any(ord(ch)<32 or ch in ';\x03' for ch in txt): raise PatternLayoutExportError('label_control_not_supported')
            p=transform([(label['point']['x']-m['min_x'])/units,(m['max_y']-label['point']['y'])/units])
            output.extend([f'SP{label["pen"]};','PU'+','.join(hpgl_decimal(v) for v in p)+';', 'LB'+txt+'\x03'])
            expected_text.append({'point':p,'pen':label['pen'],'text':txt})
    if not expected: raise PatternLayoutExportError('no_selected_fragments')
    result=''.join(output).encode('utf-8')
    from .pattern_layout_verify import verify_export
    verify_export(result,expected,expected_text)
    return result


def export_multi_source_project(sources_by_id, document):
    """Export exact referenced intervals from multiple sources into one standalone HPGL PLT."""
    if not isinstance(sources_by_id, dict) or not sources_by_id or not isinstance(document, dict):
        raise PatternLayoutExportError('invalid_source_identity')
    schema=document.get('schema_version')
    source_specs=document.get('sources')
    if isinstance(schema,bool) or schema not in (1,2,3) or not isinstance(source_specs,list) or not source_specs:
        raise PatternLayoutExportError('invalid_source_identity')
    declared={}
    for spec in source_specs:
        if not isinstance(spec,dict): raise PatternLayoutExportError('invalid_source_identity')
        sid=spec.get('id')
        if not isinstance(sid,str) or not sid or sid in declared:
            raise PatternLayoutExportError('invalid_source_identity')
        raw=sources_by_id.get(sid)
        if not isinstance(raw,(bytes,bytearray)):
            raise PatternLayoutExportError('invalid_source_identity')
        raw_bytes=bytes(raw)
        if hashlib.sha256(raw_bytes).hexdigest()!=spec.get('sha256'):
            raise PatternLayoutExportError('invalid_source_identity')
        declared[sid]=(spec,raw_bytes)
    placements=document.get('placements',[])
    if not isinstance(placements,list):
        raise PatternLayoutExportError('invalid_numeric_value')
    if schema==1:
        fabric=document.get('fabric')
        if isinstance(fabric,dict) and 'lay_mode' in fabric:
            _fold_error()
        if any(isinstance(placement,dict) and ('cut_mode' in placement or 'fold_edge' in placement) for placement in placements):
            _fold_error()
        lay_mode=None
        fold_side=_fabric_fold_side(document,schema)
    else:
        lay_mode=_fabric_lay_mode(document)
        fold_side=_fabric_fold_side(document,schema)
        if lay_mode=='folded' and fold_side=='bottom' and schema!=3:_fold_error()
    raw_candidates=document.get('candidates',[])
    if not isinstance(raw_candidates,list):
        raise PatternLayoutExportError('invalid_source_fragment')
    candidates={}
    for candidate in raw_candidates:
        if not isinstance(candidate,dict) or not isinstance(candidate.get('id'),str) or not candidate['id'] or candidate['id'] in candidates:
            raise PatternLayoutExportError('invalid_source_fragment')
        candidates[candidate['id']]=candidate
    used_source_ids=set()
    for placement in placements:
        if not isinstance(placement,dict):
            raise PatternLayoutExportError('invalid_numeric_value')
        candidate=candidates.get(placement.get('piece_id'))
        if candidate is None:
            raise PatternLayoutExportError('invalid_source_fragment')
        sid=candidate.get('source_id')
        if not isinstance(sid,str) or sid not in declared:
            raise PatternLayoutExportError('invalid_source_fragment')
        used_source_ids.add(sid)
    from .plt_parser import DEFAULT_UNITS_PER_INCH, curve_approximation_warning
    parsed_sources={}
    for sid in sorted(used_source_ids):
        spec,raw_bytes=declared[sid]
        flags=layout_parse_flags(spec.get('source_metadata'))
        flags.update(layout_parse_flags(spec))
        parsed,paths=source_paths(
            raw_bytes,
            apply_page_offsets=flags.get('page_x_offsets_applied',False),
            apply_command_boundaries=flags.get('layout_command_boundaries_applied',False),
            command_boundaries_version=flags.get('layout_command_boundaries_version',1),
        )
        acknowledged=spec.get('acknowledged_source_warnings',[])
        if not isinstance(acknowledged,list): acknowledged=[]
        unconfirmed=[];unsupported=[]
        for warning in parsed['warnings']:
            if '绘图速度 VS' in warning or 'LB 文字按固定 8pt 兼容显示' in warning:continue
            if ('已跳过未支持' in warning or '已跳过无法识别' in warning
                    or warning == curve_approximation_warning(.05)):
                if warning not in acknowledged:unconfirmed.append(warning)
            else:unsupported.append(warning)
        if unsupported:raise PatternLayoutExportError('source_semantics_not_faithful')
        if unconfirmed:raise PatternLayoutExportError('source_warning_confirmation_required')
        m=parsed['metrics']; units=m['units_per_inch']/25.4
        parsed_sources[sid]={
            'metrics':m,
            'units':units,
            'lookup':{p['id']:p for p in paths},
            'phase_prefix':source_phase_prefixes(paths),
            'text_by_id':{s['id']:s for s in parsed['shapes'] if s['type']=='text'},
        }
    out_units=DEFAULT_UNITS_PER_INCH/25.4
    output=['IN;','PA;']
    expected=[]
    expected_text=[]
    for placement in placements:
        candidate=candidates[placement['piece_id']]
        src_ctx=parsed_sources[candidate['source_id']]
        m=src_ctx['metrics']; units=src_ctx['units']
        lookup=src_ctx['lookup']; phase_prefix=src_ctx['phase_prefix']; text_by_id=src_ctx['text_by_id']
        angle=finite(placement.get('rotation_deg',0),'rotation_deg')
        rad=math.radians(angle); c,s=math.cos(rad),math.sin(rad)
        mirror=placement.get('mirror_x',False)
        if not isinstance(mirror,bool): raise PatternLayoutExportError('invalid_numeric_value')
        anchor=placement.get('anchor',{'x':0,'y':0})
        ax,ay=finite(anchor['x'],'anchor.x'),finite(anchor['y'],'anchor.y')
        dx,dy=finite(placement['x'],'x'),finite(placement['y'],'y')
        def layout_point(p):
            x,y=p[0]-ax,p[1]-ay
            if mirror: x=-x
            return c*x-s*y+dx, s*x+c*y+dy
        def transform(p):
            layout=layout_point(p)
            return [layout[0]*out_units,-layout[1]*out_units]
        cut_mode=_placement_cut_mode(placement,lay_mode,schema)
        fold=None
        if cut_mode != 'normal' and placement.get('fold_edge') is not None:
            fold=_validate_fold_edge(placement['fold_edge'],candidate,lookup,allow_markings=cut_mode=='unfolded')
        export_fragments=_fold_export_fragments(candidate,cut_mode,fold)
        if cut_mode=='on_fold':
            fold_y=0
            if fold_side=='bottom':
                fold_y=_fold_number(document['fabric']['width_mm'])/2
            for edge_point in (fold['a'],fold['b']):
                if abs(layout_point(edge_point)[1]-fold_y)>fold['tol']:_fold_error()
            for fragment,_chain,reflected in export_fragments:
                path=lookup.get(fragment['path_id'])
                for t in (fragment['t0'],fragment['t1']):
                    y=layout_point(_fold_export_point(path,fragment['segment_index'],t,reflected,fold['axis']))[1]
                    if fold_side=='top':
                        if y<-fold['body_tol']:_fold_error()
                    elif y>fold_y+fold['body_tol']:_fold_error()
        previous=None
        for fragment,chain,reflected in export_fragments:
            path=lookup.get(fragment['path_id'])
            index=fragment['segment_index']
            if path is None or isinstance(index,bool) or not isinstance(index,int) or not 0<=index<len(path['points'])-1:
                raise PatternLayoutExportError('invalid_source_fragment')
            t0,t1=finite(fragment['t0'],'t0'),finite(fragment['t1'],'t1')
            if not 0<=t0<t1<=1: raise PatternLayoutExportError('invalid_source_fragment')
            a,b=path['points'][index:index+2]
            pa=transform(_fold_export_point(path,index,t0,reflected,fold['axis'] if fold is not None else None))
            pb=transform(_fold_export_point(path,index,t1,reflected,fold['axis'] if fold is not None else None))
            style=path['segment_styles'][index]
            lt=style['lt_argument'] or ''
            key=(path['id'],index,t1,lt,style.get('lt_generation'),style.get('line_width_units',path.get('line_width_units')),chain)
            continuous = _phase_continuous(previous, path, index, t0, lt, style, chain)
            if lt:
                try: lt_values=[float(v) for v in lt.replace(',',' ').split()]
                except ValueError: lt_values=[]
                if len(lt_values)==3 and lt_values[0]==2 and lt_values[1]>0 and lt_values[2]==1:
                    period=lt_values[1]; half=period/2
                    length=math.dist(a,b); prefix=phase_prefix[path['id']][index]
                    begin,end=prefix+t0*length,prefix+t1*length
                    cycle=math.floor(begin/period)
                    while cycle*period<end:
                        lo,hi=max(begin,cycle*period),min(end,cycle*period+half)
                        if hi>lo and length>0:
                            u0,u1=(lo-prefix)/length,(hi-prefix)/length
                            axis=fold['axis'] if fold is not None else None
                            da=transform(_fold_export_point(path,index,u0,reflected,axis))
                            db=transform(_fold_export_point(path,index,u1,reflected,axis))
                            output.extend(['PU;','IN;','PA;',f'SP{path["pen"]};','LT'+lt+';'])
                            width=style.get('line_width_units',path.get('line_width_units'))
                            if width is not None: output.append('PW'+hpgl_decimal(width)+';')
                            output.extend(['PU'+','.join(hpgl_decimal(v) for v in da)+';','PD'+','.join(hpgl_decimal(v) for v in db)+';'])
                            expected.append({'a':da,'b':db,'pen':path['pen'],'lt':lt,'width':width})
                        cycle+=1
                    previous=None
                    continue
                if not continuous and (index!=0 or t0!=0):
                    raise PatternLayoutExportError('line_type_phase_not_faithful')
            if not continuous:
                output.extend(['PU;','IN;','PA;',f'SP{path["pen"]};','LT'+lt+';'])
                width=style.get('line_width_units',path.get('line_width_units'))
                if width is not None: output.append('PW'+hpgl_decimal(width)+';')
                output.append('PU'+','.join(hpgl_decimal(v) for v in pa)+';')
            if continuous and previous[5]!=style.get('line_width_units',path.get('line_width_units')):
                width=style.get('line_width_units',path.get('line_width_units'))
                if width is None:raise PatternLayoutExportError('source_semantics_not_faithful')
                output.append('PW'+hpgl_decimal(width)+';')
            output.append('PD'+','.join(hpgl_decimal(v) for v in pb)+';')
            expected.append({'a':pa,'b':pb,'pen':path['pen'],'lt':lt,'width':style.get('line_width_units',path.get('line_width_units'))})
            previous=key
        output.append('PU;')
        for text_id in candidate.get('text_ids',[]):
            if text_id not in text_by_id: raise PatternLayoutExportError('invalid_source_fragment')
            if mirror or angle%360: raise PatternLayoutExportError('label_pose_not_faithful')
            label=text_by_id[text_id]; txt=label['text']
            if any(ord(ch)<32 or ch in ';\x03' for ch in txt): raise PatternLayoutExportError('label_control_not_supported')
            p=transform([(label['point']['x']-m['min_x'])/units,(m['max_y']-label['point']['y'])/units])
            output.extend([f'SP{label["pen"]};','PU'+','.join(hpgl_decimal(v) for v in p)+';','LB'+txt+'\x03'])
            expected_text.append({'point':p,'pen':label['pen'],'text':txt})
    if not expected: raise PatternLayoutExportError('no_selected_fragments')
    result=''.join(output).encode('utf-8')
    from .pattern_layout_verify import verify_export
    verify_export(result,expected,expected_text)
    return result
