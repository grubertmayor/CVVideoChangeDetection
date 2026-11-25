import cv2

url = "rtsp://rtsp.rtsplink.com/live/test?token=89038d5044f3d1b4c4414cea90bbe9213cc34393db472db3b03eb67826766325"

cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)

while True:
    ret, frame = cap.read()

    if not ret:
        break

    cv2.imshow("IP Camera", frame)

    if cv2.waitKey(1) == 27:
        break

cap.release()
cv2.destroyAllWindows()