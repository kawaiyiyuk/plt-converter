"""仅在一次 PDF 转 PLT 内复用裁剪完成的纯矢量笔画。"""
from array import array

from .pdf_to_plt import OutputSegmentLimit, _edge_position, append_contiguous_shape, unique_visible_runs


# 记录裁剪后的双精度坐标和每一笔的边界，不把完整页面对象留到下一轮。
# 空间不足只影响复用。不可截断一页，未收完的页仍由原路径重算。
_MAX_BYTES = 24 * 1024 * 1024


class VectorReplay:
    def __init__(self):
        self.pages = {}
        self.remaining = _MAX_BYTES

    def extract(self, page, units, fitz, remaining, crop, **options):
        from .pdf_to_plt import _extract_page as extract_page

        budget = options['curve_budget']
        if budget.relaxed:
            self.pages.clear()
            return extract_page(page, units, fitz, remaining, crop, **options)
        # 文档、比例、裁边、方向均由调用者在本次任务内固定。普通回退会恢复页框。
        key = page.number, frozenset(options.get('excluded_seqnos') or ())
        merge = options.get('seen_edges') is not None
        saved = self.pages.get(key)
        # 首轮保留全部笔画，可重新按整张图的真实偏移去重。反向复用则不成立。
        if saved is not None and saved.merged_only and not merge:
            return extract_page(page, units, fitz, remaining, crop, **options)
        if saved is not None:
            return saved.replay(remaining, **options)
        if self.remaining <= 0:
            return extract_page(page, units, fitz, remaining, crop, **options)

        entry = _Strokes(self.remaining, merge)
        prior = budget.can_relax
        budget.can_relax = False
        try:
            result = extract_page(page, units, fitz, remaining, crop, record=entry, **options)
        finally:
            entry.can_relax = budget.can_relax
            budget.can_relax |= prior
        # 扫描图、水印、图片略过等证据必须每轮重新检查。
        if entry.data and result['source_type'] == 'vector' and 'image_warnings' not in result:
            entry.width = result['width_units']
            entry.height = result['height_units']
            self.pages[key] = entry
            self.remaining -= len(entry.data) * entry.data.itemsize
        return result


class _Strokes:
    def __init__(self, capacity, merged_only):
        self.data = array('d')
        self.limit = capacity // self.data.itemsize
        self.merged_only = merged_only

    def append(self, points, first, crop, units):
        if len(self.data) + 1 + len(points) * 2 > self.limit:
            self.data = None
            return
        # 负长度标出新的 PDF 绘制对象，避免回放时跨对象接笔。
        self.data.append(-len(points) if first else len(points))
        for p in points:
            self.data.append((p.x - crop.x0) * units / 72)
            self.data.append((crop.y1 - p.y) * units / 72)

    def replay(self, remaining, *, curve_budget, seen_edges=None, page_offset=(0, 0), grid_edge=None, **_):
        curve_budget.can_relax |= self.can_relax
        shapes = []
        drawing = []
        stream = iter(self.data)

        def placed(p):
            return _edge_position(p[0], p[1], page_offset, grid_edge)

        for size in stream:
            if size < 0:
                shapes.extend(drawing)
                drawing = []
            points = [(next(stream), next(stream)) for _ in range(abs(int(size)))]
            runs = ((points,) if seen_edges is None else
                    unique_visible_runs(points, seen_edges, placed, curve_budget))
            for run in runs:
                remaining -= len(run) - 1
                if remaining < 0:
                    raise OutputSegmentLimit()
                append_contiguous_shape(drawing, [{'x': x, 'y': y} for x, y in run])
        shapes.extend(drawing)
        return dict(width_units=self.width, height_units=self.height, shapes=shapes, source_type='vector')
