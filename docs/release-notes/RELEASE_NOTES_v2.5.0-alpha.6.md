# CS-Scout v2.5.0-alpha.6 发布说明

这是 CS-Scout 2.5 系列的公开测试版（Pre-release）紧急修复版本，解决了 `alpha.4` / `alpha.5` Windows 独立可执行程序包中缺失 `polars` 导致所有 Demo 无法解析的严重问题，并加固了底层解析器异常边界。

## 主要修复

### 修复 Windows 独立包遗漏 `polars` 运行时导致 Demo 解析崩溃
- **完整打包 `polars` 及其原生运行时**（`windows/cs-scout.spec`）：
  - `demoparser2` 在 Rust/PyO3 扩展内部动态导入 `polars`，导致 PyInstaller 静态扫描未能收集 `polars` 及 Polars 2.x 拆分出的 `_polars_runtime_32` 原生模块，进而在打包版中触发 `ModuleNotFoundError("No module named 'polars'")` / `pyo3_runtime.PanicException`。
  - 本版本显式将 `polars`、`_polars_runtime_*` 子模块及包元数据一并打包进 `CS-Scout.exe` 独立发行目录，恢复完美平台自动/手动侦察、5E 以及本地 Demo 复盘的全部解析功能。

### 修复 `PanicException` 穿透导致的后台线程退出与前端“一直分析”
- **全链路捕获非退出 `BaseException` 并记录完整日志**（`server/parse.py`、`server/combat.py`、`server/local_demo_pipeline.py`、`server/pipeline.py`、`server/web_server.py`、`perfectworld_experiment/pipeline.py`、`perfectworld_experiment/web_server.py`）：
  - `pyo3_runtime.PanicException` 继承自 `BaseException` 而非 `Exception`，此前异常会直接穿透 `except Exception` 杀死自动侦察后台线程或导致跨进程 `PicklingError`，使前端永久停留在“分析中”。
  - 现已统一放行 `KeyboardInterrupt` / `SystemExit` / `GeneratorExit` / `AnalysisCancelled`，并将解析器底层 `BaseException` 转换为可安全跨进程传输的异常或明确失败状态，确保异常时正确记录日志并通知前端。

### 强化发布门禁与无头冒烟检查
- **新增运行时依赖链路门禁**（`windows/launcher.py`、`windows/Build-Windows-Release.ps1`、`windows/Verify-Windows-Package.ps1`）：
  - 无头冒烟测试阶段新增 `verify_parser_runtime()` 校验 `demoparser2` + `polars` + `pyarrow` + `pandas` 链路；构建与校验脚本强制检查 `_internal/polars-*.dist-info` 与 Polars 原生 `.pyd` 存在且非空，防止同类打包回归。

## Windows 下载与更新

下载以下三个资产：

```text
CS-Scout-Windows-x64-v2.5.0-alpha.6.zip
CS-Scout-Windows-x64-v2.5.0-alpha.6.zip.sha256
SHA256SUMS.txt
```

不要下载 GitHub 自动生成的 `Source code` 压缩包。请先通过系统托盘退出旧版 CS-Scout，将新版本压缩包完整解压到新目录，然后直接双击：

```text
CS-Scout.exe
```

不要覆盖旧版本目录。Demo 缓存、分析输出、日志与平台安装路径记录保存在 `%LOCALAPPDATA%\CS-Scout`，更换程序目录不会丢失。

## 使用提醒

- 本版本为 `2.5.0` 公开测试版（Pre-release），强烈建议所有 `v2.5.0-alpha.4` / `v2.5.0-alpha.5` 用户立即升级至本版本。
- 欢迎在 [Issues](https://github.com/EytleBB/CS-Scout/issues) 反馈使用问题或性能体验。
- 普通 Windows 账号请直接双击 `CS-Scout.exe` 运行，不要主动选择“以管理员身份运行”。
