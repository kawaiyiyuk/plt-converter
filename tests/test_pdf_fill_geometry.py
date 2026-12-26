import unittest

import pymupdf as fitz
from shapely import MultiLineString, Polygon, box

from test_pdf_paint_visibility import _pdf
from test_pdf_conversion_visibility import _convert


def _boundaries(commands):
    from app.services.pdf_fill_geometry import fill_paths
    with fitz.open('pdf', _pdf(commands)) as document:
        drawing, = document[0].get_cdrawings()
        return MultiLineString([[(p.x, 150 - p.y) for p in path] for path in fill_paths(drawing, fitz)])


class PdfFillGeometryTest(unittest.TestCase):
    def test_implicit_closure_is_per_subpath_and_only_for_fills(self):
        path = b'10 10 m 45 10 l 45 45 l 100 10 m 140 10 l 140 45 l '
        for simple in (True, False):
            fill = _convert(_pdf(path + b'f'), simple_mode=simple)[0]
            stroke = _convert(_pdf(path + b'S'), simple_mode=simple)[0]
            self.assertEqual(len(fill), 2)
            self.assertEqual(len(stroke), 2)
            self.assertTrue(all(len(p) == 4 and p[0] == p[-1] for p in fill))
            self.assertTrue(all(len(p) == 3 and p[0] != p[-1] for p in stroke))

    def test_empty_and_cancelled_fills_leave_only_the_reference_stroke(self):
        for operations in (b'10 10 m 190 10 l f', b'10 10 70 70 re 10 10 70 70 re f*',
                           b'10 10 70 70 re 10 80 70 -70 re f'):
            for simple in (True, False):
                with self.subTest(operations=operations, simple=simple):
                    paths = _convert(_pdf(b'1 1 m 3 3 l S ' + operations), simple_mode=simple)[0]
                    self.assertEqual(paths, [[(1, 1), (3, 3)]])

    def test_compound_areas_match_the_pdf_winding_rule(self):
        a, b, c = box(10, 10, 80, 80), box(40, 40, 110, 110), box(30, 30, 50, 50)
        for operations, area in (
            (b'40 40 70 70 re f', a.union(b)),
            (b'40 40 70 70 re f*', a.symmetric_difference(b)),
            (b'110 40 -70 70 re f', a.symmetric_difference(b)),
            (b'30 30 20 20 re f', a),
            (b'30 30 20 20 re f*', a.difference(c)),
            (b'30 50 20 -20 re f', a.difference(c)),
            (b'80 10 70 70 re f', box(10, 10, 150, 80)),
            (b'10 10 70 70 re 30 50 20 -20 re f', a),
        ):
            with self.subTest(operations=operations):
                result = _boundaries(b'10 10 70 70 re ' + operations)
                self.assertTrue(result.equals(area.boundary), result)
                self.assertAlmostEqual(result.length, area.length)

    def test_intersecting_ring_can_have_zero_signed_area_and_two_lobes(self):
        crossing = b'10 10 m 80 80 l 10 80 l 80 10 l f'
        top = Polygon([(10, 80), (80, 80), (45, 45)])
        bottom = Polygon([(10, 10), (80, 10), (45, 45)])
        self.assertTrue(_boundaries(crossing).equals(top.union(bottom).boundary))

    def test_cubic_fill_and_stroke_preserve_the_curved_outer_edge(self):
        paths = _boundaries(b'[4 4] 2 d 20 20 m 20 100 100 100 100 20 c B')
        self.assertAlmostEqual(paths.bounds[3], 80, delta=.5)
        self.assertTrue(paths.covers(MultiLineString([[(20, 20), (100, 20)]])))

    def test_repeated_compound_path_collapses_before_overlay(self):
        shape = b'10 10 70 70 re '
        self.assertTrue(_boundaries(shape * 25000 + b'f*').is_empty)
        self.assertTrue(_boundaries(shape * 25001 + b'f').equals(box(10, 10, 80, 80).boundary))

    def test_translated_glyphs_with_holes_do_not_need_overlay(self):
        from unittest.mock import patch
        from app.services.pdf_fill_geometry import fill_paths
        commands = []
        for i in range(600):
            x = i * 8
            commands.extend([('re', (x, 0, x + 7, 9), 1), ('re', (x + 2, 2, x + 5, 6), -1),
                             ('re', (x + 3, 3, x + 4, 5), 1)])
        with patch('app.services.pdf_fill_geometry._overlay', side_effect=AssertionError):
            paths = fill_paths({'items': commands, 'type': 'fs'}, fitz)
        self.assertEqual(len(paths), 1800)
        self.assertTrue(all(len(path) == 5 and path[0] == path[-1] for path in paths))

    def test_collapsed_fill_has_no_ink_even_when_disconnected(self):
        commands = b'1 1 m 1 1 l 1 1 l 1 1 l 8 9 m 30 9 l 10 9 l f'
        self.assertTrue(_boundaries(commands).is_empty)

    def test_grid_intersections_are_bounded_before_polygonization(self):
        from unittest.mock import patch
        from app.services.pdf_fill_geometry import fill_paths
        from app.services.pdf_to_plt import PdfNativeClipError
        items = [('re', (x, 0, x + .5, 201), 1) for x in range(1, 201)]
        items += [('re', (0, y, 201, y + .5), 1) for y in range(1, 201)]
        with patch('shapely.node', side_effect=AssertionError):
            with self.assertRaises(PdfNativeClipError):
                fill_paths({'items': items, 'type': 'f'}, fitz)

    def test_long_thin_cubic_fill_keeps_area_even_below_plot_tolerance(self):
        # A long, shallow curve flattened to one chord would vanish as an
        # empty fill despite spanning almost the full page.
        curve = b'10 80 m 45 80.4 150 80.4 190 80 c '
        for paint in (b'f', b'B'):
            with self.subTest(paint=paint):
                source = _pdf(b'10 30 m 20 30 l S ' + curve + paint)
                reference, *paths = _convert(source)[0]
                self.assertEqual(reference, [(10, 30), (20, 30)])
                self.assertEqual(len(paths), 1)
                self.assertEqual(paths[0][0], paths[0][-1])
                self.assertAlmostEqual(max(y for _, y in paths[0]), 80.3, delta=.05)
                self.assertAlmostEqual(MultiLineString(paths).length, 360, delta=.01)

    def test_dashed_inner_stroke_survives_nonzero_fill_without_retracing_the_outside(self):
        source = _pdf(b'[5 5] 0 d 10 10 120 120 re 30 30 20 20 re B')
        for simple in (True, False):
            with self.subTest(simple=simple):
                paths = _convert(source, simple_mode=simple)[0]
                output = MultiLineString(paths)
                self.assertTrue(output.covers(box(10, 10, 130, 130).boundary))
                self.assertAlmostEqual(output.length, 480 + 8 * 5)
                self.assertEqual(len(paths), 9)

    def test_moveto_at_previous_endpoint_starts_a_fresh_fill_white_mask_or_clip(self):
        shared = b'18 18 m 108 18 l 108 108 l 108 108 m 198 108 l 198 18 l '
        explicit = b'18 18 m 108 18 l 108 108 l h 108 108 m 198 108 l 198 18 l h '
        line = b'18 54 m 199 54 l S '
        for before, after in ((b'', b'f'), (line + b'1 g ', b'f'), (b'', b'W n ' + line)):
            for rotation in (0, 90):
                for simple in (True, False):
                    with self.subTest(before=before, after=after, rotation=rotation, simple=simple):
                        actual = _convert(_pdf(before + shared + after, rotation), simple_mode=simple)[0]
                        expected = _convert(_pdf(before + explicit + after, rotation), simple_mode=simple)[0]
                        self.assertTrue(MultiLineString(actual).equals(MultiLineString(expected)))
                        self.assertAlmostEqual(MultiLineString(actual).length, MultiLineString(expected).length)

    def test_fill_cache_distinguishes_same_items_with_new_start(self):
        first = b'18 18 m 108 18 l 108 108 l 198 108 l 198 18 l f '
        second = b'18 18 m 108 18 l 108 108 l 108 108 m 198 108 l 198 18 l f'
        outline = Polygon([(18, 18), (108, 108), (198, 108), (198, 18)]).boundary
        union = MultiLineString(_convert(_pdf(first + second))[0])
        self.assertTrue(union.equals(outline))
        self.assertAlmostEqual(union.length, outline.length)
        different_colors = MultiLineString(_convert(_pdf(first + b'.5 g ' + second))[0])
        diagonals = MultiLineString([[(18, 18), (108, 108)], [(108, 108), (198, 18)]])
        self.assertTrue(different_colors.covers(diagonals))

    def test_native_replay_preserves_transformed_form_paths_and_omits_empty_moves(self):
        from app.services.pdf_path_boundaries import recover_path_boundaries
        ops = (b'2 2 m f 3 3 m S 18 18 m 108 18 l 108 108 l 108 108 m 198 108 l 198 18 l f '
               b'1 G 20 w 100 30 m 100 70 l S')
        for rotation in (0, 35, 90):
            with self.subTest(rotation=rotation), fitz.open('pdf', _pdf(ops)) as source, fitz.open() as doc:
                page = doc.new_page(width=400, height=400)
                page.show_pdf_page(fitz.Rect(10, 10, 210, 160), source, 0, rotate=rotation)
                drawings = page.get_cdrawings(extended=True)
                replay = recover_path_boundaries(page, drawings, fitz, advisory=True)
                self.assertEqual(len(drawings), len(replay))
                self.assertEqual(sum('_fill_items' in item for item in replay), 1)
                self.assertEqual(sum('_white_stroke' in item for item in replay), 1)
                self.assertEqual(len(_convert(doc.tobytes())[0]), 3)
