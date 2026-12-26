"""Conservative native stroke bounds for PDF-to-PLT drawing counts."""
from functools import lru_cache
import math


def _bounds(rect):
    return rect.x0, rect.y0, rect.x1, rect.y1


@lru_cache(maxsize=1)
def _stroke_bounds_device(mupdf):
    class StrokeBounds(mupdf.FzDevice2):
        def __init__(self, expected):
            super().__init__()
            self.use_virtual_stroke_path()
            self.expected = expected
            self.index = 0
            self.strokes = []
            self.error = None

        def stroke_path(self, ctx, path, pen, ctm, *args):
            index = self.index
            self.index += 1
            if self.error is not None or index >= len(self.expected):
                return
            try:
                _, logged = self.expected[index]
                painted = _bounds(mupdf.ll_fz_bound_path(path, pen, ctm))
                if not all(math.isclose(a, b, rel_tol=0, abs_tol=.0001)
                           for a, b in zip(logged, painted)):
                    self.error = ValueError('绘制顺序与边界日志不一致')
                    return
                raw = _bounds(mupdf.ll_fz_bound_path(path, None, ctm))
                if raw[0] > raw[2] or raw[1] > raw[3]:
                    # An empty native stroke has a log entry but no compact drawing.
                    return
                self.strokes.append((raw, None))
                if not math.isfinite(pen.linewidth) or pen.linewidth <= 0:
                    return   # Hairline depends on output device.
                radius = pen.linewidth / 2
                factor = math.sqrt(2)  # covers square caps after an affine transform
                if pen.linejoin in (mupdf.FZ_LINEJOIN_MITER, mupdf.FZ_LINEJOIN_MITER_XPS):
                    if not math.isfinite(pen.miterlimit):
                        return
                    factor = max(factor, 2 * pen.miterlimit)
                dx = factor * radius * math.hypot(ctm.a, ctm.c)
                dy = factor * radius * math.hypot(ctm.b, ctm.d)
                x0, y0, x1, y1 = raw
                # 使用日志外框和保守墨迹外框的并集。
                box = (min(painted[0], x0 - dx), min(painted[1], y0 - dy),
                       max(painted[2], x1 + dx), max(painted[3], y1 + dy))
                self.strokes[-1] = raw, box
            except Exception as error:
                # 不让 Python 异常越过原生回调边界，回放结束后交给调用者。
                self.error = error

    return StrokeBounds


def conservative_stroke_bounds(page, drawings, fitz, bounding_log):
    """Match replayed strokes to the rendered bounds log before using them."""
    from .pdf_dash_geometry import _page_derotation

    expected = [(seq, box) for seq, (kind, box, *_) in enumerate(bounding_log) if kind == 'stroke-path']
    if not expected:
        return {}
    try:
        mupdf = fitz.mupdf
        device = _stroke_bounds_device(mupdf)(expected)
        try:
            mupdf.fz_run_page(mupdf.FzPage(page.this), device, _page_derotation(page, mupdf), mupdf.FzCookie())
        finally:
            mupdf.fz_close_device(device)
        if device.error is not None:
            raise device.error
        indexed_strokes = [(index, draw.get('rect')) for index, draw in enumerate(drawings)
                           if draw.get('type') in ('s', 'fs')]
        if device.index != len(expected) or len(device.strokes) != len(indexed_strokes):
            return {}
        if any(rect is None or not all(math.isclose(a, b, rel_tol=0, abs_tol=.0001)
                                      for a, b in zip(rect, native))
               for (_, rect), (native, _) in zip(indexed_strokes, device.strokes)):
            return {}
        return {index: ink for (index, _), (_, ink) in zip(indexed_strokes, device.strokes)}
    except (AttributeError, TypeError, ValueError, RuntimeError):
        # 旧版引擎或无法对应的原生笔画仍计入原预算。
        return {}
