import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fakeredis
import pymupdf

from app import create_app
from app.job_queue import JOB_OUTPUT_VERSIONS, submit_job, update_job
from app.tasks import _execute
from app.services.pdf_metadata import encode_pdf_layout_metadata
from app.services.pdf_to_plt import convert_pdf_to_plt, read_pdf_layout_metadata
from app.services.pdf_to_pdf import convert_pdf_to_pdf
from app.services.pdf_layout_optimizer import optimize_pdf_layout
from app.services.plt_parser import parse_plt


def sample_pdf(with_metadata=True, complete=True):
    document = pymupdf.open()
    page = document.new_page(width=300, height=300)
    page.draw_line((40, 60), (240, 60), color=(1, 0, 0))
    page.draw_line((40, 150), (240, 150), color=(0, 0, 0))
    if with_metadata:
        metadata = {
            'version': 1, 'rows': 1, 'columns': 1, 'order': 'row',
            'page_slots': [0],
            'crop_margins_mm': {'top': 0, 'right': 0, 'bottom': 0, 'left': 0},
            'drawing_width_mm': 105.8333, 'drawing_height_mm': 105.8333,
            'complete_layout': complete,
        }
        document.set_metadata({'subject': encode_pdf_layout_metadata(metadata)})
    source = document.tobytes()
    document.close()
    return source


class PdfMetadataChoiceTest(unittest.TestCase):
    def test_old_incomplete_preview_get_recovers_choice_and_new_post_recomputes(self):
        source = sample_pdf(complete=False)
        redis = fakeredis.FakeRedis()
        class MemoryLock:
            def acquire(self, blocking=True):
                return True

            def release(self):
                pass

        redis.lock = lambda *args, **kwargs: MemoryLock()
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {'PLT_TEMP_FOLDER': directory,
                                        'PLT_RATE_LIMIT_PER_MINUTE': '100',
                                        'PLT_UPLOAD_RATE_LIMIT_PER_MINUTE': '100',
                                        'PLT_UPLOAD_IP_RATE_LIMIT_PER_MINUTE': '100'}), \
                patch('app.job_queue.redis_connection', return_value=redis), \
                patch('app.routes.request_user_key', return_value='user:42'), \
                patch('app.routes.enforce_upload_limits'), \
                patch.dict(JOB_OUTPUT_VERSIONS, {'pdf_preview': '2-editor-preview'}):
            old = submit_job('pdf_preview', source, 'sample.pdf', {}, 'user:42', redis)
            old_result = _execute(old, redis)
            old_result.pop('requires_metadata_choice')
            old_result.pop('embedded_layout', None)
            update_job(old['job_id'], redis, status='done', result=old_result)
            client = create_app().test_client()
            polled = client.get(f"/api/v1/pdf/preview/jobs/{old['job_id']}")
            self.assertEqual(polled.status_code, 200, polled.get_json())
            self.assertTrue(polled.get_json()['requires_metadata_choice'])
            self.assertNotIn('embedded_layout', polled.get_json())
            same_version = client.post('/api/v1/pdf/preview', data={
                'file': (io.BytesIO(source), 'sample.pdf'),
            })
            self.assertEqual(same_version.get_json()['job_id'], old['job_id'])
            self.assertTrue(same_version.get_json()['deduplicated'])

            with patch.dict(JOB_OUTPUT_VERSIONS, {'pdf_preview': '3-metadata-choice'}):
                fresh = client.post('/api/v1/pdf/preview', data={
                    'file': (io.BytesIO(source), 'sample.pdf'),
                })
            self.assertEqual(fresh.status_code, 200, fresh.get_json())
            self.assertNotEqual(fresh.get_json()['job_id'], old['job_id'])
            self.assertFalse(fresh.get_json()['deduplicated'])
            Path(old['input_path']).unlink()
            expired = client.get(f"/api/v1/pdf/preview/jobs/{old['job_id']}")
            self.assertEqual(expired.status_code, 404)

    def test_current_keeps_red_line_and_original_filters_it(self):
        source = sample_pdf()
        with self.assertRaisesRegex(ValueError, '先选择'):
            convert_pdf_to_plt(source, {'rows': 1, 'columns': 1})
        original, _ = convert_pdf_to_plt(source, {'metadata_mode': 'original'})
        current, _ = convert_pdf_to_plt(source, {'metadata_mode': 'current'})
        self.assertEqual(len(parse_plt(original)['shapes']), 1)
        self.assertEqual(len(parse_plt(current)['shapes']), 2)

    def test_incomplete_valid_metadata_still_requires_choice(self):
        source = sample_pdf(complete=False)
        self.assertIsNotNone(read_pdf_layout_metadata(source))
        with self.assertRaisesRegex(ValueError, '先选择'):
            convert_pdf_to_plt(source)
        self.assertEqual(len(parse_plt(convert_pdf_to_plt(source, {'metadata_mode': 'current'})[0])['shapes']), 2)

    def test_plain_pdf_uses_existing_path_and_invalid_mode_is_rejected(self):
        source = sample_pdf(with_metadata=False)
        self.assertEqual(len(parse_plt(convert_pdf_to_plt(source)[0])['shapes']), 2)
        with self.assertRaisesRegex(ValueError, 'original 或 current'):
            convert_pdf_to_plt(source, {'metadata_mode': 'guess'})

    def test_optimizer_and_paper_conversion_respect_mode(self):
        source = sample_pdf()
        with self.assertRaisesRegex(ValueError, '先选择'):
            optimize_pdf_layout(source)
        self.assertEqual(optimize_pdf_layout(source, metadata_mode='original')['source'], 'embedded_metadata')
        self.assertNotEqual(optimize_pdf_layout(source, metadata_mode='current').get('source'), 'embedded_metadata')
        with self.assertRaisesRegex(ValueError, '先选择'):
            convert_pdf_to_pdf(source, {'paper_size': 'A4'})
        original, original_result = convert_pdf_to_pdf(source, {'paper_size': 'A4', 'metadata_mode': 'original'})
        current, current_result = convert_pdf_to_pdf(source, {'paper_size': 'A4', 'metadata_mode': 'current'})
        self.assertTrue(original.startswith(b'%PDF'))
        self.assertTrue(current.startswith(b'%PDF'))
        self.assertEqual(original_result['layout_source'], 'embedded_metadata')
        self.assertEqual(current_result['layout_source'], 'single_page')
        with pymupdf.open(stream=original, filetype='pdf') as original_document, \
                pymupdf.open(stream=current, filetype='pdf') as current_document:
            # Print guides are an underlay. Check the source ink independently
            # of the order in which the page border and calibration box appear.
            def black_lines(page):
                return [(a, b) for drawing in page.get_drawings() if drawing['color'] == (0, 0, 0)
                        for kind, a, b in drawing['items'] if kind == 'l' and a != b]

            original_lines = black_lines(original_document[0])
            current_lines = black_lines(current_document[0])
            self.assertEqual(len(original_lines), 1)
            self.assertEqual(len(current_lines), 2)
            for a, b in original_lines + current_lines:
                self.assertAlmostEqual(abs(a - b), 200, delta=.1)
            self.assertAlmostEqual(abs(current_lines[0][0].y - current_lines[1][0].y), 90, delta=.1)

    def test_routes_reject_missing_choice_before_billing(self):
        source = sample_pdf()
        app = create_app()
        with patch('app.routes.enforce_upload_limits'), patch('app.routes.authorize_job') as authorize:
            pdf_to_plt = app.test_client().post(
                '/api/v1/pdf/jobs',
                data={'file': (io.BytesIO(source), 'sample.pdf')},
            )
            pdf_to_pdf = app.test_client().post(
                '/api/v1/pdf/repage/jobs',
                data={'file': (io.BytesIO(source), 'sample.pdf'), 'paper_size': 'A4'},
            )
        self.assertEqual(pdf_to_plt.status_code, 422)
        self.assertEqual(pdf_to_pdf.status_code, 422)
        authorize.assert_not_called()

    def test_paper_inspection_reports_valid_metadata_choice(self):
        app = create_app()
        with patch('app.routes.enforce_upload_limits'), \
                patch('app.routes.store_source_upload', return_value={'job_id': 'source-id'}):
            client = app.test_client()
            with_metadata = client.post(
                '/api/v1/pdf/repage/inspect',
                data={'file': (io.BytesIO(sample_pdf(complete=False)), 'sample.pdf')},
            )
            plain = client.post(
                '/api/v1/pdf/repage/inspect',
                data={'file': (io.BytesIO(sample_pdf(with_metadata=False)), 'plain.pdf')},
            )
        self.assertEqual(with_metadata.status_code, 200)
        self.assertTrue(with_metadata.get_json()['requires_metadata_choice'])
        self.assertEqual(plain.status_code, 200)
        self.assertFalse(plain.get_json()['requires_metadata_choice'])


if __name__ == '__main__':
    unittest.main()
