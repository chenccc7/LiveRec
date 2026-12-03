"""虎牙直播取流（按官方播放器的签名与租约重写，参考 pure_live_TV 的实现，MIT）。

与旧实现的区别（2026-12-01 重写）：

1. **签名照官方模板算**。antiCode 里的 `fm` 是 base64，解出来是一条带四个占位符的模板
   （`$0` 观众 uid、`$1` 流名、`$2` md5(seqid|ctype|平台号)、`$3` wsTime），按序替换后再
   md5 得到 `wsSecret`。旧实现是自己假设 `fm_u_stream_ss_wsTime` 这个拼法，服务端一改模板
   就会静默签错。
2. **`seqid = uid + 当前毫秒`**。这是官方播放器的约定，好处是能从 `seqid` 反推出签发时刻，
   于是可以提前知道这条地址还能用多久（见下一条）。
3. **主动换签**。虎牙 CDN 大约在签发后 100 秒就不可靠、125 秒左右关闭连接，所以
   `resolve()` 会把 `refresh_at / expire_at` 一起返回，录制端据此**在过期前主动换签**，
   而不是等「8 秒没有写入」才发现地址已经死了。
4. **`fm` 只用于算签名，不发给 CDN**（官方播放器就是这样）。这也是旧实现在
   长时间录制后「续签永远失败、只能回放旧播放列表」的根因。
5. **换线三层放宽**：同 CDN 同格式 → 同格式 → 全部，游标推进后绝不在同一条死线上循环。

对外接口保持与旧实现一致，`liverec/resolver.py`、`liverec/recorder.py`、
`liverec/cookie_check.py`、`liverec/hlsproxy.py` 都按这些名字调用。
"""

from __future__ import annotations

import contextlib
import base64
import hashlib
import json
import random
import re
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .resolver import (
    ResolveError,
    _ANDROID_UA,
    _QUALITY_BITRATE,
    _name_to_quality,
    _proxies,
    _quality_item,
)
from . import huya_lines

# 一次签名的「可靠期」与「绝对失效期」（秒，从签发时刻算）。
# 100 秒是官方播放器主动换签的点，125 秒是 CDN 关连接的上限。
TRANSPORT_REFRESH = 100.0
TRANSPORT_INVALID = 125.0
# wsTime 是服务端给的到期时间戳，留一点余量当「签名到期」。
WS_TIME_TOLERANCE = 300.0

MP_BASE_URL = "https://mp.huya.com/cache.php"
HY_BASE = "https://www.huya.com"

WEB_CTYPE = "huya_webh5"
WEB_PLATFORM_ID = "100"
WAP_PLATFORM_ID = "103"

# 取房间信息走 iPhone 微信 UA：PC/安卓拿到的字段更少，也更容易被风控
UA_IPHONE_WX = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.49(0x18003137) "
    "NetType/WIFI Language/zh_CN WeChat/8.0.49.33 CFNetwork/1474 Darwin/23.0.0"
)

_MP_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_MP_TTL = 2.5
# 每个房间的线路游标：换线时推进，绝不清零（清零等于「换了个寂寞」）
_PREFERRED: dict[str, int] = {}
# 已签发地址的签名材料：地址里的 fm 已经删掉，续签要靠这里存的模板
_SIGN_CACHE: dict[str, dict[str, Any]] = {}
# 最近确认「拉不动」的线路（CDN+格式+档位），解禁前不再优先选它。
# 虎牙的 403 是按线路来的：同一个房间 TX 的 HLS 可能 403，而 HS24 的 HLS 是好的。
_BAD: dict[str, float] = {}
BAD_TTL = 300.0
PROBE_LIMIT = 2
"""一次解析最多试播几条候选。

虎牙的 403 是按线路来的，但探活本身也是请求；只试前两条既能把死线挡在
外面，又不会在一分钟内打到好几个 CDN 域名上（风控更喜欢「少量、稳定」）。
"""


# --------------------------------------------------------------------------- 工具


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _get(url: str, headers: dict[str, str], proxy: str, timeout: float = 15.0) -> str:
    import requests  # noqa: PLC0415

    resp = requests.get(url, headers=headers, proxies=_proxies(proxy), timeout=timeout)
    resp.raise_for_status()
    return resp.text


def _b64(text: str) -> str:
    """antiCode 里的 fm 是「无填充的 base64」，解出来是签名模板。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    return base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace")


def _rotate_uid(uid: int) -> int:
    """u 参数：把 uid 做一次 32 位旋转（官方播放器非 WAP 端就是这么发的）。"""
    return ((uid << 8) | (uid >> 24)) & 0xFFFFFFFF


def _unrotate_uid(value: int) -> int:
    """从 u 反解 uid，用来算签发时刻（seqid - uid）。"""
    return ((value >> 8) | (value << 24)) & 0xFFFFFFFF


def _room_of(url: str) -> str:
    match = re.search(r"huya\.com/([^/?#]+)", url or "")
    return match.group(1) if match else ""


# --------------------------------------------------------------------------- 房间


def room_id(url: str, proxy: str = "") -> str:
    """从链接里取数字房间号；短名（dank1ng）去页面里找 `lProfileRoom`。"""
    room = _room_of(url)
    if not room:
        raise ResolveError("没能从链接里认出虎牙房间号，请贴 https://www.huya.com/<房间号>")
    if room.isdigit():
        return room
    # 短名：lChannelId 是主播 uid（当房间号用会 422），真正的房间号在 lProfileRoom
    for page in (f"https://m.huya.com/{room}", f"{HY_BASE}/{room}"):
        try:
            html = _get(page, {"user-agent": _ANDROID_UA, "referer": HY_BASE}, proxy, 20)
        except Exception:  # noqa: BLE001
            continue
        for pattern in (r'"lProfileRoom"\s*:\s*(\d{2,12})', r'"lSid"\s*:\s*(\d{2,12})',
                        r'"roomId"\s*:\s*"?(\d{2,12})'):
            found = re.search(pattern, html)
            if found and int(found.group(1)) != 0:
                return found.group(1)
    raise ResolveError("虎牙这个主播名解析不到房间号，请改用 https://www.huya.com/<数字房间号>")


def mp_data(room: str, cookie: str, proxy: str, ttl: float | None = None) -> dict[str, Any]:
    """`mp.huya.com` 的房间信息（开播状态、码率表、各 CDN 的 antiCode 都在里面）。"""
    ttl = _MP_TTL if ttl is None else ttl
    key = f"{room}|{len(cookie)}|{proxy}"
    cached = _MP_CACHE.get(key)
    if cached and ttl > 0 and time.time() - cached[0] < ttl:
        return cached[1]

    import requests  # noqa: PLC0415

    headers = {
        "user-agent": UA_IPHONE_WX,
        "referer": f"{HY_BASE}/{room}",
        "accept": "application/json, text/plain, */*",
    }
    if cookie:
        headers["cookie"] = cookie
    try:
        resp = requests.get(MP_BASE_URL, params={
            "do": "profileRoom", "m": "Live", "roomid": room, "showSecret": "1",
        }, headers=headers, proxies=_proxies(proxy), timeout=20)
    except Exception as exc:  # noqa: BLE001
        raise ResolveError(f"虎牙接口请求失败：{type(exc).__name__}: {exc}") from exc

    text = (resp.text or "").strip()
    if not text.startswith("{"):
        raise ResolveError("虎牙接口返回风控页面（该平台已加强反爬，稍后重试或改用代理）")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ResolveError("虎牙接口返回的不是 JSON（可能被风控）") from exc

    if not isinstance(payload, dict) or payload.get("status") != 200:
        message = (payload or {}).get("message") or ""
        if "不存在" in message:
            raise ResolveError(f"虎牙没找到这个房间：{message}")
        raise ResolveError(f"虎牙接口返回异常：status={(payload or {}).get('status')} {message}")
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        raise ResolveError("虎牙接口没给出房间数据")
    _MP_CACHE[key] = (time.time(), data)
    return data


def is_live(data: dict[str, Any]) -> bool:
    live_data = data.get("liveData") or {}
    intro = str(live_data.get("introduction") or "")
    if intro.startswith("【回放】"):  # 回放不是直播
        return False
    return data.get("realLiveStatus") == "ON" and data.get("liveStatus") == "ON"


def profile(data: dict[str, Any]) -> dict[str, str]:
    info = data.get("profileInfo") or {}
    live_data = data.get("liveData") or {}
    return {
        "anchor": str(info.get("nick") or ""),
        "title": str(live_data.get("introduction") or ""),
        "avatar": str(info.get("avatar180") or ""),
        "uid": str(info.get("uid") or ""),
    }


def _presenter_uid(data: dict[str, Any]) -> int:
    try:
        return int(str((data.get("profileInfo") or {}).get("uid") or 0))
    except (TypeError, ValueError):
        return 0


def _viewer_uid(cookie: str, data: dict[str, Any]) -> int:
    """签名里的 uid：Cookie 里的 yyuid/udb_uid > 主播 uid > 随机一个。"""
    if cookie:
        for key in ("yyuid", "udb_uid"):
            found = re.search(rf"(?:^|;\s*){key}=(\d+)", cookie)
            if found:
                return int(found.group(1))
    uid = _presenter_uid(data)
    if uid:
        return uid
    return random.randint(12340000, 12349999)


# --------------------------------------------------------------------------- 画质


def _bitrate_list(data: dict[str, Any]) -> list[dict[str, Any]]:
    live_data = data.get("liveData") or {}
    stream = data.get("stream") or {}

    rows: list[Any] = []
    raw = live_data.get("bitRateInfo")
    if isinstance(raw, str) and raw.strip().startswith("["):
        try:
            rows = json.loads(raw)
        except json.JSONDecodeError:
            rows = []
    if not rows:
        rows = (stream.get("flv") or {}).get("rateArray") or []

    try:
        max_bitrate = int(live_data.get("bitRate") or 0)
    except (TypeError, ValueError):
        max_bitrate = 0

    result: list[dict[str, Any]] = []
    for index, item in enumerate(rows):
        if not isinstance(item, dict):
            continue
        name = str(item.get("sDisplayName") or "").strip()
        try:
            bitrate = int(item.get("iBitRate") or 0)
        except (TypeError, ValueError):
            bitrate = 0
        if index == 0 and max_bitrate:
            # 首档的 iBitRate 经常是 0，真实码率在 liveData.bitRate 里
            bitrate = max_bitrate
        if "HDR" in name.upper():
            continue  # HDR 档拿不到干净的主流
        result.append({"name": name, "bitrate": bitrate, "codec": item.get("iCodecType", 0)})
    return result


def _extra_bitrates(data: dict[str, Any]) -> list[dict[str, Any]]:
    """`sFlvAntiCode` 的 `exsphd` 会额外列出更高档位（4K/杜比），格式 `codec_bitrate,...`。"""
    infos = (data.get("stream") or {}).get("baseSteamInfoList") or []
    if not infos:
        return []
    anti = str((infos[0] or {}).get("sFlvAntiCode") or "")
    raw = dict(parse_qsl(anti)).get("exsphd") or ""
    extra: list[dict[str, Any]] = []
    for part in raw.rstrip(",").split(","):
        if "_" not in part:
            continue
        codec, _, bitrate = part.partition("_")
        try:
            value = int(bitrate)
        except ValueError:
            continue
        if value <= 10000:  # 只要超额档
            continue
        extra.append({"name": codec, "bitrate": value, "codec": 0})
    return extra


def _quality_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    merged: dict[int, dict[str, Any]] = {}
    for row in _bitrate_list(data) + _extra_bitrates(data):
        bitrate = int(row.get("bitrate") or 0)
        if bitrate in merged:
            continue
        merged[bitrate] = row
    ordered = sorted(merged.values(), key=lambda r: int(r.get("bitrate") or 0), reverse=True)
    for index, row in enumerate(ordered):
        if not row.get("name"):
            row["name"] = "原画" if index == 0 else f"{int(row.get('bitrate') or 0) // 1000}M"
    return ordered


def target_bitrate(quality: str) -> int:
    """把用户选的档位名换算成码率（蓝光20M → 20000）。"""
    text = (quality or "").strip()
    match = re.search(r"(\d+(?:\.\d+)?)\s*[Mm]\b", text)
    if match:
        return int(float(match.group(1)) * 1000)
    match = re.search(r"\b(\d{3,5})\b", text)
    if match:
        return int(match.group(1))
    for name, bitrate in (("原画", 0), ("蓝光", 6000), ("超清", 2000), ("高清", 1000),
                          ("标清", 800), ("流畅", 500)):
        if name in text:
            return bitrate
    return _QUALITY_BITRATE.get(text, 0)


def _pick_bitrate(rows: list[dict[str, Any]], wanted: str) -> dict[str, Any] | None:
    if not rows:
        return None
    text = (wanted or "").strip()
    inner = text
    matched = re.match(r"^原画[（(](.+?)[）)]$", text)
    if matched:
        # 可选画质里最高档显示成「原画（蓝光30M）」，真实档位名在括号里
        inner = matched.group(1).strip()
    for row in rows:  # 名字完全一致优先
        if row.get("name") in (text, inner):
            return row
    target = target_bitrate(text)
    canonical = _name_to_quality(text)
    if canonical:
        same = [r for r in rows if _name_to_quality(str(r.get("name"))) == canonical]
        if same:
            return max(same, key=lambda r: int(r.get("bitrate") or 0))
    if target <= 0:
        return max(rows, key=lambda r: int(r.get("bitrate") or 0))
    return min(rows, key=lambda r: (abs(int(r.get("bitrate") or 0) - target), -int(r.get("bitrate") or 0)))


# --------------------------------------------------------------------------- 签名


def _anti_query(anti: str) -> dict[str, str]:
    return dict(parse_qsl((anti or "").rstrip(",")))


def build_anti_query(anti: str, uid: int, stream_name: str,
                     ratio: int | None = None) -> str:
    """按官方播放器的模板算 antiCode（fm 解模板 → 替换 $0..$3 → md5）。

    返回的 query **不含 fm**：签名材料只用于本地计算，官方播放器不会把它发给 CDN。
    """
    query = _anti_query(anti)
    ws_time = query.get("wsTime") or ""
    fm = query.get("fm") or ""
    if not (ws_time and fm):
        raise ResolveError("虎牙线路地址缺少签名参数（wsTime / fm）")
    try:
        ws_seconds = int(ws_time, 16)
    except ValueError as exc:
        raise ResolveError("虎牙线路签名参数 wsTime 不合法") from exc

    template = _b64(fm)
    if "$0" not in template:
        raise ResolveError("虎牙 antiCode 模板格式变了（缺少 $0 占位符）")

    ctype = query.get("ctype") or WEB_CTYPE
    platform_id = query.get("t") or WEB_PLATFORM_ID
    is_wap = str(platform_id) == WAP_PLATFORM_ID

    # 官方播放器：seqid = 观众 uid + 当前毫秒；CDN 大约在签发后 100 秒开始不可靠
    seq_id = int(uid) + int(time.time() * 1000)
    secret_hash = _md5(f"{seq_id}|{ctype}|{platform_id}")
    calc_uid = int(uid) if is_wap else _rotate_uid(int(uid))

    secret = template
    secret = secret.replace("$0", str(calc_uid), 1)
    secret = secret.replace("$1", stream_name, 1)
    secret = secret.replace("$2", secret_hash, 1)
    secret = secret.replace("$3", ws_time, 1)
    ws_secret = _md5(secret)

    ct = (ws_seconds + random.random()) * 1000
    uuid = int(((ct % 1e10) + random.random()) * 1e3 % 0xFFFFFFFF)

    pairs: list[tuple[str, str]] = [
        ("wsSecret", ws_secret),
        ("wsTime", ws_time),
        ("seqid", str(seq_id)),
        ("ctype", ctype),
        ("ver", "1"),
        ("fs", query.get("fs") or "bgct"),
        ("t", str(platform_id)),
    ]
    if is_wap:
        pairs.append(("uid", str(uid)))
    else:
        pairs.append(("u", str(calc_uid)))
    pairs.append(("uuid", str(uuid)))
    if ratio and int(ratio) > 0:
        pairs.append(("ratio", str(int(ratio))))
    # huya 的 h265 是「假 265」，强制 264 兼容性最好
    pairs.append(("codec", "264"))
    return urlencode(pairs)


def _stream_url(info: dict[str, Any], uid: int, fmt: str, ratio: int | None) -> str:
    if fmt == "flv":
        base = str(info.get("sFlvUrl") or "").replace("http://", "https://", 1)
        suffix = str(info.get("sFlvUrlSuffix") or "flv")
        anti = str(info.get("sFlvAntiCode") or "")
    else:
        base = str(info.get("sHlsUrl") or "").replace("http://", "https://", 1)
        suffix = str(info.get("sHlsUrlSuffix") or "m3u8")
        anti = str(info.get("sHlsAntiCode") or "")
    name = str(info.get("sStreamName") or "")
    if not (base and anti and name):
        return ""
    try:
        query = build_anti_query(anti, uid, name, ratio)
    except ResolveError:
        return ""
    return f"{base.rstrip('/')}/{name}.{suffix}?{query}"


def _lease(url: str) -> dict[str, float]:
    """从已签名的地址里读出「签发时刻 / 该换签的时刻 / 绝对失效时刻」。"""
    query = dict(parse_qsl(urlsplit(url).query))
    now = time.time()
    result = {"issued_at": now, "refresh_at": now + TRANSPORT_REFRESH,
              "expire_at": now + TRANSPORT_INVALID}

    issued_at: float | None = None
    try:
        seq_id = int(query.get("seqid") or 0)
        is_wap = str(query.get("t") or "") == WAP_PLATFORM_ID
        raw_uid = int(query.get("uid" if is_wap else "u") or 0)
        viewer = raw_uid if is_wap else _unrotate_uid(raw_uid)
        if seq_id > 0 and viewer > 0:
            millis = seq_id - viewer
            if 1_500_000_000_000 < millis < 4_102_444_800_000:
                issued_at = millis / 1000.0
    except (TypeError, ValueError):
        issued_at = None

    expire_at = now + TRANSPORT_INVALID
    refresh_at = now + TRANSPORT_REFRESH
    try:
        ws_time = int(query.get("wsTime") or "0", 16)
        if ws_time > 0:
            signed_invalid = ws_time + WS_TIME_TOLERANCE
            expire_at = min(expire_at, signed_invalid)
            refresh_at = min(refresh_at, signed_invalid - 30.0)
    except ValueError:
        pass

    if issued_at is not None:
        # 只采信「过去 10 分钟内签发」的 seqid，避免被伪造/异常值带偏
        if now - 600.0 < issued_at <= now + 60.0:
            result["issued_at"] = issued_at
            expire_at = min(expire_at, issued_at + TRANSPORT_INVALID)
            refresh_at = min(refresh_at, issued_at + TRANSPORT_REFRESH)
        else:
            result["issued_at"] = now

    result["expire_at"] = expire_at
    result["refresh_at"] = max(min(refresh_at, expire_at), now)
    return result


def _candidates(data: dict[str, Any], wanted: str, cookie: str = "") -> list[dict[str, Any]]:
    """一条线路一条记录：CDN × {hls, flv} × 码率，按 iWebPriorityRate 排序（HLS 优先）。"""
    infos = (data.get("stream") or {}).get("baseSteamInfoList") or []
    rows = _quality_rows(data)
    picked = _pick_bitrate(rows, wanted)
    uid = _viewer_uid(cookie, data)
    try:
        max_bitrate = int((data.get("liveData") or {}).get("bitRate") or 0)
    except (TypeError, ValueError):
        max_bitrate = 0
    target = int((picked or {}).get("bitrate") or 0)
    # 源画质（就是最高档）不能带 ratio；转码档必须带，否则服务端按源流给
    ratio = target if target and target != max_bitrate else None

    result: list[dict[str, Any]] = []
    for raw in infos:
        if not isinstance(raw, dict):
            continue
        try:
            priority = int(raw.get("iWebPriorityRate") or 0)
        except (TypeError, ValueError):
            priority = 0
        cdn = str(raw.get("sCdnType") or "")
        for fmt in ("hls", "flv"):
            url = _stream_url(raw, uid, fmt, ratio)
            if not url:
                continue
            result.append({
                "url": url,
                "format": fmt,
                "anti": str(raw.get("sHlsAntiCode" if fmt == "hls" else "sFlvAntiCode") or ""),
                "cdn": cdn,
                "priority": priority,
                "stream_name": str(raw.get("sStreamName") or ""),
                "ratio": ratio,
                "quality": str((picked or {}).get("name") or wanted),
                "anchor_uid": _presenter_uid(data),
                "viewer_uid": uid,
            })
    result.sort(key=lambda c: (-int(c.get("priority") or 0), 0 if c.get("format") == "hls" else 1))
    return result


def _tiered(candidates: list[dict[str, Any]], cursor: int) -> list[dict[str, Any]]:
    """换线排序：同格式同 CDN → 同格式 → 其它格式，然后按游标整体轮转。

    注意游标是**对整条有序表**推进的：早先按「同 CDN 那一层」推进，
    而一层里通常只有一条（TX/hls），`cursor % 1` 永远是 0，
    结果「换线」永远换回同一条死线。
    """
    if not candidates:
        return []
    head = candidates[0]
    tier1 = [c for c in candidates if c["format"] == head["format"] and c["cdn"] == head["cdn"]]
    tier2 = [c for c in candidates if c["format"] == head["format"] and c not in tier1]
    tier3 = [c for c in candidates if c["format"] != head["format"]]
    ordered: list[dict[str, Any]] = []
    for pool in (tier1, tier2, tier3):
        for cand in pool:
            if cand not in ordered:
                ordered.append(cand)
    start = cursor % len(ordered) if ordered else 0
    return ordered[start:] + ordered[:start]


def _line_key(room: str, cand: dict[str, Any]) -> str:
    return f"{room}|{cand.get('cdn')}|{cand.get('format')}|{cand.get('ratio') or 0}"



def _by_history(room: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按线路历史战绩排（分数高的在前），同分保持原来的 CDN 优先级顺序。

    档案里只有「这条地址历史上连着录了多久」，它跟 CDN 优先级是两回事：
    优先级高的 CDN 也可能一直在几十秒后收线。稳定录得久的排前面，没试过的
    按 `huya_lines.UNSEEN_SECONDS` 排中间，只录过几秒的沉到最后。
    """
    if len(candidates) <= 1:
        return candidates
    return sorted(candidates, key=lambda c: -huya_lines.score(_line_key(room, c)))

def line_identity(url: str) -> tuple[str, int, str, str, str]:
    """一条线路的「身份」：CDN 域名、端口、媒体路径、凭据家族（ctype / t 通道）。

    重连时不能用候选列表的下标——重新解析出来的列表顺序、条数都可能变，下标一错
    就会被带到另一条 CDN 上。用地址本身的结构来认领，才是稳定的。
    """
    from urllib.parse import parse_qs, urlsplit  # noqa: PLC0415

    parts = urlsplit(url or "")
    query = parse_qs(parts.query)
    return (
        (parts.hostname or "").lower(),
        parts.port or 0,
        parts.path or "",
        (query.get("ctype") or [""])[0],
        (query.get("t") or [""])[0],
    )


def _mark_bad(key: str, seconds: float = BAD_TTL) -> None:
    _BAD[key] = time.time() + seconds


def mark_bad_key(key: str, seconds: float = BAD_TTL) -> None:
    """让录制端把「刚确认拉不动的这条线」拉黑几分钟。

    运行期的证据（只录到 1~2 秒、或一个字节都没拉到）比探活更可信：探活只看
    一眼分片头，而这里是 ffmpeg 真的跑过一遍。
    """
    if key:
        _mark_bad(key, seconds)


def _is_bad(key: str) -> bool:
    until = _BAD.get(key, 0.0)
    return until > time.time()


def _pick_segment(text: str, base: str) -> str:
    """从播放列表里挑一个真正能代表这条线的分片。

    - 主列表（EXT-X-STREAM-INF）先跟一层到子列表；
    - 子列表取最后一个分片（`-live_start_index -1` 起播的就是它）；
    - 带 EXT-X-ENDLIST 说明这条线已经结束，直接判死。
    """
    from urllib.parse import urljoin  # noqa: PLC0415

    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            for nxt in lines[i + 1:]:
                if not nxt.startswith("#"):
                    return urljoin(base, nxt)
    if "#EXT-X-ENDLIST" in text:
        return ""
    segs = [urljoin(base, ln) for ln in lines if not ln.startswith("#")]
    return segs[-1] if segs else ""


def _is_playlist(url: str) -> bool:
    return url.lower().split("?")[0].endswith(".m3u8")


def _read_text(sess: Any, url: str, headers: dict[str, str],
               timeout: float, limit: int = 262144) -> str:
    """读一小段文本（播放列表）。

    必须用 stream=True + 上限：直接 `resp.text` 对**直播流**（FLV）会一直读到
    连接断开为止——虎牙的 FLV 是无限的，于是整个解析卡在这里直到 75 秒超时
    （就是日志里的「解析超时（75 秒没有结果）」）。
    """
    with sess.get(url, headers=headers, timeout=timeout, stream=True) as resp:
        if resp.status_code >= 400:
            return ""
        buf = bytearray()
        for chunk in resp.iter_content(8192):
            buf.extend(chunk)
            if len(buf) >= limit:
                break
        return buf.decode("utf-8", "ignore")


def _alive(url: str, cookie: str = "", proxy: str = "", timeout: float = 6.0) -> bool:
    """探活：列表 200 之外，还要真读到一个分片的头几 KB。

    只请求播放列表是不够的——「列表 200、分片 403」和「列表只给一片就停」的
    线路都会通过状态码检查，然后 ffmpeg 起播 1~2 秒就断（日志里就是
    「这一段只录到 1.8 秒（866 KB），上游列表提前结束」）。
    """
    import requests  # noqa: PLC0415

    headers = {"user-agent": _ANDROID_UA, "referer": HY_BASE}
    if cookie:
        headers["cookie"] = cookie
    sess = requests.Session()
    sess.proxies = _proxies(proxy)
    try:
        if not _is_playlist(url):
            # FLV 直连没法「读列表」：只看它有没有立刻吐数据，绝不读整条流。
            with sess.get(url, headers=headers, timeout=timeout, stream=True) as resp:
                if resp.status_code >= 400:
                    return False
                for chunk in resp.iter_content(4096):
                    return bool(chunk)
            return False
        text = _read_text(sess, url, headers, timeout)
        seg = _pick_segment(text, url)
        if not seg:
            return False
        if _is_playlist(seg):  # 主列表跟到子列表
            text = _read_text(sess, seg, headers, timeout)
            seg = _pick_segment(text, seg)
            if not seg:
                return False
        probe_headers = dict(headers)
        probe_headers["range"] = "bytes=0-65535"
        with sess.get(seg, headers=probe_headers, timeout=timeout, stream=True) as head:
            if head.status_code not in (200, 206):
                return False
            for chunk in head.iter_content(4096):
                return bool(chunk)
        return False
    except Exception:  # noqa: BLE001
        return False
    finally:
        with contextlib.suppress(Exception):
            sess.close()


# --------------------------------------------------------------------------- 对外接口


def resolve(url: str, quality_code: str = "OD", cookie: str = "", proxy: str = "",
            probe: bool = True) -> dict[str, Any]:
    room = room_id(url, proxy)
    data = mp_data(room, cookie, proxy, ttl=0.0)
    info = profile(data)
    live = is_live(data)
    result: dict[str, Any] = {
        "platform": "huya",
        "anchor_name": info["anchor"] or f"虎牙 {room}",
        "title": info["title"],
        "is_live": live,
        "record_url": "",
        "flv_url": "",
        "m3u8_url": "",
        "lines": [],
    }
    if not live:
        return result

    rows = _quality_rows(data)
    picked = _pick_bitrate(rows, quality_code)
    candidates = _candidates(data, quality_code, cookie)
    if not candidates:
        raise ResolveError("虎牙没有返回可用的直播线路（接口可能被风控，稍后再试）")

    cursor = _PREFERRED.get(room, 0)
    ordered = _tiered(candidates, cursor)
    # 先排开「最近确认拉不动」的线路（虎牙 403 是按线路来的，同一房间 TX 挂了 HS 还活着）；
    # 全都在黑名单里就忽略黑名单——总得试一条。
    healthy = [c for c in ordered if not _is_bad(_line_key(room, c))]
    # 再按档案里的「实际能连多久」排一遍（同分保持上面的 CDN 优先级顺序）
    pool = _by_history(room, healthy or ordered)
    chosen = pool[0]
    if probe:
        for candidate in pool[:PROBE_LIMIT]:
            if _alive(candidate["url"], cookie, proxy):
                chosen = candidate
                break
            _mark_bad(_line_key(room, candidate))
        else:
            # 一条都不通：仍然交回第一条（并标黑），由录制端决定继续重试还是收尾
            _mark_bad(_line_key(room, chosen))
    # 游标停在**这次真选中的那条线**上：下回重解析仍走同一条（不来回跳 CDN），
    # 只有这条被标黑/标坏之后才会自动换到下一条。
    _PREFERRED[room] = ordered.index(chosen)

    result_line_key = _line_key(room, chosen)
    _SIGN_CACHE[chosen["url"]] = {
        "room": room,
        "anti": chosen.get("anti") or "",
        "stream_name": chosen["stream_name"],
        "ratio": chosen["ratio"],
        "format": chosen["format"],
        "viewer_uid": chosen.get("viewer_uid") or 0,
        "cookie": cookie,
        "proxy": proxy,
    }

    quality_name = str((picked or {}).get("name") or "")
    canonical = _name_to_quality(quality_name) or "原画"
    max_bits = int(rows[0]["bitrate"]) if rows else 0
    picked_bits = int((picked or {}).get("bitrate") or 0)
    want_canonical = _name_to_quality(str(quality_code)) or ""
    is_top = picked_bits > 0 and picked_bits >= max_bits
    if is_top or (want_canonical and want_canonical == canonical):
        note = ""
    elif want_canonical:
        note = f"这个直播间没有「{quality_code}」这类档位，已按「{quality_name}」录制（实际画质：{canonical}）"
    elif quality_name and quality_name != str(quality_code):
        note = f"没找到「{quality_code}」这一档，已按「{quality_name}」录"
    else:
        note = ""
    is_top_row = bool(rows) and int((picked or {}).get("bitrate") or 0) >= int(rows[0]["bitrate"])
    actual_label = f"原画（{quality_name}）" if is_top_row and "原画" not in quality_name else quality_name

    lease = _lease(chosen["url"])
    result.update({
        "record_url": chosen["url"],
        "flv_url": chosen["url"] if chosen["format"] == "flv" else "",
        "m3u8_url": chosen["url"] if chosen["format"] == "hls" else "",
        "lines": [c["url"] for c in ordered[:4]],
        # 全部候选（含每条线的 CDN/格式/签名家族），录制端断线重连时按
        # 「域名 + 路径 + 凭据家族」找回同一条线，而不是拿旧列表的下标去猜
        "streams": [
            {
                "url": c["url"],
                "cdn": c["cdn"],
                "format": c["format"],
                "ratio": c.get("ratio"),
                "line_key": _line_key(room, c),
                "bad": _is_bad(_line_key(room, c)),
            }
            for c in ordered
        ],
        "quality_actual": actual_label or canonical,
        "quality_note": note,
        "cdn": chosen["cdn"],
        "format": chosen["format"],
        "issued_at": lease["issued_at"],
        "refresh_at": lease["refresh_at"],
        "expire_at": lease["expire_at"],
        # 录制端「这一段拉不动」时用这个 key 把这条线拉黑几分钟
        "line_key": result_line_key,
        # 这条地址的历史战绩（录制端写日志 / 选线依据）
    })
    return result


def qualities(url: str, cookie: str = "", proxy: str = "") -> dict[str, Any]:
    room = room_id(url, proxy)
    data = mp_data(room, cookie, proxy, ttl=0.0)
    info = profile(data)
    rows = _quality_rows(data) if data.get("stream") else []
    items = []
    for index, row in enumerate(rows):
        name = str(row.get("name") or "")
        label = f"原画（{name}）" if index == 0 and "原画" not in name else name
        items.append(_quality_item(label, label, str(int(row.get("bitrate") or 0)),
                                   default=index == 0))
    note = "虎牙按所选档位就近挑 CDN 线路；「蓝光20M / 2K HDR」这类高档位只有主播推了才会出现"
    if not items:
        note = "该房间当前没有返回可选画质（可能未开播）"
    return {
        "ok": bool(items),
        "platform": "huya",
        "anchor": info["anchor"],
        "title": info["title"],
        "isLive": is_live(data),
        "qualities": items,
        "note": note,
        "error": "" if items else note,
    }


def refresh(url: str) -> None:
    """只清房间信息缓存，**保留**线路游标（换线要用这个）。"""
    room = _room_of(url)
    if not room:
        return
    for key in [k for k in list(_MP_CACHE) if k.split("|", 1)[0] in (room, room.lower())]:
        _MP_CACHE.pop(key, None)


def live_state(url: str, cookie: str = "", proxy: str = "") -> bool | None:
    """问一次接口，返回主播此刻是否在播；查不到返回 None。"""
    try:
        room = room_id(url, proxy)
    except ResolveError:
        return None
    try:
        data = mp_data(room, cookie, proxy, 0.0)
    except Exception:  # noqa: BLE001
        return None
    return is_live(data)


