import unittest

from app.projection_layout import build_layout


class PhoneStitchParityTest(unittest.TestCase):
    def test_per_page_frame_keeps_fixed_step_and_non_seam_edges(self):
        pages = [{"index": index, "width_mm": 210, "height_mm": 297} for index in range(4)]
        crop = {
            str(index): {"left": 8 + index, "right": 12 - index, "top": 10, "bottom": 10}
            for index in range(4)
        }
        layout = build_layout(
            pages,
            2,
            2,
            "row",
            {},
            [0, 1, 2, 3],
            "numbered_pattern_seams",
            page_crop_margins_mm=crop,
            preserve_outer_edges=True,
        )
        self.assertEqual((layout["width_mm"], layout["height_mm"]), (401, 574))
        first, second, third, fourth = layout["placements"]
        self.assertEqual((first["source_x_mm"], first["source_y_mm"]), (0, 0))
        self.assertEqual((second["source_x_mm"], second["source_y_mm"]), (9, 0))
        self.assertEqual(first["x_mm"] + first["width_mm"], second["x_mm"])
        self.assertEqual(first["y_mm"] + first["height_mm"], third["y_mm"])
        self.assertEqual(second["y_mm"] + second["height_mm"], fourth["y_mm"])
        self.assertEqual(layout["page_crop_margins_mm"], crop)
        with self.assertRaisesRegex(ValueError, "参与页面"):
            build_layout(
                pages,
                2,
                2,
                "row",
                {},
                [0, 1, 2, 3],
                "numbered_pattern_seams",
                page_crop_margins_mm={"0": crop["0"]},
                preserve_outer_edges=True,
            )

    def test_first_row_is_exactly_zero_after_summing_fractional_page_heights(self):
        pages = [{"index": i, "width_mm": 189.9126246770223, "height_mm": 276.9102644814385}
                 for i in range(30)]
        layout = build_layout(pages, 5, 6, 'row', {})
        self.assertEqual([entry['y_mm'] for entry in layout['placements'][:6]], [0] * 6)
