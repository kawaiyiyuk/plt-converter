"""保留原子面，用原线独立支持提案；有界/借边本身不等于真实裁片。"""
import math
from functools import lru_cache
from shapely import STRtree, prepare
from shapely.errors import GEOSException
from shapely.geometry import LineString,Polygon,Point,GeometryCollection,box
from shapely.ops import unary_union,polygonize_full
from .network_components import ScenarioNetworkCache, partition_network
from .scenario_coverage import ScenarioCoverage
from .rectangular_exclusion import RectangularExclusions, rectangle_sides

def polygon_parts(g):return [p for p in getattr(g,'geoms',[g]) if p.geom_type=='Polygon' and not p.is_empty]
def nearby_contains(outer,inner,params):
    if outer.area<=inner.area:return False
    area=inner.difference(outer).area
    return area<=params['near_containment_outside_mm2'] and area/inner.area<=params['near_containment_relative']
def shell_of_network(lines,region,eps,delta,area_epsilon):
    net=unary_union(lines);faces,_,_,invalid=polygonize_full(net);fill=unary_union([Polygon(f.exterior) for f in faces.geoms]);witness=[]
    for p in polygon_parts(fill):
        missing=region.difference(p).area;outside=p.difference(region.buffer(delta)).area
        if missing<=area_epsilon and outside<=area_epsilon:witness.append({'area_mm2':p.area,'missing_area_mm2':missing,'outside_near_band_area_mm2':outside})
    return {'complete':bool(witness),'valid_shells':witness,'invalid_ring_count':len(invalid.geoms),'missing_area_mm2':region.difference(fill).area}
def support_refs(poly,paths,eps,*,path_index=None):
    refs=[];band=poly.boundary.buffer(eps)
    if band.is_empty:
        return refs
    minx,miny,maxx,maxy=band.bounds
    prepare(band)
    if path_index is not None:
        for idx in path_index.query_path_indices((minx,miny,maxx,maxy)):
            source=path_index.paths[idx];dist=0.
            points=source['points'];styles=source.get('segment_styles',());lengths=path_index.seg_lengths[idx]
            for si,(a,b) in enumerate(zip(points,points[1:])):
                length=lengths[si]
                if length<=eps:continue
                if max(a[0],b[0])<minx or min(a[0],b[0])>maxx or max(a[1],b[1])<miny or min(a[1],b[1])>maxy:
                    dist+=length;continue
                line=LineString([a,b])
                if band.disjoint(line):
                    dist+=length;continue
                hit=line.intersection(band)
                for g in getattr(hit,'geoms',[hit]):
                    if g.geom_type!='LineString' or g.length<=eps:continue
                    ts=[line.project(Point(v))/length for v in g.coords];t0=max(0,min(ts));t1=min(1,max(ts))
                    refs.append({'path_id':source['id'],'segment_index':si,'t0':t0,'t1':t1,'a':[a[k]+(b[k]-a[k])*t0 for k in (0,1)],'b':[a[k]+(b[k]-a[k])*t1 for k in (0,1)],'style':styles[si] if si<len(styles) else None,'distance_from_path_start_mm':dist+t0*length,'assignment':'source_boundary_observation'})
                dist+=length
        return refs
    for source in paths:
        dist=0.
        for si,(a,b) in enumerate(zip(source['points'],source['points'][1:])):
            line=LineString([a,b]);length=line.length
            if length<=eps:continue
            if max(a[0],b[0])<minx or min(a[0],b[0])>maxx or max(a[1],b[1])<miny or min(a[1],b[1])>maxy:
                dist+=length;continue
            if band.disjoint(line):
                dist+=length;continue
            hit=line.intersection(band)
            for g in getattr(hit,'geoms',[hit]):
                if g.geom_type!='LineString' or g.length<=eps:continue
                ts=[line.project(Point(v))/length for v in g.coords];t0=max(0,min(ts));t1=min(1,max(ts))
                refs.append({'path_id':source['id'],'segment_index':si,'t0':t0,'t1':t1,'a':[a[k]+(b[k]-a[k])*t0 for k in (0,1)],'b':[a[k]+(b[k]-a[k])*t1 for k in (0,1)],'style':source['segment_styles'][si] if si<len(source['segment_styles']) else None,'distance_from_path_start_mm':dist+t0*length,'assignment':'source_boundary_observation'})
            dist+=length
    return refs

def report_progress(callback, phase, completed, total):
    """只报告已完成的工作量；展示回调失败不影响几何结果或原有异常。"""
    if callback is not None:
        try:
            callback(phase, completed, total)
        except Exception:
            pass


def _borrowed_root_edge_check(roots, eps):
    root_polygons = [root['poly'] for root in roots]
    root_boundaries = [polygon.boundary for polygon in root_polygons]
    root_sources = [frozenset(root['source_ids']) for root in roots]
    root_tree = STRtree(root_polygons)

    def shares_root_edge(index, polygon, boundary):
        return (root_boundaries[index].intersection(boundary).length > eps
                and not polygon.equals(root_polygons[index]))

    @lru_cache(maxsize=256)
    def boundary_checks(polygon):
        boundary = polygon.boundary
        # Bounding boxes only exclude disjoint pairs. Each remaining pair
        # still uses the original precision check when a scenario needs it.
        indices = root_tree.query(boundary)
        # Dense overlaps can have thousands of possible pairs per boundary.
        # Keep only the boundary in the cache in this case.
        if indices.size > 256:
            return boundary, None
        indices.sort()
        return boundary, dict.fromkeys(indices)

    def borrows_edge(polygon, excluded):
        boundary, checks = boundary_checks(polygon)
        if checks is None:
            indices = root_tree.query(boundary)
            indices.sort()
            return any(root_sources[index].isdisjoint(excluded) and shares_root_edge(index, polygon, boundary)
                       for index in indices)
        for index, shares_edge in checks.items():
            if not root_sources[index].isdisjoint(excluded):
                continue
            if shares_edge is None:
                shares_edge = shares_root_edge(index, polygon, boundary)
                checks[index] = shares_edge
            if shares_edge:
                return True
        return False

    return borrows_edge


def discover(paths,original,frame_ids,params,eps,*,include_full_support_audit=True,include_research_audits=True,on_progress=None,path_index=None):
    report_progress(on_progress, 'outlines', 0, len(paths) + 1)
    if path_index is not None:
        lines={p['id']:path_index.lines[idx] for idx,p in enumerate(paths) if path_index.lines[idx] is not None}
    else:
        lines={p['id']:LineString(p['points']) for p in paths if len(p['points'])>=2}
    available={id:l for id,l in lines.items() if id not in frame_ids};known=list(original);records=[];alternatives=[];nextid=max([int(l['id'][1:]) for l in original]+[0])+1
    records_by_bounds = {}
    def append_record(record, bounds):
        records.append(record)
        records_by_bounds.setdefault(bounds, []).append(record)

    def add(poly,kind,proof,source_ids=None):
        nonlocal nextid
        if poly.is_empty or not poly.is_valid or poly.area<=eps**2:return
        # 空间相等的有效面必有相同包围盒，桶内仍按原顺序精确判等。
        bounds = poly.bounds
        same = next((r for r in records_by_bounds.get(bounds, ()) if r['poly'].equals(poly)), None)
        if same:
            same['proofs'].append(proof)
            return same
        record = {'poly':poly,'source_ids':source_ids or [],'kind':kind,'id':f'L{nextid:04d}','proofs':[proof]}
        nextid += 1
        append_record(record, bounds)
        return record

    for loop in original:
        record = {**loop,'proofs':[{'kind':'original_closed_path_identity','source_path_ids':loop['source_ids']}]}
        append_record(record, loop['poly'].bounds)
    # 原path中明确返回同一原顶点的闭合子链也保留，不能因path还带内部笔画而漏掉。
    for source_index, source in enumerate(paths):
        report_progress(on_progress, 'outlines', source_index, len(paths) + 1)
        if source['id'] in frame_ids:continue
        seen={}
        for j,pt in enumerate(source['points']):
            key=tuple(pt)
            if key in seen and j-seen[key]>=3:
                i=seen[key];line=LineString(source['points'][i:j+1])
                if line.is_ring and line.is_valid:
                    poly=Polygon(line)
                    add(poly,'source_subpath_closed_cycle',{'kind':'original_vertex_return_cycle','path_id':source['id'],'source_segment_indices':list(range(i,j))})
            seen[key]=j
    report_progress(on_progress, 'outlines', len(paths), len(paths) + 1)
    # Near-containment with a relative outside tolerance below one requires overlap.
    record_tree = STRtree([r['poly'] for r in records])
    original_roots = []
    for i, record in enumerate(records):
        neighbors = (record_tree.query(record['poly']) if params['near_containment_relative'] < 1
                     else range(len(records)))
        if not any(nearby_contains(records[j]['poly'], record['poly'], params) for j in neighbors if j != i):
            original_roots.append(record)
    root_anchor_ids={id for r in original_roots for id in r['source_ids']}
    path_ids = tuple(available)
    path_tree = STRtree(list(available.values()))
    non_forest_comps, forest_pids, forest_dangle_count, non_forest_pids = partition_network(
        available, path_ids, path_tree, count_forest_dangles=include_research_audits
    )
    if non_forest_pids:
        net=unary_union([available[pid] for pid in non_forest_pids])
        faces,cuts,dangles,invalid=polygonize_full(net)
    else:
        net=GeometryCollection()
        faces=cuts=dangles=invalid=GeometryCollection()
    total_dangle_count = len(dangles.geoms) + forest_dangle_count
    atomic=[]
    # EPS不变：缓存每条真实原path的buffer，再union；不buffer noded union来决定源支持。
    path_covers={pid:line.buffer(eps) for pid,line in available.items()};path_bounds={pid:line.bounds for pid,line in available.items()};path_lengths={pid:line.length for pid,line in available.items()};coverage_audit=[]
    # 这项独立链证书要求所有周边由完整的非借用原path支持；没有面积门槛。
    _support_base_cache = {}
    _support_result_cache = {}

    def complete_path_support(poly,exclude=frozenset()):
        wkb = poly.wkb
        base = _support_base_cache.get(wkb)
        if base is None:
            boundary = poly.boundary
            band = boundary.buffer(eps)
            if band.is_empty:
                # 微小闭面的缓冲区可能为空。没有路径可查询，仍按原容差核对未覆盖周长。
                missing = boundary.length
                base = ((), missing <= eps, missing)
                _support_base_cache[wkb] = base
                return base[1], [], base[2]
            bx0, by0, bx1, by1 = band.bounds
            xmin, ymin, xmax, ymax = bx0-eps, by0-eps, bx1+eps, by1+eps
            all_ids = []
            # 索引只筛掉包围盒不相交的路径，后续条件和原路径顺序保持一致。
            for index in sorted(path_tree.query(box(xmin, ymin, xmax, ymax))):
                pid = path_ids[index]
                x0, y0, x1, y1 = path_bounds[pid]
                if (path_lengths[pid]>eps
                        and x0>=xmin and y0>=ymin and x1<=xmax and y1<=ymax
                        and available[pid].difference(band).length<=eps):
                    all_ids.append(pid)
            all_ids_tuple = tuple(all_ids)
            cover = unary_union([path_covers[pid] for pid in all_ids_tuple])
            missing = boundary.difference(cover).length
            base = (all_ids_tuple, missing<=eps, missing)
            _support_base_cache[wkb] = base
        all_ids_tuple, base_valid, base_missing = base
        if not all_ids_tuple:
            return base_valid, [], base_missing
        filtered_excluded = frozenset(pid for pid in all_ids_tuple if pid in exclude)
        if not filtered_excluded:
            return base_valid, list(all_ids_tuple), base_missing
        res_key = (wkb, filtered_excluded)
        cached_res = _support_result_cache.get(res_key)
        if cached_res is None:
            ids = [pid for pid in all_ids_tuple if pid not in filtered_excluded]
            cover = unary_union([path_covers[pid] for pid in ids])
            missing = poly.boundary.difference(cover).length
            cached_res = (missing <= eps, tuple(ids), missing)
            _support_result_cache[res_key] = cached_res
        return cached_res[0], list(cached_res[1]), cached_res[2]
    for index,f in enumerate(faces.geoms):
        poly=Polygon(f.exterior);valid,ids,missing=complete_path_support(poly);entry={'face_index':index,'poly':poly,'independent_complete_paths':valid,'complete_boundary_source_path_ids':ids,'unsupported_by_complete_paths_length_mm':missing};atomic.append(entry)
        if valid:add(poly,'multi_path_polygonized_shell',{'kind':'complete_original_paths_close_boundary','source_path_ids':ids,'atomic_face_index':index})
    # 不先把mixed整体搁置：逐个已知outer来源排除，仅在本地副本重建原闭壳。
    scenarios=[('all_source',frozenset()),('exclude_all_known_outers',frozenset(root_anchor_ids))]+[(f'exclude_{r["id"]}',frozenset(r['source_ids'])) for r in original_roots if r['source_ids']]
    report_progress(on_progress, 'outlines', len(paths) + 1, len(paths) + 1)
    scenario_audit=[]
    report_progress(on_progress, 'scenarios', 0, len(scenarios))
    scenario_coverage = ScenarioCoverage(path_covers, eps)
    borrows_edge = _borrowed_root_edge_check(original_roots, eps)
    scenario_network = ScenarioNetworkCache(
        available, path_ids, path_tree, non_forest_comps, non_forest_pids, faces, invalid, eps
    )
    all_source_filled = unary_union([Polygon(f.exterior) for f in faces.geoms])
    compact = not include_research_audits and not include_full_support_audit
    rectangle_anchors = {}
    # The index is worthwhile only for dense sets of rectangular anchors. All
    # other shapes, diagnostic runs and numerically ambiguous networks use GEOS.
    if (compact and len(scenarios) >= 32 and not scenario_network.fallback_full
            and not len(invalid.geoms) and scenario_coverage.original_coverage is not None):
        for key in root_anchor_ids:
            sides = rectangle_sides(available.get(key))
            if sides:
                rectangle_anchors[key] = sides
        if len(rectangle_anchors) < 32:
            rectangle_anchors.clear()

    rect_checks = None
    def known_shell(poly):
        return any(r['poly'].equals(poly) for r in records_by_bounds.get(poly.bounds, ()))

    for scenario_index, (name,excluded) in enumerate(scenarios):
        if excluded:
            work = {pid:line for pid,line in available.items() if pid not in excluded}
            pid = next(iter(excluded)) if len(excluded) == 1 else None
            if pid in rectangle_anchors:
                try:
                    if rect_checks is None:
                        baseline, invalid_count = scenario_network.scenario_filled_and_invalid(frozenset())
                        if invalid_count or not baseline.equals(all_source_filled):
                            rectangle_anchors.clear()
                        else:
                            rect_checks = RectangularExclusions(available, path_ids, path_tree, faces,
                                polygon_parts(baseline), original_roots, known_shell, borrows_edge, eps)
                    if rect_checks is not None and rect_checks.redundant(
                            pid, rectangle_anchors[pid], scenario_coverage.for_paths(work, excluded)):
                        report_progress(on_progress, 'scenarios', scenario_index + 1, len(scenarios))
                        continue
                except GEOSException:
                    rectangle_anchors.clear()
            filled, bad_count = scenario_network.scenario_filled_and_invalid(excluded)
            legacy_cover = unary_union(list(work.values())).buffer(eps) if include_full_support_audit else None
        else:
            work = available
            filled = all_source_filled
            bad_count = len(invalid.geoms)
            if include_full_support_audit:
                full_n = unary_union(list(available.values())) if forest_pids else net
                legacy_cover = full_n.buffer(eps)
            else:
                legacy_cover = None
        count = 0
        uncovered_length = scenario_coverage.for_paths(work, excluded)
        # 旧覆盖对照和全网路径清单用于调试，不参与闭壳判定。
        if legacy_cover is not None:
            prepare(legacy_cover)
        for poly in polygon_parts(filled):
            if compact and known_shell(poly):
                continue
            boundary = poly.boundary
            support_gap = uncovered_length(boundary)
            if include_research_audits or include_full_support_audit:
                support_record = {'scenario':name,'epsilon_mm':eps,'method':'per_original_path_buffer_then_union',
                                  'source_path_count':len(work),'boundary_length_mm':poly.length,
                                  'supported_missing_length_mm':support_gap}
                if legacy_cover is not None:
                    legacy_gap = 0.0 if legacy_cover.covers(boundary) else boundary.difference(legacy_cover).length
                    support_record['legacy_union_then_buffer_missing_length_mm'] = legacy_gap
                support_record.update(raw_polygonization_closed=True,source_points_modified=False,buffer_used_to_create_shell=False)
                coverage_audit.append(support_record)
            else:
                support_record = None
            if support_gap>eps:continue
            # 未排除任何锚时只放行完整原path链支持的壳；其他只作混合观察。
            if not excluded and not complete_path_support(poly,excluded)[0]:continue
            # 剩余壳若仍借多个现有独立outer作外围，不因换场景就整体放行。
            if borrows_edge(poly, excluded):continue
            if include_research_audits:
                proof = {'kind':'independent_network_after_anchor_exclusion' if excluded else 'complete_original_paths_close_boundary',
                         'excluded_source_path_ids':sorted(excluded)}
                if include_full_support_audit:
                    proof['source_network_path_ids'] = sorted(work)
                proof.update(boundary_source_supported=True,source_support_audit=support_record,no_new_connecting_edge=True)
            else:
                proof = {'kind':'independent_network_after_anchor_exclusion' if excluded else 'complete_original_paths_close_boundary'}
            add(poly,'multi_path_polygonized_shell',proof)
            count += 1
        if include_research_audits or include_full_support_audit:
            scenario_audit.append({'scenario':name,'excluded_source_path_ids':sorted(excluded),'proposed_shells':count,'invalid_rings':bad_count})
        report_progress(on_progress, 'scenarios', scenario_index + 1, len(scenarios))
    # 若一个外围实际上是多个已独立闭壳的组合，保备用而非吞并；内环完全内含不算这种证据。
    independent=list(records);active=[]
    for r in independent:
        if r['kind'] in ('original_closed_path','source_subpath_closed_cycle'):active.append(r);continue
        witnesses=[s for s in independent if s is not r and r['poly'].area>s['poly'].area and r['poly'].covers(s['poly']) and s['poly'].boundary.intersection(r['poly'].boundary).length>eps]
        separated=any(not a['poly'].covers(b['poly']) and not b['poly'].covers(a['poly']) for i,a in enumerate(witnesses) for b in witnesses[:i])
        if separated:alternatives.append({**r,'kind':'mixed_shell_alternative','reason':'source_composite_shell_not_single_body','proof_level':'composite_not_certified_single_body'})
        else:active.append(r)
    # 每个原子闭面都留账；不能区分的借边小片/假口采用同等级待核，不按面积决定真假。
    alt_buckets={}
    for a in alternatives:alt_buckets.setdefault(tuple(a['poly'].bounds),[]).append(a)
    active_tree = STRtree([r['poly'] for r in active])
    for f in atomic:
        poly=f['poly'];key=tuple(poly.bounds)
        if active_tree.query(poly, predicate='covered_by').size:continue
        if any(a['poly'].equals(poly) for a in alt_buckets.get(key,[])):continue
        item={'poly':poly,'source_ids':[],'kind':'source_backed_closed_face_needs_review','id':f'FACE{f["face_index"]:04d}','reason':'source_support_dependency','proof_level':'source_backed_but_independent_ownership_unproved','proofs':[{'kind':'atomic_face_boundary_only','face_index':f['face_index'],'complete_path_boundary':f['independent_complete_paths']}]}
        alternatives.append(item);alt_buckets.setdefault(key,[]).append(item)
    return active,alternatives,{'source_support_coverage_audit':coverage_audit,'source_support_method':'per_original_path_buffer_then_union','source_support_epsilon_mm':eps,'scenario_audit':scenario_audit,'atomic_faces':[{'face_index':f['face_index'],'outer':[list(p) for p in f['poly'].exterior.coords],'area_mm2':f['poly'].area,'independent_complete_paths':f['independent_complete_paths'],'complete_boundary_source_path_ids':f['complete_boundary_source_path_ids']} for f in atomic],'atomic_face_count':len(atomic),'cut_count':len(cuts.geoms),'dangle_count':total_dangle_count,'invalid_ring_count':len(invalid.geoms)}

def whole_path_owners(paths,roots,families,loop_byid,units,eps,params,*,path_index=None):
    if path_index is not None:
        lines={p['id']:path_index.lines[idx] for idx,p in enumerate(paths) if path_index.lines[idx] is not None}
    else:
        lines={p['id']:LineString(p['points']) for p in paths if len(p['points'])>=2}
    delta=params['whole_path_near_band_plotter_units']/units;owners={};shared=[];audit=[];family_conflicts=[];closed_family_support={};shared_support={};regions={r['id']:r['poly'] for r in roots};family_paths={rid:{pid for lid in lids for pid in loop_byid[lid]['source_ids']} for rid,lids in families.items()};eligibility={}
    region_bounds={rid:p.bounds for rid,p in regions.items()}
    boundary_bands={rid:p.boundary.buffer(eps) for rid,p in regions.items()}
    boundary_band_bounds={rid:b.bounds for rid,b in boundary_bands.items()}
    near_bands={rid:p.buffer(delta) for rid,p in regions.items()}
    near_band_bounds={rid:b.bounds for rid,b in near_bands.items()}
    for geom in regions.values():prepare(geom)
    for geom in boundary_bands.values():prepare(geom)
    for geom in near_bands.values():prepare(geom)
    path_family_list={pid:[rid for rid,ids in family_paths.items() if pid in ids] for pid in lines}
    for pid,line in lines.items():
        lx0,ly0,lx1,ly1=line.bounds;line_len=line.length
        common=[]
        if line_len>eps:
            for rid,band in boundary_bands.items():
                bx0,by0,bx1,by1=boundary_band_bounds[rid]
                if lx1<bx0 or lx0>bx1 or ly1<by0 or ly0>by1:continue
                if band.intersects(line) and (band.covers(line) or line.difference(band).length<=eps):common.append(rid)
        if len(common)>=2:shared.append(pid);shared_support[pid]=set(common);audit.append({'path_id':pid,'state':'protected_whole_boundary_shared','owner_loop_ids':common});continue
        family_candidates=path_family_list[pid]
        whole_original_closed=bool(line.is_valid and line.is_ring and Polygon(line).is_valid)
        if whole_original_closed and len(family_candidates)==1:
            rid=family_candidates[0];owners[pid]=rid;closed_family_support[pid]=rid;audit.append({'path_id':pid,'state':'unique_original_closed_path_family_owner','owner_loop_id':rid,'family_loop_ids':family_candidates,'whole_original_closed_path':True,'source_closed_subpath_only':False,'inside_existing_whole_path_near_band':line.difference(near_bands[rid]).length<=eps,'near_band_plotter_units':params['whole_path_near_band_plotter_units'],'near_band_mm':delta,'rule':'unique original whole closed path family identity; no coordinate/band change'});continue
        if whole_original_closed and len(family_candidates)>1:
            family_conflicts.append(pid);audit.append({'path_id':pid,'state':'original_closed_path_family_conflict','family_loop_ids':sorted(family_candidates),'whole_original_closed_path':True,'automatic_owner_chosen':False});continue
        if line_len<=eps or len(family_candidates)>1:
            eligibility[pid]=[]
            continue
        only_family=family_candidates[0] if family_candidates else None
        candidates=[]
        for rid,p in regions.items():
            if only_family is not None and only_family!=rid:continue
            rx0,ry0,rx1,ry1=near_band_bounds[rid]
            if lx1<rx0 or lx0>rx1 or ly1<ry0 or ly0>ry1:continue
            if p.contains_properly(line):
                candidates.append(rid);continue
            nb=near_bands[rid]
            if (nb.covers(line) or line.difference(nb).length<=eps) and p.intersects(line) and line.intersection(p).length>eps:
                candidates.append(rid)
        eligibility[pid]=candidates
    def external_tail_subloop_proof(pid,region):
        # 只在原开放path内返回原顶点的真实子链上判证；该子链不能兜底保留片外余尾。
        line=lines[pid]
        if line.is_ring or line.difference(region).length<=eps:return None
        points=list(line.coords);seen={}
        for j,pt in enumerate(points):
            if pt in seen and j-seen[pt]>=3:
                i=seen[pt];sub=LineString(points[i:j+1])
                if sub.is_ring and sub.is_valid:
                    poly=Polygon(sub)
                    if poly.is_valid and region.difference(poly).area<=params['structural_shell_area_epsilon_mm2']:return {'closed_subpath_point_indices':[i,j],'external_whole_path_length_mm':line.difference(region).length,'whole_path_is_closed':False,'whole_restore_blocked':True}
            seen[pt]=j
        return None
    shell_cache={};after_cache={}
    for pid,eligible in eligibility.items():
        line=lines[pid];structural=[];per={};subloop_blocks=[]
        for rid in eligible:
            region=regions[rid];subloop=external_tail_subloop_proof(pid,region)
            if subloop:per[rid]=subloop;subloop_blocks.append(rid);continue
            identity=pid in family_paths[rid] and line.is_ring
            if identity:structural.append(rid);per[rid]={'identity':True};continue
            band=boundary_bands[rid]
            if not band.intersects(line) or line.intersection(band).length<=eps:continue
            base=sorted(id for id in lines if id!=pid and (eligibility.get(id)==[rid] or closed_family_support.get(id)==rid or rid in shared_support.get(id,set())));key=(rid,tuple(base));before=shell_cache.get(key)
            if before is None:before=shell_of_network([lines[id] for id in base],region,eps,delta,params['structural_shell_area_epsilon_mm2']);shell_cache[key]=before
            after_key=(rid,tuple(sorted(base+[pid])))
            if after_key not in after_cache:after_cache[after_key]=shell_of_network([lines[id] for id in base]+[line],region,eps,delta,params['structural_shell_area_epsilon_mm2'])
            after=after_cache[after_key];repair=not before['complete'] and after['complete'];per[rid]={'identity':False,'before':before,'after':after,'repairs_shell':repair,'base_source_path_ids':base}
            if repair:structural.append(rid)
        if len(eligible)==1 and len(structural)==1:owners[pid]=structural[0];audit.append({'path_id':pid,'state':'unique_structural_whole_owner','owner_loop_id':structural[0],'per_candidate':per,'near_band_plotter_units':params['whole_path_near_band_plotter_units'],'near_band_mm':delta})
        elif subloop_blocks:audit.append({'path_id':pid,'state':'open_subpath_only_whole_path_restore_blocked','eligible_loop_ids':eligible,'per_candidate':per})
        elif len(eligible)>1:audit.append({'path_id':pid,'state':'whole_path_owner_unresolved','eligible_loop_ids':eligible,'structural_loop_ids':structural,'per_candidate':per})
    return owners,{'original_closed_family_conflict_path_ids':family_conflicts,'protected_shared_whole_path_ids':shared,'path_audit':audit,'near_band_plotter_units':params['whole_path_near_band_plotter_units'],'near_band_mm':delta,'proof_rule':'unique eligible whole-path near band AND unique source identity or closed-shell repair; no length/ratio/BBox winner'}
