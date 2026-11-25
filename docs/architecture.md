# Desktop Monitor 架构方案

Desktop Monitor 把用户显式启动的一段 Windows 桌面操作整理为活动时间线和带截图证据的报告。系统由 Monitor Server、Monitor Client 和独立的 Desktop MCP 三个进程组成。首版用 Python 实现客户端与服务端，以一台 Windows 设备、一个客户端、一段活动会话为验证范围。

采样策略、消息样例、模型提示词与输出契约见[处理细节](processing.md)。

## 三部分的依赖

```mermaid
flowchart LR
    subgraph Device["Windows 设备"]
        User["用户启动或停止采集"]
        subgraph Client["Monitor Client"]
            Session["会话与本地采集范围"]
            Events["Windows 被动事件源"]
            MCPClient["MCP Client"]
            Process["事件归一化、截图关联、摘要与证据选择"]
            Outbox["发送队列"]
        end
        subgraph MCP["Desktop MCP"]
            Tools["工具发现 · 即时截图 · 历史帧查询"]
            Capture["Windows 采集与有界帧缓冲"]
        end
        User --> Session
        Session --> Events
        Session --> MCPClient
        Events --> Process
        MCPClient <-->|"stdio"| Tools
        Tools --> Capture
        MCPClient -->|"PNG 和采集元数据"| Process
        Process --> Outbox
    end
    subgraph Server["Monitor Server"]
        Ingress["会话、接收与证据存储"]
        Analysis["分批初判、按需视觉复核、工作记忆"]
        Report["分段汇总与最终报告"]
        Gateway["模型网关"]
        Ingress --> Analysis --> Report
        Analysis --> Gateway
        Report --> Gateway
    end
    Outbox -->|"WebSocket · 活动摘要"| Ingress
    Outbox -->|"HTTP PUT · 按需提交证据图"| Ingress
    Ingress -->|"WebSocket · ACK、状态、证据请求"| Session
    Gateway <-->|"结构化模型请求"| Model["LLM 或 VLM"]
    Report -->|"JSON · Markdown"| Output["可阅读报告与证据引用"]
```

**采集分工。** Client 启动本机 Desktop MCP 子进程，通过 `initialize` 和 `tools/list` 确认屏幕信息与历史帧能力。Desktop MCP 新增采集会话、短帧缓冲和按时间查询。用户实际做了哪些操作，仍由 Client 的 `event_source.py` 获取。Client 负责筛选要保留的证据，Server 负责按需请求证据。

**传输分工。** Server 用 FastAPI 承载 WebSocket 和 HTTP。WS 传会话状态、摘要、确认和按需证据请求。HTTP 上传受限的证据图并读取报告。证据和活动通过 ID 关联，上传图片慢时，摘要仍能继续提交。开发模式服务绑定回环地址。部署到另一台机器时使用 HTTPS／WSS，并对连接、会话证据和报告做同一套身份校验。 [FastAPI WebSocket 文档](https://fastapi.tiangolo.com/advanced/websockets/)

## 客户端采集与前处理

1. **明确采集范围。** 用户启动会话后默认连续采集 Windows 主屏。应用窗口用于记录上下文和分组。指定 `--window` 时才限定到主屏内的该窗口。输入只保留动作类别、滚动和有限的快捷键语义，普通文本只记录「发生文本输入」。无法可靠匹配的图标记为缺失。
2. **连续采集、按动作取帧。** 用户启动采集后，Desktop MCP 在目标范围内持续维护有界帧缓冲。Client 用原始鼠标按下时间查最近前帧。已识别的密集点击组只在首尾保留候选图，其他普通图片也受限额约束。通过采集范围和时序校验后，只把有用的图保留为候选证据。无合格前帧时标记缺失。
3. **生成可传输的摘要。** 原始事件归一为 `click`、`scroll`、`shortcut`、`text_input`、`window_change` 等步骤。连续同类操作可合并，保留来源步骤 ID、次数及时间范围。按大小、时间、上下文切换或停止条件形成 `activity.digest`。这是确定性的客户端前处理。
4. **登记候选证据。** 候选图按容量和字节预算留在设备本地。摘要只带 `evidence_id`、时相和来源时间。服务端因视觉复核或报告引用请求图时，客户端才上传对应候选。相同图片内容可以共用存储，活动和帧的时序关系分别保存。

### 长时间无输入

- Client 用单调时钟记录目标窗口内最后一次有效输入。连续 60 秒无有效输入时发送首条 `idle_step`，持续空闲时每 60 秒更新一次。每条记录携带空闲起点、本次新增区间和累计时长。两个 60 秒区间代表共 120 秒空闲，累计值仅供展示。恢复操作、离开采集范围或停止时补齐已打开空闲区间的尾段。
- 首个空闲区间可按证据预算留一张代表图。后续空闲更新发送区间元数据。恢复操作时，如果没有足够近且同上下文的前帧，就标记前帧缺失。窗口离开采集范围、事件源失联和丢包是覆盖缺口，按独立状态处理。
- Server 把同一上下文中连续的空闲区间合并。普通纯空闲批次直接记录为被动观察，无需 LLM 请求。若出现新的可见证据，或已有疑点需要核验，则可纳入后续批次。报告只陈述「期间无有效输入」和可见状态，行为意图与风险结论由有效证据支持。

### 短时间密集输入

| 层级 | 首版规则 | 保留的信息 |
| --- | --- | --- |
| 原始事件 → 动作 | 同方向滚轮事件在同一目标区域内合并，初始间隔阈值 1 秒。输入连按归为 `text_input`。普通鼠标移动仅在构成拖拽时参与动作识别。 | 来源步骤范围、起止时间、次数、滚动方向和距离。文本只保留输入类别与次数。 |
| 动作 → 摘要 | 同一窗口、同一已知目标、同类动作在短间隔内连续出现时可压缩为一条活动，保留首尾或带证据的代表动作。目标无法确认时保留独立点击。 | 时间顺序、上下文、来源 ID 和证据来源。切换窗口或目标、滚动反向、快捷键及可识别的关键操作会切断合并。 |
| 摘要 → 模型输入 | 先保留有证据的关键动作，再在预算内提交计数和代表样本。若仍超预算，分批处理。 | 代表图标明原始步骤和采集时间。队列溢出或数据丢失记录为覆盖缺口，与正常聚合分别计数。 |

60 秒和 1 秒是首版的可配置初始值。用可控时钟测试区间合并、恢复及停采，用合成滚轮和点击轨迹验证高频压缩、边界保留以及来源追溯。

## 服务器处理与报告

```mermaid
flowchart TB
    A["活动摘要与证据"] --> I["入口校验<br/>版本、序号、去重、落盘"]
    I --> B["分析批次<br/>按大小、等待时间或结束条件切批"]
    I --> E["证据索引与缓存<br/>缺图时向 Client 请求"]
    B --> T["文本初判<br/>活动事实、疑点、证据引用"]
    M["有界工作记忆"] --> T
    T --> Q{"需要视觉核验？"}
    Q -->|"需要且有证据"| V["VLM 核验候选图"]
    E --> V
    Q -->|"可直接归档"| R["批次结果与覆盖状态"]
    Q -->|"需要但缺证据"| R
    V --> R
    R --> M
    R --> S["分段报告<br/>按时间整理活动与已核实风险"]
    S --> F["最终报告<br/>校验证据引用并渲染 JSON 和 Markdown"]
    E --> S
```

**网络包和分析批次独立。** Client 按上下文、包大小与等待时间发包。Server 按代表活动数、文本长度、等待时间和结束边界切分析批次，再按最小调用间隔与会话预算调度，因此一个分析批次可以跨多个网络包。接收处理先落盘再确认，LLM 在每个会话的独立 worker 中依序处理，WS 接收无需等模型返回。

**LLM 请求收在统一网关。** `llm.py` 通过 OpenAI 兼容的 Chat Completions 调用 DeepSeek，封装文本、带图请求、结构化输出校验、超时、有限重试和调用预算。分析模块决定何时初判、何时请求视觉复核。模型输出使用活动 ID 和证据 ID，代码校验这些 ID 属于当前会话。报告模型消费批次事实与分段结果，最终由程序渲染。测试用固定模型响应，真机演示在服务端用环境变量配置模型。 [DeepSeek 接入文档](https://api-docs.deepseek.com/zh-cn/)

**工作记忆与报告证据分开。** 初判读取近期批次摘要和少量历史概述。分段先保存文字结果，再仅为入选的报告条目补齐附件。报告沿用审查时段、整体风险等级、会话信息、总体摘要、异常发现和带附件的操作明细。视觉复核与报告共用同一证据解析器和已上传缓存。跨批疑点跟踪和深度分析可在初判之后独立扩展。

**失败也是会话状态。** 每个批次记录分析结果、缺图或失败状态。模型失败时保留已接收数据，最终报告可先渲染已确认活动，并在结构化元数据里留出覆盖状态。不能把缺失数据推断为业务风险或全程正常。

## 会话与接口

| 方向 | 首版接口 | 作用 |
| --- | --- | --- |
| Client → Desktop MCP | stdio `initialize`、`tools/list`、`tools/call` | 发现 `list_displays` 和新增的 `capture_start`、`capture_get_before`、`capture_stop`。 |
| Client ↔ Server | WS `/ws/monitor` | 会话启停、`activity.digest`、`activity.ack`、`evidence.request`、`evidence.unavailable`、`evidence.release`、`report.ready`。 |
| Client → Server | HTTP `PUT /sessions/{id}/evidence/{evidence_id}` | 上传经裁切的图片。同一 ID 重传相同内容可安全重试。 |
| 报告读端 → Server | HTTP `GET /sessions/{id}/report`、`GET /sessions/{id}/report.md`、`GET /sessions/{id}/evidence/{evidence_id}` | 获取结构化报告、Markdown 和报告引用的证据图。 |

- `capture.start` 由客户端在用户确认后发送，带客户端生成的 `capture_id` 与协议版本。服务端在 `capture.started` 中返回会话 ID、状态和最高已确认序号。重连用原 `capture_id` 继续同一会话。
- 摘要序列从 1 开始。服务端以 `(session_id, seq)` 去重，提交存储后确认最高连续序号。短时断线期间保留有界待发队列，重连从已确认位置回放。
- 默认没有预设录制时长，用户在录制终端用 Ctrl+C 停采，也可以显式指定结束时间。停止时 Client 补发尾包，确认后发送 `capture.finished(last_seq)`。Client 在结算窗口继续接收证据请求，直到 `report.ready` 或到达截止时间。Server 处理尾批、保存文本，再为选中的报告条目解析图片引用。超时或断线时用已有证据渲染，并记录覆盖状态。分段结算后可释放已用完的本地候选图。重复停止返回已有终态。
- 首版用服务端 SQLite 持久化会话、批次、报告和已请求的证据图。客户端待发队列只保留在运行中的进程。进程退出后可对已收到数据生成部分报告。

## 计划目录

```text
desktop-monitor/
├── README.md
├── pyproject.toml
├── src/desktop_monitor/
│   ├── protocol.py              # 消息 schema 和报告引用类型
│   ├── client/
│   │   ├── session.py           # 启停、MCP 与 WS 生命周期
│   │   ├── event_source.py      # Windows 被动事件和采集范围
│   │   ├── mcp_capture.py       # 工具发现与截图调用
│   │   ├── preprocess.py       # 归一化、帧匹配、摘要与证据筛选
│   │   └── transport.py        # 上传、ACK、重连与续传
│   └── server/
│       ├── api.py              # WebSocket 与 HTTP
│       ├── session.py          # 接收、队列、批次与结束结算
│       ├── analysis.py         # 初判、视觉复核与工作记忆
│       ├── llm.py              # 模型网关和输出校验
│       ├── storage.py          # SQLite 和证据图片
│       └── report.py           # 分段汇总、引用校验与渲染
└── tests/
    └── fixtures/                # 合成事件、截图和模型响应
```

## 首版实现与验收顺序

1. **先通链路。** 合成活动 → WS → Server 批处理 → 固定模型响应 → Markdown／JSON。用重复包、断连重发和结束尾包验证状态机。
2. **接 Windows 设备。** 为 Desktop MCP 增加有界帧缓冲，在 Client 接入限定窗口的事件源。验证最近前帧、帧淘汰、跨上下文拒绝和图片延迟上传。
3. **接真实模型。** 用一个独立演示窗口完成点击、滚动和输入，得到带时间线与证据的报告。分别模拟模型超时和证据丢失，确认报告的已确认内容仍可阅读。
