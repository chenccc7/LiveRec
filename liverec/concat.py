"""分段录像的拼接与转封装。

虎牙这类平台每几十秒就要换一次签名地址，录出来的是一场直播里的多个分段
（每段各自从 0 开始计时）。直接 `-f concat -c copy` 拼 FLV 会因为各段时间轴
互不相干而只拼出第一段的长度，所以这里先逐段归一化成 TS（重置时间轴），
再用 concat 拼接，最后按用户选的容器转封装。
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import tempfile

from . import paths
from .logbook import log

_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")

_FORMAT_EXT = {
    "ts": "ts",
    "mkv": "mkv",
    "flv": "flv",
    "mp4": "mp4",
    "mp3音频": "mp3",
    "m4a音频": "m4a",
}

_TARGET_TEMPLATE = {
    "ts": ["-f", "mpegts"],
    "mkv": ["-f", "matroska"],
    "flv": ["-f", "flv"],
    "mp4": ["-movflags", "+faststart", "-f", "mp4"],
    "mp3": ["-vn", "-c:a", "libmp3lame", "-b:a", "192k", "-f", "mp3"],
    "m4a": ["-vn", "-c:a", "aac", "-b:a", "192k", "-f", "ipod"],
}


def _ffmpeg() -> str:
    return paths.ffmpeg_exe() or "ffmpeg"


def _run(cmd: list[str], timeout: float = 3600.0) -> tuple[int, str]:
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001
        return -1, f"{type(exc).__name__}: {exc}"
    return res.returncode, (res.stderr or "").strip()



def _run_out(cmd: list[str], timeout: float = 120.0) -> tuple[int, str]:
    """跑一个命令并拿回 stdout（framemd5 这类输出走 stdout 的要用它）。"""
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001
        return -1, f"{type(exc).__name__}: {exc}"
    return res.returncode, (res.stdout or "")


def keyframe_frames(path: str, start: float | None = None,
                    duration: float | None = None) -> list[tuple[float, str]]:
    """取关键帧的 (窗口内秒数, 解码指纹)，用来精确算两段画面重叠了多少秒。

    只解关键帧（GOP 通常 2 秒，20 秒窗口只有 7~10 张），一张 1080p 关键帧
    解码在十几毫秒量级，所以整次比对是亚秒级。
    """
    if not os.path.isfile(path):
        return []
    cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error"]
    if start is not None and start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    if duration is not None and duration > 0:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-skip_frame", "nokey", "-i", path, "-map", "0:v:0", "-f", "framemd5", "-"]
    code, out = _run_out(cmd, timeout=120.0)
    if code != 0 or not out:
        return []
    scale = 1.0
    frames: list[tuple[float, str]] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#tb"):
            # "#tb 0: 1/1000" → 时间基，pts * 1/1000 秒
            with contextlib.suppress(Exception):
                frac = line.split(":", 1)[1].strip()
                num, den = frac.split("/")
                scale = float(num) / float(den)
            continue
        if line.startswith("#"):
            continue
        fields = [f.strip() for f in line.split(",")]
        if len(fields) < 6:
            continue
        with contextlib.suppress(Exception):
            pts = int(fields[2]) * scale
            frames.append((pts, fields[-1]))
    return frames


def keyframe_hashes(path: str, start: float | None = None,
                    duration: float | None = None) -> list[str]:
    """取一段视频里「关键帧」的解码指纹，用来判断两段画面是否重叠。

    只解关键帧（GOP 通常 2 秒，20 秒窗口只有 7~10 张），一张 1080p 关键帧
    解码在十几毫秒量级，所以整次比对是亚秒级——比全帧解码快两个数量级。
    """
    return [h for _, h in keyframe_frames(path, start=start, duration=duration)]


def seam_skip(prev: str, cur: str, window: float = 20.0) -> float:
    """新连接的开头有多少秒与上一段结尾重复（落在帧上才算数）。

    返回 0 表示没检测到重叠（不做裁剪）；返回值已夹在「本段时长的 90%」以内。
    """
    prev_dur = probe_duration(prev)
    cur_dur = probe_duration(cur)
    if prev_dur <= 1.0 or cur_dur <= 1.0:
        return 0.0
    span = min(window, cur_dur)
    window_start = max(0.0, prev_dur - window)
    tail = keyframe_frames(prev, start=window_start, duration=window)
    head = keyframe_frames(cur, start=0.0, duration=span)
    if len(tail) < 2 or len(head) < 2:
        return 0.0
    tail_hashes = [h for _, h in tail]
    head_hashes = [h for _, h in head]
    matched = 0
    for size in range(1, min(len(tail_hashes), len(head_hashes)) + 1):
        if head_hashes[:size] == tail_hashes[-size:]:
            matched = size
    if matched < 2:
        return 0.0
    # 第一张对上的帧在上一段里的绝对时刻：从这一刻到上一段结尾，都是这次会重播的内容
    first = tail[len(tail) - matched]
    overlap = prev_dur - (window_start + float(first[0]))
    if overlap < 0.5:
        return 0.0
    return min(overlap, cur_dur * 0.9)


def trim_head(path: str, seconds: float) -> str | None:
    """把文件开头 seconds 秒裁掉，返回临时文件名（失败返回 None）。

    用 -ss + -c copy 在关键帧上切，最多多丢一个 GOP（约 1 秒），但不会留下重复帧；
    实测比 concat 的 inpoint 准（inpoint 只能在包边界上跳，会剩 1~2 秒）。
    """
    if not os.path.isfile(path) or seconds <= 0.05:
        return path
    base, ext = os.path.splitext(path)
    out = f"{base}_seam{ext}"
    code, err = _run([
        _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{seconds:.3f}", "-i", path, "-c", "copy", "-f", "mpegts", out,
    ], timeout=600)
    if code == 0 and os.path.isfile(out) and os.path.getsize(out) > 0:
        return out
    with contextlib.suppress(OSError):
        os.remove(out)
    if err:
        log("WARN", f"接缝裁剪失败：{err.splitlines()[-1] if err.splitlines() else err}")
    return None

def probe_duration(path: str) -> float:
    """用 ffmpeg -i 的输出抓时长（秒），拿不到返回 0。"""
    if not os.path.isfile(path):
        return 0.0
    code, err = _run([_ffmpeg(), "-hide_banner", "-i", path], timeout=120)
    if code < 0:
        return 0.0
    match = _DUR_RE.search(err)
    if not match:
        return 0.0
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _normalize(part: str, out: str, container: str = "mpegts",
               skip: float = 0.0) -> tuple[bool, str]:
    """把一段录好的文件重新封装成时间轴从 0 开始的容器（默认 TS）。

    分段可能是被 CDN 掐断的残缺文件，所以先常规转一次，失败再放宽错误容忍
    重试一次（`-err_detect ignore_err` 能救回大部分「末尾不完整」的 FLV）。
    """
    attempts = [
        ["-fflags", "+genpts", "-i", part],
        ["-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt", "-i", part],
    ]
    last = ""
    for extra in attempts:
        code, err = _run([
            _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
            *extra, "-c", "copy", "-avoid_negative_ts", "make_zero", "-f", container, out,
        ])
        ok = code == 0 and os.path.isfile(out) and os.path.getsize(out) > 0
        if ok and probe_duration(out) > 0.2:
            return True, ""
        last = " | ".join(err.splitlines()[-3:]) or f"产出为空（rc={code}）"
        with contextlib.suppress(OSError):
            os.remove(out)
    return False, last


def _write_list(items: list[str], list_path: str,
                inpoints: list[float] | None = None) -> None:
    """写 concat 列表；inpoints[i] > 0 时跳过该段开头的 inpoint 秒。

    续段时新的一条流通常从「上一个分片」开始播，开头会和上一段录到的内容重叠，
    用 inpoint 精确跳过这段重复，拼出来才是接着往下走而不是重播几秒。
    """
    with open(list_path, "w", encoding="utf-8", newline="\n") as handle:
        for index, item in enumerate(items):
            # 必须写绝对路径：concat 分离器解析相对路径时是以「列表文件所在目录」为基准，
            # 而列表本身在临时目录里，相对路径会变成 <临时目录>/<相对路径> 打不开。
            full = os.path.abspath(item)
            handle.write("file '" + full.replace("'", "'\\''") + "'\n")
            skip = 0.0
            if inpoints and index < len(inpoints):
                skip = float(inpoints[index] or 0.0)
            if skip > 0.01:
                handle.write(f"inpoint {skip:.3f}\n")


def _concat(items: list[str], out: str, container: str,
            inpoints: list[float] | None = None) -> tuple[bool, str]:
    """直接用 concat 分离器把若干文件拼到 out（流拷贝，不重编码）。"""
    tmp_root = os.path.dirname(os.path.abspath(items[0])) if items else tempfile.gettempdir()
    os.makedirs(tmp_root, exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="c-", dir=tmp_root)
    try:
        list_path = os.path.join(tmp_dir, "list.txt")
        _write_list(items, list_path, inpoints)
        attempts = [
            ["-f", "concat", "-safe", "0", "-i", list_path, "-c", "copy"],
            ["-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt",
             "-f", "concat", "-safe", "0", "-i", list_path, "-c", "copy"],
        ]
        last = ""
        for extra in attempts:
            code, err = _run([
                _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                *extra, "-f", container, out,
            ], timeout=3600)
            ok = code == 0 and os.path.isfile(out) and os.path.getsize(out) > 0
            if ok and probe_duration(out) > 0.5:
                return True, f"{probe_duration(out):.1f} 秒"
            last = " | ".join(err.splitlines()[-3:]) or f"产出为空（rc={code}）"
            with contextlib.suppress(OSError):
                os.remove(out)
        return False, last
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def merge_parts(parts: list[str], out: str,
                inpoints: list[float] | None = None) -> tuple[bool, str]:
    """把一场直播的多个分段拼成一个文件，返回 (是否成功, 说明)。

    虎牙的分段都是同一个源（FLV）切出来的，先试「直接 concat 原始分段」——
    这条路对「末尾被掐断」的残缺分段最宽容，能救回的信息最多；
    不行再退回「逐段重封装成 TS 再拼」的老路。
    """
    raw = list(parts)
    parts = [p for p in parts if os.path.isfile(p) and os.path.getsize(p) > 0]
    if raw and parts and len(parts) == len(raw) and inpoints:
        pass  # 顺序一致，inpoints 可以直接用
    elif parts != raw:
        inpoints = [inpoints[raw.index(p)] if inpoints and p in raw else 0.0
                    for p in parts]
    if not parts:
        return False, "没有可用分段"
    if len(parts) == 1:
        ok, detail = _normalize(parts[0], out)
        if not ok:
            return False, f"单段重封装失败：{detail}"
        return True, f"{probe_duration(out):.1f} 秒"

    expected = sum(probe_duration(p) for p in parts)
    flv_parts = [p for p in parts if p.lower().endswith(".flv")]
    if len(flv_parts) == len(parts):
        ok, detail = _concat(parts, out, "flv", inpoints)
        got = probe_duration(out) if ok else 0.0
        # 拼出来的时长至少要覆盖分段合计的六成，否则当作这条路没走通
        if ok and (not expected or got >= expected * 0.6):
            note = f"{got:.1f} 秒"
            if expected and got < expected * 0.9:
                note += f"（分段合计 {expected:.1f} 秒，残缺部分已跳过）"
            return True, note
        log("WARN", f"直接拼接失败（{detail}），改走逐段重封装")

    # 虎牙的临时分片都是 TS（同一个 ffmpeg 切出来的，编码参数完全一致），
    # TS 之间同样可以按字节直接拼——不需要逐段重封装。这一步把「872 个分片
    # 合并」从 6 分钟压到几秒，也是合并期间界面卡住的根因。
    ts_parts = [p for p in parts if p.lower().endswith(".ts")]
    if len(ts_parts) == len(parts):
        ok, detail = _concat(parts, out, "mpegts", inpoints)
        got = probe_duration(out) if ok else 0.0
        if ok and (not expected or got >= expected * 0.6):
            note = f"{got:.1f} 秒"
            if expected and got < expected * 0.9:
                note += f"（分段合计 {expected:.1f} 秒，残缺部分已跳过）"
            return True, note
        log("WARN", f"TS 直接拼接失败（{detail}），改走逐段重封装")

    tmp_root = os.path.dirname(os.path.abspath(parts[0]))
    os.makedirs(tmp_root, exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="m-", dir=tmp_root)
    try:
        normalized: list[str] = []
        skipped: list[str] = []
        total = 0.0
        for index, part in enumerate(parts):
            # 优先 TS；TS 转不出来的残缺 FLV 再试一次 FLV 输出（同容器成功率高得多）
            skip = float(inpoints[index]) if inpoints and index < len(inpoints) else 0.0
            ok, detail = _normalize(part, os.path.join(tmp_dir, f"p{index:03d}.ts"),
                                    skip=skip)
            target = os.path.join(tmp_dir, f"p{index:03d}.ts")
            if not ok and part.lower().endswith(".flv"):
                target = os.path.join(tmp_dir, f"p{index:03d}_f.flv")
                ok, detail = _normalize(part, target, container="flv")
            if not ok:
                log("WARN", f"分段 {os.path.basename(part)} 无法重封装，已跳过：{detail}")
                skipped.append(os.path.basename(part))
                continue
            total += probe_duration(target)
            normalized.append(target)
        if not normalized:
            return False, "所有分段都无法重封装"

        # 归一化后容器可能混着 ts/flv，统一用 concat 分离器 + 各自容器重封装到 ts 不行，
        # 所以只把 ts 的拿去拼；一个 ts 都没有时退回直接拼原始分段。
        ts_parts = [p for p in normalized if p.endswith(".ts")]
        payload = ts_parts or [p for p in parts if p not in skipped]
        ok, detail = _concat(payload, out, "mpegts")
        if not ok:
            return False, "拼接失败：" + detail
        got = probe_duration(out)
        note = f"{got:.1f} 秒"
        if skipped:
            note += f"（跳过 {len(skipped)} 个残缺分段）"
        elif total and got < total * 0.8:
            note += f"（分段合计 {total:.1f} 秒，部分分段可能已损坏）"
        return True, note
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def remux(src: str, fmt: str) -> tuple[bool, str]:
    """把录好的文件转成用户选的容器（流拷贝，不重新编码）。

    分段末尾可能是被 CDN 掐断的半个包，直接 `-c copy` 会报
    `Error muxing a packet / Invalid data`。这里先常规转一次，失败再放宽错误容忍
    重试；只要转出来的文件有可播放时长，就当成成功（末尾残缺极少数帧无妨）。
    """
    ext = _FORMAT_EXT.get(fmt, "")
    if not ext or src.lower().endswith("." + ext):
        return True, "无需转换"
    out = os.path.splitext(src)[0] + "." + ext
    extra = _TARGET_TEMPLATE.get(ext, [])
    attempts = [
        ["-i", src],
        ["-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt", "-i", src],
    ]
    last = ""
    for input_args in attempts:
        with contextlib.suppress(OSError):
            os.remove(out)
        code, err = _run([
            _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
            *input_args, "-c", "copy", *extra, out,
        ])
        duration = probe_duration(out)
        if os.path.isfile(out) and duration > 1.0:
            with contextlib.suppress(OSError):
                os.remove(src)
            note = os.path.basename(out)
            if code != 0:
                note += f"（末尾 {duration:.0f} 秒后数据不完整，已保留可播部分）"
            return True, note
        last = " | ".join((err or "").splitlines()[-3:]) or f"产出不可播放（rc={code}）"
        with contextlib.suppress(OSError):
            os.remove(out)
    return False, "转封装失败：" + last


_SEG_FORMAT = {
    "ts": "mpegts",
    "mkv": "matroska",
    "flv": "flv",
    "mp4": "mp4",
}


def split_session(src: str, seconds: int, target_fmt: str = "") -> tuple[int, str]:
    """把整场文件按「分段时间」切成多段（-c copy，不重编码）。

    虎牙是按签名续段的，每一段都比用户设置的分段时间短，ffmpeg 的
    `-f segment` 永远等不到切点，所以「分段录制」在虎牙上等于没生效。
    整场拼接完成后再按分段时间切一次，用户拿到的才是真正的 N 分钟一个文件。
    """
    if seconds <= 0 or not os.path.isfile(src):
        return 0, "无需分段"
    out_dir = os.path.dirname(os.path.abspath(src))
    stem, ext = os.path.splitext(os.path.basename(src))
    if stem.endswith("_merged"):
        # 切分对象是「拼接后的整场文件」，成品名不要带上 _merged，否则
        # 出来的是 …_merged_part000.flv，和场次名对不上。
        stem = stem[: -len("_merged")]
    if target_fmt:
        ext = "." + target_fmt
    pattern = os.path.join(out_dir, f"{stem}_part%03d{ext}")
    cmd = [
        _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
        "-i", src,
        "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
        "-f", "segment", "-segment_time", str(int(seconds)),
        "-reset_timestamps", "1",
        "-segment_format", _SEG_FORMAT.get((target_fmt or ext.lstrip(".")).lower(), "flv"),
        pattern,
    ]
    rc, err = _run(cmd)
    made = sorted(
        n for n in os.listdir(out_dir)
        if n.startswith(f"{stem}_part") and n.endswith(ext)
    )
    if len(made) <= 1:
        # 整场还不够一个分段时间（或关键帧太稀），切出来只有一个文件 ——
        # 这个文件就是原文件的副本，留着只会让人以为「分段了」，删掉。
        for name in made:
            try:
                os.remove(os.path.join(out_dir, name))
            except OSError:
                pass
        if rc != 0:
            return 0, (err.splitlines()[-1] if err else "切分失败")
        return 0, "整场不足一个分段时间"
    return len(made), "、".join(made[:2]) + ("…" if len(made) > 2 else "")


def convert_session(path: str, target_fmt: str = "") -> None:
    """只有一段时的收尾：直接按用户选的容器转封装（虎牙中间文件固定是 FLV）。"""
    label = os.path.basename(path)
    if not target_fmt:
        return
    ok, detail = remux(path, target_fmt)
    if not ok:
        log("WARN", f"{label} 转成「{target_fmt}」失败，保留原始文件：{detail}")
    elif detail != "无需转换":
        log("SUCCESS", f"{label} 已转成 {detail}")


def repair_file(path: str, container: str = "flv") -> float:
    """修一个「被掐断」的分片：重封装一遍，让它带上正确的时长。

    停止录制时正写着的那一片没有结尾、ffmpeg 报 `Duration: N/A`，
    播放器能看到内容但要拖进度条就不行；重封装一次就能补上时长。
    返回修好后的时长（拿不到返回 0）。
    """
    if not os.path.isfile(path):
        return 0.0
    tmp = path + ".fix"
    fmt = _SEG_FORMAT.get(container, "flv")
    code, _ = _run([
        _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
        "-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt",
        "-i", path, "-c", "copy", "-f", fmt, tmp,
    ], timeout=600)
    duration = probe_duration(tmp) if os.path.isfile(tmp) else 0.0
    if duration > 0:
        with contextlib.suppress(OSError):
            os.replace(tmp, path)
        return duration
    with contextlib.suppress(OSError):
        os.remove(tmp)
    return 0.0


def merge_session(parts: list[str], out: str, keep_parts: bool = False,
                  target_fmt: str = "",
                  inpoints: list[float] | None = None) -> tuple[bool, str]:
    """拼接 + 记日志 + 视情况清理分段，可选再转成目标容器。

    返回 (是否成功, 说明)；既能给后台线程用（忽略返回值），
    也能在「停止录制」时被同步 await（要拿到结果做日志）。
    """
    label = os.path.basename(out)
    if len(parts) < 2:
        return True, "只有一个分段，无需拼接"
    log("INFO", f"{label} 开始拼接 {len(parts)} 个分段…")
    ok, detail = merge_parts(parts, out, inpoints)
    if not ok:
        log("WARN", f"{label} 拼接失败（分段已保留）：{detail}")
        return False, detail
    log("SUCCESS", f"{label} 拼接完成，时长 {detail}")
    if target_fmt:
        ok2, detail2 = remux(out, target_fmt)
        if not ok2:
            log("WARN", f"{label} 转成「{target_fmt}」失败，保留拼接文件：{detail2}")
            return True, f"已拼接（{detail}），转封装失败：{detail2}"
        if detail2 != "无需转换":
            log("SUCCESS", f"{label} 已转成 {detail2}")
    if not keep_parts:
        for part in parts:
            try:
                if os.path.abspath(part) != os.path.abspath(out):
                    os.remove(part)
            except OSError:
                pass
    return True, detail


async def _amain() -> None:  # pragma: no cover - 手工调试用
    await asyncio.sleep(0)


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(_amain())
