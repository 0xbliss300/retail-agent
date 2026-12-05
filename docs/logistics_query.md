# 查询本人订单物流

在普通会话中，用户明确指定一笔订单并查询物流时，Harness 直接调用 `get_logistics`。
工具校验订单归属并返回按时间排列的本地模拟轨迹，答复展示承运商、运单号和最新一条轨迹。

## 运行与体验

在项目根目录运行：

```powershell
conda run -n retail-agent python -m scripts.init_db
conda run --no-capture-output -n retail-agent python -m scripts.demo_chat
```

如出现历史对话菜单，选择 `0` 开始新对话，然后分别询问：

```text
ORD-2002 的快递到哪了？
ORD-1001 有物流吗？
查一下 ORD-1002 的物流
我那笔 89 元的订单物流到哪了？我没记住订单号。
```

按默认模拟数据，预期分别为：

1. 返回模拟速递、运单号 `MOCK2002001`、最新轨迹「模拟：快递正在派送」及对应时间。
2. 订单属于当前模拟用户，但暂无物流记录。
3. 当前模拟用户 `USER-001` 无法访问该订单，收到「未找到可查询的订单」。
4. 默认种子数据中，实付 89 元对应 `ORD-2002`，返回 `MOCK2002001` 和模拟轨迹。

承运商、运单号和轨迹均为模拟数据。轨迹时间以工具返回的 UTC ISO 文本展示。
如果已有订单或物流被手动修改，以当前数据库为准；初始化不会重置这些记录。
已有待确认操作恢复后仍等待确认/拒绝；想体验物流查询时可选择新对话。
CLI 和 HTTP 入口仍需现有模型配置来创建客户端。明确物流查询命中后，本轮外部模型请求次数为 0。

### 按金额定位订单

用户提供实付金额时，模型把金额换算成分并调用 `find_orders_by_amount`。SQLite 先按当前用户和实付金额筛选，再分页。工具每页输出至多五笔候选，包含订单号、付款时间及分页信息。

- 第一页只有一笔且没有后续页时，后续物流查询必须使用已匹配的订单号。终端识别到「帮我查 129 元那笔订单的物流」这一类明确请求时，Harness 先保存检查点，再直接调用 `get_logistics`。其他句式由模型发起下一次工具调用，运行时校验订单号。
- 同额订单有多笔时，助手显示编号候选。用户可以提供订单号，或说「查刚才列表第二笔的物流」。序号对应最近展示的候选页。后续候选可用「看更多」查看。
- 第一页没有匹配时，助手请用户核对金额或提供订单号。

真实模型评测命令各自建立临时数据库，覆盖唯一、多笔和零笔匹配。评测从 Trace 核对金额、工具调用顺序和最终查询的订单号。

```powershell
python -m eval.run_eval --llm --case llm_vague_logistics
python -m eval.run_eval --llm --case llm_vague_logistics_multiple
python -m eval.run_eval --llm --case llm_vague_logistics_no_match
```

### 验证候选列表被裁剪后仍能按序号查询

已有数据库可运行 `conda run -n retail-agent python -m app.storage.database` 补齐会话字段。在终端按同一个实付金额查出多笔订单后，可以先问几轮退款或取消政策，再说「查刚才列表第二笔的物流」。重新打开最近 10 分钟内更新过的同一会话也可以继续查询。

下面的离线验收使用临时 SQLite 数据库，准备两笔实付 89 元的订单，展示候选后插入 12 轮政策问答。它会检查列表确实从模型输入中被裁掉，并在恢复会话后验证只查询第二笔 `ORD-2002`，返回运单 `MOCK2002001` 和查询前新增的模拟轨迹。

```powershell
conda run -n retail-agent python -m pytest tests/test_context_trim.py -k restored_logistics_candidates
```

### 在终端验证断点续跑

现有数据库先运行一次 `python -m app.storage.database` 以迁移表结构。下面的离线演示使用单独的 SQLite 文件，会在每次启动时应用迁移。

```powershell
$db = Join-Path ([System.IO.Path]::GetTempPath()) ("retail-task-" + [guid]::NewGuid() + ".db")
python -m scripts.demo_task_resume --db $db --interrupt-after-lookup
```

输入「帮我查 129 元那笔订单的物流」。看到「检查点已提交，模拟进程中断」后，进程以退出码 `75` 结束。在同一个 PowerShell 窗口重启并选择标有「待续跑」的会话。

```powershell
python -m scripts.demo_task_resume --db $db
```

选择会话后，助手直接返回 `ORD-2001` 的运单 `MOCK2001001` 和最新轨迹「模拟：到达分拨中心」。输入 `exit`，再检查工具轨迹。

```powershell
Get-Content -Encoding utf8 "$db.jsonl" |
    ForEach-Object { $_ | ConvertFrom-Json } |
    Where-Object { $_.event -eq 'tool.call' } |
    Format-Table run_id, tool, attempts, order_id
```

同一个 `run_id` 下应有一次 `find_orders_by_amount` 和一次 `get_logistics`。最终回复和检查点清除在同一事务内提交，再打开会话只会加载历史。检查点沿用会话的 10 分钟恢复期限，当前只覆盖终端中命中唯一订单的明确金额物流查询。

## 新增代码的作用

```text
明确物流请求 → Harness 从用户原话提取订单号并调用 get_logistics
         → ToolExecutor 校验参数并注入当前用户
         → Tools 转发到 Service
         → Service 检查订单归属
         → Repository 查询 SQLite 物流和轨迹
         → Harness 保存配对的工具调用与结果，核对订单号并生成答复
```

| 文件 | 职责 |
| --- | --- |
| `app/storage/database.py` | 增量创建 `shipments` 和 `logistics_events`；组合外键约束物流与订单归属、轨迹与物流归属一致。 |
| `app/storage/seed.py` | 为模拟订单 ORD-2002 加载一份物流和三条轨迹；同一事务写入，已有物流不覆盖或追加。 |
| `scripts/init_db.py` | 编排迁移、订单/退款和物流模拟数据加载。 |
| `app/business/repository.py` | 在一个读取事务中查询物流及轨迹，按用户过滤并按轨迹时间排序。 |
| `app/business/service.py` | 区分订单不可访问与本人订单暂无物流记录。 |
| `app/business/tools.py` | 声明模型工具契约，参数只有 order_id，并转发 Service。 |
| `app/harness/tool_executor.py` | 拒绝非法参数和额外身份字段，从可信上下文注入 user_id。 |
| `app/agent/logistics_intent.py` | 匹配单笔订单的明确物流句式。 |
| `app/harness/runtime.py` | 复用工具预算执行查询，根据同一订单的工具结果生成普通和流式答复。 |
| `app/agent/prompts.py` | 指导模型选择物流工具、追问订单号、说明模拟来源并按真实查询结果回答。 |
| `tests/test_logistics.py` | 验证旧库迁移、数据保留、重复加载、授权、约束、边界、零写入及聊天入口。 |

返回示例：

```json
{
  "ok": true,
  "order_id": "ORD-2002",
  "logistics": {
    "carrier": "模拟速递",
    "tracking_number": "MOCK2002001",
    "events": [
      {"occurred_at": "2026-10-26T03:00:00+00:00", "description": "模拟：快递已揽收"},
      {"occurred_at": "2026-10-27T04:00:00+00:00", "description": "模拟：到达分拨中心"},
      {"occurred_at": "2026-10-28T02:00:00+00:00", "description": "模拟：快递正在派送"}
    ]
  }
}
```

本人订单暂无物流时，`ok=true` 且 `logistics=null`；存在运单但没有轨迹时，`events=[]`。
订单不存在或不属于当前用户，统一返回 `{"ok": false, "error": "ORDER_NOT_FOUND"}`。

## 数据与测试验收

```powershell
conda run -n retail-agent python -m pytest tests/test_logistics.py tests/test_streaming.py
```

测试让模型在被调用时立即报错，并通过真实工具和 SQLite 验证查询结果、订单归属和历史保存。
工具超时、异常或返回的订单号不一致时，答复统一说明本次未能确认物流信息。

重复运行初始化不重复追加模拟轨迹，也不覆盖已有订单、退款、确认、聊天历史和物流修改。
物流工具自身不写数据库；从聊天入口查询后保存聊天历史是既有行为。

本轮范围是一个订单一份物流信息、多条轨迹。尚未实现多包裹、真实物流同步或订阅通知。
