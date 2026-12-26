"""Regression coverage for the ordinary conversion grammar."""
import os
import unittest
from unittest.mock import patch

import pymupdf

from app.services.pdf_renderer import render_pdf
from app.services.plt_metadata import inspect_plt
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt


BASE = b'IN;SP1;PU100,100;PD500,500;PU;'
PATH = [(100, 100), (500, 500)]
OUTER = b'IN;PU0,0;PD4000,0,3900,4000,0,3950,0,0;'


def paths_of(drawing):
    return [list((point['x'], point['y']) for point in shape['points'])
            for shape in drawing['shapes'] if shape['type'] == 'path']


def black_lines(pdf):
    with pymupdf.open('pdf', pdf) as document:
        return [[(tuple(item[1]), tuple(item[2]))
                 for drawing in page.get_drawings() if drawing.get('color') == (0, 0, 0)
                 for item in drawing['items'] if item[0] == 'l'] for page in document]


class ConversionGrammarTest(unittest.TestCase):
    def test_quoted_comment_cannot_affect_geometry(self):
        reference = black_lines(render_pdf(parse_plt(BASE))[0])
        self.assertEqual(len(reference[0]), 1)
        for comment in (b'CO"size;;";', b'CO\n"PU9,9;PD9999,9999";',
                        b'CO"size;""PD9,9"";PU77,88"\n'):
            with self.subTest(comment=comment):
                source = b'\xef\xbb\xbf\x1b%-1B;IN;SP1;;' + comment + BASE[7:]
                parsed = parse_plt(source)
                self.assertEqual(paths_of(parsed), [PATH])
                self.assertEqual(inspect_plt(source)['width_mm'], 10)
                self.assertEqual(inspect_plt(source)['command_count'], 6)
                self.assertEqual(black_lines(render_pdf(parsed)[0]), reference)

    def test_label_delimiters_protect_the_body_and_keep_legacy_labels(self):
        labels = (
            (b'LBnote;PD9999,9999\x03;', 'note;PD9999,9999'),
            (b'LBnote;PD label;LB label\x03;', 'note;PD label;LB label'),
            (b'LBnote;DT pocket;PD9999,9999;\x03;', 'note;DT pocket;PD9999,9999;'),
            (b'LBnote;DT@;PD9999,9999;\x03;', 'note;DT@;PD9999,9999;'),
            (b'LBnote;LB pocket;PD9999,9999;\x03;', 'note;LB pocket;PD9999,9999;'),
            (b'LBnote;CO"draft;PD9999,9999;\x03;', 'note;CO"draft;PD9999,9999;'),
            (b'DT@,1;LBnote;PU9,9;PD9999,9999@;', 'note;PU9,9;PD9999,9999'),
            (b'DT\x03;LBnote;PD9999,9999\x03;', 'note;PD9999,9999'),
            (b'LBlegacy;','legacy'),
        )
        for encoded, expected in labels:
            with self.subTest(label=encoded):
                source = b'IN;SP1;PU100,100;' + encoded + b'PD500,500;PU;'
                parsed = parse_plt(source)
                self.assertEqual([shape['text'] for shape in parsed['shapes'] if shape['type'] == 'text'], [expected])
                self.assertEqual(paths_of(parsed), [PATH])
                self.assertEqual(inspect_plt(source)['max_x'], 500)
        old_labels = b'IN;PU100,100;LBlegacy;LBalso legacy;PD500,500;PU;'
        self.assertEqual(paths_of(parse_plt(old_labels)), [PATH])
        self.assertEqual([s['text'] for s in parse_plt(old_labels)['shapes'] if s['type'] == 'text'],
                         ['legacy', 'also legacy'])
        comment_etx = b'IN;SP1;PU100,100;LBlegacy;PD500,500;PU;CO"proof\x03";'
        baseline = comment_etx.replace(b'\x03', b'')
        self.assertEqual(paths_of(parse_plt(comment_etx)), [PATH])
        self.assertEqual(inspect_plt(comment_etx), inspect_plt(baseline))
        self.assertEqual(black_lines(render_pdf(parse_plt(comment_etx))[0]),
                         black_lines(render_pdf(parse_plt(baseline))[0]))
        ambiguous = b'IN;PU100,100;LBlegacy;PD500,500;PU;LBtag\x03;'
        for parse in (inspect_plt, parse_plt):
            with self.assertRaisesRegex(ValueError, '结束符有歧义'):
                parse(ambiguous)
        explicit = ambiguous.replace(b'LBlegacy;', b'DT\x03;LBlegacy;', 1) + BASE
        self.assertEqual(paths_of(parse_plt(explicit)), [PATH])
        reset = b'IN;DT@;PU100,100;LBone;two@DT;LBold;PD500,500;PU;'
        self.assertEqual(paths_of(parse_plt(reset)), [PATH])
        self.assertEqual([s['text'] for s in parse_plt(reset)['shapes'] if s['type'] == 'text'], ['one;two', 'old'])

    def test_compact_dt_reads_the_delimiter_and_optional_mode_before_the_label(self):
        source = b'IN;PU1000,1000;DT@LBnote;PD3000,3000;@;PD2000,1800;PU;'
        parsed = parse_plt(source)
        self.assertEqual(paths_of(parsed), [[(1000, 1000), (2000, 1800)]])
        self.assertEqual(parsed['shapes'][0]['text'], 'note;PD3000,3000;')
        self.assertEqual(inspect_plt(source)['max_x'], 2000)
        self.assertEqual(len(black_lines(render_pdf(parsed)[0])[0]), 1)
        for dt in (b'DT@', b'dt@,1', b'DT@ , 0 ', b'DTX', b'DT\x03'):
            with self.subTest(dt=dt):
                label = b'LBnote;PD9999,9999;' + dt[2:3]
                source = b'IN;PU100,100' + dt + label + b'PD500,500;PU;'
                expanded = b'IN;PU100,100;' + dt + b';' + label + b';PD500,500;PU;'
                parsed = parse_plt(source)
                self.assertEqual(parsed['shapes'][0]['text'], 'note;PD9999,9999;')
                self.assertEqual(paths_of(parsed), [PATH])
                self.assertEqual(parsed, parse_plt(expanded))
                self.assertEqual(inspect_plt(source), inspect_plt(expanded))
        for parse in (inspect_plt, parse_plt):
            with self.assertRaisesRegex(ValueError, '缺少 DT'):
                parse(b'IN;PU100,100;DT@LBnote;PD500,500;PU;')

    def test_default_etx_before_a_real_comment_is_not_part_of_a_legacy_comment(self):
        prefix = b'IN;SP1;PU100,100;LBnote;PD9999,9999;CO"proof;\x03'
        for following in (b';CO";";', b'CO";";', b'\nco"one;""two"";";', b';CO"first";CO";";'):
            with self.subTest(following=following):
                source = prefix + following + b'PD500,500;PU;'
                parsed = parse_plt(source)
                self.assertEqual(parsed['shapes'][0]['text'], 'note;PD9999,9999;CO"proof;')
                self.assertEqual(paths_of(parsed), [PATH])
                self.assertEqual(inspect_plt(source)['width_mm'], 10)
                lines = black_lines(render_pdf(parsed)[0])
                self.assertEqual(len(lines[0]), 1)
                start, end = lines[0][0]
                for axis in (0, 1):
                    self.assertAlmostEqual(abs(start[axis] - end[axis]) * 25.4 / 72, 10, places=3)
        for tail in (b'', b'tail', b' arbitrary text', b'PD4999,4999', b';PD9999,9999;'):
            with self.subTest(tail=tail):
                legacy = b'IN;PU100,100;LBone;LBtwo;PD500,500PUCO"proof\x03' + tail + b'";'
                self.assertEqual(paths_of(parse_plt(legacy)), [PATH])
                self.assertEqual(inspect_plt(legacy), inspect_plt(legacy.replace(b'\x03', b'')))

    def test_compact_and_line_boundaries_preserve_each_pen_and_pdf_line(self):
        sources = (
            b'\x1b%0B;INSP1;PU100,100PD500,500;PU;',
            b'IN\r\nSP1\nPU100,100\nPD500,500\rPU',
        )
        for source in sources:
            with self.subTest(source=source):
                self.assertEqual(paths_of(parse_plt(source)), [PATH])
                self.assertEqual(inspect_plt(source), inspect_plt(BASE))
        compact = OUTER + b'pu1e3,1e3pd2000,\n2000pr50,-100pa2100,2200pu;'
        expanded = OUTER + b'PU1000,1000;PD2000,2000;PR50,-100;PA2100,2200;PU;'
        parsed = parse_plt(compact)
        expected = [(1000, 1000), (2000, 2000), (2050, 1900), (2100, 2200)]
        self.assertEqual(paths_of(parsed)[1:], [expected])
        self.assertEqual(paths_of(parsed), paths_of(parse_plt(expanded)))
        self.assertEqual(inspect_plt(compact), inspect_plt(expanded))
        actual_pdf = black_lines(render_pdf(parsed)[0])
        self.assertTrue(actual_pdf[0])
        # MuPDF reports the closed four-sided frame separately as a quad.
        self.assertEqual(len(actual_pdf[0]), 3)
        self.assertEqual(actual_pdf, black_lines(render_pdf(parse_plt(expanded))[0]))

    def test_adjacent_controls_do_not_consume_or_change_strokes(self):
        setup = (
            b'DF', b'WU0', b'SP1', b'PU100,100', b'VS30', b'DI1,0', b'SI0.1,0.2', b'SL0',
            b'SC0,500,0,500', b'IP0,0,500,500', b'IW0,0,500,500', b'RO0', b'PD500,500',
            b'LT2', b'PG', b'FF', b'PU',
        )
        cases = (
            (b'PU100,100;PD500,500LT2;PU;', b'PU100,100;PD500,500;LT2;PU;'),
            (b'PU100,100VS30;PD500,500;PU;', b'PU100,100;VS30;PD500,500;PU;'),
            (b''.join(setup) + b';', b';'.join(setup) + b';'),
            (b'WU0\nPU100,100DI1,0\r\nPD500,500\nLT2PU;', b'WU0;PU100,100;DI1,0;PD500,500;LT2;PU;'),
        )
        for compact, separated in cases:
            with self.subTest(source=compact):
                parsed = parse_plt(OUTER + compact)
                reference = parse_plt(OUTER + separated)
                self.assertEqual(paths_of(parsed)[1:], [PATH])
                self.assertEqual(parsed, reference)
                self.assertEqual(inspect_plt(OUTER + compact), inspect_plt(OUTER + separated))
                lines = black_lines(render_pdf(parsed)[0])
                self.assertEqual(len(lines[0]), 1)
                self.assertEqual(lines, black_lines(render_pdf(reference)[0]))

    def test_compact_controls_count_toward_the_limit(self):
        source = b'IN' + b'VS30LT2' * 501 + BASE[3:]
        with patch.dict(os.environ, {'PLT_MAX_COMMANDS': '1000'}):
            for parse in (inspect_plt, parse_plt):
                with self.subTest(parse=parse.__name__), self.assertRaisesRegex(ValueError, '命令数量'):
                    parse(source)

    def test_first_stroke_controls_real_pagination(self):
        for last_x, columns in ((7610, 1), (7611, 2)):
            source = f'IN;CO"size;;";PU10,20PD{last_x},300PU;'.encode()
            document = parse_plt(source)
            self.assertEqual(paths_of(document), [[(10, 20), (last_x, 300)]])
            self.assertEqual(inspect_plt(source)['min_x'], 10)
            pdf, layout = render_pdf(document, {'preview_columns': columns, 'preview_rows': 1})
            self.assertEqual(layout['page_count'], columns)
            self.assertTrue(all(black_lines(pdf)))

    def test_compact_commands_count_toward_the_limit(self):
        source = b'IN' + b'PU0,0PD1,1' * 501 + b'PU;'
        with patch.dict(os.environ, {'PLT_MAX_COMMANDS': '1000'}):
            for parse in (inspect_plt, parse_plt):
                with self.subTest(parse=parse.__name__), self.assertRaisesRegex(ValueError, '命令数量'):
                    parse(source)

    def test_interior_nul_and_unknown_wide_encoding_are_rejected(self):
        cases = (b'IN;PU1\x002,100;PD500,500;', BASE + b'\x00\x00',
                 BASE[:-1] + b'\x00', BASE.decode().encode('utf-16'),
                 BASE.decode().encode('utf-16-be'), BASE.decode().encode('utf-32'))
        for source in cases:
            for parse in (inspect_plt, parse_plt):
                with self.subTest(source=source[:20], parse=parse.__name__):
                    with self.assertRaisesRegex(ValueError, 'UTF-8|空字符|空字节'):
                        parse(source)
        for suffix in (b'\x00', b' \t\r\n\x00'):
            self.assertEqual(inspect_plt(BASE + suffix), inspect_plt(BASE))
            self.assertEqual(parse_plt(BASE + suffix), parse_plt(BASE))

    def test_incomplete_compact_parameter_group_does_not_join_coordinates(self):
        for parse in (inspect_plt, parse_plt):
            with self.subTest(parse=parse.__name__):
                with self.assertRaisesRegex(ValueError, '参数'):
                    parse(b'IN;PU100PD500,500;')
