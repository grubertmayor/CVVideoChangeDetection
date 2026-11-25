minBlobDistance = 8

def drawBlobs(frame, blobs):
    frame = frame.blankCopy().Gray2RGB()
    for blob in blobs: frame = blob.drawRect(frame, (100,255,100))
    return frame

def extractBlobs(frame, blobs):
    blobs.clear()
    blobs.extend(frame.extractBlobs(minDistance=minBlobDistance))
    for i in range(len(blobs)):
        blobs[i].id = i
    data.nblobs = len(blobs)
    return frame

pipe = [
    lambda f: extractBlobs(f, blobs),
    lambda f: drawBlobs(f, blobs)                   # draw blobs in the frame
]
