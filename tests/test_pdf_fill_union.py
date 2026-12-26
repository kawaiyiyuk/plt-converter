import unittest

import pymupdf as fitz
from shapely import MultiLineString, box

from test_pdf_conversion_visibility import _convert
from test_pdf_paint_visibility import _pdf


class PdfFillUnionTest(unittest.TestCase):
    def test_equivalent_opaque_fills_have_same_visible_border(self):
        compound = _pdf(b'20 20 80 60 re 80 40 70 60 re f')
        separate = _pdf(b'20 20 80 60 re f 80 40 70 60 re f')
        with fitz.open('pdf', compound) as a, fitz.open('pdf', separate) as b:
            self.assertEqual(a[0].get_pixmap().samples, b[0].get_pixmap().samples)
        expected = box(20, 20, 100, 80).union(box(80, 40, 150, 100)).boundary
        for simple_mode in (False, True):
            with self.subTest(simple_mode=simple_mode):
                compound_paths, _ = _convert(compound, simple_mode=simple_mode)
                separate_paths, _ = _convert(separate, simple_mode=simple_mode)
                for paths in (compound_paths, separate_paths):
                    border = MultiLineString(paths)
                    self.assertEqual(border.length, expected.length)
                    self.assertTrue(border.equals(expected), paths)

    def test_hole_partly_filled_by_later_paint_still_has_its_own_border(self):
        source = _pdf(b'20 20 120 110 re 50 50 50 50 re f* 75 40 30 70 re f')
        expected = box(20, 20, 140, 130).difference(box(50, 50, 75, 100)).boundary
        paths, _ = _convert(source)
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(path[0] == path[-1] for path in paths))
        result = MultiLineString(paths)
        self.assertTrue(result.equals(expected), paths)
        self.assertEqual(result.length, expected.length)

    def test_edge_contact_has_no_extra_lap_and_point_contact_keeps_both_loops(self):
        for commands, expected in (
            (b'20 20 30 40 re f 50 20 30 40 re f', box(20, 20, 80, 60)),
            (b'20 20 30 40 re f 50 60 30 40 re f', box(20, 20, 50, 60).union(box(50, 60, 80, 100))),
        ):
            with self.subTest(commands=commands):
                paths, _ = _convert(_pdf(commands))
                actual = MultiLineString(paths)
                self.assertTrue(actual.equals(expected.boundary), paths)
                self.assertEqual(actual.length, expected.length)

    def test_independent_and_combined_strokes_survive_union(self):
        from shapely import LineString

        first = b'20 20 80 60 re '
        next_fill = b'80 40 70 60 re f'
        expected = box(20, 20, 100, 80).union(box(80, 40, 150, 100)).boundary
        for operations, retained in (
            (first + b'f 30 35 m 60 50 l S ' + next_fill,
             LineString([(30, 35), (60, 50)])),
            (first + b'B ' + next_fill,
             LineString([(100, 40), (100, 80), (80, 80)])),
            (b'[10 10] 0 d ' + first + b'B ' + next_fill,
             MultiLineString([[(100, 40), (100, 50)], [(100, 60), (100, 70)], [(90, 80), (100, 80)]])),
        ):
            with self.subTest(operations=operations):
                paths, _ = _convert(_pdf(operations))
                result = MultiLineString(paths)
                self.assertTrue(result.equals(expected.union(retained)), paths)
                self.assertAlmostEqual(result.length, expected.length + retained.length)

    def test_shared_native_clip_can_trim_union_without_creating_a_clip_edge(self):
        source = _pdf(b'q 50 10 120 120 re W n 20 20 80 60 re f 80 40 70 60 re f Q', 90)
        from shapely.affinity import affine_transform

        expected = box(20, 20, 100, 80).union(box(80, 40, 150, 100)).boundary
        expected = affine_transform(expected.intersection(box(50, 10, 170, 130)), (0, 1, -1, 0, 0, 200))
        paths, _ = _convert(source)
        actual = MultiLineString(paths)
        self.assertTrue(actual.equals(expected), paths)
        self.assertEqual(actual.length, expected.length)

    def test_different_colors_and_white_paint_keep_their_semantic_boundaries(self):
        a, b = box(20, 20, 100, 80), box(80, 40, 150, 100)
        for commands, expected in (
            # 异色的不透明填充会遮住先画轮廓，后画轮廓本身可见。
            (b'20 20 80 60 re f .7 g 80 40 70 60 re f', a.boundary.difference(b).union(b.boundary)),
            (b'20 20 80 60 re f q 1 g 70 50 40 20 re f Q 80 40 70 60 re f',
             a.boundary.difference(box(70, 50, 110, 70)).union(b.boundary)),
        ):
            with self.subTest(commands=commands):
                paths, _ = _convert(_pdf(commands))
                actual = MultiLineString(paths)
                self.assertTrue(actual.equals(expected), paths)
                self.assertAlmostEqual(actual.length, expected.length)

    def test_translucent_or_uncertain_fills_do_not_merge(self):
        from app.services.pdf_fill_union import merge_fill_regions

        with fitz.open('pdf', _pdf(b'20 20 80 60 re f 80 40 70 60 re f')) as source:
            a, b = source[0].get_cdrawings()
            for change in ({'fill_opacity': .999}, {'_uncertain_opacity': True}):
                with self.subTest(change=change):
                    regions = [(a, source[0].rect, None), ({**b, **change}, source[0].rect, None)]
                    self.assertEqual(list(merge_fill_regions(iter(regions), fitz, None)), regions)

    def test_inert_and_active_clips_preserve_visible_natural_edges(self):
        for clip_path, expected in (
            (b'5 5 185 130 re', box(20, 20, 100, 80).union(box(80, 40, 150, 100)).boundary),
            (b'35 5 155 130 re', box(35, 20, 100, 80).union(box(80, 40, 150, 100)).boundary
             .difference(MultiLineString([[(35, 20), (35, 80)]]))),
            (b'90 30 5 10 re', box(80, 40, 150, 100).boundary.difference(
                MultiLineString([[(90, 40), (95, 40)]]))),
        ):
            source = _pdf(b'q ' + clip_path + b' W n 20 20 80 60 re f Q 80 40 70 60 re f')
            for simple_mode in (False, True):
                with self.subTest(clip_path=clip_path, simple_mode=simple_mode):
                    paths, _ = _convert(source, simple_mode=simple_mode)
                    actual = MultiLineString(paths)
                    self.assertTrue(actual.equals(expected), paths)
                    self.assertAlmostEqual(actual.length, expected.length)

    def test_fully_transparent_paint_does_not_split_opaque_fill_group(self):
        for invisible in (b'10 25 m 190 25 l S', b'10 25 180 3 re f', b'10 25 180 3 re B'):
            with fitz.open('pdf', _pdf(b'20 20 80 60 re f q /Invisible gs ' + invisible +
                                       b' Q 80 40 70 60 re f')) as document:
                document.xref_set_key(document[0].xref, 'Resources',
                                       '<< /ExtGState << /Invisible << /CA 0 /ca 0 >> >> >>')
                source = document.tobytes()
            expected = box(20, 20, 100, 80).union(box(80, 40, 150, 100)).boundary
            for simple_mode in (False, True):
                with self.subTest(invisible=invisible, simple_mode=simple_mode):
                    paths, _ = _convert(source, simple_mode=simple_mode)
                    actual = MultiLineString(paths)
                    self.assertTrue(actual.equals(expected), paths)
                    self.assertAlmostEqual(actual.length, expected.length)

    def test_explicit_stroke_shares_the_oblique_fill_edge_without_duplicate_length(self):
        from shapely import Polygon

        a = Polygon([(12, 23), (91, 31), (45, 113)])
        b = Polygon([(51, 20), (120, 56), (78, 122)])
        source = _pdf(b'12 23 m 91 31 l 45 113 l h B 51 20 m 120 56 l 78 122 l f')
        paths, _ = _convert(source)
        actual = MultiLineString(paths)
        expected_length = a.union(b).length + a.boundary.intersection(b).length
        self.assertAlmostEqual(actual.length, expected_length, delta=.05)
        self.assertLess(actual.hausdorff_distance(a.union(b).boundary.union(a.boundary)), .02)

    def test_distant_white_and_invisible_text_do_not_split_opaque_fills(self):
        expected = box(20, 20, 100, 80).union(box(80, 40, 150, 100)).boundary
        white = _pdf(b'20 20 80 60 re f q 1 g 10 105 40 15 re f Q 80 40 70 60 re f')
        with fitz.open('pdf', _pdf(b'20 20 80 60 re f q /Invisible gs BT /F 12 Tf '
                                   b'40 50 Td (Text) Tj ET Q 80 40 70 60 re f')) as document:
            document.xref_set_key(document[0].xref, 'Resources',
                                   '<< /ExtGState << /Invisible << /CA 0 /ca 0 >> >> '
                                   '/Font << /F << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >>')
            invisible_text = document.tobytes()
        for source in (white, invisible_text):
            for simple_mode in (False, True):
                with self.subTest(source=source == white, simple_mode=simple_mode):
                    paths, _ = _convert(source, simple_mode=simple_mode)
                    actual = MultiLineString(paths)
                    self.assertTrue(actual.equals(expected), paths)
                    self.assertAlmostEqual(actual.length, expected.length)

    def test_white_knockout_inside_fill_does_not_swallow_repainted_outline(self):
        source = _pdf(b'20 20 130 110 re f q 1 g 45 45 70 60 re f Q 60 60 20 20 re f')
        paths, _ = _convert(source)
        actual = MultiLineString(paths)
        self.assertTrue(actual.covers(box(60, 60, 80, 80).boundary), paths)
