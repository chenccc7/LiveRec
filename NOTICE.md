# NOTICE — 第三方组件与协议参考

LiveRec 控制台（下称「本项目」）自身源码按 MIT 协议发布。本文件列出：

1. 随发布压缩包一起分发的第三方组件；
2. 本项目在实现协议解析时参考过的开源项目；
3. 本仓库明确不包含的内容。

---

## 一、随包分发的第三方组件

发布包 `LiveRec-v*-win64.zip` / `dist\LiveRec\` 里就这些外部组件：

| 组件 | 版本 / 位置 | 许可 | 在本项目里做什么 |
| --- | --- | --- | --- |
| **FFmpeg** | `_internal\bin\ffmpeg.exe`（GPL 版，含 libx264） | GPL v2 / LGPL v3（以所附副本为准） | 拉流录制、按「单段时长」切成品文件（`-f segment`）、转封装与音频提取（mkv/mp4/mp3/m4a）。**只调用命令行，不做链接** |
| **CPython 运行时** | `_internal` 下的 `python3*.dll` 等 | PSF License | 运行本项目代码 |
| **PyInstaller bootloader** | `LiveRec.exe` 与 `_internal` 中的引导代码 | GPL v2（附例外条款，允许分发闭源程序） | 把 Python 程序打成 Windows 可执行文件 |
| **V8（py-mini-racer）** | `_internal\py_mini_racer\mini_racer.dll` | MIT / BSD | 执行 `liverec\danmaku\assets\sign.js`（抖音弹幕签名）。只在用户开启抖音弹幕时用到 |

其余 Python 依赖（FastAPI、uvicorn、httpx、requests、websockets、loguru、brotli、protobuf 等）只以**字节码形式**打进包内，各自按其原许可使用。

## 二、协议与接口参考

本项目的解析与弹幕实现是**按协议独立重写**的，没有复制粘贴下列项目的源码，但实现时的算法与字段取值参考了它们：

| 项目 | 许可 | 参考了什么 |
| --- | --- | --- |
| [ihmily/DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder) | MIT | 抖音 `webcast/room/web/enter` 取流链路与签名思路、B站 `getRoomPlayInfo` 取流、斗鱼 `getEncryption` + `getH5PlayV1`、`URL_config.ini` 的配置风格 |
| [xfgryujk/blivedm](https://github.com/xfgryujk/blivedm) | MIT | B站弹幕 WebSocket 的包头格式与 `getDanmuInfo` 鉴权流程 |
| [wbt5/real-url](https://github.com/wbt5/real-url) | MIT | 各平台房间号解析与链接形态 |
| [biliup/biliup](https://github.com/biliup/biliup) | MIT | 虎牙弹幕 TARS 注册包（`RegisterReq` / `RegisterGroupReq`）与推送解包思路 |

抖音的 `douyin_pb2.py` 由项目内 `douyin.proto` 用 `grpcio-tools` 重新生成；`.proto` 是按公开的推送格式整理，不包含任何平台源码。

## 三、本仓库不包含

- 任何平台账号、密码或 Cookie。`data\config\config.ini` 里的 Cookie 由使用者自己填写，仓库与发布包里对应的字段一律为空。
- 任何直播间录像、弹幕记录或截图（`docs\` 下的界面截图由本项目作者在自己的机器上录制，内容为公开的直播画面）。
- 任何已构建的二进制产物。`dist\`、`build\`、`data\`、`*.zip`、`*.exe` 都在 `.gitignore` 里，发布包只通过 GitHub Releases 提供。
- 虎牙平台本身的任何账号、Cookie 或推流地址。虎牙取流与弹幕是按公开协议自行实现的（`liverec/huya.py`、`liverec/danmaku/huya.py`），不包含第三方源码拷贝。

## 四、许可与声明

- 本项目代码：MIT。
- 随包的 FFmpeg 是 **GPL** 构建，若你把本项目打包再分发，需要一并向接收者提供 FFmpeg 的对应源码（可以从 https://ffmpeg.org/ 取与你所分发版本一致的源码，或使用 LGPL 构建替换 `_internal\bin\ffmpeg.exe`）。
- 本项目仅供个人学习与备份使用。录制内容的版权归原主播/平台所有，下载或再分发录像前请自行确认授权，并遵守各平台用户协议。
- 使用本程序造成的任何账号风险、数据丢失或法律纠纷，由使用者自行承担。
