import unittest
from unittest.mock import patch

import pymupdf as fitz
from shapely import LineString, union_all

from app.services import pdf_mixed_visibility as visibility
from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


def _slanted_scan(*, rotate=0, offset=0):
    width, height, scale = 250, 240, 2
    samples = bytearray(b'\xff' * width * height)
    for x in range(25, 175):
        for y in (15, 16, 204, 205):
            samples[y * width + x] = 0
    for x in range(40, 160):
        for y in (x + 7, x + 8):
            samples[y * width + x] = 0
    for y in range(15, 206):
        for x in (25, 26, 173, 174):
            samples[y * width + x] = 0
    scan = fitz.Pixmap(fitz.csGRAY, width, height, bytes(samples), False)
    with fitz.open() as doc:
        page = doc.new_page(width=width / scale + offset, height=height / scale + offset)
        page.insert_image((offset, offset, page.rect.x1, page.rect.y1), pixmap=scan)
        page.set_rotation(rotate)
        return doc.tobytes(deflate=True)


_FAINT_PIECE = ((240, 280), (300, 260), (361, 282), (372, 327), (317, 365), (250, 350), (240, 280))
_DARK_PIECE = ((60, 60), (162, 79), (196, 154), (138, 212), (65, 168), (60, 60))
_OPEN_DARK = (
    ((20, 45), (60, 75), (120, 160), (140, 220), (120, 350)),
    ((380, 45), (350, 70), (290, 149), (265, 224), (290, 353)),
)


def _faint_scan(page_paths, *, piece=_FAINT_PIECE, solid=False):
    with fitz.open() as original, fitz.open() as doc:
        page = original.new_page(width=400, height=500)
        gray = (0.87,) * 3
        page.draw_polyline(piece, color=gray, fill=gray if solid else None, width=1.4)
        scan = page.get_pixmap(matrix=fitz.Matrix(2, 2), colorspace=fitz.csGRAY)
        for scanned, vectors in page_paths:
            canvas = doc.new_page(width=400, height=500)
            if scanned:
                overlay = original.new_page(width=400, height=500)
                overlay.insert_image(overlay.rect, pixmap=scan)
                for path in scanned:
                    overlay.draw_polyline(path, color=(0, 0, 0), width=1.4)
                canvas.insert_image(canvas.rect, pixmap=overlay.get_pixmap(
                    matrix=fitz.Matrix(2, 2), colorspace=fitz.csGRAY,
                ))
            else:
                canvas.insert_image(canvas.rect, pixmap=scan)
            for path in vectors:
                canvas.draw_polyline(path, color=(0, 0, 0), width=1.4)
        return doc.tobytes(deflate=True)


def _piece_in_mm(points, dx=0):
    return LineString([((x + dx) * 25.4 / 72, (500 - y) * 25.4 / 72) for x, y in points])


def _read_scan(source, simple=True, cols=1):
    data, info = convert_pdf_to_plt(
        source, {'simple_mode': simple, 'columns': cols, 'page_slots': list(range(cols))},
        independent_tool=True,
    )
    paths = [
        LineString([(point['x'] / 40, point['y'] / 40) for point in shape['points']])
        for shape in parse_plt(data)['shapes']
    ]
    return data, info, union_all(paths)


class ScanConvergenceTest(unittest.TestCase):
    def test_small_closed_faint_outline_remains_at_its_original_scale_and_position(self):
        standalone = _faint_scan([((), ())])
        repeated = _faint_scan([((), ()), ((), (_DARK_PIECE,))])
        compositions = (
            (standalone, 1, _FAINT_PIECE),
            (_faint_scan([((_DARK_PIECE,), ())]), 1, _FAINT_PIECE),
            (_faint_scan([(_OPEN_DARK, ())]), 1, _FAINT_PIECE),
            (_faint_scan([(_OPEN_DARK, ())], piece=tuple((x, y + 110) for x, y in _FAINT_PIECE)),
             1, tuple((x, y + 110) for x, y in _FAINT_PIECE)),
            (repeated, 2, _FAINT_PIECE),
        )
        for simple in (False, True):
            for index, (source, cols, outline) in enumerate(compositions):
                with self.subTest(simple=simple, case=index):
                    _, _, paths = _read_scan(source, simple, cols)
                    self.assertTrue(paths.buffer(0.5).covers(_piece_in_mm(outline)))
                    if cols == 2:
                        self.assertTrue(paths.buffer(0.5).covers(_piece_in_mm(outline, dx=400)))

    def test_small_filled_pale_mark_does_not_become_an_outline(self):
        source = _faint_scan([((), (_DARK_PIECE,))], solid=True)
        _, info, paths = _read_scan(source)
        self.assertLess(paths.hausdorff_distance(_piece_in_mm(_DARK_PIECE)), 0.08)
        self.assertEqual(len(info['mixed_image_omissions']), 1)

    def test_omitted_scan_with_fragments_alone_cannot_pass_as_a_confirmed_closed_shape(self):
        fragments = [((30, 40), (88, 43)), ((88, 43), (45, 95)), ((45, 95), (30, 40))]
        with patch.object(visibility, '_trace_components', return_value=(fragments, True)):
            with self.assertRaisesRegex(ValueError, r'第 1 页.*无法确认完整的裁片轮廓'):
                _read_scan(_slanted_scan())

    def test_scan_keeps_a_slow_diagonal_next_to_a_closed_outline(self):
        _, info, paths = _read_scan(_slanted_scan())
        factor = 25.4 / 144
        expected = LineString([(x * factor, (240 - y) * factor)
                               for x, y in ((59, 67), (139, 147))])
        self.assertTrue(paths.buffer(0.3).covers(expected))
        self.assertNotIn('mixed_image_omissions', info)

    def test_as_separate_windows_the_same_scan_preserves_intersections_and_paths(self):
        for rotation, offset in ((0, 0), (90, 0), (270, 0.375)):
            with self.subTest(rotation=rotation, offset=offset):
                source = _slanted_scan(rotate=rotation, offset=offset)
                expected, _, _ = _read_scan(source)
                with patch.object(visibility, '_MAX_TRACE_PIXELS', 9_000):
                    actual, _, _ = _read_scan(source)
                self.assertEqual(actual, expected)

    def test_seam_accepts_grayscale_variation_only_when_ink_evidence_matches(self):
        source = _slanted_scan()
        expected, _, _ = _read_scan(source)
        get_pixmap = fitz.DisplayList.get_pixmap

        def render_with_change(level):
            def render(display, **options):
                pixmap = get_pixmap(display, **options)
                if options['clip'].y0 > 0:
                    pixmap.set_pixel(0, 0, (level,))
                return pixmap
            return render

        with patch.object(visibility, '_MAX_TRACE_PIXELS', 9_000):
            with patch.object(fitz.DisplayList, 'get_pixmap', render_with_change(254)):
                self.assertEqual(_read_scan(source)[0], expected)
            with patch.object(fitz.DisplayList, 'get_pixmap', render_with_change(208)):
                with self.assertRaisesRegex(ValueError, r'第 1 页.*分块边缘的采样不一致'):
                    _read_scan(source)

    def test_oversized_scan_outside_all_render_windows_fails_explicitly(self):
        with patch.object(visibility, '_MAX_TRACE_PIXELS', 6_000):
            with self.assertRaisesRegex(ValueError, r'第 1 页.*图片分块超出描线计算上限'):
                _read_scan(_slanted_scan())

    def test_an_unfinished_possible_line_cannot_be_omitted_because_another_outline_closed(self):
        original = visibility._thin

        def fail_on_diagonal(ink, width, height, *args):
            if len(ink) < 300:
                return None
            return original(ink, width, height, *args)

        with patch.object(visibility, '_thin', side_effect=fail_on_diagonal):
            with self.assertRaisesRegex(ValueError, r'第 1 页.*无法确认完整的裁片轮廓'):
                _read_scan(_slanted_scan())
