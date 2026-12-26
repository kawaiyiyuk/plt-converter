import unittest

import pymupdf as fitz
from shapely import LineString, hausdorff_distance, union_all

from app.services.pdf_mixed_visibility import MixedPageImages
from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


_WIDTH, _HEIGHT = 400, 500
_OPEN = ((0, 160), (90, 162), (155, 175), (185, 197), (218, 252), (230, 330), (225, 500))
_OPEN_INNER = ((0, 170), (90, 173), (150, 184), (174, 205), (207, 258), (219, 334), (215, 500))
_FRAME = ((8, 8), (392, 8), (392, 492), (8, 492), (8, 8))


def _document(*, paths=(), offsheet=False, raster_line=False, raster_paths=(), rotation=0):
    with fitz.open() as artwork, fitz.open() as document:
        image = artwork.new_page(width=_WIDTH, height=_HEIGHT)
        image.insert_text((55, 460 if raster_paths else 260), 'SAMPLE', fontsize=72, color=(0.86,) * 3)
        for path in raster_paths:
            image.draw_polyline(path, width=1.4)
        if raster_line:
            image.draw_polyline(((32, 28), (98, 28), (81, 73), (32, 28)), width=1.4)
        page = document.new_page(width=_WIDTH, height=_HEIGHT)
        page.insert_image(page.rect, pixmap=image.get_pixmap(matrix=fitz.Matrix(2, 2)))
        if offsheet:
            page.draw_rect((-25, 200, -20, 270), color=None, fill=(0, 0, 0))
        for path in paths:
            page.draw_polyline(path, width=1)
        page.set_rotation(rotation)
        return document.tobytes(deflate=True)



def _repeated_document(*, with_piece, moved=False):
    with fitz.open() as artwork, fitz.open() as document:
        image = artwork.new_page(width=_WIDTH, height=_HEIGHT)
        image.insert_text((55, 260), 'SAMPLE', fontsize=72, color=(0.86,) * 3)
        pixmap = image.get_pixmap(matrix=fitz.Matrix(2, 2))
        for index in range(2):
            page = document.new_page(width=_WIDTH, height=_HEIGHT)
            target = fitz.Rect(3, 0, _WIDTH, _HEIGHT) if moved and index == 0 else page.rect
            page.insert_image(target, pixmap=pixmap, keep_proportion=False)
            for path in (_OPEN, _OPEN_INNER) if with_piece and index == 1 else (_FRAME,):
                page.draw_polyline(path, width=1)
        return document.tobytes(deflate=True)


def _convert(pdf, **options):
    plt, metadata = convert_pdf_to_plt(
        pdf, {'simple_mode': False, **options}, independent_tool=True, merge_over_limit=True,
    )
    return [LineString([(p['x'] / 40, p['y'] / 40) for p in shape['points']])
            for shape in parse_plt(plt)['shapes']], metadata


def _mm(path):
    return LineString([(x * 25.4 / 72, (_HEIGHT - y) * 25.4 / 72) for x, y in path])


class PdfImagePolicyTest(unittest.TestCase):
    def test_paper_exterior_residue_does_not_block_image_isolation(self):
        for rotation in (0, 90):
            with self.subTest(rotation=rotation):
                source = _document(offsheet=True, rotation=rotation)
                with fitz.open(stream=source) as original, fitz.open(stream=source) as cleaned:
                    page, other = original[0], cleaned[0]
                    MixedPageImages(source, fitz)._isolate_page(page, other, page.rotation_matrix, images_only=True)
                    self.assertTrue(any(kind == 'fill-path' for kind, *_ in other.get_bboxlog()))
                    self.assertTrue(any(kind == 'fill-image' for kind, *_ in other.get_bboxlog()))

    def test_visible_stroke_or_fill_still_blocks_isolation(self):
        from app.services.pdf_image_policy import has_visible_isolation_residue

        for rotation in (0, 90):
            with self.subTest(rotation=rotation), fitz.open() as document:
                page = document.new_page(width=_WIDTH, height=_HEIGHT)
                page.set_rotation(rotation)
                page.draw_line((80, 90), (80, 110), width=0)
                self.assertTrue(has_visible_isolation_residue(page, fitz, page.rotation_matrix, images_only=True))
                page.draw_rect((100, 110, 120, 150), color=None, fill=(0, 0, 0))
                self.assertTrue(has_visible_isolation_residue(page, fitz, page.rotation_matrix, images_only=True))

    def test_sheet_edge_glyph_residue_is_removed_only_from_the_scan_copy(self):
        with fitz.open() as document:
            page = document.new_page(width=_WIDTH, height=_HEIGHT)
            anchor = fitz.Point(-120, 200)
            page.insert_text(anchor, 'WWWW', fontsize=60, morph=(anchor, fitz.Matrix(-15)))
            source = document.tobytes()
        with fitz.open(stream=source) as original, fitz.open(stream=source) as cleaned:
            page, other = original[0], cleaned[0]
            MixedPageImages(source, fitz)._isolate_page(page, other, None, images_only=True)
            self.assertTrue(any(kind == 'fill-text' for kind, *_ in page.get_bboxlog()))
            self.assertFalse(any(kind == 'fill-text' for kind, *_ in other.get_bboxlog()))

    def test_pale_image_does_not_block_open_native_paths_at_two_page_edges(self):
        paths, metadata = _convert(_document(paths=(_OPEN, _OPEN_INNER)))
        self.assertEqual(len(paths), 2)
        self.assertLess(hausdorff_distance(union_all(paths), union_all([_mm(_OPEN), _mm(_OPEN_INNER)])), 0.15)
        self.assertEqual(metadata['mixed_image_omissions'][0]['page_number'], 1)
        self.assertFalse(metadata['raster_fallback'])

    def test_only_auxiliary_page_frame_and_ticks_are_not_a_pattern(self):
        ticks = (((8, 100), (20, 100)), ((8, 300), (20, 300)), ((120, 8), (120, 20)))
        with self.assertRaisesRegex(ValueError, '无法确认完整的裁片轮廓'):
            _convert(_document(paths=(_FRAME, *ticks)))

    def test_scan_cut_line_still_contributes_when_native_paths_are_open(self):
        paths, metadata = _convert(_document(paths=(_OPEN, _OPEN_INNER), raster_line=True))
        self.assertEqual(len(paths), 3)
        self.assertTrue(metadata['raster_fallback'])
        self.assertTrue(any(path.is_ring for path in paths))

    def test_two_separate_visible_raster_contours_remain_open_without_new_joins(self):
        traced = (
            ((22, 40), (100, 95), (158, 160), (166, 270), (112, 374)),
            ((384, 40), (302, 95), (243, 160), (232, 270), (285, 374)),
        )
        paths, metadata = _convert(_document(raster_paths=traced))
        self.assertTrue(metadata['raster_fallback'])
        self.assertEqual(metadata['mixed_image_omissions'][0]['page_number'], 1)
        self.assertTrue(all(not path.is_ring for path in paths))
        self.assertLess(hausdorff_distance(union_all(paths), union_all([_mm(path) for path in traced]), densify=.05), .55)

    def test_raster_grid_and_light_watermark_do_not_prove_open_cut_lines(self):
        guides = (
            ((22, 40), (160, 40), (160, 375)),
            ((384, 40), (240, 40), (240, 375)),
        )
        with self.assertRaisesRegex(ValueError, '无法确认完整的裁片轮廓'):
            _convert(_document(raster_paths=guides))

    def test_only_raster_frame_and_light_watermark_are_not_a_cut_pattern(self):
        with self.assertRaisesRegex(ValueError, '无法确认完整的裁片轮廓'):
            _convert(_document(raster_paths=(_FRAME,)))

    def test_repeat_on_another_selected_pattern_page_can_confirm_earlier_decoration(self):
        paths, metadata = _convert(_repeated_document(with_piece=True), rows=1, columns=2)
        self.assertEqual(len(paths), 3)
        self.assertEqual([item['page_number'] for item in metadata['mixed_image_omissions']], [1, 2])
        self.assertFalse(metadata['raster_fallback'])

    def test_repeat_requires_a_selected_real_piece_and_identical_image_position(self):
        for source, options in (
            (_repeated_document(with_piece=False), {'rows': 1, 'columns': 2}),
            (_repeated_document(with_piece=True, moved=True), {'rows': 1, 'columns': 2}),
            (_repeated_document(with_piece=True), {'rows': 1, 'columns': 1, 'enabled_pages': [0], 'page_slots': [0]}),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, '第 1 页.*无法确认完整的裁片轮廓'):
                _convert(source, **options)

    def test_image_collage_without_confirmable_contours_explains_scale(self):
        with fitz.open() as artwork, fitz.open() as document:
            sketch = artwork.new_page(width=180, height=200)
            sketch.draw_line((30, 100), (150, 100), width=3)
            sketch.draw_rect((65, 83, 115, 117), color=None, fill=(0, 0, 0))
            sketch.insert_text((20, 25), 'Illustration', fontsize=12)
            page = document.new_page(width=_WIDTH, height=_HEIGHT)
            for crop in (fitz.Rect(24, 40, 170, 210), fitz.Rect(204, 260, 358, 448)):
                page.insert_image(crop, pixmap=sketch.get_pixmap(matrix=fitz.Matrix(2, 2)))
            source = document.tobytes(deflate=True)

        with self.assertRaisesRegex(ValueError, r'^第 1 页.*无法确认完整的裁片轮廓.*包含清晰裁线的纸样 PDF'):
            _convert(source)

    def test_separate_raster_images_can_still_contain_cut_pieces(self):
        with fitz.open() as artwork, fitz.open() as document:
            sketch = artwork.new_page(width=160, height=120)
            outline = [(25, 25), (125, 32), (105, 94), (28, 75), (25, 25)]
            sketch.draw_polyline(outline, width=1.2)
            image = sketch.get_pixmap(matrix=fitz.Matrix(3, 3))
            page = document.new_page(width=_WIDTH, height=_HEIGHT)
            page.insert_image(fitz.Rect(20, 30, 180, 150), pixmap=image)
            page.insert_image(fitz.Rect(200, 210, 360, 330), pixmap=image)
            source = document.tobytes(deflate=True)

        paths, _ = _convert(source)
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(path.is_ring for path in paths))
        expected = [_mm([(x + dx, y + dy) for x, y in outline]) for dx, dy in ((20, 30), (200, 210))]
        self.assertLess(hausdorff_distance(union_all(paths), union_all(expected)), 0.6)

    def test_vector_contours_convert_with_an_illustration_notice(self):
        outline = ((50, 80), (115, 84), (100, 200), (50, 80))
        for words, font in (
            ('This page is for illustration only. Scale 1:10. Do not cut.', 'helv'),
            ('本页仅供示意。比例1:10。不可裁剪。', 'china-s'),
        ):
            with fitz.open() as document:
                page = document.new_page(width=_WIDTH, height=_HEIGHT)
                page.draw_polyline(outline, width=1)
                page.insert_text((20, 35), words, fontname=font)
                source = document.tobytes()

            for simple in (False, True):
                with self.subTest(font=font, simple=simple):
                    paths, _ = _convert(source, simple_mode=simple)
                    # 简化模式可能同时输出原文字。裁片本身仍按文件坐标转换。
                    self.assertTrue(any(
                        path.is_ring and hausdorff_distance(path, _mm(outline)) < .05
                        for path in paths
                    ))
                    if not simple:
                        self.assertEqual(len(paths), 1)
