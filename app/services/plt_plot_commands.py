"""Geometry helpers for the standalone PLT converter (plotter units unless noted)."""
import math


def _integrate_speed(speed, lo=0, hi=1):
    """Adaptive Simpson integration over one smooth vector parameter interval."""
    def integrate(a, b, fa, fm, fb, estimate, tolerance, depth):
        mid = (a + b) / 2
        fl, fr = speed((a + mid) / 2), speed((mid + b) / 2)
        left = (mid - a) * (fa + 4 * fl + fm) / 6
        right = (b - mid) * (fm + 4 * fr + fb) / 6
        correction = (left + right - estimate) / 15
        if depth >= 24 or abs(correction) <= tolerance:
            return left + right + correction
        return (integrate(a, mid, fa, fl, fm, left, tolerance / 2, depth + 1)
                + integrate(mid, b, fm, fr, fb, right, tolerance / 2, depth + 1))

    start, mid, end = speed(lo), speed((lo + hi) / 2), speed(hi)
    estimate = (hi - lo) * (start + 4 * mid + end) / 6
    if not math.isfinite(estimate):
        raise ValueError('PLT 命令 LT 的曲线长度超出有限数值范围')
    return integrate(lo, hi, start, mid, end, estimate, max(estimate * 1e-12, 1e-12), 0)


def _derivative_roots(first, middle, last):
    """Roots of one Bernstein quadratic component of the cubic derivative."""
    a, half_b = first - 2 * middle + last, middle - first
    if not a:
        return (-first / (2 * half_b),) if half_b else ()
    discriminant = middle * middle - first * last
    if discriminant < 0:
        return ()
    if not discriminant:
        return (-half_b / a,)
    # Obtain the smaller root by the product of roots to avoid cancellation.
    q = -half_b - math.copysign(math.sqrt(discriminant), half_b)
    return q / a, first / q


def _bezier_extrema(a, b, c, d):
    roots = set()
    for axis in (0, 1):
        derivative = b[axis] - a[axis], c[axis] - b[axis], d[axis] - c[axis]
        roots.update(t for t in _derivative_roots(*derivative) if 0 < t < 1)
    return sorted(roots)


def bezier_length(a, b, end):
    """Control points and end in physical units relative to the start."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    ex, ey = end[0] - b[0], end[1] - b[1]

    def speed(t):
        u = 1 - t
        return 3 * math.hypot(u * u * a[0] + 2 * u * t * dx + t * t * ex,
                              u * u * a[1] + 2 * u * t * dy + t * t * ey)

    # Two turns between consecutive Simpson samples can hide an entire reversal.
    bounds = [0, *_bezier_extrema((0, 0), a, b, end), 1]
    return sum(_integrate_speed(speed, lo, hi) for lo, hi in zip(bounds, bounds[1:]))


def arc_length(dx, dy, sx, sy, sweep):
    """Scaled arc length. Speed repeats every half turn even on an ellipse."""
    angle = abs(sweep)
    radius = math.hypot(dx, dy)
    if abs(sx) == abs(sy):
        return radius * abs(sx) * angle

    def interval(span):
        if not span:
            return 0
        half = math.copysign(span / 2, sweep)

        def speed(t):
            sine, cosine = math.sin(t * half), math.cos(t * half)
            return abs(half) * math.hypot((-dx * sine - dy * cosine) * sx,
                                         (dx * cosine - dy * sine) * sy)

        return _integrate_speed(speed) + _integrate_speed(lambda t: speed(t + 1))

    turns, rest = divmod(angle, math.pi)
    return (turns * interval(math.pi) if turns else 0) + interval(rest)


def _mid(a, b):
    return ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)


def _distance(p, a, b):
    # Use the *finite* chord: loops and collinear overshoots must subdivide.
    x, y = b[0] - a[0], b[1] - a[1]
    u, v = p[0] - a[0], p[1] - a[1]
    length2 = x * x + y * y
    t = max(0, min(1, (u * x + v * y) / length2)) if length2 else 0
    return math.hypot(u - t * x, v - t * y)


def _near_edge(window, points, padding, max_chord):
    if window is None:
        return False
    xs, ys = zip(*points)
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    if math.hypot(x1 - x0, y1 - y0) <= max_chord:
        return False
    x0, y0, x1, y1 = x0 - padding, y0 - padding, x1 + padding, y1 + padding
    left, bottom, right, top = window
    if x0 > right or x1 < left or y0 > top or y1 < bottom:
        return False
    return x0 <= left <= x1 or x0 <= right <= x1 or y0 <= bottom <= y1 or y0 <= top <= y1


def _length_ok(chord, upper_bound):
    # Dashes use cumulative arclength. Sagitta alone does not bound drift.
    return upper_bound - chord <= max(1e-6, chord * 1e-5)


def _axis_cut_needs_split(dx, dy, normal_error, tolerance):
    # For monotone coordinates, the error along a vertical cut is bounded
    # by both the y-span and the cross-product error divided by the x-span.
    return ((dy > tolerance and normal_error > tolerance * dx)
            or (dx > tolerance and normal_error > tolerance * dy))


def arc_points(start, at, steps, sweep, radius, window, max_chord, dashed, *, radial_angle=None, minor_radius=0):
    """Sample the arc and preserve axis extrema and near-tangent page cuts."""
    def subdivide(i, j, first, endpoint, depth):
        last = endpoint[0]
        half_angle = abs(sweep) * ((j - i) / steps) / 2
        sagitta = 2 * radius * math.sin(half_angle / 2) ** 2
        split = _near_edge(window, (first, last), sagitta, max_chord)
        if radial_angle is not None and not split:
            # Each interval lies in a monotone quadrant. Bound the
            # error along either axis when a tile intersects the chord.
            dx, dy = abs(last[0] - first[0]), abs(last[1] - first[1])
            # A circle's chord × sagitta determinant scales by sx × sy,
            # including narrow ellipses whose smaller semi-axis is tiny.
            normal_error = (minor_radius * (2 * math.sin(half_angle / 2) ** 2)
                            * (radius * (2 * math.sin(half_angle))))
            split = _axis_cut_needs_split(dx, dy, normal_error, max_chord)
        middle = None
        k = (i + j) / 2
        if dashed and not split:
            middle = at(k)
            # The tangent intersection bounds the arc length even after
            # nonuniform scaling, unlike a fixed bound on the angle alone.
            x, y = middle[0]
            cx, cy = _mid(first, last)
            cosine = math.cos(half_angle)
            tangent = x + (x - cx) / cosine, y + (y - cy) / cosine
            split = not _length_ok(math.dist(first, last),
                                   math.dist(first, tangent) + math.dist(last, tangent))
        if not split:
            yield endpoint
            return
        if depth >= 52 or i == k or k == j:
            raise ValueError('PLT 圆弧超出可保证精度的范围，请重新导出')
        if middle is None:
            middle = at(k)
        yield from subdivide(i, k, first, middle, depth + 1)
        yield from subdivide(k, j, middle[0], endpoint, depth + 1)

    if radial_angle is None:
        next_extremum = math.inf
    else:
        quadrant = math.pi / 2
        direction = 1 if sweep > 0 else -1
        extrema_stride = quadrant * steps / abs(sweep)
        first_extremum = (-direction * radial_angle) % quadrant
        next_extremum = first_extremum * steps / abs(sweep) if first_extremum else extrema_stride
    previous = 0
    for i in range(1, steps + 1):
        while next_extremum <= i + 1e-10:
            if next_extremum < i - 1e-10:
                endpoint = at(next_extremum)
                yield from subdivide(previous, next_extremum, start, endpoint, 0)
                previous, start = next_extremum, endpoint[0]
            next_extremum += extrema_stride
        end = at(i)
        if radial_angle is None and window is None and not dashed:
            yield end
        else:
            yield from subdivide(previous, i, start, end, 0)
        previous, start = i, end[0]


def _split_bezier(a, b, c, d, t):
    ab, bc, cd = _interpolate(a, b, t), _interpolate(b, c, t), _interpolate(c, d, t)
    abc, bcd = _interpolate(ab, bc, t), _interpolate(bc, cd, t)
    split = _interpolate(abc, bcd, t)
    return (a, ab, abc, split), (split, bcd, cd, d)


def cubic_points(start, control1, control2, end, tolerance, window, max_chord, dashed):
    """Preserve extrema and bound axis-aligned intersections using the control hull."""
    def flatten(piece):
        pending = [(*piece, 0)]
        while pending:
            a, b, c, d, depth = pending.pop()
            dx, dy = d[0] - a[0], d[1] - a[1]
            normal_error = max(abs(dx * (p[1] - a[1]) - dy * (p[0] - a[0])) for p in (b, c))
            if (not _axis_cut_needs_split(abs(dx), abs(dy), normal_error, max_chord)
                    and max(_distance(b, a, d), _distance(c, a, d)) <= tolerance
                    and not _near_edge(window, (a, b, c, d), 0, max_chord)
                    and (not dashed or _length_ok(math.hypot(dx, dy),
                                                  math.dist(a, b) + math.dist(b, c) + math.dist(c, d)))):
                yield d
                continue
            if depth >= 52:
                raise ValueError('PLT 贝塞尔曲线超出可保证精度的范围，请重新导出')
            left, right = _split_bezier(a, b, c, d, 0.5)
            pending.append((*right, depth + 1))
            pending.append((*left, depth + 1))

    remaining = (start, control1, control2, end)
    previous = 0
    for t in _bezier_extrema(*remaining):
        piece, remaining = _split_bezier(*remaining, (t - previous) / (1 - previous))
        yield from flatten(piece)
        previous = t
    yield from flatten(remaining)


def arc_legs(mid, end):
    """AT/RT in user units relative to the start. Split at the specified mid-point.

    Each leg returns the initial radius vector and signed sweep. Inscribed
    angles preserve the major arc and avoid subtracting nearly equal angles.
    """
    if mid == (0, 0) or mid == end:
        return ()
    if end == (0, 0):
        x, y = mid[0] / 2, mid[1] / 2
        return ((-x, -y, math.pi), (x, y, math.pi))
    size = max(map(abs, (*mid, *end)))
    if not math.isfinite(size):
        raise ValueError('PLT 命令 AT/RT 的圆弧坐标超出有限数值范围')
    x, y = mid[0] / size, mid[1] / size
    u, v = end[0] / size, end[1] / size
    cross = x * v - y * u
    if cross == 0:
        if 0 <= x * u + y * v <= u * u + v * v:
            return ()
        raise ValueError('PLT 命令 AT/RT 共线回折需要明确的纸幅边界，请在原软件转成线段后重新导出')
    aa, bb = x * x + y * y, u * u + v * v
    cx = (aa * v - bb * y) / (2 * cross) * size
    cy = (bb * x - aa * u) / (2 * cross) * size
    return ((-cx, -cy, 2 * math.atan2(cross, u * (u - x) + v * (v - y))),
            (mid[0] - cx, mid[1] - cy, 2 * math.atan2(cross, x * u + y * v)))


def _interpolate(a, b, t):
    if t <= 0:
        return a
    if t >= 1:
        return b
    origin = a
    if t > 0.5:
        origin, t = b, t - 1
    return origin[0] + t * (b[0] - a[0]), origin[1] + t * (b[1] - a[1])


def clip_segment(a, b, window):
    """Liang-Barsky in plotter space. Never replace the logical pen position."""
    lo, hi = 0.0, 1.0
    entry = exit_edge = None
    for axis in (0, 1):
        delta = b[axis] - a[axis]
        near, far = window[axis], window[axis + 2]
        if not delta:
            if not near <= a[axis] <= far:
                return None
            continue
        if delta < 0:
            near, far = far, near
        t0, t1 = (near - a[axis]) / delta, (far - a[axis]) / delta
        if t0 > lo:
            lo, entry = t0, (axis, near)
        if t1 < hi:
            hi, exit_edge = t1, (axis, far)
        if lo >= hi:
            return None

    def boundary(t, edge):
        if edge is None:
            return a if t == 0 else b
        point = list(_interpolate(a, b, t))
        point[edge[0]] = edge[1]
        return (min(window[2], max(window[0], point[0])),
                min(window[3], max(window[1], point[1])))

    return boundary(lo, entry), boundary(hi, exit_edge)


# HP-GL default fixed-length patterns, in fractions of a cycle. A zero
# mark is a dot. Adaptive patterns split the first mark across both ends.
_PATTERNS = {
    1: (0, 1),
    2: (0.5, 0.5),
    3: (0.7, 0.3),
    4: (0.8, 0.1, 0, 0.1),
    5: (0.7, 0.1, 0.1, 0.1),
    6: (0.5, 0.1, 0.1, 0.1, 0.1, 0.1),
    7: (0.7, 0.1, 0, 0.1, 0, 0.1),
    8: (0.5, 0.1, 0, 0.1, 0.1, 0.1, 0, 0.1),
}


class MissingDashReference(ValueError):
    """A drawn relative pattern has no plotter reference diagonal."""


class LineType:
    """Advance the physical dash pattern even across clipped-out intervals."""
    def __init__(self, units_per_inch, maximum_points):
        self.units_per_mm = float(units_per_inch) / 25.4
        self.maximum_points = maximum_points
        self.expanded = 0
        self.reset()

    def reset_phase(self):
        self.phase = (0, 0.0)

    def reset(self):
        self.reset_phase()
        self.kind = None
        self.length = 4.0
        self.mode = 0
        self.custom = set()

    def select(self, numbers):
        self.reset_phase()
        self.kind = numbers[0] if numbers else None
        if len(numbers) >= 2:
            self.length = numbers[1]
        if len(numbers) == 3:
            self.mode = numbers[2]
        if (self.kind not in (None, 0) and abs(self.kind) not in _PATTERNS
                or self.length <= 0 or self.mode not in (0, 1)):
            raise ValueError('PLT 命令 LT 的线型或周期无法准确还原，请从原软件转为线段后重新导出')

    def define(self, numbers):
        if not numbers:
            self.custom.clear()
        elif numbers[0] not in range(1, 9):
            raise ValueError('PLT 命令 UL 的线型编号无效，请重新导出')
        elif len(numbers) == 1:
            self.custom.discard(numbers[0])
        else:
            self.custom.add(numbers[0])

    def period(self, span):
        if abs(self.kind) in self.custom:
            raise ValueError('PLT 命令 UL 的自定义线型暂不支持，请从原软件转为线段后重新导出')
        if self.mode == 0:
            if span is None:
                raise MissingDashReference('PLT 命令 LT 的相对长度缺少有效的 IP 两点范围，请重新导出')
            if not math.hypot(*span):
                raise ValueError('PLT 命令 LT 的 IP 两点范围无效，请重新导出')
            period = self.length * (math.hypot(*span) / 100)
        else:
            period = self.length * self.units_per_mm
        if not math.isfinite(period) or period <= 0:
            raise ValueError('PLT 命令 LT 的周期超出有效范围，请重新导出')
        return period

    def fit(self, points, span, integrals):
        # Fit the entire HP-GL vector, never its individual approximation chords.
        length = math.fsum(math.dist(a, b) for a, b in zip(points, points[1:]))
        requested = self.period(span)
        # Chord lengths are shorter than the source curve. Pick the number
        # of repeats on the true vector, then fit it to the emitted polyline.
        source_length = math.fsum(f(*args) for f, args in integrals) if integrals else length
        cycles = source_length / requested
        if not math.isfinite(cycles) or cycles > self.maximum_points:
            raise ValueError(f'PLT 坐标点过多，最多支持 {self.maximum_points} 个')
        rounding_slack = 1e-11 * max(1, cycles)
        period = length / max(1, math.floor(cycles + 0.5 + rounding_slack))
        self.phase = (0, period * _PATTERNS[abs(self.kind)][0] / 2)
        return period

    def segments(self, a, b, span, fitted=None):
        period = self.period(span) if fitted is None else fitted
        if not period:
            return
        pattern = _PATTERNS[abs(self.kind)]
        distance = math.dist(a, b)
        if distance / period > self.maximum_points:
            raise ValueError(f'PLT 坐标点过多，最多支持 {self.maximum_points} 个')
        index, used = self.phase
        pos = 0.0
        while pos < distance:
            self.expanded += 1
            if self.expanded > self.maximum_points:
                raise ValueError(f'PLT 线型分段过多，最多支持 {self.maximum_points} 段')
            remaining = pattern[index] * period - used
            at_boundary = remaining > 0 and abs(remaining - (distance - pos)) <= min(period * 1e-10, 1e-6)
            stop = distance if at_boundary else min(distance, pos + remaining)
            if stop <= pos and (remaining != 0 or pattern[index] != 0):
                raise ValueError('PLT 命令 LT 的线型间距超出可保证精度的范围')
            if index % 2:
                yield None
            else:
                yield _interpolate(a, b, pos / distance), _interpolate(a, b, stop / distance)
            if at_boundary or stop < distance or remaining <= distance - pos:
                index, used = (index + 1) % len(pattern), 0.0
            else:
                used += stop - pos
            pos = stop
        self.phase = index, used


# PE 的原始字节不经过文字编码。8 位端数字为 191–254，7 位端数字为 95–126。
_PE_VALUE_LIMIT = (1 << 53) - 1


def encoded_polyline(data):
    """Yield (pen,) or (x, y, absolute, up) without allocating a point list."""
    base, terminator = 64, 191
    fraction = 1.0
    absolute = up = False
    operand = None
    value, weight = 0, 1
    x = None
    for char in data:
        byte = ord(char)
        if byte > 255:
            raise ValueError('PLT 命令 PE 的编码字节无效')
        if base == 32:
            byte &= 127
        if byte <= 32 or byte == 127 or 128 <= byte <= 160 or byte == 255:
            continue
        flag = byte & 127
        if flag in (55, 58, 60, 61, 62):
            if x is not None or weight != 1 or operand is not None:
                raise ValueError('PLT 命令 PE 的数据或坐标对不完整')
            if flag == 55:      # 7: 切换到 7 位模式，作用到本条命令结束。
                base, terminator = 32, 95
            elif flag == 60:    # <: 下一次移动抬笔。
                up = True
            elif flag == 61:    # =: 下一对坐标是绝对坐标。
                absolute = True
            else:               # : / > 带有一个编码后的整数参数。
                operand = flag
            continue
        if 63 <= byte < 63 + base:
            value += (byte - 63) * weight
            weight *= base
            if weight > _PE_VALUE_LIMIT:
                raise ValueError('PLT 命令 PE 的编码值超出有限范围')
            continue
        if not terminator <= byte < terminator + base:
            raise ValueError('PLT 命令 PE 的编码字节无效')
        value += (byte - terminator) * weight
        if value > _PE_VALUE_LIMIT:
            raise ValueError('PLT 命令 PE 的编码值超出有限范围')
        number = -(value // 2) if value % 2 else value // 2
        value, weight = 0, 1
        if operand == 58:
            if number < 0:
                raise ValueError('PLT 命令 PE 的画笔编号必须为非负整数')
            yield (number,)
            operand = None
        elif operand == 62:
            if not -26 <= number <= 26:
                raise ValueError('PLT 命令 PE 的小数位数超出范围')
            fraction = 2.0 ** -number
            operand = None
        elif x is None:
            x = number * fraction
        else:
            yield x, number * fraction, absolute, up
            x = None
            absolute = up = False
    if x is not None or weight != 1 or operand is not None or absolute or up:
        raise ValueError('PLT 命令 PE 的数据或坐标对不完整')
