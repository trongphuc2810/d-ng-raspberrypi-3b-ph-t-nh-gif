# Raspberry Pi ST7735 GIF Server (Optimized)

Dự án này dùng **Raspberry Pi** để hiển thị ảnh động GIF trên màn hình TFT ST7735 (160x128).  
Code chính nằm trong file `tft_gif_server_opt.py`.

---

## Yêu cầu phần cứng
- Raspberry Pi 3B+ (hoặc tương đương)
- Màn hình TFT ST7735 (160x128, giao tiếp SPI)
- GPIO12 dùng để điều khiển LED nền màn hình
- Thẻ nhớ microSD cài Raspberry Pi OS

---

## Cài đặt phần mềm

Clone repo:
```bash
git clone git@github.com:trongphuc2810/d-ng-raspberrypi-3b-ph-t-nh-gif.git
cd d-ng-raspberrypi-3b-ph-t-nh-gif
