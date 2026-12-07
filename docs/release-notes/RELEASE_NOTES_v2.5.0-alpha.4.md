# CS-Scout v2.5.0-alpha.4 发布说明

这是 CS-Scout 2.5 系列的公开测试版（Pre-release），正式引入 **Windows 独立 EXE 一体化发布包与系统托盘**、**「比赛准备 / Demo 复盘」双工作模式**、**5E 客户端按需启停与单人增量重试**、**完美平台逐玩家实时进度**以及**本地 Demo 零拷贝直接引用**。

## 主要更新

### Windows 独立可执行程序与系统托盘
- 使用 PyInstaller（`onedir` 模式）将 Python 运行时、服务端、前端资源、8 张地图雷达、投掷物图标与预编译 32 位 `PwaSwapBridge.exe` 打包为独立桌面程序，**不再依赖本机 Python 或首次安装脚本**，解压后直接双击 `CS-Scout.exe` 即可运行。
- 新增纯 Win32 系统托盘控制器（`windows/tray.py`），无额外运行时依赖：
  - 托盘提示显示当前版本 `CS-Scout v2.5.0-alpha.4`，左键单击/双击快速打开浏览器界面；
  - 右键菜单提供「打开 CS-Scout」、「打开日志目录」与「退出 CS-Scout」。
- 新增原生 Windows 启动器（`windows/launcher.py`）：
  - 集成权限检查（拦截普通账号“以管理员身份运行”，保留内置 `Administrator` 与关闭 UAC 场景兼容）、`Local\CS-Scout-<UserSID>` 单实例互斥（重复启动直接探测 `/healthz` 并打开已有页面）、9 GB 磁盘最低空间检查、轮转日志（`%LOCALAPPDATA%\CS-Scout\logs\cs-scout.log`，5 MB × 3）与未捕获异常记录。
- 移除旧版 `Install-CS-Scout.*`、`Start-CS-Scout.*` 与 `Windows-Privilege.ps1` 脚本；`Build-Windows-Release.ps1` 新增真实无头 EXE 冒烟测试（验证 `/readyz`、8 张地图、`/api/status`、`/api/5e/status` 待命状态与 `/api/local/shutdown` 干净退出）。

### 「比赛准备 / Demo 复盘」双模式与界面精简
- 顶部导航切换「比赛准备」（5E / 完美平台）与「Demo 复盘」（本地 `.dem` 分析），聚焦当前任务流。
- 简化侧边栏与自动侦察区域布局，减少重复提示与冗余状态面板，分析面板实时展示每位玩家的步骤状态并支持单人失败重试。

### 5E 按需启停、待命监听与增量重试
- 5E 自动服务默认关闭启动时自动拉起（`CS_SCOUT_5E_AUTO_LAUNCH=0`），启动后进入 `standby` 待命状态，避免未确认前打扰正在运行的客户端。
- 新增 `POST /api/5e/client/launch`（支持 `launch` 与 `restart`），允许用户在界面点击“打开 5E”或“重启 5E”按需带本机回环调试参数启动或重启客户端。
- `POST /api/5e/analyze` 支持可选 `usernames` 列表（1–5 名玩家），支持仅对失败玩家发起增量重试。

### 完美平台逐玩家进度与本地 Demo 零拷贝引用
- 完美平台 `run_roster` 与手动/自动 Web 接口全面支持 `progress_cb` 逐玩家步骤回传与流式结果更新，进度结构与 5E 完全一致。
- 新增 `POST /api/local-demos/pick` 原生文件选择接口与 `storage_mode: "reference"` 会话模式：直接引用用户磁盘上的 `.dem` 文件进行元数据解析与回合分析，**不复制大体积 Demo 文件**；清理或过期回收会话时只删除 `manifest.json` 索引，绝不删除用户的原始 `.dem` 文件。

## Windows 下载与更新

下载以下三个资产：

```text
CS-Scout-Windows-x64-v2.5.0-alpha.4.zip
CS-Scout-Windows-x64-v2.5.0-alpha.4.zip.sha256
SHA256SUMS.txt
```

不要下载 GitHub 自动生成的 `Source code` 压缩包。请先通过系统托盘退出旧版 CS-Scout，将新版本压缩包完整解压到新目录，然后直接双击：

```text
CS-Scout.exe
```

不要覆盖旧版本目录。Demo 缓存、分析输出、日志与平台安装路径记录保存在 `%LOCALAPPDATA%\CS-Scout`，更换程序目录不会丢失。

## 使用提醒

- 本版本为 `2.5.0` 公开测试版（Pre-release），欢迎在 [Issues](https://github.com/EytleBB/CS-Scout/issues) 反馈使用问题。
- 普通 Windows 账号请直接双击 `CS-Scout.exe` 运行，不要主动选择“以管理员身份运行”。
- 5E 自动模式不会在启动软件时自动打开或重启 5E；需在网页中按需点击「打开 5E」或「重启 5E」。
- 本地 Demo `reference` 模式仅记录原文件路径，请勿在分析过程中移动或删除选中的 `.dem` 文件。

## 验证

- GitHub Actions CI 在 `ubuntu-24.04` / `windows-latest` × Python `3.11` / `3.12` + Node.js `24` 全量矩阵自动运行测试套件。
- CI 新增 `build-windows-exe` 任务，在 `windows-latest` Python `3.12` 环境下执行 `Verify-Windows-Package.ps1` 与 `Build-Windows-Release.ps1`，完成 PyInstaller 打包、真实 `CS-Scout.exe` 无头冒烟验证并产出带 SHA-256 校验的发布归档。
