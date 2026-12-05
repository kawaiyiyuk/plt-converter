import unittest

import pymupdf as fitz

from app.services.pdf_print_frame import (
    _end_caps,
    _filled_dashes,
    _solid_bar,
    confirmed_print_furniture,
    inspect_print_frame,
)


def make_page(doc, row, col, *, colored=True, extra=False, wrong=False):
    page = doc.new_page(width=180, height=260)
    for a, b in [
        ((0, 15), (180, 15)),
        ((0, 245), (180, 245)),
        ((15, 0), (15, 260)),
        ((165, 0), (165, 260)),
    ]:
        page.draw_line(a, b, color=(0.5, 0.5, 0.5), width=0.3)
        if colored:
            page.draw_line(a, b, color=(0.9, 0, 0.1), width=0.7, dashes="[2 2] 0")

    def digit(value, x):
        shape = page.new_shape()
        pts = (
            [(x, 180), (x + 8, 180), (x + 8, 202), (x, 202), (x, 180)]
            if value == 1
            else [
                (x, 180),
                (x + 8, 180),
                (x + 8, 190),
                (x + 4, 192),
                (x + 8, 202),
                (x, 202),
                (x, 180),
            ]
        )
        shape.draw_polyline(pts)
        shape.finish(color=None, fill=(0.5, 0.5, 0.5))
        shape.commit()

    digit(row + 1, 62)
    page.draw_rect(fitz.Rect(77, 190, 84, 192), color=None, fill=(0.5, 0.5, 0.5))
    digit((1 if wrong else col + 1), 92)
    page.draw_rect(fitz.Rect(50, 70, 100, 120), color=(0.5, 0.5, 0.5))
    page.draw_line((20, 40), (160, 180), color=(0.9, 0, 0.1))
    if extra:
        page.draw_line((0, 25), (180, 25), color=(0.9, 0, 0.1), dashes="[2 2] 0")


def candidates(doc, *, cells=None):
    cells = cells or [divmod(i, 2) for i in range(len(doc))]
    return [inspect_print_frame(doc[i], doc[i].get_cdrawings(), cells[i]) for i in range(len(doc))]


class PrintFrameTest(unittest.TestCase):
    def test_filled_tracks_need_separate_even_rectangles(self):
        rectangles = [("re", (4 + 6 * i, 10, 7 + 6 * i, 11), 1) for i in range(30)]
        track = {
            "type": "f",
            "fill": (0.9, 0, 0.1),
            "rect": (4, 10, 181, 11),
            "items": rectangles,
            "seqno": 4,
        }
        self.assertIsNotNone(_filled_dashes(track))
        # An irregular extra rectangle may be a cut mark attached to the frame.
        mixed = dict(track, items=rectangles + [("re", (80, 10, 81, 11), 1)])
        self.assertIsNone(_filled_dashes(mixed))
        # A continuous stepped line with many segments is not a dashed track.
        zigzag = [
            ("l", (i * 5, 10 + (i % 2)), ((i + 1) * 5, 10 + ((i + 1) % 2))) for i in range(35)
        ]
        self.assertIsNone(_filled_dashes(dict(track, items=zigzag)))
        # A cut mark included in a solid stroke makes the whole stroke ambiguous.
        solid = {"type": "s", "items": [("l", (0, 10), (180, 10)), ("l", (90, 10), (90, 11))]}
        self.assertFalse(_solid_bar(solid))

    def test_end_cap_must_match_the_regular_clipped_track(self):
        rectangles = [("re", (4 + 6 * i, 10, 7 + 6 * i, 11), 1) for i in range(30)]
        track = {
            "type": "f",
            "fill": (0.9, 0, 0.1),
            "rect": (4, 10, 181, 11),
            "items": rectangles,
            "seqno": 4,
        }
        cap = {
            "type": "f",
            "fill": (0.9, 0, 0.1),
            "rect": (0, 10, 1, 11),
            "items": [("re", (0, 10, 1, 11), 1)],
            "seqno": 3,
        }
        sides = [[("h", 10, track)], []]
        self.assertEqual(_end_caps([cap, track], sides, 190, 260), {(0, 0, "start"): 3})
        off_axis = dict(cap, rect=(0, 11, 1, 12))
        self.assertEqual(_end_caps([off_axis, track], sides, 190, 260), {})
        other_sequence = dict(cap, seqno=2)
        self.assertEqual(_end_caps([other_sequence, track], sides, 190, 260), {})

    def test_caps_require_cross_page_repetition(self):
        with fitz.open() as doc:
            for i in range(4):
                make_page(doc, *divmod(i, 2))
            evidence = candidates(doc)
            for index, item in enumerate(evidence):
                item["caps"] = {(0, 0, "start"): 100 + index}
            result = confirmed_print_furniture(evidence)
            self.assertTrue(all(100 + index in result[index] for index in range(4)))
            evidence[3]["caps"] = {}
            result = confirmed_print_furniture(evidence)
            self.assertTrue(all(100 + index not in result[index] for index in range(3)))

    def test_complete_frames_and_page_numbers_are_confirmed(self):
        with fitz.open() as doc:
            for i in range(4):
                make_page(doc, *divmod(i, 2))
            result = confirmed_print_furniture(candidates(doc))
            self.assertEqual(set(result), set(range(4)))
            for page in doc:
                drawings = page.get_cdrawings()
                self.assertEqual(set(result[page.number]), {dr["seqno"] for dr in drawings[:11]})
                self.assertEqual(list(result[page.number].values()).count("page_number"), 3)
                self.assertNotIn(drawings[11]["seqno"], result[page.number])
                self.assertNotIn(drawings[12]["seqno"], result[page.number])

    def test_bad_page_number_mapping_retains_all_labels(self):
        with fitz.open() as doc:
            for i in range(4):
                make_page(doc, *divmod(i, 2), wrong=(i == 1))
            result = confirmed_print_furniture(candidates(doc))
            self.assertEqual(len(result), 4)
            self.assertTrue(all(set(row.values()) == {"frame"} for row in result.values()))

    def test_single_frame_and_ambiguous_extra_line_are_retained(self):
        with fitz.open() as doc:
            for i in range(4):
                make_page(doc, *divmod(i, 2), colored=False)
            self.assertEqual(confirmed_print_furniture(candidates(doc)), {})
        with fitz.open() as doc:
            make_page(doc, 0, 0, extra=True)
            self.assertIsNone(candidates(doc)[0])

    def test_fewer_than_four_or_one_dimensional_repeat_is_retained(self):
        with fitz.open() as doc:
            for i in range(4):
                make_page(doc, 0, i)
            evidence = candidates(doc, cells=[(0, i) for i in range(4)])
            self.assertEqual(confirmed_print_furniture(evidence[:3]), {})
            self.assertEqual(confirmed_print_furniture(evidence), {})


if __name__ == "__main__":
    unittest.main()
