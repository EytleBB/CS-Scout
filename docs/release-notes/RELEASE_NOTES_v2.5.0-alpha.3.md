# CS-Scout v2.5.0-alpha.3 发布说明

这是 CS-Scout 2.5 系列的公开测试版（Pre-release），新增**本地 Demo 分析模式**与**自定义回合分析时间段**，并进一步完善 5E 客户端自动启动引导与整体深色界面视觉体验。

## 主要更新

### 本地 Demo 分析模式
- 平台切换新增「本地 Demo」模式，支持拖拽或点击选择多个本地 `.dem` 文件直接离线解析，无需经过 5E / 完美平台拉取。
- 自动识别上传 Demo 覆盖的地图（多地图可下拉切换筛选）及参赛玩家名单，支持**全选 / 共同玩家 / 清空**一键勾选，多目标并行解析并在统一回放面板中查看。
- 新增本地 Demo 会话管理接口（`/api/local-demos/inspect`、`/api/local-demos/analyze`、`DELETE /api/local-demos/session/<session_id>`），支持活跃分析任务会话保护、本地文件清理与会话超时自动回收。

### 自定义回合分析时间段
- 左侧分析设置新增「分析时间段 (秒)」配置，内置 `0–20s`、`0–40s`、`15–45s`、`0–90s` 四组快捷预设，并支持自定义 `0`–`115s` 任意合法区间（跨度 ≥ 1s）。
- 完整打通 5E 自动/手动、完美平台与本地 Demo 全链路（`parse.py`、`pipeline.py`、`player_json.py`、`fivee_monitor.py`、`perfectworld_experiment/pipeline.py`、`replay.js`），精准提取目标时间窗口内的移动轨迹、道具轨迹与死亡点位。

### 5E 自动连接优化与界面视觉升级
- 5E 自动服务增强启动失败状态记录，异常引导横幅新增「重试启动 5E」按钮，避免反复重启程序。
- 全面优化深色主题配色、层级对比度与玻璃质感（`style.css`、`index.html`、`app.js`），提升侧边栏、时间段设置与本地 Demo 交互体验。
- Windows 发布打包脚本（`Build-Windows-Release.ps1`、`Install-CS-Scout.ps1`、`Verify-Windows-Package.ps1`）同步纳入 `server/local_demo_pipeline.py` 校验与导入烟测。

## Windows 下载与更新

下载以下三个资产：

```text
CS-Scout-Windows-x64-v2.5.0-alpha.3.zip
CS-Scout-Windows-x64-v2.5.0-alpha.3.zip.sha256
SHA256SUMS.txt
```

不要下载 GitHub 自动生成的 `Source code` 压缩包。请先停止旧版 CS-Scout，将压缩包完整解压到新目录，然后依次双击：

```text
windows\Install-CS-Scout.cmd
windows\Start-CS-Scout.cmd
```

不要覆盖旧版本目录。Demo 缓存、分析输出与平台安装路径记录保存在 `%LOCALAPPDATA%\CS-Scout`，更换程序目录不会丢失。

## 使用提醒

- 本版本为 `2.5.0` 公开测试版（Pre-release），欢迎在 [Issues](https://github.com/EytleBB/CS-Scout/issues) 反馈使用问题。
- 5E 自动模式需要已安装并登录官方 5E 客户端；完美平台自动模式需要已安装并登录官方完美世界竞技平台。
- 本地 Demo 模式仅在本地运行模式下启用，直接处理本机 `.dem` 文件，分析完成后可随时清空会话释放磁盘空间。
- 普通 Windows 账号请直接双击运行，不要主动选择“以管理员身份运行”。

## 验证

- 后端与完美平台本地自动化测试通过，新增覆盖本地 Demo 解析流水线、本地 Demo Web API、自定义时间窗口、5E 启动重试与前端交互契约。
- 推送后由 GitHub Actions CI 在 `ubuntu-24.04` / `windows-latest` × Python `3.11` / `3.12` + Node.js `24` 全量矩阵自动验证。
- Windows 发布包通过严格白名单、PowerShell 5.1 语法、固定依赖、8 张地图资源、敏感文件过滤与导入烟测校验，并提供独立 SHA-256 校验文件。
