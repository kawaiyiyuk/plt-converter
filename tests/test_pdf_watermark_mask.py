import unittest

from app.services.pdf_watermarks import outline_mask


class WatermarkMaskTest(unittest.TestCase):
    def test_preserves_rounding_and_outside_coordinates(self):
        box = (0, 0, 11, 11)
        samples = (
            ([('l', (-100., .5), (100., .5))], 0x901),
            ([('l', (.5, 1.5), (.5, 1.5))], 0x1000000),
            ([('c', (-10., 10.), (20., -8.), (-5., 30.), (15., 1.))],
             0x1c0341241461c21817818800800800800000),
            ([('re', (-4., -4., 15., 15.), 1)], 0xfff801801801801801801801801801801fff),
        )
        for items, expected in samples:
            with self.subTest(items=items):
                self.assertEqual(outline_mask(items, box), expected)

    def test_unsupported_primitive_does_not_supply_evidence(self):
        self.assertEqual(outline_mask([('unknown', (0, 0), (1, 1))], (0, 0, 11, 11)), 0)


if __name__ == '__main__':
    unittest.main()
