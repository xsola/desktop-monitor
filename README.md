# Desktop Monitor

Desktop Monitor 将用户主动录制的 Windows 桌面操作按应用和任务归并，以录制地当地时间生成带截图的 Markdown 报告，并将详细活动导出为 JSON。客户端将候选图暂存本地，仅在服务端需要视觉核验时上传。

## 录制 Windows 主屏并用 DeepSeek 生成报告

需要 Windows、Python 3.11+ 和 [Desktop MCP](https://github.com/xsola/desktop-mcp)。下面的命令会安装已验证兼容的 `v0.3.0`，需要 Git。两个 PowerShell 终端都使用同一个 Python 环境。

### 1. 终端 A：安装依赖并启动服务端

在 `desktop-monitor` 目录运行。服务端会从本目录的 `.env` 读取 `DEEPSEEK_API_KEY`。已有配置可直接复用，首次配置可将 [`.env.example`](.env.example) 复制为 `.env` 后填入密钥。

```powershell
python -m pip install -r requirements.txt "desktop-mcp @ git+https://github.com/xsola/desktop-mcp.git@v0.3.0"
python run_monitor.py serve
```

看到服务监听 `http://127.0.0.1:8765` 后，保持终端 A 运行。

### 2. 终端 B：开始录制

另开一个 PowerShell，进入同一个 `desktop-monitor` 目录，再运行下面的命令。Monitor 会自动启动 Desktop MCP 子进程。

```powershell
python run_monitor.py record
```

看到 `Recording the primary display until Ctrl+C.` 后，可以切换到主屏上的应用并正常操作。录制会持续到手动停止。需要自动停止时，使用 `python run_monitor.py record --duration 60`。

### 3. 终端 B：停止录制并打开报告

回到终端 B，按一次 `Ctrl+C`。保持终端 A 运行，等终端 B 打印报告路径并返回命令提示符，再打开报告。

```powershell
Invoke-Item .\outputs\report.md
```

报告默认写到终端 B 当前目录下的 `outputs/report.md`。也可以用编辑器打开，支持 Markdown 预览的编辑器可以直接查看内嵌截图。同目录有 `report.json`，有截图时会写入 `report.evidence/`。可用 `record --output outputs/my-session.md` 给每次录制单独命名。报告导出后，可以在终端 A 按 `Ctrl+C` 关闭服务端。

服务端会向 DeepSeek 发送活动摘要，并在视觉复核启用时发送选中的截图。使用纯文本模型时，在 `.env` 中设置 `MONITOR_VISION_ENABLED=false`。

## 离线演示（合成数据）

只想看报告时，在终端 A 安装 Monitor 的依赖并启动离线服务端。这条路径无需 Windows 桌面或 Desktop MCP。

```powershell
python -m pip install -r requirements.txt
python run_monitor.py serve --demo
```

在终端 B 的 `desktop-monitor` 目录运行以下命令。合成会话会自动结束并导出报告。

```powershell
python run_monitor.py demo --output outputs/demo.md
Invoke-Item .\outputs\demo.md
```

## 常用录制选项

| 用途 | 命令 |
| --- | --- |
| 录制单个窗口 | 先运行 `python run_monitor.py windows`，再运行 `python run_monitor.py record --window 123456`，将数字换成输出的窗口句柄。 |
| 切换采集帧率 | `python run_monitor.py record --fps 8`。省略时使用 Desktop MCP 配置。 |
| MCP 在其他目录 | `python run_monitor.py record --mcp-script "D:\path\to\desktop-mcp\run_mcp.py"`。 |

同时开发两个项目时，可将两个源码目录放在同一级，并在同一个 Python 环境中安装两套依赖（`python -m pip install -r requirements.txt -r ..\desktop-mcp\requirements.txt`）。Monitor 会优先采用发现的源码入口。

## 架构

```mermaid
flowchart LR
    Desktop["Windows 主屏"] -->|"操作事件"| Client["Monitor Client"]
    Desktop -->|"屏幕帧"| MCP["Desktop MCP"]
    MCP <-->|"stdio · 按时间取帧"| Client
    Client <-->|"WebSocket · 活动摘要、证据请求"| Server["Monitor Server"]
    Client -->|"HTTP · 按需上传截图"| Server
    Server <-->|"分批分析"| Model["离线模型或 DeepSeek"]
    Server --> Report["Markdown / JSON 报告与截图"]
```

证据图尺寸和压缩质量可在 [config.toml](config.toml) 中调整。更多细节见 [系统架构](docs/architecture.md) 和 [处理流程](docs/processing.md)。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
