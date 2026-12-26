import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import pymupdf
from app import projection_scene as scene


class LargeVectorSceneTest(unittest.TestCase):
    def test_ordinary_vector_page_does_not_walk_every_source_path_twice(self):
        with pymupdf.open() as document:
            page = document.new_page(width=120, height=120)
            page.draw_rect(pymupdf.Rect(4, 4, 108, 108), fill=(1, 0, 0))
            page.draw_line((10, 10), (100, 100), width=1)
            with patch.object(scene, 'source_path_signature',
                              side_effect=AssertionError('unneeded detailed path walk')):
                _, pairs, _, hairlines, _ = scene.inspect_scene_semantics(page)
            self.assertFalse(pairs)
            self.assertFalse(hairlines)

    def test_multipage_bundle_matches_canonical_full_scene_exactly(self):
        with pymupdf.open() as document:
            for index in range(12):
                page = document.new_page(width=72, height=72)
                page.draw_line((2, index + 2), (58, 60), width=1)
                page.insert_text((4, 45), str(index + 1))
            source = document.tobytes()
        layout = dict(width_mm=12*25.4, height_mm=25.4,
                      crop_margins_mm=dict.fromkeys(['left','right','top','bottom'], 0),
                      placements=[dict(page_index=i, x_mm=i*25.4, y_mm=0, width_mm=25.4,
                                       height_mm=25.4) for i in range(12)])
        expected = json.dumps(scene.export_scene(source, layout), ensure_ascii=False,
                              separators=(',', ':'), sort_keys=True, allow_nan=False).encode()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'result.zip'
            info = scene.export_scene_bundle(source, layout, target, len(expected))
            with zipfile.ZipFile(target) as archive:
                self.assertEqual(archive.read('scene.json'), expected)
                self.assertEqual(archive.getinfo('scene.json').flag_bits, 0)
            self.assertEqual(info['scene_sha256'], hashlib.sha256(expected).hexdigest())
            self.assertEqual(info['page_count'], 12)
            self.assertEqual(info['unpacked_bytes'], len(expected))
            small = target.with_name('over.zip')
            with self.assertRaises(scene.SceneUnsupported):
                scene.export_scene_bundle(source, layout, small, len(expected) - 1)
            self.assertFalse(small.exists())
