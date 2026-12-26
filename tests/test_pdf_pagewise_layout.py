"""No inferred arrangement may be used after automatic layout declines."""
import unittest
from unittest.mock import patch

import pymupdf as fitz

from app.routes import parse_pdf_to_pdf_options
from app.services.pdf_to_pdf import convert_pdf_to_pdf
from app.services.pdf_renderer import MM_TO_PT as PT
from app.services.pdf_to_plt import read_pdf_layout_metadata


def repage(data, paper='SINGLE'):
    return convert_pdf_to_pdf(data, dict(paper_size=paper, allow_pagewise_fallback=True))


def letters(sizes):
    with fitz.open() as doc:
        for i, (width, height) in enumerate(sizes):
            page = doc.new_page(width=width, height=height)
            page.insert_text((20, 55), f'SOURCE-{i+1}')
        return doc.tobytes()


class PagewiseConversionTest(unittest.TestCase):
    def test_legacy_request_does_not_silently_change_its_contract(self):
        default = {'paper_size': 'A4'}
        self.assertEqual(parse_pdf_to_pdf_options(default), default)
        self.assertEqual(parse_pdf_to_pdf_options(dict(default, allow_pagewise_fallback='false')), default)
        self.assertTrue(parse_pdf_to_pdf_options(dict(default, allow_pagewise_fallback='true'))['allow_pagewise_fallback'])
        with self.assertRaises(ValueError):
            parse_pdf_to_pdf_options(dict(default, allow_pagewise_fallback='maybe'))
        with self.assertRaisesRegex(ValueError, '无法可靠识别'):
            convert_pdf_to_pdf(letters([(300, 500)]*2), default)

    def test_one_perfect_seam_is_not_permission_to_guess(self):
        with fitz.open() as source:
            for i in range(2):
                page = source.new_page(width=500, height=600)
                for y in (72, 129, 181):
                    a, b = (400, 500-8*PT) if i == 0 else (8*PT, 100)
                    page.draw_line((a,y), (b,y))
                page.insert_text((100,300), f'P-{i}')
                page.draw_rect((480, 215, 490, 265), fill=(0,0,1), color=None)
            output, result = repage(source.tobytes())
        self.assertEqual(result['layout_fallback'], 'pagewise')
        self.assertEqual(result['output_page_count'], 2)
        self.assertNotIn('output_width_mm', result)
        self.assertIsNone(read_pdf_layout_metadata(output))
        with fitz.open('pdf', output) as document:
            for i, page in enumerate(document):
                self.assertEqual(page.get_text().strip(), f'P-{i}')
                self.assertEqual((page.rect.width, page.rect.height), (500, 600))
                self.assertIn(bytes([0,0,255]), page.get_pixmap(clip=fitz.Rect(482,230,487,245)).samples)

    def test_ambiguity_ignores_even_a_fully_populated_grid_and_skipped_cover(self):
        data = letters([(600, 400), (400, 500), (300, 220), (280, 300), (500, 500)])
        candidate = dict(rows=2, columns=2, order='column', page_slots=[3, 1, 2, 4],
                         confidence='low', layout_ambiguous=True, matched_seams=4)
        with patch('app.services.pdf_to_pdf._skipped_cover_page_indexes', return_value=[0]), \
                patch('app.services.pdf_to_pdf.optimize_pdf_layout', return_value=candidate), \
                patch('app.services.pdf_to_pdf.convert_pdf_to_plt') as to_plt:
            output, result = repage(data)
        to_plt.assert_not_called()
        self.assertEqual(result['skipped_page_indexes'], [])
        with fitz.open('pdf', data) as source, fitz.open('pdf', output) as out:
            self.assertEqual(len(out), len(source))
            for before, after in zip(source, out):
                self.assertEqual(after.rect, before.rect)
                self.assertEqual(after.get_text(), before.get_text())

    def test_scans_and_blank_keep_order_and_size(self):
        with fitz.open() as doc:
            for i in range(3):
                p = doc.new_page(width=500, height=690)
                if i != 1:
                    color = (0,0,255) if i == 0 else (0,255,0)
                    pix = fitz.Pixmap(fitz.csRGB, 20, 16, bytes(color)*320, False)
                    p.insert_image((30,50,460,660), pixmap=pix, keep_proportion=False)
            data = doc.tobytes()
        for target in ('SINGLE', 'A4', 'A0'):
            printed, result = repage(data, target)
            self.assertEqual(result['layout_fallback'], 'pagewise')
            self.assertEqual(result['output_page_count'], 3)
            with fitz.open('pdf', printed) as output:
                self.assertFalse(output[1].get_image_info())
                for i, color in [(0, (0,0,255)), (2, (0,255,0))]:
                    box = fitz.Rect(output[i].get_image_info()[0]['bbox'])
                    self.assertAlmostEqual(box.width, 430, places=2)
                    self.assertAlmostEqual(box.height, 610, places=2)
                    self.assertEqual(output[i].get_pixmap(clip=fitz.Rect(box.x0+10,box.y0+10,
                                                                       box.x0+14,box.y0+14)).pixel(1,1), color)

    def test_full_a4_and_rounded_a4_stay_on_one_sheet_each(self):
        output, result = repage(letters([(595,842), (210*PT,297*PT), (842,595)]), 'A4')
        self.assertEqual(result['output_page_count'], 3)
        self.assertNotIn('has_split_guides', result)
        with fitz.open('pdf', output) as doc:
            for i, page in enumerate(doc):
                self.assertEqual(page.get_text().strip(), f'SOURCE-{i+1}')
                self.assertAlmostEqual(min(page.rect.width, page.rect.height)/PT, 210, places=2)

    def test_one_oversize_page_splits_before_next_original(self):
        with fitz.open() as doc:
            page=doc.new_page(width=340*PT, height=160*PT)
            for x, label in [(20, 'Left'), (310, 'Right')]:
                page.insert_text((x*PT,50*PT), label)
            doc.new_page(width=140*PT, height=170*PT).insert_text((20,50), 'Last')
            output, result = repage(doc.tobytes(), 'A4')
        self.assertEqual(result['output_page_count'], 3)
        with fitz.open('pdf', output) as doc:
            self.assertEqual([p.get_text().splitlines()[0] for p in doc], ['Left', 'Right', 'Last'])
            self.assertIn('P1  R1/1  C1/2  100%', doc[0].get_text())
            self.assertIn('P1  R1/1  C2/2  100%', doc[1].get_text())
            self.assertEqual(doc[2].get_text().strip(), 'Last')
        self.assertTrue(result['has_split_guides'])

    def test_single_source_split_guides_are_outside_the_artwork(self):
        # The one-axis cases touch both edges on the axis that is not split.
        for width, height, positions in (
            (380, 297, [(1, 1), (1, 2)]),
            (210, 554, [(1, 1), (2, 1)]),
            (380, 554, [(1, 1), (1, 2), (2, 1), (2, 2)]),
        ):
            with self.subTest(width=width, height=height), fitz.open() as source:
                page = source.new_page(width=width * PT, height=height * PT)
                pixels = fitz.Pixmap(fitz.csRGB, 2, 2, bytes([18, 62, 151]) * 4, False)
                page.insert_image(page.rect, pixmap=pixels, keep_proportion=False)
                output, result = repage(source.tobytes(), 'A4')
                self.assertEqual(result['layout_source'], 'source_page')
                self.assertTrue(result['has_split_guides'])
                rows, columns = positions[-1]
                with fitz.open('pdf', output) as doc:
                    self.assertEqual(len(doc), len(positions))
                    for page, (row, column) in zip(doc, positions, strict=True):
                        form, = (obj for obj in page.get_xobjects() if obj[2] == 0)
                        art = fitz.Rect(form[3]) * page.transformation_matrix
                        self.assertIn(f'P1  R{row}/{rows}  C{column}/{columns}  100%', page.get_text())
                        for word in page.get_text('words'):
                            self.assertFalse(art.intersects(fitz.Rect(word[:4])))
                        for drawing in page.get_drawings():
                            half = drawing['width'] / 2
                            for operator, start, end in drawing['items']:
                                self.assertEqual(operator, 'l')
                                bounds = fitz.Rect(start, end).normalize() + (-half, -half, half, half)
                                self.assertFalse(art.intersects(bounds))
                    ruler_lines = [coords[1:] for d in doc[0].get_drawings() if d['color'] == (1, 0, 0)
                                   for coords in d['items'] if coords[0] == 'l']
                    self.assertEqual(len(ruler_lines), 3)
                    self.assertAlmostEqual(abs(ruler_lines[0][1] - ruler_lines[0][0]) / PT, 50, places=3)

    def test_exact_printable_spans_and_real_excess(self):
        for count in (3, 6, 15):
            for extra in (0, .025):
                for rotated in (False, True):
                    size = ((277 * count + extra) * PT, 155 * PT)
                    source = letters([size[::-1] if rotated else size, (300, 400)])
                    with self.subTest(count=count, extra=extra, rotated=rotated):
                        output, result = repage(source, 'A4')
                        self.assertEqual(result['output_page_count'], count + 1 + bool(extra))
                        with fitz.open('pdf', output) as doc:
                            self.assertEqual(doc[-1].get_text().strip(), 'SOURCE-2')
                            if extra:
                                self.assertIn(f'{count + 1}/{count + 1}', doc[-2].get_text())

    def test_limits_count_final_sheets_and_never_truncate(self):
        data = letters([(595,842)]*81)
        with self.assertRaisesRegex(ValueError, '80 页'):
            repage(data, 'A4')
        output, result = repage(data)
        self.assertEqual(result['output_page_count'], 81)
        with fitz.open('pdf', output) as doc:
            self.assertEqual(doc[-1].get_text().strip(), 'SOURCE-81')
        with self.assertRaisesRegex(ValueError, '5080mm'):
            repage(letters([(14500, 500), (500, 500)]))

    def test_rotated_nonstandard_units_do_not_expose_hidden_sizes_during_analysis(self):
        from app.services.pdf_pagewise_layout import physical_page_coordinates
        with fitz.open() as doc:
            hidden = doc.add_ocg('other size', on=False)
            page = doc.new_page(width=250, height=400)
            page.draw_rect((30, 40, 50, 100), fill=(0, 0, 1), color=None)
            page.draw_rect((56, 65, 69, 110), fill=(1, 0, 0), color=None, oc=hidden)
            doc.xref_set_key(page.xref, 'UserUnit', '2')
            page.set_rotation(90)
            normalized = physical_page_coordinates(doc.tobytes())
        with fitz.open('pdf', normalized) as out:
            paths = out[0].get_drawings()
            self.assertEqual(len(paths), 1)
            self.assertEqual(paths[0]['fill'], (0, 0, 1))
            self.assertEqual(tuple(paths[0]['rect']), (600, 60, 720, 100))

    def test_blank_document_fails(self):
        with fitz.open() as doc:
            doc.new_page()
            doc.new_page()
            with self.assertRaises(ValueError):
                repage(doc.tobytes())
