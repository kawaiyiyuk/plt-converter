"""HP-GL/2 sectors and encoded polylines through preview and PDF conversion."""
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fakeredis
import pymupdf

from app import create_app
from app.job_queue import load_job
from app.services.pdf_renderer import render_pdf
from app.services.plt_metadata import inspect_plt
from app.services.plt_parser import parse_plt as parse_legacy_plt
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt
from app.tasks import execute_job


BASE = b'IN;SP1;PU0,0;PD400,0;PU;'
SECTOR = b'PU6000,5000;EW2000,0,90;PU;'
SECTOR_CONTROL = b'PU6000,5000;PD8000,5000;AA6000,5000,90;PD6000,5000;PU;'
SQUARE_CONTROL = b'PU4000,0;PD4000,4000,8000,4000,8000,0,4000,0;PU;'


def pack(values, bits=8, parity=False):
    base, terminal = (64, 191) if bits == 8 else (32, 95)
    output = bytearray()
    for number in values:
        value = 2 * abs(number) + int(number < 0)
        while value >= base:
            value, digit = divmod(value, base)
            output.append(63 + digit)
        output.append(terminal + value)
    if parity:
        return bytes(byte | 128 for byte in output)
    return bytes(output)


def paths(source):
    return [shape['points'] for shape in parse_plt(source)['shapes'] if shape['type'] == 'path']


def black_paths(pdf):
    with pymupdf.open(stream=pdf, filetype='pdf') as document:
        return [[drawing['items'] for drawing in page.get_drawings() if drawing['color'] == (0, 0, 0)]
                for page in document]


class LocalLock:
    def acquire(self, blocking=True):
        return True

    def release(self):
        pass


class PltWedgesAndEncodedPolylineTest(unittest.TestCase):
    def test_wedges_equal_outline_control_through_pagination(self):
        reference = BASE + SECTOR_CONTROL
        info = inspect_plt(reference)
        self.assertEqual((info['width_mm'], info['height_mm'], info['path_count']), (200, 175, 2))
        opts = {'margin_mm': 10, 'show_page_number': False}
        pdf_control, layout = render_pdf(parse_plt(reference), opts)
        self.assertEqual((layout['columns'], layout['rows']), (2, 1))
        expected = black_paths(pdf_control)
        self.assertTrue(all(ink for ink in expected))
        for command in (b'EW', b'WG'):
            source = BASE + SECTOR.replace(b'EW', command)
            actual_info = inspect_plt(source)
            matched_fields = ("width_mm", "height_mm", "path_count", "point_count")
            self.assertEqual([actual_info[key] for key in matched_fields], [info[key] for key in matched_fields])
            actual, _ = render_pdf(parse_plt(source), opts)
            self.assertEqual(black_paths(actual), expected)

    def test_wedge_keeps_cursor_and_builds_polygon_buffer(self):
        source = b'IN;PU1000,2000;PD;EW-400,90,-90,30;PR100,50;EP;PU;'
        wedge, following, replay = paths(source)
        self.assertEqual(wedge[:2], [{'x': 1000, 'y': 2000}, {'x': 1000, 'y': 1600}])
        self.assertEqual(wedge[-2:], [{'x': 600, 'y': 2000}, {'x': 1000, 'y': 2000}])
        self.assertEqual(following, [{'x': 1000, 'y': 2000}, {'x': 1100, 'y': 2050}])
        self.assertEqual(wedge, replay)
        self.assertEqual(len(paths(b'PU1000,2000;EW-400,90,-90;PR100,0;')), 1)

    def test_full_wedge_has_no_extra_radius(self):
        for command in (b'EW', b'WG'):
            drawing = b'PU600,700;' + command + b'-400,0,-720;'
            points, = paths(drawing)
            self.assertEqual(points[0], points[-1])
            self.assertEqual(points[0], {'x': 200, 'y': 700})
            for point in points:
                self.assertAlmostEqual((point['x'] - 600) ** 2 + (point['y'] - 700) ** 2, 400 ** 2)

    def test_7_and_8_bit_polyline_equal_explicit_geometry(self):
        reference = BASE + SQUARE_CONTROL
        for bits in (7, 8):
            for parity in ([False, True] if bits == 7 else [False]):
                flag = (b'\xb7' if parity else b'7') if bits == 7 else b''
                source = BASE + b'PE' + flag + b'<' + pack(
                    [3600, 0, 0, 4000, 4000, 0, 0, -4000, -4000, 0], bits, parity
                ) + b';PU;'
                self.assertEqual(paths(source), paths(reference))
                self.assertEqual(inspect_plt(source)['path_count'], 2)

    def test_binary_payload_keeps_label_bytes_mode_and_ink(self):
        label = '前片;PEQ矩形'.encode('gb18030')
        prefix = b'IN;IP1000,2000,5000,4000;SC0,100,0,100;PU10,20;'
        # x/y go through SC and the PE mode never leaks into the following PA/PR.
        moves = b"PE:" + pack([2]) + b">" + pack([2])
        moves += b'\xbc\xbd' + pack([120, 160]) + b'\x00\x03\x1b' + pack([40, -40]) + b';'
        regular = b'SP2;PU30,40;PR;PD10,-10;PA;'
        suffix = b'PA70,80;PU;LB' + label + b'\x03;CO"not a command: PE7<";'
        encoded = prefix + moves + suffix
        self.assertEqual(paths(encoded), paths(prefix + regular + suffix))
        drawing = parse_plt(encoded)
        self.assertEqual(drawing['shapes'][0]['pen'], 2)
        self.assertEqual(drawing['shapes'][-1]['text'], '前片;PEQ矩形')
        self.assertEqual(parse_plt(prefix + b'LB' + label + b'\x03;' + moves + b'PA70,80;')['shapes'][0]['text'],
                         '前片;PEQ矩形')

    def test_gb18030_dt_ignores_ascii_bytes_inside_multibyte_characters(self):
        for encoding, character, delimiter in (('gb18030', '釦', '@'), ('gb18030', '😀', '9'),
                                                 ('utf-8', '釦', '@')):
            label = f'{character}PD4000,4000;'
            drawing = BASE + (f'DT{delimiter};LB{label}{delimiter};PU800,800;PD900,900;').encode(encoding)
            expected = paths(drawing)
            self.assertEqual(len(expected), 2)
            for suffix in (b'CO"open";', b'CO"PE7aa\x03;";', b'PE7aa;', b'PE' + pack([1, 1]) + b';'):
                with self.subTest(encoding=encoding, delimiter=delimiter, suffix=suffix):
                    parsed = parse_plt(drawing + suffix)
                    ink = [shape['points'] for shape in parsed['shapes'] if shape['type'] == 'path']
                    self.assertEqual(len(ink), 2)
                    self.assertEqual(ink[0], expected[0])
                    self.assertEqual(ink[1][:2], expected[1])
                    self.assertEqual([shape['text'] for shape in parsed['shapes'] if shape['type'] == 'text'],
                                     [label])

    def test_complete_non_pe_bytes_determine_the_encoding_of_every_label(self):
        text = 'LB前片\x03;DTA;LB針夾PD4000,4000;后片A;PU800,800;PD900,900;'
        source = BASE + text.encode('gb18030')
        self.assertTrue('針夾'.encode('gb18030')[:-1].decode('utf-8'))
        for tail in (b'', b'CO"open";', b'CO"PE7aa;";', b'PE7aa;', b'PE' + pack([1, 1]) + b';'):
            with self.subTest(tail=tail):
                drawing = parse_plt(source + tail)
                self.assertEqual([shape['text'] for shape in drawing['shapes'] if shape['type'] == 'text'],
                                 ['前片', '針夾PD4000,4000;后片'])
                self.assertEqual(len(paths(source + tail)), 2)
                self.assertLess(inspect_plt(source + tail)['width_mm'], 23)

    def test_encoding_ambiguity_refuses_changed_label_boundary(self):
        gb = BASE + 'DTA;LB針夾PD4000,4000;PA;PU800,800;PD900,900;'.encode('gb18030')
        utf = BASE + 'DTA;LB中A;PU800,800;PD900,900;PA;PU100,100;PD300,300;'.encode('utf-8')
        for body in (gb, utf):
            for encoding in ('utf-8', 'gb18030'):
                body.decode(encoding, errors='strict')
            for tail in (b'', b'CO"open";', b'PE7aa;', b'PE' + pack([1, 1]) + b';'):
                with self.subTest(body=body, tail=tail):
                    with self.assertRaisesRegex(ValueError, '标注编码有歧义.*带 BOM'):
                        inspect_plt(body + tail)
        for tail in (b'', b'CO"open";', b'PE7aa;', b'PE' + pack([1, 1]) + b';'):
            drawing = parse_plt(b'\xef\xbb\xbf' + utf + tail)
            self.assertEqual([shape['text'] for shape in drawing['shapes'] if shape['type'] == 'text'], ['中'])
            self.assertEqual(len([shape for shape in drawing['shapes'] if shape['type'] == 'path']), 3)

    def test_legacy_label_with_etx_in_encoded_data_rejects_ambiguity(self):
        legacy = BASE + b'LBsize;PU100,100;PD4000,4000;PU;PE7aa'
        self.assertEqual(len(paths(legacy + b';PU;')), 3)
        for parse in (parse_plt, inspect_plt):
            with self.assertRaisesRegex(ValueError, '标注结束符与 PE 编码数据有歧义'):
                parse(legacy + b'\x03;PU;')
        explicit = legacy.replace(b'LBsize;', b'DT@;LBsize@;')
        self.assertEqual(paths(explicit + b'\x03;PU;'), paths(legacy + b';PU;'))
        label = b'size;PU100,100;PD4000,4000;PU;PE7aa'
        standard = BASE + b'DT\x03;LB' + label + b'\x03;PU;'
        self.assertEqual(paths(standard), paths(BASE))
        self.assertEqual(parse_plt(standard)['shapes'][-1]['text'], label.decode())
        invalid_payload = BASE + b'LBsize;PU100,100;PD4000,4000;PU;PEQ\x03;PU;'
        self.assertEqual(paths(invalid_payload), paths(BASE))

    def test_compact_pe_ignores_apparent_opcode_and_stays_in_polygon_mode(self):
        payload = pack([-1128, 0], 7)  # the signed X has literal PE as its low digits
        self.assertTrue(payload.startswith(b'PE'))
        self.assertEqual(paths(b'PU2000,2000PE7' + payload + b';'), paths(b'PU2000,2000;PR;PD-1128,0;'))
        polyline = b'PU50,100;PM0;PE7:' + pack([2], 7) + pack([100, 0, 0, 100], 7) + b';PM2;EP;'
        control = b'PU50,100;PM0;PD150,100,150,200;PM2;EP;'
        self.assertEqual(paths(polyline), paths(control))
        self.assertEqual(parse_plt(polyline)['shapes'][0]['pen'], 1)
        self.assertEqual(paths(b'PR;PU100,100;PE7<=' + pack([150,150], 7) + b';PR100,50;PD100,50;'),
                         [[{'x': 250, 'y': 200}, {'x': 350, 'y': 250}]])

    def test_shapes_and_malformed_payload_remain_bounded(self):
        for source in (b'PE7>', b'PE7>; ', b'PE7_' + b';', b'PE7????_' + b';',
                       b'PE7=; ', b'PE!' + pack([0, 0]) + b';',
                       b'PE>' + pack([27]) + b';', b'PE:' + pack([-1]) + b';'):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, '命令 PE'):
                parse_plt(BASE + source)
        with self.assertRaisesRegex(ValueError, '异常空字节'):
            parse_plt(BASE + b'PE;CO"a\x00b";')
        with patch.dict(os.environ, {'PLT_MAX_POINTS': '1000'}):
            with self.assertRaisesRegex(ValueError, '坐标点过多'):
                parse_plt(BASE + b'PE7' + pack([1, 0] * 1001, 7) + b';')
        projected = parse_legacy_plt(BASE + b'EW100,0,90;WG200,0,90;', projection=True)
        self.assertEqual(projected['shapes'], parse_legacy_plt(BASE, projection=True)['shapes'])
        self.assertIn('EW、WG', projected['warnings'][0])

    def test_binary_probe_enforces_the_command_budget(self):
        binary = BASE + b'PE' + pack([1, 1]) + b';'
        with patch.dict(os.environ, {'PLT_MAX_COMMANDS': '1000'}):
            self.assertEqual(inspect_plt(binary + b'PE;' * 994)['command_count'], 1000)
            with self.assertRaisesRegex(ValueError, 'PLT 命令数量过多，最多支持 1000 条'):
                inspect_plt(binary + b'PE;' * 995)

    def test_temporary_upload_and_worker_keep_binary_pe_geometry(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = fakeredis.FakeRedis()
            cache.lock = lambda *args, **kwargs: LocalLock()
            for module in ('app.routes', 'app.tasks', 'app.job_queue'):
                self.enterContext(patch(module + '.redis_connection', return_value=cache))
            self.enterContext(patch.dict(os.environ, {'PLT_TEMP_FOLDER': folder}))
            self.enterContext(patch('app.routes.authorize_job', return_value={
                'user_id': 8, 'request_id': 'test-binary-pe', 'access_method': 'free',
            }))
            self.enterContext(patch('app.routes.commit_conversion'))
            self.enterContext(patch('app.tasks.commit_conversion'))
            client = create_app().test_client()
            source = BASE + b'PE<' + pack([3600, 0, 0, 4000, 4000, 0, 0, -4000, -4000, 0]) + b';PU;'

            def post(path, **options):
                return client.post('/api/v1/plt/' + path, data={
                    'file': (io.BytesIO(source), 'wx.tmp'),
                    'original_filename': '方形.plt',
                    **options,
                }, headers={'X-Client-Key': 'synthetic-pe'})

            preview = post('preview')
            self.assertEqual(preview.status_code, 200, preview.json)
            self.assertEqual(preview.json['metadata']['path_count'], 2)
            job = post('jobs', preview_columns='2', preview_rows='1', enabled_pages='[0,1]',
                       show_page_number='false', margin_mm='10')
            self.assertEqual(job.status_code, 200, job.json)
            job_id = job.json['job_id']
            self.assertEqual(Path(load_job(job_id, connection=cache)['input_path']).read_bytes(), source)
            result = execute_job(job_id)
            self.assertEqual(load_job(job_id, connection=cache)['status'], 'done')
            actual = black_paths(Path(result['result_path']).read_bytes())
            control, _ = render_pdf(parse_plt(BASE + SQUARE_CONTROL), {
                'preview_columns': 2, 'preview_rows': 1, 'enabled_pages': [0, 1],
                'show_page_number': False, 'margin_mm': 10,
            })
            self.assertEqual(actual, black_paths(control))
