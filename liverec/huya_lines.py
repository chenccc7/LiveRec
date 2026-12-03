"""虎牙线路档案：记下每条解析出来的地址实际能连多久，并据此给线路排名。

虎牙的 CDN 线路差别很大：有的地址能连着录半小时不断，有的十几秒就被服务端
收尾，还有的根本拉不起来（403）。光看「能不能解析出地址」挑不出来，得靠真实
的连接时长。这里把每一次连接的时长、字节数、结束判定落盘，再用平滑平均分排序，
下一次解析时优先挑历史上更耐连的线路。

落盘位置（跟随 `data/` 目录）：

- `data/huya_lines.json`：按线路（`房间|CDN|格式|码率`）聚合的统计
- `data/logs/huya_lines.jsonl`：每一次连接的明细（含完整地址、时长、字节数）

`python -m liverec.huya_lines` 可以直接把聚合结果打成一张表看。

评分口径（`score`）：有采样 = 平均时长 × 0.7 + 最近一次时长 × 0.3，单位秒；
没采样 = 25 秒。选线时按分数从高到低挑，分数相同保持原来的 CDN 优先级顺序。
"""

from __future__ import annotations

import io
import json
import os
import threading
import time
from typing import Any

from . import paths

VERSION = 1

#: 没试过的线路按这个分数参与排序（秒）：先试新的，但一次几秒的坏成绩
#: 立刻就能把它压到后面去。
UNSEEN_SECONDS = 25.0
# 没试过的线路至少给这么多分，保证它会被试一次
UNSEEN_FLOOR = 2.0

#: 最近一次时长在得分里的权重（剩下 0.7 给平均时长）。
LAST_WEIGHT = 0.3

#: 明细文件保留的行数上限（超出后从头部裁掉最老的记录）。
EPISODE_LIMIT = 5000

_LOCK = threading.Lock()
_CACHE: dict[str, Any] | None = None


def _state_path() -> str:
    return os.path.join(paths.data_dir(), "huya_lines.json")


def _episode_path() -> str:
    return os.path.join(paths.log_dir(), "huya_lines.jsonl")


def _blank() -> dict[str, Any]:
    return {"version": VERSION, "lines": {}}


def _load() -> dict[str, Any]:
    """读聚合统计；文件坏了就重来一份，绝不让统计影响录制。"""
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    data = _blank()
    path = _state_path()
    try:
        with io.open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict) and isinstance(raw.get("lines"), dict):
            data = {"version": int(raw.get("version") or VERSION),
                    "lines": raw["lines"]}
    except (OSError, ValueError):
        data = _blank()
    _CACHE = data
    return data


def _save(data: dict[str, Any]) -> None:
    path = _state_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _trim_episodes(keep: int = EPISODE_LIMIT) -> None:
    path = _episode_path()
    try:
        if os.path.getsize(path) <= 8 * 1024 * 1024:
            return
        with io.open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        if len(lines) <= keep:
            return
        with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.writelines(lines[-keep:])
    except OSError:
        pass


def note(line_key: str, seconds: float, url: str = "", cdn: str = "", fmt: str = "",
         room: str = "", quality: str = "", size: int = 0,
         code: int | None = None, verdict: str = "eof") -> dict[str, Any]:
    """记一次连接。`verdict` 是录制端的判定（eof/fast/fail/empty/stop）。

    只有 eof/fast/fail/empty 计入聚合；`stop`（用户主动停）只进明细——
    用户想停多久就停多久，这不代表线路好坏。
    """
    seconds = max(0.0, float(seconds or 0.0))
    counted = verdict != "stop"
    now = time.time()
    record = {
        "ts": int(now),
        "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "line_key": line_key,
        "room": room,
        "cdn": cdn,
        "format": fmt,
        "quality": quality,
        "seconds": round(seconds, 1),
        "size": int(size or 0),
        "code": code,
        "verdict": verdict,
        "url": url,
    }
    with _LOCK:
        if counted:
            data = _load()
            bucket = data["lines"].setdefault(line_key, {
                "room": room, "cdn": cdn, "format": fmt,
                "count": 0, "total": 0.0, "best": 0.0, "last": 0.0, "last_at": 0,
            })
            bucket["count"] = int(bucket.get("count") or 0) + 1
            bucket["total"] = round(float(bucket.get("total") or 0.0) + seconds, 1)
            bucket["best"] = round(max(float(bucket.get("best") or 0.0), seconds), 1)
            bucket["last"] = round(seconds, 1)
            bucket["last_at"] = int(now)
            bucket["cdn"] = cdn or bucket.get("cdn") or ""
            bucket["format"] = fmt or bucket.get("format") or ""
            bucket["room"] = room or bucket.get("room") or ""
            _save(data)
        _append_episode(record)
    return record


def _append_episode(record: dict[str, Any]) -> None:
    path = _episode_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with io.open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        _trim_episodes()
    except OSError:
        pass


def stats(line_key: str) -> dict[str, Any]:
    bucket = _load()["lines"].get(line_key)
    return dict(bucket) if isinstance(bucket, dict) else {}


def average(line_key: str) -> float:
    """这条线路的平均可连时长（秒）；没采样过返回 0。"""
    bucket = stats(line_key)
    count = int(bucket.get("count") or 0)
    if count <= 0:
        return 0.0
    return float(bucket.get("total") or 0.0) / count


def score(line_key: str) -> float:
    """挑线用的分数（秒），越大越耐连。

    有采样时是「平均时长」和「最近一次时长」的加权（最近占 30%）：稳定录几分钟
    的线路会明显高过只录十几秒的线路，偶尔抽风一次也不至于被永久判死。
    没试过的线路给「现有线路的平均水位」（至少 `UNSEEN_FLOOR` 秒）——先试新的，
    但一份几秒的坏成绩立刻就能把它压下去；一条都没试过时退回 `UNSEEN_SECONDS`。
    """
    bucket = stats(line_key)
    count = int(bucket.get("count") or 0)
    if count > 0:
        avg = float(bucket.get("total") or 0.0) / count
        last = float(bucket.get("last") or 0.0)
        return avg * (1.0 - LAST_WEIGHT) + last * LAST_WEIGHT
    # 没试过的线路按「目前所有线路的平均水位」起评，至少 UNSEEN_FLOOR 秒：
    # 它会被排进去试一次，但不会无条件压过已经证明耐连的线路。
    # （虎牙 FLV 一条连接本来就短，固定 25 秒的旧先验会让新地址永远排第一，档案就白做了。）
    known: list[float] = []
    for item in (_load().get("lines") or {}).values():
        if not isinstance(item, dict):
            continue
        hits = int(item.get("count") or 0)
        if hits > 0:
            known.append(float(item.get("total") or 0.0) / hits)
    if not known:
        return UNSEEN_SECONDS
    return max(UNSEEN_FLOOR, sum(known) / len(known))


def hint(line_key: str) -> str:
    """给日志用的一句话：这条地址历史上能连多久。"""
    bucket = stats(line_key)
    count = int(bucket.get("count") or 0)
    if count <= 0:
        return "这条地址还没有历史记录"
    return (f"这条地址历史平均能连 {average(line_key):.0f} 秒"
            f"（采样 {count} 次，最长 {float(bucket.get('best') or 0.0):.0f} 秒）")


def summary() -> list[dict[str, Any]]:
    """按分数从高到低列线路，供命令行/排查用。"""
    data = _load()
    rows: list[dict[str, Any]] = []
    for key, bucket in (data.get("lines") or {}).items():
        if not isinstance(bucket, dict):
            continue
        count = int(bucket.get("count") or 0)
        if count <= 0:
            continue
        rows.append({
            "line_key": key,
            "cdn": str(bucket.get("cdn") or ""),
            "format": str(bucket.get("format") or "?"),
            "count": count,
            "avg": round(average(key), 1),
            "best": float(bucket.get("best") or 0.0),
            "last": float(bucket.get("last") or 0.0),
            "score": round(score(key), 1),
        })
    rows.sort(key=lambda r: -r["score"])
    return rows


def reset() -> None:
    """清空统计（排查用）。"""
    global _CACHE
    with _LOCK:
        _CACHE = None
        try:
            os.remove(_state_path())
        except OSError:
            pass


def main() -> int:
    rows = summary()
    if not rows:
        print("还没有虎牙线路的录制记录（data/huya_lines.json 是空的）")
        return 0
    print(f"{'线路':<30}{'次数':>5}{'平均秒':>10}{'最长秒':>9}{'最近秒':>8}{'分数':>8}")
    print("-" * 70)
    for row in rows:
        print(f"{row['line_key']:<30}{row['count']:>5}{row['avg']:>10.0f}"
              f"{row['best']:>9.0f}{row['last']:>8.0f}{row['score']:>8.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
