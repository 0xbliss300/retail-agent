<p align="center">
  <img src="frontend/public/favicon.svg" alt="RetailOps Agent 图标" width="80" />
</p>

# RetailOps Agent

RetailOps Agent 是一个面向电商售后的执行型 Agent。你可以用自然语言查询订单、物流和退款进度，也可以发起取消订单、提交退款或撤回申请。

模型理解请求并选择工具，服务端校验业务规则、执行已确认的操作，并将结果写入 SQLite。项目内置模拟订单、物流和退款数据，可以在本地跑通从查询到确认、执行和恢复的流程。

你可以在[网页工作台](#快速开始)处理售后，在[终端](#使用方式)和 Agent 对话，或通过 [HTTP API](#http-api) 接入自己的客户端。

## 项目特色

- **用订单数据回答物流问题。** 明确单号的查件请求可以直接调用物流工具，从返回结果提取承运商、运单号和最新轨迹。忘记单号时可以按实付金额查找，遇到同价订单会列出候选供你选择。 [物流查询](docs/logistics_query.md)
- **把查询和确认放在同一段对话里。** 明确询问单笔订单能否退款时，运行时开放只读工具。取消、退款或撤回进入待确认后，记录会绑定当前账号、会话与目标订单。等待确认时可以继续查其他订单，遇到「这笔」指代不明时会请你选定目标。 [跨订单澄清示例](docs/frontend.md#验收两笔订单交叉查询)
- **断线后查回已执行的操作。** 服务端在写事务内复查归属和业务规则，并保存操作结果。确认取消后如果页面断线，可以用原确认编号查回结果。重复确认同一笔取消会返回已保存的结果。 [断线恢复](docs/recovery_query.md)
- **跨轮保留订单线索，逐轮控制执行预算。** 流式与非流式对话共用手写运行时。构建模型上下文时保留最近查询的订单号，派发工具前逐个检查调用次数和截止时间。超时时保留已经取得的结果和生成的确认信息。 [上下文构建](docs/context_trim.md) · [执行预算](docs/execution_budget.md)
- **用工具轨迹和数据库验收。** JSONL Trace 记录模型调用、工具执行、确认和恢复等事件。评测读取 SQLite 核对订单状态、退款流水与写入次数，并可模拟事务提交后响应丢失，检查恢复路径。 [Trace 日志](docs/tracing.md) · [故障注入评测](docs/fault_injection.md)

## 快速开始

需要 Python 3.11 和 Node.js 20 或 22。使用 Python 3.11 环境安装依赖。

```bash
git clone https://github.com/0xbliss300/retail-agent.git
cd retail-agent
python -m pip install -e ".[dev]"
npm --prefix frontend ci
```

要使用聊天功能，在仓库根目录创建 `.env`，填入支持工具调用的 OpenAI 兼容模型配置。

```dotenv
LLM_BASE_URL=https://your-provider.example/v1
LLM_API_KEY=your-api-key
LLM_MODEL=your-model-name
```

初始化演示数据、构建网页并启动服务。

```bash
python -m scripts.init_db
npm --prefix frontend run build
python -m uvicorn app.main:app --port 8000
```

打开 [本地工作台](http://127.0.0.1:8000/)，使用 `demo@retailops.local` 和密码 `demo1234` 登录。发送「查一下 ORD-2002 的物流」，可以看到模拟运单 `MOCK2002001` 和最新轨迹。也可以用第二个账号 `demo2@retailops.local`（密码 `demo5678`）体验本人订单查询。 [工作台使用说明](docs/frontend.md)

## 使用方式

### 网页与终端

工作台提供流式对话、订单及物流、退款列表和售后政策页面。完成快速开始的配置和数据库初始化后，也可以直接在终端对话。

```bash
python -m scripts.demo_chat
```

终端演示使用第一个演示账号对应的本地模拟身份。

### 查单与售后

| 试着发送 | 你会看到 |
| --- | --- |
| 查询我的订单 | 当前账号的订单列表，可以继续翻页或查询详情 |
| 帮我查一下实付 89 元的订单物流 | 匹配订单的物流信息，或供你选择的订单列表 |
| 取消 ORD-3001，不需要了 | 符合规则时显示取消确认卡，确认后返回操作结果 |
| ORD-4002 可以申请退款吗？ | 退款资格和服务端给出的判定依据 |
| ORD-4002 商品破损，我要申请退款 | 符合条件时显示待确认摘要，确认后可跟踪申请进度 |

待处理的申请可以在对话或退款详情页撤回。内部结算脚本用于完成符合条件的模拟退款。 [按金额取消](docs/cancel_order.md#忘了订单号时按实付金额取消) · [退款申请](docs/refund_chat.md) · [撤回申请](docs/refund_withdraw.md) · [模拟结算](docs/refund_settlement.md)

## 离线演示

独立的演示服务可以模拟取消已提交、首次响应丢失的场景。它使用临时 SQLite 和离线模型替身，确认、取消和恢复都由项目的业务接口处理。

```bash
npm --prefix frontend run build
python -m scripts.demo_cancel_recovery
```

打开 [演示工作台](http://127.0.0.1:8765/)，用第一个账号登录。发送「取消 ORD-3002，不需要了」并确认。终端打印模拟退款流水后，在同一标签页刷新并打开原对话。结果卡应显示「已取消」，流水号应与终端一致。 [完整演示步骤](docs/recovery_query.md#网页模拟验收)

## 项目结构

| 模块 | 职责 |
| --- | --- |
| [frontend/](frontend/) | React 网页、流式对话和确认卡片 |
| [app/main.py](app/main.py)、[app/auth.py](app/auth.py) | FastAPI 接口和登录会话 |
| [app/agent/](app/agent/) | 模型客户端、提示词和对话意图识别 |
| [app/harness/](app/harness/) | 手写执行循环、工具校验、上下文裁剪、确认与恢复 |
| [app/business/](app/business/)、[app/storage/](app/storage/) | 业务规则、SQLite 事务与会话快照 |
| [app/observability/](app/observability/) | 记录模型、工具、确认和恢复事件 |
| [eval/](eval/)、[baselines/](baselines/) | 依据数据库状态评测业务结果，比较确认机制的效果 |

## HTTP API

启动后端后可打开 [Swagger UI](http://127.0.0.1:8000/docs)。`/chat` 返回完整回复，`/chat/stream` 通过 SSE 逐段返回。`/confirm` 接收批准或拒绝，`/recover` 只读查询操作状态。订单、退款和政策也有独立接口。 [请求与响应示例](docs/http_api.md)

<a name="103-确认接口"></a>

### 确认接口

使用 Bash 和 curl 登录并保存 Cookie。

```bash
curl --fail-with-body -sS -c cookies.txt http://127.0.0.1:8000/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"demo@retailops.local","password":"demo1234"}'
```

发起取消或退款操作后，从聊天响应取得 `session_id`、`thread_id` 和 `pending_action.confirmation_id`，带同一个 Cookie 提交决定。批准用 `approve`，拒绝用 `reject`。

```bash
curl --fail-with-body -sS -b cookies.txt http://127.0.0.1:8000/confirm \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"<session_id>","thread_id":"<thread_id>","confirmation_id":"<confirmation_id>","decision":"approve"}'
```

## 开发与评测

开发前端时，保持后端运行在 8000 端口，在另一个终端启动 Vite。打开 [开发工作台](http://127.0.0.1:5173/)，页面的 `/api` 请求会代理到后端。

```bash
npm --prefix frontend run dev
```

从仓库根目录运行离线测试和脚本化评测。

```bash
python -m pytest -m "not network"
python -m eval.run_eval --all
```

配置模型后，可以单独复跑按金额查物流的真实模型评测。仓库中的报告记录了单笔匹配、多笔候选和未命中三组用例的工具顺序与判定结果。 [按金额查物流实测报告](reports/logistics-amount-llm/report.md)

```bash
python -m eval.run_eval --llm --case-prefix llm_vague_logistics
```

更多开发资料见[离线评测](docs/eval_minimal.md)、[真实模型评测](docs/eval_llm.md)、[故障注入](docs/fault_injection.md)与 [B/C 对照报告](reports/baseline_comparison.md)。

## 贡献

欢迎提交 Issue。报告问题时请附上复现步骤、预期结果和实际结果。

## 许可证

目前保留所有权利。
