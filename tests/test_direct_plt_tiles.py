"""Read PLT-to-PDF output at 1:1 and count the emitted vector segments."""

import unittest
from collections import Counter

import pymupdf

from app.services.pdf_renderer import render_pdf
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt


MARGIN = 10
PT_TO_MM = 25.4 / 72
A4 = (210, 297)
OPTIONS = {'margin_mm': MARGIN, 'show_page_number': False}


def plot(*strokes):
    """Use top-origin fixture coordinates, with a nonzero HPGL origin."""
    def hpgl(point):
        return f'{round((point[0] + 17.5) * 40)},{round((-point[1] - 8.25) * 40)}'

    commands = ['IN;SP1;']
    for start, *rest in strokes:
        commands.append(f'PU{hpgl(start)};PD{",".join(map(hpgl, rest))};')
    return parse_plt(''.join(commands).encode('ascii'))


def segment(first, second):
    return tuple(sorted((first, second)))


def ink(page, offset=(0, 0)):
    # PDF coordinates are rounded during encoding and reading. Quantizing to
    # 0.005 mm tolerates that roundoff while resolving adjacent HPGL units.
    def point_mm(point):
        return tuple(round((coord * PT_TO_MM - MARGIN + delta) * 200) / 200
                     for coord, delta in zip(point, offset, strict=True))

    lines = Counter()
    for drawing in page.get_drawings():
        if drawing['color'] != (0, 0, 0):
            continue
        for op, *args in drawing['items']:
            if op == 'l':
                points = args
            elif op == 're':
                rect = args[0]
                points = (rect.tl, rect.tr, rect.br, rect.bl, rect.tl)
            elif op == 'qu':
                quad = args[0]
                points = (quad.ul, quad.ur, quad.lr, quad.ll, quad.ul)
            else:
                raise AssertionError(f'Unexpected PDF ink operator {op}')
            points = list(map(point_mm, points))
            lines.update(segment(a, b) for a, b in zip(points, points[1:]) if a != b)
    return lines


class DirectPltTilesTest(unittest.TestCase):
    def assert_paper_mm(self, page, size):
        self.assertAlmostEqual(page.rect.width * PT_TO_MM, size[0], delta=.001)
        self.assertAlmostEqual(page.rect.height * PT_TO_MM, size[1], delta=.001)

    def read_tiles(self, drawing, size, columns, rows, selected=None, **options):
        slots = list(range(columns * rows)) if selected is None else sorted(set(selected))
        if selected is not None:
            options['enabled_pages'] = selected
        data, layout = render_pdf(
            drawing, {**OPTIONS, 'preview_columns': columns, 'preview_rows': rows, **options},
        )
        self.assertEqual((layout['columns'], layout['rows']), (columns, rows))
        self.assertEqual(layout['page_count'], len(slots))
        output_by_slot = {slot: i for i, slot in enumerate(slots)}
        self.assertEqual(layout['embedded_layout']['page_slots'],
                         [output_by_slot.get(i) for i in range(columns * rows)])
        pitch_x, pitch_y = (dimension - 2 * MARGIN for dimension in size)
        result = []
        with pymupdf.open('pdf', data) as pdf:
            self.assertEqual(len(pdf), len(slots))
            for page, slot in zip(pdf, slots, strict=True):
                self.assert_paper_mm(page, size)
                row, col = divmod(slot, columns)
                x0, y0 = col * pitch_x, row * pitch_y
                marks = ink(page, (x0, y0))
                for line in marks:
                    for x, y in line:
                        self.assertTrue(x0 <= x <= x0 + pitch_x and y0 <= y <= y0 + pitch_y,
                                        f'Ink outside source tile {slot}: {(x, y)}')
                result.append(marks)
        return result

    def test_internal_seams_emit_once_and_either_single_tile_keeps_the_original_strokes(self):
        for orientation, axis, size in (('portrait', 0, A4), ('portrait', 1, A4),
                                        ('landscape', 0, A4[::-1])):
            with self.subTest(orientation=orientation, axis=axis):
                seam = size[axis] - 2 * MARGIN

                def point(across, along):
                    return (across, along) if axis == 0 else (along, across)

                origin, cut, end = (point(across, 0) for across in (0, seam, seam + 110))
                before, exact, after = [
                    (point(across, 20), point(across, 120))
                    for across in (seam - .025, seam, seam + .025)
                ]
                drawing = plot((origin, end), before, exact, exact[::-1], after)
                grid = (2, 1) if axis == 0 else (1, 2)
                left = Counter([segment(origin, cut), segment(*before)])
                right = Counter([segment(cut, end), segment(*after)])
                repeated = Counter({segment(*exact): 2})
                actual_left, actual_right = self.read_tiles(drawing, size, *grid, orientation=orientation)
                with self.subTest(selection='both'):
                    self.assertEqual(actual_left + actual_right, left + right + repeated)
                    self.assertIn((actual_left, actual_right),
                                  ((left + repeated, right), (left, right + repeated)))
                for slot, expected in enumerate((left, right)):
                    with self.subTest(selection=slot):
                        output = self.read_tiles(drawing, size, *grid, [slot], orientation=orientation)
                        self.assertEqual(output, [expected + repeated])

    def test_mixed_deleted_pages_keep_the_matching_parts_across_rows(self):
        strokes = [
            ((0, 0), (500, 0)),
            ((500, 680), (500, 700)),
            ((190, 60), (190, 160)),
            ((220, 277), (320, 277)),
            ((380, 80), (380, 160)),
            ((20, 277), (120, 277)),
            ((40, 554), (100, 554)),
            ((380, 600), (380, 665)),
            ((160, 500), (230, 570)),
        ]
        drawing = plot(*strokes)
        selected = [6, 1, 0, 5, 4]
        expected = [
            ((0, 0), (190, 0)), ((190, 0), (380, 0)), *strokes[2:7],
            ((190, 530), (214, 554)),
        ]
        actual = self.read_tiles(drawing, A4, 3, 3, selected)
        with self.subTest(output='tiled'):
            self.assertEqual(sum(actual, Counter()), Counter(segment(*line) for line in expected))

        # The single-sheet form clips PDF ink in place, keeping the full paper
        # dimensions and the portions lying in selected cells.
        data, layout = render_pdf(drawing, {
            **OPTIONS, 'single_page_output': True, 'preview_columns': 3, 'preview_rows': 3,
            'disabled_pages': [2, 3, 7, 8],
        })
        self.assertEqual(layout['selected_tile_count'], len(selected))
        with pymupdf.open('pdf', data) as pdf:
            self.assertEqual(len(pdf), 1)
            self.assert_paper_mm(pdf[0], (520, 720))
            for visible, centers in (
                (True, [(60, 0), (190, 100), (260, 277), (380, 100), (60, 277), (65, 554), (205, 545)]),
                (False, [(435, 0), (500, 690), (380, 630), (175, 515), (223, 563)]),
            ):
                for x, y in centers:
                    with self.subTest(visible=visible, center=(x, y)):
                        clip = pymupdf.Rect(*[(value + MARGIN) / PT_TO_MM
                                             for value in (x - .4, y - .4, x + .4, y + .4)])
                        sample = pdf[0].get_pixmap(clip=clip, dpi=288, colorspace=pymupdf.csRGB)
                        pixels = sample.samples
                        rgb = zip(pixels[0::3], pixels[1::3], pixels[2::3], strict=True)
                        self.assertEqual(any(max(pixel) < 140 for pixel in rgb), visible)

    def test_cross_page_closed_rectangle_preserves_scale_on_a4_through_a0_and_whole_sheet(self):
        sizes = {'A4': A4, 'A3': (297, 420), 'A2': (420, 594),
                 'A1': (594, 841), 'A0': (841, 1189)}
        for paper, size in sizes.items():
            with self.subTest(paper=paper):
                x, y = (dimension - 2 * MARGIN for dimension in size)
                width, height = x + 54.975, y + 67.025
                corners = [(0, 0), (width, 0), (width, height), (0, height), (0, 0)]
                drawing = plot(corners)
                actual = self.read_tiles(drawing, size, 2, 2, paper_size=paper)
                outlines = [
                    [(x, 0), (0, 0), (0, y)],
                    [(x, 0), (width, 0), (width, y)],
                    [(0, y), (0, height), (x, height)],
                    [(width, y), (width, height), (x, height)],
                ]
                self.assertEqual(actual, [
                    Counter(segment(a, b) for a, b in zip(path, path[1:])) for path in outlines
                ])
                data, _ = render_pdf(drawing, {**OPTIONS, 'paper_size': paper, 'single_page_output': True})
                with pymupdf.open('pdf', data) as pdf:
                    self.assertEqual(len(pdf), 1)
                    self.assert_paper_mm(pdf[0], (width + 2 * MARGIN, height + 2 * MARGIN))
                    self.assertEqual(ink(pdf[0]), Counter(segment(a, b) for a, b in zip(corners, corners[1:])))

    def test_sparse_batches_of_a_90_tile_source_keep_their_global_positions(self):
        strokes = []
        for slot in range(90):
            row, col = divmod(slot, 10)
            x, y = (col * 190 + 20 + col, row * 277 + 25 + row) if slot else (0, 0)
            strokes.append(((x, y), (x + 10 + slot % 7, y + 2 + slot % 11)))
        drawing = plot(*strokes)
        for batch in ([80], [89, 80, 89], list(range(0, 90, 2)), list(range(1, 90, 2))):
            with self.subTest(first_slot=batch[0], batch_size=len(batch)):
                actual = self.read_tiles(drawing, A4, 10, 9, batch)
                self.assertEqual(actual, [
                    Counter([segment(*strokes[slot])]) for slot in sorted(set(batch))
                ])
