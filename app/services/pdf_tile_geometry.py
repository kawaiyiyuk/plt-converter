"""Geometry for fitting cropped PDF pages into a user-selected grid."""


def build_fit_cropped_geometry(page_cells, page_sizes, rows, columns, gap=0):
    """Return dimensions and lower-left offsets in the input coordinate units.

    Cells are (row, column) from the top left. Empty rows and columns use the
    largest participating page height or width so their slots remain visible.
    """
    if not page_cells or set(page_cells) != set(page_sizes):
        raise ValueError("拼版页面和尺寸不匹配")
    widths = [0] * columns
    heights = [0] * rows
    for index, (row, column) in page_cells.items():
        if not (0 <= row < rows and 0 <= column < columns):
            raise ValueError("拼版格位超出范围")
        width, height = page_sizes[index]
        widths[column] = max(widths[column], width)
        heights[row] = max(heights[row], height)
    max_width, max_height = max(widths), max(heights)
    widths = [width or max_width for width in widths]
    heights = [height or max_height for height in heights]
    x_positions, y_tops = [], []
    x = y = 0
    for width in widths:
        x_positions.append(x)
        x += width + gap
    for height in heights:
        y_tops.append(y)
        y += height + gap
    total_width, total_height = x - gap, y - gap
    offsets = {
        index: (x_positions[column], total_height - y_tops[row] - page_sizes[index][1])
        for index, (row, column) in page_cells.items()
    }
    return {
        "width": total_width,
        "height": total_height,
        "offsets": offsets,
        "column_widths": widths,
        "row_heights": heights,
        "row_tops": y_tops,
        "seam_x": x_positions[1:],
        "seam_y": sorted(total_height - y + gap for y in y_tops[1:]),
    }


def crop_at_shared_edges(margins, row, column, occupied):
    """Apply source crop only on the side adjoining a real page."""
    neighbors = {
        "left": (row, column - 1),
        "right": (row, column + 1),
        "top": (row - 1, column),
        "bottom": (row + 1, column),
    }
    return {side: margins[side] if cell in occupied else 0 for side, cell in neighbors.items()}
