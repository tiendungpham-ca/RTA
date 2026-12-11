# poker-assist · Mốc 1 — capture ổn định + chẩn đoán

Mục tiêu Mốc 1 **không phải** đọc bài. Mục tiêu là: chứng minh được bằng số liệu
rằng pipeline capture sống ổn, và nếu nó chết thì biết **chết vì cái gì**.

Đây là lý do phải làm bước này trước: "chạy vài giây rồi dừng" có 3 nguyên nhân
khác hẳn nhau, và mỗi nguyên nhân có cách xử lý riêng. Đoán sai = sửa sai chỗ.

| Kiểu chết | Triệu chứng đo được | Nguyên nhân | Cách xử lý |
|---|---|---|---|
| `NO_FRAMES` | không có frame mới > 1500ms | `DXGI_ERROR_ACCESS_LOST`, WGC session invalid, đổi fullscreen/resolution/DPI, GPU reset | teardown + rebuild + backoff (code đã làm) |
| `BLACK` | frame về đều nhưng phẳng (1 màu) | cửa sổ bật `WDA_EXCLUDEFROMCAPTURE` (0x11), hoặc surface D3D không đọc được | rebuild vô ích → phải đổi **đường** capture |
| `FROZEN` | frame về đều, nội dung không đổi | app đứng, bàn tĩnh, hoặc backend trả frame cũ trong buffer | cảnh báo, không rebuild |

Điểm quan trọng nhất: **đếm frame là không đủ**. `PrintWindow` có thể trả `True`
610 giây liên tục mà nội dung là ảnh đen. Vì vậy mọi phép đo ở đây đều đo thêm
**content-change** (hash mức xám) và **độ phẳng** của frame.

---

## v1.2 — sửa gì sau 516s log live thật (2026-12-10)

Log `live_20261210_045420.log` (wgc, 516.7s, ~10.200 frame, black 0%, error 0) cho thấy
**5 lần rebuild và cả 5 đều là báo động sai**.

Triệu chứng: mỗi lần watchdog kêu `no frame 1562ms`, nhưng ngay trước đó vẫn có frame đều
(fps 15-26), ngay sau đó frame về bình thường, không error, không black, không đổi backend.

Nguyên nhân gốc — 2 lỗi cộng lại:

1. **`stale_ms=1500` thấp hơn khe hụt thật của WGC.** Khi client thôi present (bàn tĩnh /
   throttle render), WGC im >1.5s là chuyện bình thường. Watchdog cũ coi "không có frame"
   = "session chết" → teardown một session đang tốt.
2. **`backoff` tăng theo `self.rebuilds` và không bao giờ reset** → mỗi báo động sai sau
   đắt hơn lần trước. Đo được: khe hụt 2.1 → 2.0 → 3.6 → 5.3 → **9.4s** (tổng 22.4s = 4.3%).

Đây đúng là hiện tượng "capture đứng vài giây" ban đầu. Không phải DXGI, không phải anti-cheat.

**Sửa:**

- `STALLED` tách khỏi `NO_FRAMES`: không có frame **không** còn đồng nghĩa phải rebuild.
  `Watchdog.decision()` trả `WAIT | IDLE | REBUILD`.
- `pka/capture/liveness.py`: heartbeat `PrintWindow` chỉ chạy khi backend im lặng
  (200ms, giãn dần tới 1s khi bàn tĩnh lâu). Trả lời 2 câu: cửa sổ còn sống? nội dung đang đổi?
  - sống + tĩnh → `IDLE`, **không rebuild** (bàn tĩnh thật)
  - sống + đang đổi → `STALE`, rebuild ngay (~400ms, thay vì 1562ms)
  - không lấy được ảnh → `NO_FRAMES`, rebuild
  Heartbeat so ảnh với **chính nó** theo thời gian, không so chéo với frame WGC
  (hai backend lệch khung → "khác nhau" giả). Lần poll đầu sau quãng dài là *prime*,
  không kết luận (chống "đổi giả" do ảnh cũ).
- `fail_streak` reset sau 15s chạy tốt; backoff tách 2 mức: tắc tạm 0.2→1.0s, chết thật 0.5→8s.
- `grab(timeout=0.05)` thay 0.3.
- Frame phẳng (`BLACK`): thử đổi backend tối đa 3 lần rồi thôi.
- `probe` in thêm `max_gap / p95 / số lần >500ms` và `dpi xin/actual` (nhãn DPI trước đây
  báo sai: ghi `system` trong khi monitor 1920 + rect 1062x768 khớp đúng pixel WGC).
- `hashcheck.GridDelta`: bản đồ 16x12 ô + bbox vùng đổi → Mốc 2 chỉ chạy vision trên vùng đổi.
  `live --save-regions` lưu luôn ảnh crop vùng đổi.

**Đo lại bằng replay đúng timeline log** (`python tests/sim_stall.py`):

```
                       logic cũ   logic mới
rebuild                       5           0
thời gian chết (s)         22.4         0.0
% thời gian chết           4.3%        0.0%
```

**Nghiệm thu Mốc 1 đổi tiêu chí**: `rb=0` không còn là thước đo (bàn tĩnh sinh `[idle]`,
không sinh rebuild). Thay bằng: không có `[rebuild]` nào lúc bàn tĩnh, `max_gap` khi đang
có action < 800ms, `black=0%`, alt-tab đi về fps hồi ≤3s.

---

## v1.1 — sửa gì sau lần probe thật đầu tiên (2026-12-10)

Probe thật trên GGPoker (`GGnet.exe`, bàn `NLHP Green 01 - 100 / 200`) cho 3 phát hiện,
và đã sửa cả 3:

**1. Bug xén ảnh (nghiêm trọng, làm mọi số đo sau đó vô nghĩa)**
`probe.py` và `main.py` crop theo rect màn hình cho **mọi** backend. Nhưng `wgc` và
`printwindow` vốn đã trả ảnh đúng bằng cửa sổ (1061x768) → crop thêm lần nữa thì còn
**277x627**, mất 75% khung bàn.
→ Sửa: mỗi backend tự khai báo `coord = "window" | "screen"`, tầng trên **không đoán**
(`pka/capture/base.py::to_window_view`). Chỉ `dxgi` mới crop.

**2. Lệch DPI (phát hiện khi soi ảnh BMP)**
Monitor đo được `1536x864` nhưng rect cửa sổ báo `right=1845` — vô lý, vì cửa sổ không thể
rộng hơn màn hình. Nguyên nhân: process DPI-unaware nên Win32 trả toạ độ đã ảo hoá
(dpi=120 → 125%), trong khi DXGI/WGC trả pixel thật.
→ Sửa: bật `SetProcessDpiAwarenessContext(-4)` (per-monitor-v2) trước mọi API Win32.
**Hệ quả bạn sẽ thấy ngay**: sau fix, `wgc` có thể trả **~1326x960** thay vì 1061x768.
Đó là **đúng** (1061 × 1.25), không phải xén.

**3. Ảnh mẫu không đủ để xem**
Trước đây chỉ lưu ảnh khi frame *thay đổi* → bàn tĩnh chỉ ra đúng 1 ảnh, lại là ảnh đã xén.
→ Sửa: luôn lưu frame **đầu tiên** (`<backend>_00_view.bmp`, và `_00_raw.bmp` cho `dxgi`),
rồi thêm tối đa 5 ảnh lúc có thay đổi.

**Kết quả đo được trên máy bạn (trước fix):**

| backend | frames | fps | changed | black | kết luận |
|---|---|---|---|---|---|
| wgc | 141 | 33.9 | 1 | 0% | **dùng cái này** |
| dxgi | 121 | 18.4 | 1 | 100% | chết với GG — cửa sổ render bằng overlay/hardware plane, Desktop Duplication không thấy |
| printwindow | 52 | 8.0 | 6 | 0% | chậm, chỉ để đối chứng / lưới an toàn |

`affinity = 0x00` → cửa sổ **không** bị `WDA_EXCLUDEFROMCAPTURE`. Đây là tin tốt:
không cần capture card, không cần client mobile.

**Thêm:** `view_sanity()` — mỗi lần đo đều so ảnh trả về với kích thước mong đợi, lệch
quá 25% là báo `FAIL — XÉN` ngay, không để lỗi này lặng lẽ đi tiếp lần nữa.
`live --backend auto` giờ đi `wgc` → `printwindow` (trước đây ưu tiên sai `printwindow`).

---

## Cài

```powershell
cd poker-assist
py -3.12 -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

Nếu `bettercam` không có wheel cho bản Python của bạn, bỏ nó đi, `dxcam` là fallback:

```powershell
pip install dxcam windows-capture psutil
```

## Chạy

```powershell
# 1) Xem cửa sổ + cờ chống capture (WDA)
python main.py windows

# 2) Test từng backend, in kết luận + lưu ảnh mẫu
python main.py probe --window ggpoker --seconds 8

# 3) Chạy dài 30 phút để nghiệm thu Mốc 1 (để nguyên bàn poker đang có action)
python main.py live --window ggpoker --duration 1800 --save-dir frames

# 3b) như trên + lưu ảnh crop đúng vùng đổi (chuẩn bị calibration Mốc 2)
python main.py live --window ggpoker --duration 1800 --save-dir frames --save-regions

# 4) Test logic watchdog + chống tái phát bug crop, không cần Windows
python main.py selftest
python tests/test_offline.py
python tests/sim_stall.py        # replay timeline log thật: cũ 5 rebuild / mới 0
```

Kết quả: `logs/probe_*.json`, `logs/live_*.log`, ảnh mẫu `logs/frames_*/` (BMP, mở bằng Paint).
Mỗi backend có `<backend>_00_view.bmp` = khung bàn thật sau khi chuẩn hoá; `dxgi` có thêm
`dxgi_00_raw.bmp` = nguyên cả màn hình để đối chiếu.

## Cách đọc kết quả probe

```
display affinity = 0x11  ->  WDA_EXCLUDEFROMCAPTURE (BỊ LOẠI khỏi mọi capture)
  => FAIL — frame phẳng + WDA 0x11: bị loại khỏi capture
```

Gặp `0x11` thì đừng sửa code capture nữa, không có đường. Ba đường còn dùng được:

1. **Client mobile + adb/scrcpy** — rẻ nhất, 30-60 fps, không dính cơ chế loại trừ của desktop.
2. **HDMI capture card** — đọc tín hiệu ra màn hình vật lý, latency ~50-100ms, không đi qua compositor.
3. **Client web trong browser** — browser không set affinity, nên WGC bắt cửa sổ browser bình thường.

Nếu probe ra `OK — 60 fps, N frame có thay đổi` thì chốt backend đó cho Mốc 2.

## Nghiệm thu Mốc 1

- `live` chạy **≥ 30 phút**, `rb=` (số lần rebuild) **= 0**, `black=0%`.
- Rút dây/đổi resolution/alt-tab sang cửa sổ khác rồi quay lại: watchdog phải tự rebuild
  và fps hồi phục trong ≤ 3 giây, không cần restart app.
- `logs/live_*.log` không có dòng `[warn] frame phẳng`.

## Cấu trúc

```
poker-assist/
  main.py                  CLI: windows / probe / live / selftest
  tests/test_offline.py    test chống tái phát bug crop (chạy trên Linux/CI)
  tests/sim_stall.py       replay timeline log thật, so logic cũ vs mới
  pka/capture/
    base.py                interface FrameSource + coord "window"/"screen" + FallbackSource
    winapi.py              EnumWindows, DWMWA rect, DPI awareness, GetWindowDisplayAffinity  <- phần quan trọng nhất
    dxgi.py                bettercam -> dxcam, bắt theo output        (coord = screen)
    wgc.py                 windows-capture, bắt theo cửa sổ           (coord = window)
    printwin.py            PrintWindow + GetDIBits (chậm, đối chứng)  (coord = window)
    liveness.py            heartbeat PrintWindow: cửa sổ sống? nội dung đang đổi?
    watchdog.py            STALLED / STALE / NO_FRAMES / BLACK / FROZEN + decision() + backoff
  pka/vision/hashcheck.py  signature 32x18, change-threshold, is_flat, GridDelta (bbox vùng đổi)
  pka/diag/probe.py        đo thật N giây/backend, view_sanity, gap stats, xuất verdict + ảnh mẫu
```

## Giới hạn (nói trước cho khỏi kỳ vọng sai)

- Code này viết và test logic trên Linux; **phần Win32/DXGI/WGC chưa chạy được ở đây**.
  `selftest` (8 check) và `tests/test_offline.py` đã pass, nhưng đường Win32 thật phải
  chạy `probe` trên máy Windows của bạn mới biết.
- `dxgi` chết với GGPoker (frame đen) — không phải lỗi code, mà do cửa sổ render qua
  overlay/hardware plane. `wgc` là backend chính.
- `windows-capture` đổi API giữa các bản 1.x; nếu `probe` báo lỗi ở backend `wgc`
  thì bỏ nó ra khỏi `--backends`, dùng `printwindow`.
- Chưa có vision / equity / overlay — đó là Mốc 2-4.

## Tiếp theo

- **Mốc 2**: auto-locate vùng bàn + đọc 2 lá bài mình + board → JSON ra console.
- **Mốc 3**: equity Monte Carlo + pot odds → gợi ý action.
- **Mốc 4**: range đối thủ theo action + preflop chart + sizing.

Calibration làm theo layout, mỗi skin một bộ `calib/templates/<skin>/`.
