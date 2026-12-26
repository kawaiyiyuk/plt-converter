"""Ordinary PLT conversion preserves the geometry inside printer wrappers."""
import io
import os
import unittest
from unittest.mock import patch

from app import create_app
from app.services.pdf_renderer import render_pdf
from app.services.plt_metadata import inspect_plt
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt
from test_plt_header import black_lines, strokes


ENTER = b'\x1b%0B'
LEAVE = b'\x1b%0A'
RESET = b'\x1bE'
UEL = b'\x1b%-12345X'
SETUP = b'\x1b&l1O\x1b*t300R'
PJL_OPEN = UEL + b'@PJL JOB NAME="pattern"\r\n@PJL ENTER LANGUAGE=HPGL2\r\n'
PJL_CLOSE = UEL + b'@PJL EOJ\r\n' + UEL
FIRST = b'PU4000,2000;PD4800,2800'
SECOND = b'PU100,100;PD200,200;PU;'
DRAWING = FIRST + b';' + SECOND


class PrinterWrapperTest(unittest.TestCase):
    def test_print_streams_match_unwrapped_preview_and_actual_pdf(self):
        cases = (
            (ENTER + DRAWING + LEAVE, DRAWING),
            (RESET + ENTER + DRAWING + LEAVE + RESET, DRAWING),
            (RESET + SETUP + ENTER + DRAWING + LEAVE, DRAWING),
            (SETUP + ENTER + DRAWING + LEAVE, DRAWING),
            (PJL_OPEN + ENTER + DRAWING + LEAVE + PJL_CLOSE, DRAWING),
            (PJL_OPEN + ENTER + b'\r\n' + DRAWING + LEAVE + PJL_CLOSE, DRAWING),
            (PJL_OPEN + ENTER + b'IN;' + DRAWING + LEAVE + PJL_CLOSE, b'IN;' + DRAWING),
            (PJL_OPEN + DRAWING + UEL, DRAWING),
            (PJL_OPEN + ENTER + b'IN;' + FIRST + LEAVE + PJL_CLOSE, b'IN;' + FIRST),
            (UEL + b'@PJL ENTER LANGUAGE=PCL\r\n' + RESET + SETUP + ENTER + DRAWING + LEAVE,
             DRAWING),
            (ENTER + b'IN;' + FIRST + b';PU;' + LEAVE + SETUP + ENTER + SECOND + LEAVE,
             b'IN;' + FIRST + b';PU;' + SECOND),
            (ENTER + b'IN;' + LEAVE + SETUP + ENTER + DRAWING + LEAVE, b'IN;' + DRAWING),
            (ENTER + FIRST + LEAVE + SETUP + ENTER + SECOND + LEAVE, DRAWING),
            (ENTER + b'PU100,100;PR;PD50,50' + LEAVE + SETUP + ENTER + b'PD20,20;PU;' + LEAVE,
             b'PU100,100;PR;PD50,50;PD20,20;PU;'),
            (RESET + b'\x1b&l1o0O' + ENTER + DRAWING + LEAVE + b'\x04', DRAWING),
        )
        for wrapped, raw in cases:
            with self.subTest(wrapped=wrapped):
                expected = parse_plt(raw)
                expected_segments = black_lines(render_pdf(expected)[0])
                expected_line_count = sum(len(points) - 1 for _, points in strokes(expected))
                self.assertEqual(sum(map(len, expected_segments)), expected_line_count)
                self.assertEqual(inspect_plt(wrapped), inspect_plt(raw))
                original = bytearray(wrapped)
                self.assertEqual(strokes(parse_plt(original)), strokes(expected))
                self.assertEqual(strokes(parse_plt(wrapped.decode())), strokes(expected))
                self.assertEqual(black_lines(render_pdf(parse_plt(wrapped))[0]), expected_segments)
                self.assertEqual(bytes(original), wrapped)

    def test_wrapper_like_content_remains_inside_labels_and_comments(self):
        marker = LEAVE + SETUP + UEL + b'@PJL ENTER LANGUAGE=PCL\r\n' + ENTER
        labels = (
            (b'LBnote;' + marker + b';PD9999,9999\x03;', 'note;' + marker.decode() + ';PD9999,9999'),
            (b'DTXLBnote;' + LEAVE + ENTER + b';PD9999,9999X;', 'note;' + (LEAVE + ENTER).decode() + ';PD9999,9999'),
            (b'LBnote' + LEAVE + b';', 'note' + LEAVE.decode()),
        )
        for label, expected_text in labels:
            with self.subTest(label=label):
                quoted = b'CO"fake;""quoted"";' + marker + b';PD9999,9999"'
                # The quoted CO and subsequent command are contiguous.
                source = PJL_OPEN + ENTER + quoted + label + DRAWING + LEAVE + PJL_CLOSE
                parsed = parse_plt(source)
                self.assertEqual(strokes(parsed), strokes(parse_plt(DRAWING)))
                self.assertEqual([shape['text'] for shape in parsed['shapes'] if shape['type'] == 'text'],
                                 [expected_text])

        raw = b'COunquoted' + LEAVE + b';' + DRAWING
        self.assertEqual(strokes(parse_plt(ENTER + raw + LEAVE)), strokes(parse_plt(DRAWING)))

    def test_hard_reset_reinitializes_plot_state_before_next_block(self):
        first = b'IN;IP100,100,900,900;SC0,100,0,100;SP3;DT@;PR;PU10,10;PD20,20;'
        second = b'LBpiece\x03;PU500,600;PD800,900;PU;'
        reference = first + b'IN;' + second
        for init in (b'', b'IN;'):
            source = RESET + ENTER + first + LEAVE + RESET + SETUP + ENTER + init + second + LEAVE
            self.assertEqual(parse_plt(source), parse_plt(reference))
            self.assertEqual(inspect_plt(source), inspect_plt(reference))

    def test_temp_upload_preflight_uses_the_same_geometry_and_guards(self):
        wrapped = PJL_OPEN + ENTER + b'IN;' + FIRST + LEAVE + PJL_CLOSE
        with patch('app.routes.enforce_rate_limit'), patch('app.routes.redis_connection'):
            client = create_app().test_client()
            for name in ('original.plt', 'upload.tmp'):
                response = client.post('/api/v1/plt/preview', data={
                    'file': (io.BytesIO(wrapped), name), 'original_filename': 'original.plt'})
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json['metadata'], inspect_plt(b'IN;' + FIRST))
            for invalid in (b'%PDF-1.7\n;' + DRAWING, ENTER + b'%PDF-1.7\n;' + DRAWING,
                            PJL_OPEN + b'%PDF-1.7\n;' + DRAWING):
                response = client.post('/api/v1/plt/preview', data={
                    'file': (io.BytesIO(invalid), 'upload.tmp'), 'original_filename': 'original.plt'})
                self.assertEqual(response.status_code, 415, response.json)

    def test_keeps_parser_guards_and_limits(self):
        for invalid in (RESET + DRAWING, RESET + ENTER + b'\xff\xfe' + DRAWING,
                        ENTER + DRAWING + LEAVE + b'\x1b*b3Wabc',
                        ENTER + DRAWING + LEAVE + SECOND,
                        RESET + b'\x1b*b3Wabc' + ENTER + DRAWING,
                        UEL + b'@PJL ENTER LANGUAGE=POSTSCRIPT\n' + ENTER + DRAWING,
                        ENTER + b'IN;' + LEAVE, ENTER + FIRST[:-1] + b',' + LEAVE,
                        ENTER + b'CO"broken ' + LEAVE, ENTER + b'DT@;LBbroken ' + LEAVE,
                        ENTER + DRAWING + LEAVE + b'\0'):
            with self.subTest(invalid=invalid):
                for parse in (inspect_plt, parse_plt):
                    with self.assertRaises(ValueError):
                        parse(invalid)
        with patch.dict(os.environ, {'PLT_MAX_COMMANDS': '1000'}):
            with self.assertRaisesRegex(ValueError, '命令'):
                parse_plt(PJL_OPEN + ENTER + b'IN;' * 1001 + DRAWING + LEAVE)
        gb = b'PU100,100;LB' + '后片'.encode('gb18030') + b'\x03;' + DRAWING
        wrapped = b'\xef\xbb\xbf' + RESET + SETUP + ENTER + gb + LEAVE
        self.assertEqual(parse_plt(wrapped), parse_plt(gb))
        with self.assertRaisesRegex(ValueError, '独立打印作业'):
            parse_plt(PJL_OPEN + ENTER + DRAWING + LEAVE + PJL_CLOSE + PJL_OPEN + DRAWING)
        with self.assertRaisesRegex(ValueError, '打印包装'):
            parse_plt(RESET + b'\x1b&l' + b'1o' * 100000 + b'1' * 100000 + ENTER + DRAWING)
