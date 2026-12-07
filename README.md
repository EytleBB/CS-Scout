# CS-Scout 2.5

> 面向 CS2 赛前准备与复盘的 5E / 完美平台 / 本地 Demo 分析与多回合浏览器回放工具。

Windows 本地版现已打包为独立可执行程序（`CS-Scout.exe`），开箱即用、无需配置 Python 环境，并提供系统托盘驻留。支持**「比赛准备」**（5E / 完美平台自动与手动侦察）与**「Demo 复盘」**（本地 `.dem` 零拷贝引用分析）双模式，实时展示逐玩家进度与单人增量重试。分析将移动路径、投掷物轨迹与死亡时间输出为 JSON，由浏览器 Canvas 同步叠加回放，不在服务器端渲染热力图。

## Windows 玩家下载版

普通玩家不需要安装 Python 或部署服务器。请从
[GitHub Releases 页面](https://github.com/EytleBB/CS-Scout/releases) 下载最新
`CS-Scout-Windows-x64-v2.5.0-alpha.4.zip` 与 `SHA256SUMS.txt`：

1. 校验 ZIP 的 SHA-256 散列与 `SHA256SUMS.txt` 一致；
2. 右键压缩包选择“全部解压”；
3. 双击解压目录中的 `CS-Scout.exe` 即可启动。

启动后程序会自动打开默认浏览器，并在右下角系统托盘常驻图标（支持左键/双击打开界面、右键打开日志目录与安全退出）；重复双击 `CS-Scout.exe` 会直接唤醒已运行实例的浏览器页面。不要下载 GitHub 自动生成的 `Source code (zip)`，它不包含打包好的可执行文件与雷达地图。详细说明见
[`windows/README-PLAYER-ZH.md`](windows/README-PLAYER-ZH.md)。Demo 缓存、输出和日志保存在
`%LOCALAPPDATA%\CS-Scout`，升级目录时会自动保留。

## 主要功能

- **双工作模式与精简界面**：顶部一键切换「比赛准备」（5E / 完美平台）与「Demo 复盘」（本地 `.dem`），自动模式下按需展示配置与状态，减少干扰信息。
- **5E 按需启停与增量重试**：5E 自动模式默认静默待命，不擅自拉起客户端；提供页面“打开 5E / 重启 5E”按需控制，并在分析面板支持逐玩家状态展示与失败玩家单独重试。
- **完美平台自动侦察与实时进度**：自动定位官方客户端签名组件与 32 位桥接程序，自动/手动分析均支持逐玩家步骤进度与结果流式呈现。
- **本地 Demo 零拷贝分析**：支持通过 Windows 原生文件选择器直接引用本机 `.dem` 文件（`reference` 会话模式，不复制大文件），同时兼容浏览器拖拽上传，支持多地图筛选、共同玩家一键勾选与自定义回合时间窗口（`0–115s`）。
- **多回合同步 Canvas 回放**：支持 CT/T 切换、统一播放/暂停、时间轴拖动、1x / 2x / 4x 变速、手枪局全员与单玩家 Buy 回合切换，展示位置轨迹、投掷物与死亡点，并统计全局 K/D 与 AWP 持有率。
- **普通 / 快速双流水线与安全边界**：快速模式支持并发下载与多进程解析（带内存限流与同比赛 single-flight 去重）；本地模式严格绑定 `127.0.0.1` 随机空闲端口，无需密钥且不暴露局域网。
- **内置 8 张现役地图**：`de_ancient`、`de_anubis`、`de_dust2`、`de_inferno`、`de_mirage`、`de_nuke`、`de_overpass` 和 `de_train`。

## 系统结构

```text
浏览器（templates/index.html + static/app.js + static/prep.js + static/replay.js）
    │ 比赛准备 / Demo 复盘
    ▼
Windows 独立桌面入口（windows/launcher.py + windows/tray.py → CS-Scout.exe）
    └─ Flask / Werkzeug（server/web_server.py，127.0.0.1 随机空闲端口）
         ├─ 5E 自动/手动：/api/5e/* + /api/analyze（CDP/Comet 监听、按需启停、增量重试）
         ├─ 完美平台自动/手动：/api/pwa/*（本地对局监听、官方签名验证、逐玩家进度）
         └─ 本地 Demo：/api/local-demos/*（原生选择器 reference 零拷贝会话 / 上传分析）
```

主要模块：

| 文件 | 作用 |
|---|---|
| `windows/launcher.py` / `windows/tray.py` | Windows EXE 启动器、单实例互斥、磁盘/权限检查、日志轮转与 Win32 系统托盘 |
| `windows/cs-scout.spec` / `windows/Build-Windows-Release.ps1` | PyInstaller `onedir` 打包定义、自动化构建与无头 EXE 冒烟测试 |
| `server/web_server.py` | Flask API、静态资源路由与本地模式控制 |
| `server/fivee_monitor.py` | 5E 客户端 CDP 连接、Comet 帧解析、按需启停与敌方识别 |
| `server/local_demo_pipeline.py` | 本地 Demo 原生文件选择、零拷贝 reference 会话与上传解析 |
| `server/api_client.py` | 5E Arena/Gate 查询、历史比赛分页和 Demo 下载 |
| `server/pipeline.py` | 普通/快速流水线、Demo 去重与同比赛 single-flight、磁盘清理 |
| `server/parse.py` / `server/combat.py` / `server/player_json.py` | 回合与时间窗口解析、K/D/AWP 统计与回放 JSON 生成 |
| `server/maps.py` | 地图元数据加载与游戏坐标转换 |
| `perfectworld_experiment/` | 完美平台本地对局识别、官方通信、Demo 下载与自动侦察 |

## 本地源码运行

建议使用 Python 3.11 或 3.12。以下命令均从仓库根目录执行：

```bash
python -m venv .venv

# Linux/macOS
source .venv/bin/activate

# Windows PowerShell
# .\.venv\Scripts\Activate.ps1

pip install -r server/requirements.txt

# 需要使用完美平台时再安装
pip install -r perfectworld_experiment/requirements.txt
```

首次部署需要准备雷达图和坐标变换：

```bash
awpy get maps
python server/setup_maps.py
```

源码直接启动服务端时，非本地模式必须显式设置访问密钥；本地开发服务器默认只监听 `127.0.0.1`：

```bash
# Linux/macOS
export CS_SCOUT_SECRET_KEY='replace-with-a-random-secret'
./.venv/bin/python ./server/web_server.py
```

Windows PowerShell 从仓库根目录启动服务端或桌面启动器：

```powershell
$env:CS_SCOUT_SECRET_KEY='replace-with-a-random-secret'
.\.venv\Scripts\python.exe .\server\web_server.py

# 或以桌面模式运行启动器
.\.venv\Scripts\python.exe .\windows\launcher.py
```

快速模式可通过以下环境变量调节资源占用；未设置时会使用安全的自动默认值：

| 环境变量 | 作用 | 默认值 |
|---|---|---|
| `CS_SCOUT_FAST_DOWNLOAD_WORKERS` | 并发 Demo 下载线程数 | `max(6, min(12, CPU×2))`，上限 32 |
| `CS_SCOUT_FAST_PARSE_WORKERS` | 并行解析进程数 | `max(1, min(4, CPU//2))`（8 核及以上为 4），显式设置上限 16 |
| `CS_SCOUT_FAST_PARSE_MEMORY_PER_WORKER_MB` | 每个解析进程预估内存，用于自动限流 | 2048 MB |
| `CS_SCOUT_FAST_PARSE_MEMORY_RESERVE_MB` | 启动解析进程前为系统预留的可用内存 | 1024 MB |
| `CS_SCOUT_DEMO_MAX_DOWNLOAD_MB` | 单个压缩 Demo 最大下载量 | 1024 MB |
| `CS_SCOUT_DEMO_CACHE_LIMIT_GB` | 触发缓存清理的大小 | 16 GB |
| `CS_SCOUT_DEMO_CACHE_TARGET_GB` | 清理后的缓存目标 | 10 GB |
| `CS_SCOUT_DEMO_MIN_FREE_GB` | Demo 文件系统最低保留空间 | 8 GB |
| `CS_SCOUT_DEMO_TASK_DOWNLOAD_LIMIT_GB` | 单次分析累计下载上限 | 12 GB |
| `CS_SCOUT_DEMO_REQUIRE_PUBLIC_DNS` | 是否拒绝解析到私网地址的 CDN DNS；国内加速环境谨慎开启 | `false` |

完美平台自动分析使用独立的并发边界：历史查询默认 5 线程、Demo 下载默认 6 线程、解析默认最多 2 个进程。解析进程会根据当时可用物理内存自动降为 1，避免与 CS2 争抢内存。可分别通过 `CS_SCOUT_PWA_DISCOVERY_WORKERS`、`CS_SCOUT_PWA_DOWNLOAD_WORKERS` 和 `CS_SCOUT_PWA_PARSE_WORKERS` 调整。

## Windows EXE 本地打包

在已准备 `.venv` 和 8 张地图的 Windows 环境中安装打包依赖并运行构建脚本：

```powershell
.\.venv\Scripts\python.exe -m pip install -r windows\requirements-build.txt
powershell -NoProfile -ExecutionPolicy Bypass -File .\windows\Build-Windows-Release.ps1
```

构建脚本会预编译 x86 `PwaSwapBridge.exe`、使用 PyInstaller 打包 `CS-Scout.exe`（`onedir`）、执行真实无头 EXE 冒烟测试，并输出 `dist/CS-Scout-Windows-x64-v<VERSION>.zip` 及 SHA-256 校验文件。

## Ubuntu 24.04 生产部署

仓库提供了一套面向 4 核、4 GB 内存、60 GB 磁盘轻量 VPS 的部署基线，详见
[`deploy/README.md`](deploy/README.md)：

- Nginx 负责 HTTPS、安全响应头和扫描接口限速，并为启动分析原样透传应用 Bearer 密钥。
- Gunicorn 只监听 `127.0.0.1:5000`，固定 **1 个 worker / 4 个线程**。当前任务状态和
  去重锁位于进程内，不能直接增加 Gunicorn worker 数。
- 运行数据保存在 `/var/lib/cs-scout`，密钥保存在
  `/etc/cs-scout/cs-scout.env`，代码使用不可变版本目录并支持软链接回滚。
- 4 GB 主机建议从 4 个下载线程、1 个解析进程开始，测量内存峰值后再调整。

生产服务器只需安装 `server/requirements-runtime.txt`。`awpy` 已拆到
`server/requirements-maps.txt`，仅在生成地图时使用。

## 测试

```bash
python -m pytest server/tests perfectworld_experiment/tests --basetemp=.pytest-tmp -v
```

部分集成测试使用：

```text
demos_analysis/g161-n-20260123174821830606429_de_mirage.dem
```

该大文件不纳入 Git；缺失时相关测试会自动跳过。

## 数据与限制

- 5E 自动模式会优先使用对局中的稳定 domain 与 SteamID；手动回退模式遇到改名或重名时仍可能搜索失败。
- 5E 自动侦察只在 Windows 本地版启用。CS-Scout 默认静默待命，由用户在页面点击“打开 5E / 重启 5E”按需控制，官方客户端要求管理员权限时 Windows 会显示标准 UAC 确认。
- 没有目标地图历史 Demo 的玩家会出现在失败列表中，不会阻断其他玩家，并支持单人单独重试。
- `server/demos_opponents/`、`server/output/` 和生成的地图资源均为运行时数据，不应提交到 Git。
- 本项目仅用于个人学习和战术研究；使用时请遵守平台服务条款。

## 许可证

项目原创源代码采用 [MIT License](LICENSE)。第三方依赖、商标和素材说明见
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
