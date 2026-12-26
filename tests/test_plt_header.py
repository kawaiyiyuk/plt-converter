"""The converter must preserve each stroke, not just the overall dimensions."""
import io
import os
import unittest
from unittest.mock import patch

import pymupdf

from app import create_app
from app.services.pdf_renderer import render_pdf
from app.services.plt_metadata import inspect_plt
from app.services.plt_parser import parse_plt as parse_legacy_plt
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt


DRAWING = b'IN;SP1;PU4000,2000;PD4800,2800;PU100,100;PD200,200;PU;'
BOM = bytes.fromhex('efbbbf')
ESC = bytes([27])
ETX = bytes([3])
HEADERS = (BOM, b';', b';;;', b'\x0b\x0c ', ESC + b'%0B', ESC + b'%-1B;',
           b'\r\n;' + BOM + b' ;\t' + ESC + b'%+1b ;\n,', BOM + BOM + b';')


def strokes(drawing):
    return [(shape['pen'], [(p['x'], p['y']) for p in shape['points']])
            for shape in drawing['shapes'] if shape['type'] == 'path']


def black_lines(pdf):
    with pymupdf.open('pdf', pdf) as document:
        return [[(tuple(item[1]), tuple(item[2]))
                 for drawing in page.get_drawings() if drawing.get('color') == (0, 0, 0)
                 for item in drawing['items'] if item[0] == 'l'] for page in document]


class HeaderTest(unittest.TestCase):
    def test_each_stroke_and_pdf_match_with_or_without_initialization(self):
        expected = [(1, [(4000, 2000), (4800, 2800)]), (1, [(100, 100), (200, 200)])]
        reference = render_pdf(parse_plt(DRAWING))[0]
        self.assertEqual(len(black_lines(reference)[0]), 2)
        for prefix in HEADERS:
            for source in (DRAWING, DRAWING[7:]):
                with self.subTest(prefix=prefix, init=source.startswith(b'IN;')):
                    original = bytearray(prefix + source)
                    before = bytes(original)
                    self.assertEqual(inspect_plt(original), inspect_plt(source))
                    for value in (original, before, before.decode()):
                        parsed = parse_plt(value)
                        self.assertEqual(strokes(parsed), expected)
                        self.assertEqual(parsed['metrics']['point_count'], 4)
                        self.assertEqual(render_pdf(parsed)[0], reference)
                    self.assertEqual(bytes(original), before)

    def test_correct_first_point_does_not_add_a_phantom_page(self):
        for last_x in (7610, 7611):
            line = f'IN;SP1;PU10,20;PD{last_x},300;PU;'.encode()
            columns = 1 if last_x == 7610 else 2
            for prefix in HEADERS:
                with self.subTest(last_x=last_x, header=prefix):
                    parsed = parse_plt(prefix + line)
                    self.assertEqual(parsed['metrics']['min_x'], 10)
                    self.assertEqual(parsed['metrics']['min_y'], 20)
                    pdf, layout = render_pdf(parsed, dict(preview_columns=columns, preview_rows=1))
                    self.assertEqual(layout['page_count'], columns)
                    self.assertTrue(all(black_lines(pdf)))

    def test_separators_inside_file_do_not_consume_the_next_instruction(self):
        base = b'IN;SP2;PU5,6;PD10,12;PU20,30;PD35,45;PU;'
        separated = b'IN;;SP2;;;PU5,6;\x0b;PD10,12;;;PU20,30;\x0cPD35,45;;PU;'
        self.assertEqual(strokes(parse_plt(separated)), strokes(parse_plt(base)))
        self.assertEqual(inspect_plt(separated), inspect_plt(base))
        with patch.dict(os.environ, {'PLT_MAX_COMMANDS': '1000'}):
            with self.assertRaisesRegex(ValueError, '命令'):
                parse_plt(BOM + b';IN;' * 1001 + base)

    def test_utf8_and_legacy_labels_remain_intact_after_header_removal(self):
        for encoding, label in [('utf8', '前片\ufeff B'), ('gb18030', '后片')]:
            raw = ('IN;PU10,20;LB' + label).encode(encoding) + ETX + b';;PU20,50;PD70,80;PU;'
            value = BOM + raw + b'\x00'
            result = parse_plt(value)
            self.assertEqual(result['shapes'][0]['text'], label)
            self.assertEqual(strokes(result), [(1, [(20, 50), (70, 80)])])
            self.assertEqual(inspect_plt(value), inspect_plt(raw))
        label = 'X\x1b%0B Y'
        drawing = parse_plt(';;IN;PU2,3;LB' + label + '\x03;PU3,4;PD4,5;')
        self.assertEqual(drawing['shapes'][0]['text'], label)
        self.assertEqual(strokes(drawing), [(1, [(3, 4), (4, 5)])])

    def test_projection_and_no_content_guards(self):
        with self.assertRaises(ValueError):
            parse_legacy_plt(BOM + DRAWING, strict=True)
        for kwargs in ({'projection': True}, {'strict': True}):
            self.assertEqual(parse_legacy_plt(b';' + DRAWING, **kwargs), parse_legacy_plt(DRAWING, **kwargs))
        for empty in (BOM + b';;;', ESC + b'%-1B;IN;SP1;'):
            with self.assertRaises(ValueError):
                parse_plt(empty)
            with self.assertRaises(ValueError):
                inspect_plt(empty)

    def test_regular_and_transport_names_share_the_preview_geometry(self):
        with patch('app.routes.enforce_rate_limit'), patch('app.routes.redis_connection'):
            client = create_app().test_client()
            for name in ('original.plt', 'upload.tmp'):
                source = b';' + BOM + ESC + b'%0B' + DRAWING[7:]
                response = client.post('/api/v1/plt/preview', data={
                    'file': (io.BytesIO(source), name), 'original_filename': 'original.plt'})
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json['metadata'], inspect_plt(DRAWING[7:]))
                self.assertAlmostEqual(response.json['display_bounds_pt']['max_x_pt'], 4700 * 72 / 1016)
