"""虎牙 FLV 长直连录制内核：读流 → 按时间戳去重 → 安全拼接。

和「ffmpeg 拉一段、退出、再拉一段」不同，这里把一次直播当成**一条持续的数据流**：
多条 CDN 连接读到的 FLV tag 写进**同一个文件**，连接断开处靠时间戳去重把回灌的
重复帧丢掉（原生的「接收 → 校验 → 拼接」）。

三个不变量：

* **同一路流的时间戳单调**。每条连接各自的 FLV 头（9 字节 + PreviousTagSize0）只
  在文件开头写一次，后续连接的媒体 tag 直接接在后面；音/视频分别记录「已写入的
  最大时间戳」，新 tag 的时间戳不大于它就丢（虎牙回灌时就是这种情况）。
* **时间戳倒退 = 另一段流**。如果一条新连接连着几秒的 tag 全被判为重复、且它的
  时间戳明显比已写入的小，说明 CDN 换了encode/session（不是回灌），这时候必须
  另起一个文件，否则会一直丢到时间戳追上为止。
* **文件按需切**。分段时长按**媒体时间戳**算，不是按墙钟，断连接不会让分段变短。

这个模块只管字节：什么时候重连、要不要换线仍由 `recorder.RecordTask` 决定。
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable

FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09"  # 有音视频，DataOffset = 9
_EMPTY = b"\x00\x00\x00\x00"
AUDIO = 8
VIDEO = 9
SCRIPT = 18
# 时间戳倒退这么多毫秒以上、且连续几秒一个 tag 都没写进去，才认定是「另一段流」
_REBASE_BACKWARD_MS = 5000
_REBASE_GRACE_S = 5.0


class FlvSink:
    """把多条连接的 tag 去重后写进按需切分的 FLV 文件。"""

    def __init__(self, out_dir: str, prefix: str, split_seconds: int = 0,
                 flush_interval: float = 1.0) -> None:
        self.out_dir = out_dir
        self.prefix = prefix
        self.split_ms = int(split_seconds or 0) * 1000
        self.flush_interval = flush_interval
        self.written_bytes = 0       # 本会话写出的字节（含文件头）
        self.max_ts: dict[int, int] = {}
        self.dropped = 0             # 被判为「回灌重复」而丢掉的 tag 数
        self.tags = 0                # 真正写进文件的 tag 数
        self.scripts = 0             # 跳过不写的 script/metadata tag 数
        self.files: list[str] = []   # 按顺序写过的文件（含当前没关的）
        self.closed: list[tuple[str, int]] = []  # (路径, 媒体毫秒数)，给上层转封装用
        self.rebases = 0
        self.ignored = 0             # 关掉之后迟到的 tag（拉流线程还没退完）
        self.skipped = 0             # 分段时等关键帧而跳过的小帧
        self._video_hdr = b""       # 最近一次见到的 AVC 序列头（SPS/PPS）
        self._audio_hdr = b""       # 最近一次见到的 AAC 序列头
        self._split_pending = False  # 分段点到了但还没等到关键帧
        self._need_headers = False   # 新分段还没把缓存序列头写进去
        self._closed = False
        self._fh = None  # type: ignore[assignment]
        self._path = ""
        self._file_index = -1
        self._file_start_ts: int | None = None
        self._file_base_ts: int | None = None   # 落盘时间轴的零点（每个文件一个）
        self._out_offset = 0                    # 时间戳整体跳变时，新流接在旧时间轴后面
        self._out_last_ts = 0                   # 本文件已写入的最大落盘时间戳
        self.media_ms = 0                       # 之前所有文件累计的媒体时长
        # 上面这行给弹幕对齐用：offset 要按视频自己的时间轴算，
        # 不能按墙钟——CDN 会一次性塞一段缓冲，媒体时间比墙钟跑得快
        self._last_flush = 0.0

    # ---------- 文件 ----------
    @property
    def current_path(self) -> str:
        return self._path

    @property
    def file_count(self) -> int:
        return len(self.files)

    @property
    def position(self) -> int:
        """已经写进文件的内容的媒体位置（毫秒，从整场第一帧算起）。

        弹幕的 `offset_ms` 用它而不是墙钟：虎牙建立连接时会先灌一段缓冲，
        媒体时间比墙钟走得快，用墙钟算出来的 offset 会整体偏小（弹幕提前）。
        """
        return int(self.media_ms) + int(self._out_last_ts or 0)

    def _open_next(self) -> None:
        self._file_index += 1
        path = os.path.join(self.out_dir, f"{self.prefix}_{self._file_index:03d}.flv")
        self._fh = open(path, "wb")
        self._fh.write(FLV_HEADER)
        self._fh.write(_EMPTY)
        self._fh.flush()
        self.written_bytes += len(FLV_HEADER) + len(_EMPTY)
        self._path = path
        self.files.append(path)
        # 新分段要自带 SPS/PPS + AAC 配置，否则播放器解不开；等真收到关键帧
        # 再写，免得留下一个「只有配置头、没有画面」的空段。
        self._need_headers = len(self.files) > 1
        self._file_start_ts = None
        self._file_base_ts = None
        self._out_offset = 0
        self._out_last_ts = 0
        self._last_flush = time.time()

    def _close_current(self) -> None:
        if not self._fh:
            return
        try:
            self._fh.flush()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._fh.close()
        except Exception:  # noqa: BLE001
            pass
        self._fh = None
        self.closed.append((self._path, int(self._out_last_ts)))
        self.media_ms += int(self._out_last_ts or 0)

    # ---------- 写入 ----------
    def _to_out_ts(self, ts: int) -> int:
        """把平台时间戳换算成落盘时间戳（每个文件从 0 开始，跳变时接在后面）。"""
        if self._file_base_ts is None:
            self._file_base_ts = ts
        return max(0, ts - self._file_base_ts) + self._out_offset

    @staticmethod
    def _is_video_header(tag_type: int, payload: bytes) -> bool:
        return (tag_type == VIDEO and len(payload) > 1 and payload[0] == 0x17
                and payload[1] == 0)

    @staticmethod
    def _is_audio_header(tag_type: int, payload: bytes) -> bool:
        return (tag_type == AUDIO and len(payload) > 1
                and payload[0] >> 4 == 10 and payload[1] == 0)

    @staticmethod
    def _is_keyframe(tag_type: int, payload: bytes) -> bool:
        return (tag_type == VIDEO and len(payload) > 1
                and payload[0] & 0xF0 == 0x10 and payload[1] == 1)

    def _write_tag(self, tag_type: int, out_ts: int, payload: bytes) -> None:
        size = len(payload)
        head = (bytes((tag_type,)) + size.to_bytes(3, "big")
                + (out_ts & 0xFFFFFF).to_bytes(3, "big")
                + bytes(((out_ts >> 24) & 0xFF,)) + b"\x00\x00\x00")
        self._fh.write(head)
        self._fh.write(payload)
        self._fh.write((size + 11).to_bytes(4, "big"))
        self.written_bytes += size + 15
        if out_ts > self._out_last_ts:
            self._out_last_ts = out_ts
        self.tags += 1

    def write(self, tag_type: int, ts: int, payload: bytes) -> bool:
        """写一个 FLV tag；返回是否处理了（False = 回灌的重复帧，丢掉了）。"""
        if self._closed:
            # 上层已经收工（停止录制），拉流线程手里的这一批别再开新文件
            self.ignored += 1
            return True
        if tag_type == SCRIPT:
            # 元数据 tag 每连接都会重发一遍（onMetaData 里的时长还是绝对时间），
            # 夹在文件中间只会让播放器算错时长，直接跳过。
            self.scripts += 1
            return True
        if self._is_video_header(tag_type, payload):
            self._video_hdr = payload
        elif self._is_audio_header(tag_type, payload):
            self._audio_hdr = payload
        if tag_type in (AUDIO, VIDEO):
            last = self.max_ts.get(tag_type)
            if last is not None and ts <= last:
                self.dropped += 1
                return False
        keyframe = self._is_keyframe(tag_type, payload)
        # 已经过了分段点、在等关键帧：这段时间的帧**照常写进当前文件**，
        # 等关键帧到了再切——既不丢帧，新文件也一定从关键帧开始。
        if self._split_pending and keyframe:
            self._close_current()
            self._open_next()
            self._split_pending = False
        elif self._fh is None:
            self._open_next()
        out_ts = self._to_out_ts(ts)
        if (self._fh and self.split_ms and not self._split_pending
                and out_ts >= self.split_ms):
            # 分段按**媒体时间**算，断连接不会让分段变短
            self._split_pending = True
            if keyframe:
                self._close_current()
                self._open_next()
                self._split_pending = False
        if self._fh is None:
            self._open_next()
        out_ts = self._to_out_ts(ts)
        if self._need_headers:
            self._need_headers = False
            if self._video_hdr:
                self._write_tag(VIDEO, 0, self._video_hdr)
            if self._audio_hdr:
                self._write_tag(AUDIO, 0, self._audio_hdr)
        self._write_tag(tag_type, out_ts, payload)
        self.max_ts[tag_type] = ts
        self._last_ts = ts
        now = time.time()
        if now - self._last_flush >= self.flush_interval:
            self._fh.flush()
            self._last_flush = now
        return True

    def rebase(self, ts: int) -> None:
        """时间戳整体倒退：认定这是另一段流，时间轴接在上一次之后接着写。"""
        self.max_ts.clear()
        self._file_base_ts = ts
        self._out_offset = self._out_last_ts + 40
        self.rebases += 1

    def close(self) -> None:
        self._closed = True
        if self._fh:
            self._close_current()

    def abort_empty(self) -> bool:
        """整个会话一个 tag 都没写进去：把只有文件头的空文件删掉。"""
        self.close()
        kept = []
        for path in self.files:
            try:
                # 只有文件头/配置头的段留着也播不了，直接删
                if os.path.getsize(path) <= 512:
                    os.remove(path)
                    continue
            except OSError:
                pass
            kept.append(path)
        removed = len(kept) != len(self.files)
        self.files = kept
        self.closed = [(p, s) for (p, s) in self.closed if os.path.exists(p)]
        if not kept:
            self.tags = 0
            return True
        return removed


class FlvPullError(Exception):
    """连接层面的错误（HTTP 状态、返回的不是 FLV 之类）。"""


def _read_exact(raw: Any, count: int) -> bytes:
    buf = b""
    while len(buf) < count:
        chunk = raw.read(count - len(buf))
        if not chunk:
            raise EOFError("连接被对面关闭")
        buf += chunk
    return buf


def pull(url: str, sink: FlvSink, headers: dict[str, str] | None = None,
         stop: Any = None, connect_timeout: float = 10.0,
         read_timeout: float = 30.0) -> dict[str, Any]:
    """拉一条连接，把 tag 交给 sink；返回这次连接的结局。

    status：
      * ``eof``   对面正常关连接（CDN 按时长收尾，最正常的一种）；
      * ``reset`` 中途被重置/协议错误（有数据就接着录，没有就当坏线）；
      * ``stall`` 超过 ``read_timeout`` 没有新数据；
      * ``error`` HTTP 不正常 / 返回的不是 FLV（签名过期、403 走这里）；
      * ``stop``  上层要求停止。
    """
    import requests  # noqa: PLC0415
    import urllib3  # noqa: PLC0415

    urllib3.disable_warnings()
    started = time.time()
    base_bytes = sink.written_bytes
    base_tags = sink.tags
    base_dropped = sink.dropped
    status = "eof"
    error = ""
    conn_session = time.time()
    conn_tags = 0
    conn_dropped = 0
    conn_max_ts: int | None = None
    resp = None
    try:
        resp = requests.get(url, headers=headers or {}, stream=True,
                            timeout=(connect_timeout, read_timeout), verify=False)
        if resp.status_code != 200:
            raise FlvPullError(f"HTTP {resp.status_code}")
        raw = resp.raw
        head = _read_exact(raw, 9)
        if head[:3] != b"FLV":
            raise FlvPullError(f"返回的不是 FLV（前 16 字节 {head[:16]!r}）")
        offset = int.from_bytes(head[5:9], "big") or 9
        if offset > 9:
            _read_exact(raw, offset - 9)
        _read_exact(raw, 4)  # PreviousTagSize0
        while True:
            if stop is not None and stop.is_set():
                status = "stop"
                break
            head = _read_exact(raw, 11)
            tag_type = head[0]
            size = int.from_bytes(head[1:4], "big")
            ts = int.from_bytes(head[4:7], "big") | (head[7] << 24)
            payload = _read_exact(raw, size) if size else b""
            _read_exact(raw, 4)  # PreviousTagSize
            conn_tags += 1
            if conn_max_ts is None or ts > conn_max_ts:
                conn_max_ts = ts
            if not sink.write(tag_type, ts, payload):
                conn_dropped += 1
            _maybe_rebase(sink, conn_session, conn_tags, conn_dropped, conn_max_ts)
    except FlvPullError as exc:
        status, error = "error", str(exc)
    except EOFError:
        status = "eof"
    except (requests.exceptions.ReadTimeout, TimeoutError):
        status = "stall"
        error = "超过 %d 秒没有新数据" % int(read_timeout)
    except (requests.exceptions.RequestException, urllib3.exceptions.HTTPError) as exc:
        status = "reset"
        error = f"{type(exc).__name__}: {exc}"
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
    return {
        "status": status,
        "error": error,
        "seconds": time.time() - started,
        "bytes": sink.written_bytes - base_bytes,
        "tags": sink.tags - base_tags,
        "dropped": sink.dropped - base_dropped,
        "conn_max_ts": conn_max_ts,
    }


def _maybe_rebase(sink: FlvSink, conn_session: float, conn_tags: int,
                  conn_dropped: int, conn_max_ts: int | None) -> None:
    """判断这条连接是不是「另一段流」（时间戳整体倒退，不是回灌）。"""
    if conn_max_ts is None or conn_tags <= 0 or conn_dropped < conn_tags:
        return
    if time.time() - conn_session < _REBASE_GRACE_S:
        return
    newest = max(sink.max_ts.values(), default=0)
    if conn_max_ts + _REBASE_BACKWARD_MS < newest:
        sink.rebase(conn_max_ts)
