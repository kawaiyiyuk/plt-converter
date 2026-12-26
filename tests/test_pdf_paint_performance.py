import unittest
from unittest.mock import patch

import pymupdf as fitz
from shapely import box

from app.services import pdf_paint_visibility as paint
from app.services.pdf_to_plt import convert_pdf_to_plt
from test_pdf_paint_visibility import _pdf


class PdfPaintPerformanceTest(unittest.TestCase):
    def test_repeated_cubic_knockouts_keep_output_bytes_and_layout(self):
        stroke = b'0 G 10 50 m 190 50 l S '
        cover = b'1 g 20 20 m 20 100 100 100 100 20 c 50 40 20 20 re f* '
        reverse = b'1 g 100 20 m 100 100 20 100 20 20 c 50 40 20 20 re f* '
        commands = stroke + cover + stroke + cover + stroke + reverse + stroke + reverse
        options = {'units_per_inch': 7200}
        for rotation in (0, 90):
            with self.subTest(rotation=rotation):
                source = _pdf(commands, rotation)
                with patch.object(paint, '_MAX_KNOCKOUT_CACHE_ENTRIES', 0):
                    baseline = convert_pdf_to_plt(source, options, independent_tool=True, merge_over_limit=True)
                with patch.object(paint, '_knockouts', wraps=paint._knockouts) as knockouts:
                    result = convert_pdf_to_plt(source, options, independent_tool=True, merge_over_limit=True)
                self.assertEqual(result, baseline)
                self.assertEqual(knockouts.call_count, 2)

    def test_cache_respects_crops_replayed_winding_contours_and_soft_masks(self):
        stroke = {'type': 's', 'items': [('l', (0, 40), (160, 40))], 'rect': (0, 40, 160, 40),
                  'color': (0, 0, 0), 'stroke_opacity': 1}
        # The duplicate subpaths cancel only under even-odd fill. The original
        # items are left unchanged to exercise the recovered subpath cache key.
        items = [('re', (20, 20, 90, 70), 1)] * 2
        white = {'type': 'f', 'items': items, '_fill_items': items,
                 'fill': (1, 1, 1), 'fill_opacity': 1}
        opposite = {**white, '_fill_items': [items[0], ('re', (20, 20, 90, 70), -1)]}
        crop = fitz.Rect(0, 0, 160, 100)
        narrow_crop = fitz.Rect(0, 0, 55, 100)
        contour = box(10, 10, 70, 65)
        masked = {**white, '_soft_mask_opaque': box(40, 30, 60, 50)}
        regions = [(stroke, crop, None), (white, crop, None),
                   (stroke, crop, None), ({**white, 'even_odd': True}, crop, None),
                   (stroke, crop, None), (opposite, crop, None),
                   (stroke, crop, None), (white, narrow_crop, None),
                   (stroke, crop, None), (white, crop, contour),
                   (stroke, crop, None), (masked, crop, None),
                   (stroke, crop, None), (white, crop, None)]
        with patch.object(paint, '_MAX_KNOCKOUT_CACHE_ENTRIES', 0):
            expected = list(paint.visible_paint(regions, fitz, None))
        with patch.object(paint, '_knockouts', wraps=paint._knockouts) as knockouts:
            result = list(paint.visible_paint(regions, fitz, None))
        self.assertEqual(result, expected)
        self.assertEqual(knockouts.call_count, 6)
        self.assertTrue(all(current[2] is not None for current in result))

    def test_large_mask_is_recomputed_instead_of_retained(self):
        stroke = {'type': 's', 'items': [('l', (0, 40), (160, 40))], 'rect': (0, 40, 160, 40),
                  'color': (0, 0, 0), 'stroke_opacity': 1}
        white = {'type': 'f', 'items': [('re', (20, 20, 90, 70), 1)] * 2,
                 'fill': (1, 1, 1), 'fill_opacity': 1}
        crop = fitz.Rect(0, 0, 160, 100)
        regions = [(drawing, crop, None) for drawing in (stroke, white, stroke, white)]
        expected = list(paint.visible_paint(regions, fitz, None))
        with (patch.object(paint, '_MAX_CACHED_MASK_COORDINATES', 4),
              patch.object(paint, '_knockouts', wraps=paint._knockouts) as knockouts):
            self.assertEqual(list(paint.visible_paint(regions, fitz, None)), expected)
        self.assertEqual(knockouts.call_count, 2)

    def test_geos_mask_keys_keep_the_sign_of_zero(self):
        first = {'items': [('re', (0., 20, 90, 70), 1)] * 2}
        second = {'items': [('re', (-0., 20, 90, 70), 1)] * 2}
        crop = fitz.Rect(-5, 0, 160, 100)
        self.assertNotEqual(paint._reusable_knockout_key(first, crop, None),
                            paint._reusable_knockout_key(second, crop, None))

    def test_advisory_reset_discards_cached_paint_positions(self):
        def fail_on_unknown(drawing, *args):
            if drawing is unknown:
                raise ValueError('unknown cover')
            return original(drawing, *args)

        stroke = {'type': 's', 'items': [('l', (0, 40), (160, 40))], 'rect': (0, 40, 160, 40),
                  'color': (0, 0, 0), 'stroke_opacity': 1}
        white = {'type': 'f', 'items': [('re', (20, 20, 90, 70), 1)] * 2,
                 'fill': (1, 1, 1), 'fill_opacity': 1}
        unknown = {**white, 'items': [('re', (30, 30, 40, 50), 1)] * 2}
        crop = fitz.Rect(0, 0, 160, 100)
        regions = [(drawing, crop, None) for drawing in (stroke, white, unknown, stroke, white)]
        expected = list(paint.visible_paint(regions[-2:], fitz, None, advisory=True))
        original = paint._knockouts
        with patch.object(paint, '_knockouts', side_effect=fail_on_unknown):
            self.assertEqual(list(paint.visible_paint(regions, fitz, None, advisory=True)), expected)
