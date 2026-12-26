"""Recover the centerline runs of PDF dashed strokes before any clipping."""

import math
import re
from dataclasses import dataclass
from functools import lru_cache

_DASH = re.compile(r'^\s*\[([^\]]*)\]\s*(\S+)\s*$')
_GEOMETRY_ERROR = '无法准确读取这份 PDF 的虚线'
_UNSUPPORTED_ENGINE = '当前 PDF 引擎无法准确读取虚线，请更新转换环境后重试'
_WORK_LIMIT = 'PDF 虚线路径过于复杂，无法在精度范围内完成转换'
_DOT_ERROR = '无法确定这份 PDF 零长度点线的实际尺寸'
# Spend separate error budgets on the flattened curve and the changing dash phase.
_CURVE_ERROR_PT = 0.35
_CLIP_CHORD_PT = 0.35 * 72 / 25.4


class PdfDashError(ValueError):
    """A dash cannot be represented reliably as bounded plotter strokes."""


@dataclass(frozen=True)
class _Stroke:
    matrix: tuple
    pattern: tuple
    phase: float
    cap: int
    line_width: float
    commands: list


class _WorkBudget:
    def __init__(self, remaining):
        self.remaining = remaining

    def use(self, amount=1):
        self.remaining -= amount
        if self.remaining < 0:
            raise PdfDashError(_WORK_LIMIT)


def _work_limit():
    from .pdf_to_plt import output_segment_limit

    # The output limit is enforced after clipping and deduplication. Leave
    # room for discarded paths while bounding work on the original geometry.
    return output_segment_limit() * 4


def has_dash(drawing):
    """True when a stroke's PDF dash array has any entries."""
    if drawing.get('type') not in ('s', 'fs'):
        return False
    dashes = drawing.get('dashes')
    match = _DASH.fullmatch(dashes) if isinstance(dashes, str) else None
    return bool(match and match[1].strip())


@lru_cache(maxsize=1)
def _native_device(mupdf):
    walkers = ('moveto', 'lineto', 'curveto', 'closepath')
    required = ('FzDevice2', 'FzPathWalker2', 'FzPage', 'FzMatrix', 'FzCookie',
                'FzPath', 'floats_getitem', 'll_fz_keep_path', 'fz_walk_path',
                'fz_run_page', 'fz_close_device')
    if not all(hasattr(mupdf, name) for name in required):
        raise PdfDashError(_UNSUPPORTED_ENGINE)
    if (not hasattr(mupdf.FzDevice2, 'use_virtual_stroke_path')
            or not all(hasattr(mupdf.FzPathWalker2, 'use_virtual_' + op) for op in walkers)):
        raise PdfDashError(_UNSUPPORTED_ENGINE)

    class Walker(mupdf.FzPathWalker2):
        def __init__(self, budget):
            super().__init__()
            self.use_virtual_moveto()
            self.use_virtual_lineto()
            self.use_virtual_curveto()
            self.use_virtual_closepath()
            self.commands = []
            self.budget = budget
            self.drawn = False

        def _append(self, command):
            # A native callback cannot safely unwind through the PDF engine.
            self.budget.remaining -= 1
            if self.budget.remaining >= 0:
                self.commands.append(command)

        def moveto(self, ctx, x, y):
            self._append(('m', (x, y)))

        def lineto(self, ctx, x, y):
            self.drawn = True
            self._append(('l', (x, y)))

        def curveto(self, ctx, x1, y1, x2, y2, x3, y3):
            self.drawn = True
            self._append(('c', (x1, y1), (x2, y2), (x3, y3)))

        def closepath(self, ctx):
            self._append(('h',))

    class Device(mupdf.FzDevice2):
        def __init__(self, maximum_strokes, budget):
            super().__init__()
            self.use_virtual_stroke_path()
            self.maximum_strokes = maximum_strokes
            self.budget = budget
            self.strokes = []
            self.error = None

        def stroke_path(self, ctx, path, stroke, ctm, *args):
            if self.error is not None:
                return
            try:
                if not stroke.dash_len:
                    return
                walker = Walker(self.budget)
                mupdf.fz_walk_path(
                    mupdf.FzPath(mupdf.ll_fz_keep_path(path)), walker, walker.m_internal
                )
                self.budget.use(0)
                if not walker.drawn:
                    return
                if len(self.strokes) >= self.maximum_strokes:
                    raise PdfDashError(_GEOMETRY_ERROR)
                self.budget.use(stroke.dash_len)
                pattern = tuple(
                    mupdf.floats_getitem(stroke.dash_list, index)
                    for index in range(stroke.dash_len)
                )
                self.strokes.append(_Stroke(
                    tuple(getattr(ctm, key) for key in 'abcdef'),
                    pattern, stroke.dash_phase, stroke.dash_cap, stroke.linewidth, walker.commands,
                ))
            except Exception as error:
                self.error = error

    return Device


def _page_derotation(page, mupdf):
    # Page.get_drawings() reads in unrotated coordinates. Apply the inverse
    # physical rotation during replay, including the scale from /UserUnit.
    width, height = page.rect.width, page.rect.height
    if page.rotation == 90:
        return mupdf.FzMatrix(0, -1, 1, 0, 0, width)
    if page.rotation == 180:
        return mupdf.FzMatrix(-1, 0, 0, -1, width, height)
    if page.rotation == 270:
        return mupdf.FzMatrix(0, 1, -1, 0, height, 0)
    return mupdf.FzMatrix()


def _matches_drawing(stroke, drawing):
    # Drawing sequence numbers exclude empty operations and can describe the
    # fill half of an fs pair. The dashed strokes themselves retain paint
    # order. Check their reported dash data and first primitive before pairing.
    match = _DASH.fullmatch(drawing['dashes'])
    reported = tuple(map(float, (*match[1].split(), match[2])))
    a, b, c, d, _, _ = stroke.matrix
    scale = math.sqrt(abs(a * d - b * c))
    values = (*stroke.pattern, stroke.phase)
    if len(reported) != len(values) or not all(
        math.isclose(value * scale, read, rel_tol=2e-5, abs_tol=2e-5)
        for value, read in zip(values, reported)
    ):
        return False

    if not drawing.get('items'):
        return False
    first = drawing['items'][0]
    if first[0] not in ('l', 'c'):
        return True
    start = None
    for kind, *points in stroke.commands:
        if kind == 'm':
            start = points[0]
        elif kind in ('l', 'c'):
            return first[0] == kind and all(
                math.dist(_map_point(point, stroke.matrix), expected) <= 0.025
                for point, expected in zip((start, *points), first[1:])
            )
    return False


def dash_sources(page, drawings, fitz):
    """Map dashed drawing sequence numbers to original paths and stroke state.

    Pass a page's complete drawing list including any clipping records.
    Ordinary pages require no native replay.
    """
    dashed = [drawing for drawing in drawings if has_dash(drawing)]
    if not dashed:
        return {}
    mupdf = getattr(fitz, 'mupdf', None)
    device = _native_device(mupdf)(len(dashed), _WorkBudget(_work_limit()))
    try:
        mupdf.fz_run_page(
            mupdf.FzPage(page.this), device, _page_derotation(page, mupdf), mupdf.FzCookie()
        )
    except (AttributeError, TypeError) as error:
        raise PdfDashError(_UNSUPPORTED_ENGINE) from error
    except RuntimeError as error:
        raise PdfDashError(_GEOMETRY_ERROR) from error
    finally:
        mupdf.fz_close_device(device)
    if device.error is not None:
        if isinstance(device.error, ValueError):
            raise device.error
        raise PdfDashError(_GEOMETRY_ERROR) from device.error
    if len(dashed) != len(device.strokes) or not all(
        _matches_drawing(stroke, drawing) for drawing, stroke in zip(dashed, device.strokes)
    ):
        raise PdfDashError(_GEOMETRY_ERROR)
    return {drawing['seqno']: stroke for drawing, stroke in zip(dashed, device.strokes)}


def _map_point(point, matrix):
    x, y = point
    a, b, c, d, e, f = matrix
    return a * x + c * y + e, b * x + d * y + f


def _interpolate(start, end, fraction):
    return (start[0] + (end[0] - start[0]) * fraction,
            start[1] + (end[1] - start[1]) * fraction)


def _distance_to_segment(point, start, end, length):
    if not length:
        return math.dist(start, point)
    x = (end[0] - start[0]) / length
    y = (end[1] - start[1]) / length
    position = (point[0] - start[0]) * x + (point[1] - start[1]) * y
    return math.dist(point, _interpolate(start, end, min(1, max(0, position / length))))


def _wide_boundary_chord(points, matrix, refine):
    if refine is None:
        return False
    mapped = [_map_point(point, matrix) for point in points]
    if math.dist(mapped[0], mapped[-1]) <= _CLIP_CHORD_PT:
        return False
    xs, ys = zip(*mapped)
    return refine(min(xs), min(ys), max(xs), max(ys))


def _curve_ends(points, flat_error, length_error, budget, depth=0, *, matrix=None, refine=None):
    # Control-polygon length bounds the cubic arc length from above, and the
    # chord bounds it from below. Partition the error on recursion so that
    # the resulting dash phase stays accurate even after many chords.
    start, first, second, end = points
    chord = math.dist(start, end)
    polygon = math.dist(start, first) + math.dist(first, second) + math.dist(second, end)
    if polygon - chord <= length_error and max(
        _distance_to_segment(first, start, end, chord),
        _distance_to_segment(second, start, end, chord),
    ) <= flat_error and not _wide_boundary_chord(points, matrix, refine):
        budget.use()
        yield end
        return
    if depth == 32:
        raise PdfDashError(_WORK_LIMIT)
    left = _interpolate(start, first, 0.5)
    middle = _interpolate(first, second, 0.5)
    right = _interpolate(second, end, 0.5)
    first_half = _interpolate(left, middle, 0.5)
    second_half = _interpolate(middle, right, 0.5)
    center = _interpolate(first_half, second_half, 0.5)
    yield from _curve_ends(
        (start, left, first_half, center), flat_error, length_error / 2, budget, depth + 1,
        matrix=matrix, refine=refine,
    )
    yield from _curve_ends(
        (center, second_half, right, end), flat_error, length_error / 2, budget, depth + 1,
        matrix=matrix, refine=refine,
    )


def _subpaths(stroke, budget, *, refine=None, skip_subpaths=frozenset()):
    a, b, c, d, _, _ = stroke.matrix
    scale = math.hypot(a, b, c, d)
    if not scale:
        return
    curves = sum(command[0] == 'c' for command in stroke.commands)
    flat_error = _CURVE_ERROR_PT / scale
    length_error = flat_error / max(1, curves)
    points = []
    start = None
    subpath = -1
    for kind, *coords in stroke.commands:
        if kind == 'm':
            if len(points) > 1:
                yield points
            subpath += 1
            start = coords[0]
            points = [] if subpath in skip_subpaths else [start]
            continue
        if subpath in skip_subpaths:
            continue
        if kind == 'l':
            points.append(coords[0])
            budget.use()
        elif kind == 'c':
            points.extend(_curve_ends(
                (points[-1], *coords), flat_error, length_error, budget,
                matrix=stroke.matrix, refine=refine,
            ))
        elif kind == 'h' and start is not None and points[-1] != start:
            points.append(start)
            budget.use()
    if len(points) > 1:
        yield points


def _dot_outline(center, start, end, length, stroke, budget):
    radius = stroke.line_width / 2
    if radius <= 0 or stroke.cap not in (1, 2):
        raise PdfDashError(_DOT_ERROR)
    x, y = center
    if stroke.cap == 1:
        a, b, c, d, _, _ = stroke.matrix
        page_radius = radius * math.hypot(a, b, c, d)
        ratio = min(1, _CURVE_ERROR_PT / page_radius)
        # Bound the sagitta after the full affine transform.
        angle = 2 * math.asin(math.sqrt(ratio / 2))
        count = max(8, math.ceil(math.pi / angle))
        budget.use(count)
        points = [
            (x + radius * math.cos(math.tau * index / count),
             y + radius * math.sin(math.tau * index / count))
            for index in range(count)
        ]
    else:
        along_x = radius * (end[0] - start[0]) / length
        along_y = radius * (end[1] - start[1]) / length
        budget.use(4)
        points = [
            (x + u * along_x - v * along_y, y + u * along_y + v * along_x)
            for u, v in ((1, 1), (-1, 1), (-1, -1), (1, -1))
        ]
    return [*points, points[0]]


def _dash_subpath(points, pattern, phase, stroke, budget):
    size = len(pattern)
    index = 0
    # MuPDF retains the negative remainder and extends the first dash.
    # This matches what users see in the original PDF preview.
    while phase > 0 and phase >= pattern[index]:
        phase -= pattern[index]
        index = (index + 1) % size
    remaining = pattern[index] - phase
    run = []
    for start, end in zip(points, points[1:]):
        length = math.dist(start, end)
        if not length:
            continue
        offset = 0.0
        while offset < length:
            budget.use()
            ink = index % 2 == 0
            if remaining == 0:
                if ink and stroke.cap and pattern[index] == 0:
                    if run:
                        yield run
                        run = []
                    center = _interpolate(start, end, offset / length)
                    yield _dot_outline(center, start, end, length, stroke, budget)
                index = (index + 1) % size
                remaining = pattern[index]
                continue
            step = min(length - offset, remaining)
            next_offset = offset + step
            if next_offset <= offset:
                raise PdfDashError(_WORK_LIMIT)
            if ink:
                if not run:
                    run = [start if offset == 0 else _interpolate(start, end, offset / length)]
                run.append(end if next_offset >= length else _interpolate(start, end, next_offset / length))
            elif run:
                yield run
                run = []
            offset = next_offset
            remaining -= step
            if remaining == 0:
                index = (index + 1) % size
                remaining = pattern[index]
    if run:
        yield run


def dash_paths(drawing, sources, fitz, *, refine=None, skip_subpaths=frozenset()):
    """Yield unrotated PDF page points, one path for each pen-down dash.

    A refiner receives the mapped control-point bounds before page rotation.
    Subpath indices start at zero and count native move commands.
    """
    stroke = sources.get(drawing.get('seqno'))
    if stroke is None:
        raise PdfDashError(_GEOMETRY_ERROR)
    if (not all(math.isfinite(value) for value in (*stroke.matrix, stroke.phase, stroke.line_width, *stroke.pattern))
            or any(value < 0 for value in stroke.pattern)
            or not all(math.isfinite(value) for _, *points in stroke.commands
                       for point in points for value in point)):
        raise PdfDashError(_GEOMETRY_ERROR)
    period = sum(stroke.pattern)
    if period == 0:
        return
    # MuPDF reduces the phase modulo the sum of the source dash lengths, including for
    # odd arrays. Double an odd array only for the subsequent on/off traversal.
    phase = math.fmod(stroke.phase, period)
    pattern = stroke.pattern if len(stroke.pattern) % 2 == 0 else stroke.pattern * 2
    continuous = not any(pattern[1::2])
    invisible = not any(pattern[::2]) and not stroke.cap and phase >= 0
    if invisible:
        return
    budget = _WorkBudget(_work_limit())
    for points in _subpaths(stroke, budget, refine=refine, skip_subpaths=skip_subpaths):
        if continuous:
            # A pattern with only zero gaps is one continuous stroke.
            runs = (points,)
        else:
            runs = _dash_subpath(points, pattern, phase, stroke, budget)
        for run in runs:
            yield [fitz.Point(*_map_point(point, stroke.matrix)) for point in run]
