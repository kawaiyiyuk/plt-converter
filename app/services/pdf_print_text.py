"""Conservative evidence for printed page numbers and repeated watermark text."""

from collections import Counter
import re

_WATERMARK_WORDS = re.compile(
    r"水印|版权所有|版权|禁止转载|微信公众号|小红书|微信号|copyright|watermark|©",
    re.IGNORECASE,
)


def _lines(page, fitz):
    result = []
    for block in page.get_text("rawdict", flags=0)["blocks"]:
        for line in block.get("lines", ()):
            chars = []
            styles = set()
            for span in line["spans"]:
                styles.add(
                    (
                        span.get("font"),
                        round(span.get("size", 0), 1),
                        span.get("color"),
                        span.get("flags"),
                    )
                )
                chars.extend(span.get("chars", ()))
            text = "".join(char.get("c", "") for char in chars).strip()
            if not text or not chars:
                continue
            rect = fitz.Rect(line["bbox"])
            result.append(
                {
                    "text": text,
                    "rect": rect,
                    "style": next(iter(styles)) if len(styles) == 1 else None,
                    "dir": tuple(round(value, 3) for value in line.get("dir", (1, 0))),
                    "chars": chars,
                }
            )
    return result


def _same_appearance(a, b):
    return (
        a["style"] == b["style"]
        and a["dir"] == b["dir"]
        and abs(a["rect"].x0 - b["rect"].x0) <= 2
        and abs(a["rect"].y0 - b["rect"].y0) <= 2
    )


def _isolated(candidate, all_lines):
    return all(
        other is candidate or not candidate["rect"].intersects(other["rect"]) for other in all_lines
    )


def detect_print_text(document, page_cells, fitz):
    """Return selected original-page text lines backed by multi-page evidence.

    Page cells are zero-based (row, column), including the user-selected slots.
    A number must match every selected page in one style and footer position.
    """
    if len(page_cells) < 4:
        return {}
    pages = {index: _lines(document[index], fitz) for index in page_cells}
    selected = {index: [] for index in page_cells}

    for kind in ("grid", "sequence"):
        per_page = {}
        for index, (row, column) in page_cells.items():
            page = document[index]
            expected = (
                f"{row + 1}-{column + 1}" if kind == "grid" else f"{index + 1}/{len(document)}"
            )
            matches = [
                line
                for line in pages[index]
                if line["style"] is not None
                and re.sub(r"\s+", "", line["text"]) == expected
                and line["rect"].y0 > page.cropbox.height * 0.7
                and _isolated(line, pages[index])
            ]
            if len(matches) != 1:
                break
            per_page[index] = matches[0]
        if len(per_page) != len(page_cells):
            continue
        reference = next(iter(per_page.values()))
        if all(_same_appearance(reference, item) for item in per_page.values()):
            for index, item in per_page.items():
                selected[index].append(dict(item, kind="page_number"))
            break

    # Watermark removal needs semantic evidence, diagonal text, a fixed style
    # and position, and exactly the same isolated text on every selected page.
    first_index = next(iter(page_cells))
    for candidate in pages[first_index]:
        dx, dy = candidate["dir"]
        if (
            candidate["style"] is None
            or not _WATERMARK_WORDS.search(candidate["text"])
            or min(abs(dx), abs(dy)) < 0.1
        ):
            continue
        if not _isolated(candidate, pages[first_index]):
            continue
        matched = {first_index: candidate}
        for index in page_cells:
            if index == first_index:
                continue
            options = [
                item
                for item in pages[index]
                if item["text"] == candidate["text"]
                and _same_appearance(candidate, item)
                and _isolated(item, pages[index])
            ]
            if len(options) != 1:
                break
            matched[index] = options[0]
        if len(matched) == len(page_cells):
            for index, item in matched.items():
                selected[index].append(dict(item, kind="watermark"))

    return {
        index: [
            {
                "kind": item["kind"],
                "rect": tuple(item["rect"]),
                "chars": [
                    (char.get("c", ""), tuple(round(v, 2) for v in char.get("origin", (0, 0))))
                    for char in item["chars"]
                ],
            }
            for item in items
        ]
        for index, items in selected.items()
        if items
    }


def _all_characters(page):
    return Counter(
        (char.get("c", ""), tuple(round(v, 2) for v in char.get("origin", (0, 0))))
        for block in page.get_text("rawdict", flags=0)["blocks"]
        for line in block.get("lines", ())
        for span in line["spans"]
        for char in span.get("chars", ())
    )


def _drawing_signature(page):
    # A redaction must not remove or modify any graphics. Sequence numbers
    # change when text is removed and are omitted from the comparison.
    return [
        {key: value for key, value in drawing.items() if key not in ("seqno", "level")}
        for drawing in page.get_cdrawings(extended=True)
    ]


def _image_signature(page):
    return [
        {key: value for key, value in item.items() if key not in ("xref", "number")}
        for item in page.get_image_info(hashes=True)
    ]


def page_without_print_text(page, selections, fitz):
    """Copy a page and remove selected text only after checking all characters.

    If redaction would touch any other character, discard the copy and preserve
    the original page. Callers must close the returned document.
    """
    if not selections:
        return None
    source_chars = _all_characters(page)
    removed = Counter(char for item in selections for char in item["chars"])
    if any(count > source_chars[char] for char, count in removed.items()):
        return None

    copy_doc = fitz.open()
    try:
        copy_doc.insert_pdf(page.parent, from_page=page.number, to_page=page.number, annots=False)
        copied = copy_doc[0]
        for item in selections:
            # Annotation rectangles use displayed coordinates on rotated pages.
            rect = fitz.Rect(item["rect"]) * copied.rotation_matrix
            copied.add_redact_annot(rect, fill=None, cross_out=False)
        copied.apply_redactions(images=0, graphics=0, text=0)
        remaining = _all_characters(copied)
        if (
            remaining != source_chars - removed
            or page.rotation != copied.rotation
            or page.cropbox != copied.cropbox
            or _drawing_signature(page) != _drawing_signature(copied)
            or _image_signature(page) != _image_signature(copied)
        ):
            copy_doc.close()
            return None
        return copy_doc, copied
    except (RuntimeError, TypeError, ValueError):
        # An unsupported redaction operation is not evidence of print furniture.
        copy_doc.close()
        return None
    except Exception:
        copy_doc.close()
        raise
