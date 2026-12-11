"""Backend Web Screen Share / Camera (browser -> local HTTP + WebSocket -> FrameSource).

Không gọi Win32 / WGC / DXGI / PrintWindow hay attach vào HWND của client poker.
Trình duyệt dùng getDisplayMedia() (Share Screen/Window) hoặc getUserMedia()
(Camera / USB HDMI Capture Card), nén JPEG rồi đẩy nhị phân qua WebSocket về Python.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import queue
import struct
import threading
import time
import webbrowser
from typing import Optional, Tuple

import numpy as np

from .base import COORD_WINDOW, Frame, FrameSource
from ..vision.hashcheck import is_flat

FRAME_MAGIC = b"PKAF"
FRAME_HEADER_LEN = 12  # 4B magic + <d client_ts_ms

try:
    import cv2  # type: ignore
except Exception:  # pragma: no cover - optional
    cv2 = None

try:
    from PIL import Image  # type: ignore
except Exception:  # pragma: no cover - optional
    Image = None

DEFAULT_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webshare_ui.html")


def parse_ws_frame_payload(payload: bytes) -> tuple[Optional[float], bytes]:
    """Tách header `PKAF` + `<d` client_ts_ms (nếu có) khỏi JPEG bytes."""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise TypeError("payload phải là bytes-like")
    raw = bytes(payload)
    if len(raw) >= FRAME_HEADER_LEN and raw[:4] == FRAME_MAGIC:
        (client_ts_ms,) = struct.unpack("<d", raw[4:FRAME_HEADER_LEN])
        return float(client_ts_ms), raw[FRAME_HEADER_LEN:]
    return None, raw


def decode_jpeg_to_bgr(data: bytes) -> np.ndarray:
    """Giải mã JPEG bytes thành mảng BGR uint8 (HxWx3)."""
    if not data:
        raise ValueError("JPEG rỗng")
    if cv2 is not None:
        arr = np.frombuffer(data, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError("cv2.imdecode trả None")
    elif Image is not None:
        with Image.open(io.BytesIO(data)) as pil_img:
            rgb = pil_img.convert("RGB")
            img = np.ascontiguousarray(np.asarray(rgb, dtype=np.uint8)[:, :, ::-1])
    else:  # pragma: no cover
        raise RuntimeError("Cần pillow hoặc opencv-python để giải mã JPEG")

    if img.ndim != 3 or img.shape[2] != 3 or img.shape[0] < 8 or img.shape[1] < 8:
        raise ValueError(f"Kích thước ảnh không hợp lệ: {img.shape}")
    return img


def apply_roi(
    img: np.ndarray,
    roi: Optional[Tuple[float, float, float, float]],
    normalized: bool = False,
) -> np.ndarray:
    """Cắt vùng ROI (x, y, w, h) theo pixel hoặc chuẩn hoá [0..1]."""
    if roi is None:
        return img
    h, w = img.shape[:2]
    rx, ry, rw, rh = roi
    if normalized:
        x0 = int(round(rx * w))
        y0 = int(round(ry * h))
        x1 = int(round((rx + rw) * w))
        y1 = int(round((ry + rh) * h))
    else:
        x0 = int(round(rx))
        y0 = int(round(ry))
        x1 = int(round(rx + rw))
        y1 = int(round(ry + rh))

    x0 = max(0, min(w - 1, x0))
    y0 = max(0, min(h - 1, y0))
    x1 = max(x0 + 1, min(w, x1))
    y1 = max(y0 + 1, min(h, y1))
    if x1 - x0 < 8 or y1 - y0 < 8:
        return img
    return np.ascontiguousarray(img[y0:y1, x0:x1])


def parse_roi_arg(spec: str) -> tuple[Optional[Tuple[float, float, float, float]], bool]:
    """Parse chuỗi `--roi x,y,w,h`. Nếu cả 4 số <= 1.0 và w,h > 0 -> normalized=True."""
    text = (spec or "").strip()
    if not text:
        return None, False
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 4:
        raise ValueError(f"ROI phải có dạng x,y,w,h (4 số), nhận: {spec!r}")
    vals = tuple(float(p) for p in parts)
    x, y, w, h = vals
    if x < 0 or y < 0 or w <= 0 or h <= 0:
        raise ValueError(f"ROI phải có x,y >= 0 và w,h > 0, nhận: {vals}")
    normalized = all(v <= 1.0 for v in vals)
    return vals, normalized


class WebShareSource(FrameSource):
    """Capture backend nhận frame JPEG qua WebSocket từ trình duyệt."""

    name = "webshare"
    coord = COORD_WINDOW

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8765,
        roi: Optional[Tuple[float, float, float, float]] = None,
        roi_normalized: bool = False,
        open_browser: bool = False,
        max_queue: int = 1,
        max_frame_bytes: int = 16 * 1024 * 1024,
        html_path: Optional[str] = None,
    ):
        self.host = host
        self.port = int(port)
        self._bound_port = int(port)
        self.open_browser = open_browser
        self.max_queue = max(1, int(max_queue))
        self.max_frame_bytes = int(max_frame_bytes)
        self.html_path = html_path or DEFAULT_HTML_PATH

        self._roi: Optional[Tuple[float, float, float, float]] = roi
        self._roi_normalized = bool(roi_normalized)
        self._roi_lock = threading.Lock()
        self._stat_lock = threading.Lock()

        self._q: "queue.Queue[Tuple[float, Optional[float], bytes]]" = queue.Queue(maxsize=self.max_queue)
        self._seq = 0

        # Metrics
        self.dropped_frames = 0
        self.rx_frames = 0
        self.rx_fps = 0.0
        self._rx_win_frames = 0
        self._rx_win_t0 = time.monotonic()

        self.decoded_frames = 0
        self.decode_errors = 0
        self.black_frames = 0
        self.last_frame_black = False
        self.last_resolution: Optional[Tuple[int, int]] = None
        self.last_latency_ms = 0.0
        self.client_connected = False
        self.connect_count = 0
        self.disconnect_count = 0
        self.last_source_mode = ""
        self.last_client_label = ""
        self.last_error = ""

        # Async server internals
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._runner = None
        self._site = None
        self._ws_clients: set = set()
        self._started_evt = threading.Event()
        self._start_err: Optional[BaseException] = None
        self._running = False

    @property
    def bound_port(self) -> int:
        return self._bound_port

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self._bound_port}"

    def set_roi(self, roi: Optional[Tuple[float, float, float, float]], normalized: bool = False) -> None:
        with self._roi_lock:
            self._roi = roi
            self._roi_normalized = bool(normalized)

    def clear_roi(self) -> None:
        with self._roi_lock:
            self._roi = None
            self._roi_normalized = False

    def get_roi(self) -> tuple[Optional[Tuple[float, float, float, float]], bool]:
        with self._roi_lock:
            return self._roi, self._roi_normalized

    def ingest_jpeg(self, payload: bytes, recv_ts: Optional[float] = None) -> bool:
        """Đưa 1 frame JPEG (hoặc `PKAF` + ts + JPEG) vào queue 1-slot, drop frame cũ nếu đầy."""
        if not payload or len(payload) > self.max_frame_bytes:
            return False
        client_ts_ms, jpeg_bytes = parse_ws_frame_payload(payload)
        if len(jpeg_bytes) < 2:
            return False

        now_mono = time.monotonic() if recv_ts is None else float(recv_ts)
        with self._stat_lock:
            self.rx_frames += 1
            self._rx_win_frames += 1
            dt = now_mono - self._rx_win_t0
            if dt >= 1.0:
                self.rx_fps = self._rx_win_frames / dt
                self._rx_win_frames = 0
                self._rx_win_t0 = now_mono

        item = (now_mono, client_ts_ms, jpeg_bytes)
        try:
            self._q.put_nowait(item)
        except queue.Full:
            try:
                self._q.get_nowait()
                with self._stat_lock:
                    self.dropped_frames += 1
            except queue.Empty:
                pass
            try:
                self._q.put_nowait(item)
            except queue.Full:
                with self._stat_lock:
                    self.dropped_frames += 1
                return False
        return True

    def start(self) -> None:
        if self._running and self._thread is not None and self._thread.is_alive():
            return
        self._started_evt.clear()
        self._start_err = None
        self._running = True
        self._thread = threading.Thread(target=self._serve_thread, name="pka-webshare", daemon=True)
        self._thread.start()
        if not self._started_evt.wait(timeout=5.0):
            self._running = False
            raise TimeoutError("WebShareSource khởi động HTTP/WS server quá thời gian 5s")
        if self._start_err is not None:
            self._running = False
            err = self._start_err
            self._start_err = None
            raise err
        if self.open_browser:
            try:
                webbrowser.open(self.url)
            except Exception:
                pass

    def _serve_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._async_start_server())
            self._started_evt.set()
            loop.run_forever()
        except BaseException as exc:  # noqa: BLE001
            self._start_err = exc
            self._started_evt.set()
        finally:
            try:
                loop.run_until_complete(self._async_cleanup())
            except Exception:
                pass
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()
            except Exception:
                pass
            self._loop = None
            self._running = False

    async def _async_start_server(self) -> None:
        from aiohttp import web  # noqa: PLC0415

        app = web.Application()
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/health", self._handle_health)
        app.router.add_get("/ws", self._handle_ws)

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        await site.start()
        self._runner = runner
        self._site = site
        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None)
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])

    async def _async_cleanup(self) -> None:
        for ws in list(self._ws_clients):
            try:
                await ws.close()
            except Exception:
                pass
        self._ws_clients.clear()
        if self._site is not None:
            try:
                await self._site.stop()
            except Exception:
                pass
            self._site = None
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass
            self._runner = None

    async def _handle_index(self, request):  # noqa: ANN001
        from aiohttp import web  # noqa: PLC0415

        if not os.path.exists(self.html_path):
            return web.Response(status=404, text=f"Không tìm thấy UI: {self.html_path}")
        with open(self.html_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        return web.Response(
            text=html,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_health(self, request):  # noqa: ANN001
        from aiohttp import web  # noqa: PLC0415

        with self._stat_lock:
            payload = {
                "ok": True,
                "backend": self.name,
                "connected": self.client_connected,
                "rx_frames": self.rx_frames,
                "decoded_frames": self.decoded_frames,
                "dropped_frames": self.dropped_frames,
                "rx_fps": round(self.rx_fps, 2),
                "last_frame_black": self.last_frame_black,
                "resolution": list(self.last_resolution) if self.last_resolution else None,
            }
        return web.json_response(payload)

    async def _handle_ws(self, request):  # noqa: ANN001
        from aiohttp import WSMsgType, web  # noqa: PLC0415

        ws = web.WebSocketResponse(max_msg_size=self.max_frame_bytes, heartbeat=15.0)
        await ws.prepare(request)
        self._ws_clients.add(ws)
        with self._stat_lock:
            self.client_connected = True
            self.connect_count += 1

        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    self.ingest_jpeg(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    self._handle_ws_text(ws, msg.data)
                elif msg.type == WSMsgType.ERROR:
                    with self._stat_lock:
                        self.last_error = str(ws.exception() or "ws error")
        finally:
            self._ws_clients.discard(ws)
            with self._stat_lock:
                self.client_connected = bool(self._ws_clients)
                self.disconnect_count += 1
        return ws

    def _handle_ws_text(self, ws, text: str) -> None:  # noqa: ANN001
        try:
            data = json.loads(text)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        mtype = data.get("type")
        if mtype == "roi":
            roi_val = data.get("roi")
            if roi_val is None:
                self.clear_roi()
            elif isinstance(roi_val, (list, tuple)) and len(roi_val) == 4:
                try:
                    nums = tuple(float(v) for v in roi_val)
                    if nums[2] > 0 and nums[3] > 0:
                        self.set_roi(nums, normalized=bool(data.get("normalized", True)))
                except (TypeError, ValueError):
                    pass
        elif mtype == "meta":
            with self._stat_lock:
                self.last_source_mode = str(data.get("mode", ""))[:32]
                self.last_client_label = str(data.get("label", ""))[:120]
        elif mtype == "client_log":
            with self._stat_lock:
                self.last_error = str(data.get("text", ""))[:300]
        elif mtype == "ping":
            pong = json.dumps({
                "type": "pong",
                "ts": data.get("ts"),
                "server_ts": time.time() * 1000.0,
            })
            self._send_ws_text_async(ws, pong)

    def _send_ws_text_async(self, ws, text: str) -> None:  # noqa: ANN001
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        async def _send():
            if not ws.closed:
                try:
                    await ws.send_str(text)
                except Exception:
                    pass

        try:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_send(), loop=loop))
        except Exception:
            pass

    def push_status(self, payload: dict) -> None:
        """Đẩy trạng thái/kết quả phân tích JSON về mọi trình duyệt đang nối WS."""
        msg = dict(payload)
        msg.setdefault("type", "status")
        self._broadcast_json(msg)

    def push_log(self, text: str, level: str = "info", ts: float = 0.0) -> None:
        """Đẩy 1 dòng log real-time về panel web."""
        self._broadcast_json({
            "type": "log",
            "level": level,
            "text": str(text),
            "ts": round(float(ts), 2),
        })

    def _broadcast_json(self, payload: dict) -> None:
        loop = self._loop
        if loop is None or loop.is_closed() or not self._ws_clients:
            return
        text = json.dumps(payload, ensure_ascii=False)

        async def _send_all():
            for ws in list(self._ws_clients):
                if ws.closed:
                    continue
                try:
                    await ws.send_str(text)
                except Exception:
                    pass

        try:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_send_all(), loop=loop))
        except Exception:
            pass

    def grab(self, timeout: float = 0.5) -> Optional[Frame]:
        try:
            recv_mono, client_ts_ms, jpeg_bytes = self._q.get(timeout=timeout)
        except queue.Empty:
            return None

        try:
            img = decode_jpeg_to_bgr(jpeg_bytes)
        except Exception as exc:  # noqa: BLE001
            with self._stat_lock:
                self.decode_errors += 1
                self.last_error = f"decode: {exc}"[:200]
            return None

        roi, roi_norm = self.get_roi()
        if roi is not None:
            img = apply_roi(img, roi, normalized=roi_norm)

        black = is_flat(img)
        if client_ts_ms is not None:
            lat = time.time() * 1000.0 - client_ts_ms
            if lat < 0.0 or lat > 60000.0:
                lat = max(0.0, (time.monotonic() - recv_mono) * 1000.0)
        else:
            lat = max(0.0, (time.monotonic() - recv_mono) * 1000.0)

        with self._stat_lock:
            self.decoded_frames += 1
            self.last_frame_black = black
            if black:
                self.black_frames += 1
            self.last_resolution = (int(img.shape[1]), int(img.shape[0]))
            self.last_latency_ms = float(lat)

        self._seq += 1
        return Frame(image=img, ts=recv_mono, seq=self._seq)

    def _drain_queue(self) -> None:
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break

    def stop(self) -> None:
        self._running = False
        loop = self._loop
        thread = self._thread
        if loop is not None and not loop.is_closed():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._async_cleanup(), loop)
                fut.result(timeout=3.0)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        self._thread = None
        self._drain_queue()

    def restart(self) -> None:
        """Xả queue cũ; giữ nguyên HTTP/WS server để không làm mất phiên Share Screen của browser."""
        if self._thread is not None and self._thread.is_alive() and self._loop is not None:
            self._drain_queue()
            self._broadcast_json({"type": "reset"})
            return
        self.stop()
        time.sleep(0.15)
        self.start()
