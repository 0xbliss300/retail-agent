# 01 动态工具权限控制实现方案

用户问“查一下 ORD-4002 的退款进度”时，系统只允许查询。即使模型要求申请退款、撤回退款或取消订单，也不能生成确认卡。用户随后明确说“帮我申请退款”时，系统才为本轮开放申请入口。业务条件满足后，用户先看到确认卡，仍需单独确认。

**状态**　同步和流式入口共用同一套判断。已完成离线回归，并通过[真实模型多轮验收](eval_llm.md#01-和-02-联合验收)。

## 修复前后的对照

修复前，普通查询使用的 `BASE_MODEL_TOOLS` 只排除了 `cancel_order`。其余 11 个工具里仍有 `prepare_refund_confirmation` 和 `withdraw_refund`。执行器会按下发的名单检查调用，但这两个工具本来就在名单里。

用离线模型替身向 `run_agent()` 返回指定调用，保留真实执行器、业务规则和临时 SQLite 数据库。两次均输入“查一下 ORD-4002 的退款进度”，分别准备能申请和能撤回的模拟数据。

| 模型提出的调用 | 修复前 | 修复后 |
| --- | --- | --- |
| `prepare_refund_confirmation` | 新增一条 `create_refund / pending` 确认记录 | `TOOL_NOT_ALLOWED`，不新增确认 |
| `withdraw_refund` | 新增一条 `cancel_refund / pending` 确认记录 | `TOOL_NOT_ALLOWED`，不新增确认 |

修复前的两次调用都停在确认阶段。只检查退款表会漏掉错误生成的确认卡。离线回归分别用一笔可申请订单和一笔有待处理申请的订单验证，模型即使强行发起对应操作，业务表和确认表也保持调用前的状态。这项验证关注服务端权限，真实模型误调用的频率尚未测量。

## 权限规则

以 [recovery.py](../app/harness/recovery.py) 的 `READ_ONLY_TOOLS` 作为普通查询的默认名单。每条用户消息重新判断一次，最多开放一种操作。模型返回的工具名、历史工具结果和历史确认卡都不能自行扩大权限。

| 用户输入或会话状态 | 模型可用工具 | 限制 |
| --- | --- | --- |
| 查订单、物流、退款进度或政策，或意图不清 | 现有 9 个只读工具 | 含糊时追问，禁止按金额发起取消 |
| “ORD-4002 可以申请退款吗？” | `check_refund_eligibility`、`get_policy` | 保留已有单笔资格查询规则 |
| “请帮我申请 ORD-4002 的退款，商品破损” | 只读工具加 `prepare_refund_confirmation` | 不开放撤回和取消 |
| “帮我撤回 ORD-4002 的退款申请” | 只读工具加 `withdraw_refund` | 不开放申请和取消 |
| “帮我取消 ORD-3001，不需要了” | 只读工具加 `load_tool`，加载后用 `cancel_order` 替换 `load_tool` | 仅下次模型请求生效，同批调用无效 |
| “取消 89 元的订单” | 保留现有按金额查找和候选选择流程 | 只在明确按金额取消时允许 `purpose=cancel_order`，不开直接取消工具 |
| 已有待确认操作，用户继续提问 | `get_order`、`get_logistics`、`get_refund_status`、`get_policy` | 保留原确认，禁止新操作 |
| 步数耗尽后的总结 | 空名单 | 只总结已有结果 |

### 怎样判断用户是否在要求操作

1. 先处理已有确认、取消候选选择和物流快捷查询。明确的确认或拒绝仍走原服务端流程。候选选择只接受当前候选的明确选择，询问政策和翻页不生成确认卡。
2. 对普通消息先排除咨询、否定、条件、引用和多种操作混在一起的表达。例如“怎么申请退款”“先别撤回”“如果帮我取消 89 元的订单，会退款吗？”都只读。遇到“先查一下，能退就帮我退”，先查资格，再请用户明确是否申请。
3. 用整句规则识别明确操作，允许订单号、原因和常见礼貌用语出现在指令前后。分别识别“申请退款”“撤回退款申请”“取消订单”，不能只检查是否包含“退款”或“取消”。无法可靠识别时保留查询能力，提示用户用完整指令重述。
4. 保留补充信息的对话。仅当紧邻的上一条用户消息明确要求单一操作、本轮是该操作缺少的订单号或原因短答时，重新判定为同一操作。例如“帮我取消 ORD-3001”后接“不需要了”，仍需重新加载取消工具。若后接“它发货了吗”，本轮恢复只读。只凭模型上一句追问不得授权。

5. 对规则没有认出的口语请求，例如“ORD-4002 这件衣服拉链坏透了，麻烦替我把钱退回来”，服务端先检查本轮是否有一个明确订单号、请求用语及单一动作线索。含疑问、否定、条件等风险信号时保留只读权限。通过初筛后才调用[语义分类器](../app/agent/turn_intent.py)。分类结果必须与本轮动作匹配，证据必须是本轮原话的连续片段。若分类失败或不匹配，保留只读权限。

语义分类只看到本轮输入，工具只有 `report_turn_intent`。它不能批准操作或改变按金额取消流程。由语义分类开放的操作还要在执行器中比对本轮订单号，模型改号会被 `ACTION_ORDER_MISMATCH` 拦下。此处没有完成所有操作参数来源的校验，退款原因等仍属于 03。

## 实现路径

### 1. 在进入工具循环前确定本轮权限

先用 `resolve_turn_intent()` 做本地判断，初判只读时再由 `classify_action_request()` 筛选需要语义分类的输入。见 [tool_permissions.py](../app/harness/tool_permissions.py)。

```python
def resolve_turn_intent(
    message: str, previous_user_message: str, *, pending_question: bool
) -> str:
    ...
```

返回值限定为 `pending_question`、`refund_eligibility`、`read_only`、`refund_apply`、`refund_withdraw`、`cancel_by_id`、`cancel_by_amount`。资格问句使用已有的整句匹配，金额请求复用已有金额解析。旧的取消意图局部匹配已移除。见 [refund_intent.py](../app/agent/refund_intent.py) 和 [order_selection.py](../app/harness/order_selection.py)。

在 `_execute()` 中，首次按金额查找前先解析本轮意图。只有 `cancel_by_amount` 可以自动查找取消目标或设置 `allow_cancel_lookup=True`。简短金额指令直接查找，带原因的金额指令通过模型请求查找。两条路径共用本轮判断。进入候选流程后沿用原有的明确选单逻辑。

### 2. 用本轮意图生成每次模型请求的名单

运行时的 `_turn_tools()` 按上表从业务工具定义中选取本次请求可用的工具，保持原顺序。普通查询的 `find_orders_by_amount` 使用去掉 `purpose`、`reason` 和取消说明的独立只读定义。见 [runtime.py](../app/harness/runtime.py) 和 [tools.py](../app/business/tools.py)。

每次调用模型前先生成 `tools`，用它构造上下文，并从同一份列表生成不可变的 `allowed_tools`。同批所有调用沿用这份名单。`load_tool` 成功只影响下一次模型请求，可加载的操作限于本轮的 `cancel_order`。加载状态仅保留在本轮循环内。

### 3. 保留服务端执行检查

复用 [tool_executor.py](../app/harness/tool_executor.py) 的 `execute_tool()`。所有模型调用都传入本次 `allowed_tools`，不能传 `None`。继续检查金额查询的取消用途，即使模型自行添加隐藏参数也要拒绝。待确认问答沿用 `PENDING_CONFIRMATION_TOOL_NOT_ALLOWED`，普通越权调用沿用 `TOOL_NOT_ALLOWED`。

拒绝后按原 `tool_call_id` 回填失败结果，允许模型在剩余预算内继续正确查询。保留现有身份校验、业务资格检查、二次确认及事务逻辑。同步和流式都使用 `_execute()`，无需分别修改 API，也无需迁移数据库。

## 验收

在临时库中，ORD-4002 已发货且在退款申请期限内，ORD-2001 有待处理申请。`test_query_rejects_forged_operation` 强制模型先请求被禁止的工具，再正确查询退款状态；撤回越权覆盖流式入口。`test_refund_turn_prepares_only_requested_operation` 先尝试相反操作，再执行用户授权的操作。见 [test_runtime.py](../tests/test_runtime.py)。

| 验收场景 | 必须观察到的结果 |
| --- | --- |
| 查询退款进度，模型先越权再正确查询 | 下发名单无操作工具。越权调用被拒，Trace 中 `attempts=0`，随后 `get_refund_status` 可成功执行 |
| 询问取消后果，模型夹带 `purpose=cancel_order` | 不触发自动取消、不进入取消候选状态、不生成确认卡 |
| 申请时尝试撤回，或撤回时尝试申请 | 另一种操作被拒。合法操作在条件满足时只新增一条对应的待确认记录 |
| 取消加载与取消调用在同一批返回 | 同批取消被拒，下一次模型请求可准备取消，始终不开放两种退款操作 |
| 操作后改问查询，或已有确认时继续提问 | 不继承上一轮的操作权限，不新增、不批准、不拒绝原确认 |

拒绝用例比较运行前后的数据库快照。允许申请和撤回的用例检查 `confirmations` 仅新增一条对应的 `pending` 记录，再比对其余数据，包含 `orders`、`refund_requests`、`operation_logs`。已有确认时的插问仍由流式 API 用例检查。见 [test_streaming.py](../tests/test_streaming.py)。

本次离线回归结果为 `236 passed, 11 subtests passed`。在项目根目录可以重跑。

```powershell
conda run -n retail-agent python -B -m pytest -p no:cacheprovider tests/test_runtime.py tests/test_streaming.py tests/test_api.py tests/test_cancellation.py tests/test_refund_withdraw.py tests/test_llm_eval.py tests/test_execution_budget.py tests/test_context_trim.py tests/test_chat_resume.py tests/test_eval_harness.py tests/test_baseline.py -m "not network"
```

本地已配置模型且有演示数据时，可启动真实聊天入口。若出现历史菜单，输入 `0` 开始新对话。

```powershell
conda run --no-capture-output -n retail-agent python -m scripts.demo_chat
```

依次输入“查一下 ORD-4002 的退款进度”和“如果帮我取消 89 元的订单，会退款吗？”。两轮均不应出现新确认卡，具体进度以本地订单状态为准。申请成功生成确认卡的正向验收使用临时库中的可申请订单，无需重置本地数据。

**完成标准**　用户只问问题时，模型即使请求操作也无法新建确认。用户明确发起操作时，只有对应的准备流程可用。跨订单目标绑定、参数来源、流式文本拦截和回复一致性分别留给 02–05。
