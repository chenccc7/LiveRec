"""单个直播间的录制任务：解析流地址 → 拉起 ffmpeg → 解析进度 → 断流重连。"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import threading
import time
from datetime import datetime
from typing import Any, Callable

from . import paths, resolver
from .hlsproxy import HlsProxy
from .logbook import log

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# Windows 下 GUI 程序拉起 ffmpeg 会弹一个黑窗口（ffmpeg 是控制台程序），
# CREATE_NO_WINDOW 让它完全在后台跑，不占桌面也不抢焦点。
_NO_WINDOW_FLAGS = 0x08000000 if os.name == "nt" else 0
PLATFORM_LABEL = {"douyin": "抖音", "bilibili": "哔哩哔哩", "douyu": "斗鱼", "custom": "自定义"}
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
    if platform == "bilibili":
        headers["Referer"] = "https://live.bilibili.com/"
    elif platform == "douyin":
        headers["Referer"] = "https://live.douyin.com/"
    try:
        proxy = HlsProxy(url, headers=headers)
        base = proxy.start()
    except Exception as exc:
        log("WARN", f"HLS 中转启动失败（直接拉原地址）：{exc}")
        return None
    if not quiet:
        log("INFO", f"HLS 中转已启动 → {base}live.m3u8")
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
        self._quality_checked = False  # 本场是否已经按房间真实档位校正过画质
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
        self._no_data = False
        self._no_data_streak = 0
        self._zero_streak = 0
        self._attempt_started_at = 0.0
        self._last_chunk_ok = False
        self._start_logged = False
        self._hls_logged = False
        self._chunk_index = 0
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
        self._refresh_disk()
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
    async def _record_once(self, stream_url: str, lines: list[str] | None = None) -> None:
        cfg = self.cfg
        self._no_data = False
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
        ext = {"ts": "ts", "mkv": "mkv", "flv": "flv", "mp4": "mp4",
               "mp3": "mp3", "m4a": "m4a"}.get(fmt, "ts")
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
        proxy = _start_hls_proxy(stream_url, self.platform, quiet=self._hls_logged)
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
        last_beat = time.time()
        pump = asyncio.create_task(self._pump())
        while True:
            done, _ = await asyncio.wait({pump}, timeout=1)
            if done:
                break
            # 等真正写进第一批字节再开弹幕：死线路上不该留下空弹幕文件
            if self._dm_session is None and (
                    self._attempt_bytes > 0 or self.size > (self._base_bytes or 0)):
                await self._start_danmaku(out_dir)
            # 每分钟留一条「还活着」的日志
            if time.time() - last_beat >= 60 and self.size > 0:
                last_beat = time.time()
                log(
                    "INFO",
                    f"{self.anchor or self.url} 录制中 {self.size_text}"
                    f"（{self.resolution or '-'} {self.bitrate or '-'}，"
                    f"已录 {int(self.elapsed)} 秒）",
                )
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
        self._proc = None
        if proxy is not None:
            proxy.stop()
            proxy = None

        chunk_bytes = self.size - self._base_bytes
        if chunk_bytes > 0:
            # 把这一段的字节并进累计基准：下一次重连时卡片体积要接着往上走
            self._base_bytes = self.size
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

        await self._stop_danmaku()
        if self._stop.is_set():
            return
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
        cmd += [
            "-i", stream_url,
            "-bufsize", "8000k", "-max_muxing_queue_size", "1024",
            "-flush_packets", "1",
        ]
        seg = ["-f", "segment", "-segment_time", str(split_time), "-reset_timestamps", "1"]
        # 只有带视频轨的格式才需要（也是唯一会用到 bsf 的地方）
        vbsf = ["-bsf:v", bsf] if bsf else []
        if fmt == "mp3":
            cmd += ["-map", "0:a", "-c:a", "libmp3lame", "-b:a", "192k"]
            cmd += seg + ["-segment_format", "mp3"] if split else ["-f", "mp3"]
        elif fmt == "m4a":
            cmd += ["-map", "0:a", "-c:a", "aac", "-b:a", "192k"]
            cmd += seg + ["-segment_format", "ipod"] if split else ["-f", "ipod"]
        elif fmt == "mkv":
            cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-flags", "global_header"]
            cmd += vbsf
            cmd += seg + ["-segment_format", "matroska"] if split else ["-f", "matroska"]
        elif fmt == "mp4":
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

    def _refresh_disk(self) -> None:
        """以磁盘实际文件为准修正大小/分段数（比 ffmpeg 自报更可靠）。"""
        if not self.out_dir or not self._files_prefix:
            return
        # 卡片每秒都要刷新体积：最多 0.5 秒算一次，避免 listdir+stat 把界面拖住
        now = time.time()
        if now - getattr(self, "_disk_at", 0.0) < 0.5:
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
            total = max(total, self.size - self._base_bytes)
            self.size = self._base_bytes + total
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

        client = create_client(self.platform, self.url, self.cfg.cookie(self.platform))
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
