"""Keep the cutting ink above print furniture in whole-sheet output."""
import unittest

import pymupdf

from app.services.pdf_renderer import render_pdf
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt


class GuideUnderlayTests(unittest.TestCase):
    # The third stroke coincides with the lower edge of the 50 mm ruler.
    source = b'IN;SP1;PU0,8000;PD400,8000;PU8000,0;PD8000,400;PU6100,6146;PD7300,6146;PU;'

    def test_cuts_follow_guide_and_ruler_even_with_exclusions(self):
        for numbered in (False, True):
            for disabled in ([], [1]):
                with self.subTest(numbered=numbered, disabled=disabled):
                    pdf, _ = render_pdf(parse_plt(self.source), dict(
                        paper_size='A4', margin_mm=10, line_width_mm=.265,
                        single_page_output=True, show_page_number=numbered,
                        disabled_pages=disabled,
                    ))
                    with pymupdf.open('pdf', pdf) as doc:
                        page = doc[0]
                        commands = page.read_contents()
                        ink = commands.index(b'0 0 0 RG')
                        for mark in (b'1 0 0 RG', b'0 0.55 0.55 RG'):
                            self.assertLess(commands.index(mark), ink)
                        self.assertEqual('1-1' in page.get_text(), numbered)
                        # Confirm that the ruler and real original path both survived.
                        x, y = 177.5 * 72 / 25.4, 56.35 * 72 / 25.4
                        strokes = page.get_drawings()
                        ruler = next(p for p in strokes if p['color'] == (1, 0, 0))
                        self.assertAlmostEqual(ruler['rect'].y1, y, delta=.01)
                        self.assertLess(ruler['rect'].x0, x)
                        self.assertGreater(ruler['rect'].x1, x)
                        black = next(p for p in strokes if p['color'] == (0, 0, 0))
                        self.assertGreater(black['seqno'], ruler['seqno'])
                        self.assertTrue(any(op == 'l' and a.x < x < b.x
                                            and abs(a.y - y) < .01 and abs(b.y - y) < .01
                                            for op, a, b in black['items']))
