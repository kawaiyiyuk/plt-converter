"""Opt-in recovery for relative LT without an input-points diagonal."""
import unittest
from unittest.mock import patch

from app.job_queue import load_job
from app.services.plt_metadata import inspect_plt
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt
from app.tasks import execute_job
import test_conversion_inputs as fixtures


SOURCE = b'IN;LT2,1;PU0,0;PD1000,0;LT;PU0,0;PD3000,4000;'


class DashEstimateTest(unittest.TestCase):
    def test_missing_reference_uses_the_whole_plot_and_only_when_requested(self):
        for parser in (parse_plt, inspect_plt):
            with self.assertRaisesRegex(ValueError, 'IP'):
                parser(SOURCE)
            result = parser(SOURCE, allow_dash_estimate=True)
            self.assertIs(result['dash_estimated'], True)
            explicit = parser(SOURCE.replace(b'IN;', b'IN;IP0,0,3000,4000;'))
            self.assertEqual({k: v for k, v in result.items() if k not in ('dash_estimated', 'command_count')},
                             {k: v for k, v in explicit.items() if k != 'command_count'})
        paths = parse_plt(SOURCE, allow_dash_estimate=True)['shapes']
        self.assertEqual(len(paths), 21)
        self.assertAlmostEqual(paths[0]['points'][-1]['x'], 25)

    def test_no_estimate_on_explicit_absolute_unused_and_label_only(self):
        for raw in (b'IN;LT2,5,1;PD300,400;', b'IN;IP0,0,300,400;LT2,1;PD100,200;',
                    b'IN;PD300,400;LT2,1;PU100,0;', b'IN;LBtext LT2,1;\x03;'):
            with self.subTest(raw=raw):
                for parser in (parse_plt, inspect_plt):
                    self.assertEqual(parser(raw, allow_dash_estimate=True), parser(raw))

    def test_new_estimate_is_distinct_from_scaling_and_explicit_ip(self):
        raw = SOURCE + b'IP0,0,6000,8000;LT2,1;PU0,0;PD100,0;'
        paths = parse_plt(raw, allow_dash_estimate=True)['shapes']
        self.assertAlmostEqual(paths[-1]['points'][-1]['x'], 50)
        for bad, message in ((b'IN;SC0,1,0,1;LT2,1;PD300,400;', 'SC'),
                             (b'IN;IP0,0,0,0;LT2,1;PD300,400;', 'IP'),
                             (b'IN;UL2,30,70;LT2,1;PD300,400;', 'UL'),
                             (b'IN;LT2,1;PD0,0;', 'IP|范围|尺寸'),
                             (b'IN;LT2,0.00001;PD300,400;', '过多')):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, message):
                parse_plt(bad, allow_dash_estimate=True)

    def test_same_grid_for_preview_worker_and_download_and_no_silent_legacy_fallback(self):
        t = fixtures.InputContractTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.enterContext(patch('app.routes.authenticated_user_key', return_value='user:8'))
        for route in ('plt/preview', 'plt/jobs'):
            self.assertEqual(t.post(route, SOURCE, name='sample.plt').status_code, 415)
        t.authorize.assert_not_called()
        settings = dict(name='sample.plt', allow_dash_estimate='true')
        preview = t.post('plt/preview', SOURCE, **settings)
        self.assertEqual(preview.status_code, 200, preview.json)
        self.assertTrue(preview.json['metadata']['dash_estimated'])
        job = t.post('plt/jobs', SOURCE, **settings)
        self.assertEqual(job.status_code, 200, job.json)
        key = job.json['job_id']
        self.assertTrue(load_job(key, t.redis)['options']['allow_dash_estimate'])
        execute_job(key)
        status = t.client.get('/api/v1/plt/jobs/' + key, headers={'X-Client-Key': 'phone'}).json
        self.assertEqual(status['status'], 'done')
        self.assertTrue(status['layout']['dash_estimated'])
        with t.client.get(status['pdf_path'], headers={'X-Client-Key': 'phone'}) as download:
            self.assertEqual(download.status_code, 200)
            self.assertTrue(download.data.startswith(b'%PDF-'))
        self.assertEqual(t.complete.call_count, 1)

    def test_dash_estimate_keeps_the_drawing_size_limit(self):
        t = fixtures.InputContractTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        rejected = t.post('plt/jobs', b'IN;LT2,2;PU0,0;PD420000,40000;', name='roll.plt',
                          allow_dash_estimate='true', enabled_pages='[0]')
        self.assertEqual(rejected.status_code, 422)
        self.assertIn('超过 10 米上限', rejected.json['error'])
        t.authorize.assert_not_called()
