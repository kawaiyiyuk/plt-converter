"""Run only a PDF soft mask through MuPDF, keeping the source plot paths vector."""
import math
from functools import lru_cache

from .pdf_fill_geometry import fill_area


# 以物理页面坐标取样，保留非零和全不透明两个范围。每页限制原生缓冲工作量。
_MAX_MASK_PIXELS = 8_000_000
_MAX_PAGE_MASK_PIXELS = 8 * _MAX_MASK_PIXELS
_MAX_MASK_RECTANGLES = 16_384
_MAX_MASK_DEPTH = 12


@lru_cache(maxsize=1)
def soft_mask_probe(mupdf):
    class Probe(mupdf.FzDevice2):
        def __init__(self):
            super().__init__()
            self.found = False
            self.use_virtual_begin_mask()

        def begin_mask(self, *args):
            self.found = True

    return Probe


def page_has_soft_masks(page, fitz):
    from .pdf_dash_geometry import _page_derotation

    mupdf = fitz.mupdf
    probe = soft_mask_probe(mupdf)()
    try:
        mupdf.fz_run_page(mupdf.FzPage(page.this), probe, _page_derotation(page, mupdf), mupdf.FzCookie())
    finally:
        mupdf.fz_close_device(probe)
    return probe.found


def _pixel_region(bitmap, left, top, scale):
    import numpy as np
    from shapely import Polygon, box, union_all

    if not bitmap.any():
        return Polygon()
    height, width = bitmap.shape
    if bitmap.all():
        return box(left / scale, top / scale, (left + width) / scale, (top + height) / scale)
    # 合并上下相同的横向像素区间，实心大块无需逐像素输出多边形。
    rectangles = []
    previous = {}
    padding = np.zeros((height, 1), dtype=bool)
    edges = np.diff(np.concatenate((padding, bitmap, padding), axis=1), axis=1)
    for y, row in enumerate(edges):
        changes = np.flatnonzero(row)
        current = {span: previous.pop(span, y) for span in zip(changes[::2], changes[1::2])}
        for (x0, x1), y0 in previous.items():
            rectangles.append(box((left + x0) / scale, (top + y0) / scale,
                                  (left + x1) / scale, (top + y) / scale))
        if len(previous) + len(rectangles) + len(current) > _MAX_MASK_RECTANGLES:
            raise ValueError('PDF 软蒙版的有效范围过于复杂')
        previous = current
    for (x0, x1), y0 in previous.items():
        rectangles.append(box((left + x0) / scale, (top + y0) / scale,
                              (left + x1) / scale, (top + height) / scale))
    return union_all(rectangles)


class _VectorMask:
    """Recover support for vector paint in normal transparency groups."""
    def __init__(self, mupdf, fitz, read_items, read_commands, bounds, luminosity, colorspace, backdrop, params):
        from shapely import Polygon, box

        self.fitz = fitz
        self.read_items = read_items
        self.read_commands = read_commands
        self.luminosity = luminosity
        self.mupdf = mupdf
        area = box(*bounds)
        backdrop_value = self.gray(colorspace, backdrop, params) if luminosity else 0.
        self.visible = area if backdrop_value > 0 else Polygon()
        self.opaque = area if backdrop_value == 1 else Polygon()
        self.clips = [area]
        self.remaining_paths = 32

    def gray(self, colorspace, color, params):
        if colorspace is None or color is None:
            return 0.
        gray, *_ = self.mupdf.ll_fz_convert_color(
            colorspace, color, self.mupdf.ll_fz_device_gray(), None, params)
        return gray

    def stroke(self, path, pen, ctm):
        from shapely import Polygon, union_all
        from .pdf_dash_geometry import _Stroke
        from .pdf_paint_visibility import _pen_masks

        clip = self.clips[-1]
        if clip.is_empty:
            return Polygon()
        if pen.linewidth <= 0 or pen.start_cap != pen.end_cap or pen.linejoin not in (0, 1, 2):
            raise ValueError('无法按矢量还原 PDF 蒙版描边')
        commands = self.read_commands(path)
        if not commands:
            return Polygon()
        matrix = tuple(getattr(ctm, key) for key in 'abcdef')
        pattern = tuple(self.mupdf.floats_getitem(pen.dash_list, i) for i in range(pen.dash_len))
        cap = pen.dash_cap if pattern else pen.start_cap
        if cap not in (0, 1, 2):
            raise ValueError('无法按矢量还原 PDF 蒙版端头')
        ink = {'_white_stroke': _Stroke(matrix, pattern, pen.dash_phase, cap, pen.linewidth, commands),
               'lineJoin': pen.linejoin, '_miter_limit': pen.miterlimit}
        return union_all(list(_pen_masks(ink, self.fitz, None, self.fitz.Rect(clip.bounds), clip)))

    def resolve(self, name, *args):
        from shapely import get_num_coordinates

        if name in ('fill_path', 'clip_path', 'stroke_path'):
            self.remaining_paths -= 1
            if self.remaining_paths < 0:
                return False
            path, style, ctm, *rest = args
            if name == 'stroke_path':
                area = self.stroke(path, style, ctm)
            else:
                area = fill_area({'items': self.read_items(path, ctm), 'even_odd': bool(style)},
                                 self.fitz, precise=True).intersection(self.clips[-1])
            if get_num_coordinates(area) > 8192:
                return False
            if name == 'clip_path':
                self.clips.append(area)
            elif not area.is_empty:
                colorspace, color, alpha, params = rest
                gray = self.gray(colorspace, color, params) if self.luminosity else 1.
                if alpha > 0 and gray > 0:
                    self.visible = self.visible.union(area)
                elif alpha == 1:
                    self.visible = self.visible.difference(area)
                if alpha == 1 and gray == 1:
                    self.opaque = self.opaque.union(area)
                elif alpha > 0 and gray < 1:
                    self.opaque = self.opaque.difference(area)
                if get_num_coordinates(self.visible) + get_num_coordinates(self.opaque) > 16_384:
                    return False
            return True
        if name == 'pop_clip':
            self.clips.pop()
            return bool(self.clips)
        if name == 'begin_group':
            _bounds, _colorspace, _isolated, knockout, blendmode, alpha = args
            return not knockout and blendmode == 0 and alpha == 1
        return name == 'end_group'


class MaskPaint:
    """Create an alpha-only surface and let MuPDF render the mask on it."""
    def __init__(self, mupdf, fitz, read_items, read_commands, bounds, limit, area, *args):
        self.mupdf = mupdf
        self.depth = 1
        self.device = None
        self.pixels = 0
        self.raster_over_budget = False
        self.vector = None
        clipped = (max(bounds[0], area.x0), max(bounds[1], area.y0),
                   min(bounds[2], area.x1), min(bounds[3], area.y1))
        x0, y0, x1, y1 = clipped
        if x0 >= x1 or y0 >= y1:
            return
        limit = min(limit, _MAX_MASK_PIXELS)
        scale = 4
        while scale >= 1:
            left, top = math.floor(x0 * scale), math.floor(y0 * scale)
            right, bottom = math.ceil(x1 * scale), math.ceil(y1 * scale)
            pixels = (right - left) * (bottom - top)
            if pixels <= limit:
                break
            scale //= 2
        if scale < 1 and limit > 0:
            # A0 略超整数采样上限时，按实际面积缩减像素密度。
            scale = .998 * math.sqrt(limit / ((x1 - x0) * (y1 - y0)))
            left, top = math.floor(x0 * scale), math.floor(y0 * scale)
            right, bottom = math.ceil(x1 * scale), math.ceil(y1 * scale)
            pixels = (right - left) * (bottom - top)
        if scale < .75 or pixels > limit:
            # 全页 A0 等大幅面仍可解析普通矢量遮罩，无需为此申请整面像素。
            self.raster_over_budget = True
        else:
            self.bounds = (left, top, right, bottom)
            self.scale = scale
            self.pixels = pixels
            self.pixmap = mupdf.fz_new_pixmap_with_bbox(
                mupdf.FzColorspace(), mupdf.FzIrect(*self.bounds), mupdf.FzSeparations(), 1)
            mupdf.fz_clear_pixmap(self.pixmap)
            self.device = mupdf.fz_new_draw_device(
                mupdf.FzMatrix(scale, 0, 0, scale, 0, 0), self.pixmap)
            area = mupdf.FzRect(*clipped)
            self.forward('begin_mask', area.internal(), *args)
        try:
            self.vector = _VectorMask(mupdf, fitz, read_items, read_commands, clipped, *args)
        except (RuntimeError, TypeError, ValueError):
            # 按原生绘制结果取样，兼容非 DeviceGray 和特殊色彩空间。
            pass

    def forward(self, name, *args):
        if self.vector is not None:
            from shapely.errors import GEOSException

            try:
                if not self.vector.resolve(name, *args):
                    self.vector = None
            except (GEOSException, IndexError, RuntimeError, TypeError, ValueError):
                self.vector = None
        if self.device is not None:
            getattr(self.mupdf, 'll_fz_' + name)(self.device.m_internal, *args)

    def begin(self, *args):
        self.depth += 1
        if self.depth > _MAX_MASK_DEPTH:
            raise ValueError('PDF 软蒙版的嵌套深度过高')
        self.forward('begin_mask', *args)

    def end(self, transfer):
        from shapely import Polygon

        self.depth -= 1
        exact = self.vector if self.depth == 0 and transfer is None else None
        if transfer is None:
            self.forward('end_mask')
        else:
            self.forward('end_mask_tr', transfer)
        if self.depth:
            return None
        if self.device is None:
            if exact is not None:
                return exact.visible, exact.opaque
            if self.raster_over_budget:
                raise ValueError('PDF 软蒙版的取样面积超过服务器限制')
            empty = Polygon()
            return empty, empty
        if exact is not None:
            mupdf = self.mupdf
            mupdf.fz_pop_clip(self.device)
            mupdf.fz_close_device(self.device)
            self.device = None
            return exact.visible, exact.opaque

        # 蒙版本身从未画到页面上。用全覆盖笔刷测其覆盖率，再通过结果限制原笔迹。
        import numpy as np

        mupdf = self.mupdf
        left, top, right, bottom = self.bounds
        try:
            path = mupdf.fz_new_path()
            mupdf.fz_rectto(path, left / self.scale, top / self.scale,
                           right / self.scale, bottom / self.scale)
            gray = mupdf.new_floats(1)
            try:
                mupdf.floats_setitem(gray, 0, 1)
                mupdf.fz_fill_path(self.device, path, 0, mupdf.FzMatrix(), mupdf.fz_device_gray(),
                                   gray, 1, mupdf.FzColorParams(mupdf.fz_default_color_params))
            finally:
                mupdf.delete_floats(gray)
            mupdf.fz_pop_clip(self.device)
        finally:
            mupdf.fz_close_device(self.device)
            self.device = None
        samples = np.frombuffer(mupdf.fz_pixmap_samples_memoryview(self.pixmap), dtype=np.uint8)
        samples = samples.reshape(bottom - top, right - left)
        opaque = samples == 255
        visible = samples > 0
        support = _pixel_region(visible, left, top, self.scale)
        if opaque.sum() == visible.sum():
            return support, support
        return support, _pixel_region(opaque, left, top, self.scale)
