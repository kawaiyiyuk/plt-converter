import json
import unittest
from unittest.mock import patch

import pymupdf as fitz
from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


def pdf():
    with fitz.open() as doc:
        for _ in range(2):
            p = doc.new_page(width=100, height=100)
            p.draw_line((10, 50), (90, 50))
        return doc.tobytes()


class PerPageCropTest(unittest.TestCase):
    def test_fit_cropped_cells_uses_column_and_row_sizes_top_aligned(self):
        from app.services.pdf_tile_geometry import build_fit_cropped_geometry
        geometry = build_fit_cropped_geometry({0: (0, 0), 1: (0, 1), 2: (1, 0)},
                                              {0: (100, 80), 1: (60, 70), 2: (90, 40)}, 3, 3, 5)
        self.assertEqual(geometry['column_widths'], [100, 60, 100])
        self.assertEqual(geometry['row_heights'], [80, 40, 80])
        self.assertEqual((geometry['width'], geometry['height']), (270, 210))
        self.assertEqual(geometry['offsets'], {0: (0, 130), 1: (105, 140), 2: (0, 85)})
        self.assertEqual(geometry['seam_x'], [105, 170])
        self.assertEqual(geometry['seam_y'], [85, 130])

    def test_fit_cropped_cells_rejects_outer_preservation(self):
        with self.assertRaises(ValueError):
            convert_pdf_to_plt(pdf(), {'columns': 2, 'fit_cropped_cells': True,
                                       'preserve_outer_edges': True})

    def test_fit_cropped_cells_real_conversion(self):
        mm = 25.4 / 72
        crops = {'0': dict(left=10*mm, right=10*mm, top=10*mm, bottom=10*mm),
                 '1': dict(left=20*mm, right=10*mm, top=20*mm, bottom=20*mm)}
        out, layout = convert_pdf_to_plt(pdf(), {'columns': 2, 'units_per_inch': 72,
                         'page_crop_margins_mm': crops, 'fit_cropped_cells': True})
        self.assertEqual(out, b'IN;WU0;SP1;PW1;PU0,40;PD0,40,80,40;PU80,50;PD80,50,150,50;PU;SP0;')
        self.assertEqual(layout['width_mm'], round(150*mm, 2))
        self.assertEqual(layout['height_mm'], round(80*mm, 2))

    def test_fit_retry_and_rotation_use_same_geometry(self):
        from app.services.pdf_to_plt import extract_layout_pages, OutputSegmentLimit
        mm = 25.4 / 72
        crops = {'0': dict(left=10*mm, right=10*mm, top=10*mm, bottom=10*mm),
                 '1': dict(left=20*mm, right=10*mm, top=20*mm, bottom=20*mm)}
        options = {'columns': 2, 'units_per_inch': 72, 'page_crop_margins_mm': crops,
                   'fit_cropped_cells': True, 'output_rotation': 90}
        expected, info = convert_pdf_to_plt(pdf(), options)
        self.assertEqual((info['width_mm'], info['height_mm']), (round(80*mm, 2), round(150*mm, 2)))
        calls = []
        def run(*args, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise OutputSegmentLimit()
            return extract_layout_pages(*args, **kwargs)
        with patch('app.services.pdf_to_plt.extract_layout_pages', side_effect=run):
            actual, layout = convert_pdf_to_plt(pdf(), options, merge_over_limit=True)
        self.assertEqual(actual, expected)
        self.assertEqual(calls[1]['merge_offsets'], {0: (0, 0), 1: (80, 20)})
        self.assertTrue(layout['merged_overlaps'])
    def test_distinct_crops_adjust_geometry_without_scaling(self):
        mm = 25.4 / 72
        crops = {'0': dict(left=10*mm, right=10*mm, top=10*mm, bottom=10*mm),
                 '1': dict(left=20*mm, right=10*mm, top=10*mm, bottom=10*mm)}
        out, info = convert_pdf_to_plt(pdf(), {'columns': 2, 'units_per_inch': 72,
                                               'page_crop_margins_mm': json.dumps(crops)})
        metrics = parse_plt(out)['metrics']
        self.assertAlmostEqual(info['width_mm'], 160*mm, places=2)
        self.assertEqual(metrics['max_x'], 150)

    def test_missing_or_extra_page_is_rejected(self):
        crop = dict(left=0, right=0, top=0, bottom=0)
        for crops in ({'0': crop}, {'0': crop, '1': crop, '2': crop}):
            with self.subTest(crops=crops), self.assertRaises(ValueError):
                convert_pdf_to_plt(pdf(), {'columns': 2, 'page_crop_margins_mm': crops})

    def test_outer_edges_and_different_heights_use_left_bottom_alignment(self):
        mm = 25.4 / 72
        crops = {'0': dict(left=10*mm, right=10*mm, top=10*mm, bottom=10*mm),
                 '1': dict(left=20*mm, right=10*mm, top=20*mm, bottom=20*mm)}
        options = {'columns': 2, 'units_per_inch': 72, 'page_crop_margins_mm': crops}
        out, layout = convert_pdf_to_plt(pdf(), options)
        self.assertEqual(out, b'IN;WU0;SP1;PW1;PU0,40;PD0,40,80,40;PU80,30;PD80,30,150,30;PU;SP0;')
        self.assertEqual(layout['height_mm'], round(80*mm, 2))
        out, layout = convert_pdf_to_plt(pdf(), dict(options, preserve_outer_edges=True))
        self.assertEqual(out, b'IN;WU0;SP1;PW1;PU10,60;PD10,60,90,60;PU90,50;PD90,50,160,50;PU;SP0;')
        self.assertEqual(layout['width_mm'], round(170*mm, 2))
        self.assertEqual(layout['height_mm'], round(110*mm, 2))

    def test_empty_override_preserves_original_output(self):
        options = {'columns': 2, 'crop_left_mm': 1.5, 'preserve_outer_edges': True}
        baseline = convert_pdf_to_plt(pdf(), options)
        self.assertEqual(baseline, convert_pdf_to_plt(pdf(), dict(options, page_crop_margins_mm={})))

    def test_invalid_values_rejected(self):
        from app.services.pdf_to_plt import parse_page_crop_margins
        for bad in ('{', {'-1': {}}, {'00': {}}, {'0': {'left': True, 'right': 0, 'top': 0, 'bottom': 0}}, {'0': {'left': float('nan'), 'right': 0, 'top': 0, 'bottom': 0}}, {'0': {'left': 1}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_page_crop_margins(bad)
        self.assertIsNone(parse_page_crop_margins(None))
        self.assertIsNone(parse_page_crop_margins('{}'))
