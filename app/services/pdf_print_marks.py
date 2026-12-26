"""Verify source drawing identities against the selected, assembled PDF layout."""

from .pdf_print_frame import confirmed_print_furniture, inspect_print_frame
from .pdf_watermarks import confirmed_watermarks, inspect_watermarks


def confirmed_marks_for_layout(document, page_cells, *, include_note_backgrounds=False):
    """汇总拼版中的可确认印刷标记，独立简化可同时识别说明底色。"""
    if len(page_cells) < 2:
        return {}
    if include_note_backgrounds:
        from .pdf_note_background import has_pattern_geometry, inspect_note_backgrounds

    frames, evidence, sizes = [], {}, {}
    note_backgrounds = {}
    for index, cell in page_cells.items():
        page = document[index]
        drawings = page.get_cdrawings()
        if include_note_backgrounds and (backgrounds := inspect_note_backgrounds(page, drawings)):
            note_backgrounds[index] = backgrounds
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
    if note_backgrounds:
        # 普通纸样没有底色候选时，无需重复读取纸样页来确认主体。
        first_note_page = min(note_backgrounds)
        later_pages = sorted((index for index in page_cells if index > first_note_page), reverse=True)
        last_pattern_page = next((index for index in later_pages
                                  if has_pattern_geometry(document[index])), -1)
        for page, ids in note_backgrounds.items():
            if page < last_pattern_page:
                result.setdefault(page, {}).update({seq: "note_background" for seq in ids})
    return result
