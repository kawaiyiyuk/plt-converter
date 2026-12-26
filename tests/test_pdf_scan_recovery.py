import unittest

import pymupdf as fitz
from shapely import LineString, hausdorff_distance, union_all

from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


_WIDTH, _HEIGHT = 400, 500
_OUTLINE = ((45, 50), (355, 50), (355, 375), (45, 375), (45, 50))
_SMALL = ((130, 405), (190, 405), (190, 450), (130, 450), (130, 405))
_SMALL_PIECE = ((130, 405), (190, 410), (165, 425), (180, 450), (130, 405))
_FRAME = ((8, 8), (392, 8), (392, 492), (8, 492), (8, 8))
_BRANCH = ((45, 165), (215, 165))
_VECTOR = ((50, 80), (325, 70), (360, 330), (230, 405), (60, 360), (50, 80))


def _document(*, background=1, ink=0, dust=0, mark=None, contour=True, decoration=None,
              width=1.5, image_box=None, branch=None, broken=False):
    with fitz.open() as original, fitz.open() as output:
        image = original.new_page(width=_WIDTH, height=_HEIGHT)
        canvas = output.new_page(width=_WIDTH, height=_HEIGHT)
        if background != 1:
            image.draw_rect(image.rect, fill=(background,) * 3, color=None)
        if contour:
            image.draw_polyline(_OUTLINE, color=(ink,) * 3, width=width)
        if branch is not None:
            image.draw_polyline(_BRANCH, color=(branch,) * 3, width=1.5)
        if broken:
            image.draw_rect((125, 35, 155, 65), color=None, fill=(1,) * 3)
        if mark in ('raster', 'raster_frame'):
            image.draw_polyline(_SMALL if mark == 'raster' else _FRAME, width=1)
        if decoration == 'watermark':
            image.insert_text((40, 255), 'SAMPLE 80', fontsize=60, color=(0.86,) * 3)
        elif decoration == 'wash':
            image.draw_rect((90, 80, 310, 330), color=None, fill=(0.86,) * 3)
        pixmap = image.get_pixmap(matrix=fitz.Matrix(2, 2), colorspace=fitz.csGRAY)
        if decoration == 'photo':
            pixels = bytes(
                30 + (x // 8 * 3 + y // 6 * 7) % 150
                for y in range(pixmap.height) for x in range(pixmap.width)
            )
        else:
            pixels = bytearray(pixmap.samples)
            for index in range(dust):
                x = 2 + (index % 210) * 3
                y = 2 + (index // 210) * 3
                pixels[y * pixmap.width + x] = 0
        scan = fitz.Pixmap(fitz.csGRAY, pixmap.width, pixmap.height, bytes(pixels), False)
        canvas.insert_image(image_box or canvas.rect, pixmap=scan, keep_proportion=False)
        vectors = {'vector': _SMALL, 'piece': _VECTOR, 'small_piece': _SMALL_PIECE, 'frame': _FRAME, 'overlap': _OUTLINE}
        if mark in vectors:
            canvas.draw_polyline(vectors[mark], width=1)
        elif mark == 'annotation':
            annotation = canvas.add_rect_annot((8, 250, 100, 475))
            annotation.update()
        return output.tobytes(deflate=True)


def _read_paths(source, simple):
    plt, layout = convert_pdf_to_plt(
        source, {'simple_mode': simple, 'allow_plain_fallback': simple},
        independent_tool=True, merge_over_limit=True,
    )
    paths = [
        LineString([(point['x'] / 40, point['y'] / 40) for point in shape['points']])
        for shape in parse_plt(plt)['shapes']
    ]
    return sorted(paths, key=lambda path: -path.length), layout


def _millimetres(points):
    return LineString([(x * 25.4 / 72, (_HEIGHT - y) * 25.4 / 72) for x, y in points])


class PdfScanRecoveryTest(unittest.TestCase):
    def assert_outlines(self, paths, expected):
        self.assertEqual(len(paths), len(expected))
        for path, outline in zip(paths, expected):
            self.assertTrue(path.is_ring)
            self.assertLess(path.hausdorff_distance(_millimetres(outline)), 0.5)

    def test_neutral_and_gray_paper_keep_the_scan_with_or_without_vector_label(self):
        for simple in (False, True):
            for background, ink in ((0.50, 0), (0.80, 0), (0.82, 0), (1, 0.865), (1, 0.96)):
                for mark in (None, 'vector'):
                    with self.subTest(simple=simple, background=background, ink=ink, mark=mark):
                        paths, layout = _read_paths(_document(background=background, ink=ink, mark=mark), simple)
                        self.assert_outlines(paths, [_OUTLINE, _SMALL] if mark else [_OUTLINE])
                        self.assertEqual(layout['source_types'], ['mixed' if mark else 'raster'])

    def test_faint_outline_and_joined_lines_are_drawn_at_their_original_positions(self):
        for simple in (False, True):
            for ink, branch, mark in ((0.865, 0.865, 'raster'), (0.96, 0.96, 'raster_frame'),
                                      (0.96, 0, None), (0.96, 0, 'vector')):
                with self.subTest(simple=simple, ink=ink, branch=branch, mark=mark):
                    paths, _ = _read_paths(_document(ink=ink, branch=branch, mark=mark), simple)
                    expected = [_OUTLINE, _BRANCH]
                    if mark is not None:
                        expected.append(_FRAME if mark == 'raster_frame' else _SMALL)
                    distance = hausdorff_distance(
                        union_all(paths), union_all([_millimetres(path) for path in expected]), densify=0.05,
                    )
                    self.assertLess(distance, 0.5)

    def test_nearly_white_main_outline_cannot_disappear_behind_a_small_box(self):
        for simple in (False, True):
            for ink in (0.985, 0.99):
                with self.subTest(simple=simple, ink=ink):
                    paths, _ = _read_paths(_document(ink=ink, mark='vector'), simple)
                    self.assert_outlines(paths, [_OUTLINE, _SMALL])

    def test_an_unconfirmed_large_faint_outline_cannot_be_replaced_by_a_small_box_or_frame(self):
        for simple in (False, True):
            for mark in ('raster', 'raster_frame', 'vector'):
                with self.subTest(simple=simple, mark=mark):
                    with self.assertRaisesRegex(ValueError, '无法确认完整的裁片轮廓'):
                        _read_paths(_document(ink=0.985, broken=True, mark=mark), simple)

    def test_thin_scan_corners_can_contain_a_few_darker_pixels(self):
        for simple in (False, True):
            with self.subTest(simple=simple):
                paths, _ = _read_paths(_document(mark='vector', width=0.09), simple)
                self.assert_outlines(paths, [_OUTLINE, _SMALL])

    def test_the_same_faint_scan_and_exact_vectors_only_plot_once(self):
        for simple in (False, True):
            with self.subTest(simple=simple):
                paths, _ = _read_paths(_document(mark='overlap', ink=0.96), simple)
                self.assert_outlines(paths, [_OUTLINE])

    def test_abundant_isolated_dust_does_not_hide_the_main_outline(self):
        for simple in (False, True):
            for dust, mark in ((5999, 'raster'), (6000, None), (6000, 'vector'), (6001, 'raster')):
                with self.subTest(simple=simple, dust=dust, mark=mark):
                    paths, _ = _read_paths(_document(dust=dust, mark=mark), simple)
                    self.assert_outlines(paths, [_OUTLINE, _SMALL] if mark else [_OUTLINE])

    def test_photo_wash_watermark_text_and_dust_do_not_become_cutting_strokes(self):
        for simple in (False, True):
            for decoration, dust in (('photo', 0), ('wash', 0), ('watermark', 0), (None, 6001)):
                with self.subTest(simple=simple, decoration=decoration, dust=dust):
                    source = _document(contour=False, mark='piece', decoration=decoration, dust=dust)
                    paths, layout = _read_paths(source, simple)
                    self.assert_outlines(paths, [_VECTOR])
                    self.assertEqual(layout['source_types'], ['vector'])

    def test_photo_with_only_a_box_frame_or_rectangle_annotation_has_no_cutting_output(self):
        for simple in (False, True):
            for mark in ('vector', 'frame', 'annotation'):
                with self.subTest(simple=simple, mark=mark):
                    with self.assertRaisesRegex(ValueError, '无法确认完整的裁片轮廓'):
                        _read_paths(_document(contour=False, mark=mark, decoration='photo'), simple)

    def test_an_independent_small_piece_is_still_allowed(self):
        for simple in (False, True):
            for mark, decoration, image_box, outline in (
                ('small_piece', 'photo', None, _SMALL_PIECE),
                ('vector', 'photo', (0, 0, 300, 300), _SMALL),
                ('vector', None, None, _SMALL),
                ('piece', None, None, _VECTOR),
            ):
                with self.subTest(simple=simple, mark=mark, decoration=decoration, image_box=image_box):
                    background = 0.86 if mark == 'piece' else 1
                    source = _document(contour=False, background=background, mark=mark,
                                       decoration=decoration, image_box=image_box)
                    paths, _ = _read_paths(source, simple)
                    self.assert_outlines(paths, [outline])

    def test_noise_or_a_photo_without_a_piece_has_no_plt_cutting_output(self):
        for decoration, dust in (('photo', 0), (None, 6001)):
            with self.subTest(decoration=decoration, dust=dust):
                with self.assertRaises(ValueError):
                    _read_paths(_document(contour=False, decoration=decoration, dust=dust), False)
