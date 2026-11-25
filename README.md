# Desktop Monitor

Desktop Monitor 将用户主动录制的 Windows 应用操作整理为活动时间线和可追溯的 Markdown／JSON 报告。

桌面客户端完成采集与前处理，服务端按批理解活动，并在需要时用截图核验证据。项目提供离线演示和 DeepSeek 模式。

## 系统组成

| 组件 | 职责 |
| --- | --- |
| Monitor Client | 在指定窗口采集操作，压缩密集事件，关联并挑选截图。 |
| Desktop MCP | 本机服务。维护有界帧缓冲，并按用户点击的事件时间返回前帧。真实采集需要带历史帧工具的 0.2.0 版本。 |
| Monitor Server | 接收活动摘要与证据，通过 DeepSeek 分批分析并生成报告。 |

客户端用 WebSocket 发送活动摘要和证据引用。分析或报告需要尚未缓存的图片时，服务端按引用向客户端请求，客户端通过 HTTP 上传。报告保留总体摘要、异常发现和带审查附件的操作明细。

## 快速开始

需要 Python 3.11 或更新版本。真实桌面采集需要 Windows，离线演示可用合成数据运行。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\desktop-monitor.exe serve --demo
```

另开一个终端，在同一项目目录运行：

```powershell
.\.venv\Scripts\desktop-monitor.exe demo
```

报告写到 `outputs/report.md`、`outputs/report.json`，图片在相邻的 `report.evidence` 目录。演示模式用固定模型响应走通 WebSocket、按需传图和报告生成。

### Windows 采集与 DeepSeek

将 `.env.example` 复制到本机 `.env`，为服务端填写 `DEEPSEEK_API_KEY`，再用 `desktop-monitor serve` 启动真实模型。若想先验证 Windows 采集，可以继续使用 `serve --demo`。选图后由服务端发送给配置的模型，`MONITOR_VISION_ENABLED=false` 可停用视觉复核。

```powershell
.\.venv\Scripts\desktop-monitor.exe windows
.\.venv\Scripts\desktop-monitor.exe record --window 123456 --duration 60 --mcp-python ..\desktop-mcp\.venv\Scripts\python.exe
```

把示例窗口句柄换成列表中的值，然后将目标窗口切到前台。Desktop MCP 必须已经装进 `--mcp-python` 指定的 Python。首版针对一个前台、完整落在单个显示器上的窗口。焦点离开、窗口移动或被其他窗口遮挡时，历史候选图可能缺失。报告保留其余活动。服务默认绑定回环地址，跨机器部署需设置 `MONITOR_TOKEN` 并通过 HTTPS／WSS 反向代理。

## 设计与开发

- [系统架构](docs/architecture.md) — 模块图、会话协议、数据流与实现顺序。
- [处理细节](docs/processing.md) — 采样与批次参数、图片处理、模型输入输出和验收用例。
- [环境变量模板](.env.example) — 服务端 DeepSeek 配置。

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\ruff.exe check src tests
```
