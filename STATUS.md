# STATUS — poker-assist

## v1.2.0 — 2026-12-10 · Mốc 1 sau log live 30 phút đầu tiên (516s)

Nguồn: `logs/live_20261210_045420.log` + `probe_20261210_045213.json` + `probe_20261210_045235.json`
(backend `wgc`, bàn `NLHP Green 01 - 100 / 200`, `GGnet.exe`, 516.7s)

### Số đo thật từ log
| chỉ số | giá trị |
|---|---|
| thời lượng | 516.7s |
| frame nhận | ~10.200 (fps trung bình 21.4, dao động 1.9 → 42) |
| nội dung đổi | 239 lần (0.46 lần/s) |
| black | 0% |
| rebuild | **5** — cả 5 đều `no frame 1562ms` |
| khe hụt | 2.1 / 2.0 / 3.6 / 5.3 / 9.4 s → **22.4s = 4.3% thời gian** |
| error / đổi backend | 0 / 0 |

### Chẩn đoán: 5 lần rebuild là BÁO ĐỘNG SAI, không phải session chết
- Ngay trước mỗi lần rebuild vẫn có frame đều (fps 15-26), sau rebuild frame về ngay,
  không error, không black, không đổi backend.
- Ngưỡng `stale_ms=1500` thấp hơn khe hụt thật của WGC khi client thôi present
  (bàn tĩnh / client throttle render) → watchdog cũ teardown một session đang tốt.
- `backoff` tăng theo `self.rebuilds` và **không bao giờ reset** → mỗi báo động sai sau
  đắt hơn lần trước: 2.1 → 2.0 → 3.6 → 5.3 → 9.4s.
  Đây chính là hiện tượng "capture đứng vài giây" mà user mô tả.

### Đã sửa
1. **`watchdog.py` viết lại**: thêm `STALLED` (im lặng nhưng cửa sổ sống + nội dung tĩnh)
   tách khỏi `NO_FRAMES` (chết thật) và `STALE` (backend tắc thật).
   `decision()` trả `WAIT | IDLE | REBUILD`; **không có frame không còn đồng nghĩa phải rebuild**.
2. **`liveness.py` (mới)**: heartbeat PrintWindow chỉ chạy khi backend im lặng
   (200ms → giãn tới 1s khi bàn tĩnh lâu), tự so ảnh với **chính nó** theo thời gian
   (không so chéo với frame WGC — hai backend lệch khung sẽ ra "khác nhau" giả).
   Lần poll đầu sau quãng dài được coi là *prime*, không kết luận (chống "đổi giả").
3. **`fail_streak` + reset**: chạy tốt 15s liên tục → streak về 0, backoff về 0.2s.
   Backoff tách 2 mức: tắc tạm 0.2→1.0s, chết thật 0.5→8s.
4. **`grab(timeout=0.05)`** thay 0.3 → phản ứng nhanh hơn 6 lần.
5. **Frame phẳng (BLACK)**: chỉ thử `black_give_up=3` lần đổi backend rồi thôi, khỏi lặp vô ích.
6. **`probe.py`**: báo `dpi xin/actual` tách riêng + cảnh báo nếu chưa per-monitor;
   in thêm `max_gap / p95 / số lần >500ms` cho từng backend.
   Lý do: `probe_20261210_045235.json` ghi `dpi_awareness="system"` nhưng monitor 1920 và
   rect 1062x766 khớp đúng pixel WGC → nhãn sai, context thật là per-monitor.
7. **`hashcheck.GridDelta`**: bản đồ 16x12 ô + bbox pixel vùng đổi → Mốc 2 chỉ chạy
   vision trên vùng đổi. `live --save-regions` lưu luôn ảnh crop vùng đổi để soi.
8. **`live` log thêm**: `[idle]`, `[recover] X.XXs`, tổng kết `max_gap/p95/idle%`.

### Kiểm chứng ở đây (Linux)
- `py_compile` sạch; `main.py selftest` → **13 nhóm check OK** (thêm: STALLED không rebuild,
  heartbeat tĩnh → IDLE, heartbeat thấy đổi → STALE+rebuild <2s, backoff reset sau 15s,
  `black_give_up` dừng đúng 2 lần, `GridDelta` bbox đúng nửa dưới-phải).
- `tests/test_offline.py` → OK (không hồi quy bug crop).
- `tests/sim_stall.py` → **replay đúng timeline log thật**: logic cũ **5 rebuild / 22.4s chết**,
  logic mới **0 rebuild / 0s chết** (khớp 100% với log).

### Chưa kiểm chứng
- Đường Win32 thật (WGC/DXGI/PrintWindow/PrintWindow-heartbeat) — sandbox là Linux.
  Chỉ chạy được trên máy user.

### Đọc lại probe (2 file gửi kèm)
- `045213`: `wgc`+`dxgi` FAIL vì **thiếu module** (`windows-capture`, `bettercam`/`dxcam`)
  chưa cài lúc đó → lần đo này vô hiệu cho 2 backend này; `printwindow` OK 10.2fps.
- `045235` (sau khi cài): `wgc` 36.0fps 0% đen, `dxgi` 39.4fps 0% đen (frame 1920x1080 →
  crop 1062x766 đúng), `printwindow` 10.8fps. Cả 3 `view_check=ok`.
- **`dxgi` giờ KHÔNG còn đen 100%** như lần đo trước → giữ làm fallback nhưng chỉ dùng khi
  đã qua kiểm tra black + khung; `wgc` vẫn là backend chính.

### Nghiệm thu Mốc 1 (mục tiêu mới, thay `rb=0`)
- `rb` **không còn là tiêu chí** (bàn tĩnh sinh `[idle]`, không sinh rebuild).
- Tiêu chí: trong 30 phút, **không có `[rebuild]` nào lúc bàn tĩnh**, `max_gap` khi đang
  có action < 800ms, `black=0%`, alt-tab đi về fps hồi ≤ 3s.

## v1.1.0 — 2026-12-10 · Mốc 1 sau lần probe thật đầu tiên

### Đã sửa (từ probe thật trên GGPoker, `GGnet.exe`, bàn `NLHP Green 01 - 100 / 200`)

1. **Bug xén ảnh** — `probe.py` + `main.py` crop theo rect màn hình cho MỌI backend,
   trong khi `wgc`/`printwindow` đã trả ảnh cửa sổ (1061x768) → còn 277x627 (mất 75%).
   → `FrameSource.coord = "window" | "screen"`, `base.to_window_view()` quyết định,
   tầng trên không đoán. Chỉ `dxgi` crop.
2. **Lệch DPI** — rect báo `right=1845` trên monitor rộng 1536 (dpi 120 = 125%):
   process DPI-unaware nên toạ độ bị ảo hoá.
   → `winapi.set_dpi_awareness()` bật per-monitor-v2 ngay khi import.
   Sau fix `wgc` có thể trả ~1326x960 (= 1061 × 1.25) — đúng, không phải xén.
3. **Ảnh mẫu thiếu** — trước chỉ lưu khi `changed` → bàn tĩnh chỉ ra 1 ảnh.
   → luôn lưu frame đầu (`<backend>_00_view.bmp`, `dxgi_00_raw.bmp`), thêm ≤5 ảnh khi đổi.
4. **`live --backend auto` ưu tiên sai** — trước chọn `printwindow` khi có `--hwnd`.
   → giờ `wgc` → `printwindow` qua `base.FallbackSource`, tự nhảy backend sau 2 lần
   rebuild thất bại, log `# chuyển backend -> ...`.
5. **Thêm `view_sanity()`** — mỗi phép đo so ảnh với kích thước mong đợi
   (với `dxgi` là phần giao rect ∩ frame), lệch > 25% → `FAIL — XÉN` ngay.
   Đồng thời cảnh báo ca "cửa sổ tràn ra ngoài màn hình".

### Đã kiểm chứng ở đây (Linux)
- `python -m py_compile` sạch toàn bộ.
- `python main.py selftest` → **8 check OK** (thêm regression: window-space không bị crop,
  screen-space crop đúng 723x752, `view_sanity` bắt đúng ca xén 277x627).
- `python tests/test_offline.py` → **OFFLINE TEST OK**: chạy `measure()` thật với 2 fake source,
  đọc lại header BMP, xác nhận `wgc`-space ra 1061x768 và `screen`-space ra 752x723.

### Chưa kiểm chứng
- Đường Win32 thật (WGC/DXGI/PrintWindow) — sandbox là Linux. Phải chạy trên máy user.

### Số đo từ máy user (v0.1.0, TRƯỚC khi fix crop — dùng tham khảo, không phải nghiệm thu)
| backend | frames | fps | changed | black | ghi chú |
|---|---|---|---|---|---|
| wgc | 141 | 33.9 | 1 | 0% | backend chính |
| dxgi | 121 | 18.4 | 1 | 100% | overlay/hardware plane → Desktop Dup không thấy |
| printwindow | 52 | 8.0 | 6 | 0% | chậm, lưới an toàn |

`affinity = 0x00` → không bị `WDA_EXCLUDEFROMCAPTURE`. Không cần capture card / mobile.

### Đang chờ từ user (để nghiệm thu Mốc 1)
1. Chạy lại: `python main.py probe --window ggpoker --seconds 6`
   → gửi `logs/probe_*.json` + `logs/frames_*/` (lần này ảnh phải đủ 1061x768 hoặc 1326x960).
2. `python main.py live --backend wgc --duration 1800 --save-dir frames`
   → nghiệm thu: `rb=0`, `black=0%`, alt-tab đi về fps hồi ≤ 3s.

### Đã loại trừ / ghi chú
- Repo `PokerAssistant` (PokerEdge Live 2.0) **không có trong workspace này** — nằm trên máy user.
  Đây là project riêng `poker-assist/`, không đụng repo đó.
- Không dùng `mss`/`PIL.ImageGrab` (chậm, hay freeze) và Tesseract (sai số).
- Python 3.12 dùng luôn, không hạ 3.11.

## v0.1.0 — 2026-12-10 · Mốc 1 khung ban đầu
- 3 backend + watchdog 3 kiểu chết (NO_FRAMES / BLACK / FROZEN) + backoff 0.5→8s
- `windows` / `probe` / `live` / `selftest`
