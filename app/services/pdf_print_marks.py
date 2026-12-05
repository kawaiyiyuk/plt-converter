"""Verify source drawing identities against the selected, assembled PDF layout."""

from .pdf_print_frame import confirmed_print_furniture, inspect_print_frame
from .pdf_watermarks import confirmed_watermarks, inspect_watermarks


def confirmed_marks_for_layout(document, page_cells):
    if len(page_cells) < 2:
        return {}
    frames, evidence, sizes = [], {}, {}
    for index, cell in page_cells.items():
        page = document[index]
        drawings = page.get_cdrawings()
        frame = inspect_print_frame(page, drawings, cell)
        frames.append(frame)
        sizes[index] = (page.rect.width, page.rect.height)
        evidence[index] = inspect_watermarks(
            page, drawings, frame["first_seqno"] if frame else None
        )
    result = confirmed_print_furniture(frames)
    # Untagged outlines need a confirmed print frame on this actual grid.
    # Explicitly named watermark layers carry their own provenance.
    for index, (runs, named) in evidence.items():
        if index not in result:
            evidence[index] = ([], named)
    for page, ids in confirmed_watermarks(evidence, sizes).items():
        result.setdefault(page, {}).update({seq: "watermark" for seq in ids})
    return result
