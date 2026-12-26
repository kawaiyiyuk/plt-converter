import unittest
import pymupdf as fitz

from app.services.pdf_registered_layout import registered_suggestion


def build_registered_document():
    """Create a two-by-two tiled PDF with a shared translated vector master."""
    doc = fitz.open()
    cover = doc.new_page(width=400, height=500)
    cover.insert_text((20, 25), "ASSEMBLY MAP - PATTERN PAGES 2-5")
    cover.insert_text((20, 45), "100 mm x 100 mm")
    cover.insert_text((20, 65), "Keep the 10 mm overlap")
    cover.insert_text((20, 85), "2 C1/R1 | 3 C2/R1 | 4 C1/R2 | 5 C2/R2")
    cover.draw_rect(fitz.Rect(20, 105, 20 + 100 * 72 / 25.4, 105 + 100 * 72 / 25.4))
    overlap = 10 * 72 / 25.4
    left, top, width, height = 30, 30, 340, 440
    step_x, step_y = width - overlap, height - overlap

    for row in range(2):
        for column in range(2):
            page = doc.new_page(width=400, height=500)
            page.insert_text((30, 485), f"tile C{column + 1}/R{row + 1} - PRINT 100%")
            page.insert_text((30, 470), "0123456789abcdef - overlap 10 mm")

            # PDF stream coordinates are bottom-up. Both the common vector
            # drawing and its clip use the same transformation.
            xref = doc.get_new_xref()
            doc.update_object(xref, "<<>>")
            stream = (
                f"q 1 0 0 -1 0 500 cm {left} {top} {width} {height} re W n "
                f"{-column * step_x} {-row * step_y} m "
                f"{500 - column * step_x} {600 - row * step_y} l S Q"
            )
            doc.update_stream(xref, stream.encode("ascii"))
            existing = page.get_contents()
            doc.xref_set_key(
                page.xref, "Contents", "[" + " ".join(f"{n} 0 R" for n in [*existing, xref]) + "]"
            )

            shape = page.new_shape()
            for x in (left, left + step_x):
                for y in (top, top + step_y):
                    shape.draw_line((x - 5, y), (x + 5, y))
                    shape.draw_line((x, y - 5), (x, y + 5))
            shape.finish(color=(0, 0, 0))
            shape.commit()
    return doc


class RegisteredLayoutTest(unittest.TestCase):
    def test_proven_grid_and_cover_exclusion(self):
        with build_registered_document() as doc:
            result = registered_suggestion(doc, list(range(len(doc))), fitz)
            self.assertIsNotNone(result)
            self.assertEqual(result["page_slots"], [1, 2, 3, 4])
            self.assertEqual((result["rows"], result["columns"]), (2, 2))
            self.assertIsNone(registered_suggestion(doc, [2, 3, 4], fitz))

    def test_conversion_keeps_registered_layout_at_original_size(self):
        from app.services.pdf_layout_optimizer import optimize_conversion_layout
        from app.services.pdf_to_plt import convert_pdf_to_plt
        from app.services.pdf_to_pdf import convert_pdf_to_pdf

        with build_registered_document() as document:
            source = document.tobytes()
        indexes = [1, 2, 3, 4]
        suggestion = optimize_conversion_layout(source, page_indexes=indexes, shared_layout=True)
        self.assertEqual(suggestion["page_slots"], indexes)
        _, output = convert_pdf_to_plt(source, suggestion, independent_tool=True)
        self.assertTrue(output["fit_cropped_cells"])
        self.assertAlmostEqual(output["width_mm"], 2 * 340 * 25.4 / 72 - 10, delta=0.0051)
        self.assertAlmostEqual(output["height_mm"], 2 * 440 * 25.4 / 72 - 10, delta=0.0051)
        self.assertEqual(
            optimize_conversion_layout(source, page_indexes=[0, *indexes], shared_layout=True)["confidence"],
            "low",
        )
        _, repaged = convert_pdf_to_pdf(source, {"paper_size": "SINGLE"})
        self.assertEqual(repaged["skipped_page_indexes"], [0])
        self.assertEqual(repaged["source_layout"]["width_mm"], output["width_mm"])

    def test_modified_cover_or_page_number_is_rejected(self):
        with build_registered_document() as doc:
            doc[0].draw_line((10, 10), (40, 40))
            self.assertIsNone(registered_suggestion(doc, list(range(len(doc))), fitz))
        with build_registered_document() as doc:
            page = doc[3]
            page.add_redact_annot(page.search_for("tile C1/R2")[0], fill=None)
            page.apply_redactions(images=0, graphics=0, text=0)
            self.assertIsNone(registered_suggestion(doc, list(range(len(doc))), fitz))


if __name__ == "__main__":
    unittest.main()
