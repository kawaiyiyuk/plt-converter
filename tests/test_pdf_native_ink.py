"""回读成品，分别核对剪裁前后可见的落笔。"""
import unittest

import pymupdf as fitz

from test_pdf_conversion_visibility import _convert
from test_pdf_paint_visibility import _pdf, _LINE, _CUT, _FULL


def source(commands, resources):
    with fitz.open('pdf', _pdf(commands)) as doc:
        doc.xref_set_key(doc[0].xref, 'Resources', resources)
        return doc.tobytes()


class NativeInkTest(unittest.TestCase):
    def test_clipped_text_intersection_and_release(self):
        for outer in (b'', b'70 10 120 90 re W n '):
            data = source(b'q ' + outer + b'BT /F1 80 Tf 40 30 Td 7 Tr (HELLO) Tj ET '
                          b'20 50 m 190 50 l S Q 10 80 m 190 80 l S',
                          '<< /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >> >> >>')
            for simple in (True, False):
                with self.subTest(outer=outer, simple=simple):
                    paths = _convert(data, simple_mode=simple)[0]
                    self.assertEqual(paths[-1], [(10, 80), (190, 80)])
                    xs = [(45.44, 57.44), (80.56, 92.56), (104.08, 116.08), (157.52, 169.52)]
                    self.assertEqual(sorted((p[0][0], p[-1][0]) for p in paths[:-1]), xs[bool(outer):])

    def test_roundoff_at_clip_does_not_move_a_centerline(self):
        data = _pdf(_LINE + b'q 40 30 80 40 re W n 8 w 55 29.999 m 105 29.999 l S Q')
        self.assertEqual(_convert(data)[0][-1], [(55, 30), (105, 30)])

    def test_partial_pen_width_is_visible_inside_native_clip(self):
        for clip in (b'40 30 80 40 re', b'40 30 m 40 70 l 120 70 l 120 30 l h'):
            for y in (29.9, 28, 26, 25):
                data = _pdf(_LINE + b'q ' + clip + f' W n 8 w 55 {y} m 105 {y} l S Q'.encode())
                with self.subTest(clip=clip, y=y):
                    paths = _convert(data)[0]
                    self.assertEqual(len(paths), 2 if y > 26 else 1)
                    if y > 26:
                        self.assertEqual([pt[0] for pt in paths[1]], [55, 105])
                        self.assertTrue(all(30 <= pt[1] <= y + 4 for pt in paths[1]))

    def test_near_white_keeps_own_ink_but_covers_older_stroke(self):
        paths = _convert(_pdf(_LINE + b'q .999 g 40 30 80 40 re f Q ' + _LINE))[0]
        self.assertEqual(paths[:2], _CUT)
        self.assertEqual(set(paths[2]), {(40, 30), (120, 30), (40, 70), (120, 70)})
        self.assertEqual(paths[3:], _FULL)

    def test_white_blend_only_when_it_clears_ink(self):
        for mode in ('Screen', 'Lighten', 'Multiply', 'Darken'):
            data = source(_LINE + b'q /GS gs 1 g 40 30 80 40 re f Q',
                          f'<< /ExtGState << /GS << /BM /{mode} >> >> >>')
            with self.subTest(mode=mode):
                self.assertEqual(_convert(data)[0], _CUT if mode in ('Screen', 'Lighten') else _FULL)

    def test_group_opacity_preserves_underlying_ink_not_covered_internal_line(self):
        with fitz.open('pdf', _pdf(b'10 60 m 190 60 l S q /GS gs /F0 Do Q')) as doc:
            xref = doc.get_new_xref()
            doc.update_object(xref, '<< /Subtype /Form /FormType 1 /BBox [0 0 200 150] '
                              '/Group << /S /Transparency /I true /CS /DeviceRGB >> /Resources << >> >>')
            doc.update_stream(xref, _LINE + b'1 g 40 30 80 40 re f')
            doc.xref_set_key(doc[0].xref, 'Resources', f'<< /XObject << /F0 {xref} 0 R >> '
                             '/ExtGState << /GS << /ca .95 /CA .95 >> >> >>')
            self.assertEqual(_convert(doc.tobytes())[0], [[(10, 60), (190, 60)]] + _CUT)

    def test_oblique_clip_and_filled_pen(self):
        for commands in [b'40 30 m 140 80 l 40 130 l h W n 8 w 60 39 m 120 69 l S',
                         b'40 30 100 60 re W n 8 w 55 24 50 5 re B']:
            with self.subTest(commands=commands):
                paths = _convert(_pdf(_LINE + b'q ' + commands + b' Q'))[0]
                self.assertEqual(len(paths), 2)
                a, b = paths[-1]
                if b' B' in commands:
                    self.assertEqual(sorted([a[0], b[0]]), [55, 105])
                    self.assertTrue(all(30 <= y <= 33 for x, y in (a, b)))
                else:
                    self.assertAlmostEqual(b[0] - a[0], 60, delta=.02)
                    self.assertAlmostEqual(b[1] - a[1], 30, delta=.02)
                    self.assertTrue(all(10 <= y - .5*x <= 14 for x,y in (a, b)))

    def test_solid_paint_masks_earlier_line_only(self):
        for shade in (b'.996', b'.98', b'.75', b'0'):
            with self.subTest(shade=shade):
                paths = _convert(_pdf(_LINE + b'q ' + shade + b' g 40 30 80 40 re f Q ' + _LINE))[0]
                self.assertEqual(paths[:2], _CUT)
                self.assertEqual(paths[3:], _FULL)

    def test_skewed_partial_pen_and_pen_entering_a_clip_keep_visible_length(self):
        from shapely import MultiLineString
        for clip, segment in ((b'40 30 100 60 re', b'55 28 m 120 29.5 l'),
                              (b'40 30 m 140 80 l 40 130 l h', b'55 36 m 120 70.5 l')):
            for simple in (True, False):
                data = _pdf(_LINE + b'q ' + clip + b' W n 8 w ' + segment + b' S Q')
                with self.subTest(segment=segment, simple=simple):
                    paths = _convert(data, simple_mode=simple)[0][1:]
                    self.assertTrue(paths)
                    ink = MultiLineString(paths)
                    self.assertLess(ink.bounds[0], 57)
                    self.assertGreater(ink.bounds[2], 118)
                    self.assertLess(ink.length, 76)
                    for path in paths:
                        for x,y in path:
                            self.assertGreaterEqual(y + .01, 30 if b're' in clip else x/2 + 10)

    def test_shallow_line_does_not_reappear_outside_pen_width(self):
        data = _pdf(_LINE + b'q 40 30 100 60 re W n 8 w 55 24 m 120 25.99 l S Q')
        self.assertEqual(_convert(data)[0], _FULL)

    def test_fringe_does_not_restore_fill_closure_dashes_or_hidden_ink(self):
        prefix = _LINE + b'q 40 30 100 60 re W n '
        masked = _convert(_pdf(prefix + b'8 w 55 29 m 105 29 l S Q 1 g 70 30 15 8 re f'))[0]
        self.assertEqual(masked[1:], [[(55, 31.5), (70, 31.5)], [(85, 31.5), (105, 31.5)]])
        open_path = _convert(_pdf(prefix + b'8 w 55 29 m 80 20 l 105 29 l B Q'))[0]
        self.assertTrue(all(abs(a[0] - b[0]) < 20 for path in open_path[1:] for a,b in zip(path,path[1:])))
        dash = _convert(_pdf(prefix + b'[10 5] 0 d 8 w 55 24 50 5 re B Q'))[0]
        self.assertGreaterEqual(len(dash), 4)
        self.assertTrue(all(abs(a[0] - b[0]) <= 10 for path in dash[1:] for a,b in zip(path,path[1:])))
