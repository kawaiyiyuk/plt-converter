import unittest

import pymupdf as fitz

from app.services.pdf_paint_visibility import visible_paint
from app.services.pdf_preflight import page_frame_margins
from app.services.pdf_to_plt import PdfNativeClipError
from test_pdf_conversion_visibility import _convert


def _pdf(commands, rotation=0):
    with fitz.open() as document:
        page = document.new_page(width=200, height=150)
        stream = document.get_new_xref()
        document.update_object(stream, '<<>>')
        document.update_stream(stream, commands)
        page.set_contents(stream)
        page.set_rotation(rotation)
        return document.tobytes()


_LINE = b'10 50 m 190 50 l S '
_WHITE = b'q 1 g 40 30 80 40 re f Q '
_FULL = [[(10, 50), (190, 50)]]
_CUT = [[(10, 50), (40, 50)], [(120, 50), (190, 50)]]


class PdfPaintVisibilityTest(unittest.TestCase):
    def test_full_page_white_cover_hides_only_earlier_ink(self):
        source = _pdf(_LINE + b'q 1 g 0 0 200 150 re f Q 20 40 m 45 40 l S 10 80 m 90 80 l S')
        for simple in (False, True):
            with self.subTest(simple=simple):
                self.assertEqual(_convert(source, simple_mode=simple)[0],
                                 [[(20, 40), (45, 40)], [(10, 80), (90, 80)]])

    def test_clips_only_the_older_line_and_preserves_paint_order(self):
        source = _pdf(_LINE + _WHITE + b'50 50 m 110 50 l S')
        self.assertEqual(_convert(source)[0], _CUT + [[(50, 50), (110, 50)]])
        self.assertEqual(_convert(_pdf(_WHITE + _LINE))[0], _FULL)

    def test_two_covers_and_interleaved_strokes_on_a_rotated_page(self):
        source = _pdf(_LINE + _WHITE + b'30 60 m 190 60 l S q 1 g 150 20 20 70 re f Q', 90)
        self.assertEqual(_convert(source)[0], [
            [(50, 190), (50, 160)], [(50, 80), (50, 50)], [(50, 30), (50, 10)],
            [(60, 170), (60, 50)], [(60, 30), (60, 10)],
        ])

    def test_cover_respects_rectangular_clip_and_holes(self):
        clipped = b'q 60 30 100 50 re W n ' + _WHITE + b'Q'
        self.assertEqual(_convert(_pdf(_LINE + clipped))[0],
                         [[(10, 50), (60, 50)], [(120, 50), (190, 50)]])
        hole = b'q 20 20 140 70 re 70 30 20 40 re W* n ' + _WHITE + b'Q'
        self.assertEqual(_convert(_pdf(_LINE + hole))[0],
                         [_CUT[0], [(70, 50), (90, 50)], _CUT[1]])

    def test_intersection_preserves_the_older_strokes_own_clip(self):
        source = _pdf(b'q 20 20 150 70 re 30 30 5 40 re W* n ' + _LINE + b'Q ' + _WHITE)
        self.assertEqual(_convert(source)[0],
                         [[(20, 50), (30, 50)], [(35, 50), (40, 50)], [(120, 50), (170, 50)]])

    def test_white_mask_follows_actual_filled_area(self):
        for path in (b'120 30 -80 40 re', b'40 30 m 40 70 l 120 70 l 120 30 l h'):
            with self.subTest(path=path):
                self.assertEqual(_convert(_pdf(_LINE + b'1 g ' + path + b' f'))[0], _CUT)
        for path, expected in (
            (b'40 30 m 120 30 l 80 70 l f', [[(10, 50), (60, 50)], [(100, 50), (190, 50)]]),
            (b'40 30 m 120 30 l 130 70 l 50 70 l h f*',
             [[(10, 50), (45, 50)], [(125, 50), (190, 50)]]),
            (b'40 30 80 40 re 60 40 20 20 re f*', [_CUT[0], [(60, 50), (80, 50)], _CUT[1]]),
            (b'40 30 80 40 re 60 40 20 20 re f', _CUT),
            (b'40 30 80 40 re 80 40 -20 20 re f', [_CUT[0], [(60, 50), (80, 50)], _CUT[1]]),
            (b'40 30 80 40 re 40 30 80 40 re f*', _FULL),
            (b'40 30 80 40 re 40 70 80 -40 re f', _FULL),
            (b'40 30 80 40 re 59.95 30 .1 40 re f*', [_CUT[0], [(59.95, 50), (60.05, 50)], _CUT[1]]),
        ):
            for simple in (False, True):
                with self.subTest(path=path, simple=simple):
                    self.assertEqual(_convert(_pdf(_LINE + b'1 g ' + path), simple_mode=simple)[0], expected)

    def test_clipped_rotated_triangle_hides_only_old_ink(self):
        source = _pdf(_LINE + b'q 70 10 70 70 re W n 1 g 40 30 m 120 30 l 80 70 l f Q '
                      b'71 50 m 80 50 l S', 90)
        self.assertEqual(_convert(source)[0], [
            [(50, 190), (50, 130)], [(50, 100), (50, 10)], [(50, 129), (50, 120)],
        ])

    def test_mask_intersects_implicit_closure_when_refining_candidates(self):
        source = _pdf(b'20 20 m 110 20 l 110 110 l f 1 g 30 25 10 25 re f 42 26 10 23 re f')
        from shapely import LineString, MultiLineString
        visible = MultiLineString(_convert(source)[0])
        self.assertTrue(visible.disjoint(LineString([(31, 31), (39, 39)])))
        self.assertLess(visible.distance(LineString([(63, 63), (70, 70)])), 0.01)

    def test_white_fill_does_not_erase_its_own_black_stroke(self):
        paths = _convert(_pdf(_LINE + b'1 g 40 30 80 40 re B'))[0]
        self.assertEqual(paths[:2], _CUT)
        self.assertEqual(set(paths[2]), {(40, 30), (120, 30), (40, 70), (120, 70)})

    def test_partial_opacity_and_uncertain_groups_do_not_occlude(self):
        with fitz.open('pdf', _pdf(_LINE + _WHITE)) as document:
            page = document[0]
            line, white = page.get_cdrawings()
            for change in ({'fill_opacity': 0.999}, {'fill': (1, 1, .999), 'fill_opacity': .999},
                           {'_uncertain_opacity': True}, {'fill_opacity': 0}):
                with self.subTest(change=change):
                    regions = [(line, page.rect, None), ({**white, **change}, page.rect, None)]
                    self.assertIsNone(next(visible_paint(iter(regions), fitz, None))[2])

    def test_margin_masks_do_not_expand_large_compound_paths_during_preflight(self):
        from unittest.mock import patch
        from app.services.pdf_paint_visibility import _touching_masks
        with fitz.open() as document:
            page = document.new_page(width=200, height=150)
            shape = page.new_shape()
            for y in range(1, 120):
                shape.draw_line((1, y), (199, y))
            shape.finish(closePath=False)
            shape.commit()
            for left in (0, 190):
                page.draw_rect((left, 0, left + 10, 150), color=None, fill=(1, 1, 1))
            regions = [(item, page.rect, None) for item in page.get_cdrawings()]
            with patch('app.services.pdf_paint_visibility._touching_masks', wraps=_touching_masks) as refine:
                visible = list(visible_paint(iter(regions), fitz, None))
                refine.assert_not_called()
            self.assertEqual(len(visible), 1)
            self.assertEqual(visible[0][2].bounds, (10, 0, 190, 150))

    def test_envelope_budget_rechecks_real_intersections_before_rejecting(self):
        from app.services.pdf_layout_optimizer import _extract_vector_segments
        lines = b' '.join(f'5 {y} m 195 {y} l'.encode() for y in (5, 10, 20, 80, 100, 110)) + b' S '
        small_labels = b' '.join(f'{10+i/2} 45 .4 10 re f'.encode() for i in range(205))
        grid = b' '.join(f'{10+i*5} 30 .4 35 re f 10 {31+i*1.5} 120 .4 re f'.encode() for i in range(15))
        for marks in (small_labels, grid):
            source = _pdf(lines + b'1 g ' + marks)
            self.assertEqual(_convert(source)[0], _convert(_pdf(lines))[0])
            with fitz.open('pdf', source) as doc:
                self.assertEqual(len(_extract_vector_segments(doc, fitz, exact_clips=True)[1][0]), 6)

    def test_many_distant_masks_cost_no_clip_edges_for_a_short_line(self):
        marks = b' '.join(f'{i / 2} 100 .4 1 re f'.encode() for i in range(350))
        self.assertEqual(_convert(_pdf(_LINE + b'1 g ' + marks))[0], _FULL)

    def test_a_white_label_inside_a_frame_does_not_hide_preflight_margins(self):
        with fitz.open('pdf', _pdf(b'5 5 190 140 re S ' + _WHITE)) as document:
            page = document[0]
            margins = page_frame_margins(page, page.get_cdrawings(extended=True), fitz,
                                         independent_tool=True)
            for edge in ('left', 'right', 'top', 'bottom'):
                self.assertAlmostEqual(margins[edge], 5 * 25.4 / 72)

    def test_many_white_labels_inside_a_frame_do_not_touch_its_outline(self):
        marks = b' '.join(f'{10 + i / 2} 45 .4 10 re f'.encode() for i in range(350))
        frame = b'5 5 190 140 re S '
        self.assertEqual(_convert(_pdf(frame + b'1 g ' + marks))[0], _convert(_pdf(frame))[0])

    def test_excessive_overlapping_masks_do_not_create_unsafe_seam_evidence(self):
        marks = b' '.join(f'{10 + i / 2} 45 .4 10 re f'.encode() for i in range(350))
        with fitz.open('pdf', _pdf(_LINE + b'1 g ' + marks)) as document:
            page = document[0]
            regions = [(item, page.rect, None) for item in page.get_cdrawings()]
            with self.assertRaises(PdfNativeClipError):
                list(visible_paint(iter(regions), fitz, None))
            self.assertEqual(list(visible_paint(iter(regions), fitz, None, advisory=True)), [])

    def test_cubic_white_mask_preserves_hole_and_line_outside_actual_arc(self):
        # The cubic peaks at 80 pt. Its control box reaches 100 pt.
        path = b'20 20 m 20 100 100 100 100 20 c 50 40 20 20 re f*'
        source = _pdf(_LINE + b'10 90 m 190 90 l S 1 g ' + path)
        output = _convert(source)[0]
        self.assertEqual(len(output), 4)
        self.assertEqual(output[1], [(50, 50), (70, 50)])
        self.assertEqual(output[3], [(10, 90), (190, 90)])
        t = (1 - 2**-.5) / 2
        x = 20 + 80 * (3 * t**2 - 2 * t**3)
        self.assertAlmostEqual(output[0][-1][0], x, delta=.03)
        self.assertAlmostEqual(output[2][0][0], 120 - x, delta=.03)

    def test_white_triangle_in_blend_group_is_not_used_as_an_opaque_cover(self):
        with fitz.open('pdf', _pdf(_LINE + b'1 g 40 30 m 120 30 l 80 70 l f')) as document:
            page = document[0]
            line, white = page.get_cdrawings()
            for change in ({'fill_opacity': .995}, {'_uncertain_opacity': True}):
                with self.subTest(change=change):
                    regions = [(line, page.rect, None), ({**white, **change}, page.rect, None)]
                    self.assertIsNone(next(visible_paint(iter(regions), fitz, None))[2])

    def test_white_stroke_knocks_out_only_earlier_ink_at_its_actual_width(self):
        stroke = b'q 1 G 20 w 100 30 m 100 70 l S Q '
        expected = [[(10, 50), (90, 50)], [(110, 50), (190, 50)]]
        for simple in (True, False):
            with self.subTest(simple=simple):
                self.assertEqual(_convert(_pdf(_LINE + stroke + b'95 50 m 105 50 l S'), simple_mode=simple)[0],
                                 expected + [[(95, 50), (105, 50)]])
                self.assertEqual(_convert(_pdf(stroke + _LINE), simple_mode=simple)[0], _FULL)

    def test_white_stroke_respects_original_matrix_caps_dash_gaps_and_clip(self):
        stroke = b'1 G 20 w '
        for commands, expected in (
            (b'2 0 0 1 0 0 cm 50 30 m 50 70 l S', [[(10, 50), (80, 50)], [(120, 50), (190, 50)]]),
            (b'100 55 m 100 80 l S', _FULL),
            (b'2 J 100 55 m 100 80 l S', [[(10, 50), (90, 50)], [(110, 50), (190, 50)]]),
            (b'[10 20] 0 d 100 30 m 100 70 l S', _FULL),
            (b'100 20 80 60 re W n 100 30 m 100 70 l S', [[(10, 50), (100, 50)], [(110, 50), (190, 50)]]),
            (b'1 g 60 20 60 60 re B', [[(10, 50), (50, 50)], [(130, 50), (190, 50)]]),
        ):
            with self.subTest(commands=commands):
                self.assertEqual(_convert(_pdf(_LINE + stroke + commands))[0], expected)

    def test_translucent_white_pen_preserves_the_line_below(self):
        for opacity in (0, .2, .999):
            with self.subTest(opacity=opacity), fitz.open() as document:
                page = document.new_page(width=200, height=150)
                page.draw_line((10, 100), (190, 100), color=(0, 0, 0))
                page.draw_line((100, 30), (100, 120), color=(1, 1, 1),
                               width=20, stroke_opacity=opacity)
                self.assertEqual(_convert(document.tobytes())[0], _FULL)
