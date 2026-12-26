import unittest
from random import Random
from unittest.mock import patch

from app.services import pdf_mixed_visibility as visibility


_NEIGHBOURS = (
    (0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1),
)


def _thin_reference(pixels, width, height, anchors):
    # 逐轮遍历全图，独立核对候选队列和查表最终收敛到的像素。
    ink = pixels.copy()
    changed = True
    while changed:
        changed = False
        for first, second in (((0, 2, 4), (2, 4, 6)), ((0, 2, 6), (0, 4, 6))):
            remove = []
            for index in ink - anchors:
                y, x = divmod(index, width)
                neighbours = [
                    0 <= x + dx < width and 0 <= y + dy < height
                    and ((y + dy) * width + x + dx) in ink
                    for dx, dy in _NEIGHBOURS
                ]
                transitions = sum(not neighbours[i - 1] and neighbours[i] for i in range(8))
                if (
                    2 <= sum(neighbours) <= 6
                    and transitions == 1
                    and not all(neighbours[i] for i in first)
                    and not all(neighbours[i] for i in second)
                ):
                    remove.append(index)
            if remove:
                ink.difference_update(remove)
                changed = True
    return ink


class PdfThinningLookupTest(unittest.TestCase):
    def test_interior_candidates_avoid_per_pixel_boundary_processing(self):
        width = height = 9
        ink = {4 * width + x for x in range(2, 7)}
        expected = ink.copy()
        with patch.object(visibility, '_adjacent', wraps=visibility._adjacent) as adjacent:
            result = visibility._thin_frontier(ink, width, height)
        self.assertIs(result, ink)
        self.assertEqual(result, expected)
        adjacent.assert_not_called()

    def test_exact_skeleton_at_image_edges_and_with_anchors(self):
        for width, height in ((1, 4), (4, 1), (2, 3), (3, 2), (3, 3)):
            for mask in range(1 << (width * height)):
                pixels = {i for i in range(width * height) if mask & (1 << i)}
                for anchors in (set(), {min(pixels), max(pixels)} if pixels else set()):
                    with self.subTest(width=width, height=height, mask=mask, anchors=anchors):
                        self._assert_skeleton(pixels, width, height, anchors)

    def test_exact_skeleton_across_iterations_for_dense_and_diagonal_ink(self):
        rng = Random(1625)
        for case in range(40):
            width, height = rng.randrange(4, 23), rng.randrange(4, 23)
            density = (case % 10 + 1) / 10
            pixels = {i for i in range(width * height) if rng.random() < density}
            anchors = {i for i in sorted(pixels) if rng.random() < 0.03}
            with self.subTest(case=case, width=width, height=height):
                self._assert_skeleton(pixels, width, height, anchors)

        width, height = 180, 120
        pixels = {y * width + x for y in range(height) for x in (y, y + 1, y + 2)}
        self._assert_skeleton(pixels, width, height, {min(pixels), max(pixels)})

    def _assert_skeleton(self, pixels, width, height, anchors):
        ink = pixels.copy()
        expected = _thin_reference(pixels, width, height, anchors)
        result = visibility._thin_frontier(ink, width, height, anchors)
        self.assertIs(result, ink)
        self.assertEqual(result, expected)
        self.assertLessEqual(anchors, result)
