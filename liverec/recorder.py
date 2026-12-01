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

from . import concat, paths, resolver
from .hlsproxy import HlsProxy
from .logbook import log

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# Windows 下 GUI 程序拉起 ffmpeg 会弹一个黑窗口（ffmpeg 是控制台程序），
# CREATE_NO_WINDOW 让它完全在后台跑，不占桌面也不抢焦点。
_NO_WINDOW_FLAGS = 0x08000000 if os.name == "nt" else 0
PLATFORM_LABEL = {"douyin": "抖音", "bilibili": "哔哩哔哩", "huya": "虎牙", "douyu": "斗鱼", "custom": "自定义"}
_BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_RES_RE = re.compile(r"Stream #\d+:\d+.*?(\d{2,5})x(\d{2,5})")
_PROGRESS_KEYS = ("out_time_us", "total_size", "bitrate", "speed", "progress")

# 录制过程中不会因为「多久没有新数据」而停止录制：
# 只有 ffmpeg 自己退出才会收尾（虎牙还会按签名过期分片续录）。


def safe_name(text: str, fallback: str = "未知主播") -> str:
    out = _BAD_CHARS.sub("_", (text or "").strip()).strip(" ._")
    return (out[:60] or fallback)


def _fmt_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.2f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024
    return f"{num:.2f} TB"

def _md5_of(path: str, chunk: int = 1024 * 1024) -> str:
    """算文件的 md5，用来判断「换地址之后有没有把同一段又下一遍」。"""
    import hashlib
    h = hashlib.md5()
    try:
        with open(path, "rb") as fp:
            while True:
                data = fp.read(chunk)
                if not data:
                    break
                h.update(data)
    except OSError:
        return ""
    return h.hexdigest()



def _start_hls_proxy(url: str, platform: str, room_url: str = "",
                     cookie: str = "", proxy_addr: str = "",
                     quiet: bool = False) -> HlsProxy | None:
    """m3u8 地址才需要本地中转（把分片的相对 URI 改写成带签名的绝对地址）。"""
    if ".m3u8" not in url.lower():
        return None
    headers = {"User-Agent": UA}
    if platform == "bilibili":
        headers["Referer"] = "https://live.bilibili.com/"
        headers["Origin"] = "https://live.bilibili.com"
    elif platform == "huya":
        headers["Referer"] = "https://m.huya.com/"
        headers["Origin"] = "https://m.huya.com"
    elif platform == "douyin":
        headers["Referer"] = "https://live.douyin.com/"
    try:
        # 虎牙的 wsSecret 是「一次一签」的：播放列表每刷新一次都要重算，否则第二次就 403
        signer = None
        if platform == "huya":
            from . import huya as huya_mod  # noqa: PLC0415 - 虎牙实现在独立模块

            def signer(candidate: str) -> str:  # noqa: F811
                # 纯本地重算 wsSecret（微秒级）：stream-rec 也是这么做的。
                # 刻意不在刷新里请求接口——一次几百毫秒会把 ffmpeg 的播放列表请求拖到超时；
                # wsTime 真过期时由录制端换段重新 resolve 拿新的。
                return huya_mod.resign(candidate) or candidate

        # key 用房间地址：分片去重表要跨「换地址续录」的多个代理实例共享
        proxy = HlsProxy(url, headers, signer=signer, key=room_url or url)
        proxy.start()
        # 同一条直播会反复续段，每次都打一行会把日志刷满；只在这一场第一次启动时记。
        if not quiet:
            log("INFO", f"HLS 中转已启动 → {proxy.local_url}")
        return proxy
    except Exception as exc:  # noqa: BLE001
        log("WARN", f"HLS 中转启动失败（改用原始地址）：{exc}")
        return None


# 虎牙「两层模型」的两个节奏：
#   线路层——这条线路还能不能出数据；不能就换下一条（换线 + 探活 + 黑名单）
#   场层  ——主播还在不在播；只在线路失败（8 秒不动 / 一个字节都没出）时问一次接口，不在播才收尾
# 线路连续失败时的退避：1 → 2 → 4 → 8 → 15 秒；到了静默线再放慢到 60 秒一次
_LINE_BACKOFF = (1.0, 2.0, 4.0, 8.0, 15.0)
_MIN_CHUNK_SECONDS = 8.0
"""一段至少要录到这么多秒、这么多字节，才算「这条线路可用」。

比它短的多半是上游播放列表只推进了几秒就 EOF（现象是每 2 秒重开一次、
日志里连刷「开始录制」）。这种段照样算进已录体积，但要当作线路失败，
交给换线 + 退避，而不是原地高频重开。
"""
_MIN_CHUNK_BYTES = 300 * 1024
# 静默上限：连续失败到这个次数后，退避固定 60 秒、日志从 WARN 降成 INFO，
# 免得「接口显示在播、实际一直拉不到」时每秒一条日志把日志文件刷爆。
_LINE_SILENT_AFTER = 12
_LINE_SILENT_BACKOFF = 60.0


class RecordTask:
    """一个直播间的完整状态与录制循环。"""

    def __init__(self, room_id: str, url: str, quality: str, cfg,
                 on_update: Callable[[dict], None], danmaku: bool = True,
                 split_mode: str = "default", split_seconds: int = 0):
        self.room_id = room_id
        self.url = url
        self.quality = quality
        self.quality_note = ""
        self.quality_actual = ""
        self.cfg = cfg
        self.on_update = on_update
        self.danmaku_enabled = danmaku
        # 每个房间可以各自决定分段策略：default=跟随全局配置，off=不分段，
        # custom=用房间自己填的时长（最少 60 秒）
        self.split_mode = (split_mode or "default").lower()
        self.split_seconds_override = int(split_seconds or 0)
        self._split_time = 0

        self.status = "idle"          # idle|waiting|recording|stopped|error
        self.anchor = ""
        self.title = ""
        self.platform = resolver.detect_platform(url)
        # 虎牙「两层模型」（方案 C）：
        #   线路层只关心「这条线能不能出数据」→ 不能就换线，用失败次数控制退避；
        #   场层只关心「主播还在不在播」→ 只在线路失败时问一次接口（见 _huya_tick）。
        # 所以要记的就只有：连续失败次数、这一段是不是「卡住」。
        self._line_fails = 0
        self._line_key = ""
        self._attempt_started_at = 0.0
        self._last_chunk_ok = False
        self._start_logged = False
        self._stalled_chunk = False
        self._hls_logged = False
        self._no_data = False
        self._no_data_streak = 0
        self._zero_streak = 0
        self._chunk_index = 0
        self._part_meta: list[dict[str, Any]] = []
        self._first_byte_at = 0.0
        self._parts: list[str] = []
        self.error = ""
        self.started_at = 0.0
        self.elapsed = 0.0
        # 虎牙一场会被切成多段，已录时长要跨段累计，不能每段归零
        self._elapsed_base = 0.0
        self._force_probe = False
        self._url_expire_at = 0.0
        self._disk_task = None
        self._merging = False
        self._merge_note_prev = ""
        self._disk_at = 0.0
        # 分片模式（虎牙 + 开了分段录制）：分片先落临时目录，攒够分段时长再合并
        self._shard_mode = False
        self._flushing = False
        self._finalize_task = None
        self._session_prefix = ""
        self._tmp_dir = ""
        self._part_seq = 0
        self._seam_names: set[str] = set()
        self._seam_pending = False
        self._seam_min_index = 0
        # 合并分片要串行：录制循环的定期 flush 和收尾线程可能同时跑
        self._shard_lock = threading.Lock()
        self._shard_dur: dict[str, float] = {}
        self.size = 0
        # 已经收工的那几段一共多少字节：之后重连时 size 从它接着往上加，
        # 卡片上的「文件大小」才是整场累计（不是只剩当前这一段）。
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
        self.note = ""                # 给卡片看的补充说明（如「60 秒无数据已停止」）

        self._stop = asyncio.Event()
        self._proc: asyncio.subprocess.Process | None = None
        self._loop_task: asyncio.Task | None = None
        self._dm_session = None
        self._last_push = 0.0
        self._files_prefix = ""
        self._live_since = 0.0
        self._last_error_lines: list[str] = []
        self.danmaku_forward: Callable[[dict], None] | None = None
        # 最近一次文件体积增长的时刻。只用来判断「虎牙这一段是不是卡死了要换新地址」，
        # 不会因为超时就停止录制（停止是用户明确要求去掉的）。
        self._last_growth = 0.0
        # 分片模式下 ffmpeg 自报的「这一段写了多少」：只用来判断有没有在写，
        # 不参与卡片体积（体积以磁盘为准，避免和已合并成品重复累加）。
        self._attempt_bytes = 0
        self._quality_checked = False  # 本场是否已经按房间真实档位校正过画质

    # ---------- 对外快照 ----------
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
            # 合并分片时卡片要有个明确的「在干活」标记，否则体积/时长不动像卡死
            "merging": bool(getattr(self, "_merging", False)),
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
        self._line_fails = 0
        self._line_key = ""
        self._attempt_started_at = 0.0
        self._last_chunk_ok = False
        self._start_logged = False
        self._stalled_chunk = False
        self._hls_logged = False
        self._chunk_index = 0
        self._parts: list[str] = []
        self.size = 0
        self.size_text = "0 B"
        self.bitrate = ""
        self._rate_bytes = 0.0
        self._rate_t = 0.0
        self._rate_smooth = 0.0
        self.resolution = ""
        self.segments = 0
        self.current_file = ""
        self.record_url = ""
        self.started_at = 0.0
        self.elapsed = 0.0
        # 虎牙一场会被切成多段，已录时长要跨段累计，不能每段归零
        self._elapsed_base = 0.0
        self._force_probe = False
        self._url_expire_at = 0.0
        self._disk_task = None
        self._merging = False
        self._merge_note_prev = ""
        self._disk_at = 0.0
        self._shard_mode = False
        self._flushing = False
        self._finalize_task = None
        self._session_prefix = ""
        self._tmp_dir = ""
        self._part_seq = 0
        self._seam_names: set[str] = set()
        self._seam_pending = False
        self._seam_min_index = 0
        self._shard_lock = threading.Lock()
        self._shard_dur = {}
        self.next_check_at = 0.0
        # 弹幕状态也得跟着清零：否则新一场的计数会从上一场的数字开始跳，
        # 卡片上的「弹幕 N 条」就会一会儿大一会儿小。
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
        if not self._shard_mode:
            # 分片模式下每片已经是成品，不进「待拼接」清单
            self._remember_part()
        # 收尾合并可能要几十秒到一两分钟（几 GB 的分片），不能把「停止」按钮卡住：
        # 状态先切过去、卡片立刻能点，合并放到后台任务里做，合并完再更新一次卡片。
        pending = bool(self._parts) or (self._shard_mode and self._tmp_dir)
        if pending:
            self.note = "已停止，正在后台合并分片（不用担心，合并完就落盘）"
            self.push(force=True)
            self._finalize_task = asyncio.create_task(self._finalize_queued())
        else:
            self.push(force=True)
        if was_recording:
            # 停录默认是「静默」的，出问题时看不出录音是谁停的；记一条便于排查。
            log("INFO", f"{self.anchor or self.url} 录制任务已停止（{status}），本段 {self.size_text}")

    async def _finalize_queued(self) -> None:
        """后台把这次直播的分段拼起来（不阻塞「停止」按钮）。"""
        try:
            await self._finish_session(blocking=True, reason="停止录制")
            self.note = "已停止，分片合并完成"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # 拼接/转封装是收尾动作，失败了也不能让「停止录制」整体失败：
            # 分段文件都还在磁盘上，用户仍能拿到内容，日志里写清原因即可。
            log("WARN", f"{self.anchor or self.url} 收尾合并失败（分段已保留）：{type(exc).__name__}: {exc}")
            self.note = "已停止（合并失败，分段文件已保留）"
        # 合并前后体积会有一点差（容器头、被丢掉的多余分片），停下来的这一刻
        # 按磁盘上的真实文件重算一次，卡片上的数字才是「双击能看到的那个大小」。
        self._snap_size()
        self.push(force=True)

    def _snap_size(self) -> None:
        """按磁盘真实体积校正 size（允许变小，和 _refresh_disk 的单调策略相反）。"""
        if not self.out_dir or not self._files_prefix:
            return
        saved_shard, saved_base, saved_size = self._shard_mode, self._base_bytes, self.size
        self._shard_mode, self._base_bytes, self.size = False, 0, 0
        try:
            self._refresh_disk()
        except Exception:  # noqa: BLE001
            self.size = saved_size
            self.size_text = _fmt_size(saved_size)
        finally:
            self._shard_mode, self._base_bytes = saved_shard, saved_base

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
                # 解析卡死会让整张卡永远停在「等待开播」且毫无日志，这里硬性限时：
                # 虎牙的 CDN 偶尔回一条不结束的响应，线程里的 requests 会一直挂着。
                if self.platform == "huya":
                    # 虎牙的 wsSecret 只有 20–30 秒有效期，分片续录必须重新拿地址，
                    # 否则会一直复用缓存里那条已经过期的 URL（表现就是「录着录着停住」）。
                    from . import huya as huya_mod  # noqa: PLC0415

                    # 只刷新房间信息、保留线路游标：否则每次循环都从第 0 个候选开始，
                    # 「换新地址」其实永远换到同一条线。
                    huya_mod.refresh(self.url)
                    try:
                        from . import huya_ytdlp  # noqa: PLC0415

                        huya_ytdlp.clear(self.url)
                    except Exception:  # noqa: BLE001
                        pass
                info = await asyncio.wait_for(
                    resolver.resolve(
                        self.url,
                        self.quality,
                        cookie=cfg.cookie(self.platform),
                        proxy="",
                        # 虎牙必须探活：它的 403 是按线路来的（同一房间 TX 挂了 HS 还活着），
                        # 直接把死线路交给 ffmpeg 就变成一次 5XX 失败。
                        probe=True,
                    ),
                    timeout=75,
                )
                # 虎牙：拿到地址的同时它会给出「什么时候该换签」（签发后 ~100 秒）。
                # 记录下来，让 _record_once 在过期前主动收尾，而不是等 CDN 掐断。
                if self.platform == "huya":
                    try:
                        self._url_expire_at = float(info.get("expire_at") or 0.0)
                    except (TypeError, ValueError):
                        self._url_expire_at = 0.0
                    self._line_key = str(info.get("line_key") or "")
            except asyncio.TimeoutError:
                self._to_error("解析超时（75 秒没有结果），稍后重试")
                await self._wait(self.cfg.check_interval())
                continue
            except Exception as exc:
                if getattr(exc, "user_facing", False):
                    self._to_error(str(exc))
                else:
                    self._to_error(f"解析异常：{type(exc).__name__}: {exc}")
                await self._wait(self.cfg.check_interval())
                continue

            if info.get("error"):
                self._to_error(str(info["error"]))
                await self._wait(self.cfg.check_interval())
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
                await self._flush_parts_before_wait()
                self.status = "waiting"
                self.error = ""
                interval = cfg.check_interval()
                self.next_check_at = time.time() + interval
                self.push(force=True)
                log("INFO", f"{self.anchor or self.url} 未开播，{interval}s 后再次检测")
                await self._wait(interval)
                continue

            # 房间的档位会随主播推流变化；自动/无人值守拉起时不会走「添加直播间」的画质探查，
            # 所以开录前用房间当前真实档位校正一次，避免卡片写着旧档位、实际录的是另一档。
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
                    # 不管平台叫法是否不同，都把「实际要用的档位」写回 self.quality：
                    # snapshot() 里的 quality 就是卡片上显示的档位，必须与真正解析用的档位一致。
                    self.quality = effective
                    self.quality_actual = effective
                    if message:
                        # 真的换了档（房间没这个档位才降级）才在卡片上标「降级」原因；
                        # 只是平台叫法不同（原画 vs 原画（蓝光30M））就静默用真实档位去解析。
                        self.quality_note = message
                        log("INFO", f"{self.anchor or self.url} {message}")
                    self.push(force=True)
                    try:
                        changed = await resolver.resolve(
                            self.url, effective,
                            cookie=cfg.cookie(self.platform),
                            proxy="",
                        )
                    except Exception as exc:  # noqa: BLE001
                        log("WARN", f"{self.anchor or self.url} 按「{effective}」重新解析失败：{exc}")
                        changed = {}
                    if changed.get("is_live") and changed.get("record_url"):
                        info = changed

            await self._record_once(info["record_url"], info.get("lines") or [])
            if self._stop.is_set():
                return
            if self.platform == "huya":
                # 虎牙：两层模型。线路层换线、场层判在播，_run 本身不参与判定。
                await self._huya_tick()
                continue
            if self._no_data and self._no_data_streak >= 2:
                # 线路一个字节都没出：不报错、不换线，直接回等待开播等下一轮检测。
                self._no_data = False
                self._no_data_streak = 0
                await self._flush_parts_before_wait()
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
            self._remember_part()
            await self._finish_session(reason="主播下播或断流")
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
        """房间级分段策略：default 跟随全局，off 不分段，custom 用房间自填时长。"""
        cfg = self.cfg
        mode = (getattr(self, "split_mode", "default") or "default").lower()
        if mode == "off":
            return False, cfg.split_seconds()
        if mode == "custom":
            secs = int(getattr(self, "split_seconds_override", 0) or 0) or cfg.split_seconds()
            return True, max(10, min(secs, 12 * 3600))
        return cfg.split_enabled(), cfg.split_seconds()

    # ---------- 单次录制 ----------
    async def _record_once(self, stream_url: str, lines: list[str] | None = None) -> None:
        cfg = self.cfg
        self._no_data = False
        # 注意：这里不清 _no_data_streak。它记的是「连续几次尝试都没拿到数据」，
        # 每次尝试都清零的话，下面的「连续 2 次才回到等待开播」永远不会成立，
        # 表现就是停播的房间每分钟刷一条「45 秒没有收到任何数据（第 1 次）」。
        fmt = cfg.save_format()
        split, split_time = self._split_config()
        self._split_time = split_time
        # 虎牙：走 HLS（几秒一个的传输分片），ffmpeg 用小 segment 落成临时分片，
        # 攒够「单段时长」就合并成一个文件放进保存目录；录制全程不断线。
        shard_mode = self.platform == "huya" and split
        self._shard_mode = shard_mode
        self._chunk_max = 0.0
        if self.platform == "huya":
            # 虎牙的签名大约 100 秒就该换了：提前 10 秒收尾这一段，主动换签续录。
            # 如果拿不到 expire_at（老地址/续签出来的），就退回「不主动切」。
            expire_at = float(getattr(self, "_url_expire_at", 0.0) or 0.0)
            if expire_at > 0:
                planned = expire_at - time.time() - 10.0
                self._chunk_max = max(20.0, min(planned, 150.0))
        shard_seconds = 4 if shard_mode else split_time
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
        if shard_mode and self._session_prefix:
            # 分片模式下续段沿用同一套文件名，序号接着往下排，
            # 否则每重连一次就换一个前缀，一场直播会散成好几堆分片。
            prefix = self._session_prefix
        else:
            prefix = f"{anchor}{title_part}_{stamp}"
            if shard_mode:
                self._session_prefix = prefix
                self._part_seq = 0
                self._seam_names.clear()
                self._seam_pending = False
                self._seam_min_index = 0
                self._shard_dur = {}
                self._batch_reset()
        self._files_prefix = prefix
        # 分片先落在临时目录（和保存目录同一个盘，合并后 os.replace 秒级移动），
        # 攒够单段时长合并成成品后再放进保存目录。
        self._tmp_dir = ""
        if shard_mode:
            self._tmp_dir = os.path.join(root, "merge-tmp", prefix)
            os.makedirs(self._tmp_dir, exist_ok=True)
        ext = {"ts": "ts", "mkv": "mkv", "flv": "flv", "mp4": "mp4",
               "mp3": "mp3", "m4a": "m4a"}.get(fmt, "ts")
        chunk_fmt = fmt
        if self.platform == "huya" and ext in ("ts", "mkv", "mp4"):
            # 虎牙原生就是 FLV，分段直接用 FLV 落盘最稳（-c copy 不必重打 TS），
            # 分片就是成品；用户选了别的格式时只做一次转封装。
            ext = "flv"
            chunk_fmt = "flv"
        # 只保留一条线路：虎牙的多线路里大部分是 403 的死线路，其它平台给的第一条
        # 就是正片线路。线路没数据就直接回等待开播，不再「换下一条试试」——
        # 那样只会让卡片看起来一直在录、实际什么都没录进去。
        candidates: list[str] = [stream_url]

        # 虎牙开分段时：分片写进临时目录（每片几秒），攒够 split_time 再合并；
        # 不开分段时就是单文件，签到期/断流后重连再收尾拼接。
        # 分片直出（临时目录 + 分片清单）只对虎牙生效；其它平台保持原来的行为：
        # ffmpeg 直接按分段时长把成品切到保存目录，不写清单、不经过临时目录。
        ffmpeg_split = split
        seg_start = 0
        # 不让 ffmpeg 自己写 -segment_list：分片信息与分片时长由我们的两份文本负责，
        # 否则临时目录里会多出第三份「index.txt」。
        if shard_mode:
            # 续段时序号从已有最大分片 +1 开始，不然新起的 ffmpeg 会从 000
            # 重新编号，把上一段录好的分片覆盖掉。
            seg_start = self._max_shard_index(self._tmp_dir, prefix) + 1
            if self.size > 0:
                # 新连接：从 seg_start 开始的分片属于「接缝以后」，合并时要裁掉重叠部分。
                self._seam_pending = True
                self._seam_min_index = seg_start

        def make_pattern(index: int) -> str:
            # 每条候选线路用独立文件名：否则后一条线路重开会把前一条已录的数据覆盖掉，
            # 表现就是「录了一会儿文件变小/前面内容没了」。
            stem = prefix if index == 0 else f"{prefix}_{index + 1}"
            if shard_mode:
                # 临时分片：一个分片几秒，攒够了再合并进保存目录
                return os.path.join(self._tmp_dir, f"{stem}_%04d.ts")
            name = f"{stem}_%03d.{ext}" if ffmpeg_split else f"{stem}.{ext}"
            return os.path.join(out_dir, name)

        out_pattern = make_pattern(0)

        # 续段（换地址/换签名）不是新的一场：started_at 只有首次开录时才设，
        # 否则卡片上的「录制时长」每换一次地址就归零。
        if not self.started_at:
            self.started_at = time.time()
        self._live_since = time.time()
        self.elapsed = getattr(self, "_elapsed_base", 0.0)
        self.size = self._base_bytes
        self.size_text = _fmt_size(self.size)
        if not (shard_mode and self._session_prefix == prefix and self._part_seq):
            self.segments = 0
        self.current_file = os.path.basename(out_pattern.replace("%03d", "000").replace("%04d", "0000"))
        self.status = "recording"
        self.error = ""
        self.next_check_at = 0.0
        self._last_error_lines = []
        self.note = ""
        self.push(force=True)
        # 只在「本场第一次」或「上一段是有效段」时打这条，避免线路高频失败时
        # 日志里连刷好几条一模一样的「开始录制」。
        if not self._start_logged or self._last_chunk_ok:
            self._start_logged = True
            log("SUCCESS", f"{anchor} 开始录制（{platform_label} · {self.quality} · "
                           f"{fmt.upper()}）→ {out_dir}")

        healthy = False
        for index, candidate in enumerate(candidates):
            if self._stop.is_set():
                break
            # HLS 播放列表里常是相对 URI（B站 fMP4 尤其如此），ffmpeg 解析时会丢掉
            # playlist 上的签名 query 导致分片 403，这里过一层本地中转把它改写绝对。
            proxy = _start_hls_proxy(candidate, self.platform, room_url=self.url,
                                 quiet=self._hls_logged,
                                     cookie=self.cfg.cookie(self.platform),
                                     proxy_addr="")
            if proxy is not None:
                self._hls_logged = True
            target = proxy.local_url if proxy else candidate
            out_pattern = make_pattern(index)
            self.current_file = os.path.basename(out_pattern.replace("%03d", "000").replace("%04d", "0000"))
            cmd = self._build_cmd(target, out_pattern, chunk_fmt, ffmpeg_split, shard_seconds,
                                  allow_any_ext=bool(proxy), seg_start=seg_start,
                                  seg_fmt="mpegts" if shard_mode else "")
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
            except Exception as exc:
                self._to_error(f"启动 ffmpeg 失败：{exc}")
                await self._stop_danmaku()
                return

            self._last_error_lines = []
            attempt_started = time.time()
            self._attempt_started_at = attempt_started
            self._last_growth = time.time()
            self._first_byte_at = 0.0
            last_beat = time.time()
            last_shard_check = 0.0
            pump = asyncio.create_task(self._pump())
            while True:
                done, _ = await asyncio.wait({pump}, timeout=1)
                if done:
                    break
                # 等真正写进第一批字节再开弹幕：死线路上一直拉不到数据的那几次尝试
                # 不该留下跟视频对不上的空弹幕文件。
                if self._dm_session is None and (
                        self._attempt_bytes > 0 or self.size > (self._base_bytes or 0)):
                    await self._start_danmaku(out_dir)
                if shard_mode and time.time() - last_shard_check >= 5:
                    # 攒够「单段时长」就把临时分片合并成一个成品放进保存目录
                    last_shard_check = time.time()
                    await self._flush_ready_shards()
                    self._sync_segments()
                    self.push()
                # 每分钟留一条「还活着」的日志：出问题时能一眼看出是录着不涨还是彻底没动。
                if time.time() - last_beat >= 60 and self.size > 0:
                    last_beat = time.time()
                    log(
                        "INFO",
                        f"{self.anchor or self.url} 录制中 {self.size_text}"
                        f"（{self.resolution or '-'} {self.bitrate or '-'}，"
                        f"已录 {int(self.elapsed)} 秒）",
                    )
                # 一个字节都没出：这条线路就是死的（403/秒断/挂住），
                # 直接结束这一段，回到「等待开播」，不换线路、也不报错。
                first_wait = 45.0 if self.platform == "huya" else 20.0
                # 虎牙已续过段（说明这条线路是能出数据的）时只看 8 秒；
                # 第一段仍给 45 秒冷启动时间，否则 HLS 还没起播就被判死。
                if self.platform == "huya" and self._chunk_index > 0:
                    first_wait = 8.0
                chunk_now = self.size - self._base_bytes
                if chunk_now <= 0 and time.time() - attempt_started > first_wait:
                    # 虎牙的「没数据」全部交给 _huya_tick() 判定（两层模型），
                    # 这里只负责把这一次尝试结束掉，不记账、不打日志——
                    # 否则会和 _huya_tick() 的「连续第 N 次」两套编号同时出现。
                    if self.platform != "huya":
                        self._no_data = True
                        # 连续两次都没出数据才回等待；只失败一次就先重试，别把整场打断。
                        self._no_data_streak += 1
                        # 另有「连续多少次尝试一个字节都没拿到」，用来逐步拉长检测间隔，
                        # 免得停播的房间每分钟刷一条 WARN。
                        self._zero_streak += 1
                        # 前两次用 WARN 提醒用户；再往后属于会自己恢复的情况，降成 INFO。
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
                # 虎牙主动切段：录满单段上限就正常收尾、换新签名接着录。
                # 不是出错，日志里单独记一条，方便和「无写入」区分。
                if (self.platform == "huya" and self._chunk_max
                        and time.time() - attempt_started > self._chunk_max
                        and self.size > self._base_bytes):
                    log("INFO", f"{anchor} 这一段录满 {int(self._chunk_max)} 秒，"
                                f"正常切段续录")
                    if self._proc:
                        with contextlib.suppress(ProcessLookupError):
                            self._proc.terminate()
                    break
                # 虎牙专用：已经录到过数据、但这一段 20 秒没有任何增长。
                # 这不是「停录」，而是换一条新签名的地址接着录（每段单独落文件），
                # 否则 ffmpeg 会挂在那里不动、卡片一直显示「录制中」但体积不变。
                if (self.platform == "huya"
                        and not getattr(self, "_flushing", False)
                        and (self.size > self._base_bytes or self._chunk_index > 0)
                        and time.time() - attempt_started > 20.0
                        and time.time() - self._last_growth > 8.0):
                    # 这一段算「这条线路失败了」，但判死/换线不在这里做：
                    # 打个标记交给 _run() 的 _huya_tick()（线路层统一处理）。
                    self._stalled_chunk = True
                    written = _fmt_size(self.size - self._base_bytes)
                    log("WARN", f"{anchor} 这 8 秒没有再写入数据（已写入 {written}），"
                                f"这条线路不走了")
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

            # 这一段新录到的字节（要减掉之前的累计，否则第二段一开始就「健康」）
            chunk_bytes = self.size - self._base_bytes
            # 这一段已经落盘（哪怕是被 CDN 掐断的），记下来供收尾时拼接
            if chunk_bytes > 0:
                # 把这一段的字节并进累计基准：下一次重连（B站 HLS 断流、斗鱼换线）时
                # 卡片上的「文件大小」要接着往上走，而不是只剩当前这一段的体积。
                # 虎牙例外：它按「一段一签」续录，_base_bytes 由下面的续段分支推进，
                # 这里若也写成 size，size - base 永远是 0，续段分支就再也进不去了。
                if self.platform != "huya":
                    self._base_bytes = self.size
                if not shard_mode:
                    # 分片模式下每片本身就是成品文件，不进「待拼接」清单
                    self._remember_part()
                # 有数据的一段结束：已录时长累计进来（虎牙一场要续好几段，
                # 不累计的话卡片上的时长每段都会归零），并把「连续无写入」清零。
                self._elapsed_base = (getattr(self, "_elapsed_base", 0.0)
                                      + max(0.0, time.time() - self._live_since))
                self.elapsed = self._elapsed_base
                # 累计进 base 之后必须把起点也挪到「现在」，否则 snapshot 里
                # base + (now - live_since) 会把同一段时间算两遍（时长瞬间跳高）。
                self._live_since = time.time()
                self._force_probe = False
                # 这一段拿到数据了：连续无数据计数从头算
                self._no_data = False
                self._no_data_streak = 0
                self._zero_streak = 0
            # 只有一条线路，录到了就继续（虎牙走分片续录），没录到就回等待开播。
            healthy = chunk_bytes > 512 * 1024 or (code in (0, None) and self.elapsed >= 20)
            if chunk_bytes <= 0 and not self._stop.is_set():
                if self._last_error_lines:
                    log("WARN", f"{anchor} 这一段没出数据，ffmpeg 最后一行："
                                  f"{self._last_error_lines[-1]}")
                if self.platform != "huya":
                    self._no_data = True
                    self._no_data_streak += 1
                    self._zero_streak += 1
                self._discard_empty_files(out_dir, prefix)
            break

        if self.platform != "huya":
            # 虎牙是「分片续录」：一段签到期就重开一段，弹幕要跨段连着，
            # 否则卡片上的条数会随每段归零、看起来「一会大一会小」。
            await self._stop_danmaku()
        if self._stop.is_set():
            return
        if self.platform == "huya":
            # 虎牙这一段结束后怎么办，全部交给紧接着执行的 _huya_tick()：
            # 线路层决定换不换线，场层决定是不是已经下播。这里只把快照推出去。
            self.push(force=True)
            return
        if self._no_data and self._no_data_streak >= 2:
            # 连续两次都没出数据：不报错、不换线，回等待开播等下一轮检测。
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
        elif self._shard_mode:
            log("INFO", f"{anchor} 这一段结束（{_fmt_size(self.size)}，分片继续攒，攒够时长再合并）")
        else:
            log("INFO", f"{anchor} 本次录制结束（{_fmt_size(self.size)}，{self.segments or 1} 个文件）")
        self.push(force=True)

    async def _flush_parts_before_wait(self) -> None:
        """进「等待开播」等于这一场结束：先把已录的分段合成一个文件。

        下一轮开播就是新的一场，分段只在整场内有效；不在这里合并的话，
        这些分段会一直散在目录里，等下次停止时才拼，时间戳还对不上。
        """
        if not self._parts and not self._shard_mode:
            return
        proc = self._proc
        if proc is not None and proc.returncode is None:
            # 还有一段正在写，别动它的文件
            return
        await self._finish_session(blocking=True, force=True)

    def _rotate_route(self) -> None:
        """虎牙换线：丢房间信息缓存 + 把线路游标推进一格。

        旧实现会调用 drop_cache()，它把 _PREFERRED 一起清掉，于是下一轮又从第 0 个
        候选开始——「换新地址」永远换到同一条线，日志就会一直刷「拉不到数据」。
        """
        if self.platform != "huya":
            return
        with contextlib.suppress(Exception):
            resolver.rotate_route(self.url)

    def _drop_partial_tail(self) -> None:
        """中断时最后写出的那个分片是残缺的：删掉，重连时会重新下完整的一片。"""
        if not (self._shard_mode and self._tmp_dir):
            return
        try:
            from . import hlsproxy as _hlsproxy

            if not _hlsproxy.interrupted_recent(self.url):
                return
            files = self._shard_files(self._tmp_dir, self._files_prefix, min_size=0)
            if not files:
                return
            tail = files[-1]
            broken_at = _hlsproxy.last_interrupt_at(self.url)
            mtime = os.stat(tail).st_mtime
            # 精确定位：中断发生时「正在写」的那个分片，它的修改时间必然贴着中断时刻；
            # 上一个已写完的分片要早大约一个分片的时长。
            if broken_at and mtime < broken_at - 2.5:
                return
            dur = self._shard_duration(tail)
            # 两个条件都要满足：贴中断时刻 + 明显短于常规分片。
            # 只看时间会误删「刚写完但完整」的那一片（实测丢过 4.0 秒的完整片）。
            ref = max(self._shard_dur.values() or [0.0])
            if ref and dur >= ref * 0.9:
                return
            name = os.path.basename(tail)
            os.remove(tail)
            self._shard_dur.pop(name, None)
            log("INFO", f"{self.anchor or self.url} 上一个分片没下完整（{dur:.1f} 秒），"
                        f"已丢掉，重连后补下这一片")
        except Exception as exc:  # noqa: BLE001 清理失败不影响录制
            log("WARN", f"丢弃残缺分片失败：{exc}")

    async def _huya_on_air(self) -> bool | None:
        """问一次虎牙接口：主播此刻是否在播；查不到（网络/风控）返回 None。"""
        try:
            from . import huya as huya_mod  # noqa: PLC0415

            return await asyncio.to_thread(
                huya_mod.live_state, self.url, self.cfg.cookie("huya"), ""
            )
        except Exception:  # noqa: BLE001
            return None

    async def _huya_tick(self) -> None:
        """虎牙「两层模型」：这一段结束之后，只做两件互不干扰的事。

        线路层：这一段没出数据，或出了数据但 8 秒不增长 → 换下一条线路；
                黑名单与探活由 huya.resolve(probe=True) 负责，这里只推进游标 + 退避。
        场层：  只在线路失败（8 秒不动 / 一个字节都没出）时问一次接口，
            接口说不在播才收尾回等待开播；线路正常时不打扰接口。

        没有「自动重启」了：线路问题永远只是换线，只有「主播下播」才是这一场结束。
        """
        label = self.anchor or self.url
        chunk = self.size - self._base_bytes
        stalled = self._stalled_chunk
        self._stalled_chunk = False
        spent = max(0.0, time.time() - float(getattr(self, "_attempt_started_at", 0.0) or 0.0))
        # 只有「录够时长 + 够体积 + 没卡住」才算这条线路可用；几秒钟就 EOF 的
        # 短段按失败处理，否则会 2 秒一轮无限重开。
        healthy = (chunk >= _MIN_CHUNK_BYTES and spent >= _MIN_CHUNK_SECONDS and not stalled)
        failed = not healthy
        self._last_chunk_ok = healthy
        # 上一次读分片读到一半被打断：最后那个分片尾部是残缺的，丢掉它，
        # 重连会从这一片重新下完整的 —— 既不缺口，也不重复。
        self._drop_partial_tail()

        if chunk > 0:
            # 这一段确实录到东西：记一段账，卡片保持「录制中」，下一轮重新解析接着录。
            self._chunk_index += 1
            self._remember_part()
            self._base_bytes = self.size
        if failed:
            self._line_fails += 1
            silent = self._line_fails >= _LINE_SILENT_AFTER
            self.status = "recording"
            self.error = ""
            self.note = (f"这条线路没出数据，正在换下一条（连续第 {self._line_fails} 次）"
                         if not silent else
                         f"线路一直不通（连续第 {self._line_fails} 次），已放慢到 60 秒重试")
            self.push(force=True)
            if silent:
                # 静默期：不再每轮都刷 WARN，只留一条能看出「还在重试」的 INFO
                log("INFO", f"{label} 线路仍不通（连续第 {self._line_fails} 次，已录 "
                            f"{self.size_text}），已放慢到 60 秒重试一次")
            else:
                if stalled:
                    why = "这一段 8 秒没有再写入"
                elif chunk <= 0:
                    why = "这一段一个字节都没拉到"
                else:
                    why = (f"这一段只录到 {spent:.1f} 秒（{_fmt_size(chunk)}），"
                           f"上游列表提前结束")
                log("WARN", f"{label} {why}（已录 {self.size_text}），"
                            f"换下一条线路接着录（连续第 {self._line_fails} 次）")
            # 运行期的证据比探活更硬：ffmpeg 真的跑过了，拉黑 5 分钟让下次解析直接跳过。
            if self._line_key:
                with contextlib.suppress(Exception):
                    huya_mod.mark_bad_key(self._line_key)
            self._rotate_route()
            self._force_probe = True
            with contextlib.suppress(Exception):
                self._sweep_empty_files()
        else:
            self._line_fails = 0
            self.status = "recording"
            self.error = ""
            self.note = ("虎牙签名到期自动续录（分片继续攒，攒够时长再合并）"
                         if self._shard_mode else "虎牙签名到期自动续录（每段单独成文件）")
            self.push(force=True)

        # 场层：只在线路失败时问一次接口——「8 秒不动」或「一个字节都没出」。
        # 线路正常时不打扰接口（旧版每 60 秒问一次，属于白问）。
        if failed:
            on_air = await self._huya_on_air()
            if on_air is False:
                await self._stop_danmaku()
                try:
                    await self._finish_session(
                        blocking=True, force=True, reason="接口显示已下播")
                except Exception as exc:  # noqa: BLE001
                    log("WARN", f"{label} 回等待开播前收尾失败（分片已保留）："
                                f"{type(exc).__name__}: {exc}")
                self.status = "waiting"
                self.error = ""
                self.note = f"接口显示已下播，这一场结束（共 {self.size_text}）"
                self.push(force=True)
                log("INFO", f"{label} 接口显示已下播，本场结束（{self.size_text}），回到等待开播")
                return

        # 换线退避：连续失败时不要一秒一次地打接口；到了静默线固定 60 秒
        if failed:
            if self._line_fails >= _LINE_SILENT_AFTER:
                delay = _LINE_SILENT_BACKOFF
            else:
                delay = _LINE_BACKOFF[min(self._line_fails, len(_LINE_BACKOFF)) - 1]
            await self._wait(delay)
        else:
            await self._wait(1.5)

    @staticmethod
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

    def _shard_files(self, out_dir: str, prefix: str, min_size: int = 0) -> list[str]:
        """临时目录里这场直播已经落盘的分片（按序号排序）。

        用 os.stat 而不是 os.path.getsize：Windows 目录项里的文件大小是懒更新的，
        刚写完的那一片可能还显示 0 字节，会把它当成「不存在」漏掉。
        """
        try:
            names = os.listdir(out_dir)
        except OSError:
            return []
        pat = re.compile(re.escape(prefix) + r"_(\d{3,})\.(?:flv|ts|mkv|mp4)$")
        found: list[tuple[int, str]] = []
        for name in names:
            m = pat.match(name)
            if not m:
                continue
            path = os.path.join(out_dir, name)
            try:
                size = os.stat(path).st_size
            except OSError:
                continue
            if size <= min_size:
                continue
            found.append((int(m.group(1)), path))
        found.sort()
        return [p for _, p in found]

    def _max_shard_index(self, out_dir: str, prefix: str) -> int:
        best = -1
        for path in self._shard_files(out_dir, prefix):
            m = re.search(r"_(\d{3,})\.(?:flv|ts|mkv|mp4)$", path)
            if m:
                best = max(best, int(m.group(1)))
        return best

    def _shard_duration(self, path: str) -> float:
        """分片时长（带缓存：同一片只 probe 一次）。"""
        cache = getattr(self, "_shard_dur", None)
        if cache is None:
            cache = self._shard_dur = {}
        key = os.path.basename(path)
        if key in cache:
            return cache[key]
        try:
            dur = concat.probe_duration(path)
        except Exception:  # noqa: BLE001
            dur = 0.0
        cache[key] = dur
        return dur

    def _batch_base(self) -> tuple[str, str]:
        prefix = self._session_prefix or self._files_prefix
        base = getattr(self, "_tmp_dir", "") or self.out_dir
        return prefix, base

    def _batch_info_path(self, seq: int) -> str:
        """这一批分片的「分片信息」文本（文件名 + 大小）。"""
        prefix, base = self._batch_base()
        if not prefix or not base:
            return ""
        return os.path.join(base, f"{prefix}_part{seq:03d}.shards.txt")

    def _batch_dur_path(self, seq: int) -> str:
        """这一批分片的「分片时长」文本（文件名 + 时长）。"""
        prefix, base = self._batch_base()
        if not prefix or not base:
            return ""
        return os.path.join(base, f"{prefix}_part{seq:03d}.durations.txt")

    def _batch_target(self) -> float:
        return float(getattr(self, "_split_time", 0) or self.cfg.split_seconds() or 600)

    def _batch_reset(self) -> None:
        self._batch_rows = []
        self._batch_names = set()

    def _write_batch_files(self, seq: int, done: bool = False) -> None:
        """把这一批还没合并的分片实时写进两份文本：分片信息 / 分片时长。"""
        info_path, dur_path = self._batch_info_path(seq), self._batch_dur_path(seq)
        if not info_path or not dur_path:
            return
        rows = list(getattr(self, "_batch_rows", []) or [])
        total_size = sum(int(r[1] or 0) for r in rows)
        total_secs = sum(float(r[2] or 0.0) for r in rows)
        anchor = self.anchor or self.url
        target = self._batch_target()

        info = [f"# {anchor} 分片信息（每行一个分片：文件名\t大小\tmd5）"]
        info += [f"{r[0]}\t{_fmt_size(r[1])}\t{(r[3] if len(r) > 3 else '') or '—'}"
                 for r in rows]
        dur = [f"# {anchor} 分片时长（每行一个分片：文件名\t时长）"]
        dur += [f"{r[0]}\t{float(r[2] or 0.0):.1f} 秒" for r in rows]
        if done:
            info.append(f"# 本批 {len(rows)} 个分片\t{_fmt_size(total_size)}")
            dur.append(f"# 本批 {len(rows)} 个分片\t{total_secs:.1f} 秒"
                       f"（{total_secs / 3600.0:.2f} 小时）")
        else:
            info.append(f"# 已累计 {len(rows)} 个分片\t{_fmt_size(total_size)}"
                        f"（目标 {target:.0f} 秒）")
            dur.append(f"# 已累计 {len(rows)} 个分片\t{total_secs:.1f} 秒"
                       f"（目标 {target:.0f} 秒）")

        for path, lines in ((info_path, info), (dur_path, dur)):
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines) + "\n")
            except OSError:
                pass

    def _drop_batch_files(self, seq: int) -> None:
        """这一批合并进保存目录之后，把它的两份文本删掉（下一批会新建）。"""
        for path in (self._batch_info_path(seq), self._batch_dur_path(seq)):
            if path:
                with contextlib.suppress(OSError):
                    os.remove(path)

    def _sync_segments(self) -> None:
        """卡片上的「第 N 段」= 已合并进保存目录的段数 + 正在录的这段。

        虎牙是一边攒分片一边录，正在录的这段要到攒够时长才落盘，
        只数已落盘的会一直比实际少 1（录第 3 段时显示第 2 段）。
        """
        if not getattr(self, "_shard_mode", False):
            return
        pending = 1 if getattr(self, "_batch_rows", None) else 0
        self.segments = max(self._part_seq + pending, 1 if self.is_running() else 0)

    async def _flush_ready_shards(self, reason: str = "") -> None:
        if not self._shard_mode:
            return
        try:
            await asyncio.to_thread(self._flush_ready_shards_sync, False, reason)
        except Exception as exc:  # noqa: BLE001
            log("WARN", f"{self.anchor or self.url} 合并分片失败：{type(exc).__name__}: {exc}")

    def _flush_ready_shards_sync(self, force: bool = False,
                                 reason: str = "") -> None:
        """把临时目录里「已经写完」的分片合并成一个成品文件，挪到保存目录。

        force=False：只处理除最后一片（可能还在写）之外的分片，且攒够分段时长才合并；
        force=True：这一场结束了，剩下的全部并成一个文件。
        """
        lock = getattr(self, "_shard_lock", None)
        if lock is not None and not lock.acquire(blocking=bool(force)):
            # 另一个线程正在合并（收尾线程 vs 录制循环），这一轮跳过就行
            return
        # 合并大分片（2 GB 级、几百上千个文件）时磁盘会被占满，ffmpeg 那边可能
        # 几秒钟写不动；这期间先别让「8 秒没有写入数据」的看门狗误判。
        self._flushing = True
        try:
            self._flush_ready_shards_locked(force=force, reason=reason)
        finally:
            self._flushing = False
            # 合并/删分片会改动磁盘上的文件，刚结束时体积可能和一条记录前一样；
            # 把「最近一次增长」重置成现在，避免合并完立刻被判定成断流。
            self._last_growth = time.time()
            self._attempt_bytes = 0
            if lock is not None:
                lock.release()

    def _flush_ready_shards_locked(self, force: bool = False,
                                   reason: str = "") -> None:
        """攒分片 → 实时写清单 → 攒够单段时长就合并成 partNNN 并换一份新清单。

        force=False：最后一片（ffmpeg 正在写）不动，刚切出来不到 1.5 秒的也不动；
        force=True：这一场结束了，剩下的分片全部并成最后一个文件。
        """
        tmp_dir = getattr(self, "_tmp_dir", "")
        prefix = self._session_prefix or self._files_prefix
        if not tmp_dir or not prefix or not self.out_dir:
            return
        rows = getattr(self, "_batch_rows", None)
        names = getattr(self, "_batch_names", None)
        if rows is None or names is None:
            self._batch_reset()
            rows, names = self._batch_rows, self._batch_names

        while True:
            files = self._shard_files(tmp_dir, prefix, min_size=1)
            if not files:
                break
            now = time.time()
            if force:
                settled = files
            else:
                # 最后一片可能还在写；刚切出来不到 1.5 秒的先不动
                settled = [p for p in files[:-1]
                           if now - os.stat(p).st_mtime > 1.5]
            for path in settled:
                name = os.path.basename(path)
                if name in names:
                    continue
                try:
                    size = os.stat(path).st_size
                except OSError:
                    continue
                # md5 只作为清单信息保留：我们录到的是 ffmpeg 重新封装后的分片，
                # 同一段直播内容两次封装的字节并不相同，所以不能靠它去重。
                # 真正的去重在 HLS 中转那一层按「上游分片」做（见 liverec/hlsproxy.py）。
                digest = _md5_of(path)
                if self._seam_pending:
                    matched = re.search(r"_(\d{4})\.(ts|flv|mkv|mp4)$", name)
                    if matched and int(matched.group(1)) >= self._seam_min_index:
                        self._seam_names.add(name)
                        self._seam_pending = False
                rows.append((name, size, self._shard_duration(path), digest))
                names.add(name)
            if rows:
                # 两份文本实时更新（用户要求：文本要跟着分片走）
                self._write_batch_files(self._part_seq, False)

            total = sum(float(r[2] or 0.0) for r in rows)
            if not rows or (not force and total < self._batch_target()):
                break

            group = [os.path.join(tmp_dir, r[0]) for r in rows
                     if os.path.exists(os.path.join(tmp_dir, r[0]))]
            if not group:
                self._batch_reset()
                break
            name = f"{prefix}_part{self._part_seq:03d}"
            staged = os.path.join(tmp_dir, name + ".ts")
            batch_mb = sum(int(r[1] or 0) for r in rows) / (1024 * 1024)
            # 先告诉用户「开始合并」，并且写清**为什么**合并：达到分段时长的正常
            # 切段，还是停止/收尾导致的合并 —— 两者必须能在日志里分开看。
            why = reason or ("录制结束，收尾合并" if force else "达到分段时长")
            merge_tail = "" if force else "，录制继续"
            log("INFO", f"{self.anchor or self.url} {why}，开始合并 {len(group)} 个分片"
                        f"（共 {batch_mb:.1f} MB，约 {total:.1f} 秒）→ {name}.ts{merge_tail}")
            self._merging = True
            self._merge_note_prev = self.note
            self.note = (f"正在合并 {len(group)} 个分片（{batch_mb:.1f} MB / 约 {total:.0f} 秒），"
                         f"录制继续")
            self.push(force=True)
            self._dm_switch_part(self._part_seq + 1)
            merged = False
            try:
                merge_list, trimmed = self._prepare_seam(group, rows)
                try:
                    ok, msg = concat.merge_parts(merge_list, staged)
                finally:
                    for extra in trimmed:
                        with contextlib.suppress(OSError):
                            os.remove(extra)
                if not ok:
                    log("WARN", f"{self.anchor or self.url} 分片合并失败（分片已保留）：{msg}")
                    return
                final = self._publish_part(staged, name)
                if not final:
                    log("WARN", f"{self.anchor or self.url} 分段成品转封装失败，TS 先留在临时目录：{name}.ts")
                    return
                merged = True
            finally:
                # 正常、失败、异常都要复位：否则卡片会一直停在「正在合并」
                if not merged:
                    self._merging = False
                    self.note = self._merge_note_prev
                    self._dm_switch_part(self._part_seq)
                    self.push(force=True)

            # 这一批已经合进保存目录，它的两份文本就没用了（用户要求：合并完成即删除）
            self._drop_batch_files(self._part_seq)
            for path in group:
                with contextlib.suppress(OSError):
                    os.remove(path)

            seq = self._part_seq
            self._part_seq += 1
            self.segments = self._part_seq
            self._merging = False
            self.note = self._merge_note_prev
            self.push(force=True)
            log("INFO", f"{self.anchor or self.url} 合并完成：{os.path.basename(final)}"
                        f"（{len(group)} 个分片 / {total:.1f} 秒 / {batch_mb:.1f} MB）→ {self.out_dir}")
            self._batch_reset()
            if not force:
                break
    def _prepare_seam(self, group: list[str], rows: list[tuple]) -> tuple[list[str], list[str]]:
        """把「接缝分片」开头重复的部分物理裁掉，返回 (用于合并的列表, 待清理的临时文件)。

        为什么不用 concat 的 inpoint：它只能在 TS 包边界上跳，实测裁完仍剩 1~2 秒重复。
        先裁成临时文件再拼，代价是每个接缝多一次「分片大小」的拷贝（几 MB），换来零重复。
        """
        if not self._seam_names or len(group) < 2:
            return list(group), []
        durations = {str(r[0]): float(r[2] or 0.0) for r in rows}
        merge_list = list(group)
        trimmed: list[str] = []
        for index in range(1, len(group)):
            name = os.path.basename(group[index])
            if name not in self._seam_names:
                continue
            if durations.get(name, 0.0) <= 1.0:
                continue
            try:
                skip = concat.seam_skip(group[index - 1], group[index])
            except Exception as exc:  # noqa: BLE001 - 比对失败就当没重叠
                log("WARN", f"{self.anchor or self.url} 接缝比对失败（按不裁处理）：{exc}")
                continue
            if skip <= 0.3:
                continue
            cut = concat.trim_head(group[index], skip)
            if not cut or cut == group[index]:
                log("WARN", f"{self.anchor or self.url} 接缝 {name} 裁剪失败（按不裁处理）")
                continue
            merge_list[index] = cut
            trimmed.append(cut)
            log("INFO", f"{self.anchor or self.url} 接缝 {name} 与上一段重叠约 "
                        f"{skip:.1f} 秒，已裁掉再合并")
        return merge_list, trimmed

    def _publish_part(self, staged: str, name: str) -> str:
        """把临时目录里的 TS 成品按用户选的容器转一次，再挪进保存目录。

        返回最终路径；失败返回空串（TS 留在临时目录，下次收尾再试）。
        """
        target = self.cfg.save_format() or "flv"
        want = {"ts": "ts", "mkv": "mkv", "mp4": "mp4"}.get(target, "flv")
        final = os.path.join(self.out_dir, f"{name}.{want}")
        try:
            if want == "ts":
                os.replace(staged, final)
                return final
            ok, detail = concat.remux(staged, target)
            produced = os.path.splitext(staged)[0] + "." + want
            if not ok or not os.path.isfile(produced):
                log("WARN", f"{self.anchor or self.url} 成品转封装失败：{name}：{detail}")
                if os.path.isfile(produced):
                    with contextlib.suppress(OSError):
                        os.replace(produced, final)
                    return final
                return ""
            os.replace(produced, final)
            return final
        except Exception as exc:  # noqa: BLE001
            log("WARN", f"{self.anchor or self.url} 成品落盘失败：{name}：{exc}")
            return ""


    def _finalize_shards(self, blocking: bool = False,
                         reason: str = "录制结束") -> None:
        """这一场结束：把临时目录里剩下的分片全部并成最后一个成品文件。"""
        prefix = self._session_prefix or self._files_prefix
        out_dir = self.out_dir
        tmp_dir = getattr(self, "_tmp_dir", "")
        if not prefix or not out_dir or not tmp_dir:
            self._shard_mode = False
            return

        def work() -> None:
            try:
                self._flush_ready_shards_sync(force=True, reason=reason)
            except Exception as exc:  # noqa: BLE001
                log("WARN", f"{self.anchor or self.url} 收尾合并失败（分片已保留）："
                            f"{type(exc).__name__}: {exc}")
            try:
                for name in os.listdir(tmp_dir):
                    with contextlib.suppress(OSError):
                        os.remove(os.path.join(tmp_dir, name))
                os.rmdir(tmp_dir)
            except OSError:
                pass
            if self._part_seq:
                log("SUCCESS", f"{self.anchor or self.url} 分段录制结束，共 {self._part_seq} 个文件"
                               f"（每个约 {int(self._split_time or self.cfg.split_seconds())} 秒）→ {out_dir}")
            elif self.size > 0:
                # 有数据但还没攒够一段就又断了：留着临时分片，下段接着攒，不当成「结束」。
                log("INFO", f"{self.anchor or self.url} 这一段没攒够时长，分片留到下一段一起合并")
            # 一个字节都没有的尝试不打日志（之前每次空尝试都会刷一条「共 0 个文件」的噪音）。

        if blocking:
            work()
        else:
            threading.Thread(target=work, daemon=True).start()
        self._session_prefix = ""
        self._shard_mode = False
        self._flushing = False
    def _remember_part(self) -> None:
        """把刚录完的那一段记下来，等这场直播结束统一拼接成一个文件。

        ffmpeg 有时还没建出文件就退出了（5XX / 秒退），此时 current_file 指向的
        文件名并不存在；这种情况按「同前缀的最新真实文件」兜底，别记一条幽灵分段。
        """
        if getattr(self, "_shard_mode", False):
            # 分片模式下写的是临时分片，成品由 _flush_ready_shards 负责产出，
            # 这里再记「待拼接分段」只会记到幽灵文件。
            return
        name = self.current_file
        path = os.path.join(self.out_dir, name) if name else ""
        if not path or not os.path.isfile(path) or os.path.getsize(path) <= 0:
            stem = re.sub(r"_\d+\.(ts|mkv|flv|mp4)$", "", name or "")
            candidates = []
            if stem and os.path.isdir(self.out_dir):
                for entry in os.listdir(self.out_dir):
                    if not entry.startswith(stem):
                        continue
                    full = os.path.join(self.out_dir, entry)
                    try:
                        size = os.path.getsize(full)
                    except OSError:
                        continue
                    if size > 0:
                        candidates.append((os.path.getmtime(full), full, size))
            if not candidates:
                if name:
                    log("WARN", f"{self.anchor or self.url} 这一段没有生成文件（ffmpeg 提前退出），跳过")
                return
            _, path, size = max(candidates)
        else:
            size = os.path.getsize(path)
        if path in self._parts:
            return
        self._parts.append(path)
        try:
            media_dur = concat.probe_duration(path)
        except Exception:  # noqa: BLE001
            media_dur = 0.0
        self._part_meta.append({
            "path": path,
            "start": self._first_byte_at or time.time(),
            "end": time.time(),
            "dur": media_dur,
        })
        # 这条只是内部记账（等这场结束统一拼接），对用户没有信息量，
        # 而且分段一多就刷屏，所以不再写日志。

    async def _finish_session(self, blocking: bool = False,
                             force: bool = False,
                             reason: str = "") -> None:
        """这场直播结束时，把虎牙的分段拼成一个完整文件。

        只有虎牙会「分段续录」，其它平台保持老行为：一个房间一个文件，
        中途换线留下的文件原样留着，不做任何拼接。

        blocking=True 时当场（在 executor 里）拼完再返回——用户点「停止录制」
        就是这条路，停止后马上能在目录里看到合好的完整文件。
        """
        # 只有这一场真的结束才合并。录制中途（虎牙签名到期续段）若合并，
        # 会删掉 ffmpeg 还在引用的分段，下一条续段就只剩
        # 「分段文件不存在，跳过拼接记录」，录制循环卡在收尾而不重开。
        if (not force and not self._stop.is_set() and self._loop_task is not None
                and not self._loop_task.done() and self.status == "recording"):
            log("INFO", f"{self.anchor or self.url} 录制中，分段先留着，等这一场结束再合并")
            return
        if self._shard_mode:
            # 分片模式：每片本来就是成品视频，收尾只做（可选）转封装，不拼接。
            self._finalize_shards(
                blocking=blocking,
                reason=reason or ("停止录制" if self._stop.is_set() else "录制结束"),
            )
            return
        parts = [p for p in self._parts if os.path.isfile(p)]
        metas = [m for m in getattr(self, "_part_meta", [])
                 if m.get("path") in set(parts)]
        self._parts = []
        self._part_meta = []
        inpoints = self._overlaps(parts, metas)
        if self.platform != "huya":
            return
        target_fmt = ""
        try:
            target_fmt = self.cfg.save_format()
        except Exception:  # noqa: BLE001
            target_fmt = ""
        if len(parts) < 2:
            if not parts:
                return
            # 只有一段也要收尾：虎牙中间文件是 FLV，按用户选的格式转一次，
            # 否则设置里选了 ts/mp4 却只拿到一个 .flv。
            if blocking:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, concat.convert_session, parts[0], target_fmt)
                log("INFO", f"{self.anchor or self.url} 单段录制已收尾（按 {target_fmt or '原格式'} 输出）")
            else:
                threading.Thread(
                    target=concat.convert_session,
                    args=(parts[0], target_fmt),
                    daemon=True,
                    name="convert",
                ).start()
            return
        first = os.path.basename(parts[0])
        stem = re.sub(r"(_\d+)+\.(ts|mkv|flv|mp4)$", "", first) or (self.anchor or "session")
        ext = "flv" if self.platform == "huya" else "ts"
        out = os.path.join(self.out_dir, f"{stem}_merged.{ext}")
        if blocking:
            loop = asyncio.get_running_loop()
            ok, message = await loop.run_in_executor(
                None, concat.merge_session, parts, out, False, target_fmt, inpoints)
            log("INFO" if ok else "WARN",
                f"{self.anchor or self.url} 已合并 {len(parts)} 个分段 → "
                f"{os.path.basename(out)}（{message or 'ok'}）")
            if ok:
                await self._split_if_needed(out, target_fmt, loop)
        else:
            threading.Thread(
                target=concat.merge_session,
                args=(parts, out, False, target_fmt, inpoints),
                daemon=True,
                name="concat",
            ).start()

    @staticmethod
    def _overlaps(parts: list[str], metas: list[dict]) -> list[float]:
        """算出每一段开头有多少秒是上一段已经录过的（续段重播）。

        两种判据取较大者：
        1. 墙钟：第 i 段开始写数据的时刻，比第 i-1 段收尾时刻还早 → 时间上重叠。
        2. 媒体时长：这一段的文件时长 比 它的实际录制墙钟时长 长的部分。
           FLV 重连时 CDN 会从「比直播边缘落后几秒」的位置起推（要等它追上边缘），
           这几秒正是上一段已经录过的内容；追上来之后是 1 倍速，所以
           「媒体时长 − 墙钟时长」就是重播掉的那几秒。中途卡过的话该项为 0，不会误伤。
        """
        points: list[float] = []
        for index, part in enumerate(parts):
            skip = 0.0
            if index > 0 and len(metas) == len(parts):
                meta = metas[index]
                prev_end = float(metas[index - 1].get("end") or 0.0)
                cur_start = float(meta.get("start") or 0.0)
                if prev_end and cur_start and cur_start < prev_end:
                    skip = prev_end - cur_start
                media = float(meta.get("dur") or 0.0)
                if media > 0:
                    wall = max(0.0, float(meta.get("end") or 0.0) - cur_start)
                    lag = media - wall if wall > 0 else 0.0
                    if lag > skip:
                        skip = lag
                # 兜底：重叠不可能超过这一段自己的长度
                try:
                    dur = concat.probe_duration(part)
                except Exception:  # noqa: BLE001
                    dur = 0.0
                if dur > 0:
                    skip = min(skip, dur * 0.9)
                else:
                    skip = min(skip, 120.0)
                if skip > 0.3:
                    log("INFO", f"{os.path.basename(part)} 与上一段重叠 "
                                f"{skip:.1f} 秒，拼接时自动跳过")
                else:
                    skip = 0.0
            points.append(round(skip, 3))
        return points

    async def _split_if_needed(self, merged: str, target_fmt: str, loop) -> None:
        """用户开了「分段录制」时，把合并后的整场文件再按分段时间切开。

        虎牙的分段是「签名续段」，每段都短于设置的分段时间，ffmpeg 的
        segment 永远等不到切点；只在收尾合并后切一次，用户才真的拿到
        N 分钟一个文件。
        """
        try:
            enabled = self.cfg.split_enabled()
            seconds = int(self.cfg.split_seconds() or 0)
        except Exception:  # noqa: BLE001
            return
        if not enabled or seconds <= 0 or not os.path.isfile(merged):
            return
        count, detail = await loop.run_in_executor(
            None, concat.split_session, merged, seconds, target_fmt)
        if count <= 1:
            log("INFO", f"{self.anchor or self.url} 整场不足分段时长"
                        f"（{seconds} 秒），保持单文件：{os.path.basename(merged)}")
            return
        log("SUCCESS", f"{self.anchor or self.url} 已按 {seconds} 秒分段切成 {count} 个文件"
                    f"（{detail}）")
        try:
            os.remove(merged)
        except OSError:
            pass

    def _sweep_empty_files(self) -> None:
        """扫一遍本房间的输出目录，删掉 0 字节的空壳文件。

        虎牙「分片续录」每段都会新建一个文件，CDN 偶尔一两段直接拒绝，
        留着 0KB 的 .ts 会让人以为「录了却没数据」，也干扰体积统计。
        """
        out_dir = self.out_dir
        if not out_dir:
            return
        try:
            for name in os.listdir(out_dir):
                path = os.path.join(out_dir, name)
                if os.path.isfile(path) and name.endswith(".ts") and os.path.getsize(path) == 0:
                    os.remove(path)
        except OSError:
            pass

    def _build_cmd(self, stream_url: str, out_pattern: str, fmt: str,
                   split: bool, split_time: int, allow_any_ext: bool = False,
                   seg_start: int = 0,
                   seg_fmt: str = "") -> list[str]:
        cmd = [
            paths.ffmpeg_exe(), "-hide_banner", "-loglevel", "info", "-nostats",
            "-progress", "pipe:2", "-y",
            "-rw_timeout", "15000000", "-user_agent", UA,
        ]
        # 直播 CDN 常见证书链异常（部分节点缺少中间证书 / 代理环境 MITM），
        # 对公开直播流的拉流不做证书校验，避免整场录不到。
        # 注意：-tls_verify 是 tls 协议私有选项，纯 http:// 的地址不能带，
        # 否则 ffmpeg 会报 "Option not found" 直接打不开输入（虎牙线路就是 http）。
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
            # 当成 EOF 反复重连（日志里刷 "Will reconnect at N ... End of file"），
            # 所以 HLS 输入不加这几个参数，重连交给 hls demuxer。
            # 从「倒数第 2 个分片」起播：比最新分片早约 4 秒，续段/重连时
            # 这一段会和上一段结尾重叠，宁可重复几秒也不要在接缝处丢内容
            # （用户要求「上半段结尾和下半段开头重叠一点」）。
            # 起播点保持「倒数第 1 个分片」。多回退确实能把接缝那几秒补回来，
            # 但 ffmpeg 会把分片重新封装，字节和上一段不同，md5 挡不住这种重复，
            # 结果就是「补了缝但也把重复内容录进去」，所以这里不靠回退补缝。
            # 起播点必须是「第一个还没下载过的分片」而不是最新分片：
            # 中转层已经把转发过的分片摘掉了，列表开头就是「还差的那一片」，
            # 从 -1（最新）起播会跳过重连期间漏掉的几片，接缝处就出现缺口。
            cmd += ["-http_persistent", "0", "-live_start_index", "0"]
        else:
            cmd += [
                "-reconnect_delay_max", "60", "-reconnect", "1", "-reconnect_streamed", "1",
                "-reconnect_at_eof", "1",
            ]
        if allow_any_ext:
            # 走本地 HLS 中转时，分片地址会带上原始扩展名，但 ffmpeg 的 hls 白名单
            # 只认内置列表，这里放开，否则会报 "is not in allowed_segment_extensions"。
            cmd += ["-allowed_extensions", "ALL"]
        # 部分平台 CDN 校验 Referer，缺失会直接 I/O error。
        if self.platform == "bilibili":
            cmd += ["-headers",
                    "Referer: https://live.bilibili.com/\r\nOrigin: https://live.bilibili.com\r\n"]
        elif self.platform == "douyin":
            cmd += ["-headers", "Referer: https://live.douyin.com/\r\n"]
        elif self.platform == "huya":
            cmd += ["-headers", "Referer: https://m.huya.com/\r\nOrigin: https://m.huya.com\r\n"]
            # 而不是挂着等超时；skip_frame/drop_changed 只在解码层生效，不影响 -c copy。
        cmd += [
            "-i", stream_url,
            "-bufsize", "8000k", "-max_muxing_queue_size", "1024",
            "-flush_packets", "1",
        ]
        seg = ["-f", "segment", "-segment_time", str(split_time), "-reset_timestamps", "1"]
        if split and seg_start > 0:
            # 续段时接着编号，不能从 000 重来（会覆盖已录好的分片）。
            seg += ["-segment_start_number", str(seg_start)]
        if fmt == "mp3":
            cmd += ["-map", "0:a", "-c:a", "libmp3lame", "-b:a", "192k"]
            cmd += seg + ["-segment_format", "mp3"] if split else ["-f", "mp3"]
        elif fmt == "m4a":
            cmd += ["-map", "0:a", "-c:a", "aac", "-b:a", "192k"]
            cmd += seg + ["-segment_format", "ipod"] if split else ["-f", "ipod"]
        elif fmt == "mkv":
            cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-flags", "global_header"]
            cmd += seg + ["-segment_format", "matroska"] if split else ["-f", "matroska"]
        elif fmt == "mp4":
            cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-movflags", "+frag_keyframe+empty_moov"]
            cmd += seg + ["-segment_format", "mp4"] if split else ["-f", "mp4"]
        elif fmt == "flv":
            cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy"]
            cmd += seg + ["-segment_format", seg_fmt or "flv"] if split else ["-f", "flv"]
        else:  # ts
            cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy"]
            cmd += seg + ["-segment_format", seg_fmt or "mpegts"] if split else ["-f", "mpegts"]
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
            if self._shard_mode:
                # 分片模式的体积以磁盘扫描为准（保存目录里的成品 + 临时目录里还在攒的分片），
                # ffmpeg 报的只是这一段新写的字节，再加上 _base_bytes 会重复累加。
                # 但「有没有在写」要看 ffmpeg 自己：Windows 目录项大小是懒更新的，
                # 光靠磁盘扫描会把「正在写」误判成 8 秒没数据。
                # 注意不能只判「变大」：开分段时 ffmpeg 每切一个分片 total_size 会从头
                # 再报一次（2 MB → 0.1 MB），只判变大就会在切点之后误判成 8 秒没数据。
                if new_size != getattr(self, "_attempt_bytes", 0):
                    self._last_growth = time.time()
                self._attempt_bytes = new_size
                if not self._first_byte_at and new_size > 0:
                    self._first_byte_at = time.time()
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
            # 磁盘统计要 listdir + 逐文件 stat（分片上干时很慢）。它原来跑在事件
            # 循环上，合并 872 个分片时界面整整 6 分钟不动；现在一律丢线程里算。
            self._kick_disk_refresh()
            if not self.bitrate and self.elapsed > 1 and self.size:
                kbps = self.size * 8 / self.elapsed / 1000
                self.bitrate = f"{kbps / 1000:.1f} Mbps" if kbps >= 1000 else f"{kbps:.0f} Kbps"
            self.push()

    def _update_bitrate(self) -> None:
        """按最近几秒的体积增量算码率。

        分片模式下 ffmpeg 每段重启，自报的 bitrate 只是个瞬时值（实测能一直卡在
        350 Kbps），所以统一改用「体积增长 / 时间」估算，卡片显示才和文件对得上。
        """
        if getattr(self, "_merging", False):
            return
        now = time.time()
        size = float(self.size or 0)
        if self._rate_t <= 0 or self._rate_bytes <= 0:
            self._rate_bytes, self._rate_t = size, now
            return
        gap = now - self._rate_t
        # 窗口给到 15 秒：Windows 目录项大小是成块更新的，窗口太短会让码率一格一格跳
        if gap < 15.0:
            return
        delta = size - self._rate_bytes
        if delta <= 0:
            # 体积没有增长（上游卡住/正在合并），如实显示 0，别留着上一段的旧值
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
        """以磁盘实际文件为准修正大小/分区数（比 ffmpeg 自报更可靠）。"""
        if not self.out_dir or not self._files_prefix:
            return
        # 卡片每秒都要刷新体积：这里要保证「便宜」。合并大批次时保存目录/临时目录
        # 正被合并进程猛读写，再逐文件 stat 会把界面拖住，所以最多 0.5 秒算一次。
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
        shard_bytes = 0
        if self._shard_mode and self._tmp_dir:
            # 分片先写临时目录，成品才搬进 out_dir：两边都要算，否则合并的瞬间
            # 「已经在写、但保存目录还没长」会被误判成 8 秒没有数据。
            for path in self._shard_files(self._tmp_dir, self._files_prefix, min_size=0):
                try:
                    shard_bytes += os.stat(path).st_size
                except OSError:
                    continue
        total += shard_bytes
        if total:
            before = self.size
            if self._shard_mode:
                # 分片模式：保存目录里是已经合并好的成品，临时目录里是还在攒的分片，
                # 两边加起来就是这一场的真实体积。不能再加 _base_bytes，否则同一批
                # 字节会被反复累加（实测能涨到实际值的 20 倍）。
                self.size = max(self.size, total)
            else:
                # 磁盘上的大小是懒更新的（Windows 关闭句柄前目录项可能一直是旧值），
                # 只认「涨」，不能把 ffmpeg 自报的 total_size 再压回去，否则会误判成停写。
                total = max(total, self.size - self._base_bytes)
                self.size = self._base_bytes + total
            if self.size > before:
                self._last_growth = time.time()
            if not self._first_byte_at:
                self._first_byte_at = time.time()
            self.size_text = _fmt_size(self.size)
        if not self._shard_mode:
            self.segments = count
        if latest:
            self.current_file = latest

    # ---------- 弹幕 ----------
    async def _start_danmaku(self, video_dir: str) -> None:
        if not self.danmaku_enabled:
            self.danmaku_status = "off"
            return
        if self._dm_session is not None:
            # 虎牙分片续录会反复进出这里，已经连着就别重开，否则计数会一会大一会小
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
                # 虎牙分片模式：段数由视频成品驱动（见 _dm_switch_part），
                # 这样弹幕文件数一定等于视频段数，不会因为断流重连多切一份。
                segment_seconds=0 if getattr(self, "_shard_mode", False)
                else int(getattr(self, "_split_time", 0) or 0),
                external_parts=bool(getattr(self, "_shard_mode", False)),
            )
            self.session_id = self._dm_session.session_id
            await self._dm_session.start()
            self.danmaku_status = "live"
            self.danmaku_note = ""
            log("INFO", f"{self.anchor} 弹幕采集已启动 → {self._dm_session.jsonl_path}")
        except Exception as exc:
            self.danmaku_status = "error"
            self.danmaku_note = f"{type(exc).__name__}: {exc}"
            log("WARN", f"{self.anchor} 弹幕采集启动失败：{self.danmaku_note}")
        self.push(force=True)

    def _dm_switch_part(self, index: int) -> None:
        """视频成品发布后，把后续弹幕写进同编号的文件。"""
        sess = getattr(self, "_dm_session", None)
        if sess is None:
            return
        try:
            sess.switch_part(index)
        except Exception as exc:  # noqa: BLE001
            log("WARN", f"{self.anchor or self.url} 弹幕分段切换失败：{exc}")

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
