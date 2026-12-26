import unittest
from unittest.mock import patch

import pymupdf as fitz
import shapely
from shapely import LineString, MultiPolygon, box, from_wkb

from app.services import pdf_fill_union
from app.services.pdf_to_plt import convert_pdf_to_plt
from test_pdf_paint_visibility import _pdf


class PdfFillCacheTest(unittest.TestCase):
    def setUp(self):
        self.crop = fitz.Rect(0, 0, 100, 100)
        self.drawing = {'items': [('re', (0, 0, 25, 30), 1)]}
        self.contour = MultiPolygon([box(-10, -10, 11, 50), box(14, -10, 35, 50)])
        self.duplicate = from_wkb(self.contour.wkb)

    def test_equal_multipart_clips_use_exact_comparison_and_share_fill(self):
        group = [(self.drawing, self.crop, contour) for contour in (self.contour, self.duplicate)]
        with (patch.object(shapely, 'equals_identical', wraps=shapely.equals_identical) as identical,
              patch.object(pdf_fill_union, 'clip_refiner', wraps=pdf_fill_union.clip_refiner) as refiner,
              patch.object(pdf_fill_union, 'fill_area', wraps=pdf_fill_union.fill_area) as fill):
            positions, geometries = pdf_fill_union._component_geometry(group, [0, 1], fitz, None, True, {})
        identical.assert_called_once_with(self.duplicate, self.contour)
        refiner.assert_called_once()
        fill.assert_called_once()
        self.assertEqual(positions, [0, 1])
        (visible, native), = geometries
        original = box(0, 0, 25, 30)
        self.assertTrue(visible.equals(original.intersection(self.contour)))
        self.assertTrue(native.equals(original.boundary.intersection(self.contour)))

    def test_hash_collision_does_not_merge_distinct_clip_inputs(self):
        reordered = MultiPolygon(list(self.contour.geoms)[::-1])
        other = MultiPolygon([box(-10, -10, 8, 50), box(14, -10, 35, 50)])
        edge = LineString([(0, 0), (10, 0)])
        cover = box(1, 1, 3, 3)
        crop = fitz.Rect(0, 0, 100, 18)
        group = [
            (self.drawing, self.crop, self.contour),
            (self.drawing, self.crop, reordered),
            (self.drawing, self.crop, other),
            (self.drawing, self.crop, self.duplicate),
            (self.drawing, self.crop, self.contour),
            ({**self.drawing, '_covered_fill_edges': edge}, self.crop, self.contour),
            ({**self.drawing, '_ink_covers': (cover,)}, self.crop, self.contour),
            ({**self.drawing, 'even_odd': True}, self.crop, self.contour),
            (self.drawing, crop, self.contour),
        ]
        args = group, list(range(len(group))), fitz, None, True, {4: cover}
        with patch.object(pdf_fill_union, '_MAX_GEOMETRY_CACHE_REGIONS', 0):
            expected_positions, expected = pdf_fill_union._component_geometry(*args)
        with patch.object(pdf_fill_union, 'hash', return_value=1, create=True) as geometry_hash:
            positions, result = pdf_fill_union._component_geometry(*args)
        self.assertGreater(geometry_hash.call_count, 2)
        self.assertEqual(positions, expected_positions)
        self.assertEqual(len(result), len(group) - 1)
        self.assertEqual([(a.wkb, b.wkb) for a, b in result], [(a.wkb, b.wkb) for a, b in expected])

    def test_bounded_and_unavailable_cache_use_existing_deduplication_and_edge_limit(self):
        group = [(self.drawing, self.crop, contour) for contour in (self.contour, self.duplicate)]
        args = group, [0, 1], fitz, None, True, {}
        positions, result = pdf_fill_union._component_geometry(*args)
        (visible, native), = result
        limit = shapely.get_num_coordinates(visible) + shapely.get_num_coordinates(native)
        for fallback in (
            patch.object(pdf_fill_union, '_MAX_GEOMETRY_CACHE_REGIONS', 1),
            patch.object(shapely, 'equals_identical', None),
        ):
            with (fallback, patch.object(pdf_fill_union, '_MAX_EDGES', limit),
                  patch.object(pdf_fill_union, 'hash', create=True) as geometry_hash):
                old_positions, old_result = pdf_fill_union._component_geometry(*args)
                geometry_hash.assert_not_called()
                self.assertEqual(old_positions, positions)
                self.assertEqual([(a.wkb, b.wkb) for a, b in old_result], [(visible.wkb, native.wkb)])
                with patch.object(pdf_fill_union, '_MAX_EDGES', limit - 1):
                    with self.assertRaises(pdf_fill_union.PdfNativeClipError):
                        pdf_fill_union._component_geometry(*args)

    def test_rotated_pdf_plt_bytes_and_layout_match_existing_clip_keys(self):
        source = _pdf(b'q 25 10 95 100 re 130 20 28 110 re W n '
                      b'20 20 106 60 re f 80 40 70 60 re f 20 20 106 60 re f Q', 90)
        options = {'units_per_inch': 7200, 'crop_left_mm': 3}
        for simple_mode in (False, True):
            with self.subTest(simple_mode=simple_mode):
                mode_options = {**options, 'simple_mode': simple_mode}
                with patch.object(pdf_fill_union, '_MAX_GEOMETRY_CACHE_REGIONS', 0):
                    expected = convert_pdf_to_plt(source, mode_options, independent_tool=True, merge_over_limit=True)
                with patch.object(pdf_fill_union, 'hash', wraps=hash, create=True) as geometry_hash:
                    result = convert_pdf_to_plt(source, mode_options, independent_tool=True, merge_over_limit=True)
                    self.assertEqual(result, expected)
                    geometry_hash.assert_called()
