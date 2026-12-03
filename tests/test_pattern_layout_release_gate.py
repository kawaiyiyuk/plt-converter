import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'scripts').mkdir()
        (self.root / 'app').mkdir()
        self.script = self.root / 'scripts/pattern-layout-release-gate.py'
        self.fixtures = [
            {'id': f'S{i:02}', 'sha256': hashlib.sha256(f'fixture-{i}'.encode()).hexdigest()}
            for i in range(1, 32)
        ]
        pairs = sorted([row['id'], row['sha256']] for row in self.fixtures)
        test_cohort = hashlib.sha256(json.dumps(pairs, separators=(',', ':')).encode()).hexdigest()
        default_source = Path(__file__).resolve().parents[1] / 'scripts/pattern-layout-release-gate.py'
        source_path = Path(os.environ.get('GATE_TEST_SOURCE', default_source))
        source = source_path.read_text().replace(
            '062380a7e438af664beb9b990eae9c286911b02be8eed5bf3842cde1304b7553', test_cohort
        )
        self.script.write_text(source)
        for name, text in [('Dockerfile.pattern-layout', 'FROM example'),
                           ('requirements.txt', 'shapely\n'),
                           ('compose.pattern-layout.yaml', 'services: {}\n'),
                           ('.dockerignore', '*.pyc\n'),
                           ('scripts/pattern_layout_entrypoint.sh', 'exec gunicorn\n'),
                           ('app/start.py', 'start\n')]:
            (self.root / name).write_text(text)
        spec = importlib.util.spec_from_file_location('release_gate', self.script)
        self.gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.gate)
        self.fingerprint = self.gate.fingerprint(self.root)
        self.report = dict(schema_version=2, status='passed', fixtures=self.fixtures,
                           ordinary_pieces=303, ordinary_matches=303, fold_cases=430, fold_matches=398,
                           expected_rejections=32, approved_whole_edges=3, forbidden_subedges=8,
                           geometric_subedges=24,
                           retained_review=0, unexpected=0, engine_fingerprint=self.fingerprint)

    def test_fixed_sample_release_record_detects_changed_source(self):
        receipt = self.gate.seal(self.root, self.report, self.fingerprint)
        self.gate.check(self.root, receipt)
        self.assertNotIn('fixtures', receipt)
        (self.root / 'app/start.py').write_text('changed\n')
        with self.assertRaises(ValueError):
            self.gate.check(self.root, receipt)

    def test_report_guards_sample_and_complete_counts(self):
        for field, replacement in [('status', 'failed'), ('ordinary_matches', 302),
                                   ('fold_matches', 397), ('unexpected', 1),
                                   ('expected_rejections', 31), ('approved_whole_edges', 2),
                                   ('forbidden_subedges', 7), ('geometric_subedges', 23), ('retained_review', 1),
                                   ('engine_fingerprint', '0' * 64),
                                   ('fixtures', self.fixtures[:-1]),
                                   ('fixtures', self.fixtures[:-1] + [self.fixtures[0]])]:
            with self.subTest(field=field, replacement=replacement):
                report = {**self.report, field: replacement}
                with self.assertRaises(ValueError):
                    self.gate.seal(self.root, report, self.fingerprint)

    def test_report_and_receipt_reject_unreviewed_or_legacy_results(self):
        for changes in [
            {'schema_version': 1},
            {'fold_matches': 397, 'retained_review': 1},
            {'approved_whole_edges': 2},
            {'forbidden_subedges': 7},
            {'geometric_subedges': 23},
            {'expected_rejections': 31},
        ]:
            with self.subTest(report=changes), self.assertRaises(ValueError):
                self.gate.seal(self.root, {**self.report, **changes}, self.fingerprint)
        receipt = self.gate.seal(self.root, self.report, self.fingerprint)
        for changes in [
            {'schema': 1},
            {'fold_matches': 397, 'retained_review': 1},
            {'approved_whole_edges': 2},
            {'forbidden_subedges': 7},
            {'geometric_subedges': 23},
            {'expected_rejections': 31},
        ]:
            with self.subTest(receipt=changes), self.assertRaises(ValueError):
                self.gate.check(self.root, {**receipt, **changes})

    def test_docker_context_includes_untracked_app_and_ignores_pycache(self):
        (self.root / 'app/__pycache__').mkdir()
        (self.root / 'app/__pycache__/anything.pyc').write_bytes(b'cache')
        self.assertEqual(self.gate.fingerprint(self.root), self.fingerprint)
        (self.root / 'app/new.py').write_text('new code')
        self.assertNotEqual(self.gate.fingerprint(self.root), self.fingerprint)

    def test_missing_or_stale_receipt_never_invokes_compose(self):
        marker = self.root / 'ran'
        bindir = self.root / 'bin'
        bindir.mkdir()
        docker = bindir / 'docker'
        docker.write_text('''#!/bin/sh
case "$*" in
  *"config --format json") echo "$TEST_GATE_CONFIG" ;;
  *) echo "$*" > "$TEST_GATE_MARKER" ;;
esac
''')
        docker.chmod(0o755)
        override = self.root / 'override.yml'
        override.write_text('services: {}\n')
        receipt = self.root / 'receipt.json'
        receipt.write_text(json.dumps(self.gate.seal(self.root, self.report, self.fingerprint)))
        env = {**os.environ, 'PATH': str(bindir) + os.pathsep + os.environ['PATH'], 'TEST_GATE_MARKER': str(marker),
               'TEST_GATE_CONFIG': json.dumps({'services': {'pattern-layout': {'build': {
                   'context': str(self.root.resolve()), 'dockerfile': 'Dockerfile.pattern-layout'}}}})}
        caller = self.root / 'caller'
        caller.mkdir()
        command = [sys.executable, str(self.script), 'deploy', '--receipt', '../receipt.json',
                   '--override', str(override)]
        (self.root / 'app/start.py').write_text('stale\n')
        result = subprocess.run(command, env=env, cwd=caller, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists())
        receipt.unlink()
        result = subprocess.run(command, env=env, cwd=caller, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists())
        (self.root / 'app/start.py').write_text('start\n')
        receipt.write_text(json.dumps(self.gate.seal(self.root, self.report, self.fingerprint)))
        wrong = json.dumps({'services': {'pattern-layout': {'build': {
            'context': str(self.root / 'other'), 'dockerfile': 'Dockerfile.pattern-layout'}}}})
        rejected = subprocess.run(command, env={**env, 'TEST_GATE_CONFIG': wrong}, cwd=caller, capture_output=True, text=True)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertFalse(marker.exists())
        result = subprocess.run(command, env=env, cwd=caller, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(marker.read_text().strip(),
                         f'compose -f compose.pattern-layout.yaml -f {override.resolve()} up -d --build')


if __name__ == '__main__':
    unittest.main()
