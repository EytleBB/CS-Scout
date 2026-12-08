# CS-Scout v2.5.0-alpha.5 发布说明

这是 CS-Scout 2.5 系列的公开测试版（Pre-release），重点聚焦**解析性能优化、内存与磁盘开销削减，以及缓解 CS2 游戏内（尤其是手枪局）分析时的帧时间卡顿**。

## 主要更新

### 解析引擎提速与内存大幅降低
- **合并 `demoparser2` Tick 扫描通道**（`server/parse.py`、`server/combat.py`）：
  - 单次解析流程将回合经济分类、位置采样、窗口前死亡坐标与最终计分板合并到同一轮 `parse_ticks` 扫描并复用缓存结果，显著减少重复解压与扫描开销。
  - 修复多人共享 Demo 解析（`parse_demo_multi`）中重复按玩家循环调用位置采样的问题，同局多名对手真正共享一次解析结果。
  - 提前过滤回合分类 Tick 与投掷物空背包行，避免在大体积 Demo 上拷贝与转换冗余行数据，单 Demo 多人峰值内存由约 804 MB 降至约 606 MB。
- **事件驱动的 AWP 持有率统计**：
  - 优先结合冻结结束点 `inventory` 与局内 `item_pickup` / `item_equip` 事件统计 AWP 持有回合，替代全回合密集轮询 `inventory`，大幅降低内存分配与解析耗时（缺少相关事件时自动回退至兼容采样逻辑）。

### 降低前台游戏卡顿与磁盘突发 I/O
- **解析子进程自动降级为低优先级**（`server/pipeline.py`、`perfectworld_experiment/pipeline.py`）：
  - 5E 与完美平台的多进程解析 Worker 在 Windows 下自动设置为 `BELOW_NORMAL_PRIORITY_CLASS`（使用 64 位安全 Win32 `HANDLE` 签名），在保持多核吞吐的同时让调度器优先保障 `cs2.exe` 主线程，显著缓解手枪局期间的帧时间抖动与微卡顿。
- **收敛并发下载与解压磁盘抖动**（`server/config.py`、`server/api_client.py`、`server/pipeline.py`、`perfectworld_experiment/demo_io.py`）：
  - 将默认并发下载线程从最高 12 调整为 `4–6`，并对 ZIP/BZ2 解压增加并发信号量（默认并发 `2`，可通过 `CS_SCOUT_EXTRACT_CONCURRENCY` 配置），避免多文件同时解压与安全软件扫描争抢磁盘 I/O。
  - 增大流式下载缓冲区至 256 KB，移除临时 ZIP 文件落地前的强制 `os.fsync()`；缓存 Gate 详情已返回的权威 `demo_url`，跳过重复拉取。
- **完美平台共享 Demo 合并解析**（`perfectworld_experiment/pipeline.py`）：
  - 完美平台 `run_roster` 按唯一 `.dem` 文件去重分组，对同局共享的 Demo 仅执行一次多目标解析与战绩提取，并同步应用内存感知的默认解析进程数上限。

### 浏览器回放渲染优化
- **节流与离屏预烘焙阴影**（`server/static/app.js`、`server/static/replay.js`）：
  - 回放动画帧率节流至 ~45 FPS，页面隐藏或暂停时完全停止重绘；雷达加载完成与切回前台时立即补绘一帧。
  - 将投掷物图标与落地效果的 `shadowBlur` 预烘焙至离屏 Canvas 缓存，避免每帧实时软件高斯模糊；路径插值与速度计算改用单调序列缓存与二分查找（`O(log N)`）。

## Windows 下载与更新

下载以下三个资产：

```text
CS-Scout-Windows-x64-v2.5.0-alpha.5.zip
CS-Scout-Windows-x64-v2.5.0-alpha.5.zip.sha256
SHA256SUMS.txt
```

不要下载 GitHub 自动生成的 `Source code` 压缩包。请先通过系统托盘退出旧版 CS-Scout，将新版本压缩包完整解压到新目录，然后直接双击：

```text
CS-Scout.exe
```

不要覆盖旧版本目录。Demo 缓存、分析输出、日志与平台安装路径记录保存在 `%LOCALAPPDATA%\CS-Scout`，更换程序目录不会丢失。

## 使用提醒

- 本版本为 `2.5.0` 公开测试版（Pre-release），欢迎在 [Issues](https://github.com/EytleBB/CS-Scout/issues) 反馈使用问题或性能体验。
- 普通 Windows 账号请直接双击 `CS-Scout.exe` 运行，不要主动选择“以管理员身份运行”。
- 如需手动微调并发解压数或解析进程数，可通过环境变量 `CS_SCOUT_EXTRACT_CONCURRENCY`、`CS_SCOUT_FAST_PARSE_WORKERS` 控制。
