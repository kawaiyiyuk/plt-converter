import unittest

import pymupdf as fitz
from shapely import LineString, hausdorff_distance, union_all

from app.services.pdf_image_policy import has_visible_isolation_residue
from app.services.pdf_mixed_visibility import MixedPageImages
from app.services.pdf_repeated_art import RepeatedRasterLabels
from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


def _artwork(rotation):
    with fitz.open() as art, fitz.open() as document:
        image = art.new_page(width=100, height=60)
        image.draw_polyline(((5, 5), (95, 10), (76, 55), (5, 5)), width=1.2, color=(0.7,) * 3)
        page = document.new_page(width=200, height=150)
        page.insert_image((100, 90, 200, 150), pixmap=image.get_pixmap(alpha=True))
        page.set_rotation(rotation)
        with fitz.open(stream=document.tobytes()) as reference:
            image_reference = reference[0].get_pixmap(matrix=fitz.Matrix(2, 2)).samples

        # 一次填充包含分布在纸内与两条纸边外的多个小路径。
        compound = document.get_new_xref()
        document.update_object(compound, '<<>>')
        document.update_stream(compound, b'180 -15 10 10 re 188 15 8 10 re 205 0 10 20 re f')
        contents = ' '.join(f'{xref} 0 R' for xref in [*page.get_contents(), compound])
        document.xref_set_key(page.xref, 'Contents', f'[{contents}]')
        return document.tobytes(), image_reference


class PdfRepeatedArtTest(unittest.TestCase):
    def test_retry_removes_straddling_graphics_only_from_image_copy(self):
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation):
                source, expected_image = _artwork(rotation)
                with fitz.open(stream=source) as original, fitz.open(stream=source) as isolated:
                    page, image_copy = original[0], isolated[0]
                    matrix = page.rotation_matrix
                    previous = page.get_bboxlog()
                    self.assertNotEqual(page.get_pixmap(matrix=fitz.Matrix(2, 2)).samples, expected_image)

                    MixedPageImages(source, fitz)._isolate_page(page, image_copy, matrix, images_only=True)

                    self.assertFalse(has_visible_isolation_residue(image_copy, fitz, matrix, images_only=True))
                    self.assertEqual(image_copy.get_pixmap(matrix=fitz.Matrix(2, 2)).samples, expected_image)
                    self.assertEqual(page.get_bboxlog(), previous)

    def test_repeated_letter_strip_can_be_omitted_without_changing_native_geometry(self):
        source, points = _letter_pages()
        paths, metadata = _convert_letters(source, [0, 1])
        for outline in points:
            self.assertLess(min(hausdorff_distance(path, outline, densify=0.1) for path in paths), 0.1)
        self.assertTrue(metadata['raster_fallback'])
        title_regions = ((167, 24, 380, 47), (442, 30, 468, 228))
        for left, top, right, bottom in title_regions:
            self.assertFalse(any(left <= path.bounds[0] / _MM and path.bounds[2] / _MM <= right
                                 and top <= 260 - path.bounds[3] / _MM and 260 - path.bounds[1] / _MM <= bottom
                                 for path in paths))
        self.assertEqual([row['page_number'] for row in metadata['mixed_image_omissions']], [1, 2])

    def test_vector_under_lettering_keeps_the_original_image_on_that_page(self):
        source, _ = _letter_pages(overlap=True)
        paths, metadata = _convert_letters(source, [0, 1])
        self.assertTrue(metadata['raster_fallback'])
        self.assertGreater(len(paths), 2)
        marker = LineString([(170 * 25.4 / 72, (260 - 33) * 25.4 / 72),
                             (355 * 25.4 / 72, (260 - 43) * 25.4 / 72)])
        self.assertLess(marker.difference(union_all(paths).buffer(0.12)).length, 0.1)

    def test_an_unselected_page_cannot_confirm_repeated_marks(self):
        source, _ = _letter_pages()
        _, metadata = _convert_letters(source, [0])
        self.assertTrue(metadata['raster_fallback'])

    def test_a_thin_outline_inside_the_repeated_image_blocks_removal(self):
        source, _ = _letter_pages(extra_contour=True)
        with fitz.open(stream=source) as document:
            evidence = RepeatedRasterLabels(document, [0, 1], fitz)
            self.assertFalse(evidence.pages)
        paths, metadata = _convert_letters(source, [0, 1])
        self.assertTrue(metadata['raster_fallback'])
        expected = LineString([((167 + x / 660 * 213) * _MM, (260 - 24 - y / 69 * 23) * _MM)
                               for x, y in _TITLE_CONTOUR])
        self.assertTrue(any(path.is_ring and hausdorff_distance(path, expected, densify=0.1) < 1
                            for path in paths))

    def test_closed_raster_piece_in_short_strip_survives_on_both_pages(self):
        for contour in (_SQUARE, _POCKET):
            with self.subTest(contour=contour):
                source, _ = _letter_pages(short_contour=contour)
                paths, metadata = _convert_letters(source, [0, 1])
                self.assertTrue(metadata['raster_fallback'])
                for page, placement in enumerate(_SHORT_CONTOUR_RECTS):
                    left, top, right, bottom = placement
                    if page == 0:
                        source_path = LineString([((left + x / 354 * (right - left)) * _MM,
                                                   (260 - top - y / 72 * (bottom - top)) * _MM)
                                                  for x, y in contour])
                    else:
                        source_path = LineString([((400 + left + y / 72 * (right - left)) * _MM,
                                                   (260 - bottom + x / 354 * (bottom - top)) * _MM)
                                                  for x, y in contour])
                    self.assertTrue(any(path.is_ring and hausdorff_distance(path, source_path, densify=0.1) < 1
                                        for path in paths))


_MM = 25.4 / 72
_TITLE_CONTOUR = ((600, 5), (653, 13), (632, 58), (600, 5))
_SQUARE = ((4, 6), (64, 6), (64, 66), (4, 66), (4, 6))
_POCKET = ((4, 6), (64, 10), (50, 65), (23, 54), (4, 6))
_SHORT_CONTOUR_RECTS = ((185, 57, 352.244, 91.016), (80, 50, 114.016, 217.244))


def _letter_pages(*, overlap=False, extra_contour=False, short_contour=None):
    with fitz.open() as document, fitz.open() as images:
        main = images.new_page(width=660, height=69)
        main.insert_text((25, 55), 'CASS NEW DESIGN', fontsize=54, fontname='hebo', color=(0.1,) * 3)
        if extra_contour:
            main.draw_polyline(_TITLE_CONTOUR, width=1)
        title = main.get_pixmap(alpha=True)
        badge = images.new_page(width=354, height=72)
        if short_contour is None:
            badge.draw_circle((33, 36), 24, width=10, color=(0.15,) * 3)
            badge.draw_circle((33, 36), 9, color=None, fill=(0.15,) * 3)
        else:
            badge.draw_polyline(short_contour, width=4, color=(0.1,) * 3)
        caption = {_SQUARE: 'SQUARE', _POCKET: 'POCKET'}.get(short_contour, 'STUDIOS')
        badge.insert_text((81, 55), caption, fontsize=49, fontname='hebo', color=(0.16,) * 3)
        mark = badge.get_pixmap(alpha=True)
        outlines = [((25, 36), (66, 105), (140, 178), (110, 220), (25, 36)),
                    ((280, 30), (365, 37), (389, 182), (335, 216), (280, 30))]
        points = []
        for index, outline in enumerate(outlines):
            page = document.new_page(width=400, height=260)
            page.draw_polyline(outline, width=1.2)
            if index:
                page.insert_image((42, 30, 68, 228), pixmap=title, rotate=90, keep_proportion=False)
                short_rect = _SHORT_CONTOUR_RECTS[index] if short_contour else (80, 70, 105, 205)
                page.insert_image(short_rect, pixmap=mark, rotate=90, keep_proportion=False)
            else:
                page.insert_image((167, 24, 380, 47), pixmap=title, keep_proportion=False)
                short_rect = _SHORT_CONTOUR_RECTS[index] if short_contour else (205, 57, 355, 80)
                page.insert_image(short_rect, pixmap=mark, keep_proportion=False)
                if overlap:
                    page.draw_line((170, 33), (355, 43), width=1.8)
            points.append(LineString([((x + index * 400) * 25.4 / 72, (260 - y) * 25.4 / 72)
                                      for x, y in outline]))
        return document.tobytes(deflate=True), points


def _convert_letters(source, selected):
    options = dict(simple_mode=True, allow_plain_fallback=False, rows=1, columns=len(selected),
                   page_slots=selected, enabled_pages=selected)
    plt, metadata = convert_pdf_to_plt(source, options, independent_tool=True, merge_over_limit=True)
    return [LineString([(point['x'] / 40, point['y'] / 40) for point in shape['points']])
            for shape in parse_plt(plt)['shapes']], metadata
