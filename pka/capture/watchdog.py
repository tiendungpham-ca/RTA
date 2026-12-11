"""Watchdog v1.2 — phân biệt "không có frame" với "session chết".

BÀI HỌC TỪ LOG THẬT (live_20261210_045420.log, GGPoker, wgc, 516s):
  5 lần rebuild, và CẢ 5 đều là "no frame 1562ms" — tức là đúng bằng ngưỡng stale 1500ms
  + timeout grab. Ngay trước mỗi lần rebuild vẫn có frame đều (fps 15-26), sau rebuild
  frame về lại bình thường, không hề có error, không black, không đổi backend.
  => Session KHÔNG chết. WGC chỉ ngừng đẩy frame khi client thôi present (bàn tĩnh /
     client throttle render). Watchdog cũ coi đó là chết -> teardown một session đang tốt.

  Tệ hơn: backoff tăng theo self.rebuilds và KHÔNG BAO GIỜ reset, nên mỗi báo động sai
  sau đó đắt hơn: log cho thấy khe hụt 2.1s -> 2.0s -> 3.6s -> 5.3s -> 9.4s.
  Tổng chết 22.4s/516s = 4.3%. Đây chính là "capture đứng vài giây" mà người dùng thấy.

NGUYÊN TẮC MỚI: không có frame KHÔNG đủ để kết luận. Phải có phán quyết độc lập
(heartbeat PrintWindow) trả lời: cửa sổ còn sống không, và nội dung có đang đổi không.

  STALLED  : không có frame, heartbeat nói cửa sổ sống + nội dung KHÔNG đổi
             -> bàn tĩnh thật. KHÔNG rebuild, chỉ chờ. (trước đây rebuild sai ở đây)
  STALE    : không có frame, nhưng heartbeat thấy nội dung ĐANG đổi
             -> backend thật sự tắc. Rebuild ngay (phát hiện ~200-400ms, không đợi 1.5s).
  NO_FRAMES: không có frame quá hard_ms và heartbeat cũng không trả lời
             -> coi như session chết. Rebuild.
  BLACK    : frame phẳng liên tục -> bị loại khỏi capture. Rebuild vô ích, phải đổi đường.
  FROZEN   : frame về đều nhưng hash không đổi -> chưa chắc lỗi (bàn tĩnh). Chỉ cảnh báo.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Sequence


class Failure(str, Enum):
    NONE = "none"
    STALLED = "stalled"      # im lặng nhưng cửa sổ sống + nội dung tĩnh -> chờ, đừng rebuild
    STALE = "stale"          # im lặng nhưng nội dung đang đổi -> backend tắc, rebuild ngay
    NO_FRAMES = "no_frames"  # im lặng + heartbeat chết/không biết -> session chết
    BLACK = "black"
    FROZEN = "frozen"


class Decision(str, Enum):
    WAIT = "wait"            # tiếp tục chờ, không làm gì
    REBUILD = "rebuild"      # teardown + init lại backend
    IDLE = "idle"            # bàn tĩnh thật, chờ frame tiếp theo (có log, không rebuild)


# heartbeat nói gì về cửa sổ trong lúc backend im lặng
HB_UNKNOWN = "unknown"
HB_SAME = "same"       # sống, nội dung không đổi
HB_CHANGED = "changed"  # sống, nội dung ĐANG đổi
HB_DEAD = "dead"       # không lấy được ảnh / cửa sổ biến mất


@dataclass
class WatchdogConfig:
    stale_ms: int = 1500          # im lặng bao lâu thì bắt đầu hỏi heartbeat
    hard_ms: int = 6000           # im lặng + heartbeat không biết -> coi là chết
    frozen_ms: int = 4000         # frame về nhưng hash không đổi (chỉ cảnh báo)
    black_run: int = 30           # số frame phẳng liên tiếp
    healthy_reset_s: float = 15.0  # chạy tốt liên tục bao lâu thì xoá fail_streak
    soft_backoff_s: Sequence[float] = (0.20, 0.40, 0.80, 1.00)   # tắc tạm
    hard_backoff_s: Sequence[float] = (0.50, 1.00, 2.00, 4.00, 8.00)  # chết thật
    gap_ms: int = 500             # khe hụt đáng ghi lại
    black_give_up: int = 3        # thử đổi backend tối đa ngần này lần khi frame phẳng


class Watchdog:
    def __init__(self, cfg: Optional[WatchdogConfig] = None, clock=time.monotonic):
        self.cfg = cfg or WatchdogConfig()
        self.clock = clock
        self.reset()

    # ---------------- lifecycle ----------------
    def reset(self) -> None:
        now = self.clock()
        self.frames = 0
        self.changed_frames = 0
        self.black_frames = 0
        self.errors = 0
        self.rebuilds = 0            # tổng số lần rebuild (thống kê)
        self.fail_streak = 0         # số lần rebuild LIÊN TIẾP không có quãng khoẻ ở giữa
        self.black_run = 0
        self.black_rebuilds = 0
        self.t0 = now
        self.last_frame_ts = now
        self.last_change_ts = now
        self.healthy_since = now     # mốc bắt đầu quãng chạy tốt
        self.last_error = ""
        self.hb_state = HB_UNKNOWN
        self.hb_polls = 0
        self.gaps: list[float] = []
        self.max_gap_ms = 0.0
        self.idle_s = 0.0
        self._idle_since: Optional[float] = None
        self.fps = 0.0
        self._win_frames = 0
        self._win_t0 = now

    # ---------------- input ----------------
    def on_frame(self, changed: bool = True, black: bool = False) -> None:
        now = self.clock()
        gap_ms = (now - self.last_frame_ts) * 1000.0
        if self.frames:  # bỏ qua frame đầu tiên
            if gap_ms >= self.cfg.gap_ms:
                self.gaps.append(gap_ms)
                self.max_gap_ms = max(self.max_gap_ms, gap_ms)
        if self._idle_since is not None:
            self.idle_s += now - self._idle_since
            self._idle_since = None

        self.frames += 1
        self._win_frames += 1
        self.last_frame_ts = now
        self.hb_state = HB_UNKNOWN
        if changed:
            self.changed_frames += 1
            self.last_change_ts = now
        self.black_run = self.black_run + 1 if black else 0
        if black:
            self.black_frames += 1
        dt = now - self._win_t0
        if dt >= 1.0:
            self.fps = self._win_frames / dt
            self._win_frames = 0
            self._win_t0 = now

        # chạy tốt liên tục đủ lâu -> xoá streak, backoff về mức thấp nhất
        if self.fail_streak and (now - self.healthy_since) >= self.cfg.healthy_reset_s:
            self.fail_streak = 0
            self.healthy_since = now

    def on_error(self, err: object = "") -> None:
        self.errors += 1
        self.last_error = str(err)[:300]

    def on_heartbeat(self, alive: bool, content_changed: bool) -> None:
        """Kết quả phán quyết độc lập (PrintWindow) trong lúc backend im lặng."""
        self.hb_polls += 1
        if not alive:
            self.hb_state = HB_DEAD
        elif content_changed:
            self.hb_state = HB_CHANGED
        else:
            self.hb_state = HB_SAME

    # ---------------- output ----------------
    def since_frame_ms(self) -> float:
        return (self.clock() - self.last_frame_ts) * 1000.0

    def state(self) -> Failure:
        now = self.clock()
        since = (now - self.last_frame_ts) * 1000.0
        if since >= self.cfg.stale_ms:
            if self.hb_state == HB_DEAD:
                return Failure.NO_FRAMES
            if self.hb_state == HB_CHANGED:
                return Failure.STALE
            if self.hb_state == HB_SAME:
                return Failure.STALLED
            return Failure.NO_FRAMES if since >= self.cfg.hard_ms else Failure.STALLED
        if self.black_run >= self.cfg.black_run:
            return Failure.BLACK
        if (now - self.last_change_ts) * 1000.0 >= self.cfg.frozen_ms:
            return Failure.FROZEN
        return Failure.NONE

    def decision(self) -> Decision:
        """Quyết định duy nhất mà vòng live cần hỏi. Không có frame != phải rebuild."""
        st = self.state()
        if st in (Failure.NO_FRAMES,):
            return Decision.REBUILD
        if st is Failure.STALE:
            return Decision.REBUILD
        if st is Failure.BLACK:
            # Rebuild không cứu được WDA_EXCLUDEFROMCAPTURE, nhưng thử vài lần để
            # FallbackSource có cơ hội đổi sang backend khác, rồi thôi (khỏi lặp vô ích).
            return Decision.REBUILD if self.black_rebuilds < self.cfg.black_give_up else Decision.WAIT
        if st is Failure.STALLED:
            if self._idle_since is None:
                self._idle_since = self.clock()
            return Decision.IDLE
        return Decision.WAIT

    def is_hard(self) -> bool:
        """Rebuild vì chết thật (backoff dài) hay vì tắc tạm (backoff ngắn)?"""
        return self.state() is Failure.NO_FRAMES

    def backoff(self) -> float:
        seq = self.cfg.hard_backoff_s if self.is_hard() else self.cfg.soft_backoff_s
        idx = min(self.fail_streak, len(seq) - 1)
        return float(seq[idx])

    def note_rebuild(self) -> None:
        """Gọi sau khi đã rebuild xong: coi như timeline bắt đầu lại."""
        was_black = self.black_run >= self.cfg.black_run
        self.rebuilds += 1
        self.fail_streak += 1
        if was_black:
            self.black_rebuilds += 1
        now = self.clock()
        self.last_frame_ts = now
        self.last_change_ts = now
        self.healthy_since = now
        self.black_run = 0
        self.hb_state = HB_UNKNOWN

    def note_rebuild_failed(self) -> None:
        """Gọi khi src.restart() lỗi: không reset last_frame_ts để thử lại nhanh."""
        self.rebuilds += 1
        self.fail_streak += 1
        self.hb_state = HB_UNKNOWN

    def snapshot(self) -> dict:
        now = self.clock()
        st = self.state()
        idle = self.idle_s + ((now - self._idle_since) if self._idle_since is not None else 0.0)
        gaps = sorted(self.gaps)
        return {
            "state": st.value,
            "frames": self.frames,
            "changed_frames": self.changed_frames,
            "black_frames": self.black_frames,
            "black_pct": (100.0 * self.black_frames / self.frames) if self.frames else 0.0,
            "fps": round(self.fps, 1),
            "errors": self.errors,
            "rebuilds": self.rebuilds,
            "fail_streak": self.fail_streak,
            "uptime_s": round(now - self.t0, 1),
            "since_last_frame_ms": round((now - self.last_frame_ts) * 1000.0, 1),
            "since_change_ms": round((now - self.last_change_ts) * 1000.0, 1),
            "last_error": self.last_error,
            "hb_state": self.hb_state,
            "hb_polls": self.hb_polls,
            "max_gap_ms": round(self.max_gap_ms, 0),
            "gaps_over_500ms": len(self.gaps),
            "gap_p50_ms": round(gaps[len(gaps) // 2], 0) if gaps else 0,
            "gap_p95_ms": round(gaps[int(len(gaps) * 0.95)] , 0) if gaps else 0,
            "idle_s": round(idle, 1),
            "idle_pct": round(100.0 * idle / max(1e-6, now - self.t0), 1),
        }
