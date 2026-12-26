"""Re-read converted PDFs to check that their paper geometry is still at scale."""

import unittest

import pymupdf as fitz

from app.services.pdf_layout_optimizer import optimize_conversion_layout, optimize_pdf_layout
from app.services.pdf_to_pdf import convert_pdf_to_pdf
from test_pdf_layout_asymmetric import tiled_pdf


PT = 72 / 25.4
WIDTH, HEIGHT = 595, 842


def tiled_lines(overlap, *, matching_edge_marks=False, trim_to_paper=False):
    pitch_x, pitch_y = WIDTH - overlap, HEIGHT - overlap
    lines = []
    for row in range(3):
        for col in range(2):
            x = (col + 1) * pitch_x - 110
            y = row * pitch_y + 120 + 82 * (row * 2 + col)
            lines.append(((x, y), (x + 100 * PT, y)))
    for row in range(2):
        for col in range(3):
            x = col * pitch_x + 110 + 60 * (row * 3 + col)
            y = (row + 1) * pitch_y - 110
            lines.append(((x, y), (x, y + 100 * PT)))
    with fitz.open() as doc:
        for index in range(9):
            row, col = divmod(index, 3)
            page = doc.new_page(width=WIDTH, height=HEIGHT)
            page.insert_text((40, 50), f'SOURCE {index + 1}')
            origin = fitz.Point(col * pitch_x, row * pitch_y)
            for a, b in lines:
                a, b = fitz.Point(a) - origin, fitz.Point(b) - origin
                if page.rect.contains(a) or page.rect.contains(b):
                    if trim_to_paper:
                        a = fitz.Point(max(0, min(a.x, WIDTH)), max(0, min(a.y, HEIGHT)))
                        b = fitz.Point(max(0, min(b.x, WIDTH)), max(0, min(b.y, HEIGHT)))
                    page.draw_line(a, b, width=.8)
                    if matching_edge_marks and a.y == b.y:
                        for edge, inward in ((0, 1), (WIDTH, -1)):
                            if a.x < edge < b.x:
                                page.draw_line((edge, a.y), (edge + inward * 10, a.y), width=.8)
                    if matching_edge_marks and a.x == b.x:
                        for edge, inward in ((0, 1), (HEIGHT, -1)):
                            if a.y < edge < b.y:
                                page.draw_line((a.x, edge), (a.x, edge + inward * 10), width=.8)
        return doc.tobytes()


def convert(source, paper):
    return convert_pdf_to_pdf(source, {'paper_size': paper, 'allow_pagewise_fallback': True})


def ink_lines(page):
    return [(a, b) for draw in page.get_drawings() if draw['color'] == (0, 0, 0)
            for op, *points in draw['items'] if op == 'l' for a, b in (points,)
            if abs(a - b) > .05]


def add_numberable_frame(source, numbered):
    left, top = 37, 31
    offset = fitz.Point(left, top)
    with fitz.open('pdf', source) as originals, fitz.open() as framed:
        for index, original in enumerate(originals, 1):
            page = framed.new_page(width=WIDTH + 2 * left, height=HEIGHT + 2 * top)
            page.draw_rect((left, top, left + WIDTH, top + HEIGHT))
            if numbered:
                page.insert_text((50, 19), f'{index}/{len(originals)}')
            else:
                page.insert_text((50, 19), f'SOURCE {index}')
            for a, b in ink_lines(original):
                page.draw_line(a + offset, b + offset, width=.8)
        return framed.tobytes()


class ConversionSeamPitchTest(unittest.TestCase):
    def test_page_order_score_alone_cannot_prove_overlap(self):
        source = tiled_lines(45)
        self.assertEqual(optimize_conversion_layout(source)['confidence'], 'low')
        with self.assertRaisesRegex(ValueError, '无法确认相邻页面的裁切位置和重叠量'):
            convert_pdf_to_pdf(source, {'paper_size': 'SINGLE'})
        for paper in ('SINGLE', 'A4'):
            with self.subTest(paper=paper), fitz.open('pdf', source) as original:
                output, result = convert(source, paper)
                self.assertEqual(result['layout_fallback'], 'pagewise')
                self.assertEqual(result['skipped_page_indexes'], [])
                with fitz.open('pdf', output) as converted:
                    self.assertEqual(len(converted), len(original))
                    for index, (before, after) in enumerate(zip(original, converted, strict=True), 1):
                        self.assertEqual(after.get_text().strip(), f'SOURCE {index}')
                        if paper == 'SINGLE':
                            self.assertEqual(after.rect, before.rect)
                            self.assertEqual(after.get_pixmap().samples, before.get_pixmap().samples)
                        self.assertEqual(len(ink_lines(after)), len(ink_lines(before)))
                        for old, new in zip(ink_lines(before), ink_lines(after), strict=True):
                            self.assertAlmostEqual(abs(old[0] - old[1]), abs(new[0] - new[1]), delta=.01)

    def test_zero_overlap_proven_by_complete_paths_rejoins_at_scale(self):
        source = tiled_lines(0)
        suggestion = optimize_conversion_layout(source)
        self.assertEqual(suggestion['confidence'], 'high')
        self.assertEqual(suggestion['matched_seams'], 12)
        for paper in ('SINGLE', 'A4'):
            with self.subTest(paper=paper):
                output, result = convert(source, paper)
                self.assertEqual(result['layout_source'], 'vector_seams')
                columns = result['target_layout'].get('columns', 1)
                with fitz.open('pdf', output) as converted:
                    lines = []
                    for index, page in enumerate(converted):
                        row, col = divmod(index, columns)
                        offset = fitz.Point(col * 190 * PT, row * 277 * PT)
                        lines.extend((a + offset, b + offset) for a, b in ink_lines(page))
                for axis in (0, 1):
                    across = 1 - axis
                    along = [line for line in lines if abs(line[0][across] - line[1][across]) < .01]
                    first = min(a[across] for a, _ in along)
                    coordinates = [point[axis] for line in along if abs(line[0][across] - first) < .02
                                   for point in line]
                    self.assertAlmostEqual((max(coordinates) - min(coordinates)) / PT, 100, delta=.01)

    def test_authored_ends_at_the_paper_edge_cannot_prove_overlap(self):
        for overlap in (0, 45):
            trimmed = tiled_lines(overlap, trim_to_paper=True)
            original = tiled_lines(overlap)
            with self.subTest(overlap=overlap), fitz.open('pdf', trimmed) as clipped, \
                    fitz.open('pdf', original) as unclipped:
                self.assertEqual(
                    [page.get_pixmap().samples for page in clipped],
                    [page.get_pixmap().samples for page in unclipped],
                )
                self.assertEqual(optimize_conversion_layout(trimmed)['confidence'], 'low')
                for paper in ('SINGLE', 'A4'):
                    output, result = convert(trimmed, paper)
                    self.assertEqual(result['layout_fallback'], 'pagewise')
                    self.assertEqual(result['skipped_page_indexes'], [])
                    with fitz.open('pdf', output) as doc:
                        self.assertEqual(len(doc), 9)
                        self.assertEqual([p.get_text().strip() for p in doc],
                                         [p.get_text().strip() for p in clipped])
                        if paper == 'SINGLE':
                            self.assertEqual([p.rect for p in doc], [p.rect for p in clipped])
                        for old, new in zip(clipped, doc, strict=True):
                            for (a, b), (c, d) in zip(ink_lines(old), ink_lines(new), strict=True):
                                self.assertAlmostEqual(abs(a - b), abs(c - d), delta=.01)

    def test_square_ends_on_a_frame_do_not_prove_the_pitch(self):
        for overlap in (0, 45):
            for numbered in (False, True):
                with self.subTest(overlap=overlap, numbered=numbered):
                    source = add_numberable_frame(tiled_lines(overlap, trim_to_paper=True), numbered)
                    self.assertEqual(optimize_conversion_layout(source)['confidence'], 'low')
                    for paper in ('SINGLE', 'A4'):
                        output, result = convert(source, paper)
                        self.assertEqual(result['layout_fallback'], 'pagewise')
                        self.assertEqual(result['skipped_page_indexes'], [])
                        with fitz.open('pdf', output) as doc, fitz.open('pdf', source) as original:
                            self.assertEqual(len(doc), 9 if paper == 'SINGLE' else 18)
                            if paper == 'SINGLE':
                                self.assertFalse(result.get('has_split_guides', False))
                                self.assertEqual([p.get_text().strip() for p in doc],
                                                 [p.get_text().strip() for p in original])
                                self.assertEqual([p.rect for p in doc], [p.rect for p in original])
                                for before, after in zip(original, doc, strict=True):
                                    self.assertEqual(before.get_pixmap().samples, after.get_pixmap().samples)
                            else:
                                self.assertTrue(result['has_split_guides'])
                                for index, before in enumerate(original):
                                    original_text = before.get_text().strip()
                                    first, second = doc[2 * index], doc[2 * index + 1]
                                    self.assertEqual(first.get_text().splitlines(), [
                                        original_text, f'P{index + 1}  R1/2  C1/1  100%', '5 cm / 50 mm',
                                    ])
                                    self.assertEqual(second.get_text().splitlines(), [
                                        f'P{index + 1}  R2/2  C1/1  100%',
                                    ])

    def test_each_grid_axis_requires_an_independent_pitch_witness(self):
        for slope in (0, .02):
            with self.subTest(slope=slope), fitz.open('pdf', tiled_pdf(uniform=True)) as source, fitz.open() as modified:
                frame = fitz.Rect(source[0].get_drawings()[0]['rect'])
                for original in source:
                    page = modified.new_page(width=original.rect.width, height=original.rect.height)
                    page.draw_rect(frame)
                    for a, b in ink_lines(original):
                        if b.y - a.y > abs(b.x - a.x):
                            if abs(a.y - frame.y0) < .01:
                                b.x = a.x + (b.y - a.y) * slope
                            else:
                                a.x = b.x - (b.y - a.y) * slope
                        page.draw_line(a, b)
                output, result = convert(modified.tobytes(), 'SINGLE')
                self.assertEqual(result['layout_fallback'], 'pagewise')
                with fitz.open('pdf', output) as doc:
                    self.assertEqual(len(doc), 9)

    def test_oblique_ends_must_agree_on_the_normal_displacement(self):
        with fitz.open('pdf', tiled_pdf(uniform=True)) as source, fitz.open() as modified:
            frame = fitz.Rect(source[0].get_drawings()[0]['rect'])
            for index, original in enumerate(source):
                page = modified.new_page(width=original.rect.width, height=original.rect.height)
                page.draw_rect(frame)
                for a, b in ink_lines(original):
                    if index == 1 and abs(a.x - frame.x0) < .01 and b.x > a.x:
                        # The two ends are still close along the seam, but
                        # an oblique continuation needs a larger step change.
                        a.y += .24
                        b.y += .24
                    page.draw_line(a, b)
            data = modified.tobytes()
        self.assertEqual(optimize_pdf_layout(data)['confidence'], 'high')
        self.assertEqual(optimize_conversion_layout(data)['confidence'], 'low')
        _, result = convert(data, 'SINGLE')
        self.assertEqual(result['layout_fallback'], 'pagewise')

    def test_edge_marks_do_not_override_conflicting_untrimmed_paths(self):
        output, result = convert(tiled_lines(45, matching_edge_marks=True), 'SINGLE')
        self.assertEqual(result['layout_fallback'], 'pagewise')
        with fitz.open('pdf', output) as doc:
            self.assertEqual(len(doc), 9)

    def test_numbered_frame_preserves_outer_notch_as_plain_frame_does(self):
        for numbered in (False, True):
            with self.subTest(numbered=numbered), fitz.open('pdf', tiled_pdf(uniform=True)) as source:
                if numbered:
                    for index, page in enumerate(source):
                        page.insert_text((50, 19), f'{index + 1}/9')
                source[0].draw_polyline([(12, 350), (32, 350), (32, 381), (12, 381)], color=(0, 0, 1))
                data = source.tobytes()
                for paper in ('SINGLE', 'A4'):
                    output, result = convert(data, paper)
                    self.assertEqual(result['layout_source'], 'numbered_vector_seams' if numbered else 'vector_seams')
                    self.assertTrue(result['source_layout']['preserve_outer_edges'])
                    with fitz.open('pdf', output) as doc:
                        page = doc[0]
                        ink = [abs(a - b) for a, b in ink_lines(page)
                               if min(a.x, b.x) < 60 and 330 < min(a.y, b.y) <= max(a.y, b.y) < 415]
                        self.assertEqual(len(ink), 3)
                        for actual, expected in zip(sorted(ink), (20, 20, 31), strict=True):
                            self.assertAlmostEqual(actual, expected, delta=.15)

    def test_pagewise_ink_requires_default_view_and_print_visibility(self):
        with fitz.open() as original:
            on = original.add_ocg('CURRENT SIZE', on=True)
            off = original.add_ocg('OTHER SIZE', on=False)
            no_print = original.add_ocg('GUIDE', on=True)
            original.xref_set_key(no_print, 'Usage/Print', '<</PrintState/OFF>>')
            shown = original.set_ocmd(ocgs=[on, off], policy='AnyOn')
            hidden = original.set_ocmd(ocgs=[on, off], policy='AllOn')
            shown_expression = original.set_ocmd(ve=['and', on, ['not', off]])
            hidden_expression = original.set_ocmd(ve=['and', on, off])
            page = original.new_page(width=220, height=320)
            for y, layer in (
                    (60, on), (90, off), (120, no_print), (150, shown), (180, hidden),
                    (210, shown_expression), (240, hidden_expression)):
                annot = page.add_ink_annot([[(25, y), (25 + 52 * PT, y)]])
                annot.set_flags(fitz.PDF_ANNOT_IS_PRINT)
                annot.set_colors(stroke=(0, 0, 0))
                annot.update()
                annot.set_oc(layer)
            original.new_page(width=260, height=350)
            source = original.tobytes()
        for paper in ('SINGLE', 'A4'):
            with self.subTest(paper=paper):
                output, result = convert(source, paper)
                self.assertEqual(result['layout_fallback'], 'pagewise')
                with fitz.open('pdf', output) as converted:
                    self.assertEqual(len(converted), 2)
                    self.assertEqual(converted[0].annot_xrefs(), [])
                    lines = ink_lines(converted[0])
                    self.assertEqual(len(lines), 3)
                    positions = sorted(a.y for a, _ in lines)
                    self.assertAlmostEqual(positions[1] - positions[0], 90, delta=.01)
                    self.assertAlmostEqual(positions[2] - positions[0], 150, delta=.01)
                    for a, b in lines:
                        self.assertAlmostEqual(abs(a - b) / PT, 52, delta=.01)
                    self.assertFalse(ink_lines(converted[1]))
