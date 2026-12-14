"""弹幕采集：会话管理、落盘（JSONL + SQLite 索引）与事件分发。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from typing import Any, Callable
from uuid import uuid4

from .. import paths
from ..logbook import LOG, log

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id   TEXT PRIMARY KEY,
    platform     TEXT,
    room_key     TEXT,
    anchor       TEXT,
    started_at   REAL,
    ended_at     REAL,
    count        INTEGER DEFAULT 0,
    jsonl_path   TEXT,
    video_dir    TEXT
);
CREATE TABLE IF NOT EXISTS danmaku (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   TEXT,
    ts_ms        INTEGER,
    offset_ms    INTEGER,
    type         TEXT,
    user_id      TEXT,
    nickname     TEXT,
    content      TEXT,
    color        INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_danmaku_session ON danmaku(session_id);
CREATE INDEX IF NOT EXISTS idx_danmaku_offset ON danmaku(session_id, offset_ms);
"""


class DanmakuStore:
    """SQLite 索引 + JSONL 明细。线程安全。"""

    def __init__(self, db_path: str | None = None):
        self.path = db_path or os.path.join(paths.danmaku_dir(), "danmaku.db")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        # 老的 danmaku.db 没有 color 列：就地补上，避免升级后写入报错
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(danmaku)")}
        if "color" not in cols:
            self._conn.execute("ALTER TABLE danmaku ADD COLUMN color INTEGER DEFAULT 0")
        # 更老的库还带着 platform/room_key/gift_name/gift_count/repeat 这几列，
        # 现在弹幕行不再写它们，直接删掉，别让旧库留一堆永远为 NULL 的列
        for name in ("platform", "room_key", "gift_name", "gift_count", "repeat"):
            if name in cols:
                try:
                    self._conn.execute(f"ALTER TABLE danmaku DROP COLUMN {name}")
                except sqlite3.Error:
                    pass
        self._conn.commit()

    def start_session(self, session_id: str, platform: str, room_key: str,
                      anchor: str, jsonl_path: str, video_dir: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO sessions"
                "(session_id, platform, room_key, anchor, started_at, jsonl_path, video_dir)"
                " VALUES (?,?,?,?,?,?,?)",
                (session_id, platform, room_key, anchor, time.time(), jsonl_path, video_dir),
            )
            self._conn.commit()

    def end_session(self, session_id: str, count: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET ended_at=?, count=? WHERE session_id=?",
                (time.time(), count, session_id),
            )
            self._conn.commit()

    def insert(self, session_id: str, row: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO danmaku(session_id, ts_ms, offset_ms, type,"
                " user_id, nickname, content, color)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    session_id, row.get("ts_ms", 0), row.get("offset_ms", 0),
                    row.get("type", "chat"), row.get("user_id", ""),
                    row.get("nickname", ""), row.get("content", ""),
                    int(row.get("color") or 0),
                ),
            )

    def commit(self) -> None:
        with self._lock:
            self._conn.commit()

    def count(self) -> int:
        with self._lock:
            cur = self._conn.execute("SELECT COUNT(*) FROM danmaku")
            return int(cur.fetchone()[0])

    def sessions(self, limit: int = 100) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT session_id, platform, room_key, anchor, started_at, ended_at, count, jsonl_path"
                " FROM sessions ORDER BY started_at DESC LIMIT ?", (limit,))
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


STORE = DanmakuStore()


def _safe_name(text: str) -> str:
    bad = '\\/:*?"<>|\r\n\t'
    out = "".join("_" if ch in bad else ch for ch in (text or "")).strip(" .")
    return out or "未知主播"


# 这些异常都表示「连接被对端关掉 / 读不到了」。平台会按空闲时长或会话时长
# 主动收线（虎牙几分钟一次、B 站同样、斗鱼 120 秒没心跳就掐），属于弹幕
# 服务的常态，不是故障：按可恢复处理，静默重连，不当成错误上报。
_TRANSIENT_CLOSE = {
    "ConnectionClosedError", "ConnectionClosedOK", "ConnectionClosed",
    "ConnectionError", "ConnectionResetError", "ConnectionAbortedError",
    "IncompleteReadError", "TimeoutError", "OSError", "EOFError",
}


def _is_transient_close(exc: BaseException) -> bool:
    """连接被对端关闭之类的可恢复异常？"""
    for klass in type(exc).__mro__:
        if klass.__name__ in _TRANSIENT_CLOSE:
            return True
    return False


class DanmakuSession:
    """一个直播场次的弹幕采集会话。"""

    def __init__(self, client, platform: str, room_key: str, anchor: str,
                 video_dir: str, room_id: str, on_event: Callable[[dict], None],
                 danmaku_dir: str = "", segment_seconds: int = 0,
                 external_parts: bool = False,
                 position: Callable[[], int] | None = None):
        self.client = client
        self.platform = platform
        self.room_key = room_key
        self.anchor = anchor
        self.video_dir = video_dir
        self.room_id = room_id
        self.on_event = on_event
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        # 同一秒内「停止 → 再开始」会撞到相同的 session_id：
        # 两份会话共用一个 JSONL 与一行 DB 记录，条数就会一会儿大一会儿小。
        # 追加 4 位随机串保证每次录制都有独立会话。
        self.session_id = f"{platform}_{_safe_name(anchor)}_{stamp}_{uuid4().hex[:4]}"
        # 弹幕明细默认跟着视频走（这次录制的视频目录下的 danmaku/），
        # 用户也可以在「设置 → 弹幕保存路径」里指定一个统一目录。
        if danmaku_dir:
            folder = os.path.join(danmaku_dir, platform, _safe_name(anchor))
        elif video_dir:
            folder = os.path.join(video_dir, "danmaku")
        else:
            folder = os.path.join(paths.danmaku_dir(), platform, _safe_name(anchor))
        self._folder = folder
        # 弹幕跟着视频分段：每过「分段时长」就换一个 jsonl，
        # 这样一场直播的弹幕和同一场的 N 个视频文件一一对应。
        self.segment_seconds = max(0, int(segment_seconds or 0))
        # external_parts=True：分段由录制端（视频成品发布时）驱动，
        # 保证「弹幕文件数 == 视频段数」，而不是按墙钟时间自己切。
        self.external_parts = bool(external_parts)
        self.seg_index = 0
        self._part_started = False
        self.jsonl_parts: list[str] = []
        self.jsonl_path = self._part_path(0)
        self.count = 0
        self.status = "connecting"
        self._t0 = time.time()
        # 可选的外部时钟：返回「当前已录内容的媒体位置（毫秒）」。
        # 虎牙 FLV 用视频自己的时间戳算 offset，避免 CDN 缓冲导致整体偏移。
        self.position = position
        self._last_pos = 0
        self._task = None

    def _part_path(self, index: int) -> str:
        """第 index 段的弹幕文件路径。"""
        if self.segment_seconds <= 0 and not self.external_parts:
            return os.path.join(self._folder, f"{self.session_id}.jsonl")
        return os.path.join(self._folder, f"{self.session_id}_part{index:03d}.jsonl")

    def _rotate(self, index: int) -> None:
        """切到第 index 段：换文件、记日志。"""
        path = self._part_path(index)
        if path == self.jsonl_path:
            return
        self.seg_index = index
        self.jsonl_path = path
        # 文件是第一次写入时才落盘的（这一声「另存」也留到那时候再打，
        # 否则某段没人说话会打出一个根本不存在的文件）
        self._part_started = False
        os.makedirs(self._folder, exist_ok=True)

    # ---------- 生命周期 ----------
    async def start(self) -> None:
        import asyncio

        os.makedirs(os.path.dirname(self.jsonl_path), exist_ok=True)
        self._part_started = False
        self.jsonl_parts = [self.jsonl_path]
        STORE.start_session(self.session_id, self.platform, self.room_key,
                            self.anchor, self.jsonl_path, self.video_dir)
        self.status = "live"
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        import asyncio

        backoff = 1.0
        while self.status != "stopped":
            started = time.time()
            self.status = "live"
            try:
                await self.client.run(self.emit)
                self.status = "closed"
            except asyncio.CancelledError:
                self.status = "stopped"
                raise
            except Exception as exc:  # noqa: BLE001
                self.status = "retry"
                if _is_transient_close(exc):
                    # 服务端收线是常态：只留一条 INFO，不说「中断」，
                    # 免得一次正常的周期重连看起来像故障。
                    log("INFO", f"[弹幕] {self.anchor} 连接被服务端收线"
                                f"（这次连了 {int(time.time() - started)} 秒），自动重连")
                else:
                    log("WARN", f"[弹幕] {self.anchor} 连接中断：{type(exc).__name__}: {exc}")
            if self.status == "stopped":
                break
            # 连得够久（≥60 秒）只是服务端周期性收线，立刻重连；
            # 刚连上就断才指数退避，避免对着故障端口空转。
            if time.time() - started >= 60:
                backoff = 1.0
            else:
                backoff = min(max(backoff, 1.0) * 2, 60.0)
            await asyncio.sleep(backoff)
            if self.status != "stopped":
                self.status = "live"

    async def stop(self) -> None:
        self.status = "stopped"
        if self._task:
            self._task.cancel()
            try:
                import asyncio

                await self._task
            except BaseException:
                pass
            self._task = None
        STORE.end_session(self.session_id, self.count)
        if len(self.jsonl_parts) > 1:
            log("INFO", f"[弹幕] {self.anchor} 已停止，本次共 {self.count} 条，"
                        f"{len(self.jsonl_parts)} 个分文件 → {os.path.dirname(self.jsonl_path)}")
        else:
            log("INFO", f"[弹幕] {self.anchor} 已停止，本次共 {self.count} 条 → {self.jsonl_path}")

    def _offset_ms(self, now: float) -> int:
        """这条弹幕对应视频里的第几毫秒。

        有外部时钟（虎牙 FLV）就按视频自己的媒体时间戳走，只允许前进；
        没有（ffmpeg 拉流的平台）就退回墙钟，从这场开录算起。
        """
        if self.position is None:
            return int((now - self._t0) * 1000)
        try:
            pos = int(self.position())
        except Exception:  # noqa: BLE001
            pos = 0
        if pos < self._last_pos:
            pos = self._last_pos
        self._last_pos = pos
        return pos

    # ---------- 事件 ----------
    def emit(self, evt: dict[str, Any]) -> None:
        now = time.time()
        ts_ms = int(now * 1000)
        row = {
            "session_id": self.session_id,
            "ts_ms": ts_ms,
            "offset_ms": self._offset_ms(now),
            "type": evt.get("type", "chat"),
            "user_id": str(evt.get("user_id") or ""),
            "nickname": evt.get("nickname") or "",
            "content": evt.get("content") or "",
            # 弹幕颜色 0xRRGGBB；0 = 平台默认色（白色），前端按默认渲染
            "color": int(evt.get("color") or 0) & 0xFFFFFF,
        }
        # 到了下一段就换文件：offset_ms 是视频里的位置，除以分段时长就是段号
        if self.segment_seconds > 0 and not self.external_parts:
            index = int(row["offset_ms"] // (self.segment_seconds * 1000))
            if index != self.seg_index:
                self._rotate(index)
        if not self._part_started:
            # 第一次写这一段的文件：这时候文件才真的会出现，日志也才准
            self._part_started = True
            if self.jsonl_path not in self.jsonl_parts:
                self.jsonl_parts.append(self.jsonl_path)
            if self.external_parts or self.segment_seconds > 0:
                log("INFO", f"[弹幕] {self.anchor} 第 {self.seg_index + 1} 段的弹幕写入："
                            f"{os.path.basename(self.jsonl_path)}")
        self.count += 1
        try:
            with open(self.jsonl_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass
        try:
            STORE.insert(self.session_id, row)
            if self.count % 40 == 0:
                STORE.commit()
        except sqlite3.Error:
            pass
        if self.on_event:
            try:
                self.on_event({"roomId": self.room_id, "count": self.count, **row})
            except Exception:
                pass


# ---------- 平台客户端注册 ----------

def create_client(platform: str, url: str, cookie: str = "", room_id: str = ""):
    from .bilibili import BilibiliDanmaku
    from .douyu import DouyuDanmaku
    from .douyin import DouyinDanmaku
    from .huya import HuyaDanmaku

    makers = {
        "bilibili": BilibiliDanmaku,
        "douyu": DouyuDanmaku,
        "douyin": DouyinDanmaku,
        "huya": HuyaDanmaku,
    }
    maker = makers.get(platform)
    if maker is None:
        return None
    if platform == "douyu":
        # 斗鱼短房号（85200）在弹幕服务器上收不到消息，要用解析出的真实房号
        return maker(url, cookie, room_id=room_id)
    return maker(url, cookie)


def journal_path(platform: str, anchor: str, stamp: str, video_dir: str = "") -> str:
    """弹幕明细路径：优先落在视频目录下的 danmaku/，否则退回 data/danmaku。"""
    folder = (os.path.join(video_dir, "danmaku") if video_dir
              else os.path.join(paths.danmaku_dir(), platform, _safe_name(anchor)))
    return os.path.join(folder, f"{platform}_{_safe_name(anchor)}_{stamp}.jsonl")


__all__ = ["DanmakuSession", "DanmakuStore", "STORE", "create_client", "journal_path", "LOG"]
