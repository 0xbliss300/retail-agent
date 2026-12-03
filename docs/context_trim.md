# 上下文构建器

用户先查一笔订单，聊过多轮后再问「刚才查的那笔订单，快递到哪了？」。即使首轮查询已经移出模型窗口，Agent 仍可用会话里保存的最近查询订单号调用 `get_logistics`，获取当前物流。订单归属和物流数据由工具查询。

## 构建一次模型请求

1. 保留系统提示、本轮用户消息、本轮已产生的工具调用和结果。普通对话在系统提示里加入本轮开始时的最近查询订单号，待确认问答在原有操作快照里带上它。用户明确提供订单号时，以本轮提供的为准。指代不清时请用户明确订单号。
2. 按时间倒序加入历史，从最近的用户发言开始，每次保留整个轮次。这样同一批工具调用和结果会一起进入或离开窗口。单条工具结果超出字符上限时，窗口里的副本会标记截断。
3. 裁剪后，预算允许时在系统提示里补充省略说明。本轮必需内容本身超限时，运行时会请用户缩短输入或拆分查询。

SQLite 保存完整的会话消息和最近查询订单号。状态提示仅用于构建模型请求。

## 预算与 Trace

| 配置 | 默认值 | 含义 |
|---|---|---|
| `MAX_CONTEXT_MESSAGES` | 24 | 单次模型调用的消息条数上限，含系统提示 |
| `AGENT_CONTEXT_MAX_BYTES` | 32768 | 可通过 `.env` 或环境变量设置。按序列化后消息和工具定义的 UTF-8 字节数计量 |
| `MAX_TOOL_RESULT_CHARS` | 1200 | 单条工具结果开始截断的字符数 |

默认 Trace 写入 `data/traces.jsonl`。`context.trimmed` 记录裁剪前后消息数、移除的轮次和消息数、截断的结果数、字节用量和上限。`context.budget_exceeded` 记录必需内容超限。字节用量衡量项目发送的输入大小，模型服务按自己的规则计算 token。

## 运行与验收

```powershell
conda run -n retail-agent python -m pytest tests/test_context_trim.py
conda run -n retail-agent python -m scripts.init_db
conda run --no-capture-output -n retail-agent python -m scripts.demo_chat
```

第一条命令用离线模型替身和临时 SQLite 验证首轮订单被裁掉、恢复会话后仍能查到同一笔订单。CLI 使用已配置的模型。新建对话，先查 `ORD-2002` 的订单详情，接着聊十二轮退款政策，期间只询问政策，然后问「刚才查的那笔订单，快递到哪了？」。预期回复包含模拟运单 `MOCK2002001`，同一次运行的 Trace 中有 `context.trimmed` 和针对 `ORD-2002` 的 `get_logistics`。
