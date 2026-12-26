"""Partition a 1:1 drawing in PDF points. The grid origin is the top left."""
from bisect import bisect_left, bisect_right
from io import StringIO
import math
import zlib


# Only compensate for unit-conversion arithmetic, far below a PDF output digit.
_EPSILON = 1e-7


class _Tile:
    def __init__(self, row, column, width, height, margin):
        self.min_x = column * width + _EPSILON
        self.max_x = (column + 1) * width - _EPSILON
        self.min_y = row * height + _EPSILON
        self.max_y = (row + 1) * height - _EPSILON
        self.left = column * width - margin
        self.bottom = (row + 1) * height + margin
        self.ink = StringIO()
        self.labels = []
        self.has_lines = False
        self._compressor = None
        self._blocks = []

    def line(self, start, end, move):
        if move:
            self.ink.write(f'{start[0] - self.left:.3f} {self.bottom - start[1]:.3f} m\n')
        self.ink.write(f'{end[0] - self.left:.3f} {self.bottom - end[1]:.3f} l\n')
        self.has_lines = True
        # Long zigzags can cross every page. Bound uncompressed output per
        # tile; small pages avoid allocating concurrent compression contexts.
        if self.ink.tell() >= 65536:
            if self._compressor is None:
                self._compressor = zlib.compressobj(level=6)
            self._blocks.append(self._compressor.compress(self.ink.getvalue().encode('ascii')))
            self.ink.close()
            self.ink = StringIO()

    def finish(self, suffix):
        if self.has_lines:
            self.ink.write('S\n')
        self.ink.write(suffix)
        data = self.ink.getvalue().encode('ascii')
        self.ink.close()
        if self._compressor is None:
            return (zlib.compress(data, level=9),)
        self._blocks.extend((self._compressor.compress(data), self._compressor.flush()))
        self._compressor = None
        # 大图保留分块到 PDF 最终拼装，避免每页额外复制整条压缩流。
        return tuple(self._blocks)


def _add_cuts(cuts, edges, a, b):
    """Only visit boundaries strictly inside this segment, in either direction."""
    if a == b:
        return
    low, high = (a, b) if a < b else (b, a)
    first = bisect_right(edges, low + _EPSILON)
    last = bisect_left(edges, high - _EPSILON)
    for index in range(first, last):
        cuts.append((edges[index] - a) / (b - a))


class TileGrid:
    def __init__(self, pages, width, height, margin):
        self.width = width
        self.height = height
        self.tiles = {
            (p['row'], p['column']): _Tile(p['row'], p['column'], width, height, margin)
            for p in pages
        }
        # A sparse selection on a long plot needs only its own boundary lines.
        self.columns = {}
        for row, col in self.tiles:
            self.columns.setdefault(row, []).append(col)
        self.rows = sorted(self.columns)
        for columns in self.columns.values():
            columns.sort()
        self.x_edges = sorted({x * width for _, col in self.tiles for x in (col, col + 1)})
        self.y_edges = sorted({y * height for row, _ in self.tiles for y in (row, row + 1)})

    def _owner(self, a, b):
        # Between consecutive cuts the midpoint identifies the entire run.
        # On a shared edge, choose the left/upper selected tile, falling back
        # to its neighbour. A real dot at a corner can have four candidates.
        x, y = (a[0] + b[0]) * .5, (a[1] + b[1]) * .5
        col, row = math.floor(x / self.width), math.floor(y / self.height)
        vertical = abs(a[0] - b[0]) <= _EPSILON
        horizontal = abs(a[1] - b[1]) <= _EPSILON
        if vertical:
            edge = round(x / self.width)
            vertical = abs(x - edge * self.width) <= _EPSILON
            if vertical:
                col = edge
        if horizontal:
            edge = round(y / self.height)
            horizontal = abs(y - edge * self.height) <= _EPSILON
            if horizontal:
                row = edge
        if horizontal and vertical:
            tile = self.tiles.get((row - 1, col - 1))
            if tile:
                return tile
        if horizontal:
            tile = self.tiles.get((row - 1, col))
            if tile:
                return tile
        if vertical:
            tile = self.tiles.get((row, col - 1))
            if tile:
                return tile
        return self.tiles.get((row, col))

    def add_path(self, points):
        """Transform each vertex once. Never connect two original pen strokes."""
        points = iter(points)
        start = next(points, None)
        if start is None:
            return
        previous = None
        for end in points:
            # 上一段已经落在选中页。若终点严格位于同页内部，整段都在页内；
            # 触边、落点在其他页或前段未选时，仍然走分割和贴边归属判断。
            if (previous is not None
                    and previous.min_x < end[0] < previous.max_x
                    and previous.min_y < end[1] < previous.max_y):
                previous.line(start, end, False)
                start = end
                continue
            cuts = []
            _add_cuts(cuts, self.x_edges, start[0], end[0])
            _add_cuts(cuts, self.y_edges, start[1], end[1])
            a = start
            if cuts:
                dx, dy = end[0] - start[0], end[1] - start[1]
                for t in sorted(cuts):
                    b = (start[0] + t * dx, start[1] + t * dy)
                    # The two axes can describe the same corner crossing.
                    if max(abs(a[0] - b[0]), abs(a[1] - b[1])) <= _EPSILON:
                        continue
                    tile = self._owner(a, b)
                    if tile is not None:
                        tile.line(a, b, tile is not previous)
                    previous, a = tile, b
            # A zero-length source segment is a pen dot, not a clip artifact.
            tile = self._owner(a, end)
            if tile is not None:
                tile.line(a, end, tile is not previous)
            previous, start = tile, end

    def add_label(self, shape, bounds):
        # The glyph ink, not the anchor, may straddle several printable areas.
        left, top, right, bottom = bounds
        row_start = bisect_left(self.rows, math.floor(top / self.height))
        row_stop = bisect_left(self.rows, math.ceil(bottom / self.height))
        for row in self.rows[row_start:row_stop]:
            columns = self.columns[row]
            first = bisect_left(columns, math.floor(left / self.width))
            last = bisect_left(columns, math.ceil(right / self.width))
            for col in columns[first:last]:
                self.tiles[row, col].labels.append(shape)
