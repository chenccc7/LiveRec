# LiveRec 录制链路：取流 → 录制 → 续段 → 合并

> 适用于 **v0.3.0**。虎牙已经从「一堆失败计数器 + 自动重启」改成 **两层模型**（见第 4 节），
> 其它三个平台没有改动。本文按函数名定位，不写行号（行号每版都会变）。

---

## 1. 一句话模型

**取流**拿到一组候选线路 → **录制**用 ffmpeg 拉其中一条 → 一段结束（签到期 / 8 秒不动 / 零字节）
→ **虎牙**：线路层决定「换哪条线」，场层决定「主播还在不在播」 → **合并**把临时分片按分段时长
并成成品进保存目录。

---

## 2. 状态机

```
idle ──开始/定时──▶ starting ──解析成功且在播──▶ recording
  ▲                   │                              │
  │                   └─ 解析失败 / 未开播 ─▶ waiting ◀┘ 下播（场层判定）
  └────── 停止 ─────────────────────────────▶ stopped / error
```

- `recording` 内部有「段」的概念（每次签名到期就是新的一段），但状态**始终是 recording**。
- 虎牙不再使用 `starting` 兜「自动重启」，也不再因为线路问题离开 `recording`。

---

## 3. 取流（`resolver.resolve` → `_blocking_resolve`）

| 平台 | 实现 | 说明 |
|---|---|---|
| 抖音 | `_resolve_douyin` | `_douyin_enter` + `_douyin_stream`，回报真实档位 `quality_actual` |
| 虎牙 | `huya.resolve` | 传平台原名（如 `原画（蓝光30M）`）；HLS 优先、FLV 兜底 |
| 斗鱼 | `_resolve_douyu` | 归一后换算 `rate` 再取流 |
| B站 | `_resolve_bilibili` | `_bili_pick` 选真实可得档位 |

统一返回：`is_live / anchor_name / title / record_url / flv_url / m3u8_url / lines / quality_note / quality_actual`
（虎牙额外：`issued_at / refresh_at / expire_at / format / cdn`）。

**虎牙内部**（`huya.py`）：

```
room_id → mp_data（房间信息缓存）→ is_live?
  → _quality_rows + _pick_bitrate（支持「原画（蓝光30M）」剥壳匹配）
  → _candidates（每个 CDN × {hls, flv} 各一条，带 anti / ratio / viewer_uid）
  → _tiered（三层放宽 + 按游标整表轮转）
  → probe=True 时逐条 _alive()，最多 6 条；失败的进 _BAD 黑名单（300 秒）
  → _stream_url → build_anti_query（官方 fm 模板签名，结果里不含 fm）
  → _lease（issued_at / refresh_at / expire_at 一并返回）
```

---

## 4. 虎牙两层模型（v0.3.0 的核心）

### 4.1 分工

| 层 | 只回答一个问题 | 触发频率 | 动作 | 绝不做什么 |
|---|---|---|---|---|
| **线路层** | 这条线路还能不能出数据？ | 每段结束 | 换下一条线路（游标 +1、探活、黑名单 5 分钟），退避 1→2→4→8→15 秒 | 不重启录制、不结束这一场 |
| **场层** | 主播还在不在播？ | 每 60 秒一次 | 已下播 → 合并落盘 → 回等待开播 | 不参与换线 |

### 4.2 一段结束后的判定（`_huya_tick()`）

| 这一段的情况 | 线路层 | 场层 | 日志 |
|---|---|---|---|
| 录到了数据、正常收尾（签到期 / 主动切段） | 记为一段、`_line_fails=0` | 到点才问 | `这一段录到 X MB（累计 Y），换新签名接着录` |
| 录到了数据但 8 秒不增长（stall） | 换线下一条、`_line_fails+1` | 到点才问 | `这 8 秒没有再写入数据（已写入 X），这条线路不走了` → `换下一条线路接着录（连续第 N 次）` |
| 一个字节都没出（零字节） | 换线下一条、`_line_fails+1` | 到点才问 | 同上 |
| 接口说已下播 | — | 合并 + `waiting` | `接口显示已下播，本场结束（共 X），回到等待开播` |

> `_line_fails` 是**唯一**的失败计数器，只用来控制换线退避；一旦某段录到数据就清零。
> 没有「自动重启」「重启上限」，也没有 4 个计数器互相打架。

### 4.3 为什么不再自动重启

旧实现里「线路不行」被写成「整场不行 → 收尾 → 自动重启 5 次」，导致：
- 每重启一次就换文件名前缀，卡片体积归零；
- 上游抽风 2 分钟就把 5 次额度烧完，只能停在「已停止」；
- 同一个 8 秒无写入被三个计数器各记一遍。

两层模型下，线路问题只是**换线**，不掉录制、不清体积、不换前缀；只有「主播下播」才收尾。

---

## 5. `_run()` 主循环

1. 解析前：虎牙 `huya.refresh()`（只清房间信息缓存，保留线路游标）。
2. 解析（75 秒硬超时）失败分三种：超时 → `error` + 等检测间隔；平台可读错误 → 原样报；其它 → `解析异常：…`。
3. `is_live=False` 或无 `record_url` → 先 `_flush_parts_before_wait()`，再 `waiting` + 检测间隔。
4. 首次开录前做**一次**画质校正（`adjust_quality`），真降级才标「降级」并按新档位重新解析。
5. `_record_once(...)` 返回后：

| 分支 | 条件 | 去向 |
|---|---|---|
| ① | 用户点了停止 | `return` |
| ② | **虎牙** | `_huya_tick()` → `continue`（线路层/场层已决定换线或收尾） |
| ③ | 其它平台、连续 2 次零字节 | `_flush_parts_before_wait()` → `waiting` + 检测间隔（30/60/90 秒递进） |
| ④ | 其它平台、正常中断 | `waiting` + 15 秒后重试 |

---

## 6. `_record_once()` 每秒 tick

| 顺序 | 判据 | 动作 |
|---|---|---|
| 1 | pump 结束 | ffmpeg 退出，跳出循环 |
| 2 | 还没开弹幕、且已写进第一批字节 | 启动弹幕（避免死线路留空弹幕文件） |
| 3 | 每 5 秒 | `_flush_ready_shards()` + `_sync_segments()` + `push()` |
| 4 | 每 60 秒且 `size>0` | 心跳日志（体积 / 分辨率 / 码率 / 已录时长） |
| 5 | **零字节**：`size-base<=0` 且超宽限（虎牙首段 45 秒、续段 8 秒；其它 20 秒） | 记 WARN + terminate（虎牙由线路层判换线） |
| 6 | **虎牙主动切段**：到 `_chunk_max` 且有数据 | 日志「录满 N 秒，正常切段续录」→ terminate |
| 7 | **虎牙 8 秒 stall**：有数据、非合并中、`attempt>20s`、`>8s` 无增长 | 打标记 `_stalled_chunk=True` + terminate（不判死） |

退出后记账（`if chunk_bytes > 0`）：非虎牙推进 `_base_bytes`；非分片模式 `_remember_part()`；
累计 `_elapsed_base` 并把 `_live_since` 挪到「现在」（防时长双计）；清 `_no_data` 等计数。

> 虎牙在这里**不再**决定「回等待 / 报错 / 结束」，只推快照，交给 `_huya_tick()`。

---

## 7. 合并链路

### 7.1 触发

| 场景 | 入口 | force |
|---|---|---|
| 录制中每 5 秒检查一次，够时长就并 | `_flush_ready_shards()` | False |
| 用户停止 | `_finalize_queued()` → `_finish_session(blocking=True)` | True |
| 回等待开播 / 场层判定下播 | `_flush_parts_before_wait()` / `_huya_tick()` | True |

### 7.2 选片（`_flush_ready_shards_locked`）

```
取 min_size=1 的分片
force=False：去掉最后一片（正在写）+ 刚切出不到 1.5 秒的
登记进 _batch_rows / _batch_names → 每轮重写实时清单 partNNN.shards.txt
按分片媒体时长累计 ≥ _batch_target()（房间/全局的单段时长，默认 1800 秒）才合并
  → 日志「<原因>，开始合并 N 个分片（共 X MB，约 Y 秒）→ partNNN.ts，录制继续」
  → 弹幕切下一段 → merge_parts → _publish_part → 清单归档 data\manifests\
  → 删已并分片 → _part_seq+1 → 写 index.txt 一行
```

### 7.3 `merge_parts` 四分支

1. 只有 1 个 → 单段重封装；
2. 全部 `.flv` → 直接 `_concat(flv)`；
3. 全部 `.ts` → 直接 `_concat(mpegts)`（**虎牙走这条**，872 片约 3 秒）；
4. 混合 / 其它 → 逐段 `_normalize` 成 TS（带 `inpoint` 跳重叠）再拼，坏段跳过。

重叠秒数由 `_overlaps()` 估算：`max(墙钟重叠, 媒体时长 − 墙钟时长)`，上限 `min(段长×0.9, 120)`。

### 7.4 `_publish_part`

- 保存格式 `ts` → 同盘 `os.replace`（秒级）；
- 保存格式 `flv / mkv / mp4` → `remux` 后再 `os.replace`。

### 7.5 收尾 `_finalize_shards(force=True)`

把剩余分片全部并完 → 归档清单 → 删 `merge-tmp\<前缀>\` → 日志「分段录制结束，共 N 个文件」
（N=0 且这一段没数据时不打日志）。

**非分片模式**：非虎牙由 ffmpeg 按 `-segment_time` 直接切成品进保存目录（无临时目录、无清单）；
虎牙不开分段则一段一文件，续段后用 `merge_parts` 拼成一个 `_merged`。

---

## 8. 停止与弹幕

- `stop()`：置停止位 → 杀 ffmpeg（最多等 2 秒）→ 有分片就转后台 `_finalize_queued()`，卡片立刻显示
  「已停止，正在后台合并分片…」，合并完变「已停止，分片合并完成」。
- 弹幕：**第一批字节写进视频后才启动**；每批分片合并前切到下一段（视频/弹幕同一批对齐）；
  虎牙跨段不中断；场层判定下播、或用户停止时停掉。

---

## 9. 关键常量

| 常量 | 值 | 位置 | 作用 |
|---|---|---|---|
| 解析超时 | 75 秒 | `_run` | 单次解析上限 |
| 零字节宽限 | 虎牙首段 45 秒 / 续段 8 秒；其它 20 秒 | `_record_once` | 判「这条线没数据」 |
| stall 判据 | 8 秒无增长（且 `attempt>20s`、非合并中） | `_record_once` | 判「这条线卡住」 |
| 有效一段 | 300 KB | `_record_once`／`_huya_tick` | 区分「录到了」与「空转」 |
| 主动切段窗口 | 20–150 秒（租约到期前 10 秒） | `_run` | 到期前主动收段，不等 403 |
| **在播轮询** | 60 秒 | `_huya_tick` | 场层问接口 |
| **换线退避** | 1 / 2 / 4 / 8 / 15 秒 | `_huya_tick` | 线路层连续失败退避 |
| 分片结算延迟 | 1.5 秒 | `_flush_ready_shards_locked` | 刚切出的那片先不动 |
| 合并检查间隔 | 5 秒 | `_record_once` | 够时长就并 |
| 磁盘统计节流 | 0.5 秒 | `_refresh_disk` | 分片上千时不拖界面 |
| 虎牙租约 | refresh 100 秒 / invalid 125 秒 | `huya.py` | 主动换签的节奏 |
| 线路黑名单 | 300 秒 | `huya.py` | 死线短期内不再选 |

---

## 10. 与 v0.2.9 的差异

| 项 | v0.2.9（旧） | v0.3.0（两层模型） |
|---|---|---|
| 失败计数器 | 5 个（stall / no_data / zero / huya / auto_restarts） | 1 个（`_line_fails`，只控退避） |
| 线路不通时 | 8 秒×2 / 零字节×2 → 收尾 → 自动重启（上限 5 次） | 只换线，永不重启、永不打断这一场 |
| 是否在播 | 两处各查一次 | 场层统一每 60 秒一次 |
| 状态 | 会自动进出 `starting` / `stopped` | 只在 recording / waiting / stopped 之间走 |
| 判定位置 | `_run` 4 处 + `_record_once` 4 处 | 全部收进 `_huya_tick()` |

---

## 11. 已知取舍

- 接口骗人（显示在播、实际拉不到）时，会一直换线重试、不结束这一场；只有接口说下播才收尾。
  这是两层模型换来的「不误停」，代价是死房间会持续换线（日志可见，退避最长 15 秒一次）。
- HLS 起播点 `-live_start_index -1`，续段可能重 2–4 秒，合并时由 `_overlaps()` + `inpoint` 裁掉；
  但真断流丢的那几秒不会补（宁可重复，不丢）。
- 分片固定 `.ts`（不是 `.flv`），所以虎牙合并永远走「TS 直拼」或「逐段重封装」，不会走 FLV 直拼分支。
