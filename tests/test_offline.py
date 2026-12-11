"""Test offline cho WebShare backend + hashcheck + save_bmp.

Chạy:
    python tests/test_offline.py
"""

from __future__ import annotations

import asyncio
import io
import os
import struct
import sys
import tempfile
import time

import aiohttp
import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pka.capture.base import COORD_WINDOW, save_bmp  # noqa: E402
from pka.capture.webshare import (  # noqa: E402
    FRAME_MAGIC,
    WebShareSource,
    decode_jpeg_to_bgr,
    parse_roi_arg,
)
from pka.vision.hashcheck import ChangeTracker  # noqa: E402


def _encode_bgr_jpeg(bgr: np.ndarray, quality: int = 95) -> bytes:
    rgb = bgr[:, :, ::-1]
    buf = io.BytesIO()
    Image.fromarray(rgb, mode="RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _make_pkaf_payload(bgr: np.ndarray, ts_ms: float = 1234567.0) -> bytes:
    return FRAME_MAGIC + struct.pack("<d", ts_ms) + _encode_bgr_jpeg(bgr)


def run() -> int:
    ok = True

    # 1) Decode JPEG -> BGR (kiểm tra đúng thứ tự kênh B, G, R)
    quad = np.zeros((120, 160, 3), dtype=np.uint8)
    quad[:60, :80] = (255, 0, 0)      # top-left: Blue
    quad[:60, 80:] = (0, 255, 0)      # top-right: Green
    quad[60:, :80] = (0, 0, 255)      # bottom-left: Red
    quad[60:, 80:] = (240, 240, 240)  # bottom-right: White
    dec = decode_jpeg_to_bgr(_encode_bgr_jpeg(quad, quality=98))
    if dec.shape != (120, 160, 3) or dec.dtype != np.uint8:
        print(f"FAIL [webshare decode]: shape/dtype sai {dec.shape} {dec.dtype}"); ok = False
    b_tl = dec[30, 40]
    g_tr = dec[30, 120]
    r_bl = dec[90, 40]
    if not (b_tl[0] > 200 and b_tl[2] < 40 and g_tr[1] > 200 and r_bl[2] > 200 and r_bl[0] < 40):
        print(f"FAIL [webshare decode]: sai thứ tự kênh BGR: TL={b_tl} TR={g_tr} BL={r_bl}"); ok = False
    else:
        print("OK   [webshare decode] JPEG -> BGR đúng thứ tự kênh và kích thước 160x120")

    # 2) Anti-OOM drop frame khi queue 1-slot đầy
    src = WebShareSource(max_queue=1)
    if src.coord != COORD_WINDOW:
        print(f"FAIL [webshare coord]: {src.coord} != {COORD_WINDOW}"); ok = False
    for idx in range(5):
        img = quad.copy()
        img[20:40, 20:40] = (idx * 50, 200, 10)
        src.ingest_jpeg(_make_pkaf_payload(img, ts_ms=time.time() * 1000.0))
    if src.rx_frames != 5 or src.dropped_frames != 4:
        print(f"FAIL [webshare drop]: rx={src.rx_frames} drop={src.dropped_frames} (phải 5 và 4)"); ok = False
    latest = src.grab(timeout=0.2)
    if latest is None or latest.shape != (120, 160):
        print(f"FAIL [webshare grab]: frame trả về sai {latest}"); ok = False
    elif src.grab(timeout=0.05) is not None:
        print("FAIL [webshare queue]: queue phải rỗng sau khi grab frame mới nhất"); ok = False
    else:
        print(f"OK   [webshare drop] rx={src.rx_frames} dropped={src.dropped_frames} (giữ đúng frame mới nhất)")

    # 3) ROI crop chuẩn hoá
    roi_n, is_norm = parse_roi_arg("0.25,0.25,0.5,0.5")
    if not is_norm or roi_n != (0.25, 0.25, 0.5, 0.5):
        print(f"FAIL [webshare roi parse]: {roi_n} norm={is_norm}"); ok = False
    src.set_roi(roi_n, normalized=is_norm)
    src.ingest_jpeg(_make_pkaf_payload(quad))
    cropped = src.grab(timeout=0.2)
    if cropped is None or cropped.shape != (60, 80):
        print(f"FAIL [webshare roi crop]: shape={None if cropped is None else cropped.shape} (phải 60x80)"); ok = False
    else:
        print("OK   [webshare roi] crop chuẩn hoá ra đúng 80x60")
    src.clear_roi()

    # 4) Phát hiện frame đen + ChangeTracker / GridDelta
    tracker = ChangeTracker()
    black_img = np.zeros((120, 160, 3), dtype=np.uint8)
    src.ingest_jpeg(_make_pkaf_payload(black_img))
    f_blk = src.grab(timeout=0.2)
    _, is_blk = tracker.update(f_blk.image)
    if not (f_blk is not None and src.last_frame_black and is_blk):
        print("FAIL [webshare black]: không phát hiện frame đen"); ok = False

    base_tbl = np.full((240, 320, 3), 35, dtype=np.uint8)
    base_tbl[:40, :] = 120
    act_tbl = base_tbl.copy()
    act_tbl[160:220, 200:280] = 230
    src.ingest_jpeg(_make_pkaf_payload(base_tbl))
    f1 = src.grab(timeout=0.2)
    tracker.update(f1.image)
    src.ingest_jpeg(_make_pkaf_payload(act_tbl))
    f2 = src.grab(timeout=0.2)
    chg, blk2 = tracker.update(f2.image)
    if not chg or blk2 or tracker.last_cells == 0 or not tracker.last_bboxes:
        print(f"FAIL [webshare tracker]: chg={chg} blk={blk2} cells={tracker.last_cells}"); ok = False
    else:
        print(f"OK   [webshare tracker] phát hiện black + ChangeTracker cells={tracker.last_cells} bboxes={len(tracker.last_bboxes)}")

    # 5) save_bmp ghi đúng kích thước
    with tempfile.TemporaryDirectory() as tmp:
        bmp_path = os.path.join(tmp, "view.bmp")
        save_bmp(bmp_path, act_tbl)
        with open(bmp_path, "rb") as fh:
            head = fh.read(26)
        bw, bh = struct.unpack("<ii", head[18:26])
        if (abs(bw), abs(bh)) != (320, 240):
            print(f"FAIL [save_bmp]: {(bw, bh)} != (320, 240)"); ok = False
        else:
            print("OK   [save_bmp] ghi BMP 320x240 đúng header")

    # 6) Loopback HTTP (/ + /health) + WebSocket binary PKAF + ROI + push_status
    srv = WebShareSource(host="127.0.0.1", port=0, max_queue=1)
    srv.start()
    try:
        async def _roundtrip():
            async with aiohttp.ClientSession() as sess:
                async with sess.get(srv.url + "/") as resp:
                    html = await resp.text()
                    assert resp.status == 200
                    assert "getDisplayMedia" in html and "getUserMedia" in html

                async with sess.get(srv.url + "/health") as resp:
                    hdata = await resp.json()
                    assert resp.status == 200 and hdata.get("ok") is True

                async with sess.ws_connect(srv.url + "/ws") as ws:
                    await ws.send_json({"type": "roi", "roi": [0.25, 0.25, 0.5, 0.5], "normalized": True})
                    await asyncio.sleep(0.05)
                    assert srv.get_roi() == ((0.25, 0.25, 0.5, 0.5), True)
                    await ws.send_json({"type": "roi", "roi": None})
                    await asyncio.sleep(0.05)
                    assert srv.get_roi()[0] is None

                    await ws.send_bytes(_make_pkaf_payload(act_tbl, ts_ms=time.time() * 1000.0))
                    got_frame = None
                    for _ in range(20):
                        got_frame = srv.grab(timeout=0.1)
                        if got_frame is not None:
                            break
                    assert got_frame is not None and got_frame.shape == (240, 320)

                    srv.push_status({"fps": 15.0, "state": "none", "black_pct": 0.0})
                    msg = await ws.receive_json(timeout=2.0)
                    assert msg.get("type") == "status" and msg.get("fps") == 15.0

        asyncio.run(_roundtrip())
        print(f"OK   [webshare ws] HTTP / + /health + WS binary frame + ROI + push_status OK (port={srv.bound_port})")
    except Exception as exc:
        print(f"FAIL [webshare ws]: {exc}"); ok = False
    finally:
        srv.stop()

    print("OFFLINE TEST OK" if ok else "OFFLINE TEST FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run())
