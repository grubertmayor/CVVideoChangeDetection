def applyBlobsMask(masked, blobs):
    for blob in blobs: masked = blob.drawRect(masked, (100,255,100))
    return masked

pipe = [
    lambda m: applyBlobsMask(m, blobs)      # apply the blob contour mask to the original frame
]
