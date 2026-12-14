"""单个直播间的录制任务：解析流地址 → 拉起 ffmpeg → 解析进度 → 断流重连。"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from typing import Any, Callable

from . import flvrec, huya_lines, paths, resolver
from .hlsproxy import HlsProxy
from .logbook import log

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# Windows 下 GUI 程序拉起 ffmpeg 会弹一个黑窗口（ffmpeg 是控制台程序），
# CREATE_NO_WINDOW 让它完全在后台跑，不占桌面也不抢焦点。
_NO_WINDOW_FLAGS = 0x08000000 if os.name == "nt" else 0
PLATFORM_LABEL = {"douyin": "抖音", "bilibili": "哔哩哔哩", "douyu": "斗鱼",
                  "huya": "虎牙", "custom": "自定义"}
_BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_RES_RE = re.compile(r"Stream #\d+:\d+.*?(\d{2,5})x(\d{2,5})")
_PROGRESS_KEYS = ("out_time_us", "total_size", "bitrate", "speed", "progress")

# H.264 的 VUI 里会声明「每秒多少个 tick」，规范算法是 time_scale / (2*num_units_in_tick)。
# 大部分平台写 2000/1（=1000 fps），连正常 60 帧的流也这么标：ffmpeg 自己按时间戳
# 显示 60 fps，但 MediaInfo / PotPlayer / Premiere 会照着 VUI 显示 1000 fps。
# 一旦发现 VUI 明显离谱（>120），就把 SPS 里的值改写成真实帧率。
_VUI_ALERT_FPS = 120.0
# bsf 的 tick_rate 是直接写进 time_scale 的（num_units_in_tick 恒 1），
# 所以想要 60fps 得传 120。实测：tick_rate=60 → 读回 30 fps，tick_rate=120 → 60 fps。
_VUI_TICK_FALLBACK = 120
# 只对这些平台做 VUI 探测：抖音推流端确实会把 60 帧标成 1000 帧，B站/斗鱼没见过，
# 少探一次就少占一路连接、少零点几秒开录延迟。
_VUI_PROBE_PLATFORMS = {"douyin"}

# 虎牙专用：一条 ffmpeg 拉到底，进程退出后由 supervisor 决定「续录 / 换线 / 放弃」。
# 阈值对齐参考实现（huya-recorder 的 monitor.py），别在这里再发明一套：
# 虎牙 CDN 会按时长或分片主动把长连接关掉，那是正常收尾，不是断流。
_HUYA_MIN_WORKING_AGE = 3.0    # ffmpeg 活过这么久才算「真的在录」
_HUYA_EOF_LIMIT = 500          # 单场最多容忍 500 次正常收尾
_HUYA_FAST_LIMIT = 30          # 起播就断（不到 3 秒）最多容忍 30 次
_HUYA_BAD_TTL = 900            # 被拉黑的 CDN 线路冷却 900 秒
# 一条连接哪怕只活了一瞬，只要实打实读进来过半兆，就不算「起播就断」：
# 虎牙的 FLV 连接常被 CDN 秒级重置，但数据是连续接着走的，不能因此判坏线。
_HUYA_QUICK_BYTES = 512 * 1024

# 录制过程中不会因为「多久没有新数据」而停止录制：
# 只有 ffmpeg 自己退出时才会走到收尾。


def safe_name(text: str, fallback: str = "未知主播") -> str:
    out = _BAD_CHARS.sub("_", (text or "").strip()).strip(" ._")
    return (out[:60] or fallback)


def _fmt_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.2f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024
    return f"{num:.2f} TB"

def _discard_empty_files(out_dir: str, prefix: str) -> None:
    """换线路重试时清掉上一次留下的 0 字节文件。"""
    try:
        for name in os.listdir(out_dir):
            if not name.startswith(prefix):
                continue
            path = os.path.join(out_dir, name)
            if os.path.isfile(path) and os.path.getsize(path) == 0:
                os.remove(path)
    except OSError:
        pass

async def _probe_stream_vui(target: str, platform: str, proxy: bool = False,
                            timeout: float = 20.0) -> tuple[str, float, float]:
    """读一个关键帧，返回 (codec, VUI 声明帧率, ffmpeg 推算帧率)。

    VUI 帧率 = time_scale / (2 * num_units_in_tick)；SPS 里没写 timing_info 时返回 0。
    整段只读「一个包」，代价很小；失败一律返回 ("", 0, 0)，不影响正常录制。
    """
    cmd = [paths.ffmpeg_exe(), "-hide_banner", "-nostdin", "-v", "trace",
           "-protocol_whitelist", "rtmp,crypto,file,http,https,tcp,tls,udp,rtp,httpproxy"]
    if target.lower().startswith(("http://", "https://")):
        cmd += ["-user_agent", UA, "-rw_timeout", "10000000"]
    if target.lower().startswith("https"):
        cmd += ["-tls_verify", "0"]
    if proxy:
        cmd += ["-http_persistent", "0", "-live_start_index", "-1",
                "-allowed_extensions", "ALL"]
    if platform == "bilibili":
        cmd += ["-headers",
                "Referer: https://live.bilibili.com/\r\nOrigin: https://live.bilibili.com\r\n"]
    elif platform == "douyin":
        cmd += ["-headers", "Referer: https://live.douyin.com/\r\n"]
    cmd += ["-i", target, "-map", "0:v:0", "-c", "copy",
            "-bsf:v", "trace_headers", "-frames:v", "1", "-f", "null", "-"]
    spawn_kwargs: dict[str, Any] = {}
    if _NO_WINDOW_FLAGS:
        spawn_kwargs["creationflags"] = _NO_WINDOW_FLAGS
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **spawn_kwargs,
        )
    except Exception:  # noqa: BLE001 - 探针失败就当没有 VUI 信息
        return "", 0.0, 0.0
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(Exception):
            proc.kill()
        return "", 0.0, 0.0
    text = (err or b"").decode("utf-8", "ignore")
    codec = ""
    m = re.search(r"Video:\s*([A-Za-z0-9_]+)", text)
    if m:
        codec = m.group(1).lower()
    real_fps = 0.0
    m = re.search(r"Video:[^\n]*?,\s*([0-9.]+)\s*fps", text)
    if m:
        with contextlib.suppress(ValueError):
            real_fps = float(m.group(1))
    tick = scale = 0
    m = re.search(r"num_units_in_tick\s+[01]+\s*=\s*(\d+)", text)
    if m:
        tick = int(m.group(1))
    m = re.search(r"time_scale\s+[01]+\s*=\s*(\d+)", text)
    if m:
        scale = int(m.group(1))
    vui_fps = scale / (2.0 * tick) if tick > 0 else 0.0
    return codec, vui_fps, real_fps


def _start_hls_proxy(url: str, platform: str, quiet: bool = False):
    """m3u8 走本地中转：把播放列表里带签名的相对 URI 改写掉，否则分片会 403。

    只有 .m3u8 需要；FLV/直链直接返回 None，让 ffmpeg 自己拉。
    """
    if ".m3u8" not in (url or "").lower():
        return None
    headers = {"User-Agent": UA}
    signer = None
    if platform == "bilibili":
        headers["Referer"] = "https://live.bilibili.com/"
    elif platform == "douyin":
        headers["Referer"] = "https://live.douyin.com/"
    try:
        proxy = HlsProxy(url, headers=headers, signer=signer)
        base = proxy.start()
    except Exception as exc:
        log("WARN", f"HLS 中转启动失败（直接拉原地址）：{exc}")
        return None
    if not quiet:
        log("INFO", f"HLS 中转已启动 → {base}")
    return proxy


class RecordTask:
    """一个直播间的完整状态与录制循环。"""

    def __init__(self, room_id: str, url: str, quality: str, cfg,
                 on_update: Callable[[dict], None], danmaku: bool = True,
                 split_mode: str = "default", split_seconds: int = 0,
                 save_format: str = ""):
        self.room_id = room_id
        self.url = url
        self.quality = quality
        self.quality_note = ""
        self.quality_actual = ""
        self.cfg = cfg
        self.on_update = on_update
        self.danmaku_enabled = danmaku
        # 每个房间可以各自决定分段策略：default=跟随全局配置，off=不分段，
        # custom=用房间自己填的时长（最少 10 秒）
        self.split_mode = (split_mode or "default").lower()
        self.split_seconds_override = int(split_seconds or 0)
        # 保存格式是房间自己的属性：加直播间时从全局设置抄一份快照，之后改全局不影响它。
        self.save_format = str(save_format or "").strip().lower()
        self._split_time = 0

        self.status = "idle"          # idle|waiting|recording|stopped|error
        self.anchor = ""
        self.title = ""
        self.platform = resolver.detect_platform(url)
        self._attempt_started_at = 0.0
        self._last_chunk_ok = False
        self._start_logged = False
        self._hls_logged = False
        self._no_data = False
        self._no_data_streak = 0
        self._zero_streak = 0
        self._chunk_index = 0
        self._first_byte_at = 0.0
        # 上一段 ffmpeg 的战果（虎牙判断「正常收尾要续录」还是「这条线坏了」用）
        self._last_chunk_bytes = 0
        self._last_run_seconds = 0.0
        self._last_line_key = ""
        self._last_stream_url = ""
        self.cdn = ""      # 当前在录的 CDN（虎牙会显示在卡片上）
        self.format = ""   # 当前在录的协议（hls / flv）
        self._last_return_code: int | None = None
        # 虎牙本场的计数：正常收尾次数 / 起播就断次数（各有上限，见 _HUYA_* 常量）
        self._huya_eof = 0
        self._huya_fast = 0
        self.error = ""
        self.started_at = 0.0
        self.elapsed = 0.0
        # 断流重连后已录时长要接着算，不能从头开始
        self._elapsed_base = 0.0
        self._disk_task = None
        self._disk_at = 0.0
        self.size = 0
        # 已经收工的那几段一共多少字节：重连时 size 从它接着往上加
        self._base_bytes = 0
        self.size_text = "0 B"
        self.bitrate = ""
        self._rate_bytes = 0.0
        self._rate_t = 0.0
        self._rate_smooth = 0.0
        self.resolution = ""
        self.segments = 0
        self.current_file = ""
        self.out_dir = ""
        self.danmaku_count = 0
        self.danmaku_status = "off"
        self.danmaku_note = ""
        self.session_id = ""
        self.next_check_at = 0.0      # 下一次开播检测的时间戳（秒）
        self.note = ""                # 给卡片看的补充说明

        self._stop = asyncio.Event()
        self._proc: asyncio.subprocess.Process | None = None
        self._loop_task: asyncio.Task | None = None
        self._dm_session = None
        self._last_push = 0.0
        self._files_prefix = ""
        self._live_since = 0.0
        self._last_error_lines: list[str] = []
        self.danmaku_forward: Callable[[dict], None] | None = None
        self._last_growth = 0.0
        self._attempt_bytes = 0
        # 本段（一个 ffmpeg 进程、一个文件名前缀）在磁盘上占的字节数；
        # 续录后 self.size = _base_bytes（前面各段累计）+ 本段的量，避免重复计入。
        self._prefix_bytes = 0
        self._disk_live = False
        self._quality_checked = False  # 本场是否已经按房间真实档位校正过画质
        # 虎牙 FLV 长直连：一个 sink（文件句柄 + 各流最大时间戳）跨多条 CDN 连接，
        # 断连只换连接、不换文件；什么时候收工由 _run_huya 决定。
        self._flv_sink: flvrec.FlvSink | None = None
        self._flv_url = ""            # 上一条真正连着的 FLV 地址（重连时靠它认领同一条线）
        self._flv_remux_at = 0        # sink.closed 里已经处理到第几个（转封装）
        self._flv_remux_tasks: set[asyncio.Task] = set()
        self._flv_probed: set[str] = set()
        self._flv_note_logged = False
        self._flv_fmt_warned = False
        self._last_verdict = ""       # 这一次连接的结束判定（eof/fast/fail/empty/stop）
        self._line_hint_key = ""      # 上一次打过线路提示的 line_key（同一条线不重复打）
        self._resolved_room_id = ""    # 解析出的真实房号（斗鱼短房号要靠它进弹幕房间）
        self._note_pending = False    # 这一次连接还没记账（任务被取消时由 _close_flv_sink 兜底）
    def snapshot(self) -> dict[str, Any]:
        if self.status == "recording" and self._live_since:
            self.elapsed = max(self.elapsed,
                               getattr(self, "_elapsed_base", 0.0)
                               + time.time() - self._live_since)
        return {
            "id": self.room_id,
            "url": self.url,
            "platform": self.platform,
            "platformLabel": PLATFORM_LABEL.get(self.platform, self.platform),
            "quality": self.quality,
            "qualityNote": self.quality_note,
            "qualityActual": self.quality_actual,
            "anchor": self.anchor,
            "title": self.title,
            "status": self.status,
            "error": self.error,
            "elapsed": int(self.elapsed),
            "size": int(self.size),
            "sizeText": self.size_text,
            "bitrate": self.bitrate,
            "resolution": self.resolution,
            "segments": self.segments,
            "currentFile": self.current_file,
            "cdn": self.cdn,
            "format": self.format,
            "outDir": self.out_dir,
            "startedAt": int(self.started_at * 1000) if self.started_at else 0,
            "danmakuCount": self.danmaku_count,
            "danmakuStatus": self.danmaku_status,
            "danmakuNote": self.danmaku_note,
            "sessionId": self.session_id,
            "nextCheck": int(self.next_check_at * 1000) if self.next_check_at else 0,
            "checkInterval": self.cfg.check_interval(),
            "note": self.note,
        }

    def push(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_push < 0.8:
            return
        self._last_push = now
        try:
            self.on_update(self.snapshot())
        except Exception:
            pass

    # ---------- 生命周期 ----------
    def is_running(self) -> bool:
        """录制循环还在跑吗（任务被取消/已结束就算没在跑）。"""
        return self._loop_task is not None and not self._loop_task.done()

    def start(self) -> None:
        if self.is_running():
            return
        # 上一次停止会留下 size / 分段 / 文件名等运行时状态，
        # 不重置的话「停止 → 再开始」的卡片会显示上一场的数字，看起来像没重新录。
        self._stop.clear()
        self.error = ""
        self.note = ""
        self.quality_note = ""
        self.quality_actual = ""
        self._quality_checked = False
        self._base_bytes = 0
        self._prefix_bytes = 0
        self._disk_live = False
        self._no_data = False
        self._no_data_streak = 0
        self._zero_streak = 0
        self._attempt_started_at = 0.0
        self._last_chunk_ok = False
        self._start_logged = False
        self._hls_logged = False
        self._chunk_index = 0
        self._last_chunk_bytes = 0
        self._last_run_seconds = 0.0
        self._last_line_key = ""
        self._last_stream_url = ""
        self.cdn = ""
        self.format = ""
        self._last_return_code = None
        self._huya_eof = 0
        self._huya_fast = 0
        self._flv_sink = None
        self._flv_url = ""
        self._flv_remux_at = 0
        self._flv_remux_tasks = set()
        self._flv_probed = set()
        self._flv_note_logged = False
        self._flv_fmt_warned = False
        self._last_verdict = ""       # 这一次连接的结束判定（eof/fast/fail/empty/stop）
        self._line_hint_key = ""      # 上一次打过线路提示的 line_key（同一条线不重复打）
        self._resolved_room_id = ""    # 解析出的真实房号（斗鱼短房号要靠它进弹幕房间）
        self._note_pending = False    # 这一次连接还没记账（任务被取消时由 _close_flv_sink 兜底）
        self.size = 0
        self.size_text = "0 B"
        self.bitrate = ""
        self._rate_bytes = 0.0
        self._rate_t = 0.0
        self._rate_smooth = 0.0
        self.resolution = ""
        self.segments = 0
        self.current_file = ""
        self.started_at = 0.0
        self.elapsed = 0.0
        self._elapsed_base = 0.0
        self._disk_task = None
        self._disk_at = 0.0
        self.next_check_at = 0.0
        # 弹幕状态也得跟着清零：否则新一场的计数会从上一场的数字开始跳
        self.danmaku_count = 0
        self.danmaku_status = "off"
        self.danmaku_note = ""
        self.session_id = ""
        self.status = "waiting"
        self.push(force=True)
        self._loop_task = asyncio.create_task(self._guarded_run())
    async def stop(self, status: str = "stopped") -> None:
        was_recording = self.status == "recording"
        self._stop.set()
        await self._kill_proc()
        await self._stop_danmaku()
        task = self._loop_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        self._loop_task = None
        self.status = status
        self.next_check_at = 0.0
        self._close_flv_sink()
        # force：停止往往发生在最后一次磁盘统计后不到 0.5 秒，
        # 不强制的话卡片上的体积会比磁盘少一截。
        self._refresh_disk(force=True)
        self.push(force=True)
        if was_recording:
            log("INFO", f"{self.anchor or self.url} 录制任务已停止（{status}），本段 {self.size_text}")
    async def _kill_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
            try:
                # 只等 2 秒：HLS 的 ffmpeg 常常要好几秒才退出，
                # 让「停止」按钮等 6 秒太久了，2 秒没退就直接 kill。
                await asyncio.wait_for(proc.wait(), timeout=2)
            except asyncio.TimeoutError:
                proc.kill()
        except ProcessLookupError:
            pass
        except Exception:
            pass

    # ---------- 主循环 ----------
    async def _guarded_run(self) -> None:
        """保护壳：录制循环里出任何意外异常都不要让房间永久卡在「录制中」。

        `_run()` 正常返回只发生在停止/取消时；异常时记录日志、把状态摆回
        「等待开播」并隔一会儿重来，避免卡片显示录制中但实际早已没有输出。
        """
        while not self._stop.is_set():
            try:
                await self._run()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log(
                    "ERROR",
                    f"{self.anchor or self.url} 录制循环异常：{type(exc).__name__}: {exc}",
                )
                self.status = "waiting"
                self.error = ""
                self.note = ""
                self.next_check_at = time.time() + 15
                self.push(force=True)
                await self._wait(15)

    async def _run(self) -> None:
        # 虎牙走专用 supervisor：单 ffmpeg 长连接、退出才查房间状态、直拉 https 分片。
        # 其它平台一律走下面的老循环（每段重新解析、HLS 过本地中转）。
        if self.platform == "huya":
            return await self._run_huya()
        cfg = self.cfg
        while not self._stop.is_set():
            try:
                # 解析卡死会让整张卡永远停在「等待开播」且毫无日志，这里硬性限时。
                info = await asyncio.wait_for(
                    resolver.resolve(
                        self.url,
                        self.quality,
                        cookie=cfg.cookie(self.platform),
                        proxy="",
                    ),
                    timeout=75,
                )
            except asyncio.TimeoutError:
                self._to_error("解析超时（75 秒没有结果），稍后重试")
                await self._wait(cfg.check_interval())
                continue
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "user_facing", False):
                    self._to_error(str(exc))
                else:
                    self._to_error(f"解析异常：{type(exc).__name__}: {exc}")
                await self._wait(cfg.check_interval())
                continue

            if info.get("error"):
                self._to_error(str(info["error"]))
                await self._wait(cfg.check_interval())
                continue
            self._resolved_room_id = str(info.get("room_id") or "")

            if info.get("anchor_name"):
                self.anchor = info["anchor_name"]
            if info.get("title"):
                self.title = info["title"]
            note = str(info.get("quality_note") or "")
            if note and note != self.quality_note:
                log("WARN", f"{self.anchor or self.url} {note}")
            self.quality_note = note
            self.quality_actual = str(info.get("quality_actual") or "")

            if not info.get("is_live") or not info.get("record_url"):
                self.status = "waiting"
                self.error = ""
                interval = cfg.check_interval()
                self.next_check_at = time.time() + interval
                self.push(force=True)
                log("INFO", f"{self.anchor or self.url} 未开播，{interval}s 后再次检测")
                await self._wait(interval)
                continue

            # 房间的档位会随主播推流变化；开录前用房间当前真实档位校正一次，
            # 避免卡片写着旧档位、实际录的是另一档。
            if not self._quality_checked:
                self._quality_checked = True
                try:
                    adj = await resolver.adjust_quality(
                        self.url, self.quality,
                        cookie=cfg.cookie(self.platform),
                        proxy="",
                    )
                except Exception as exc:  # noqa: BLE001
                    log("WARN", f"{self.anchor or self.url} 画质校正失败（按原档位继续）：{exc}")
                    adj = {}
                effective = str(adj.get("effective") or "")
                if effective and effective != self.quality:
                    message = str(adj.get("note") or "")
                    self.quality = effective
                    self.quality_actual = effective
                    if message:
                        self.quality_note = message
                        log("INFO", f"{self.anchor or self.url} {message}")
                    self.push(force=True)

            self._last_line_key = str(info.get("line_key") or "")
            await self._record_once(info["record_url"], info.get("lines") or [])
            if self._stop.is_set():
                return
            if self._no_data and self._no_data_streak >= 2:
                # 连续两次一个字节都没出：回等待开播等下一轮检测，不报错
                self._no_data = False
                self._no_data_streak = 0
                interval = self._next_wait_interval()
                self.status = "waiting"
                self.error = ""
                self.next_check_at = time.time() + interval
                await self._stop_danmaku()
                self.push(force=True)
                tail = ""
                if self._zero_streak >= 4:
                    tail = (f"（接口显示在播，但已连续 {self._zero_streak} 次拉不到数据，"
                            f"检测间隔放慢）")
                log("INFO", f"{self.anchor or self.url} 回到等待开播，{interval}s 后重新检测{tail}")
                await self._wait(interval)
                continue
            # 录制结束（主播下播/断流）：稍等再回到轮询
            await self._stop_danmaku()
            log(
                "INFO",
                f"{self.anchor or self.url} 本段录制结束（{self.size_text}），"
                "15 秒后重新检测开播状态",
            )
            self.status = "waiting"
            self.note = ""
            self.next_check_at = time.time() + 15
            self.push(force=True)
            await self._wait(15)

    # ---------- 虎牙：单 ffmpeg 长连接 + supervisor 重连 ----------
    async def _run_huya(self) -> None:
        """虎牙专用录制循环。

        和别的平台不同，这里**不在每段之间回「等待开播」**：虎牙 CDN 会按时长或分片
        主动把长连接关掉，那是正常收尾。一条 ffmpeg 挂着一直录，进程退出后**才**查一次
        房间状态，再按「退出码 + 存活时长」分类：

          * 正常收尾（code 0 且活过 3 秒）：立刻重新签名续录，单场上限 500 次；
          * 起播就断（code 0 但不到 3 秒）：拉黑这条 CDN 线路 900 秒，换线重试，
            连续 30 次就当作不可用，回等待开播；
          * 其它失败：按既有失败计数处理，连续多次零字节回等待开播。

        拉流地址是解析出来的 HLS，直连 ffmpeg，不经过本地中转。
        """
        cfg = self.cfg
        self._huya_eof = 0
        self._huya_fast = 0
        while not self._stop.is_set():
            try:
                # 解析卡死会让整张卡停在「等待开播」且毫无日志，这里硬性限时。
                info = await asyncio.wait_for(
                    resolver.resolve(
                        self.url,
                        self.quality,
                        cookie=cfg.cookie(self.platform),
                        proxy="",
                    ),
                    timeout=75,
                )
            except asyncio.TimeoutError:
                self._to_error("解析超时（75 秒没有结果），稍后重试")
                await self._wait(cfg.check_interval())
                continue
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "user_facing", False):
                    self._to_error(str(exc))
                else:
                    self._to_error(f"解析异常：{type(exc).__name__}: {exc}")
                await self._wait(cfg.check_interval())
                continue

            if info.get("error"):
                self._to_error(str(info["error"]))
                await self._wait(cfg.check_interval())
                continue
            self._resolved_room_id = str(info.get("room_id") or "")

            if info.get("anchor_name"):
                self.anchor = info["anchor_name"]
            if info.get("title"):
                self.title = info["title"]
            note = str(info.get("quality_note") or "")
            if note and note != self.quality_note:
                log("WARN", f"{self.anchor or self.url} {note}")
            self.quality_note = note
            self.quality_actual = str(info.get("quality_actual") or "")

            if not info.get("is_live") or not info.get("record_url"):
                await self._huya_backoff("未开播", self._huya_reset_counters)
                continue

            if not self._quality_checked:
                self._quality_checked = True
                try:
                    adj = await resolver.adjust_quality(
                        self.url, self.quality,
                        cookie=cfg.cookie(self.platform),
                        proxy="",
                    )
                except Exception as exc:  # noqa: BLE001
                    log("WARN", f"{self.anchor or self.url} 画质校正失败（按原档位继续）：{exc}")
                    adj = {}
                effective = str(adj.get("effective") or "")
                if effective and effective != self.quality:
                    message = str(adj.get("note") or "")
                    self.quality = effective
                    self.quality_actual = effective
                    if message:
                        self.quality_note = message
                        log("INFO", f"{self.anchor or self.url} {message}")
                    self.push(force=True)

            self._last_line_key = str(info.get("line_key") or "")
            self.cdn = str(info.get("cdn") or "")
            self.format = str(info.get("format") or "")
            self._note_pending = True
            flv = self._huya_pick_flv(info)
            if flv:
                # FLV 长直连：自己读流、按时间戳去重，断连只换连接不换文件
                self._flv_url = str(flv.get("url") or "")
                self._last_line_key = str(flv.get("line_key") or self._last_line_key)
                self.cdn = str(flv.get("cdn") or "")
                self.format = "flv"
                self._huya_log_hint()
                await self._record_flv(info, self._flv_url)
            else:
                # 没有 FLV 线路时才退回 ffmpeg 拉 HLS（direct：不经本地中转）
                self._last_stream_url = str(info["record_url"])
                self._huya_log_hint()
                await self._record_once(info["record_url"], info.get("lines") or [], direct=True)

            self._huya_note_run(info)

            if self._stop.is_set():
                return

            code = self._last_return_code
            age = float(self._last_run_seconds or 0.0)
            chunk = int(self._last_chunk_bytes or 0)

            # 正常收尾：CDN 关连接，立刻续录（不断档的关键）
            if code == 0 and (age >= _HUYA_MIN_WORKING_AGE
                              or chunk >= _HUYA_QUICK_BYTES):
                self._huya_eof += 1
                self._huya_fast = 0
                if self._huya_eof > _HUYA_EOF_LIMIT:
                    log("ERROR", f"{self.anchor or self.url} 虎牙本场已经正常收尾 "
                                 f"{self._huya_eof - 1} 次，超过上限 {_HUYA_EOF_LIMIT}，先停下来")
                    await self._huya_backoff("收尾次数超限", self._huya_reset_counters)
                    continue
                self.status = "recording"
                self.error = ""
                self.next_check_at = 0.0
                log("INFO", f"{self.anchor or self.url} 虎牙这段正常收尾"
                            f"（{_fmt_size(chunk)} / {int(age)} 秒），立即续录"
                            f"（第 {self._huya_eof} 次）")
                self.push(force=True)
                continue

            # ffmpeg 已经退出：这里**只查一次**房间状态（录制期间完全不查）
            if code == 0 and age < _HUYA_MIN_WORKING_AGE:
                live = await self._huya_is_live()
                if live is False:
                    await self._huya_backoff("主播已下播", self._huya_reset_counters)
                    continue
                self._huya_fast += 1
                key = self._last_line_key
                if key:
                    from . import huya as huya_mod  # noqa: PLC0415

                    huya_mod.mark_bad_key(key, _HUYA_BAD_TTL)
                log("WARN", f"{self.anchor or self.url} 虎牙这条线路起播就断"
                            f"（{age:.1f} 秒、{_fmt_size(chunk)}），已拉黑 {_HUYA_BAD_TTL} 秒并换线"
                            f"（第 {self._huya_fast}/{_HUYA_FAST_LIMIT} 次）")
                if self._huya_fast >= _HUYA_FAST_LIMIT:
                    log("ERROR", f"{self.anchor or self.url} 虎牙连续 {_HUYA_FAST_LIMIT} 条线路"
                                 "都起播就断，先停下来")
                    await self._huya_backoff("连续瞬断超限", self._huya_reset_counters)
                    continue
                self.status = "recording"
                self.error = ""
                self.push(force=True)
                continue

            # 真失败（非零退出 / 零字节）：交给既有失败计数，慢一点重试避免空转
            if self._no_data_streak >= 2 or chunk <= 0:
                live = await self._huya_is_live()
                if live is False:
                    await self._huya_backoff("主播已下播", self._huya_reset_counters)
                    continue
                if self._no_data_streak >= 3:
                    await self._huya_backoff("连续拉不到数据", self._huya_reset_counters)
                    continue
            tail = " | ".join(self._last_error_lines[-1:])
            log("WARN", f"{self.anchor or self.url} 虎牙这一段失败（退出码 {code}、"
                        f"{age:.1f} 秒、{_fmt_size(chunk)}）{('：' + tail) if tail else ''}，2 秒后重试")
            self.error = ""
            self.push(force=True)
            await self._wait(2)

    def _huya_log_hint(self) -> None:
        """选中线路时打一句「这条地址历史上能连多久」，同一条线只打一次。"""
        key = self._last_line_key
        if not key or key == self._line_hint_key:
            return
        self._line_hint_key = key
        log("INFO", f"{self.anchor or self.url} 虎牙选中 "
                    f"{self.cdn or '?'}/{self.format or '?'}：{huya_lines.hint(key)}")

    def _huya_room_number(self) -> str:
        """档案里的房间号用平台房间号（不是内部 RID），排查时才对得上。"""
        try:
            from . import huya as huya_mod  # noqa: PLC0415

            return str(huya_mod.room_id(self.url) or "")
        except Exception:  # noqa: BLE001
            return ""

    def _huya_verdict(self) -> str:
        """把一次连接的结局归一成档案里的判定。"""
        code = self._last_return_code
        age = float(self._last_run_seconds or 0.0)
        chunk = int(self._last_chunk_bytes or 0)
        if self._stop.is_set():
            return "stop"
        if code == 0 and age >= _HUYA_MIN_WORKING_AGE:
            return "eof"
        if code == 0 and chunk >= _HUYA_QUICK_BYTES:
            return "eof"
        if chunk <= 0:
            return "empty"
        return "fast" if code == 0 else "fail"

    def _huya_note_run(self, info: dict | None = None) -> None:
        """把这次连接的时长记进线路档案（失败不影响录制）。"""
        info = info or {}
        key = self._last_line_key
        if not key:
            self._note_pending = False
            return
        try:
            huya_lines.note(
                key,
                float(self._last_run_seconds or 0.0),
                url=(self._flv_url if self.format == "flv" else self._last_stream_url)
                    or str(info.get("record_url") or ""),
                cdn=self.cdn,
                fmt=self.format,
                room=self._huya_room_number(),
                quality=self.quality_actual or self.quality,
                size=int(self._last_chunk_bytes or 0),
                code=self._last_return_code,
                verdict=self._huya_verdict(),
            )
        except Exception as exc:  # noqa: BLE001
            log("WARN", f"{self.anchor or self.url} 线路档案写入失败（不影响录制）：{exc}")
        self._note_pending = False

    def _huya_reset_counters(self) -> None:
        self._huya_eof = 0
        self._huya_fast = 0

    async def _huya_is_live(self) -> bool | None:
        """虎牙房间此刻是否在播；查不出来返回 None（不要据此停录）。"""
        try:
            from . import huya as huya_mod  # noqa: PLC0415

            return await asyncio.wait_for(
                asyncio.to_thread(huya_mod.live_state, self.url,
                                  self.cfg.cookie(self.platform), ""),
                timeout=20,
            )
        except Exception:  # noqa: BLE001
            return None

    async def _huya_backoff(self, reason: str, reset: Callable[[], None] | None = None) -> None:
        """回「等待开播」：停弹幕、按检测间隔等下一轮。"""
        interval = self.cfg.check_interval()
        self._close_flv_sink()
        await self._stop_danmaku()
        self.status = "waiting"
        self.error = ""
        self.note = ""
        self.next_check_at = time.time() + interval
        if reset is not None:
            reset()
        self.push(force=True)
        log("INFO", f"{self.anchor or self.url} 虎牙：{reason}，回到等待开播，{interval}s 后重新检测")
        await self._wait(interval)

    # ---------- 虎牙：FLV 长直连（自己读流 + 时间戳去重拼接） ----------
    def _huya_pick_flv(self, info: dict) -> dict | None:
        """从这一轮解析的候选里挑一条 FLV 线路，优先「还是刚才那条」。

        重新解析出来的候选顺序、条数都会变，所以不能用下标去猜，而要用地址本身的
        身份（CDN 域名 + 端口 + 媒体路径 + 凭据家族）来认领刚才在用的那条。
        """
        from . import huya as huya_mod  # noqa: PLC0415

        streams = [s for s in (info.get("streams") or [])
                   if isinstance(s, dict)
                   and str(s.get("format")) == "flv"
                   and s.get("url")
                   and not s.get("bad")]
        if not streams:
            return None
        if not self._flv_url:
            return streams[0]
        active = huya_mod.line_identity(self._flv_url)
        host, port, path, ctype, _t = active

        def rank(item: dict) -> tuple[float, int]:
            # 先看档案里的战绩（分数高的先试），同分再按「像不像刚才那条」认领：
            # 同一条线断连重来最省事，但一条历史只活半秒的线不该一直霸着位置。
            weight = -huya_lines.score(str(item.get("line_key") or ""))
            ident = huya_mod.line_identity(str(item.get("url") or ""))
            if ident == active:
                near = 0
            elif (ident[0], ident[1]) == (host, port):
                near = 1
            elif ident[2] == path:
                near = 2
            elif ident[3] == ctype:
                near = 3
            else:
                near = 4
            return (weight, near)

        return min(streams, key=rank)

    def _flv_open_sink(self) -> flvrec.FlvSink:
        """开一场新的 FLV 长直连会话：定目录/文件名，建一个跨连接复用的 sink。"""
        cfg = self.cfg
        anchor = safe_name(self.anchor, self.platform)
        platform_label = PLATFORM_LABEL.get(self.platform, "其它")
        sub = [cfg.save_root(), safe_name(platform_label)]
        if cfg.folder_by_author():
            sub.append(anchor)
        out_dir = os.path.join(*sub)
        os.makedirs(out_dir, exist_ok=True)
        self.out_dir = out_dir

        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        title_part = ""
        if self.title:
            title_part = safe_name(self.title, "")[:30]
            title_part = f"_{title_part}" if title_part else ""
        prefix = f"{anchor}{title_part}_{stamp}"
        self._files_prefix = prefix

        split, split_time = self._split_config()
        self._split_time = split_time
        sink = flvrec.FlvSink(out_dir, prefix, split_time if split else 0)
        self._flv_sink = sink
        self._flv_remux_at = 0
        # 体积自己按写入字节累计，不再扫磁盘（FLV 是边读边写，扫磁盘会算重）
        self._disk_live = False
        self._prefix_bytes = 0
        self._base_bytes = self.size
        if not self.started_at:
            self.started_at = time.time()
        self._live_since = time.time()
        self.segments = 0
        self.current_file = ""
        self.status = "recording"
        self.error = ""
        self.next_check_at = 0.0
        self.note = ""
        self.push(force=True)
        log("SUCCESS", f"{anchor} 开始录制（{platform_label} · {self.quality} · FLV 直连）→ {out_dir}")
        fmt = getattr(self, "save_format", "") or cfg.save_format()
        if fmt and fmt != "flv" and not self._flv_fmt_warned:
            self._flv_fmt_warned = True
            log("WARN", f"{anchor} 虎牙 FLV 长直连只能存 FLV，已忽略保存格式设置（{fmt}）")
        return sink

    async def _record_flv(self, info: dict, stream_url: str) -> None:
        """虎牙：一条 FLV 长连接读到断，tag 去重后接进同一个文件。"""
        sink = self._flv_sink or self._flv_open_sink()
        if not self._flv_note_logged:
            self._flv_note_logged = True
            log("INFO", f"{self.anchor or self.url} 虎牙 FLV 长直连：断连时按时间戳去重、"
                        "把新数据接在同一个文件后面")
        self._last_stream_url = stream_url
        self._disk_live = False
        if not self._live_since:
            self._live_since = time.time()
        base = sink.written_bytes
        stop_evt = threading.Event()
        headers = {
            "User-Agent": UA,
            "Referer": "https://www.huya.com/",
            "Origin": "https://www.huya.com",
        }
        started = time.time()
        task = asyncio.create_task(asyncio.to_thread(
            flvrec.pull, stream_url, sink, headers, stop_evt, 10.0, 30.0))
        stop_deadline = 0.0
        while True:
            done, _ = await asyncio.wait({task}, timeout=1.0)
            if done:
                break
            if self._stop.is_set():
                stop_evt.set()
                if not stop_deadline:
                    stop_deadline = time.time()
                # 读 socket 是阻塞的：给 5 秒让那边自然收尾，超时就先走
                if time.time() - stop_deadline > 5:
                    break
            self._flv_progress(sink)
            await self._flv_side_work(sink)
        if task.done():
            try:
                res = task.result()
            except Exception as exc:  # noqa: BLE001
                res = {"status": "error", "error": f"{type(exc).__name__}: {exc}",
                       "seconds": time.time() - started,
                       "bytes": sink.written_bytes - base}
        else:
            task.cancel()
            res = {"status": "stop", "error": "", "seconds": time.time() - started,
                   "bytes": sink.written_bytes - base}
        self._flv_progress(sink)
        self._flv_finish_connection(sink, base, res, started)

    async def _flv_side_work(self, sink: flvrec.FlvSink) -> None:
        """录制中的杂活：起弹幕、探分辨率、把已收尾的段转成用户要的格式。"""
        if self._dm_session is None and sink.written_bytes > 0:
            await self._start_danmaku(self.out_dir)
        path = sink.current_path
        if (path and path not in self._flv_probed and os.path.exists(path)
                and os.path.getsize(path) > 2 * 1024 * 1024):
            self._flv_probed.add(path)
            self._flv_probe_task = asyncio.create_task(self._probe_flv_resolution(path))
        self._flv_remux_closed(sink)

    def _flv_progress(self, sink: flvrec.FlvSink) -> None:
        size = (self._base_bytes or 0) + sink.written_bytes
        self.size = size
        self.size_text = _fmt_size(size)
        if sink.written_bytes:
            self.segments = max(sink.file_count, 1)
        if sink.current_path:
            self.current_file = os.path.basename(sink.current_path)
        self.elapsed = (self._elapsed_base or 0.0) + max(
            0.0, time.time() - (self._live_since or time.time()))
        now = time.time()
        if not self._rate_t:
            self._rate_bytes = size
            self._rate_t = now
        elif now - self._rate_t >= 1.0:
            delta = max(0.0, size - self._rate_bytes)
            rate = delta * 8.0 / (now - self._rate_t)
            self._rate_smooth = rate if self._rate_smooth <= 0 else (
                self._rate_smooth * 0.6 + rate * 0.4)
            self.bitrate = f"{self._rate_smooth / 1000:.0f} kbps" if self._rate_smooth else ""
            self._rate_bytes = size
            self._rate_t = now
        self.push()

    def _flv_finish_connection(self, sink: flvrec.FlvSink, base: int,
                               res: dict, started: float) -> None:
        conn_bytes = max(0, sink.written_bytes - base)
        status = str(res.get("status") or "error")
        self._last_run_seconds = float(res.get("seconds") or (time.time() - started))
        self._last_chunk_bytes = conn_bytes
        code = 1 if status == "error" else 0
        if (status == "error" and conn_bytes <= 0
                and self._last_run_seconds < _HUYA_MIN_WORKING_AGE):
            # 签名过期/403 这类「连上就被拒」：按起播就断处理，让 supervisor 换线
            key = self._last_line_key
            if key:
                from . import huya as huya_mod  # noqa: PLC0415

                huya_mod.mark_bad_key(key, _HUYA_BAD_TTL)
            code = 0
        self._last_return_code = code
        dropped = int(res.get("dropped") or 0)
        if dropped:
            log("INFO", f"{self.anchor or self.url} 虎牙断点去重：丢掉 {dropped} 个"
                        "回灌帧，后面的数据接在同一处")
        if conn_bytes > 0:
            self._no_data = False
            self._no_data_streak = 0
            self._zero_streak = 0
        elif status != "stop":
            self._no_data = True
            self._no_data_streak += 1
            self._zero_streak += 1
            detail = str(res.get("error") or "")[:200]
            log("WARN", f"{self.anchor or self.url} 虎牙 FLV 这一段没拿到数据"
                        f"（{status}）{('：' + detail) if detail else ''}")
        self._flv_progress(sink)
        self._flv_remux_closed(sink)
        self.push(force=True)

    def _flv_remux_closed(self, sink: flvrec.FlvSink) -> None:
        """把已经写完的 FLV 段转成用户设置的容器（设置是 flv 时什么都不做）。"""
        fmt = (getattr(self, "save_format", "") or self.cfg.save_format() or "flv").lower()
        if fmt in ("", "flv"):
            self._flv_remux_at = len(sink.closed)
            return
        while self._flv_remux_at < len(sink.closed):
            path, _span = sink.closed[self._flv_remux_at]
            self._flv_remux_at += 1
            if not os.path.exists(path):
                continue
            task = asyncio.create_task(asyncio.to_thread(self._remux_one, path, fmt))
            self._flv_remux_tasks.add(task)
            task.add_done_callback(self._flv_remux_tasks.discard)

    @staticmethod
    def _remux_one(path: str, fmt: str) -> str:
        """FLV → ts/mp4：`-c copy` 不动码流，转完删掉中间文件。"""
        target = f"{os.path.splitext(path)[0]}.{fmt}"
        cmd = [paths.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
               "-i", path, "-c", "copy"]
        cmd.append(target)
        try:
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                  timeout=600, creationflags=_NO_WINDOW_FLAGS,
                                  errors="ignore", text=True)
        except Exception as exc:  # noqa: BLE001
            log("WARN", f"FLV 转 {fmt} 失败（保留原文件）：{exc}")
            return ""
        if proc.returncode == 0 and os.path.exists(target) and os.path.getsize(target) > 0:
            with contextlib.suppress(OSError):
                os.remove(path)
            return target
        with contextlib.suppress(OSError):
            if os.path.exists(target):
                os.remove(target)
        log("WARN", f"FLV 转 {fmt} 失败（保留原文件）：{(proc.stderr or '').strip()[:200]}")
        return ""

    async def _probe_flv_resolution(self, path: str) -> None:
        """用 ffmpeg 读一眼正在写的文件，把分辨率填到卡片上（读不到就算了）。"""
        if self.resolution:
            return
        cmd = [paths.ffmpeg_exe(), "-hide_banner", "-nostdin", "-i", path,
               "-frames:v", "1", "-f", "null", "-"]
        kwargs: dict[str, Any] = {}
        if _NO_WINDOW_FLAGS:
            kwargs["creationflags"] = _NO_WINDOW_FLAGS
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE, **kwargs)
            _, err = await asyncio.wait_for(proc.communicate(), timeout=30)
        except Exception:  # noqa: BLE001
            return
        text = (err or b"").decode("utf-8", "replace")
        match = _RES_RE.search(text)
        if match and not self.resolution:
            self.resolution = f"{match.group(1)}x{match.group(2)}"
            self.push()

    def _close_flv_sink(self) -> None:
        """一场结束：关文件、把剩余段转封装、把体积/时长封账。"""
        sink = self._flv_sink
        self._flv_sink = None
        if sink is None:
            return
        # 被 stop 打断时这一条连接的时长还没算过，先记下来给档案兜底用
        session_seconds = (max(0.0, time.time() - self._live_since)
                           if self._live_since else 0.0)
        sink.close()
        self._flv_remux_closed(sink)
        if self._live_since:
            self._elapsed_base = ((self._elapsed_base or 0.0)
                                  + max(0.0, time.time() - self._live_since))
            self._live_since = 0.0
        self.size = (self._base_bytes or 0) + sink.written_bytes
        self._base_bytes = self.size
        self.size_text = _fmt_size(self.size)
        self.elapsed = self._elapsed_base
        if not sink.abort_empty():
            self.segments = sink.file_count
        self.push(force=True)
        # 停止时会 cancel 掉录制任务，_run_huya 里那一行记账来不及执行；
        # 这里补记一次（verdict=stop，只进明细，不参与平均）。
        if self._note_pending:
            if session_seconds > 0:
                self._last_run_seconds = session_seconds
            try:
                self._huya_note_run()
            except Exception as exc:  # noqa: BLE001
                log("WARN", f"{self.anchor or self.url} 线路档案补记失败：{exc}")
                self._note_pending = False

    async def _wait(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _next_wait_interval(self) -> int:
        """回到等待开播后隔多久再检测。

        正常就是配置里的「开播检测间隔」；但如果是「接口说在播、实际拉不到数据」
        这种反复失败（连续多次零字节），就逐级放慢，避免每分钟刷一条 WARN。
        """
        base = max(30, int(self.cfg.check_interval()))
        # 前 3 次零字节还是正常节奏；之后每多 4 次加一倍，最多 3 倍
        level = min(self._zero_streak // 4, 2)
        return base * (1 + level)

    def _to_error(self, message: str) -> None:
        self.status = "error"
        self.error = message[:300]
        self.push(force=True)
        log("ERROR", f"{self.anchor or self.url} 解析失败：{self.error}")

    def _split_config(self) -> tuple[bool, int]:
        """房间级分段策略：off 不分段，custom 用房间自填时长。

        「default（跟随全局）」只在新加直播间那一刻用来抄全局快照，进到这里时
        已经被换成了 off/custom，所以录制过程中不再受全局设置影响。
        """
        cfg = self.cfg
        mode = (getattr(self, "split_mode", "default") or "default").lower()
        secs = int(getattr(self, "split_seconds_override", 0) or 0)
        if mode == "off":
            return False, secs or cfg.split_seconds()
        return True, max(10, min(secs or cfg.split_seconds(), 12 * 3600))

    # ---------- 单次录制 ----------
    async def _record_once(self, stream_url: str, lines: list[str] | None = None,
                           direct: bool = False) -> None:
        """跑一段 ffmpeg 到它自己退出（或判定线路已死）。

        direct=True 时不走本地 HLS 中转，直接把这个地址交给 ffmpeg（虎牙专用：
        分片地址自带签名，中转只会多一跳、多一个可能出错的环节）。
        """
        cfg = self.cfg
        self._no_data = False
        self._last_return_code = None
        # 注意：这里不清 _no_data_streak。它记的是「连续几次尝试都没拿到数据」，
        # 每次尝试都清零的话「连续 2 次才回等待开播」永远不会成立。
        fmt = getattr(self, "save_format", "") or cfg.save_format()
        split, split_time = self._split_config()
        self._split_time = split_time
        anchor = safe_name(self.anchor, self.platform)
        root = cfg.save_root()
        platform_label = PLATFORM_LABEL.get(self.platform, "其它")
        sub = [root, safe_name(platform_label)]
        if cfg.folder_by_author():
            sub.append(anchor)
        out_dir = os.path.join(*sub)
        os.makedirs(out_dir, exist_ok=True)
        self.out_dir = out_dir

        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        title_part = ""
        if self.title:
            title_part = safe_name(self.title, "")[:30]
            title_part = f"_{title_part}" if title_part else ""
        prefix = f"{anchor}{title_part}_{stamp}"
        self._files_prefix = prefix
        self._prefix_bytes = 0
        self._disk_live = True
        ext = {"ts": "ts", "flv": "flv", "mp4": "mp4"}.get(fmt, "ts")
        name = f"{prefix}_%03d.{ext}" if split else f"{prefix}.{ext}"
        out_pattern = os.path.join(out_dir, name)

        # 续段/重连不是新的一场：started_at 只有首次开录时才设，
        # 否则卡片上的「录制时长」每重连一次就归零。
        if not self.started_at:
            self.started_at = time.time()
        self._live_since = time.time()
        self.elapsed = getattr(self, "_elapsed_base", 0.0)
        self.size = self._base_bytes
        self.size_text = _fmt_size(self.size)
        self.segments = 0
        self.current_file = os.path.basename(out_pattern.replace("%03d", "000"))
        self.status = "recording"
        self.error = ""
        self.next_check_at = 0.0
        self._last_error_lines = []
        self.note = ""
        self.push(force=True)
        # 只在「本场第一次」或「上一段是有效段」时打这条，避免高频重试刷屏
        if not self._start_logged or self._last_chunk_ok:
            self._start_logged = True
            log("SUCCESS", f"{anchor} 开始录制（{platform_label} · {self.quality} · "
                           f"{fmt.upper()}）→ {out_dir}")

        # HLS 播放列表里常是相对 URI（B站 fMP4 尤其如此），ffmpeg 解析时会丢掉
        # playlist 上的签名 query 导致分片 403，这里过一层本地中转把它改写绝对。
        # 虎牙（direct）例外：直连 ffmpeg 拉 https 分片。
        proxy = None if direct else _start_hls_proxy(stream_url, self.platform, quiet=self._hls_logged)
        # 记下这次真正交给 ffmpeg 的地址（虎牙线路档案要连同地址一起落盘）
        self._last_stream_url = str(stream_url or "")
        if proxy is not None:
            self._hls_logged = True
        target = proxy.local_url if proxy else stream_url
        # 本场第一次拉流前探一次 VUI：平台有时把 60 帧的流标成 1000 帧，
        # 这种元数据不改，PR/MediaInfo 会把时长算歪。每场只探一次，探不到就算了。
        if not getattr(self, "_vui_checked", False):
            self._vui_checked = True
            self._vui_bsf = ""
            # 只有抖音见过「60 帧的流标成 1000 帧」；别的平台多探一次要多占一路连接、
            # 多花零点几秒，收益不明确，就先只对抖音做（探针全程 try/except，失败无影响）。
            if self.platform in _VUI_PROBE_PLATFORMS:
                codec, vui_fps, real_fps = await _probe_stream_vui(
                    target, self.platform, proxy=bool(proxy))
                if codec == "h264" and vui_fps > _VUI_ALERT_FPS:
                    if 1.0 <= real_fps <= 130.0:
                        tick = int(round(real_fps * 2))
                    else:
                        tick = _VUI_TICK_FALLBACK
                    self._vui_bsf = f"h264_metadata=tick_rate={tick}"
                    log("INFO", f"{anchor} 流的帧率元数据有误（VUI 写的是 {vui_fps:.0f} fps，"
                                f"实际约 {real_fps:.0f} fps），已按 {tick / 2:.0f} fps 改写")
                elif codec == "h264":
                    log("INFO", f"{anchor} 帧率检查：VUI {vui_fps:.0f} fps / "
                                f"实际 {real_fps:.0f} fps，无需修正")
                elif codec:
                    log("INFO", f"{anchor} 视频编码 {codec}，跳过帧率元数据修正")
        cmd = self._build_cmd(target, out_pattern, fmt, split, split_time,
                              allow_any_ext=bool(proxy),
                              bsf=getattr(self, "_vui_bsf", ""))
        try:
            spawn_kwargs: dict[str, Any] = {}
            if _NO_WINDOW_FLAGS:
                spawn_kwargs["creationflags"] = _NO_WINDOW_FLAGS
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                **spawn_kwargs,
            )
        except FileNotFoundError:
            self._to_error(f"找不到 ffmpeg：{paths.ffmpeg_exe()}")
            await self._stop_danmaku()
            return
        except Exception as exc:  # noqa: BLE001
            self._to_error(f"启动 ffmpeg 失败：{exc}")
            await self._stop_danmaku()
            return

        self._last_error_lines = []
        attempt_started = time.time()
        self._attempt_started_at = attempt_started
        self._last_growth = time.time()
        self._first_byte_at = 0.0
        pump = asyncio.create_task(self._pump())
        while True:
            done, _ = await asyncio.wait({pump}, timeout=1)
            if done:
                break
            # 等真正写进第一批字节再开弹幕：死线路上不该留下空弹幕文件
            if self._dm_session is None and (
                    self._attempt_bytes > 0 or self.size > (self._base_bytes or 0)):
                await self._start_danmaku(out_dir)
            # 一个字节都没出：这条线路就是死的（403/秒断/挂住），结束这一段回等待开播。
            first_wait = 20.0
            if self.platform and self._chunk_index > 0:
                first_wait = 20.0
            chunk_now = self.size - self._base_bytes
            if chunk_now <= 0 and time.time() - attempt_started > first_wait:
                self._no_data = True
                # 连续两次都没出数据才回等待；只失败一次就先重试
                self._no_data_streak += 1
                self._zero_streak += 1
                if self._zero_streak <= 2:
                    log("WARN", f"{anchor} {int(first_wait)} 秒没有收到任何数据"
                                f"（第 {self._no_data_streak} 次）（连续 2 次就回到等待开播）")
                else:
                    log("INFO", f"{anchor} 仍然拉不到数据（连续第 {self._zero_streak} 次），"
                                f"检测间隔已放慢")
                if self._proc:
                    with contextlib.suppress(ProcessLookupError):
                        self._proc.terminate()
                break
        if not pump.done():
            try:
                await asyncio.wait_for(asyncio.shield(pump), timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pump.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pump
        code = self._proc.returncode if self._proc else None
        self._last_return_code = code
        self._proc = None
        if proxy is not None:
            proxy.stop()
            proxy = None

        chunk_bytes = self.size - self._base_bytes
        # 收尾时用磁盘实际文件大小封账：ffmpeg 的 total_size 是定期上报的，
        # 它退出前最后几 MB 往往还没报上来，只用它累计会让卡片体积越录越偏小。
        if self._disk_live:
            self._refresh_disk(force=True)
            chunk_bytes = self.size - self._base_bytes
        # 留给调用方（虎牙续录逻辑）判断这一段是「正常收尾」还是「这条线坏了」
        self._last_chunk_bytes = chunk_bytes
        self._last_run_seconds = time.time() - attempt_started
        if chunk_bytes > 0:
            # 把这一段的字节并进累计基准：下一次重连时卡片体积要接着往上走
            self._base_bytes = self.size
            # 本段到此封账：再往后（下一次尝试换掉前缀之前）的磁盘统计不能
            # 把已经并进 base 的字节又算一遍
            self._prefix_bytes = 0
            self._disk_live = False
            # 有数据的一段结束：已录时长累计进来，并把「连续无写入」清零。
            self._elapsed_base = (getattr(self, "_elapsed_base", 0.0)
                                  + max(0.0, time.time() - self._live_since))
            self.elapsed = self._elapsed_base
            # 累计进 base 之后把起点也挪到「现在」，否则时长会被算两遍
            self._live_since = time.time()
            self._no_data = False
            self._no_data_streak = 0
            self._zero_streak = 0
        healthy = chunk_bytes > 512 * 1024 or (code in (0, None) and self.elapsed >= 20)
        if chunk_bytes <= 0 and not self._stop.is_set():
            if self._last_error_lines:
                log("WARN", f"{anchor} 这一段没出数据，ffmpeg 最后一行："
                              f"{self._last_error_lines[-1]}")
            self._no_data = True
            self._no_data_streak += 1
            self._zero_streak += 1
            _discard_empty_files(out_dir, prefix)

        # 虎牙续录是不间断的（CDN 正常收尾 → 立刻换签再录），弹幕会话要跨段延续，
        # 不然每断一次就多一个 jsonl；什么时候停由 _run 决定。
        if self.platform != "huya":
            await self._stop_danmaku()
        if self._stop.is_set():
            return
        # 虎牙的分段收尾由 _run_huya 的 supervisor 统一判定（续录/换线/回等待），
        # 这里不要再写一次状态，否则卡片会在「录制中 / 等待开播」之间来回跳。
        if self.platform != "huya":
            if self._no_data and self._no_data_streak >= 2:
                self.status = "waiting"
                self.error = ""
                self.note = "这条线路没有出数据，已回到等待开播（下播/风控/地址失效都会这样）"
                self.next_check_at = time.time() + self.cfg.check_interval()
                log("INFO", f"{anchor} 已回到等待开播，{self.cfg.check_interval()} 秒后重新检测")
            elif not healthy:
                tail = " | ".join(self._last_error_lines[-3:]) or "所有线路均无法拉流"
                self.status = "error"
                self.error = tail[:300]
                log("ERROR", f"{anchor} 录制中断：{self.error}")
            else:
                log("INFO", f"{anchor} 本次录制结束（{_fmt_size(self.size)}，{self.segments or 1} 个文件）")
        self.push(force=True)
    def _build_cmd(self, stream_url: str, out_pattern: str, fmt: str,
                   split: bool, split_time: int, allow_any_ext: bool = False,
                   bsf: str = "") -> list[str]:
        cmd = [
            paths.ffmpeg_exe(), "-hide_banner", "-loglevel", "info", "-nostats",
            "-progress", "pipe:2", "-y",
            "-rw_timeout", "15000000", "-user_agent", UA,
        ]
        # 直播 CDN 常见证书链异常（部分节点缺少中间证书 / 代理环境 MITM），
        # 对公开直播流的拉流不做证书校验。注意 -tls_verify 是 tls 协议私有选项，
        # 纯 http:// 的地址不能带，否则会报 "Option not found"。
        if stream_url.lower().startswith("https"):
            cmd += ["-tls_verify", "0"]
        is_hls = ".m3u8" in stream_url.lower()
        cmd += [
            "-protocol_whitelist", "rtmp,crypto,file,http,https,tcp,tls,udp,rtp,httpproxy",
            "-thread_queue_size", "1024", "-analyzeduration", "20000000",
            "-probesize", "10000000", "-fflags", "+discardcorrupt",
        ]
        if is_hls:
            # HLS 播放列表本身会被反复重取，reconnect_* 会让 http 协议层把「列表读完」
            # 当成 EOF 反复重连，所以 HLS 输入不加这几个参数，重连交给 hls demuxer。
            cmd += ["-http_persistent", "0", "-live_start_index", "-1"]
        else:
            cmd += [
                "-reconnect_delay_max", "60", "-reconnect", "1", "-reconnect_streamed", "1",
                "-reconnect_at_eof", "1",
            ]
        if allow_any_ext:
            # 走本地 HLS 中转时，分片地址会带上原始扩展名，ffmpeg 的 hls 白名单
            # 只认内置列表，这里放开，否则会报 "is not in allowed_segment_extensions"。
            cmd += ["-allowed_extensions", "ALL"]
        # 部分平台 CDN 校验 Referer，缺失会直接 I/O error。
        if self.platform == "bilibili":
            cmd += ["-headers",
                    "Referer: https://live.bilibili.com/\r\nOrigin: https://live.bilibili.com\r\n"]
        elif self.platform == "douyin":
            cmd += ["-headers", "Referer: https://live.douyin.com/\r\n"]
        elif self.platform == "huya":
            # 虎牙 CDN 校验 Referer（缺了直接 403）；走本地中转时带上也无害
            cmd += ["-headers",
                    "Referer: https://www.huya.com/\r\nOrigin: https://www.huya.com\r\n"]
        cmd += [
            "-i", stream_url,
            "-bufsize", "8000k", "-max_muxing_queue_size", "1024",
            "-flush_packets", "1",
        ]
        seg = ["-f", "segment", "-segment_time", str(split_time), "-reset_timestamps", "1"]
        # 只有带视频轨的格式才需要（也是唯一会用到 bsf 的地方）
        vbsf = ["-bsf:v", bsf] if bsf else []
        if fmt == "mp4":
            cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
                    "-movflags", "+frag_keyframe+empty_moov"]
            cmd += vbsf
            cmd += seg + ["-segment_format", "mp4"] if split else ["-f", "mp4"]
        elif fmt == "flv":
            cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy"]
            cmd += vbsf
            cmd += seg + ["-segment_format", "flv"] if split else ["-f", "flv"]
        else:  # ts
            cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy"]
            cmd += vbsf
            cmd += seg + ["-segment_format", "mpegts"] if split else ["-f", "mpegts"]
        cmd.append(out_pattern)
        return cmd
    async def _pump(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        stderr = self._proc.stderr
        while True:
            try:
                line = await stderr.readline()
            except (asyncio.CancelledError, Exception):
                break
            if not line:
                break
            text = line.decode("utf-8", "ignore").strip()
            if not text:
                continue
            if "=" in text and text.split("=", 1)[0] in _PROGRESS_KEYS:
                key, val = text.split("=", 1)
                self._on_progress(key, val)
                continue
            if "x" in text and "Stream #" in text:
                m = _RES_RE.search(text)
                if m:
                    self.resolution = f"{m.group(1)}x{m.group(2)}"
            if any(k in text for k in ("error", "Error", "ERROR", "failed", "Invalid", "Connection")):
                self._last_error_lines.append(text[:200])
                if len(self._last_error_lines) > 8:
                    self._last_error_lines.pop(0)
        try:
            await self._proc.wait()
        except Exception:
            pass

    def _on_progress(self, key: str, val: str) -> None:
        if key == "out_time_us":
            try:
                self.elapsed = max(self.elapsed,
                                   getattr(self, "_elapsed_base", 0.0)
                                   + int(val) / 1_000_000)
            except ValueError:
                pass
        elif key == "total_size":
            try:
                new_size = int(val)
            except ValueError:
                return
            if self._base_bytes + new_size != self.size:
                self._last_growth = time.time()
            self.size = self._base_bytes + new_size
            if not self._first_byte_at and new_size > 0:
                self._first_byte_at = time.time()
            self.size_text = _fmt_size(self.size)
        elif key == "bitrate":
            if val and val.upper() != "N/A":
                self.bitrate = val.replace("bits/s", "bps")
        elif key == "progress":
            # 磁盘统计要 listdir + 逐文件 stat，一律丢线程里算，别卡住界面
            self._kick_disk_refresh()
            if not self.bitrate and self.elapsed > 1 and self.size:
                kbps = self.size * 8 / self.elapsed / 1000
                self.bitrate = f"{kbps / 1000:.1f} Mbps" if kbps >= 1000 else f"{kbps:.0f} Kbps"
            self.push()
    def _update_bitrate(self) -> None:
        """按最近几秒的体积增量算码率（ffmpeg 自报的瞬时值常常不可用）。"""
        now = time.time()
        size = float(self.size or 0)
        if self._rate_t <= 0 or self._rate_bytes <= 0:
            self._rate_bytes, self._rate_t = size, now
            return
        gap = now - self._rate_t
        # 窗口给到 15 秒：Windows 目录项大小是成块更新的，窗口太短码率会一格一格跳
        if gap < 15.0:
            return
        delta = size - self._rate_bytes
        if delta <= 0:
            if abs(delta) < 1024:
                self.bitrate = "0 Kbps"
                self._rate_smooth = 0.0
            self._rate_bytes, self._rate_t = size, now
            return
        bps = delta * 8.0 / gap
        self._rate_bytes, self._rate_t = size, now
        self._rate_smooth = bps if self._rate_smooth <= 0 else self._rate_smooth * 0.6 + bps * 0.4
        shown = self._rate_smooth
        if shown >= 1_000_000:
            self.bitrate = f"{shown / 1_000_000:.1f} Mbps"
        else:
            self.bitrate = f"{shown / 1000:.0f} Kbps"
    def _kick_disk_refresh(self) -> None:
        """把一次磁盘统计丢到线程里跑；上一次还没结束就不重复排队。"""
        task = getattr(self, "_disk_task", None)
        if task is not None and not task.done():
            return
        try:
            self._disk_task = asyncio.create_task(
                asyncio.to_thread(self._disk_refresh_worker)
            )
        except RuntimeError:
            # 没有事件循环（同步上下文/单测）时直接算
            self._refresh_disk()
            self._update_bitrate()

    def _disk_refresh_worker(self) -> None:
        try:
            self._refresh_disk()
            self._update_bitrate()
        except Exception:  # noqa: BLE001
            pass

    def _refresh_disk(self, force: bool = False) -> None:
        """以磁盘实际文件为准修正大小/分段数（比 ffmpeg 自报更可靠）。"""
        if not self.out_dir or not self._files_prefix or not self._disk_live:
            return
        # 卡片每秒都要刷新体积：最多 0.5 秒算一次，避免 listdir+stat 把界面拖住。
        # 收尾（stop）时传 force，把最后一次还没结算的字节也统计进来。
        now = time.time()
        if not force and now - getattr(self, "_disk_at", 0.0) < 0.5:
            return
        self._disk_at = now
        total = 0
        count = 0
        latest = ""
        try:
            for name in os.listdir(self.out_dir):
                if not name.startswith(self._files_prefix):
                    continue
                full = os.path.join(self.out_dir, name)
                if not os.path.isfile(full):
                    continue
                try:
                    total += os.path.getsize(full)
                except OSError:
                    continue
                count += 1
                if name > latest:
                    latest = name
        except OSError:
            return
        if total:
            before = self.size
            # 磁盘上的大小是懒更新的（Windows 关闭句柄前目录项可能一直是旧值），
            # 只认「涨」，不能把 ffmpeg 自报的 total_size 再压回去，否则会误判成停写。
            # 只和「本段自己的最大值」比：续录后 _base_bytes 是本段起点，
            # 用 self.size - _base_bytes 会在本段收尾、_base_bytes 前移之后把这一段的量又加一遍。
            total = max(total, self._prefix_bytes)
            self._prefix_bytes = total
            self.size = (self._base_bytes or 0) + total
            if self.size > before:
                self._last_growth = time.time()
            if self.size > before:
                self._last_growth = time.time()
            if not self._first_byte_at:
                self._first_byte_at = time.time()
            self.size_text = _fmt_size(self.size)
        self.segments = count
        if latest:
            self.current_file = latest
    async def _start_danmaku(self, video_dir: str) -> None:
        if not self.danmaku_enabled:
            self.danmaku_status = "off"
            return
        if self._dm_session is not None:
            return
        from .danmaku import DanmakuSession, create_client

        client = create_client(self.platform, self.url, self.cfg.cookie(self.platform),
                              room_id=self._resolved_room_id)
        if client is None:
            self.danmaku_status = "unsupported"
            self.danmaku_note = "该平台暂不支持弹幕采集"
            return
        if not getattr(client, "supported", True):
            self.danmaku_status = "unsupported"
            self.danmaku_note = getattr(client, "reason", "协议适配中")
            self.push(force=True)
            return
        try:
            self._dm_session = DanmakuSession(
                client, self.platform, self.url, self.anchor or self.url,
                video_dir, self.room_id, self._on_danmaku,
                danmaku_dir=self.cfg.danmaku_root(),
                segment_seconds=int(getattr(self, "_split_time", 0) or 0),
                # 虎牙 FLV 自己写文件，能把「视频现在到第几毫秒」告诉弹幕会话；
                # 其它平台是 ffmpeg 拉流，拿不到这个位置，继续用墙钟。
                position=self._danmaku_position if self.format == "flv" else None,
            )
            self.session_id = self._dm_session.session_id
            await self._dm_session.start()
            self.danmaku_status = "live"
            self.danmaku_note = ""
            log("INFO", f"{self.anchor} 弹幕采集已启动 → {self._dm_session.jsonl_path}")
        except Exception as exc:  # noqa: BLE001
            self.danmaku_status = "error"
            self.danmaku_note = f"{type(exc).__name__}: {exc}"
            log("WARN", f"{self.anchor} 弹幕采集启动失败：{self.danmaku_note}")
        self.push(force=True)
    async def _stop_danmaku(self) -> None:
        if self._dm_session is not None:
            try:
                await self._dm_session.stop()
            except Exception:
                pass
            self._dm_session = None
        if self.danmaku_status == "live":
            self.danmaku_status = "closed"
        self.push(force=True)

    def _danmaku_position(self) -> int:
        """虎牙 FLV：当前已落盘内容对应的媒体位置（毫秒）。"""
        sink = self._flv_sink
        if sink is None:
            return 0
        return int(sink.position)

    def _on_danmaku(self, evt: dict) -> None:
        # 上一场会话收尾时可能还有几条事件在路上，丢掉它们：
        # 否则旧会话的大计数会把新会话的值顶回去。
        sid = evt.get("session_id")
        if sid and self.session_id and sid != self.session_id:
            return
        self.danmaku_count = int(evt.get("count") or self.danmaku_count)
        if self.danmaku_forward:
            try:
                self.danmaku_forward(evt)
            except Exception:
                pass
        self.push()
