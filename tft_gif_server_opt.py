#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, time, threading
from typing import List, Tuple, Optional
from flask import Flask, request, redirect, url_for, render_template_string, send_from_directory, jsonify
from PIL import Image, ImageSequence

# ===== CẤU HÌNH CHÂN THEO DÂY CỦA ANH =====
GPIO_DC  = 24   # pin 18
GPIO_RST = 25   # pin 22
GPIO_CS  = 8    # pin 24 (CE0)

# Kích thước ST7735 trong luma: 160x128 (xoay bằng ROTATE nếu cần dọc)
WIDTH, HEIGHT = 160, 128

# ===== CẤU HÌNH CHẠY & HIỂN THỊ =====
SETTINGS = {
    "rotate": 0,           # 0/1/2/3
    "bgr": True,           # sai kênh đỏ->xanh: đảo True/False
    "invert": False,       # âm bản: True
    "offset_left": 0,      # nếu lệch viền thử (2,1) hoặc (1,2)
    "offset_top": 0,
    "bus_speed_hz": 8_000_000,  # 8MHz ổn định; nếu dây ngắn, tăng 16_000_000
    "use_pwm_bl": False,   # True nếu BL nối GPIO12 để chỉnh sáng
    "bl_pin": 12,
    "bl_percent": 100,     # 0..100
    # Tối ưu GIF:
    "target_fps": 25,      # FPS mục tiêu (≈ 40ms/frame)
    "min_frame_ms": 0,     # nếu >0 sẽ override theo min_frame_ms; nếu =0 dùng target_fps
}

BASE = os.path.dirname(os.path.abspath(__file__))
GIF_DIR = os.path.join(BASE, "gifs")
os.makedirs(GIF_DIR, exist_ok=True)
CURRENT_GIF = os.path.join(GIF_DIR, "current.gif")

# ===== LUMA & GPIO =====
from luma.core.interface.serial import spi
from luma.lcd.device import st7735
import RPi.GPIO as GPIO

device = None
pwm = None

def setup_device():
    """Khởi tạo/khởi động lại driver theo SETTINGS."""
    global device, pwm

    # Đèn nền PWM (tuỳ chọn)
    if SETTINGS["use_pwm_bl"]:
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(SETTINGS["bl_pin"], GPIO.OUT)
        if pwm is None:
            pwm = GPIO.PWM(SETTINGS["bl_pin"], 1000)
            pwm.start(SETTINGS["bl_percent"])
        else:
            pwm.ChangeDutyCycle(SETTINGS["bl_percent"])
    else:
        try:
            if pwm is not None:
                pwm.stop()
        except Exception:
            pass
        pwm = None

    serial = spi(
        port=0, device=0,
        gpio_DC=GPIO_DC, gpio_RST=GPIO_RST, gpio_CS=GPIO_CS,
        bus_speed_hz=SETTINGS["bus_speed_hz"]
    )

    try:
        if device is not None:
            device.__del__()
    except Exception:
        pass

    newdev = st7735(
        serial,
        width=WIDTH, height=HEIGHT,
        rotate=SETTINGS["rotate"],
        bgr=SETTINGS["bgr"],
        invert=SETTINGS["invert"],
        offset_left=SETTINGS["offset_left"],
        offset_top=SETTINGS["offset_top"],
    )
    return newdev

device = setup_device()

# ===== PHÁT GIF (ĐÃ TỐI ƯU) =====
# Cache: list[(PIL.Image (RGB 160x128), duration_seconds)]
_frames: List[Tuple[Image.Image, float]] = []
play_thread: Optional[threading.Thread] = None
stop_event = threading.Event()
lock = threading.Lock()
current_info = {"filename": None, "frames": 0, "fps": None}

def _fit_to_screen(img: Image.Image) -> Image.Image:
    """Resize giữ tỉ lệ, nền đen, nhanh (BILINEAR), convert về RGB."""
    bg = Image.new("RGB", (device.width, device.height), (0, 0, 0))
    sw, sh = img.size
    scale = min(device.width / sw, device.height / sh)
    nw = max(1, int(sw * scale))
    nh = max(1, int(sh * scale))
    # xử lý alpha -> composite lên nền đen
    if img.mode in ("P", "L"):
        img = img.convert("RGBA")
    if img.mode == "RGBA":
        tmp = Image.new("RGBA", img.size, (0,0,0,255))
        tmp.alpha_composite(img)
        img = tmp.convert("RGB")
    else:
        img = img.convert("RGB")
    img2 = img.resize((nw, nh), Image.BILINEAR)
    x = (device.width - nw) // 2
    y = (device.height - nh) // 2
    bg.paste(img2, (x, y))
    return bg

def _min_frame_sec() -> float:
    # Ưu tiên min_frame_ms nếu đặt >0, ngược lại tính theo target_fps
    if SETTINGS.get("min_frame_ms", 0) and SETTINGS["min_frame_ms"] > 0:
        return max(0.01, SETTINGS["min_frame_ms"] / 1000.0)
    fps = max(5, min(60, SETTINGS.get("target_fps", 25)))
    return 1.0 / fps

def load_gif_optimized(path: str) -> List[Tuple[Image.Image, float]]:
    """Tiền xử lý toàn bộ frame: coalesce + resize + ép delay tối thiểu."""
    frames: List[Tuple[Image.Image, float]] = []
    min_dur = _min_frame_sec()
    with Image.open(path) as im:
        base_rgba: Optional[Image.Image] = None
        for fr in ImageSequence.Iterator(im):
            dur_s = max(min_dur, fr.info.get("duration", 100) / 1000.0)
            fr_rgba = fr.convert("RGBA")
            if base_rgba is None:
                composed = fr_rgba
            else:
                composed = base_rgba.copy()
                composed.alpha_composite(fr_rgba)
            out = _fit_to_screen(composed)
            frames.append((out, dur_s))
            base_rgba = composed
    if not frames:
        raise RuntimeError("GIF rỗng hoặc không đọc được.")
    return frames

def player_loop():
    """Vòng phát dùng đồng hồ chính xác để tránh jitter."""
    idx = 0
    next_t = time.perf_counter()
    while not stop_event.is_set():
        with lock:
            if not _frames:
                time.sleep(0.05); continue
            img, dur = _frames[idx]
        device.display(img)
        next_t += dur
        # sleep chính xác, kiểm tra stop_event thường xuyên
        while True:
            if stop_event.is_set():
                break
            now = time.perf_counter()
            if now >= next_t - 0.001:
                break
            time.sleep(0.001)
        idx = (idx + 1) % len(_frames)

def start_player():
    global play_thread
    if play_thread and play_thread.is_alive():
        return
    stop_event.clear()
    play_thread = threading.Thread(target=player_loop, daemon=True)
    play_thread.start()

def stop_player():
    stop_event.set()
    time.sleep(0.02)

def apply_gif(path: str):
    """Nạp GIF, preprocess 1 lần, cập nhật info & hiển thị ngay frame đầu."""
    global _frames, current_info
    frames = load_gif_optimized(path)
    with lock:
        _frames = frames
    avg = sum(d for _, d in frames) / len(frames)
    current_info = {
        "filename": os.path.basename(path),
        "frames": len(frames),
        "fps": round(1.0 / avg, 2) if avg > 0 else None
    }
    # Hiển thị ngay frame đầu như “preview”
    device.display(frames[0][0])

# ===== WEB =====
app = Flask(__name__)

HTML = """
<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<title>Pi ST7735 GIF (Optimized)</title>
<style>
 body{font-family:system-ui,-apple-system,Segoe UI,Roboto;background:#0b0b0b;color:#eee;max-width:920px;margin:24px auto;padding:0 16px}
 .row{display:flex;flex-wrap:wrap;gap:12px}
 .card{background:#141414;border:1px solid #2b2b2b;border-radius:14px;padding:16px;margin-bottom:14px}
 input,select,button{background:#1d1d1d;border:1px solid #3a3a3a;color:#eee;border-radius:10px;padding:8px 12px}
 label{display:block;margin:6px 0 4px;font-size:14px;opacity:.9}
 table{width:100%;border-collapse:collapse}
 td,th{padding:6px;border-bottom:1px solid #2b2b2b}
 a{color:#89b4fa}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px}
 .hint{opacity:.8;font-size:13px}
</style>
</head>
<body>
  <h1>🖼️ ST7735 GIF Player (Optimized)</h1>

  <div class="card">
    <form action="{{ url_for('upload') }}" method="post" enctype="multipart/form-data" class="row">
      <div>
        <label>Upload GIF</label>
        <input type="file" name="giffile" accept="image/gif" required>
      </div>
      <div>
        <label>&nbsp;</label>
        <button type="submit">Upload & Play</button>
      </div>
      <div>
        <label>Trạng thái</label>
        <a href="{{ url_for('status') }}"><button type="button">Xem JSON</button></a>
      </div>
    </form>
    <div class="hint">Hiện tại: <b>{{ info.filename or '—' }}</b> | Frames: {{ info.frames or 0 }} | FPS ≈ {{ info.fps or '—' }}</div>
  </div>

  <div class="grid">
    <div class="card">
      <h3>Điều khiển</h3>
      <form action="{{ url_for('control') }}" method="post" class="row"><input type="hidden" name="cmd" value="start"><button>Start</button></form>
      <form action="{{ url_for('control') }}" method="post" class="row"><input type="hidden" name="cmd" value="stop"><button>Stop</button></form>
      {% if settings.use_pwm_bl %}
      <form action="{{ url_for('control') }}" method="post" class="row">
        <label>Độ sáng (0–100)</label>
        <input type="number" name="brightness" min="0" max="100" value="{{ settings.bl_percent }}" style="width:120px">
        <button>Set Brightness</button>
      </form>
      {% else %}
      <div class="hint">BL nối GPIO12? Bật “Use PWM BL” ở Settings để chỉnh độ sáng.</div>
      {% endif %}
    </div>

    <div class="card">
      <h3>Settings (Lưu sẽ reset driver)</h3>
      <form action="{{ url_for('save_settings') }}" method="post">
        <div class="row">
          <div><label>Rotate</label><select name="rotate">{% for r in [0,1,2,3] %}<option value="{{r}}" {% if r==settings.rotate %}selected{% endif %}>{{r}}</option>{% endfor %}</select></div>
          <div><label>BGR</label><select name="bgr"><option value="1" {% if settings.bgr %}selected{% endif %}>True</option><option value="0" {% if not settings.bgr %}selected{% endif %}>False</option></select></div>
          <div><label>Invert</label><select name="invert"><option value="1" {% if settings.invert %}selected{% endif %}>True</option><option value="0" {% if not settings.invert %}selected{% endif %}>False</option></select></div>
          <div><label>Offset Left</label><input name="offset_left" type="number" value="{{settings.offset_left}}" style="width:90px"></div>
          <div><label>Offset Top</label><input name="offset_top" type="number" value="{{settings.offset_top}}" style="width:90px"></div>
          <div><label>SPI Speed (Hz)</label><input name="bus_speed_hz" type="number" value="{{settings.bus_speed_hz}}" style="width:160px"></div>
        </div>
        <div class="row" style="margin-top:10px">
          <div><label>Use PWM BL (GPIO12)</label><select name="use_pwm_bl"><option value="1" {% if settings.use_pwm_bl %}selected{% endif %}>Yes</option><option value="0" {% if not settings.use_pwm_bl %}selected{% endif %}>No</option></select></div>
          <div><label>BL Brightness (0–100)</label><input name="bl_percent" type="number" value="{{settings.bl_percent}}" min="0" max="100" style="width:120px"></div>
          <div><label>Target FPS</label><input name="target_fps" type="number" min="5" max="60" value="{{settings.target_fps}}" style="width:90px"></div>
          <div><label>Min Frame (ms, 0=auto)</label><input name="min_frame_ms" type="number" min="0" max="200" value="{{settings.min_frame_ms}}" style="width:110px"></div>
        </div>
        <div style="margin-top:10px"><button type="submit">Save & Reinit</button></div>
      </form>
    </div>

    <div class="card">
      <h3>Danh sách GIF</h3>
      <table>
        <tr><th>Tên file</th><th>Hành động</th></tr>
        {% for f in files %}
          <tr><td>{{ f }}</td><td><a href="{{ url_for('use_file', name=f) }}">Phát</a></td></tr>
        {% else %}
          <tr><td colspan="2">Chưa có file .gif</td></tr>
        {% endfor %}
      </table>
    </div>
  </div>
</body>
</html>
"""

@app.route("/")
def index():
    files = [f for f in os.listdir(GIF_DIR) if f.lower().endswith(".gif")]
    files.sort(key=lambda n: os.path.getmtime(os.path.join(GIF_DIR, n)), reverse=True)
    return render_template_string(HTML, files=files, info=current_info, settings=SETTINGS)

@app.route("/upload", methods=["POST"])
def upload():
    if "giffile" not in request.files:
        return "No file", 400
    file = request.files["giffile"]
    if not file or file.filename == "":
        return "Empty", 400
    if not file.filename.lower().endswith(".gif"):
        return "Chỉ hỗ trợ .gif", 400
    safe = file.filename.replace("/", "_").replace("\\", "_")
    save_path = os.path.join(GIF_DIR, safe)
    file.save(save_path)
    # copy thành current.gif cho tiện
    with open(save_path, "rb") as fi, open(CURRENT_GIF, "wb") as fo:
        fo.write(fi.read())
    # nạp & phát (đã tối ưu + preview frame đầu)
    stop_player()
    apply_gif(CURRENT_GIF)
    start_player()
    return redirect(url_for("index"))

@app.route("/use/<name>")
def use_file(name):
    path = os.path.join(GIF_DIR, name)
    if not os.path.exists(path):
        return "Không thấy file", 404
    stop_player()
    apply_gif(path)
    start_player()
    return redirect(url_for("index"))

@app.route("/gifs/<path:filename>")
def serve_gif(filename):
    return send_from_directory(GIF_DIR, filename)

@app.route("/control", methods=["POST"])
def control():
    cmd = request.form.get("cmd")
    if cmd == "start":
        start_player()
    elif cmd == "stop":
        stop_player()

    if "brightness" in request.form and pwm is not None:
        try:
            val = int(request.form["brightness"])
            val = max(0, min(100, val))
            pwm.ChangeDutyCycle(val)
            SETTINGS["bl_percent"] = val
        except Exception:
            pass
    return redirect(url_for("index"))

@app.route("/settings", methods=["POST"])
def save_settings():
    # lưu form
    SETTINGS["rotate"] = int(request.form.get("rotate", SETTINGS["rotate"]))
    SETTINGS["bgr"] = request.form.get("bgr", "1") == "1"
    SETTINGS["invert"] = request.form.get("invert", "0") == "1"
    SETTINGS["offset_left"] = int(request.form.get("offset_left", 0))
    SETTINGS["offset_top"] = int(request.form.get("offset_top", 0))
    SETTINGS["bus_speed_hz"] = int(request.form.get("bus_speed_hz", SETTINGS["bus_speed_hz"]))
    SETTINGS["use_pwm_bl"] = request.form.get("use_pwm_bl", "0") == "1"
    SETTINGS["bl_percent"] = max(0, min(100, int(request.form.get("bl_percent", SETTINGS["bl_percent"]))))
    SETTINGS["target_fps"] = max(5, min(60, int(request.form.get("target_fps", SETTINGS["target_fps"]))))
    SETTINGS["min_frame_ms"] = max(0, min(200, int(request.form.get("min_frame_ms", SETTINGS["min_frame_ms"]))))

    # reinit thiết bị
    stop_player()
    global device
    device = setup_device()
    # nếu đang có current.gif thì phát lại
    if os.path.exists(CURRENT_GIF):
        apply_gif(CURRENT_GIF)
        start_player()
    return redirect(url_for("index"))

@app.route("/status")
def status():
    return jsonify({
        "current": current_info,
        "settings": SETTINGS,
        "files": sorted([f for f in os.listdir(GIF_DIR) if f.lower().endswith(".gif")])
    })

if __name__ == "__main__":
    try:
        if os.path.exists(CURRENT_GIF):
            apply_gif(CURRENT_GIF)
            start_player()
        app.run(host="0.0.0.0", port=5000, debug=False)
    finally:
        try: stop_player()
        except: pass
        try:
            if pwm is not None: pwm.stop()
        except: pass
        try: GPIO.cleanup()
        except: pass
