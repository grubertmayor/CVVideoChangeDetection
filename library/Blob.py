import cv2
import numpy as np


_KERNEL_CACHE = {}


def _dilation_kernel(distance):
    kernel = _KERNEL_CACHE.get(distance)
    if kernel is None:
        kernel = cv2.getStructuringElement(
            cv2.MORPH_ELLIPSE, (distance, distance)
        )
        _KERNEL_CACHE[distance] = kernel
    return kernel


def overlap(rect1, rect2):
    return not (
        rect1[2] < rect2[0]
        or rect1[0] > rect2[2]
        or rect1[3] < rect2[1]
        or rect1[1] > rect2[3]
    )


def _make_blob(area, x0, x1, y0, y1, fill):
    """Build a blob from mask-derived values without recomputing geometry."""
    blob = object.__new__(Blob)
    blob.contours = []
    blob.minX = x0
    blob.minY = y0
    blob.maxX = x1
    blob.maxY = y1
    blob.width = x1 - x0
    blob.height = y1 - y0
    blob.area = area
    blob.fill = fill
    blob.id = 0
    return blob


def extract_blobs(mask, min_distance=8, min_area=None, contours=None):
    """Extract blobs from a mask and merge components near each other.

    ``min_distance`` is the diameter of an elliptical dilation kernel used
    only to decide connectivity.  The returned boxes, areas and fill ratios
    always come from the original mask pixels, never from the dilated image.
    ``min_distance <= 0`` disables merging entirely.  Callers that need exact
    contour outlines can pass the result of ``cv2.findContours(mask, ...)``;
    otherwise ``Blob.contours`` is left empty because the hot path only uses
    boxes, areas and fill ratios.
    """
    if mask is None or getattr(mask, 'size', 0) == 0:
        return []

    min_distance = max(0, int(min_distance))
    if min_distance > 0:
        connectivity = cv2.dilate(mask, _dilation_kernel(min_distance))
    else:
        connectivity = mask

    # Only the dilated labels are needed for connectivity; its statistics are
    # deliberately unused so no dilated geometry can leak into the result.
    component_count, labels = cv2.connectedComponents(connectivity, 8)
    original_count, _, original_stats, _ = cv2.connectedComponentsWithStats(
        mask, 8
    )
    if original_count <= 1:
        return []

    # The top-left pixel reported by connectedComponentsWithStats is always
    # part of its component, so it is a safe representative for mapping the
    # original fragments onto the dilated connectivity labels.
    original_ids = np.arange(1, original_count)
    left = original_stats[original_ids, cv2.CC_STAT_LEFT]
    top = original_stats[original_ids, cv2.CC_STAT_TOP]
    right = left + original_stats[original_ids, cv2.CC_STAT_WIDTH]
    bottom = top + original_stats[original_ids, cv2.CC_STAT_HEIGHT]
    groups = labels[top, left]
    areas = np.bincount(
        groups,
        weights=original_stats[original_ids, cv2.CC_STAT_AREA],
        minlength=component_count,
    ).astype(np.int32)

    active = np.nonzero(areas)[0]
    if min_area is not None and active.size:
        active = active[areas[active] >= int(min_area)]
    if active.size == 0:
        return []

    min_x = np.full(component_count, mask.shape[1], dtype=np.int32)
    max_x = np.zeros(component_count, dtype=np.int32)
    min_y = np.full(component_count, mask.shape[0], dtype=np.int32)
    max_y = np.zeros(component_count, dtype=np.int32)
    order = np.argsort(groups, kind='stable')
    ordered_groups = groups[order]
    starts = np.r_[0, np.nonzero(np.diff(ordered_groups))[0] + 1]
    keys = ordered_groups[starts]
    min_x[keys] = np.minimum.reduceat(left[order], starts)
    max_x[keys] = np.maximum.reduceat(right[order], starts)
    min_y[keys] = np.minimum.reduceat(top[order], starts)
    max_y[keys] = np.maximum.reduceat(bottom[order], starts)

    x0 = min_x[active]
    x1 = max_x[active]
    y0 = min_y[active]
    y1 = max_y[active]
    blob_areas = areas[active]
    widths = x1 - x0
    heights = y1 - y0
    box_areas = widths * heights
    fills = np.divide(
        blob_areas,
        box_areas,
        out=np.zeros(blob_areas.size, dtype=np.float64),
        where=box_areas > 0,
    )

    blob_order = np.lexsort((x0, y0))
    x0 = x0[blob_order].tolist()
    x1 = x1[blob_order].tolist()
    y0 = y0[blob_order].tolist()
    y1 = y1[blob_order].tolist()
    blob_areas = blob_areas[blob_order].tolist()
    fills = fills[blob_order].tolist()
    group_ids = active[blob_order].tolist()

    contour_groups = None
    if contours is not None:
        contour_groups = {}
        for contour in contours:
            point = contour[0][0]
            label = int(labels[int(point[1]), int(point[0])])
            if label > 0:
                contour_groups.setdefault(label, []).append(contour)

    blobs = []
    for index, (area, start_x, end_x, start_y, end_y, fill) in enumerate(zip(
        blob_areas, x0, x1, y0, y1, fills
    )):
        blob = _make_blob(area, start_x, end_x, start_y, end_y, fill)
        if contour_groups:
            blob.contours = contour_groups.get(group_ids[index], [])
        blob.id = index
        blobs.append(blob)
    return blobs


class Blob:
    __slots__ = (
        'contours', 'minX', 'minY', 'maxX', 'maxY',
        'width', 'height', 'area', 'fill', 'id',
    )

    @classmethod
    def _with_stats(
        cls, contours, minX, minY, maxX, maxY, width, height, area, fill
    ):
        """Build a blob when the mask already supplied its exact geometry."""
        blob = object.__new__(cls)
        blob.contours = contours
        blob.minX = minX
        blob.minY = minY
        blob.maxX = maxX
        blob.maxY = maxY
        blob.width = width
        blob.height = height
        blob.area = area
        blob.fill = fill
        blob.id = 0
        return blob

    def __init__(self, contours):
        self.contours = list(contours)
        bounds = [cv2.boundingRect(contour) for contour in self.contours]
        self.minX = min(x for x, _, _, _ in bounds)
        self.minY = min(y for _, y, _, _ in bounds)
        self.maxX = max(x + width for x, _, width, _ in bounds)
        self.maxY = max(y + height for _, y, _, height in bounds)
        self.width = self.maxX - self.minX
        self.height = self.maxY - self.minY
        # Legacy callers that construct a Blob directly have no source mask;
        # extract_blobs() replaces these with exact original-pixel counts.
        contour_area = sum(float(cv2.contourArea(c)) for c in self.contours)
        self.area = max(0, int(round(contour_area)))
        box_area = self.width * self.height
        self.fill = self.area / float(box_area) if box_area > 0 else 0.0
        self.id = 0

    def drawRect(self, image, color=(100, 255, 100), thickness=1):
        return image.rect(
            (self.minX, self.minY),
            (self.maxX, self.maxY),
            color,
            thickness,
        )

    def minimalRectangle(self, minDistance):
        return (
            self.minX - minDistance,
            self.minY - minDistance,
            self.maxX + minDistance,
            self.maxY + minDistance,
        )

    def minimalDistance(self, blob, minDistance):
        return overlap(
            self.minimalRectangle(minDistance),
            blob.minimalRectangle(minDistance),
        )

    def join(self, blob):
        joined = Blob([*self.contours, *blob.contours])
        joined.area = self.area + blob.area
        box_area = joined.width * joined.height
        joined.fill = joined.area / float(box_area) if box_area > 0 else 0.0
        return joined
