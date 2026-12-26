"""Reconstruct native PDF clip contours from compact MuPDF path items."""
from .pdf_fill_geometry import fill_area


_MAX_CLIP_EDGES = 1024


def rotated_area(area, rotation):
    if rotation is None or area.is_empty:
        return area
    from shapely.affinity import affine_transform
    a, b, c, d, e, f = rotation
    return affine_transform(area, (a, c, b, d, e, f))


def _clip_contour(scope, rotation, fitz):
    items = scope.get('items', ())
    if len(items) == 1 and items[0][0] == 're':
        return None
    if not items:
        raise ValueError('unsupported clip contour')
    area = fill_area(scope, fitz, precise=True, limit=_MAX_CLIP_EDGES)
    return rotated_area(area, rotation)
