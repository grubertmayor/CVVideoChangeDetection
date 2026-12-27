import cv2
import numpy as np


_KERNEL_CACHE = {}
_FEW = 24                          # up to so many blobs one box after another is faster than sorting all pixels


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
    blob.light = None
    blob.small = False
    return blob


def _few_blobs(mask, connectivity, min_area):
    """The blobs when there are few of them (every usual frame), else None: then the pixels are sorted."""
    count, labels = cv2.connectedComponents(connectivity, connectivity=8, ltype=cv2.CV_16U)
    if count > 65535:
        return None
    areas = cv2.calcHist([labels], [0], mask, [count], [0, count])[:, 0].astype(np.int32)
    areas[0] = 0
    active = np.flatnonzero(areas >= max(1, int(min_area or 0)))
    if len(active) > _FEW:
        return None
    boxes = []
    for number in active.tolist():
        x, y, w, h = cv2.boundingRect(cv2.bitwise_and(cv2.inRange(labels, number, number), mask))
        boxes.append((y, x, w, h, int(areas[number])))
    blobs = []
    for y, x, w, h, area in sorted(boxes, key=lambda box: box[:2]):
        blob = _make_blob(area, x, x + w, y, y + h, area / (w * h))
        blob.id = len(blobs)
        blobs.append(blob)
    return blobs


def with_lone_small(blobs, min_area, distance, box_limit):
    """The blobs from ``min_area`` px on; behind them, marked ``small``, the smaller ones that stand alone: in a box below
    ``box_limit`` px², none of the others nearer than ``distance``. A scrap next to something larger is a part of it (S16 S)."""
    kept = [blob for blob in blobs if blob.area >= min_area]
    lone = [blob for blob in blobs if blob.area < min_area and blob.width * blob.height < box_limit
            and not any(blob.minX < other.maxX + distance and blob.maxX > other.minX - distance
                        and blob.minY < other.maxY + distance and blob.maxY > other.minY - distance for other in kept)]
    for blob in lone:
        blob.small = True
    return kept + lone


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

    if contours is None and mask.dtype == np.uint8 and mask.ndim == 2:
        blobs = _few_blobs(mask, connectivity, min_area)
        if blobs is not None:
            return blobs

    # Only the dilated labels are needed for connectivity; its statistics are
    # deliberately unused so no dilated geometry can leak into the result.
    component_count, labels = cv2.connectedComponents(connectivity, 8)
    points = cv2.findNonZero(mask)
    if points is None:
        return []
    # OpenCV 4 returns Nx1x2, OpenCV 5 returns Nx2.
    points = points.reshape(-1, 2)
    x = points[:, 0]
    y = points[:, 1]
    groups = labels[y, x]
    areas = np.bincount(groups, minlength=component_count).astype(np.int32)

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
    min_x[keys] = np.minimum.reduceat(x[order], starts)
    max_x[keys] = np.maximum.reduceat(x[order], starts)
    min_y[keys] = np.minimum.reduceat(y[order], starts)
    max_y[keys] = np.maximum.reduceat(y[order], starts)

    # Reduceat returns inclusive pixel coordinates; the Blob box convention is
    # exclusive on the right and bottom edges.
    x0 = min_x[active]
    x1 = max_x[active] + 1
    y0 = min_y[active]
    y1 = max_y[active] + 1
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
        'width', 'height', 'area', 'fill', 'id', 'light', 'small',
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
        blob.light = None
        blob.small = False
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
        self.light = None         # share that is only sun or shadow (shadow_filter), None: not known
        self.small = False        # below the usual limit of the area, let in because it stands alone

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
