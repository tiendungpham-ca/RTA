# poker-assist — WebShare Capture & Browser Overlay

Kiến trúc: **Browser (`getDisplayMedia` / `getUserMedia`)** làm đầu thu hình và hiển thị overlay, **Local Python Backend (`127.0.0.1:8765`)** nhận frame JPEG qua WebSocket để theo dõi vùng thay đổi, ghi log/ảnh mẫu và làm nền cho Mốc 2–4 (nhận diện bài, OCR, tính EV/solver).

## Cài đặt

```powershell
cd poker-assist
pip install -r requirements.txt
```

## Chạy

```powershell
# Khởi chạy server WebShare và tự mở trình duyệt
python main.py live --open-browser

# Chạy soak test 15 phút + lưu ảnh vùng thay đổi để chuẩn bị Mốc 2
python main.py live --duration 900 --save-dir logs/frames --save-regions

# Kiểm tra logic nội bộ
python main.py selftest
python tests/test_offline.py
```

## Cấu trúc

```text
poker-assist/
  main.py                      CLI: live / selftest
  requirements.txt             numpy, aiohttp, pillow
  pka/
    capture/
      base.py                  Frame, FrameSource, save_bmp
      watchdog.py              Theo dõi FPS, gap, black, frozen
      webshare.py              HTTP + WebSocket server nhận frame từ browser
      webshare_ui.html         Giao diện browser: share screen/camera, ROI, overlay
    vision/
      hashcheck.py             ChangeTracker, GridDelta (16x12), classify_zone
  tests/
    test_offline.py            Test decode, queue, ROI, ChangeTracker, HTTP/WS loopback
```
