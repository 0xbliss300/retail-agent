# RetailOps Agent

RetailOps Agent 是一个电商售后 Agent。用户可以通过自然语言查询自己的订单、物流和退款进度，也可以发起取消订单、提交退款申请或撤回申请。服务端负责校验用户身份、业务规则与操作确认，并将结果保存到 SQLite。

项目使用 Python 3.11、FastAPI、SQLite 和 React + Vite，模型通过支持工具调用的 OpenAI 兼容接口接入。订单、物流和资金流水均为本地模拟数据。

## 功能

| 场景 | 当前支持 |
| --- | --- |
| 账号和工作台 | 使用预置账号登录，查看本人订单、物流时间线、退款列表和售后政策 |
| 售后对话 | 流式输出，支持多轮追问、分页和最近订单指代。对话快照保存在 SQLite 中 |
| 按金额找单 | 忘记订单号时，可按实付金额定位订单并查询物流或发起取消。匹配多笔时先请用户选单 |
| 取消订单 | 根据订单状态和付款时间预检，经用户确认后执行。已付款订单取消时一并记录模拟退款流水 |
| 退款申请 | 查询单笔或多笔订单的退款资格，提交全额退款申请并查看处理进度 |
| 撤回与结算 | 可在对话或退款详情页确认撤回待处理申请。模拟退款结算由内部脚本执行 |
| 断线恢复 | 查询操作仍待确认还是已执行。网页可恢复取消确认卡或展示已保存的取消结果 |

等待取消确认时仍可查询另一笔订单的物流和取消资格。若「这笔」可能指待确认订单，也可能指刚查过的订单，Agent 会先请用户澄清，原确认卡继续绑定原订单。

## 快速开始

### 1. 获取代码并安装依赖

需要 Python 3.11 和 Node.js 20 或 22。在 Python 3.11 环境中执行以下命令。

```bash
git clone https://github.com/0xbliss300/retail-agent.git
cd retail-agent
python -m pip install -e ".[dev]"
npm --prefix frontend ci
```

### 2. 配置模型

在仓库根目录新建 `.env`，填入模型服务商的配置。

```dotenv
LLM_BASE_URL=https://your-provider.example/v1
LLM_API_KEY=your-api-key
LLM_MODEL=your-model-name
```

聊天接口和真实模型评测需要这三项。订单页面、退款页面、离线评测和下文的断线恢复演示可独立运行。

### 3. 初始化数据库并启动服务

在第一个终端运行后端。

```bash
python -m scripts.init_db
python -m uvicorn app.main:app --reload --port 8000
```

初始化会在 `data/retail.db` 创建或迁移表，并加载预置账号和模拟业务数据。重复初始化会保留已有订单的状态与时间。体验写操作时，订单仍需满足当前的状态和时间窗口。

在第二个终端从仓库根目录启动前端。

```bash
npm --prefix frontend run dev
```

打开 [工作台](http://127.0.0.1:5173)。Vite 会将 `/api` 请求转发到 8000 端口。也可以先运行 `npm --prefix frontend run build`，再启动后端，由 FastAPI 在 [8000 端口](http://127.0.0.1:8000/) 托管构建后的页面。

### 4. 登录并体验

| 演示邮箱 | 密码 | 本人订单示例 |
| --- | --- | --- |
| `demo@retailops.local` | `demo1234` | `ORD-1001` |
| `demo2@retailops.local` | `demo5678` | `ORD-1002` |

使用第一个账号登录，在售后助手中试试以下请求。

- 「查询我的订单」
- 「查一下 ORD-2002 的物流」
- 「忘记订单号了，帮我查一下实付 89 元的订单物流」
- 「取消 ORD-3001，不需要了」，在确认卡选择确认或拒绝
- 「ORD-4002 商品破损，我要申请退款」，查看资格判断和待确认摘要。首次初始化时，`ORD-4002` 是近期发货的演示订单

### 离线演示取消后断线恢复

该演示会启动独立服务，使用临时 SQLite 和离线模型替身。确认、取消和恢复均走项目接口。

```bash
npm --prefix frontend run build
python -m scripts.demo_cancel_recovery
```

打开 [演示页面](http://127.0.0.1:8765)，用第一个账号登录。发送「取消 ORD-3002，不需要了」并点击确认。终端显示订单已取消并生成一条模拟退款流水后，刷新同一标签页、打开原对话，核对结果卡里的流水号与终端一致。详见[断线恢复演示](docs/recovery_query.md#网页模拟验收)。

## 业务规则与可靠性

- 服务端通过登录会话 Cookie 识别当前账号。订单、退款、确认和对话均按账号隔离。
- 未付款订单可以取消。已付款且未发货的订单需要在付款后 24 小时内取消，成功后订单变为 `canceled`。
- 已发货订单从发货时、已送达订单从签收时起有 7 天申请窗口。申请提交后进入 `pending`，模拟结算后申请变为 `completed`，订单变为 `refunded`。撤回待处理申请会将申请标为 `withdrawn`，订单状态保持原值。
- 取消、提交退款和撤回都需要用户确认。服务端绑定账号、会话、目标订单和操作参数，确认后在写事务内复查业务条件，并提交对应的业务结果和操作记录。对同一笔取消重复批准时，服务端复用已保存的结果。
- 流式和非流式聊天共用手写执行循环。运行时限制执行步数、工具调用和上下文大小，同时保留最近查询的订单号。断线后，`/recover` 只读查询操作状态，返回 `executed`、`awaiting_confirmation` 或 `idle`。

## 架构

```mermaid
flowchart LR
    UI["React 工作台"] --> API["FastAPI"]
    API --> Runtime["Agent 运行时"]
    Runtime <--> Model["OpenAI 兼容模型"]
    Runtime --> Tools["工具校验与确认"]
    Tools --> Service["业务服务"]
    API --> Service
    Service --> DB[("SQLite")]
    Runtime --> Snapshots["会话快照"]
    Snapshots --> DB
```

| 路径 | 职责 |
| --- | --- |
| [frontend/](frontend/) | 登录、流式对话、订单、退款和政策页面 |
| [app/main.py](app/main.py)、[app/auth.py](app/auth.py) | HTTP 接口和账号会话 |
| [app/agent/](app/agent/) | 模型客户端、系统提示词与对话意图识别 |
| [app/harness/](app/harness/) | 执行循环、工具调用校验、上下文、确认和故障恢复 |
| [app/business/](app/business/)、[app/storage/](app/storage/) | 业务规则、授权读写、SQLite 迁移与会话持久化 |
| [app/observability/](app/observability/) | 模型、工具、确认和恢复事件的 JSONL Trace |
| [eval/](eval/)、[baselines/](baselines/)、[tests/](tests/) | 数据库结果判定、对照实验与自动化测试 |

## HTTP API

启动后端后，可打开 [Swagger UI](http://127.0.0.1:8000/docs)。请求和响应字段见 [HTTP API 文档](docs/http_api.md)。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/health` | 查看服务状态与版本 |
| POST | `/auth/login`、`/auth/logout` | 建立或关闭登录会话 |
| GET | `/auth/me` | 查看当前账号 |
| POST | `/chat`、`/chat/stream` | 一次性聊天响应或 SSE 流式响应 |
| POST | `/confirm`、`/recover` | 决定待确认操作，或查询操作处理结果 |
| GET | `/orders`、`/orders/{order_id}` | 分页查询本人订单，读取详情、物流和退款资格 |
| GET | `/refunds`、`/refunds/{refund_id}` | 查询本人退款列表及详情 |
| POST | `/refunds/{refund_id}/withdraw` | 用户在详情页确认后撤回待处理申请 |
| GET | `/policies` | 查询取消、退款和撤回政策 |

<a name="103-确认接口"></a>

### 确认接口

先登录并保存 Cookie。以下示例使用 Bash 和 curl。

```bash
curl --fail-with-body -sS -c cookies.txt http://127.0.0.1:8000/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"demo@retailops.local","password":"demo1234"}'
```

收到聊天响应中的 `pending_action` 后，将响应里的 `session_id`、`thread_id` 和 `pending_action.confirmation_id` 填入请求。批准使用 `approve`，拒绝使用 `reject`。

```bash
curl --fail-with-body -sS -b cookies.txt http://127.0.0.1:8000/confirm \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"<session_id>","thread_id":"<thread_id>","confirmation_id":"<confirmation_id>","decision":"approve"}'
```

## 测试与评测

从仓库根目录执行。单元测试与脚本化评测使用临时 SQLite 和离线模型替身。评测中的 Oracle 根据数据库状态检查订单、退款、确认记录和业务写入次数。

```bash
python -m pytest -m "not network"
python -m eval.run_eval --all
python -m eval.run_eval --case fault_cancel_response_lost
```

配置模型后，可以运行真实模型场景。输出包含模型请求的工具、运行时实际执行的工具、回复检查和数据库判定。

```bash
python -m eval.run_eval --llm --case-prefix llm_vague_logistics
```

B/C 对照使用相同的取消场景，比较带业务规则的基线与完整确认流程。仓库的三条用例中，未确认写入率从 **66.7%** 降至 **0%**。运行命令会更新仓库内的对照报告。

```bash
python -m eval.run_eval --compare
```

详见[离线评测](docs/eval_minimal.md)、[真实模型评测](docs/eval_llm.md)、[故障注入](docs/fault_injection.md)和 [B/C 对照报告](reports/baseline_comparison.md)。

## 更多文档

- [前端与账号隔离](docs/frontend.md)
- [物流查询](docs/logistics_query.md)、[取消订单](docs/cancel_order.md)和[断线恢复](docs/recovery_query.md)
- [退款申请](docs/refund_chat.md)、[撤回申请](docs/refund_withdraw.md)和[内部结算](docs/refund_settlement.md)
- [执行循环](docs/runtime_core.md)、[上下文构建](docs/context_trim.md)和 [Trace 日志](docs/tracing.md)

## 贡献

欢迎提交 Issue。报告问题时请附上复现步骤、预期结果和实际结果。涉及业务规则的改动应同步更新相关文档与测试。

## 许可证

仓库目前保留所有权利。项目用于本地演示和评测，使用模拟业务数据。
