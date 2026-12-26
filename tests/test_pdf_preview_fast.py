import random
import sys
import unittest
from unittest.mock import patch

import pymupdf as fitz

from app.services.pdf_to_plt import transparent_preview


class PreviewPixelEquivalenceTest(unittest.TestCase):
    def setUp(self):
        rng = random.Random(1466)
        self.pixels = bytearray(rng.randbytes(32771 * 3))
        for offset, color in (
            (0, (0, 0, 0)), (1, (255, 255, 255)),
            (16383, (0, 255, 128)), (16384, (255, 1, 254)),
            (32770, (255, 255, 0)),
        ):
            self.pixels[offset * 3:offset * 3 + 3] = bytes(color)
        self.original = fitz.Pixmap(fitz.csRGB, 32771, 1, self.pixels, False)
        self.expected = bytearray()
        for red, green, blue in zip(self.pixels[::3], self.pixels[1::3], self.pixels[2::3]):
            white = min(red, green, blue)
            self.expected.extend((red - white, green - white, blue - white, 255 - white))

    def test_fallback_matches_reference_without_numpy(self):
        with patch.dict(sys.modules, {'numpy': None}):
            self.assertEqual(transparent_preview(self.original, fitz).samples, bytes(self.expected))

    def test_numpy_matches_reference(self):
        try:
            import numpy
        except ImportError:
            self.skipTest('NumPy is optional')
        self.assertEqual(transparent_preview(self.original, fitz).samples, bytes(self.expected))


if __name__ == '__main__':
    unittest.main()
