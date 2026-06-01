# Kimi MCP Bridge

将 [Kimi Code CLI](https://github.com/MoonshotAI/kimi-cli) 作为 MCP (Model Context Protocol) 工具暴露出来，让 Claude Code 等 MCP 客户端能够以调用工具的方式使用 Kimi 完成子任务。

## 架构

```
┌──────────────┐   MCP / stdio    ┌─────────────────┐   ACP / stdio    ┌──────────────┐
│  MCP Client  │ ◄─────────────── │   Bridge Script  │ ◄─────────────── │   Kimi ACP   │
│ (Claude Code)│    JSON-RPC      │ kimi_acp_bridge  │    JSON-RPC      │  (kimi acp)  │
└──────────────┘                  └─────────────────┘                  └──────────────┘
```

Bridge 同时扮演两个角色：

- **MCP Server** — 面向 Claude Code，在 stdio 上提供 `kimi_chat` 工具
- **ACP Client** — 启动 `kimi acp` 子进程，通过 ACP 协议发送 prompt、流式接收响应

## 为什么需要这个桥接？

Claude Code 原生只能通过 `Agent` 工具启动 Claude 自己的子代理。Kimi CLI 虽然支持 ACP (Agent Communication Protocol) 模式，但 ACP 与 MCP 是两种不同的协议——Claude Code 使用 MCP 连接外部工具，而 Kimi 使用 ACP 对外暴露。

这个桥接脚本将一个 MCP 工具调用翻译成 ACP 的 `new_session` → `prompt` 流程，让 Claude Code 能够像调用普通 MCP 工具一样调用 Kimi。

## 实现细节

### ACP 协议交互

Kimi CLI 在 `kimi acp` 模式下启动一个 ACP server，使用 stdio 传输 JSON-RPC。一次完整的 prompt 调用包含以下步骤：

1. **`initialize`** — 协商协议版本、声明客户端能力
2. **`new_session`** — 创建工作目录下的 ACP session，返回 `session_id`
3. **`prompt`** — 发送 `[TextContentBlock]` 数组和 `session_id`
4. **流式返回** — Kimi 通过 `session_update` 通知流式推送：
   - `AgentThoughtChunk` — 思考过程（本桥接默认丢弃）
   - `AgentMessageChunk` — 实际回复文本
   - `ToolCallStart` / `ToolCallProgress` — 工具调用过程
5. **`PromptResponse`** — 结束信号，包含 `stop_reason`

### ACP Client 实现

`KimiACPClient` 实现了 `acp.Client` 协议接口，关键在于两个方法：

```python
async def session_update(self, session_id, update, **kwargs):
    match update:
        case AgentMessageChunk(content=TextContentBlock(text=text)):
            self.response_chunks.append(text)      # 收集回复文本
        case AgentThoughtChunk(content=TextContentBlock(text=text)):
            self.think_chunks.append(text)          # 收集思考过程（默认丢弃）
        case _:
            pass  # ToolCallStart, ToolCallProgress, PlanUpdate 等

async def request_permission(self, options, session_id, tool_call, **kwargs):
    # Kimi 配置了 default_yolo=true，通常不会请求权限
    # 如果请求了，自动批准第一个选项
    return RequestPermissionResponse(
        outcome=AllowedOutcome(option_id=options[0].option_id)
    )
```

### MCP Server 端

使用 `fastmcp` 库（Kimi CLI 自带）创建 MCP server：

- **Lifespan 管理** — 在 `bridge_lifespan` 中启动 `kimi acp` 子进程，保持连接跨多次工具调用
- **工具注册** — `kimi_chat(prompt: str) -> str`，接收自然语言 prompt，返回 Kimi 的文字回复

### 状态管理

| 全局变量 | 说明 |
|---------|------|
| `_acp_client` | `KimiACPClient` 实例，收集流式回复 |
| `_acp_conn` | `ClientSideConnection`，与 kimi acp 的连接 |
| `_acp_session_id` | ACP session ID，所有 prompt 复用同一个 session |

### 模型

使用 Kimi 的默认模型（配置文件中 `default_model = "kimi-code/kimi-for-coding"`，即 Kimi-k2.6）。

## 使用方式

### 前置条件

1. 安装 [Kimi Code CLI](https://github.com/MoonshotAI/kimi-cli) 并完成登录 (`kimi login`)
2. Python ≥ 3.11（推荐使用 Kimi CLI 自带的 Python 环境）

### 1. 克隆仓库

```bash
git clone https://github.com/yjloong/kimi-mcp-bridge.git
cd kimi-mcp-bridge
```

### 2. 配置 MCP

在项目根目录创建 `.mcp.json`（Claude Code）或在 `claude_desktop_config.json` 中配置：

```json
{
  "mcpServers": {
    "kimi": {
      "command": "python3",
      "args": ["/absolute/path/to/kimi_acp_bridge.py"],
      "transport": "stdio",
      "env": {
        "KIMI_BIN": "/home/yourname/.local/bin/kimi",
        "KIMI_WORK_DIR": "/path/to/your/project"
      }
    }
  }
}
```

**环境变量：**

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `KIMI_BIN` | `kimi` 可执行文件路径 | `kimi`（从 PATH 查找）|
| `KIMI_WORK_DIR` | Kimi ACP 会话的工作目录 | 当前目录 |

> **建议**：如果 Kimi CLI 是通过 `uv tool install` 安装的，使用 Kimi 自带的 Python 可以省去手动安装 `fastmcp` 和 `acp` 依赖：
> ```json
> "command": "/home/yourname/.local/share/uv/tools/kimi-cli/bin/python3"
> ```

### 3. 启动 Claude Code

```bash
claude
```

启动后 Claude Code 会自动加载 `.mcp.json` 中配置的 MCP server。`kimi_chat` 工具将出现在工具列表中。

### 4. 调用 Kimi

在对话中直接说：

> "用 kimi_chat 帮我审查这段代码的安全性"
>
> "调用 Kimi 解释一下这个函数的逻辑"
>
> "让 Kimi 帮我写一个 Python 脚本来..."

Claude 会自动将 prompt 发送给 Kimi，收集回复并整合到对话中。

## 测试

手动发送 MCP JSON-RPC 消息测试桥接：

```bash
echo '{"jsonrpc":"2.0","method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}},"id":1}' | python3 kimi_acp_bridge.py
```

或使用项目中的测试脚本进行更完整的测试：

```bash
# 参考上一节手动测试代码，发送 initialize → tools/list → tools/call
```

## 文件说明

```
kimi-mcp-bridge/
├── kimi_acp_bridge.py      # 核心桥接脚本
├── .mcp.json.example       # MCP 配置模板
├── .gitignore
├── LICENSE                 # MIT
└── README.md               # 本文件
```

## License

MIT
