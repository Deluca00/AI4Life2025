import cv2
import numpy as np
import tflite_runtime.interpreter as tflite

# ======== ĐƯỜNG DẪN MÔ HÌNH TFLITE ========
MODEL_PATH = "ModelAI/BestModel_Weighted.tflite"  # sửa theo đường dẫn mô hình của bạn

# ======== DANH SÁCH CÁC LỚP ========
class_names = ['thuocbinhthuong', 'thuocmo', 'thuocmop']  # sửa theo dataset bạn train

# ======== HÀM NHẬN DIỆN TRẠNG THÁI ========
def detect_status(frame):
    """
    Nhận frame (numpy array), trả về (label, confidence)
    Tạo interpreter mới mỗi lần gọi để tránh xung đột thread.
    """
    interpreter = tflite.Interpreter(model_path=MODEL_PATH)
    interpreter.allocate_tensors()
    input_details = interpreter.get_input_details()
    output_details = interpreter.get_output_details()

    img = cv2.resize(frame, (224, 224))
    img = np.expand_dims(img, axis=0).astype(np.float32)
    img = img / 255.0

    interpreter.set_tensor(input_details[0]['index'], img)
    interpreter.invoke()
    preds = interpreter.get_tensor(output_details[0]['index'])[0]

    label = class_names[np.argmax(preds)]
    conf = np.max(preds)
    return label, conf

# Nếu chạy trực tiếp file này thì test với camera
if __name__ == "__main__":
    cam = cv2.VideoCapture('/dev/video2')

    if not cam.isOpened():
        print("❌ Không thể mở camera!")
        exit()

    ret, frame = cam.read()
    if ret:
        label, conf = detect_status(frame)
        print(f"Result: {label} ({conf*100:.2f}%)")
        cv2.imshow("Frame", frame)
        cv2.waitKey(1000000)

    # cam.release()
    # cv2.destroyAllWindows()
