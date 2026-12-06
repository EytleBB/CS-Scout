# CS-Scout v2.5.0-alpha.2 发布说明

这是 CS-Scout 2.5 系列的公开测试版（Pre-release），引入**赛前情报面板**、**完美平台新版客户端实机适配与扫码登录**、**5E CDP 网络截获与赛前数据**、**一 Demo 多目标并行解析**以及全面升级的回放交互与本地设置体验。

## 主要更新

### 赛前情报面板（5E / 完美平台）
- 新增赛前情报面板与 `/api/prep/current` 接口，自动识别匹配中的双方 10 人阵容、7 维能力雷达、赛季/近期 Rating、ADR、完美战力、地图胜率（带低样本提示）与近 5 场战绩。
- 支持同阵营 2–5 人开黑组排识别、双队对比比例条与事实型战报结论；支持一键复制战报文本与点击玩家展开详细数据。
- 支持在赛前情报面板标记**重点优先分析玩家**（`priority_players`），并在回放就绪后直接从玩家行跳转至个人回放视图。
- 5E 平台新增 `fivee_prep.py` 与 CDP Network 截获闭环，支持自动分析开关与赛前情报展示。

### 完美平台新版实机适配与提速
- 适配新版完美客户端加密日志（W1/L1）：支持从只读 IPC 缓存（`<steamid>.IPC.db`）直接读取 10 人分队名单，无需等待 CS2 进服。
- 新增完美电竞 App 扫码登录流程（`/api/pwa/auth/*`），仅在内存中持有会话凭据。
- 地图改为优先通过 WatchStage 实时获取（支持 CS2 启动前的空名单快照），同时支持在赛前情报面板**手动快捷选图**立即启动分析（`/api/pwa/pregame-map`）。
- 赛前等待地图期间并行预取对手战绩与 `match-list` 分页缓存，缩短地图到达后的 Demo 发现耗时。
- 新增 `verify_only` 校验模式（调试用）与自动分析开关。

### 回放交互、解析流水线与本地运维
- 路径采样改用 Demo 真实视角 `yaw` 绘制朝向箭头（`#11`），无 `yaw` 时回退速度向量。
- 新增**常规局（全员）**视图、道具显示筛选（全部 / 仅烟火 / 隐藏）、图例点击隐藏/单显玩家、全局快捷键（空格播放暂停、左右方向键步进、`C`/`T` 切换阵营、数字键切视图）以及手动模式多行批量粘贴。
- 抽离前端样式至 `server/static/style.css`；左侧新增设置抽屉，支持本地 Demo 缓存查看与一键清理（`/api/local/cache`）、检查更新（`/api/update-check`）、版本展示（`/api/version`）与安全退出服务（`/api/local/shutdown`）。
- 流水线升级为**一 Demo 多目标解析**与优先级调度，取消分析立即终止下载与解析子进程。
- Windows 安装/启动脚本补充中文提示，安装依赖优先使用清华 PyPI 镜像并在失败时自动回退官方源。

## Windows 下载与更新

下载以下三个资产：

```text
CS-Scout-Windows-x64-v2.5.0-alpha.2.zip
CS-Scout-Windows-x64-v2.5.0-alpha.2.zip.sha256
SHA256SUMS.txt
```

不要下载 GitHub 自动生成的 `Source code` 压缩包。请先停止旧版 CS-Scout，将压缩包完整解压到新目录，然后依次双击：

```text
windows\Install-CS-Scout.cmd
windows\Start-CS-Scout.cmd
```

不要覆盖旧版本目录。Demo 缓存、分析输出与平台安装路径记录保存在 `%LOCALAPPDATA%\CS-Scout`，更换程序目录不会丢失。

## 使用提醒

- 本版本为 `2.5.0` 公开测试版（Pre-release），欢迎在 [Issues](https://github.com/EytleBB/CS-Scout/issues) 反馈实机适配问题。
- 5E 自动模式需要已安装并登录官方 5E 客户端；完美平台自动模式需要已安装并登录官方完美世界竞技平台，新版加密日志下可在页面扫码登录完美账号。
- 完美平台匹配成功后若服务器暂未提前下发地图，可直接在赛前情报面板点击地图按钮立即开始分析，无需等待 CS2 进服。
- 普通 Windows 账号请直接双击运行，不要主动选择“以管理员身份运行”。

## 验证

- 全量自动测试 **467 passed, 10 skipped**（覆盖后端、5E 截获与赛前、完美平台鉴权/IPC/WatchStage/预取、前端 JS 交互与 Windows 打包白名单；10 项跳过均为私有大体积 Demo fixture）。
- GitHub Actions CI 覆盖 `ubuntu-24.04` / `windows-latest` × Python `3.11` / `3.12`，全部通过。
- Windows 发布包通过严格白名单、PowerShell 5.1 语法、固定依赖、8 张地图资源、敏感文件过滤与 ZIP 清单校验，并提供独立 SHA-256 校验文件。
