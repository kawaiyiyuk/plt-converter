import unittest

import pymupdf as fitz
from shapely import LineString, box, union_all

from app.services.pdf_to_pdf import convert_pdf_to_pdf
from test_pdf_conversion_visibility import _convert


def _source(commands, *, mask=None, mode='Alpha', opacity=None, nested=False, mask_resources='', size=(300, 400)):
    with fitz.open() as document:
        width, height = size
        page = document.new_page(width=width, height=height)
        stream = document.get_new_xref()
        document.update_object(stream, '<<>>')
        document.update_stream(stream, commands)
        page.set_contents(stream)
        resources = ''
        if mask is not None:
            form = document.get_new_xref()
            group = ' /Group << /S /Transparency /CS /DeviceGray /I true >>'
            document.update_object(form, '<< /Type /XObject /Subtype /Form '
                                   f'/BBox [0 0 {width} {height}] /Resources << {mask_resources} >>{group} >>')
            document.update_stream(form, mask)
            resources += f'/Cut << /SMask << /S /{mode} /G {form} 0 R >> >> '
        if opacity is not None:
            resources += f'/Fade << /ca {opacity} >> '
        if nested:
            group = document.get_new_xref()
            document.update_object(group, '<< /Type /XObject /Subtype /Form /BBox [0 0 300 400] '
                                   '/Group << /S /Transparency /I true >> /Resources << >> >>')
            document.update_stream(group, b'q 55 50 145 160 re W n 25 150 m 275 150 l S Q')
            document.xref_set_key(page.xref, 'Resources',
                                  f'<< /ExtGState << {resources} >> /XObject << /Inner {group} 0 R >> >>')
        else:
            document.xref_set_key(page.xref, 'Resources', f'<< /ExtGState << {resources} >> >>')
        return document.tobytes(no_new_id=True)


def _ink(*paths):
    return union_all([LineString(path) for path in paths if len(path) >= 2])


_BACK_BOX = b'50 50 180 200 re '
_FRONT = b'100 20 150 260 re f'
_BACK_OUTLINE = [(50, 50), (230, 50), (230, 250), (50, 250), (50, 50)]
_BACK_EXPOSED = [(100, 50), (50, 50), (50, 250), (100, 250)]
_FRONT_OUTLINE = [(100, 20), (250, 20), (250, 280), (100, 280), (100, 20)]
_UNMASKED = [(25, 250), (275, 250)]
_MASKED = [(75, 150), (225, 150)]


class PdfVectorOverpaintAndMasksTest(unittest.TestCase):
    def assert_ink(self, source, expected, *, tolerance=.06, paper=False):
        for simple in (False, True):
            with self.subTest(simple_mode=simple):
                paths, _ = _convert(source, metadata_mode='current', simple_mode=simple)
                actual = _ink(*paths)
                self.assertLess(actual.hausdorff_distance(expected), tolerance)
                self.assertLess(abs(actual.length - expected.length), tolerance * 4)
        if not paper:
            return
        result, detail = convert_pdf_to_pdf(
            source, {'paper_size': 'SINGLE', 'metadata_mode': 'current', 'allow_pagewise_fallback': True})
        self.assertIn('source_layout', detail)
        with fitz.open('pdf', result) as document:
            page = document[0]
            margin = 10 * 72 / 25.4
            x0, _, _, y1 = expected.bounds
            paths = [[tuple((x0 + point.x - margin, y1 + margin - point.y)) for point in item[1:]]
                     for mark in page.get_drawings() if mark.get('color') == (0, 0, 0)
                     for item in mark['items'] if item[0] == 'l']
            actual = _ink(*paths)
            self.assertLess(actual.hausdorff_distance(expected), max(.08, tolerance))
            self.assertLess(abs(actual.length - expected.length), max(.32, tolerance * 4))

    def test_opaque_gray_covers_earlier_stroke_fill_and_filled_stroke(self):
        for paint in (b'S', b'f', b'B'):
            with self.subTest(paint=paint):
                source = _source(_BACK_BOX + paint + b' q .5 g ' + _FRONT + b' Q')
                self.assert_ink(source, _ink(_BACK_EXPOSED, _FRONT_OUTLINE), paper=True)

    def test_white_and_translucent_colors_do_not_change_visible_edge_rules(self):
        source = _source(_BACK_BOX + b'B q 1 g ' + _FRONT + b' Q')
        self.assert_ink(source, _ink(_BACK_EXPOSED))
        source = _source(_BACK_BOX + b'B q /Fade gs .5 g ' + _FRONT + b' Q', opacity=.5)
        self.assert_ink(source, _ink(_BACK_OUTLINE, _FRONT_OUTLINE))

    def test_soft_mask_matches_a_hard_clip_at_full_opacity(self):
        expected = _ink(_UNMASKED, _MASKED)
        hard = _source(b'25 250 m 275 250 l S q 75 50 150 150 re W n 25 150 m 275 150 l S Q')
        self.assert_ink(hard, expected, paper=True)
        for mode in ('Alpha', 'Luminosity'):
            with self.subTest(mode=mode):
                source = _source(b'25 250 m 275 250 l S q /Cut gs 25 150 m 275 150 l S Q',
                                 mode=mode, mask=b'1 g 75 50 150 150 re f')
                self.assert_ink(source, expected, paper=True)

    def test_luminosity_black_interior_and_faded_group(self):
        # Black in a luminosity mask is zero, even inside its white support.
        source = _source(b'25 250 m 275 250 l S q /Cut gs /Inner Do Q', mode='Luminosity', nested=True,
                         mask=b'.35 g 75 50 150 150 re f 0 g 115 100 25 90 re f')
        self.assert_ink(source, _ink(_UNMASKED, [(75, 150), (115, 150)], [(140, 150), (200, 150)]))

    def test_alpha_group_attaches_to_all_masked_strokes(self):
        source = _source(b'25 250 m 275 250 l S q /Cut gs /Inner Do Q',
                         mask=b'0 g 75 50 150 150 re f', nested=True)
        self.assert_ink(source, _ink(_UNMASKED, [(75, 150), (200, 150)]))


    def test_near_tangent_vector_mask_preserves_the_visible_pen_fringe(self):
        fill = b'0 100 m 290 101 l 290 260 l 0 260 l h '
        stroke = b'10 100.5 m 280 100.5 l S'
        hard = _source(b'q ' + fill + b'W n ' + stroke + b' Q')
        expected = _ink([(10, 100.5), (145, 100.5), (280, 100.98)])
        self.assert_ink(hard, expected)
        for mode in ('Alpha', 'Luminosity'):
            with self.subTest(mode=mode):
                source = _source(b'q /Cut gs ' + stroke + b' Q', mode=mode, mask=b'1 g ' + fill + b'f')
                self.assert_ink(source, expected)

    def test_luminosity_gradient_has_no_ink_outside_its_support(self):
        ramp = (
            '/Shading << /Fade << /ShadingType 2 /ColorSpace /DeviceGray /Coords [75 0 225 0] '
            '/Function << /FunctionType 2 /Domain [0 1] /C0 [.15] /C1 [1] /N 1 >> '
            '/Extend [false false] >> >>'
        )
        source = _source(b'25 250 m 275 250 l S q /Cut gs 25 150 m 275 150 l S Q',
                         mode='Luminosity', mask=b'75 50 150 150 re W n /Fade sh',
                         mask_resources=ramp)
        self.assert_ink(source, _ink(_UNMASKED, _MASKED), tolerance=.31, paper=True)

    def test_soft_mask_can_cover_early_ink_only_where_it_is_opaque(self):
        source = _source(b'20 150 m 280 150 l S q /Cut gs .5 g 65 100 170 100 re f Q',
                          mode='Luminosity', mask=b'1 g 75 75 75 150 re f .5 g 150 75 75 150 re f')
        expected = _ink([(20, 150), (75, 150)], [(150, 150), (280, 150)])
        for simple in (False, True):
            with self.subTest(simple=simple):
                paths, _ = _convert(source, simple_mode=simple)
                cutting = _ink(*paths).intersection(LineString([(20, 150), (280, 150)]))
                self.assertTrue(cutting.equals(expected))

    def test_repeated_colored_mask_geometry_counts_once_for_the_old_line(self):
        colors = [(.1, 0, color / 12) for color in range(1, 12)]
        centers = tuple(range(20, 380, 9))
        with fitz.open() as document:
            page = document.new_page(width=400, height=300)
            page.draw_line((10, 100), (390, 100))
            for style in colors:
                for x in centers:
                    page.draw_circle((x, 100), 1.5, color=None, fill=style)
            source = document.tobytes(no_new_id=True)
        axis = LineString([(10, 200), (390, 200)])
        for simple in (False, True):
            with self.subTest(simple=simple):
                paths, _ = _convert(source, simple_mode=simple)
                cutting = _ink(*paths).intersection(axis)
                self.assertAlmostEqual(cutting.length, 380 - 3 * len(centers), delta=.15)
                self.assertTrue(all(cutting.disjoint(center) for center in (
                    LineString([(x - .5, 200), (x + .5, 200)]) for x in centers)))


    def test_full_a0_vector_mask_does_not_require_an_a0_raster_surface(self):
        source = _source(b'q /Cut gs 0 0 2384 3370 re f Q',
                         mask=b'1 g 0 0 2384 3370 re f', size=(2384, 3370))
        expected = _ink([(0, 0), (2384, 0), (2384, 3370), (0, 3370), (0, 0)])
        self.assert_ink(source, expected)

    def test_overpaint_does_not_split_a_same_color_fill_group(self):
        back = b'.5 g 50 50 180 200 re f '
        front = b'.5 g 100 20 150 260 re f'
        expected = box(50, 50, 230, 250).union(box(100, 20, 250, 280)).boundary
        self.assert_ink(_source(back + front), expected, paper=True)
        self.assert_ink(_source(back + b'.2 g 110 100 20 30 re f ' + front), expected, paper=True)
        distant = box(265, 330, 285, 360).boundary
        self.assert_ink(_source(back + b'.2 g 265 330 20 30 re f ' + front),
                        expected.union(distant), paper=True)

    def test_opaque_same_color_paint_covers_a_translucent_fill(self):
        source = _source(b'q /Fade gs .5 g ' + _BACK_BOX + b'f Q .5 g ' + _FRONT, opacity=.5)
        self.assert_ink(source, _ink(_BACK_EXPOSED, _FRONT_OUTLINE), paper=True)

    def test_luminosity_gradient_preserves_visible_part_of_wide_stroke(self):
        ramp = (
            '/Shading << /Fade << /ShadingType 2 /ColorSpace /DeviceGray /Coords [75 0 225 0] '
            '/Function << /FunctionType 2 /Domain [0 1] /C0 [.15] /C1 [1] /N 1 >> '
            '/Extend [false false] >> >>'
        )
        for y, edge in ((148, None), (149, 150.5), (151, 151)):
            with self.subTest(y=y):
                stroke = f'4 w 25 {y} m 275 {y} l S Q'.encode()
                expected = _ink(_UNMASKED) if edge is None else _ink(_UNMASKED, [(75, edge), (225, edge)])
                gradient = _source(b'25 250 m 275 250 l S q /Cut gs ' + stroke,
                                   mode='Luminosity', mask=b'75 150 150 50 re W n /Fade sh',
                                   mask_resources=ramp)
                self.assert_ink(gradient, expected, tolerance=.31)

    def test_large_page_vector_stroke_mask_does_not_require_a_full_surface(self):
        source = _source(b'25 250 m 275 250 l S q /Cut gs 0 0 m 2384 3370 l S Q',
                         mask=b'1 G 30 w 75 150 m 225 150 l S', mode='Luminosity', size=(2384, 3370))
        expected = _ink(_UNMASKED, [(2384 * 135 / 3370, 135), (2384 * 165 / 3370, 165)])
        self.assert_ink(source, expected, tolerance=.15)

    def test_full_a0_gradient_mask_respects_the_surface_budget(self):
        ramp = (
            '/Shading << /Fade << /ShadingType 2 /ColorSpace /DeviceGray /Coords [75 0 225 0] '
            '/Function << /FunctionType 2 /Domain [0 1] /C0 [.15] /C1 [1] /N 1 >> '
            '/Extend [false false] >> >>'
        )
        source = _source(b'25 250 m 275 250 l S q /Cut gs 0 0 m 2384 3370 l S Q',
                         mask=b'75 135 150 30 re W n /Fade sh', mode='Luminosity',
                         mask_resources=ramp, size=(2384, 3370))
        expected = _ink(_UNMASKED, [(2384 * 135 / 3370, 135), (2384 * 165 / 3370, 165)])
        self.assert_ink(source, expected, tolerance=1.5)

    def test_independent_color_can_precede_follow_or_interrupt_same_color_merging(self):
        from itertools import permutations

        first = b'.5 g 50 50 180 200 re f '
        second = b'.5 g 100 20 150 260 re f '
        distant = b'.2 g 50 320 20 30 re f '
        expected = box(50, 50, 230, 250).union(box(100, 20, 250, 280)).boundary
        expected = expected.union(box(50, 320, 70, 350).boundary)
        for order in permutations((first, second, distant)):
            with self.subTest(order=order):
                self.assert_ink(_source(b''.join(order)), expected)

    def test_interrupted_same_color_fills_keep_the_real_exposed_color_boundary(self):
        first = b'.5 g 50 50 180 200 re f '
        second = b'.5 g 100 20 150 260 re f '
        other = b'.2 g 80 80 40 110 re f '
        outline = box(50, 50, 230, 250).union(box(100, 20, 250, 280)).boundary
        for commands, expected in (
            (other + first + second, outline),
            (first + second + other, outline.union(box(80, 80, 120, 190).boundary)),
            (first + other + second, outline.union(box(80, 80, 100, 190).boundary)),
            (second + other + first, outline),
        ):
            with self.subTest(commands=commands):
                self.assert_ink(_source(commands), expected, paper=True)

    def test_full_opacity_mask_does_not_interrupt_same_color_merge(self):
        front = b'.5 g ' + _FRONT
        source = _source(b'.5 g ' + _BACK_BOX + b'f q /Cut gs ' + front + b' Q',
                         mask=b'1 g 0 0 300 400 re f', mode='Luminosity')
        expected = box(50, 50, 230, 250).union(box(100, 20, 250, 280)).boundary
        self.assert_ink(source, expected, paper=True)

    def test_translucent_mask_cannot_merge_with_same_color_opaque_fill(self):
        source = _source(b'q /Cut gs .5 g ' + _BACK_BOX + b'f Q .5 g ' + _FRONT,
                         mask=b'.5 g 0 0 300 400 re f', mode='Luminosity')
        self.assert_ink(source, _ink(_BACK_EXPOSED, _FRONT_OUTLINE), paper=True)

    def test_later_opaque_fill_owns_a_coincident_part_of_its_boundary(self):
        source = _source(b'.5 g 50 50 180 200 re f .2 g 100 20 150 260 re f .5 g 100 80 20 110 re f')
        a, b, t = box(50, 50, 230, 250), box(100, 20, 250, 280), box(100, 80, 120, 190)
        expected = a.difference(b).union(t).boundary.union(b.difference(t).boundary)
        self.assert_ink(source, expected, paper=True)
