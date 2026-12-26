import tempfile

import pymupdf as fitz
import unittest

from app.services.pdf_to_plt import convert_pdf_to_plt, inspect_pdf, open_pdf_document
from app.services.plt_parser import parse_plt


def _source(*, vector=True, photo=False, scan=True, overlap=False, hidden=False):
    with fitz.open() as document:
        page = document.new_page(width=400, height=500)
        if scan:
            pixels = bytes(
                0 if (10 <= x <= 180 and y in (9, 10, 175, 176)) or
                (10 <= y <= 175 and x in (10, 11, 179, 180)) else 255
                for y in range(200) for x in range(200)
            )
            kwargs = {}
            if hidden:
                group = document.add_ocg('Hidden scan', on=False)
                kwargs['oc'] = group
            page.insert_image((0, 0, 400, 400),
                              pixmap=fitz.Pixmap(fitz.csGRAY, 200, 200, pixels, False), **kwargs)
        if photo:
            pixels = bytes(
                (13 * x + 37 * y) % 180 if photo is True else 223
                for y in range(96) for x in range(128)
            )
            page.insert_image((150, 420, 390, 490),
                              pixmap=fitz.Pixmap(fitz.csGRAY, 128, 96, pixels, False))
        if overlap:
            page.draw_rect((22, 20, 360, 352), width=4)
        if vector:
            page.draw_line((10, 450), (30, 470))
        return document.tobytes()


def _convert(source, **options):
    blob, detail = convert_pdf_to_plt(
        source, {'units_per_inch': 7200, **options}, merge_over_limit=True, independent_tool=True)
    paths = []
    for shape in parse_plt(blob)['shapes']:
        points = [(point['x'] / 100, point['y'] / 100) for point in shape['points']]
        paths.append([point for i, point in enumerate(points) if i == 0 or point != points[i - 1]])
    return paths, detail


class PdfConversionVisibilityTest(unittest.TestCase):
    def test_visible_scan_and_separate_vector_share_one_output(self):
        for simple_mode in [False, True]:
            with self.subTest(simple_mode=simple_mode):
                source = _source()
                paths, result = _convert(source, simple_mode=simple_mode)
                assert result['source_types'] == ['mixed']
                assert result['raster_fallback']
                assert len(paths) == 2
                line, outline = paths
                assert line == [(10, 50), (30, 30)]
                assert len(outline) < 20 and outline[0] == outline[-1]
                xs, ys = zip(*outline)
                for measured, expected in zip((min(xs), min(ys), max(xs), max(ys)), (22, 148, 360, 480)):
                    self.assertAlmostEqual(measured, expected, delta=0.5)
                with tempfile.TemporaryDirectory() as folder:
                    preflight = inspect_pdf(source, folder, 'sample', independent_tool=True)[0]['preflight']
                assert preflight['content_type'] == 'mixed'
                assert preflight['vector_segment_upper_bound'] is None


    def test_pure_scan_has_continuous_closed_outline(self):
        paths, result = _convert(_source(vector=False))
        assert result['source_types'] == ['raster']
        assert len(paths) == 1 and paths[0][0] == paths[0][-1]


    def test_local_photo_or_watermark_is_omitted_alongside_a_reliable_outline(self):
        for photo in [True, 'watermark']:
            with self.subTest(photo=photo):
                paths, result = _convert(_source(photo=photo))
                assert paths == _convert(_source())[0]
                assert result['mixed_image_omissions'][0]['page_number'] == 1


    def test_a_short_vector_cannot_stand_in_for_an_unrecognizable_image(self):
        with self.assertRaisesRegex(ValueError, '无法确认完整的裁片轮廓'):
            _convert(_source(photo=True, scan=False))


    def test_visible_scan_overlaid_with_the_same_contour_does_not_add_a_second_edge(self):
        paths, result = _convert(_source(overlap=True))
        assert len(paths) == 2
        assert paths[0] == [(22, 480), (360, 480), (360, 148), (22, 148), (22, 480)]
        assert paths[1] == [(10, 50), (30, 30)]
        assert result['source_types'] == ['vector']


    def test_ocg_hidden_scan_does_not_get_traced(self):
        assert _convert(_source(hidden=True)) == _convert(_source(scan=False))


    def test_crossing_touching_and_tangent_vectors_leave_the_scan_closed(self):
        def sample(vector=None):
            with fitz.open() as source, fitz.open() as mixed:
                image = source.new_page(width=360, height=360)
                image.draw_rect((40, 45, 300, 310), width=1.2)
                scan = image.get_pixmap(matrix=fitz.Matrix(4, 4), colorspace=fitz.csGRAY)
                page = mixed.new_page(width=360, height=360)
                page.insert_image(page.rect, pixmap=scan)
                if vector:
                    page.draw_line(*vector, width=1.2)
                return mixed.tobytes()

        expected = _convert(sample())[0][0]
        self.assertEqual(expected[0], expected[-1])
        for vector in (((20, 175), (325, 175)), ((100, 25), (150, 45)), ((100, 44), (260, 44))):
            for simple_mode in (False, True):
                with self.subTest(vector=vector, simple_mode=simple_mode):
                    paths, info = _convert(sample(vector), simple_mode=simple_mode)
                    self.assertEqual(len(paths), 2)
                    self.assertEqual(paths[0], [(x, 360 - y) for x, y in vector])
                    self.assertEqual(paths[1], expected)
                    self.assertNotIn('mixed_image_omissions', info)

    def test_scan_preserves_fine_wide_and_close_parallel_lines(self):
        with fitz.open() as source, fitz.open() as mixed:
            image = source.new_page(width=200, height=200)
            for y, width in ((30, 0.25), (60, 3), (100, 0.8), (101.2, 0.8), (140, 0.8), (141.6, 0.8)):
                image.draw_line((20, y), (180, y), width=width)
            scan = image.get_pixmap(matrix=fitz.Matrix(4, 4), colorspace=fitz.csGRAY)
            page = mixed.new_page(width=200, height=200)
            page.insert_image(page.rect, pixmap=scan)
            paths, info = _convert(mixed.tobytes())
        self.assertEqual(len(paths), 6)
        self.assertNotIn('mixed_image_omissions', info)
        for path, expected in zip(paths, (30, 60, 100, 101.2, 140, 141.6)):
            self.assertAlmostEqual(200 - path[0][1], expected, delta=0.26)
            self.assertAlmostEqual(abs(path[-1][0] - path[0][0]), 160, delta=3.2)

    def test_scan_with_line_note_and_highlight_annotations_keeps_outline(self):
        source = _source(vector=False)
        expected = _convert(source)[0][0]
        for kind in ('line', 'highlight', 'note'):
            with self.subTest(kind=kind), fitz.open('pdf', source) as document:
                page = document[0]
                if kind == 'line':
                    annotation = page.add_line_annot((8, 120), (370, 120))
                    annotation.set_colors(stroke=(0, 0, 0))
                    annotation.set_border(width=2)
                    annotation.update()
                elif kind == 'highlight':
                    page.add_highlight_annot([(15, 10, 320, 25)])
                else:
                    page.add_text_annot((100, 80), 'SIZE 42')
                data = document.tobytes()
                for simple in (False, True):
                    paths, _ = _convert(data, simple_mode=simple)
                    self.assertIn(expected, paths)

    def test_same_thin_rectangle_omits_duplicate_but_retains_a_narrow_inner_loop(self):
        with fitz.open() as source, fitz.open() as mixed:
            original = source.new_page(width=360, height=360)
            original.draw_rect((40, 45, 300, 310), width=0.6)
            pixels = original.get_pixmap(matrix=fitz.Matrix(4, 4), colorspace=fitz.csGRAY)
            page = mixed.new_page(width=360, height=360)
            page.insert_image(page.rect, pixmap=pixels)
            page.draw_rect((40, 45, 300, 310), width=0.7)
            duplicate, _ = _convert(mixed.tobytes())
        self.assertEqual(duplicate, [[(40, 315), (300, 315), (300, 50), (40, 50), (40, 315)]])
        with fitz.open() as distinct:
            page = distinct.new_page(width=360, height=360)
            page.insert_image(page.rect, pixmap=pixels)
            page.draw_rect((40.6, 45.6, 299.4, 309.4), width=0.7)
            two, _ = _convert(distinct.tobytes())
        self.assertEqual(len(two), 2)
        self.assertTrue(all(path[0] == path[-1] for path in two))

    def test_matching_vector_top_edge_connects_the_remaining_scan_at_both_corners(self):
        from shapely import LineString, get_parts, polygonize, union_all

        with fitz.open() as source:
            original = source.new_page(width=360, height=360)
            original.draw_rect((40, 45, 300, 310), width=1.2)
            pixels = original.get_pixmap(matrix=fitz.Matrix(4, 4), colorspace=fitz.csGRAY)
        for start, end in ((40, 300), (40, 200), (90, 240), (25, 325)):
            with self.subTest(start=start, end=end), fitz.open() as mixed:
                page = mixed.new_page(width=360, height=360)
                page.insert_image(page.rect, pixmap=pixels)
                page.draw_line((start, 45), (end, 45), width=1.8)
                paths, _ = _convert(mixed.tobytes())
                merged = union_all([LineString(path) for path in paths])
                areas = [face.area for face in polygonize(get_parts(merged)).geoms]
                self.assertEqual(len(areas), 1)
                self.assertAlmostEqual(areas[0], 260 * 265, delta=170)

    def test_white_overlay_does_not_restore_hidden_raster_ink(self):
        source = _source(vector=False)
        with fitz.open('pdf', source) as document:
            document[0].draw_rect((130, 10, 170, 30), color=None, fill=(1, 1, 1))
            paths, _ = _convert(document.tobytes())
        self.assertFalse(any(path[0] == path[-1] for path in paths))
        for path in paths:
            for first, last in zip(path, path[1:]):
                if min(first[1], last[1]) > 475:
                    self.assertFalse(min(first[0], last[0]) < 130 < 170 < max(first[0], last[0]))

    def test_exact_even_odd_clip_hole_is_independent_of_perimeter_option(self):
        with fitz.open() as document:
            page = document.new_page(width=200, height=300)
            xref = document.get_new_xref()
            document.update_object(xref, '<<>>')
            document.update_stream(xref, b'q 20 20 100 100 re 40 40 40 40 re W* n '
                                        b'10 50 m 160 50 l S 10 10 m 160 10 l S Q')
            page.set_contents(xref)
            source = document.tobytes()
        expected = [[(20, 50), (40, 50)], [(80, 50), (120, 50)]]
        for preserve in (True, False):
            paths, _ = _convert(source, preserve_outer_edges=preserve)
            assert paths == expected
        hpgl, _ = convert_pdf_to_plt(source, respect_pdf_clips=True)
        assert len(parse_plt(hpgl)['shapes']) == 2


    def test_userunit_rotated_cropbox_coordinates_match_physical_display(self):
        for angle in [0, 90, 180, 270]:
            with self.subTest(angle=angle):
                with fitz.open() as document:
                    page = document.new_page(width=240, height=340)
                    original = [((30, 40), (110, 110)), ((30, 180), (110, 270))]
                    for start, end in original:
                        page.draw_line(start, end)
                    page.set_cropbox(fitz.Rect(10, 20, 210, 320))
                    page.set_rotation(angle)
                    document.xref_set_key(page.xref, 'UserUnit', '2')
                    source = document.tobytes()

                paths, _ = _convert(source)
                # Convert directly from PDF point offsets to physical points, then
                # rotate around the displayed page and invert the HPGL Y axis.
                def expected(x, y):
                    x, y = 2 * (x - 10), 2 * (y - 20)
                    return {
                        0: (x, 600 - y),
                        90: (600 - y, 400 - x),
                        180: (400 - x, y),
                        270: (y, x),
                    }[angle]
                assert paths == [[expected(*point) for point in segment] for segment in original]


    def test_normal_sized_a0_scan_preserves_the_scale(self):
        with fitz.open() as document:
            page = document.new_page(width=841 * 72 / 25.4, height=1189 * 72 / 25.4)
            pixels = bytes(
                0 if (15 <= x <= 584 and y in (15, 584)) or (15 <= y <= 584 and x in (15, 584)) else 255
                for y in range(600) for x in range(600)
            )
            page.insert_image(page.rect,
                              pixmap=fitz.Pixmap(fitz.csGRAY, 600, 600, pixels, False))
            # Keep one internal marker isolated from the outer contour.
            page.draw_line((500, 600), (750, 600))
            source = document.tobytes()
            width, height = page.rect.width, page.rect.height

        paths, _ = _convert(source)
        assert len(paths) == 2
        outline = paths[1]
        assert outline[0] == outline[-1]
        xs, ys = zip(*outline)
        self.assertAlmostEqual(max(xs) - min(xs), width * 569 / 600, delta=1.2)
        self.assertAlmostEqual(max(ys) - min(ys), height * 569 / 600, delta=2)


    def test_rejects_image_payload_and_password_before_processing(self):
        png = fitz.Pixmap(fitz.csGRAY, 2, 2, b'\xff' * 4, False).tobytes('png')
        with self.assertRaisesRegex(ValueError, '文件内容不是 PDF'):
            open_pdf_document(png, fitz)
        with fitz.open() as document:
            document.new_page()
            pdf = document.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, user_pw='synthetic-test-password')
        with self.assertRaisesRegex(ValueError, 'PDF 需要密码'):
            open_pdf_document(pdf, fitz)
