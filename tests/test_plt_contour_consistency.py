"""PLT polygon closure and point line type through the actual PDF renderer."""
import math
import unittest

import pymupdf

from test_plt_conversion_grammar import black_lines, inspect_plt, parse_plt, paths_of, render_pdf


SQUARE = b'IN;PU0,0;PM0;PD4000,0,4000,4000,0,4000;'
CORNERS = [(0, 0), (4000, 0), (4000, 4000), (0, 4000), (0, 0)]
OPTIONS = {'paper_size': 'A4', 'orientation': 'portrait', 'margin_mm': 10, 'show_page_number': False}


def ink_length_mm(pdf):
    """Measure the contour including rectangles recognized by the PDF reader."""
    with pymupdf.open('pdf', pdf) as document:
        return sum(math.dist(item[1], item[2]) if item[0] == 'l' else 2 * (item[1].width + item[1].height)
                   for page in document for drawing in page.get_drawings() if drawing['color'] == (0, 0, 0)
                   for item in drawing['items']) * 25.4 / 72


class PltContourConsistencyTest(unittest.TestCase):
    def test_pm1_and_circle_close_only_when_the_pen_is_down(self):
        for stop, expected_length in ((b'PM1;', 400), (b'CI400;', 462.812)):
            with self.subTest(stop=stop):
                implicit = parse_plt(SQUARE + stop + b'PM2;EP;')
                explicit = parse_plt(SQUARE + b'PD0,0;' + stop + b'PM2;EP;')
                pen_up = parse_plt(SQUARE + b'PU;' + stop + b'PM2;EP;')
                filled = parse_plt(SQUARE + b'PU;' + stop + b'PM2;FP;')
                self.assertEqual(paths_of(implicit), paths_of(explicit))
                self.assertEqual(paths_of(implicit)[0], CORNERS)
                self.assertEqual(paths_of(pen_up)[0], CORNERS[:-1])
                self.assertEqual(paths_of(filled)[0], CORNERS)
                for whole in (False, True):
                    options = {**OPTIONS, 'single_page_output': whole}
                    for drawing, length in ((implicit, expected_length), (pen_up, expected_length - 100)):
                        pdf, _ = render_pdf(drawing, options)
                        self.assertAlmostEqual(ink_length_mm(pdf), length, delta=0.002)

    def test_subpolygon_preserves_hole_and_circle_location(self):
        hole = [(1000, 1000), (3000, 1000), (3000, 3000), (1000, 3000), (1000, 1000)]
        polygon = parse_plt(SQUARE + b'PM1;PU1000,1000;PD3000,1000,3000,3000,1000,3000;PM2;EP;')
        self.assertEqual(paths_of(polygon), [CORNERS, hole])
        outer, circle = paths_of(parse_plt(SQUARE + b'PM1;PU1000,1000;CI400;PM2;EP;'))
        self.assertEqual(outer, CORNERS)
        self.assertEqual(circle[0], (1400, 1000))
        self.assertEqual(circle[-1], circle[0])

    def test_lt0_arc_uses_existing_point_geometry_and_rejects_wrong_grid(self):
        for start, arc, columns, expected_width in (
            (7700, 'AA0,0,45', 2, 190.77429756),
            (7700, 'AR-7700,-7700,45', 2, 190.77429756),
            (7650, 'AA0,0,45', 1, 189.53550342),
        ):
            with self.subTest(start=start, arc=arc):
                source = f'IN;LT0;PU{start},{start};PM0;PD;{arc};PU;PM2;EP;'.encode()
                document = parse_plt(source)
                paths = paths_of(document)
                self.assertEqual(len(paths), 89)
                self.assertEqual(inspect_plt(source)['point_count'], 178)
                self.assertTrue(all(path == [path[0], path[0]] for path in paths))
                self.assertNotIn([(start, start)] * 2, paths)
                self.assertAlmostEqual(paths[-1][0][0], 0, places=8)
                self.assertAlmostEqual(paths[-1][0][1], start * math.sqrt(2), places=8)
                self.assertAlmostEqual(document['metrics']['width_mm'], expected_width, places=7)
                for whole in (False, True):
                    pdf, layout = render_pdf(document, {**OPTIONS, 'preview_columns': columns, 'preview_rows': 1,
                                                        'single_page_output': whole})
                    output_columns = 1 if whole else columns
                    self.assertEqual((layout['columns'], layout['rows']), (output_columns, 1))
                    lines = black_lines(pdf)
                    self.assertEqual(len(lines), output_columns)
                    self.assertEqual(sum(map(len, lines)), len(paths))
                with self.assertRaisesRegex(ValueError, '预览与实际分页不一致'):
                    render_pdf(document, {**OPTIONS, 'preview_columns': 3 - columns, 'preview_rows': 1})
