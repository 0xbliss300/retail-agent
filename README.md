<p align="center">
  <img src="frontend/public/favicon.svg" alt="RetailOps Agent 图标" width="80" />
</p>

# RetailOps Agent

RetailOps Agent 是一个可在本地运行的电商售后 Agent。

用自然语言查订单、查物流、申请退款或取消订单。模型负责理解请求和选择工具，服务端校验订单归属、售后规则与用户确认，再把结果写入 SQLite。订单、物流与退款流水均为模拟数据。

你可以在[网页工作台](#快速开始)处理售后，在[终端](#使用方式)和 Agent 对话，或通过 [HTTP API](#http-api) 接入自己的客户端。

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

打开 [本地工作台](http://127.0.0.1:8000/)，使用 `demo@retailops.local` 和密码 `demo1234` 登录。先发送「查一下 ORD-2002 的物流」，查看模拟运单和轨迹。也可以用第二个账号 `demo2@retailops.local`（密码 `demo5678`）核对两账号的订单隔离。 [工作台使用说明](docs/frontend.md)

## 使用方式

### 网页与终端

工作台提供流式对话、订单及物流、退款列表和售后政策页面。完成快速开始的配置和数据库初始化后，也可以直接在终端对话。

```bash
python -m scripts.demo_chat
```

终端演示使用第一个演示账号对应的本地模拟身份。

### 查单与售后

- **忘记订单号**。可以问「帮我查一下实付 89 元的订单物流」，也可以按实付金额发起取消。找到多笔时，先从候选中选一笔。 [物流查询](docs/logistics_query.md) · [按金额取消](docs/cancel_order.md#忘了订单号时按实付金额取消)
- **取消订单**。可以试试「取消 ORD-3001，不需要了」。未付款订单可以取消，已付款且未发货的订单需在付款后 24 小时内取消。确认取消已付款订单后，服务端会保存取消结果和一条模拟退款流水。 [取消规则与验收](docs/cancel_order.md)
- **退款与撤回**。可以查退款资格和进度。已发货订单从发货时、已送达订单从签收时起，有 7 天全额退款申请窗口。经确认提交后进入待处理状态，可以在对话或退款详情页撤回。结算由内部脚本执行。 [退款申请](docs/refund_chat.md) · [撤回](docs/refund_withdraw.md) · [模拟结算](docs/refund_settlement.md)

取消卡等待确认时，可以继续查其他订单。如果「这笔」可能指待确认订单，也可能指刚查询的订单，Agent 会先问你指哪一笔。确认卡始终绑定创建时的订单。 [跨订单澄清示例](docs/frontend.md#验收两笔订单交叉查询)

初始化会创建或迁移 `data/retail.db`，已有演示订单沿用原付款和发货时间。用旧数据体验取消或退款时，服务端仍按当前时间判断资格。

## 离线演示

想看取消成功但客户端没收到响应时会发生什么，可以运行独立的演示服务。它使用临时 SQLite 和离线模型替身，取消、确认和恢复走项目现有接口。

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

流式和非流式对话共用同一个执行循环。服务端从登录会话取得账号，在写事务内重新校验业务规则。已执行的取消可以用原确认编号找回结果，重复确认会复用该结果。 [执行循环](docs/runtime_core.md) · [上下文构建](docs/context_trim.md) · [恢复协议](docs/recovery_query.md)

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

从仓库根目录运行离线测试和脚本化评测。评测直接检查 SQLite 中的订单、退款申请和操作记录。

```bash
python -m pytest -m "not network"
python -m eval.run_eval --all
```

配置模型后，可单独复跑按金额查物流场景。

```bash
python -m eval.run_eval --llm --case-prefix llm_vague_logistics
```

更多开发资料见[离线评测](docs/eval_minimal.md)、[真实模型评测](docs/eval_llm.md)、[故障注入](docs/fault_injection.md)与 [B/C 对照报告](reports/baseline_comparison.md)。

## 贡献

欢迎提交 Issue。报告问题时请附上复现步骤、预期结果和实际结果。

## 许可证

目前保留所有权利。
