import cv2


def overlap(rect1, rect2):
    return not (
        rect1[2] < rect2[0]
        or rect1[0] > rect2[2]
        or rect1[3] < rect2[1]
        or rect1[1] > rect2[3]
    )


class Blob:
    def __init__(self, contours):
        self.contours = contours
        bounds = [cv2.boundingRect(contour) for contour in contours]
        self.minX = min(x for x, _, _, _ in bounds)
        self.minY = min(y for _, y, _, _ in bounds)
        self.maxX = max(x + width for x, _, width, _ in bounds)
        self.maxY = max(y + height for _, y, _, height in bounds)
        self.width = self.maxX - self.minX
        self.height = self.maxY - self.minY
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
        return Blob([*self.contours, *blob.contours])
