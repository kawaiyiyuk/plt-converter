import unittest

import pymupdf

from app.services.pdf_metadata import decode_pdf_layout_metadata
from app.services.pdf_renderer import render_pdf, render_projection_pdf
from app.services.plt_parser import parse_plt


PT_PER_MM = 72 / 25.4
BASE_OPTIONS = {
    'paper_size': 'A4',
    'single_page_output': True,
    'show_page_number': False,
}


def black_segments(page):
    return [
        (start, end)
        for drawing in page.get_drawings()
        if drawing['color'] == (0, 0, 0)
        for kind, start, end in drawing['items']
        if kind == 'l'
    ]


def dark_pixels_near(page, x_mm, y_mm):
    pixmap = page.get_pixmap(
        matrix=pymupdf.Matrix(8, 8), colorspace=pymupdf.csGRAY,
        clip=pymupdf.Rect(*(value * PT_PER_MM for value in (
            x_mm - 1, y_mm - 1, x_mm + 1, y_mm + 1,
        ))),
    )
    return sum(sample < 224 for sample in pixmap.samples)


class PdfSingleInkTest(unittest.TestCase):
    def test_single_axis_visible_at_full_length_with_empty_exclusions(self):
        for direction, source in (
            ('horizontal', b'IN;PU-4000,-1200;PD4000,-1200;'),
            ('vertical', b'IN;PU-4000,-1200;PD-4000,6800;'),
        ):
            for margin in (0, 10):
                with self.subTest(direction=direction, margin=margin):
                    pdf, layout = render_pdf(parse_plt(source), {
                        **BASE_OPTIONS, 'margin_mm': margin, 'disabled_pages': [],
                    })
                    self.assertTrue(layout['embedded_layout']['complete_layout'])
                    with pymupdf.open('pdf', pdf) as output:
                        page = output[0]
                        width_mm = page.rect.width / PT_PER_MM
                        height_mm = page.rect.height / PT_PER_MM
                        long_axis, thin_axis = (
                            (width_mm, height_mm) if direction == 'horizontal'
                            else (height_mm, width_mm)
                        )
                        self.assertAlmostEqual(long_axis, 200 + 2 * margin, places=3)
                        self.assertAlmostEqual(thin_axis, max(1 / PT_PER_MM, 0.265 + 2 * margin), places=3)
                        strokes = black_segments(page)
                        self.assertEqual(len(strokes), 1)
                        start, end = strokes[0]
                        self.assertAlmostEqual(start.distance_to(end) / PT_PER_MM, 200, places=3)
                        self.assertGreater(dark_pixels_near(page, width_mm / 2, height_mm / 2), 0)

    def test_single_axis_deleted_tile_is_blank_and_kept_tile_still_prints(self):
        for direction, source in (
            ('horizontal', b'IN;PU-4000,-1200;PD11000,-1200;'),
            ('vertical', b'IN;PU-4000,-1200;PD-4000,13800;'),
        ):
            for margin in (0, 10):
                for removed in (0, 1):
                    with self.subTest(direction=direction, margin=margin, removed=removed):
                        pdf, layout = render_pdf(parse_plt(source), {
                            **BASE_OPTIONS, 'margin_mm': margin, 'disabled_pages': [removed],
                        })
                        self.assertEqual(layout['selected_tile_count'], 1)
                        self.assertFalse(layout['embedded_layout']['complete_layout'])
                        with pymupdf.open('pdf', pdf) as output:
                            page = output[0]
                            center = max(1 / PT_PER_MM, 0.265 + 2 * margin) / 2
                            near_start = (margin + 50, center)
                            near_end = (margin + 350, center)
                            if direction == 'vertical':
                                near_start = near_start[::-1]
                                near_end = near_end[::-1]
                            regions = (near_start, near_end)
                            self.assertEqual(dark_pixels_near(page, *regions[removed]), 0)
                            self.assertGreater(dark_pixels_near(page, *regions[1 - removed]), 0)

    def test_empty_exclusions_preserve_two_dimensional_layout_metadata(self):
        document = parse_plt(b'IN;PU0,0;PD24000,0,24000,22960,0,22960,0,0;PU4000,2000;LBsample\x03;')
        options = {**BASE_OPTIONS, 'margin_mm': 5}
        complete_pdf, complete = render_pdf(document, options)
        pdf, layout = render_pdf(document, {**options, 'disabled_pages': []})
        self.assertEqual(layout, complete)
        self.assertEqual(pdf, complete_pdf)
        with pymupdf.open('pdf', pdf) as output:
            metadata = decode_pdf_layout_metadata(output.metadata['subject'])
            self.assertIs(metadata['complete_layout'], True)
            self.assertEqual(metadata['page_slots'], [0])

    def test_circle_steps_used_for_print_and_projection_with_legacy_fallback(self):
        document = parse_plt(b'IN;PU0,0;CI20000;')
        circle = document['shapes'][0]
        self.assertEqual(circle['type'], 'circle')
        for steps in (None, 360):
            if steps is None:
                circle.pop('steps', None)
            else:
                circle['steps'] = steps
            pdf, _ = render_pdf(document, BASE_OPTIONS)
            for result in (pdf, render_projection_pdf(document)):
                with self.subTest(steps=steps), pymupdf.open('pdf', result) as output:
                    segments = black_segments(output[0])
                    self.assertEqual(len(segments), steps or 48)
                    if steps:
                        start = segments[0][0]
                        opposite = segments[steps // 2][0]
                        center = (start + opposite) / 2
                        max_chord_error = max(
                            500 - ((a + b) / 2).distance_to(center) / PT_PER_MM
                            for a, b in segments
                        )
                        self.assertLess(max_chord_error, 0.025)

    def test_nearly_flat_single_sheet_uses_a_visible_pen_width(self):
        for raw in (b'IN;PU4000,0;AA0,0,180;PD4000,0;',
                    b'IN;PU0,0;PD8000,0.0001;', b'IN;PU0,0;PD0.0001,15000;'):
            for excluded in ([], [0], [1]):
                with self.subTest(raw=raw, excluded=excluded):
                    pdf, info = render_pdf(parse_plt(raw), {
                        **BASE_OPTIONS, 'disabled_pages': excluded, 'margin_mm': 10,
                    })
                    with pymupdf.open('pdf', pdf) as result:
                        page = result[0]
                        self.assertGreaterEqual(min(page.rect.width, page.rect.height)/PT_PER_MM, 20.264)
                        horizontal = page.rect.width > page.rect.height
                        for mm in (50, 205 if horizontal else 350):
                            pos = (mm, 10.1325) if horizontal else (10.1325, mm)
                            count = dark_pixels_near(page, *pos)
                            if (mm == 50 and 0 in excluded) or (mm != 50 and 1 in excluded):
                                self.assertEqual(count, 0)
                            else:
                                self.assertGreater(count, 0)


if __name__ == '__main__':
    unittest.main()
