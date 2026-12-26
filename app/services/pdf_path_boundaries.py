"""Recover PDF subpaths, white pens, and soft masks lost in compact drawings."""
from functools import lru_cache

from .pdf_dash_geometry import _page_derotation, _Stroke
from .pdf_to_plt import PdfNativeClipError
from .pdf_soft_masks import MaskPaint, _MAX_PAGE_MASK_PIXELS, page_has_soft_masks


_ERROR = '无法可靠还原 PDF 的填充或白色遮盖，请改用 PDF 纸张转换。'


def _needs_moves(drawing):
    # Only adjacent ordinary segments may have lost a moveto. Rectangles
    # and quads are already independent closed subpaths.
    previous = None
    for item in drawing['items']:
        if item[0] in ('l', 'c'):
            if previous == item[1]:
                return True
            previous = item[-1]
        else:
            previous = None
    return False


def white_pen(drawing):
    return (drawing.get('type') in ('s', 'fs') and not drawing.get('_uncertain_opacity')
            and not drawing.get('_frame_restored')
            and drawing.get('stroke_opacity') == 1 and tuple(drawing.get('color') or ()) == (1, 1, 1)
            and drawing.get('width', 0) > 0)


def _restored_frame_edges(page, drawings, fitz):
    """Locate white border pens painted over by a later, solid frame.

    In exported tiles the margin is often a white filled/stroked rectangle
    and its inner edge is stroked again in black. The black frame covers
    that half-pen entirely. Cutting out the white stroke as well as the
    fill would introduce a false gap at every join.
    """
    if not any(white_pen(d) and d['type'] == 'fs' for d in drawings):
        return set()
    width, height = page.rect.width, page.rect.height
    if page.rotation in (90, 270):
        width, height = height, width
    strokes = {}
    strips = {}
    for i, d in enumerate(drawings):
        if ((d.get('level', 0) != 0 and d.get('type') == 's') or d.get('stroke_opacity') != 1 or
                d.get('dashes') not in (None, '', '[] 0') or len(d.get('items', ())) != 1):
            continue
        item = d['items'][0]
        pen = d.get('width', 0)
        if pen <= 1 and white_pen(d) and d['type'] == 'fs' and d.get('fill_opacity') == 1 and d.get('fill') == (1,1,1) and item[0] == 're':
            x0, y0, x1, y1 = fitz.Rect(item[1]).normalize()
            if y0 <= .001 and y1 >= height-.001:
                if x0 <= .001 and 0 < x1 < width/2:
                    strips['left'] = (x1, i, pen)
                if x1 >= width-.001 and width/2 < x0 < width:
                    strips['right'] = (x0, i, pen)
            if x0 <= .001 and x1 >= width-.001:
                if y0 <= .001 and 0 < y1 < height/2:
                    strips['top'] = (y1, i, pen)
                if y1 >= height-.001 and height/2 < y0 < height:
                    strips['bottom'] = (y0, i, pen)
        elif d['type'] == 's' and d.get('color') == (0, 0, 0):
            if item[0] == 'l':
                strokes[tuple(sorted((tuple(item[1]), tuple(item[2]))))] = (i, pen)
            elif item[0] == 're':
                rect = fitz.Rect(item[1]).normalize()
                corners = (rect.tl, rect.tr, rect.br, rect.bl, rect.tl)
                for a, b in zip(corners, corners[1:]):
                    strokes[tuple(sorted((tuple(a), tuple(b))))] = (i, pen)
    if len(strips) != 4:
        return set()
    left, top, right, bottom = (strips[k][0] for k in ('left','top','right','bottom'))
    edges = (((left, top), (left, bottom)), ((left, top), (right, top)),
             ((right, top), (right, bottom)), ((left, bottom), (right, bottom)))
    last = max(i for _, i, _ in strips.values())
    for side, edge in zip(('left','top','right','bottom'), edges):
        i, width = strokes.get(edge, (-1, 0))
        if i <= last or width < strips[side][2]:
            return set()
    return {i for _, i, _ in strips.values()}


def _fill_items(commands, ctm, fitz):
    matrix = fitz.Matrix(*ctm)
    for kind, *points in commands:
        if kind == 'h':
            current = start
            yield ('m',)
            continue
        mapped = [tuple(fitz.Point(point) * matrix) for point in points]
        if kind == 'm':
            start = mapped[0]
            yield ('m',)
        else:
            yield (kind, current, *mapped)
        current = mapped[-1]


@lru_cache(maxsize=1)
def _device_type(mupdf):
    class Probe(mupdf.FzPathWalker2):
        """First pass keeps only the last endpoint, never a page's commands."""
        def __init__(self):
            super().__init__()
            self.use_virtual_moveto()
            self.use_virtual_lineto()
            self.use_virtual_curveto()
            self.use_virtual_closepath()

        def walk(self, path, save=False):
            self.last = None
            self.drawn = self.shared = False
            self.commands = [] if save else None
            mupdf.fz_walk_path(path, self, self.m_internal)
            return self.commands

        def moveto(self, ctx, x, y):
            if self.last == (x, y):
                self.shared = True
            self.last = None
            if self.commands is not None:
                self.commands.append(('m', (x, y)))

        def lineto(self, ctx, x, y):
            self.drawn = True
            self.last = x, y
            if self.commands is not None:
                self.commands.append(('l', self.last))

        def curveto(self, ctx, a, b, c, d, x, y):
            self.drawn = True
            self.last = x, y
            if self.commands is not None:
                self.commands.append(('c', (a, b), (c, d), self.last))

        def closepath(self, ctx):
            self.last = None
            if self.commands is not None:
                self.commands.append(('h',))

    class Device(mupdf.FzDevice2):
        def __init__(self, groups, output, fitz, text_clips=False, mask_bounds=None):
            super().__init__()
            self.walker = Probe()
            self.groups = groups
            self.output = output
            self.fitz = fitz
            self.error = None
            self.position = {}
            self.windows = [None] if text_clips else []
            self.mask_paint = None
            self.mask_bounds = mask_bounds
            self.mask_pixels_left = _MAX_PAGE_MASK_PIXELS
            self.mask_windows = [None] if mask_bounds is not None else []
            if text_clips or self.mask_windows:
                for name in ('clip_text', 'pop_clip', 'clip_stroke_path', 'clip_image_mask',
                             'clip_stroke_text'):
                    getattr(self, 'use_virtual_' + name)()
                if 'clip' not in groups:
                    self.use_virtual_clip_path()
            if self.mask_windows:
                for name in ('begin_mask', 'end_mask', 'begin_tile', *mask_operations):
                    getattr(self, 'use_virtual_' + name)()
            for kind in groups:
                self.position[kind] = 0
                getattr(self, 'use_virtual_' + kind + '_path')()

        def fill_path(self, ctx, path, even_odd, ctm, *args):
            self._read('fill', path, ctm, even_odd=even_odd)
            self._forward_mask('fill_path', path, even_odd, ctm, *args)

        def clip_path(self, ctx, path, even_odd, ctm, *args):
            if 'clip' in self.groups:
                self._read('clip', path, ctm, even_odd=even_odd)
            self._inherit_clip('clip_path', path, even_odd, ctm, *args)

        def clip_stroke_path(self, ctx, *args):
            self._inherit_clip('clip_stroke_path', *args)

        def clip_image_mask(self, ctx, *args):
            self._inherit_clip('clip_image_mask', *args)

        def clip_stroke_text(self, ctx, *args):
            if self.mask_paint is not None:
                self._forward_mask('clip_stroke_text', *args)
            elif self.windows:
                self.error = ValueError('不支持描边文字剪裁')
            elif self.mask_windows:
                self.mask_windows.append(self.mask_windows[-1])

        def pop_clip(self, *args):
            if self.mask_paint is not None:
                self._forward_mask('pop_clip')
                return
            for windows in (self.windows, self.mask_windows):
                if len(windows) > 1:
                    windows.pop()

        def _inherit_clip(self, name, *args):
            if self.mask_paint is not None:
                self._forward_mask(name, *args)
                return
            for windows in (self.windows, self.mask_windows):
                if windows:
                    windows.append(windows[-1])

        def _forward_mask(self, name, *args):
            if self.mask_paint is not None and self.error is None:
                try:
                    self.mask_paint.forward(name, *args)
                except Exception as error:
                    self.error = error

        def begin_tile(self, ctx, area, view, xstep, ystep, ctm, *identity):
            # 禁用单个遮罩的图块缓存，原生路径回放与紧凑路径仍能逐一关联。
            self._forward_mask('begin_tile', area, view, xstep, ystep, ctm)
            return 0

        def _mask_commands(self, path):
            native = mupdf.FzPath(mupdf.ll_fz_keep_path(path))
            return self.walker.walk(native, save=True)

        def _mask_items(self, path, ctm):
            return tuple(_fill_items(self._mask_commands(path),
                                     tuple(getattr(ctm, key) for key in 'abcdef'), self.fitz))

        def begin_mask(self, ctx, *args):
            if self.error is not None:
                return
            try:
                if self.mask_paint is None:
                    paint = MaskPaint(mupdf, self.fitz, self._mask_items, self._mask_commands,
                                      self.mask_bounds, self.mask_pixels_left, *args)
                    self.mask_pixels_left -= paint.pixels
                    self.mask_paint = paint
                else:
                    nested_pixels = self.mask_paint.pixels
                    if nested_pixels > self.mask_pixels_left:
                        raise ValueError('PDF 软蒙版的取样面积超过服务器限制')
                    self.mask_pixels_left -= nested_pixels
                    self.mask_paint.begin(*args)
            except Exception as error:
                self.error = error

        def end_mask(self, ctx, transfer=None):
            if self.error is not None:
                return
            try:
                windows = self.mask_paint.end(transfer)
                if windows is None:
                    return
                self.mask_paint = None
                previous = self.mask_windows[-1]
                if previous is not None:
                    support, opaque = windows
                    windows = previous[0].intersection(support), previous[1].intersection(opaque)
                self.mask_windows.append(windows)
                if self.windows:
                    self.windows.append(self.windows[-1])
            except Exception as error:
                self.error = error

        def clip_text(self, ctx, text, ctm, *args):
            if self.mask_paint is not None or not self.windows:
                self._inherit_clip('clip_text', text, ctm, *args)
                return
            if self.mask_windows:
                self.mask_windows.append(self.mask_windows[-1])
            # MuPDF 在 extended drawings 里只增加 level，不返回字形剪裁对象。
            from .pdf_fill_geometry import fill_area
            try:
                commands = []
                span = text.head
                while span:
                    run = mupdf.FzTextSpan(span)
                    for i in range(span.len):
                        item = run.items(i)
                        if item.gid < 0:
                            continue
                        matrix = mupdf.FzMatrix(span.trm)
                        matrix.e, matrix.f = item.x, item.y
                        glyph = mupdf.fz_outline_glyph(run.font(), item.gid,
                                                       mupdf.fz_concat(matrix, mupdf.FzMatrix(ctm)))
                        if not glyph.m_internal:
                            if item.ucs < 0 or not chr(item.ucs).isspace():
                                raise ValueError('无法还原剪裁字形')
                            continue
                        commands.extend(self.walker.walk(glyph, save=True))
                        if len(commands) > 300000:
                            raise ValueError('剪裁文字过于复杂')
                    span = span.next
                items = _fill_items(commands, (1, 0, 0, 1, 0, 0), self.fitz)
                window = fill_area({'items': items}, self.fitz, precise=True)
                previous = self.windows[-1]
                self.windows.append(window if previous is None else previous.intersection(window))
            except Exception as error:
                # C 回调不能抛出 Python 异常，回放结束后由调用者统一处理。
                self.error = error

        def stroke_path(self, ctx, path, pen, ctm, *args):
            self._read('stroke', path, ctm, pen=pen)
            self._forward_mask('stroke_path', path, pen, ctm, *args)

        def _read(self, kind, path, ctm, *, even_odd=None, pen=None):
            if self.error is not None:
                return
            try:
                native = mupdf.FzPath(mupdf.ll_fz_keep_path(path))
                self.walker.walk(native)
                if not self.walker.drawn:
                    return  # get_cdrawings omits moveto-only paths.
                idx = self.groups[kind][self.position[kind]]
                self.position[kind] += 1
                drawing = self.output[idx]
                if self.mask_paint is not None:
                    self.output[idx] = {**drawing, '_soft_mask_source': True}
                    return
                if self.mask_windows and self.mask_windows[-1] is not None:
                    support, opaque = self.mask_windows[-1]
                    drawing = self.output[idx] = {**drawing, '_soft_mask_window': support,
                                                  '_soft_mask_opaque': opaque}
                if self.windows and self.windows[-1] is not None:
                    drawing = self.output[idx] = {**drawing, '_glyph_window': self.windows[-1]}
                if pen is None:
                    if not self.walker.shared:
                        return
                    if bool(even_odd) != drawing.get('even_odd', False):
                        raise ValueError(_ERROR)
                elif not white_pen(drawing):
                    if idx in self.fringe_pens:
                        # 保留完整线性变换。仅靠等效线宽不能判断斜切后的端头是否入窗。
                        self.output[idx] = {**drawing, '_fringe_pen': (
                            ctm.a, ctm.b, ctm.c, ctm.d, pen.linewidth)}
                    return
                matrix = tuple(getattr(ctm, k) for k in 'abcdef')
                commands = self.walker.walk(native, save=True)
                if pen is None:
                    items = tuple(_fill_items(commands, matrix, self.fitz))
                    self.output[idx] = {**drawing, '_fill_items': items}
                else:
                    pattern = tuple(mupdf.floats_getitem(pen.dash_list, i) for i in range(pen.dash_len))
                    source = _Stroke(matrix, pattern, pen.dash_phase, pen.dash_cap, pen.linewidth, commands)
                    self.output[idx] = {**drawing, '_white_stroke': source,
                                        '_miter_limit': pen.miterlimit}
            except Exception as error:
                # Never unwind a Python exception through a native callback.
                self.error = error

    mask_operations = ('fill_text', 'stroke_text', 'fill_shade', 'fill_image', 'fill_image_mask',
                       'begin_group', 'end_group', 'end_tile')

    def forward(name):
        def invoke(self, ctx, *args):
            self._forward_mask(name, *args)
        return invoke

    for operation in mask_operations:
        setattr(Device, operation, forward(operation))
    return Device


def _needs_pen_axes(drawing, scopes):
    """窗外存在与边界平行或接近平行的笔画时，回放该页的原生描边。"""
    from .pdf_to_plt import CURVE_ERROR_PT

    if drawing['type'] not in ('s', 'fs'):
        return False
    if drawing.get('dashes') not in (None, '', '[] 0'):
        # 虚线只处理单段、同轴共线的三次曲线，使用已有的实笔范围。
        if drawing['type'] != 's' or len(drawing['items']) != 1 or drawing['items'][0][0] != 'c':
            return False
        points = drawing['items'][0][1:]
        if all(len(set(axis)) > 1 for axis in zip(*points)):
            return False
    for scope in scopes:
        if scope['type'] != 'clip':
            continue
        left, top, right, bottom = scope['scissor']
        for item in drawing['items']:
            if item[0] not in ('l', 'c'):
                continue
            tolerance = CURVE_ERROR_PT if item[0] == 'c' else 0
            x, y = item[1]
            if ((abs(y - item[-1][1]) <= tolerance and (y < top or y > bottom)) or
                    (abs(x - item[-1][0]) <= tolerance and (x < left or x > right))):
                return True
    return False


def recover_path_boundaries(page, drawings, fitz, *, advisory=False, masks_only=False):
    """Replay only relevant paint types, retaining data only for ambiguous paths."""
    restored = _restored_frame_edges(page, drawings, fitz)
    if restored:
        drawings = [{**d, '_frame_restored': True} if i in restored else d
                    for i,d in enumerate(drawings)]
    # 普通页无需额外回放。只有无法由已返回的 group / clip 解释的层级才可能包含文字剪裁。
    from .pdf_to_plt import iter_native_drawing_scopes
    text_clips = any(d.get('level', 0) > len(scopes) for d, scopes in iter_native_drawing_scopes(drawings))
    mask_bounds = None
    if text_clips or any(d['type'] == 'group' for d in drawings):
        try:
            if page_has_soft_masks(page, fitz):
                size = page.rect
                width, height = (size.height, size.width) if page.rotation in (90, 270) else (size.width, size.height)
                mask_bounds = (0, 0, width, height)
        except (AttributeError, TypeError, ValueError, RuntimeError) as error:
            if advisory:
                return []
            raise PdfNativeClipError(_ERROR) from error
    fringe_pens = set()
    if not advisory and not masks_only:
        candidates = {id(d) for d, scopes in iter_native_drawing_scopes(drawings)
                      if scopes and _needs_pen_axes(d, scopes)}
        if candidates:
            fringe_pens = {i for i, d in enumerate(drawings) if id(d) in candidates}
    groups = {}
    for key, types in (('fill', ('f', 'fs')), ('clip', ('clip',)), ('stroke', ('s', 'fs'))):
        indices = [i for i, drawing in enumerate(drawings) if drawing['type'] in types]
        if (text_clips or mask_bounds is not None) and indices and key != 'clip':
            groups[key] = indices
            continue
        if masks_only and key == 'fill':
            # The frame analyzer uses only stroke positions and knockout
            # fills. It does not need hidden subpath moves inside glyphs.
            if not any(drawings[i].get('fill') == (1, 1, 1) and _needs_moves(drawings[i]) for i in indices):
                continue
        needed = white_pen if key == 'stroke' else _needs_moves
        if (key == 'stroke' and fringe_pens) or any(needed(drawings[i]) for i in indices):
            groups[key] = indices
    if not groups:
        return drawings
    output = list(drawings)
    try:
        mupdf = fitz.mupdf
        device = _device_type(mupdf)(groups, output, fitz, text_clips, mask_bounds)
        device.fringe_pens = fringe_pens
        try:
            mupdf.fz_run_page(mupdf.FzPage(page.this), device, _page_derotation(page, mupdf), mupdf.FzCookie())
        finally:
            mupdf.fz_close_device(device)
        if device.error is not None:
            raise ValueError(_ERROR) from device.error
        if any(device.position[kind] != len(indices) for kind, indices in groups.items()):
            raise ValueError(_ERROR)
        return output
    except (AttributeError, TypeError, ValueError, RuntimeError, IndexError) as error:
        if advisory:
            return []
        raise PdfNativeClipError(_ERROR) from error
