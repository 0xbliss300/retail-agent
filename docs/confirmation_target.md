# 02 跨订单操作目标绑定

用户为 A 发起操作，转去询问 B，再说“确认提交”。系统会显示 A 的订单号、原摘要和确认方式。两笔订单的业务状态都不变，原确认继续等待，截止时间不延长。

## 用户怎样继续

| 原操作 | 未切换订单时可说 | 切换订单后可说 |
| --- | --- | --- |
| 提交退款申请 | 确认提交 | 确认提交 ORD-4002 |
| 取消订单 | 确认取消 | 确认取消 ORD-3001 |
| 撤回退款申请 | 确认撤回 | 确认撤回 ORD-2001 |

表中订单号仅为示例。以原确认卡上的订单号为准。网页也可以直接点击原卡上的确认按钮。若想处理 B，先拒绝 A 的操作，再为 B 重新发起，不能把原确认转给 B。

## 一条请求怎样执行

1. [runtime.py](../app/harness/runtime.py) 根据当前用户、会话和线程读取待确认记录。用户提到其他订单号、明确要求换单，或查询工具实际查到其他订单时，[confirmation.py](../app/harness/confirmation.py) 将该确认的 `requires_order_id` 置为 1。[换单识别](../app/harness/order_selection.py) 也支持“换一笔看看”“看另一笔”“换到第二笔”。即使模型没有调用工具，这些话也会收紧批准条件，不会选定新订单。查回 A、刷新页面或丢失聊天历史都不会清除标记。
2. [confirmation_intent.py](../app/agent/confirmation_intent.py) 整句识别“确认指令 + 单个订单号”。缺少必需的订单号、订单号不匹配或操作不匹配时，运行时直接提示核对。匹配后仍需通过原有的确认意图识别。带问号、条件、多笔订单的复合句不能作为批准。
3. [service.py](../app/business/service.py) 和 [cancellation.py](../app/business/cancellation.py) 在写事务中重新读取同一确认。如果另一个窗口在意图识别期间切换了订单，不带订单号的批准会被拒绝。实际写入使用原确认保存的参数。原有权限、过期、业务规则、幂等校验继续生效。
4. 网页的 `/confirm` 按用户、会话、线程和确认编号读取记录。卡片已经绑定具体操作，继续沿用原流程。明确拒绝操作也沿用原流程。

普通插问不会新建确认。跨订单时会额外保存上述标记，原确认的订单号、参数、有效期和状态保持不变。新建确认默认从 0 开始。

## 模糊指代怎样处理

已有确认且尚未要求指明订单号时，明确的确认、拒绝、换单和常见的操作后果问题优先走原流程。其余插问由 [resolve_order_focus](../app/harness/tool_permissions.py) 调用[语义分类器](../app/agent/turn_intent.py)，只提供原订单号和本轮原话。

| 分类 | 服务端处理 |
| --- | --- |
| `same_order` | 还要核对原话是否有本单或当前业务话题的线索。仅有时间、商品等描述时，仍按不确定处理 |
| `switch_order` | 保存限制并请用户提供新订单号。原确认继续等待，不会转移到新订单 |
| `uncertain` 或分类失败 | 保存限制，保留只读问答，提示模型先问清所指订单 |

分类器不能清除已有标记，不能批准或拒绝原操作。真实模型仍可能误判，尤其是同时出现原操作和其他商品的模糊描述。遇到歧义时，最可靠的做法是使用明确的订单号或原确认卡。可运行[联合联网验收](eval_llm.md#01-和-02-联合验收)。

## 数据库升级

[database.py](../app/storage/database.py) 中的 `migrate_confirmation_target()` 在旧表迁移后执行，按列是否存在判断能否跳过。旧的待确认记录若在同一会话中已查到其他订单，则补上标记。旧历史只能依据当时保存的最近查询订单恢复。

其他环境首次升级时，在项目根目录运行以下命令。该入口只运行数据库初始化和迁移，不会清空已有订单。

```powershell
conda run -n retail-agent python -m app.storage.database
```

## 离线验收

```powershell
conda run -n retail-agent python -m pytest -v tests/test_runtime.py tests/test_streaming.py -k "cross_order_approval or other_window_switches or restores_order_clarification"
```

离线模型替身提供工具调用，临时 SQLite 执行真实的确认和业务写入。测试覆盖三种操作的缺号、错号、错误操作、匹配后执行、另一窗口切换订单和流式对话恢复后点击原卡。拦截前后核对数据库快照，正确批准后检查原记录已消费，另一笔订单不变。

## 手动体验

已配置模型的本地环境可运行以下命令。若显示历史菜单，输入 `0` 新建对话。示例要求本人 ORD-2001 仍有待处理退款申请。

```powershell
conda run --no-capture-output -n retail-agent python -m scripts.demo_chat
```

```text
帮我撤回 ORD-2001 的退款申请
查一下 ORD-2002 的物流
确认撤回
确认撤回 ORD-2002
算了，不撤了
```

第三、四句应均提示核对 ORD-2001。最后一句放弃待确认操作，原退款申请仍待处理。若要验证实际撤回，用上面的离线验收命令即可，避免改动现有演示申请。
