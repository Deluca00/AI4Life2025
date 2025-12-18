from flask import Flask, Response, render_template,request, redirect, url_for, session, jsonify, send_file, send_from_directory
import asyncio
import websockets
import pathlib
import io
import datetime 
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
import cv2
import threading
import time
import numpy as np
import base64
from pyzbar.pyzbar import decode
from database import get_connection, init_db
from collections import defaultdict
import warnings 
import os
import serial
from collections import deque
from AI_dectect_package import detect_status
import firebase_admin
from firebase_admin import credentials, db
import ssl
from picamera2 import Picamera2


app = Flask(__name__)
app.secret_key = "supersecretkey" 
app.config['MAX_CONTENT_LENGTH'] = 30 * 1024 * 1024  # 30 MB

# Configuration from environment variables
AI_SERVER_IP = os.getenv("AI_SERVER_IP", "127.0.0.1")
AI_SERVER_PORT = os.getenv("AI_SERVER_PORT", "8000")
AI_SERVER_WS_URL = f"ws://{AI_SERVER_IP}:{AI_SERVER_PORT}/ws"

init_db()
###############################################################################
# CẤU HÌNH NGUỒN CAMERA
# - Có thể là chỉ số webcam (0,1,2,3) hoặc URL RTSP/HTTP.
# - Ví dụ thay bằng rtsp/HTTP: "rtsp://user:pass@192.168.1.10/stream1"
###############################################################################
# CAMERA_SOURCES = [
#     {"type": "usb", "index": 10},   # /dev/video0
#     {"type": "usb", "index": 8},   # /dev/video1
#     {"type": "csi", "index": 19},  # Pi Camera
#     # {"type": "usb", "index": 6}  # Pi Camera
# ]

CAMERA_SOURCES = []


# Nếu bạn chỉ có 1-2 webcam, có thể tạm copy nguồn:
# CAMERA_SOURCES = [0, 0, 0, 0]

###############################################################################
# LỚP QUẢN LÝ CAMERA: mở cv2.VideoCapture và chạy thread đọc khung hình
###############################################################################
class CameraStream:
    def __init__(self, src, cam_name="cam"):
        self.cam_name = cam_name
        self.running = False
        self.frame = None
        self.lock = threading.Lock()

        if isinstance(src, dict):
            if src["type"] == "usb":
                self.src = int(src["index"])
            elif src["type"] == "csi":
                self.src = int(src["index"])
            elif src["type"] == "ip":
                self.src = src["url"]
            else:
                raise ValueError("❌ Unknown camera type")
        else:
            self.src = src

        # mở camera
        self.cap = cv2.VideoCapture(self.src)
        if not self.cap.isOpened():
            print(f"❌ Không mở được camera: {self.src}")

    def start(self):
        if self.running:
            return
        if not self.cap.isOpened():
            # thử mở lại
            self.cap.release()
            self.cap = cv2.VideoCapture(self.src)

        self.running = True
        self.thread = threading.Thread(target=self.update, name=f"Reader-{self.cam_name}", daemon=True)
        self.thread.start()

    def update(self):
        # vòng lặp đọc khung
        while self.running:
            ok, frame = self.cap.read()
            if not ok:
                # chờ một chút rồi thử lại (đặc biệt với RTSP)
                time.sleep(0.2)
                # thử reopen
                self.cap.release()
                self.cap = cv2.VideoCapture(self.src)
                continue

            # (Tuỳ chọn) xử lý ảnh, vẽ overlay...
            # cv2.putText(frame, self.cam_name, (10,30), cv2.FONT_HERSHEY_SIMPLEX, 1, (0,255,0), 2)
            

            with self.lock:
                self.frame = frame

        # khi dừng
        self.cap.release()

    def get_jpeg(self):
        # Lấy frame hiện tại và mã hoá JPEG
        with self.lock:
            frame = None if self.frame is None else self.frame.copy()
        if frame is None:
            return None
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if not ok:
            return None
        return buf.tobytes()

    def stop(self):
        self.running = False
        # không join ở đây để không block shutdown
        # stream vẫn có thể chạy xuyên suốt nếu bạn không gọi stop()
###############################################################################
# 3. CLASS CAMERA CHO CSI (Dùng Picamera2 - CHUYÊN DỤNG CHO AI)
###############################################################################
try:
    from picamera2 import Picamera2
    HAS_PICAMERA2 = True
except ImportError:
    print("⚠️ Lỗi: Chưa cài thư viện picamera2!")
    HAS_PICAMERA2 = False
class CsiCameraStream:
    def __init__(self, cam_name="CSI AI Cam"):
        self.cam_name = cam_name
        self.running = False
        self.frame = None
        self.lock = threading.Lock()
        
        # --- CẤU HÌNH CẮT ẢNH ---
        self.ZOOM_FACTOR = 0.8
        self.OFFSET_X = 200
        self.OFFSET_Y = 0

        if not HAS_PICAMERA2:
            raise RuntimeError("Cần Picamera2 để chạy Camera CSI")

        self.picam2 = Picamera2()
        
        # Cấu hình độ phân giải
        config = self.picam2.create_preview_configuration(main={"size": (2304, 1296), "format": "BGR888"})
        self.picam2.configure(config)
        self.picam2.start()

        # --- CẤU HÌNH PHẦN CỨNG AN TOÀN (Safe Tuning) ---
        # Chúng ta sẽ set từng cái một, nếu cái nào lỗi thì bỏ qua, không để sập app
        
        # 1. Giảm nhiễu (Noise Reduction)
        try:
            self.picam2.set_controls({"NoiseReductionMode": 2})
            print(f"[{cam_name}] Đã bật khử nhiễu.")
        except Exception:
            print(f"[{cam_name}] Camera không hỗ trợ NoiseReductionMode (Bỏ qua).")

        # 2. Độ nét (Sharpness)
        try:
            self.picam2.set_controls({"Sharpness": 1.5})
            print(f"[{cam_name}] Đã tăng độ nét.")
        except Exception:
            print(f"[{cam_name}] Camera không hỗ trợ Sharpness (Bỏ qua).")

        # 3. Auto Focus (Chỉ cam xịn mới có)
        try:
            self.picam2.set_controls({"AfMode": 2})
        except Exception:
            pass # Lỗi thì thôi, dùng tiêu cự cố định

        # LƯU Ý: Đã bỏ Hflip/Vflip ở đây vì driver không hỗ trợ.
        # Chúng ta sẽ lật bằng OpenCV ở hàm update().

    def start(self):
        if self.running: return
        self.running = True
        threading.Thread(target=self.update, daemon=True, name=f"Thread-{self.cam_name}").start()

    def update(self):
        while self.running:
            try:
                # 1. Chụp ảnh thô
                frame = self.picam2.capture_array()
                
                # 2. Xử lý ảnh: Lật 180 độ bằng phần mềm (Thay thế cho Hflip/Vflip phần cứng)
                # Nếu ảnh bị ngược, hãy đổi -1 thành 0, 1 hoặc bỏ dòng này
                frame = cv2.flip(frame, -1) 

                h, w, _ = frame.shape
                
                # 3. Tính toán cắt (Crop)
                crop_size = int(min(h, w) * self.ZOOM_FACTOR)
                center_x = w // 2; center_y = h // 2
                start_x = max(0, min((center_x - (crop_size // 2)) + self.OFFSET_X, w - crop_size))
                start_y = max(0, min((center_y - (crop_size // 2)) + self.OFFSET_Y, h - crop_size))
                
                cropped = frame[start_y : start_y+crop_size, start_x : start_x+crop_size]
                
                if cropped.size > 0:
                    # 4. Làm nét ảnh bằng phần mềm (Unsharp Mask)
                    # Vì phần cứng có thể không hỗ trợ Sharpness nên ta làm ở đây cho chắc
                    gaussian = cv2.GaussianBlur(cropped, (0, 0), 3.0)
                    sharp_frame = cv2.addWeighted(cropped, 1.5, gaussian, -0.5, 0)

                    # Lưu vào biến chung (ĐÂY LÀ ẢNH ĐẸP ĐỂ AI DÙNG)
                    with self.lock:
                        self.frame = sharp_frame
                
            except Exception as e:
                # print(f"Lỗi đọc CSI: {e}")
                pass
            # Không sleep để max tốc độ

    def get_jpeg(self):
        with self.lock:
            if self.frame is None: return None
            # Resize nhỏ cho web xem đỡ lag (AI vẫn dùng ảnh gốc nét)
            web_frame = cv2.resize(self.frame, (640, 640))
        
        ok, buf = cv2.imencode(".jpg", web_frame)
        return buf.tobytes() if ok else None

    def stop(self):
        self.running = False
        self.picam2.stop()
# Khởi tạo 4 camera
streams = []
ai_camera_ref = None # Biến riêng để lưu camera CSI cho AI

for idx, conf in enumerate(CAMERA_SOURCES, start=1):
    if conf["type"] == "csi":
        # Khởi tạo CSI Camera
        csi_cam = CsiCameraStream(cam_name=f"Camera {idx} (CSI)")
        streams.append(csi_cam)
        ai_camera_ref = csi_cam # Gán vào biến riêng cho AI dùng
        print(f"--> [INIT] Camera {idx} là CSI (Dành cho AI)")
    else:
        # Khởi tạo USB Camera
        usb_cam = CameraStream(conf["index"], cam_name=f"Camera {idx} (USB)")
        streams.append(usb_cam)
        print(f"--> [INIT] Camera {idx} là USB")

# Khởi động TẤT CẢ camera ngay từ đầu (chạy nền)
for s in streams:
    s.start()


###############################################################################
# ROUTES
###############################################################################

@app.route("/")
def root():
    # Nếu chưa login → render login.html
    if "uid" not in session:
        return render_template("login.html")
    return redirect(url_for("dashboard"))

# Users demo (có thể thay bằng bảng users sau này)
USERS = {
    "admin@test.com": {"password": "123456", "role": "admin"},
    "staff@test.com": {"password": "123456", "role": "staff"},
}


@app.route("/login", methods=["POST"])
def login():
    email = request.form.get("email")
    password = request.form.get("password")
    user = USERS.get(email)
    if user and user["password"] == password:
        session["uid"] = email
        session["role"] = user["role"]  # <-- lưu role
        return redirect(url_for("dashboard"))
    return render_template("login.html", error="Sai tài khoản hoặc mật khẩu")



@app.route("/dashboard")
def dashboard():
    if "uid" not in session:
        return redirect(url_for("root"))
    cameras = [
        {"id": 1, "name": "Camera 1: Cổng trước"},
        {"id": 2, "name": "Camera 2: Cổng sau"},
        {"id": 3, "name": "Camera 3: Nhà kho"},
        {"id": 4, "name": "Camera 4: Văn phòng"},
    ]
    return render_template("index.html", cameras=cameras,role=session.get("role"))
# @app.route("/nhapthuoc")
# def nhapthuoc():
#     if "uid" not in session:   # bắt buộc login
#         return redirect(url_for("root"))
#     return render_template("nhapthuoc.html")
@app.route("/scan_barcode", methods=["POST"])
def scan_barcode():
    if "uid" not in session:  # Ensure the user is logged in
        return redirect(url_for("root"))

    if "image" not in request.files:  # Ensure an image is uploaded
        return "No image uploaded", 400

    # Get the uploaded image
    file = request.files['image']
    data = file.read()

    # Save the image for debugging (optional)
    with open("debug_upload.jpg", "wb") as f:
        f.write(data)

    # Decode the image
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)

    if img is None:
        return "Invalid or empty image", 400

    scanned_barcodes = set()

    # ===== Xử lý ảnh để quét barcode =====
    # 1. Chuyển ảnh sang màu xám
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

    # 2. Làm sắc nét ảnh
    kernel = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]])
    sharpened = cv2.filter2D(gray, -1, kernel)

    # 3. Giảm nhiễu nhẹ
    denoised = cv2.GaussianBlur(sharpened, (3, 3), 0)

    # 4. Phân ngưỡng thích nghi để làm nổi bật barcode
    thresh = cv2.adaptiveThreshold(denoised, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                   cv2.THRESH_BINARY, 11, 2)

    # 5. Quét barcode từ cả ảnh gốc và ảnh đã xử lý
    barcodes = decode(denoised) + decode(thresh)

    # Kiểm tra nếu có mã vạch được phát hiện
    barcode_data = ""
    if barcodes:
        for barcode in barcodes:
            (x, y, w, h) = barcode.rect
            barcode_data = barcode.data.decode("utf-8")
            cv2.rectangle(img, (x, y), (x + w, y + h), (0, 255, 0), 2)
            cv2.putText(img, barcode_data, (x, y - 10), 
                        cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 2)

            if barcode_data not in scanned_barcodes:
                print(f"Đã quét: {barcode_data}")
                scanned_barcodes.add(barcode_data)
    else:
        print("No barcode detected in this image")

    # Redirect về trang nhập thuốc với dữ liệu barcode
    return redirect(url_for("nhapthuoc", barcode=barcode_data))

@app.route("/get_trays", methods=["GET"])
def get_trays():
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT * FROM trays ORDER BY id ASC")
    rows = c.fetchall()
    conn.close()

    trays = [dict(row) for row in rows]
    return {"trays": trays}


# --- ĐÂY LÀ CLASS MỚI DÀNH RIÊNG CHO CAMERA CSI (PI 5) ---

# --- Tham số xác nhận ---
REQUIRED_COUNT = 2       # cần đọc 5 lần trong cửa sổ thời gian
TIME_WINDOW = 0.5        # trong 0.5 giây
REQUIRED_FRAMES = 3     # hoặc 3 frame liên tiếp

# Chặn cảnh báo từ thư viện zbar
warnings.filterwarnings("ignore", category=UserWarning, message=".*zbar.*")

# Tiến hành các bước giải mã mã vạch như bình thường

@app.route("/check_firebase")
def check_firebase():
    try:
        ref = db.reference("/")
        ref.child("test_connection").set({"time": str(datetime.datetime.now())})
        data = ref.child("test_connection").get()
        return jsonify({"success": True, "data": data})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})
# Khởi tạo Firebase Admin SDK
FIREBASE_JSON = "iotclhn-firebase-adminsdk-fbsvc-ef1423e64f.json"  # Đổi thành đường dẫn file JSON của bạn
FIREBASE_DB_URL = "https://iotclhn-default-rtdb.firebaseio.com/"
if not firebase_admin._apps:
    cred = credentials.Certificate(FIREBASE_JSON)
    firebase_admin.initialize_app(cred, {
        'databaseURL': FIREBASE_DB_URL
    })

DEBUG_DIR = "debug_frames"
os.makedirs(DEBUG_DIR, exist_ok=True)

previous_frame = None  # lưu frame trước đó để so sánh

import collections
def get_best_prediction(stream_obj, num_frames=5, delay_between_frames=0.05):
    """
    Phiên bản nâng cấp: Có điều chỉnh độ nhạy cho thuocmop
    """
    results = [] 
    
    print(f"[AI] Bắt đầu soi từ {stream_obj.cam_name}...")
    
    for i in range(num_frames):
        frame = None
        with stream_obj.lock:
            if stream_obj.frame is not None:
                frame = stream_obj.frame.copy()
        
        if frame is None:
            time.sleep(0.01)
            continue
            
        try:
            img_224 = cv2.resize(frame, (224, 224))
            label, conf = detect_status(img_224)
            
            # --- LOGIC ĐIỀU CHỈNH ĐỘ NHẠY ---
            # Nếu là thuocmop, ta yêu cầu độ tin cậy cao hơn bình thường
            # để tránh bắt nhầm những hộp chỉ hơi méo xíu
            if label == "thuocmop":
                if conf < 0.75: # Nếu dưới 75% thì coi như bình thường (bỏ qua frame này hoặc đổi nhãn)
                    print(f"  > Frame {i}: thuocmop ({conf*100:.1f}%) -> Hơi nhẹ, coi như skip")
                    continue 
            
            # Chốt nhanh nếu quá rõ ràng
            if conf > 0.90: # Tăng ngưỡng chốt nhanh lên 90% cho chắc
                print(f"  ⚡ Chốt nhanh: {label} ({conf*100:.1f}%)")
                return label, conf
            
            if conf > 0.5:
                results.append((label, conf))
            
            time.sleep(delay_between_frames)
        except Exception as e:
            pass
            
    if not results: return "unknown", 0.0
    
    # Tổng hợp kết quả
    labels_only = [r[0] for r in results]
    counter = collections.Counter(labels_only)
    best_label, count = counter.most_common(1)[0]
    
    # Tính điểm trung bình
    total_score = sum(r[1] for r in results if r[0] == best_label)
    avg_score = total_score / count
    
    print(f"[VOTING] Kết quả: {best_label} (Trung bình: {avg_score*100:.1f}%)")
    return best_label, avg_score
def firebase_status_listener():
    global ai_status, pending_q, ai_camera_ref
    
    # KẾT NỐI VỚI FIREBASE
    ref_status = db.reference("/conveyor/status")
    
    # QUAN TRỌNG: Sử dụng đúng Camera CSI đã được đánh dấu lúc khởi tạo
    # Nếu không tìm thấy, dùng tạm streams[2] (nhưng tốt nhất là dùng ai_camera_ref)
    target_cam = ai_camera_ref if ai_camera_ref else streams[10]
    
    # Đảm bảo camera đã bật
    target_cam.start() 
    
    print(f"[FIREBASE] Đang lắng nghe lệnh TAKE trên camera: {target_cam.cam_name}")

    while True:
        try:
            status = ref_status.get()
            if status == "TAKE":
                print("\n[FIREBASE] status=TAKE → Bắt đầu quy trình Voting với Camera CSI")
                
                # 1. Gọi hàm Voting để nhận diện (Dùng ảnh từ target_cam - tức là CSI)
                final_label, score = get_best_prediction(target_cam, num_frames=5, delay_between_frames=0.05)
                # --- LOGIC XỬ LÝ MỀM DẺO CHO THUỐC MÓP ---
                if final_label == "thuocmop" and score < 0.8:
                    print(f"[LOGIC] Thuốc móp nhưng điểm thấp ({score*100:.1f}%) -> Châm chước thành Bình thường")
                    final_label = "thuocbinhthuong"
                # 2. LƯU ẢNH DEBUG TỪ ĐÚNG CAMERA CSI
                # Lấy frame hiện tại từ target_cam (đã được crop, flip, sharpen ở class CsiCameraStream)
                with target_cam.lock:
                    if target_cam.frame is not None:
                        # Lưu ảnh lại để kiểm tra xem AI nhìn thấy gì
                        save_debug_frame(target_cam.frame, prefix=f"CSI_{final_label}({score*100:.1f}%)")
                        print(f"[DEBUG] Đã lưu ảnh từ CSI: CSI_{final_label}")

                # 3. XỬ LÝ LOGIC KẾT QUẢ
                if final_label in ["thuocmo", "thuocmop", "thuocbinhthuong"] and not pending_q:
                        # Nếu thuốc hỏng -> Bắn tín hiệu ngay
                        print("[LOGIC] Phát hiện lỗi. Gửi UART HONG.")
                        send_uart_signal("mode hong", None)
                
                elif final_label == "unknown":
                    print("[LOGIC] Không nhận diện được gì rõ ràng")
                    send_uart_signal("mode hong", None)
                
                # Cập nhật trạng thái và reset Firebase
                ai_status = final_label
                ref_status.set("UNTAKE")
                
        except Exception as e:
            print("[ERROR FIREBASE]", e)
            time.sleep(1)
        
        time.sleep(0.1)
# Khởi động thread kiểm tra trạng thái Firebase khi chạy app
# (moved below so send_uart_signal is defined before listener may call it)
threading.Thread(target=firebase_status_listener, daemon=True).start()

# Thread lắng nghe UART từ vi điều khiển khác (ví dụ COM4)
uart_check_q = deque()     # queue chứa các dòng uart_check
uart_lock = threading.Lock()

# def uart_listener_check(port='/dev/ttyACM0', baud=115200):
#     ser = serial.Serial(port, baud, timeout=1)
#     try:
#         while True:
#             line = ser.readline()
#             if not line:
#                 continue
#             data = line.decode(errors='ignore').strip()
#             if data:
#                 print(f"[UART IN] {data}")
#                 with uart_lock:
#                     uart_check_q.append(data)   # append vào queue
#     finally:
#         ser.close() 


def consume_latest_uart_check():
    """Lấy ra 1 dòng UART check (FIFO). Trả về None nếu rỗng"""
    global uart_check_q
    with uart_lock:
        if uart_check_q:
            return uart_check_q.popleft()
        else:
            return None
        

# Khởi động thread UART listener khi chạy app
import threading
# threading.Thread(target=uart_listener_check, daemon=True).start()



# ser_acm0 = serial.Serial('/dev/ttyACM0', 115200, timeout=1)
def send_uart_signal(signal, coords):
    global ser_acm0
    signal = signal.lower()

    if signal == "mode import" and coords:
        try:
            ser_acm0.write(b"MODE IMPORT\r\n")
            ser_acm0.write(b"Y42\r\n")
            msg = f"X{coords[0]}Y{coords[1]}Z{coords[2]}\r\n"
            ser_acm0.write(msg.encode())
            ser_acm0.flush()
            print(f"[UART OUT] MODE IMPORT + {msg.strip()}")
        except Exception as e:
            print(f"[UART ERROR] Failed to send MODE IMPORT: {e}")

    elif signal == "mode hong":
        try:
            ser_acm0.write(b"MODE HONG\r\n")
            ser_acm0.flush()
            print("[UART OUT] MODE HONG")
        except Exception as e:
            print(f"[UART ERROR] Failed to send MODE HONG: {e}")

    elif signal == "mode export" and coords:
        try:
            ser_acm0.write(b"MODE EXPORT\r\n")
            msg = f"X{coords[0]}Y{coords[1]}Z{coords[2]}\r\n"
            ser_acm0.write(msg.encode())
            ser_acm0.flush()
            print(f"[UART OUT] MODE EXPORT + {msg.strip()}")
        except Exception as e:
            print(f"[UART ERROR] Failed to send MODE EXPORT: {e}")
    else:
        try:
            msg = f"{signal}\r\n"
            ser_acm0.write(msg.encode())
            ser_acm0.flush()
            print(f"[UART OUT] {msg.strip()}")
        except Exception as e:
            print(f"[UART ERROR] Failed to send '{signal}': {e}")

ai_status = None
paused_decode = False
uart_ready = False
pending_q = deque()
def gen_barcode_frames(cam_index: int):
    if cam_index < 0 or cam_index >= len(streams):
        return

    stream = streams[cam_index]
    stream.start()

    # --- Trạng thái cho stream này (mỗi camera độc lập) ---
    count_buffer      = defaultdict(int)
    start_time        = defaultdict(float)
    confirmed         = set()
    frame_seen_count  = defaultdict(int)
    last_seen_frame   = defaultdict(int)
    frame_idx         = 0

    # --- Gating logic ---
                     # dừng/cho phép decode (chỉ ảnh hưởng decode)
    uart_ready = False             # one-shot: cho phép xử lý 1 barcode trong pending_q
    last_uart_value = None         # giá trị gần nhất từ UART chính
    last_check_value = None        # giá trị gần nhất từ UART CHECK
                # item: {"code","cx","cy","cz"}

    try:
        while True:
            ok, frame = stream.cap.read()
            if not ok:
                break
            frame_idx += 1
            
            global paused_decode, pending_q

            # --- Đọc trạng thái AI từ Firebase ---
            global ai_status
            if ai_status == "thuocbinhthuong":
                paused_decode = True
                uart_ready = True
                print(f"[AI] 'binhthuong' → decode OFF, uart_ready={uart_ready}, pending_q={len(pending_q)}")
                # pending_q không bị clear
                conn = get_connection()
                c = conn.cursor()
                for item in pending_q:
                    code = item["code"]
                    c.execute("SELECT quantity FROM medicines WHERE code = ?", (code,))
                    row = c.fetchone()
                    if row:
                        try:
                            current_qty = int(row[0])
                        except ValueError:
                            current_qty = 0
                        new_qty = str(current_qty + 1)
                        c.execute("UPDATE medicines SET quantity = ? WHERE code = ?", (new_qty, code))
                conn.commit()
                conn.close()
                ai_status = None  # reset sau khi xử lý
            elif ai_status in ("thuocmo", "thuocmop") and pending_q:
                print("[AI] 'hong' → MODE HONG & TẮT decode")
                send_uart_signal("mode hong", None)
                pending_q.clear()
                paused_decode = True
                uart_ready = False
                # Xoá các trạng thái barcode nếu có
                if 'code' in locals() and code is not None:
                    count_buffer.pop(code, None)
                    frame_seen_count.pop(code, None)
                    last_seen_frame.pop(code, None)
                    start_time.pop(code, None)
                    last_uart_value = None
                # Luôn reset ai_status sau xử lý
                ai_status = None

            # 2) UART-CHECK chỉ bật/tắt decode thôi
            while True:
                value_ck = consume_latest_uart_check()
                if value_ck is None:
                    break   # hết dữ liệu thì thoát loop nhỏ

                print(f"[UART-CHECK] value_ck={value_ck}, last_check_value={last_check_value}")
                vck = value_ck.strip().lower()

                if vck == "ok":
                    paused_decode = False
                    print(f"[UART-CHECK] nhận được: {vck}, paused_decode={paused_decode}")

                last_check_value = vck
            # 3) Pending luôn được xử lý nếu uart_ready=True
            if uart_ready and pending_q:
                item = pending_q.popleft()
                cx, cy, cz = item["cx"], item["cy"], item["cz"]
                code = item["code"]
                print(f"[CAM {cam_index}] ▶ XỬ LÝ: {code} ({cx},{cy},{cz})")
                send_uart_signal("mode import", (cx, cy, cz))

                # reset state
                confirmed.discard(code)
                count_buffer.pop(code, None)
                frame_seen_count.pop(code, None)
                last_seen_frame.pop(code, None)
                start_time.pop(code, None)
                
                last_uart_value = None
                ai_status = None
                uart_ready = False    # one-shot xong thì tắt quyền

            # 4) Nếu đang pause decode → không decode, nhưng vẫn render frame
            if paused_decode:
                cv2.putText(frame, f"[CAM {cam_index}] DECODE OFF",
                            (20, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 255), 2)
                ok, buf = cv2.imencode(".jpg", frame)
                if ok:
                    yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + buf.tobytes() + b"\r\n")
                time.sleep(0.02)
                continue
            # 5) KHÔNG paused → Decode barcode
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            gray_eq = cv2.equalizeHist(gray)
            _, thresh = cv2.threshold(
                gray_eq, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU
            )
            versions = [("thresh", thresh), ("gray_eq", gray_eq), ("orig", frame)]
            seen_this_frame = set()
            results = []
            for _, img in versions:
                results = decode(img)
                if results:
                    break

            for bc in results:
                data = bc.data.decode("utf-8", errors="ignore").strip()
                if not data or data in seen_this_frame:
                    continue
                seen_this_frame.add(data)

                # đếm khung liên tiếp
                if last_seen_frame[data] == frame_idx - 1:
                    frame_seen_count[data] += 1
                else:
                    frame_seen_count[data] = 1
                last_seen_frame[data] = frame_idx

                now = time.time()
                if data not in confirmed:
                    if count_buffer[data] == 0:
                        start_time[data] = now
                        count_buffer[data] = 1
                    else:
                        if now - start_time[data] <= TIME_WINDOW:
                            count_buffer[data] += 1
                        else:
                            start_time[data] = now
                            count_buffer[data] = 1

                    just = (count_buffer[data] >= REQUIRED_COUNT) or \
                           (frame_seen_count[data] >= REQUIRED_FRAMES)
                    if just:
                        confirmed.add(data)
                        # truy vấn toạ độ khay
                        conn = get_connection()
                        c = conn.cursor()
                        c.execute("SELECT tray_id FROM medicines WHERE code = ?", (data,))
                        row = c.fetchone()
                        if row:
                            tray_id = row[0]
                            c.execute("SELECT x, y, z FROM trays WHERE id = ?", (tray_id,))
                            tray = c.fetchone()
                            if tray:
                                try:
                                    cx, cy, cz = tray["x"], tray["y"], tray["z"]
                                except Exception:
                                    cx, cy, cz = tray[0], tray[1], tray[2]
                            else:
                                cx = cy = cz = 0
                        else:
                            cx = cy = cz = 0
                        conn.close()

                        print(f"[CAM {cam_index}] ✅ XÁC NHẬN: {data} (x={cx}, y={cy}, z={cz})")
                        # Nếu AI đã báo 'hong' → xử lý ngay dưới dạng HONG
                        current_ai = ai_status
                        if current_ai == 'hong':
                            try:
                                send_uart_signal('mode hong', None)
                                print(f"[CAM {cam_index}] AI status=hong → sent MODE HONG for {data}")
                            except Exception as e:
                                print(f"[CAM {cam_index}] Failed to send MODE HONG: {e}")
                            # clear ai_status to avoid repeated hong actions
                            ai_status = None
                        else:
                            # Đưa vào hàng đợi, sẽ xử lý khi uart_ready=True
                            pending_q.append({"code": data, "cx": cx, "cy": cy, "cz": cz})
                            print(f"[CAM {cam_index}] pending_q length={len(pending_q)}")

                        color = (0, 165, 255)  # cam: đã confirm, đang pending
                        label = f"{data} ✓ (pending)"
                    else:
                        color = (0, 255, 255)  # vàng: đang đọc/đếm
                        label = f"{data}"
                else:
                    # đã confirm: hiển thị tuỳ pending/ready
                    if any(item["code"] == data for item in pending_q):
                        label = f"{data} ✓ (pending)"
                        color = (0, 165, 255)
                    elif uart_ready:
                        label = f"{data} ✓ (ready)"
                        color = (0, 255, 0)
                    else:
                        label = f"{data} ✓"
                        color = (0, 0, 255)

                # vẽ khung
                if bc.polygon and len(bc.polygon) >= 4:
                    pts = [(int(p.x), int(p.y)) for p in bc.polygon]
                    for i in range(len(pts)):
                        cv2.line(frame, pts[i], pts[(i + 1) % len(pts)], color, 2)
                    tx, ty = pts[0]
                else:
                    x, y, w, h = bc.rect
                    cv2.rectangle(frame, (x, y), (x + w, y + h), color, 2)
                    tx, ty = x, y - 10

                safe_label = label.encode('ascii', errors='ignore').decode('ascii')
                cv2.putText(frame, f"[CAM {cam_index}] {safe_label}",
                            (tx, max(20, ty - 10)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.8, color, 2)

            # 6) Stream MJPEG
            ok, buf = cv2.imencode(".jpg", frame)
            if not ok:
                continue
            part = (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + buf.tobytes() + b"\r\n")
            try:
                yield part
            except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError, GeneratorExit) as e:
                print(f"[STREAM] client disconnected or socket error in gen_barcode_frames: {e}")
                break

    finally:
        try:
            stream.cap.release()
        except Exception:
            pass

# Mỗi camera một feed: /barcode_feed/0 và /barcode_feed/1
@app.route("/barcode_feed/<int:cam_index>")
def barcode_feed(cam_index: int):
    return Response(gen_barcode_frames(cam_index),
                    mimetype="multipart/x-mixed-replace; boundary=frame")

@app.route("/nhapthuoc")
def nhapthuoc():
    barcode = request.args.get('barcode', '')
    return render_template('nhapthuoc.html', barcode=barcode, role=session.get("role"))

@app.route("/get_medicine/<code>", methods=["GET"])
def get_medicine(code):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT * FROM medicines WHERE code=?", (code,))
    row = c.fetchone()
    conn.close()
    if row:
        return {"exists": True, "medicine": dict(row)}
    return {"exists": False}

@app.route("/get_medicine_id/<int:med_id>", methods=["GET"])
def get_medicine_by_id(med_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT * FROM medicines WHERE id=?", (med_id,))
    row = c.fetchone()
    conn.close()
    if row:
        return jsonify({"success": True, "medicine": dict(row)})
    return jsonify({"success": False, "error": "Không tìm thấy thuốc"})

# API: Tìm kiếm thuốc theo tên
@app.route("/search_medicine", methods=["GET"])
def search_medicine():
    name = request.args.get("name", "").strip()
    if not name:
        return jsonify({"success": False, "error": "Thiếu tên thuốc"})
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT * FROM medicines WHERE name LIKE ?", (f"%{name}%",))
    rows = c.fetchall()
    conn.close()
    medicines = [dict(row) for row in rows]
    return jsonify({"success": True, "medicines": medicines})


@app.route("/save_medicine", methods=["POST"])
def save_medicine():
    data = request.get_json()

    print("DEBUG DATA:", data)  # Thêm dòng này
    ...
    conn = get_connection()
    c = conn.cursor()

    # kiểm tra mã thuốc có tồn tại không
    c.execute("SELECT * FROM medicines WHERE code=?", (data.get("code"),))
    row = c.fetchone()

    if row:
        # cập nhật số lượng (cộng dồn)
        current_qty = int(row["quantity"] or 0)
        add_qty = int(data.get("quantity") or 0)
        new_qty = current_qty + add_qty
        c.execute("UPDATE medicines SET quantity=? WHERE code=?", (str(new_qty), data.get("code")))
        conn.commit()
        conn.close()
        return {"success": True, "updated": True, "new_quantity": new_qty}
    else:
        # thêm thuốc mới
        c.execute("""
            INSERT INTO medicines (name, type, code, quantity,price,strip,pill, manu_date, exp_date, tray_id,tray_id2)
            VALUES (?, ?, ?, ?, ?, ?,?,?,?,?,?)
        """, (
            data.get("name"),
            data.get("type"),
            data.get("code"),
            "0",  
            data.get("price"),
            data.get("strips"),
            data.get("pills"),
            data.get("manuDate"),
            data.get("expDate"),
            data.get("trayid"),
            data.get("trayid2"),
        ))
        conn.commit()
        new_id = c.lastrowid
        conn.close()
        return {"success": True, "id": new_id, "updated": False}


@app.route("/list_medicine", methods=["GET"])
def list_medicine():
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT * FROM medicines")
    rows = c.fetchall()
    conn.close()
    medicines = [dict(row) for row in rows]
    return {"success": True, "data": medicines}

@app.route("/list_medicine_thuoc", methods=["GET"])
def list_medicine_thuoc():
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT * FROM medicines ORDER BY name")
    rows = c.fetchall()
    
    conn.close()
    medicines = [dict(row) for row in rows]
    return jsonify({"success": True, "medicines": medicines})




@app.route("/delete_medicine/<int:med_id>", methods=["DELETE"])
def delete_medicine(med_id):
    if "uid" not in session:
        return {"success": False, "error": "Chưa đăng nhập"}, 403
    if session.get("role") != "admin":
        return {"success": False, "error": "Không có quyền xoá"}, 403

    try:
        conn = get_connection()
        c = conn.cursor()
        c.execute("DELETE FROM medicines WHERE id=?", (med_id,))
        conn.commit()
        conn.close()
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.route("/update_medicine/<int:med_id>", methods=["POST"])
def update_medicine(med_id):
    if "uid" not in session:
        return {"success": False, "error": "Chưa đăng nhập"}, 403
    try:
        data = request.get_json()
        print("DEBUG JSON:", data)   # ✅ log dữ liệu nhận được
        if not data:
            return {"success": False, "error": "Không nhận được dữ liệu JSON"}

        name = data.get("name")
        type_ = data.get("type")
        code = data.get("code")
        quantity = data.get("quantity")  # Số lượng, mặc định là 0 nếu không có
        price = data.get("price")
        strips = data.get("strips")
        pills = data.get("pills")
        manuDate = data.get("manuDate")
        expDate = data.get("expDate")

        conn = get_connection()
        c = conn.cursor()
        c.execute(
            """
            UPDATE medicines
            SET name=?, type=?, code=?,quantity=?,price=?,strip=?,pill=?, manu_date=?, exp_date=?
            WHERE id=?
            """,
(name, type_, code,quantity,price,strips,pills, manuDate, expDate, med_id),
        )
        conn.commit()
        print("DEBUG rowcount:", c.rowcount)  # ✅ số dòng bị ảnh hưởng
        conn.close()
        return {"success": True, "updated": c.rowcount}
    except Exception as e:
        import traceback; traceback.print_exc()
        return {"success": False, "error": str(e)}
    
@app.route("/banthuoc")
def banthuoc_page():
    if "uid" not in session:  # bắt buộc login
        return redirect(url_for("root"))
    return render_template("banthuoc.html")


@app.route("/autocomplete")
def autocomplete():
    query = request.args.get("query", "").strip().lower()
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT name, quantity, strip, pill, price, left_strip, left_pill,id
        FROM medicines
        WHERE LOWER(name) LIKE ?
    """, (f"%{query}%",))
    rows = c.fetchall()
    conn.close()

    results = [
        {
            "name": row["name"],           
            "quantity": row["quantity"],
            "strip": row["strip"],
            "pill": row["pill"],
            "left_strip": row["left_strip"],
            "left_pill": row["left_pill"],
            "price": row["price"],
            "id": row["id"]
        }
        for row in rows
    ]
    return jsonify(results)


def process_sale(medicine, unit, qty):
    """
    medicine: row lấy từ bảng medicines (sqlite Row)
    unit: 'Hộp' / 'Vỉ' / 'Viên'
    qty: số lượng cần bán
    """
    quantity = int(medicine["quantity"])      # số hộp nguyên
    strip = int(medicine["strip"])            # số vỉ / hộp
    pill = int(medicine["pill"])              # số viên / vỉ
    left_strip = int(medicine["left_strip"])  # vỉ dư hộp đang bán
    left_pill = int(medicine["left_pill"])    # viên dư vỉ đang bán

    # ---- Case 1: Bán theo HỘP ----
    if unit == "Hộp":
        if quantity < qty:
            raise ValueError("Không đủ hộp trong kho")
        quantity -= qty

    # ---- Case 2: Bán theo VỈ ----
    elif unit == "Vỉ":
        need = qty

        # dùng vỉ dư trước
        if left_strip >= need:
            left_strip -= need
            need = 0
        else:
            need -= left_strip
            left_strip = 0

        # nếu vẫn cần → khui hộp mới (-1 hộp)
        while need > 0:
            if quantity <= 0:
                raise ValueError("Không đủ vỉ trong kho")
            quantity -= 1
            total_v = strip
            if total_v >= need:
                # bán số vỉ cần, dư thì cộng lại
                left_strip += total_v - need
                need = 0
            else:
                # bán hết hộp, vẫn chưa đủ
                need -= total_v

    # ---- Case 3: Bán theo VIÊN ----
    elif unit == "Viên":
        need = qty

        # dùng viên dư trước
        if left_pill >= need:
            left_pill -= need
            need = 0
        else:
            need -= left_pill
            left_pill = 0

        # nếu vẫn cần → lấy từ vỉ dư trước
        if need > 0 and left_strip > 0:
            while need > 0 and left_strip > 0:
                if pill >= need:
                    left_pill += pill - need
                    need = 0
                    left_strip -= 1
                else:
                    need -= pill
                    left_strip -= 1

        # nếu vẫn cần → khui hộp mới (-1 hộp)
        while need > 0:
            if quantity <= 0:
                raise ValueError("Không đủ viên trong kho")
            quantity -= 1
            total_v = strip * pill  # tổng số viên trong hộp
            if total_v >= need:
                # bán số viên cần, dư thì chia lại thành vỉ + viên
                full_strip, remain_pill = divmod(total_v - need, pill)
                left_strip += full_strip
                left_pill += remain_pill
                need = 0
            else:
                # bán hết hộp vẫn chưa đủ
                need -= total_v

    else:
        raise ValueError("Đơn vị không hợp lệ")

    return quantity, left_strip, left_pill

pdfmetrics.registerFont(TTFont("DejaVu", "DejaVuSans.ttf"))
pdfmetrics.registerFont(TTFont("DejaVuBold", "DejaVuSans-Bold.ttf"))

def generate_invoice_pdf(customer_name, hometown, dob, purchase_date, medicines, total_price_all):
    """Tạo hóa đơn PDF chuẩn nhà thuốc/bệnh viện RIO TECH"""
    from reportlab.lib.units import mm
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageTemplate, Frame
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    margin = 40
    
    # ========== HEADER CÔNG TY ==========
    # Nền xanh header
    p.setFillColor(colors.HexColor("#43a047"))
    p.rect(0, height - 80, width, 80, fill=1, stroke=0)
    
    # Tên công ty - RIO TECH
    p.setFont("DejaVuBold", 28)
    p.setFillColor(colors.white)
    p.drawString(margin, height - 45, "RIO TECH")
    
    # Slogan
    p.setFont("DejaVu", 10)
    p.setFillColor(colors.white)
    p.drawString(margin, height - 60, "Nhà Thuốc - Phòng Khám Y Tế - Dịch Vụ Chăm Sóc Sức Khỏe")
    
    # Thông tin công ty
    p.setFont("DejaVu", 8)
    p.setFillColor(colors.HexColor("#333333"))
    info_y = height - 95
    p.drawString(width - margin - 150, info_y, "ĐC: 123 Đường ABC, TP.HCM")
    p.drawString(width - margin - 150, info_y - 12, "ĐT: (028) 123-4567 | Email: info@riotech.vn")
    p.drawString(width - margin - 150, info_y - 24, "MST: 0123456789")
    
    # ========== TIÊU ĐỀ HÓA ĐƠN ==========
    y = height - 130
    p.setFont("DejaVuBold", 16)
    p.setFillColor(colors.HexColor("#1e88e5"))
    p.drawString(width/2 - 60, y, "HÓA ĐƠN MUA THUỐC")
    
    # Số hóa đơn
    invoice_no = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    p.setFont("DejaVu", 9)
    p.setFillColor(colors.HexColor("#666666"))
    p.drawString(width - margin - 100, y, f"Số HĐ: {invoice_no}")
    
    # ========== THÔNG TIN KHÁCH HÀNG ==========
    y -= 35
    p.setFont("DejaVuBold", 10)
    p.setFillColor(colors.HexColor("#333333"))
    p.drawString(margin, y, "THÔNG TIN KHÁCH HÀNG")
    
    # Vẽ đường gạch
    p.setStrokeColor(colors.HexColor("#cccccc"))
    p.setLineWidth(0.5)
    p.line(margin, y - 3, width - margin, y - 3)
    
    y -= 18
    p.setFont("DejaVu", 9)
    p.setFillColor(colors.HexColor("#333333"))
    
    col1_x = margin
    col2_x = width / 2 + 20
    
    p.drawString(col1_x, y, f"Tên khách hàng: {customer_name}")
    p.drawString(col2_x, y, f"Ngày mua: {purchase_date or datetime.date.today().isoformat()}")
    
    y -= 15
    p.drawString(col1_x, y, f"Quê quán: {hometown}")
    p.drawString(col2_x, y, f"Ngày sinh: {dob}")
    
    # ========== BẢNG THUỐC ==========
    y -= 30
    
    # Header bảng
    p.setFont("DejaVuBold", 9)
    p.setFillColor(colors.HexColor("#43a047"))
    p.rect(margin, y - 18, width - 2*margin, 18, fill=1, stroke=0)
    
    p.setFillColor(colors.white)
    p.drawString(margin + 5, y - 12, "STT")
    p.drawString(margin + 30, y - 12, "Tên Thuốc")
    p.drawString(width - margin - 200, y - 12, "Đơn vị")
    p.drawString(width - margin - 130, y - 12, "Số lượng")
    p.drawString(width - margin - 60, y - 12, "Thành tiền (VND)")
    
    # Dữ liệu bảng
    y -= 28
    p.setFont("DejaVu", 8)
    p.setFillColor(colors.HexColor("#333333"))
    
    row_height = 18
    for idx, m in enumerate(medicines, 1):
        # Xen kẽ màu nền
        if idx % 2 == 0:
            p.setFillColor(colors.HexColor("#f5f5f5"))
            p.rect(margin, y - row_height, width - 2*margin, row_height, fill=1, stroke=0)
            p.setFillColor(colors.HexColor("#333333"))
        
        # Nội dung dòng
        med_name = str(m["name"])[:40]  # Cắt tên thuốc dài
        p.drawString(margin + 5, y - 12, str(idx))
        p.drawString(margin + 30, y - 12, med_name)
        p.drawString(width - margin - 200, y - 12, str(m["unit"]))
        p.drawString(width - margin - 130, y - 12, str(m["qty"]))
        p.drawString(width - margin - 60, y - 12, f"{m['total_price']:.0f}")
        
        y -= row_height
    
    # Đường gạch dưới bảng
    p.setStrokeColor(colors.HexColor("#cccccc"))
    p.setLineWidth(1)
    p.line(margin, y + 5, width - margin, y + 5)
    
    # ========== TỔNG CỘNG ==========
    y -= 20
    p.setFont("DejaVuBold", 11)
    p.setFillColor(colors.HexColor("#43a047"))
    
    # Nền tổng cộng
    p.setFillColor(colors.HexColor("#e8f5e9"))
    p.rect(width - margin - 180, y - 25, 175, 25, fill=1, stroke=1)
    
    p.setFont("DejaVuBold", 11)
    p.setFillColor(colors.HexColor("#43a047"))
    p.drawString(width - margin - 170, y - 12, "TỔNG CỘNG:")
    p.drawString(width - margin - 60, y - 12, f"{total_price_all:,.0f} VND")
    
    # ========== GHI CHÚ & FOOTER ==========
    y -= 60
    p.setFont("DejaVuBold", 9)
    p.setFillColor(colors.HexColor("#333333"))
    p.drawString(margin, y, "Ghi chú:")
    
    p.setFont("DejaVu", 8)
    p.setFillColor(colors.HexColor("#666666"))
    notes = [
        "• Hóa đơn này được phát hành tự động bởi hệ thống RIO TECH",
        "• Vui lòng kiểm tra chi tiết và số lượng thuốc trước khi rời khỏi",
        "• Giữ lại hóa đơn để bảo hành hoặc tham khảo trong tương lai",
        "• Mọi thắc mắc vui lòng liên hệ: hotline@riotech.vn"
    ]
    
    for note in notes:
        y -= 10
        p.drawString(margin, y, note)
    
    # ========== FOOTER ==========
    y -= 30
    p.setFont("DejaVu", 8)
    p.setFillColor(colors.HexColor("#999999"))
    p.setLineWidth(0.5)
    p.line(margin, y, width - margin, y)
    
    y -= 12
    p.drawString(margin, y, "Cảm ơn bạn đã sử dụng dịch vụ của RIO TECH")
    p.drawString(width - margin - 120, y, f"In ngày: {datetime.datetime.now().strftime('%d/%m/%Y %H:%M:%S')}")
    
    p.showPage()
    p.save()
    buffer.seek(0)
    return buffer


@app.route("/sell", methods=["POST"])
def sell():
    data = request.get_json()
    customer_name = data.get("customer_name", "")
    hometown = data.get("hometown", "")
    dob = data.get("dob", "")
    advice = data.get("advice", "")
    purchase_date = data.get("purchase_date", "")
    medicines = data.get("medicines", [])

    if not medicines:
        return jsonify({"error": "Chưa chọn thuốc"}), 400

    conn = get_connection()
    c = conn.cursor()
    total_price_all = 0
    sold_items = []

    # Tạo queue liều thuốc
    queue = []

    try:
        for item in medicines:
            medicine_id = item["medicine_id"]
            qty = int(item["qty"])
            unit = item["unit"]

            med = c.execute("SELECT * FROM medicines WHERE id=?", (medicine_id,)).fetchone()
            if med is None:
                raise ValueError(f"Không tìm thấy thuốc id={medicine_id}")

            tray_id_row = c.execute("SELECT tray_id2 FROM medicines WHERE id=?", (medicine_id,)).fetchone()
            if tray_id_row and tray_id_row["tray_id2"]:
                tray_id = med["tray_id2"]
                tray = c.execute("SELECT x, y, z FROM trays WHERE id=?", (tray_id,)).fetchone()
                if tray:
                    cx, cy, cz = tray["x"], tray["y"], tray["z"]
                    for _ in range(qty):
                        queue.append((cx, cy, cz))
                else:
                    print(f"[LOG] Thuốc ID={medicine_id} không có tọa độ trong bảng trays.")
            else:
                print(f"[LOG] Thuốc ID={medicine_id} không có tray_id.")

            # Tính giá
            price_per_box = float(med["price"])
            strip = int(med["strip"])
            pill = int(med["pill"])

            if unit == "Hộp":
                total_price = price_per_box * qty
            elif unit == "Vỉ":
                total_price = (price_per_box / strip) * qty
            elif unit == "Viên":
                total_price = (price_per_box / (strip * pill)) * qty
            else:
                total_price = 0

            total_price_all += total_price

            # Cập nhật kho
            new_quantity, new_left_strip, new_left_pill = process_sale(med, unit, qty)
            c.execute("""
                UPDATE medicines 
                SET quantity=?, left_strip=?, left_pill=? 
                WHERE id=?
            """, (new_quantity, new_left_strip, new_left_pill, medicine_id))

            # Ghi vào sales
            c.execute("""
                INSERT INTO sales (medicine_id, customer_name, hometown, dob, unit, quantity, total_price, advice, purchase_date)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (medicine_id, customer_name, hometown, dob, unit, qty, total_price, advice, purchase_date))

            sold_items.append({
                "name": med["name"],
                "unit": unit,
                "qty": qty,
                "total_price": total_price
            })

        # Gửi tất cả liều trong queue
        for coords in queue:
            print(f"[EXPORT] Sending coords: {coords}")
            send_uart_signal("mode export", coords)
            time.sleep(30)

        # Gửi DONE sau khi xong tất cả liều
        ser_acm0.write(b"DONE\r\n")

        conn.commit()

    except Exception as e:
        conn.rollback()
        conn.close()
        return jsonify({"error": str(e)}), 400

    conn.close()
    rpdf_buffer = generate_invoice_pdf(customer_name, hometown, dob, purchase_date, sold_items, total_price_all)

    return send_file(
        rpdf_buffer,
        mimetype="application/pdf",
        as_attachment=True,
        attachment_filename="hoadon.pdf"
    )


@app.route("/td_page")
def td_page():
    if "uid" not in session:  # bắt buộc login
        return redirect(url_for("root"))
    return render_template("td_page.html")

@app.route("/api/trays",methods=["GET"])
def list_trays():
    try:
        with get_connection() as conn:
            cur = conn.execute("SELECT id, name, x, y, z FROM trays ORDER BY id ASC")
            rows = [dict(r) for r in cur.fetchall()]
        return {"success": True, "data": rows}, 200
    except Exception as e:
        return {
            "success": False,
            "error": "Không lấy được danh sách trays",
            "detail": str(e)
        }, 500


@app.route("/api/trays/summary", methods=["GET"])
def trays_summary():
    """Trả về tổng số lượng thuốc theo từng khay PRIMARY (ODD tray_id)"""
    try:
        conn = get_connection()
        c = conn.cursor()
        
        # Lấy tổng số lượng thuốc từng khay PRIMARY (tray_id = ODD)
        # Chỉ lấy trays ODD (1,3,5,7,...) - trays EVEN (2,4,6,...) là backup/export
        c.execute("""
            SELECT tray_id, COALESCE(SUM(CAST(quantity AS INTEGER)), 0) AS total
            FROM medicines
            WHERE tray_id IS NOT NULL AND (tray_id % 2) = 1
            GROUP BY tray_id
            ORDER BY tray_id
        """)
        rows = c.fetchall()
        
        # Build dict: {tray_id: total_qty}
        trays_dict = {}
        total_all = 0
        for r in rows:
            tray_id = r["tray_id"] if isinstance(r, dict) else r[0]
            total_qty = int(r["total"] if isinstance(r, dict) else r[1])
            trays_dict[str(tray_id)] = total_qty
            total_all += total_qty
        
        conn.close()
        
        return {
            "success": True,
            "trays": trays_dict,
            "total": total_all
        }, 200
    except Exception as e:
        return {
            "success": False,
            "error": "Không lấy được tổng trays",
            "detail": str(e)
        }, 500



@app.route("/api/trays", methods=["POST"])
def create_tray():
    try:
        data = request.get_json(force=True) or {}
        name = (data.get("name") or "").strip()
        x, y, z = data.get("x"), data.get("y"), data.get("z")

        if not name:
            return {"success": False, "error": "Thiếu 'name'"}, 400
        try:
            x = float(x); y = float(y); z = float(z)
        except Exception:
            return {"success": False, "error": "'x','y','z' phải là số"}, 400

        conn = get_connection()
        c = conn.cursor()
        c.execute("INSERT INTO trays (name, x, y, z) VALUES (?,?,?,?)", (name, x, y, z))
        tray_id = c.lastrowid
        conn.commit()
        row = conn.execute("SELECT id, name, x, y, z FROM trays WHERE id=?", (tray_id,)).fetchone()
        conn.close()
        return {"success": True, "message": "Tạo tray thành công", "data": dict(row)}, 201

    except Exception as e:
        return {"success": False, "error": str(e)}, 500

ai_status = None
pending_q = deque()
DEBUG_DIR = "debug_frames"
os.makedirs(DEBUG_DIR, exist_ok=True)

# ========================================================
# CHÈN HÀM save_debug_frame VÀO ĐÂY
# ========================================================
def save_debug_frame(frame, prefix="frame"):
    if frame is None: return
    if not os.path.exists(DEBUG_DIR):
        os.makedirs(DEBUG_DIR)
    timestamp = datetime.datetime.now().strftime('%H%M%S%f')
    filename = os.path.join(DEBUG_DIR, f"{prefix}_{timestamp}.jpg")
    try:
        cv2.imwrite(filename, frame)
        print(f"[DEBUG] Saved image: {filename}")
    except Exception as e:
        print(f"[DEBUG ERROR] Không lưu được ảnh: {e}")
# ========================================================
# --- MỚI (ĐÃ SỬA) ---
def get_best_prediction(stream_obj, num_frames=5, delay_between_frames=0.05):
    labels = []
    print(f"[AI] Bắt đầu soi từ {stream_obj.cam_name}...")
    
    for i in range(num_frames):
        frame = None
        with stream_obj.lock:
            if stream_obj.frame is not None:
                frame = stream_obj.frame.copy()
        
        if frame is None:
            time.sleep(0.01)
            continue
            
        try:
            # Resize về 224x224 cho AI
            img_224 = cv2.resize(frame, (224, 224))
            label, conf = detect_status(img_224)
            
            # Chốt đơn nhanh nếu tin tưởng cao
            if conf > 0.85:
                print(f"  ⚡ Chốt luôn: {label} ({conf*100:.1f}%)")
                return label, conf
            
            if conf > 0.5:
                labels.append(label)
            
            time.sleep(delay_between_frames)
        except:
            pass
            
    if not labels: return "unknown", 0.0
    
    counter = collections.Counter(labels)
    best, count = counter.most_common(1)[0]
    return best, count/len(labels)


@app.route("/api/trays/<int:tray_id>", methods=["DELETE"])
def delete_tray(tray_id):
    try:
        conn = get_connection()
        c = conn.cursor()
        c.execute("DELETE FROM trays WHERE id=?", (tray_id,))
        conn.commit()
        if c.rowcount == 0:
            conn.close()
            return {"success": False, "error": "Không tìm thấy tray"}, 404
        conn.close()
        return {"success": True, "message": "Xóa tray thành công"}
    except Exception as e:
        return {"success": False, "error": str(e)}, 500


@app.route("/thongtinthuoc")
def thongtinthuoc_page():
    if "uid" not in session:  # bắt buộc login
        return redirect(url_for("root"))
    return render_template("thongtinthuoc.html")


@app.route("/lichsu")
def lichsu_page():
    if "uid" not in session:  # bắt buộc login
        return redirect(url_for("root"))
    return render_template("lichsu.html")


@app.route("/api/dashboard/stats", methods=["GET"])
def get_dashboard_stats():
    """Lấy thống kê cho dashboard: tổng thuốc, giao dịch hôm nay, hết hàng"""
    try:
        conn = get_connection()
        c = conn.cursor()
        
        # 1. Tổng số lượng thuốc (tất cả)
        c.execute("SELECT COALESCE(SUM(CAST(quantity AS INTEGER)), 0) as total FROM medicines")
        result = c.fetchone()
        total_medicines = int(result[0]) if result and result[0] else 0
        
        # 2. Số giao dịch hôm nay
        today = datetime.date.today().isoformat()
        c.execute("""
            SELECT COUNT(*) as count FROM sales 
            WHERE DATE(created_at) = ?
        """, (today,))
        result = c.fetchone()
        today_transactions = int(result[0]) if result and result[0] else 0
        
        # 3. Số thuốc hết hàng (quantity = 0)
        c.execute("SELECT COUNT(*) as count FROM medicines WHERE CAST(quantity AS INTEGER) = 0")
        result = c.fetchone()
        out_of_stock = int(result[0]) if result and result[0] else 0
        
        conn.close()
        
        return {
            "success": True,
            "total_medicines": total_medicines,
            "today_transactions": today_transactions,
            "out_of_stock": out_of_stock
        }, 200
    except Exception as e:
        return {
            "success": False,
            "error": str(e)
        }, 500


@app.route("/api/sales_history", methods=["GET"])
@app.route("/get_history", methods=["GET"])  # Alias for lichsu.html
def get_sales_history():
    """Lấy lịch sử giao dịch - chi tiết từng thuốc"""
    try:
        conn = get_connection()
        c = conn.cursor()
        
        # JOIN với bảng medicines để lấy tên thuốc
        c.execute("""
            SELECT 
                s.id, 
                m.name as medicine_name,
                s.quantity, 
                s.unit,
                s.total_price, 
                s.created_at as sale_date,
                s.customer_name,
                s.advice
            FROM sales s
            LEFT JOIN medicines m ON s.medicine_id = m.id
            ORDER BY s.created_at DESC
            LIMIT 500
        """)
        rows = c.fetchall()
        conn.close()

        transactions = []
        for r in rows:
            if isinstance(r, dict):
                transactions.append({
                    "id": r["id"],
                    "medicine_name": r["medicine_name"] or "Không xác định",
                    "quantity": r["quantity"],
                    "unit": r["unit"],
                    "total_price": r["total_price"],
                    "sale_date": r["sale_date"],
                    "customer_name": r["customer_name"],
                    "advice": r["advice"]
                })
            else:
                transactions.append({
                    "id": r[0],
                    "medicine_name": r[1] or "Không xác định",
                    "quantity": r[2],
                    "unit": r[3],
                    "total_price": r[4],
                    "sale_date": r[5],
                    "customer_name": r[6],
                    "advice": r[7]
                })

        return {
            "success": True,
            "total": len(transactions),
            "transactions": transactions
        }, 200
    except Exception as e:
        return {
            "success": False,
            "error": str(e)
        }, 500


@app.route("/api/orders", methods=["GET"])
def get_orders_summary():
    """Lấy danh sách đơn hàng (nhóm theo khách hàng + ngày mua)"""
    try:
        conn = get_connection()
        c = conn.cursor()
        
        # Nhóm sales theo (customer_name, purchase_date) để tạo đơn hàng logic
        # Mỗi đơn = 1 khách + 1 ngày mua
        c.execute("""
            SELECT 
                MIN(s.id) as order_id,
                s.customer_name,
                DATE(s.created_at) as purchase_date,
                TIME(s.created_at) as purchase_time,
                COUNT(*) as item_count,
                SUM(s.total_price) as total_amount
            FROM sales s
            WHERE s.customer_name IS NOT NULL
            GROUP BY s.customer_name, DATE(s.created_at)
            ORDER BY s.created_at DESC
            LIMIT 500
        """)
        rows = c.fetchall()
        conn.close()

        orders = []
        for r in rows:
            # Convert sqlite3.Row to dict-like access
            order_id = r["order_id"]
            customer_name = r["customer_name"]
            purchase_date = r["purchase_date"]
            purchase_time = r["purchase_time"]
            item_count = int(r["item_count"])
            total_amount = float(r["total_amount"])
            
            # Ghép time hiển thị: "2025-11-02 08:10"
            datetime_str = f"{purchase_date} {purchase_time[:5]}" if purchase_time else purchase_date
            
            orders.append({
                "order_id": order_id,
                "customer_name": customer_name,
                "purchase_date": purchase_date,
                "purchase_time": purchase_time,
                "datetime_display": datetime_str,
                "item_count": item_count,
                "total_amount": total_amount
            })

        return {
            "success": True,
            "total": len(orders),
            "orders": orders
        }, 200
    except Exception as e:
        return {
            "success": False,
            "error": str(e)
        }, 500


@app.route("/api/orders/<int:order_id>/items", methods=["GET"])
def get_order_items(order_id):
    """Lấy chi tiết các thuốc trong 1 đơn hàng"""
    try:
        conn = get_connection()
        c = conn.cursor()
        
        # Lấy thông tin đơn hàng
        c.execute("""
            SELECT DISTINCT
                s.customer_name,
                DATE(s.created_at) as purchase_date,
                TIME(s.created_at) as purchase_time,
                s.hometown,
                s.dob,
                s.advice
            FROM sales s
            WHERE s.id = ?
            LIMIT 1
        """, (order_id,))
        order_info = c.fetchone()
        
        if not order_info:
            conn.close()
            return {
                "success": False,
                "error": "Không tìm thấy đơn hàng"
            }, 404
        
        # Lấy tất cả items của khách trong ngày đó
        purchase_date = order_info["purchase_date"]
        customer_name = order_info["customer_name"]
        hometown = order_info["hometown"]
        dob = order_info["dob"]
        
        c.execute("""
            SELECT 
                s.id as item_id,
                m.name as medicine_name,
                s.quantity,
                s.unit,
                s.total_price,
                s.advice
            FROM sales s
            LEFT JOIN medicines m ON s.medicine_id = m.id
            WHERE s.customer_name = ? 
              AND DATE(s.created_at) = ?
            ORDER BY s.id DESC
        """, (customer_name, purchase_date))
        
        items = []
        total_price = 0
        for r in c.fetchall():
            item_id = r["item_id"]
            medicine_name = r["medicine_name"]
            quantity = r["quantity"]
            unit = r["unit"]
            item_price = float(r["total_price"])
            advice = r["advice"]
            
            items.append({
                "item_id": item_id,
                "medicine_name": medicine_name or "Không xác định",
                "quantity": quantity,
                "unit": unit,
                "total_price": item_price,
                "advice": advice
            })
            total_price += item_price
        
        conn.close()
        
        return {
            "success": True,
            "order_id": order_id,
            "customer_name": customer_name,
            "purchase_date": purchase_date,
            "hometown": hometown,
            "dob": dob,
            "items": items,
            "total_price": total_price
        }, 200
    except Exception as e:
        return {
            "success": False,
            "error": str(e)
        }, 500


@app.route("/me")
def me():
    if "uid" not in session:
        return {"logged_in": False}
    return {"logged_in": True, "email": session["uid"], "role": session.get("role")}


@app.route("/api/trays/detail/<tray_id>", methods=["GET"])
def tray_detail(tray_id):
    """Lấy chi tiết thuốc trong một khay"""
    try:
        # Convert tray_id: handle both "A1" format and numeric format
        if not tray_id.isdigit():
            # Convert "A1" format to numeric ID
            # A1=1, A2=2, A3=3, A4=4, B1=5, B2=6, B3=7, B4=8, etc.
            if len(tray_id) >= 2:
                col_char = tray_id[0].upper()
                row_str = tray_id[1:]
                if col_char.isalpha() and row_str.isdigit():
                    col = ord(col_char) - ord('A')
                    row = int(row_str)
                    tray_id = col * 4 + row
                else:
                    return {"success": False, "message": f"Tray ID không hợp lệ: {tray_id}"}, 400
            else:
                return {"success": False, "message": f"Tray ID không hợp lệ: {tray_id}"}, 400
        else:
            tray_id = int(tray_id)
        
        conn = get_connection()
        c = conn.cursor()
        
        # Lấy tên khay
        c.execute("SELECT id, name FROM trays WHERE id=?", (tray_id,))
        tray_row = c.fetchone()
        
        if not tray_row:
            conn.close()
            return {"success": False, "message": f"Không tìm thấy khay {tray_id}"}, 404
        
        tray_name = tray_row["name"] if isinstance(tray_row, dict) else tray_row[1]
        
        # Lấy chi tiết thuốc trong khay này
        c.execute("""
            SELECT name, COALESCE(SUM(CAST(quantity AS INTEGER)), 0) AS qty
            FROM medicines
            WHERE tray_id = ?
            GROUP BY name
            ORDER BY name
        """, (tray_id,))
        rows = c.fetchall()
        conn.close()

        items = []
        total = 0
        for r in rows:
            name = r["name"] if isinstance(r, dict) else r[0]
            qty = int(r["qty"] if isinstance(r, dict) else r[1])
            total += qty
            items.append({"name": name, "qty": qty})

        return {
            "success": True,
            "tray_id": tray_id,
            "tray_name": tray_name,
            "total": total,
            "items": items
        }, 200
    except Exception as e:
        return {
            "success": False,
            "error": f"Lỗi lấy chi tiết khay {tray_id}",
            "detail": str(e)
        }, 500


@app.route("/toggle_decode/<int:cam_index>", methods=["POST"])
def toggle_decode(cam_index):
    global streams
    if cam_index < 0 or cam_index >= len(streams):
        return jsonify({"success": False, "error": "Camera index invalid"}), 400

    # Đảo trạng thái paused_decode của camera tương ứng
    #gen_barcode_frames.paused_decode[cam_index] = not gen_barcode_frames.paused_decode.get(cam_index, False)
    global paused_decode
    paused_decode = not paused_decode
    is_paused = paused_decode
    return jsonify({"success": True, "paused": is_paused})


# ==================== Chatbox / AI proxy endpoints ====================
# These endpoints reuse the client logic from client_combine.py so the
# front-end chatbox (embedded in index.html) can call `/api/send_message`.

# Default AI websocket backend (adjust if needed)
AI_SERVER_IP = "172.26.12.245"
AI_SERVER_PORT = 8000
WS_URL = f"ws://{AI_SERVER_IP}:{AI_SERVER_PORT}/ws"

# Directory where uploaded DBs or downloadable files will be stored
DOWNLOAD_DIR = os.path.join(app.root_path, "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)


async def send_message_to_ai(msg, timeout=60):
    """Send message to external AI websocket server and return (text, filename_or_None)."""
    try:
        async with websockets.connect(WS_URL, ping_timeout=30, close_timeout=5) as websocket:
            # optional greeting
            try:
                await asyncio.wait_for(websocket.recv(), timeout=5)
            except asyncio.TimeoutError:
                pass

            await websocket.send(msg)

            response = await asyncio.wait_for(websocket.recv(), timeout=timeout)

            if "::DOWNLOAD_COMMAND::" in response:
                text_response, filename = response.split("::DOWNLOAD_COMMAND::", 1)
                return text_response.strip(), filename.strip()
            return response.strip(), None

    except asyncio.CancelledError:
        raise
    except Exception as e:
        raise


@app.route('/api/config')
def api_config():
    host = request.host_url.rstrip('/')
    return jsonify({
        'ws_url': WS_URL,
        'download_url': f"{host}/download",
        'server_ip': AI_SERVER_IP,
        'server_port': AI_SERVER_PORT
    })


@app.route('/api/send_message', methods=['POST'])
def api_send_message():
    try:
        data = request.get_json(force=True) or {}
        message = data.get('message', '').strip()
        if not message:
            return jsonify({'success': False, 'error': 'Message is empty'}), 400

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            response_text, download_filename = loop.run_until_complete(send_message_to_ai(message, timeout=60))
        except asyncio.TimeoutError:
            return jsonify({'success': False, 'error': 'Timeout contacting AI server'}), 504
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)}), 500
        finally:
            try:
                loop.close()
            except Exception:
                pass

        return jsonify({'success': True, 'response': response_text, 'download_file': download_filename})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/upload_db', methods=['POST'])
def upload_db():
    """Accept a posted file and save it into DOWNLOAD_DIR."""
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': 'No file provided'}), 400
    f = request.files['file']
    filename = f.filename or 'database.db'
    safe_path = os.path.join(DOWNLOAD_DIR, os.path.basename(filename))
    try:
        f.save(safe_path)
        return jsonify({'success': True, 'message': 'Uploaded', 'saved': os.path.basename(safe_path)})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/download/<path:filename>')
def download_file_route(filename):
    # Serve files from DOWNLOAD_DIR (created above)
    safe_name = os.path.basename(filename)
    path = os.path.join(DOWNLOAD_DIR, safe_name)
    if not os.path.exists(path):
        return "Not found", 404
    return send_from_directory(DOWNLOAD_DIR, safe_name)





def mjpeg_generator(cam: CameraStream):
	"""
	Trả về luồng MJPEG từ một CameraStream
	"""
	# Đảm bảo đã start reader
	cam.start()

	# Luồng vô hạn
	while True:
		frame = cam.get_jpeg()
		if frame is None:
			time.sleep(0.05)
			continue

		# multipart/x-mixed-replace
		part = (b"--frame\r\n"
		       b"Content-Type: image/jpeg\r\n"
		       b"Content-Length: " + str(len(frame)).encode() + b"\r\n\r\n" +
		       frame + b"\r\n")
		try:
			yield part
		except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError, GeneratorExit) as e:
			print(f"[STREAM] client disconnected or socket error in mjpeg_generator: {e}")
			break


@app.route("/video_feed/<int:cam_id>")
def video_feed(cam_id):
    if cam_id < 1 or cam_id > len(streams):
        return "Camera not found", 404
    stream = streams[cam_id - 1]
    return Response(mjpeg_generator(stream),
                    mimetype="multipart/x-mixed-replace; boundary=frame")



# if __name__ == "__main__":
# 	# Development: run HTTP by default to avoid dev-ssl connection EOF issues.
# 	# Set env USE_SSL=1 and configure cert/key if you really need SSL here.
# 	use_ssl = os.environ.get("USE_SSL", "") == "1"
# 	if use_ssl:
# 		app.run(host="0.0.0.0", port=5000, ssl_context=("server.pem", "server-key.pem"))
# 	else:
# 		app.run(host="0.0.0.0", port=5000)
# app_raspi_AI.py
if __name__ == "__main__":
    # Đảm bảo bạn có file server.pem và server-key.pem (tạo bằng mkcert)
    app.run(
        host="0.0.0.0",
        port=5001,
        ssl_context=("certs/server.pem","certs/server-key.pem")
    )
