# 前端（React + Vite）

前端位于 `frontend/`，按 `img/slate-blue/` 的低饱和蓝设计稿实现，覆盖登录、售后对话、
我的订单、订单详情与物流、退款申请、退款详情、售后政策，以及退款撤回确认对话框。

## 启动

先初始化演示账号和订单，再启动后端和前端。

```bash
# 终端 1：后端
python -m scripts.init_db
python -m uvicorn app.main:app --reload --port 8000

# 终端 2：前端
cd frontend
npm install
npm run dev
```

访问 `http://127.0.0.1:5173`。开发服务器把 `/api/*` 代理到 `http://127.0.0.1:8000`，
因此前端代码只使用相对路径，不需要配置跨域。

生产构建：

```bash
cd frontend
npm run build
```

构建产物在 `frontend/dist`。后端启动时若检测到该目录，会直接托管页面：
`http://127.0.0.1:8000/` 即为前端，`/assets/*` 为静态资源，其他路径回落到 `index.html`，
接口仍在根路径。未构建时后端行为和以前一致，不会注册页面路由。

开发模式与构建模式的接口前缀不同：开发时前端请求 `/api/*` 由 Vite 代理，
构建后请求根路径。`src/api.js` 用 `import.meta.env.DEV` 自动切换，也可以用
`VITE_API_BASE` 显式覆盖。

## 页面与数据来源

| 路由 | 页面 | 数据来源 |
|---|---|---|
| `/login` | 登录 | `POST /auth/login` 校验账号和密码；工作台通过 `GET /auth/me` 检查会话 |
| `/app` | 售后对话工作台 | `POST /chat/stream`、`POST /chat/stream/resume`、`POST /confirm`、`POST /recover`、`GET /orders/{id}` |
| `/app/orders` | 我的订单 | `GET /orders` |
| `/app/orders/:orderId` | 订单详情与物流 | `GET /orders/{orderId}` |
| `/app/refunds` | 退款申请 | `GET /refunds`（按状态筛选、分页） |
| `/app/refunds/:refundId` | 退款详情与撤回 | `GET /refunds/{refundId}`、`POST /refunds/{refundId}/withdraw` |
| `/app/policies` | 售后政策 | `GET /policies` |

## 两个账号查单

| 邮箱 | 演示密码 | 本人订单示例 | 交叉查询 |
|---|---|---|---|
| `demo@retailops.local` | `demo1234` | `ORD-1001` | `ORD-1002` |
| `demo2@retailops.local` | `demo5678` | `ORD-1002` | `ORD-1001` |

依次登录，在售后助手里发送“查询我的订单”，再尝试查询表中另一账号的订单。本人订单应出现在列表里，交叉查询应返回“未找到该订单”。点击侧栏底部的“退出登录”切换账号。需同时登录时，用两个独立浏览器窗口，例如常规窗口和隐私窗口。

## 已接入的真实能力

- **流式对话**：逐块读取 SSE `token` 事件追加到气泡，`done` 事件落定会话编号、待确认操作与历史保存状态。
- **物流查询断线续跑**：按金额匹配到唯一订单后，网页收到 `checkpoint` 才能恢复。原流中断时，点击原气泡里的「恢复物流查询」继续。续跑编号在当前对话页面的内存里保留，适用于刷新或切换对话前。
- **显式确认**：确认卡片调用 `POST /confirm`，批准或拒绝都走服务端既有校验；模型不再判断用户意图。
- **取消确认断线恢复**：网页在提交前保存 `confirmation_id`。刷新或重开对话时按同一编号查询，
  恢复待确认卡、已取消结果卡，或显示「暂未查到结果」和「重新查询」。参见[模拟验收](recovery_query.md#网页模拟验收)。
- **订单与物流**：订单列表分页、状态标签、物流时间轴以服务端最后一条事件为当前节点。
- **退款资格**：订单详情读取 `refund_eligibility`，不符合条件时展示服务端给出的原因。
- **撤回申请**：对话框确认后调用独立接口，服务端仍按“准备确认 → 写事务内复查申请状态与金额 → 执行”处理，
  不是前端直接改状态。

## 模拟与未实现

- **账号**：本地提供预置账号。自助注册、管理员和商户角色暂未接入。
- **业务数据为模拟数据**：订单、退款、物流均为本地 SQLite 模拟记录，页面保留“示例数据”标注。
- **最近对话**：浏览器只保留当前标签页和账号的记录，退出登录或切换账号时清空。服务端对话仍按登录身份恢复，默认可恢复 10 分钟。
- **订单列表条数与设计稿不同**：列宽、状态标签、分页行为一致，但内容来自真实模拟数据。

## 验收网页物流续跑

按本页「启动」运行后端和前端，用演示账号 A 打开售后工作台。正常发送「帮我查 89 元那笔订单的物流」，默认模拟数据应返回 `ORD-2002` 和运单 `MOCK2002001`。

要稳定模拟断流，可以在浏览器开发者工具的 Console 执行这段代码。它让下一条聊天流在转发完 `checkpoint` 后结束。

```javascript
const originalFetch = window.fetch.bind(window);
window.fetch = async (url, options) => {
  if (!new URL(url, location.href).pathname.endsWith("/chat/stream")) {
    return originalFetch(url, options);
  }
  window.fetch = originalFetch;
  const response = await originalFetch(url, options);
  if (!response.ok || !response.body) return response;

  let buffer = "";
  const stopAtCheckpoint = new TransformStream({
    transform(chunk, controller) {
      buffer += chunk;
      let boundary;
      while ((boundary = buffer.indexOf("\n\n")) >= 0) {
        const event = buffer.slice(0, boundary + 2);
        buffer = buffer.slice(boundary + 2);
        controller.enqueue(event);
        if (event.startsWith("event: checkpoint\n")) {
          controller.terminate();
          return;
        }
      }
    },
    flush(controller) {
      if (buffer) controller.enqueue(buffer);
    },
  });
  const stream = response.body.pipeThrough(new TextDecoderStream())
    .pipeThrough(stopAtCheckpoint).pipeThrough(new TextEncoderStream());
  return new Response(stream, { status: response.status, headers: response.headers });
};
```

再次发送同一句话。看到「恢复物流查询」后点击它，原气泡应显示运单和最新轨迹，输入框恢复可用。在 Network 中核对 `POST /chat/stream/resume` 的三个编号和原 `checkpoint` 事件一致。

## 验收两笔订单交叉查询

已有数据库先运行 `python -m scripts.init_db` 更新会话表。以下用未付款的 `ORD-3001` 做 A，用已发货的 `ORD-2002` 做 B。若 A 已取消，第 1 步换成另一笔仍可取消的本人订单。也可以用新建的临时演示库启动后端，再按本页的启动步骤运行前端。

```powershell
conda run --no-capture-output -n retail-agent python -c "from pathlib import Path; from tempfile import mkdtemp; import runpy, uvicorn; from app.storage import database; database.DB_PATH = Path(mkdtemp(prefix='retail-clarification-')) / 'demo.db'; runpy.run_module('scripts.init_db', run_name='__main__'); uvicorn.run('app.main:app', port=8000)"
```

登录演示账号后，在同一个售后对话中操作。

1. 发送「取消 ORD-3001，不需要了」，等 A 的确认卡出现。
2. 发送「查一下 ORD-2002 的物流」，再问「这笔还能取消吗？」。助手会列出 A 和 B，请你选一笔。
3. 在同一标签页刷新，回到原对话，发送「刚查物流的那笔」。预期回答 B 已发货、不能取消，原确认卡仍指向 A。
4. 发送「确认取消」。预期提示点击 A 的确认卡。点击卡片中的「确认取消订单」后，到订单列表核对 A 已取消、B 仍已发货。

可运行这条流式回归，测试会另外创建临时数据库并核对资格查询实际收到的订单号、确认编号和操作日志。

```powershell
conda run -n retail-agent python -m pytest tests/test_streaming.py -k restores_order_clarification -v
```

## 与设计稿的差异

- 设计稿中的 `rf_demo_01`、`ORD-1003` 等为示意编号，页面展示数据库中的实际编号。
- 订单详情中“物流节点”的当前节点由数据最后一条事件决定，不虚构未发生的签收事件。
- 退款资格由服务端规则计算。现有模拟订单的时间固定在 2026 年 10 月下旬，
  超过 7 天退款窗口后页面会显示“已超过 7 天退款申请期限”；`scripts/init_db.py`
  对已存在的订单只跳过不覆盖，如需演示退款流程，应先准备时间较近的订单数据。

## 目录

```text
frontend/
├── index.html
├── vite.config.js          # /api 代理到 8000
├── public/favicon.svg
└── src/
    ├── api.js              # fetch 封装与 SSE 解析
    ├── format.js           # 金额、时间、状态文案
    ├── storage.js          # 本机会话与最近对话
    ├── styles.css          # 设计令牌与全部页面样式
    ├── components/         # 侧栏、图标、状态标签、分页、确认对话框、消息渲染
    └── pages/              # 登录、工作台、订单、退款、政策
```

## 验证记录

- `npm run build` 通过（Vite 6）。
- 无头 Chrome 逐页截图核对布局：登录、注册、工作台、订单列表、订单详情、退款列表、退款详情、政策、撤回对话框。
- 在数据库副本上验证撤回：状态由 `pending` 变为 `withdrawn`，订单状态不变，重复调用返回 409。
- 端到端验证对话：发送“申请 ORD-2003 退款，商品破损”，收到待确认卡片，选择“暂不申请”后
  卡片消失且回复“已拒绝当前操作，未创建退款申请。”
