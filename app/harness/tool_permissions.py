"""明确指令走本地规则。口语表达只允许模型在受限范围内辅助分类。"""

import re
from dataclasses import dataclass

from app.agent.refund_intent import asks_refund_eligibility
from app.agent.turn_intent import classify_turn
from app.harness.order_selection import cancel_amount_cents

_ID = r"(?ai:ORD-[A-Z0-9]+(?:-[A-Z0-9]+)*)"
_ORDER = rf"(?:订单号?(?:是|为|[：:])?)?(?:{_ID}|`{_ID}`)"
_TARGET = rf"(?:{_ORDER}|[这那][笔个](?:订单)?|订单)"
_PREFIX = r"(?:那就)?(?:请|麻烦)?(?:帮我|给我|我要|我想|我需要)?"
# 原因也是整句匹配，避免“原因是……”后面夹入反问、条件或另一条指令。
_REASON = re.compile(
    r"(?:因为|原因(?:是|为|[：:]))?"
    r"(?:不需要了|不要了|不想要了|买(?:错|重复|多)了?|下错单了?|重复下单了?"
    r"|还没(?:付款|发货)|(?:商品|货品|包裹)?(?:有)?(?:破损|损坏|质量问题)"
    r"|(?:收到的)?商品(?:有破损|少了(?:一件|配件))|收到了?错误的商品"
    r"|(?:商品|颜色|款式|型号|数量|尺码|尺寸|大小)(?:不对|不合适|不符)"
    r"|(?:地址|收货地址|电话|联系方式)(?:填|写)错了?|(?:发|寄)错货了?|与描述不符)"
)
_CANCEL_REASON_SHORT_ANSWERS = {"不需要了", "不要了", "不想要了"}
# 每一项都是完整指令。逗号前后的订单号、原因和礼貌语在外层单独匹配。
_COMMANDS = {
    "refund_apply": re.compile(
        rf"(?:{_PREFIX}(?:(?:给|为|对)?{_TARGET}的?申请退款|申请(?:{_TARGET}的?)?退款)"
        rf"|(?:我要|我想|帮我)退款)(?:吧)?"
    ),
    "refund_withdraw": re.compile(
        rf"{_PREFIX}(?:撤回(?:{_TARGET}的?)?退款(?:申请)?|把(?:{_TARGET}的?)?退款申请撤回)(?:吧)?"
    ),
    "cancel_by_id": re.compile(rf"{_PREFIX}取消(?:掉)?{_TARGET}(?:吧)?"),
}
_WITHDRAW_SUBJECT = re.compile(
    rf"(?:[这那][个笔]|我的)?退款申请(?:我?(?:不退了|不想继续了|不需要了))?[，,]"
    rf"{_PREFIX}撤回(?:申请)?(?:吧)?"
)


@dataclass(frozen=True)
class _Request:
    intent: str
    has_order: bool
    has_reason: bool


def _text(message: str) -> str:
    return re.sub(r"[ \t]+", "", message.strip().rstrip("。！!."))


def _request(message: str, *, after_eligibility: bool = False) -> _Request | None:
    text = _text(message)
    has_order = False
    if order := re.match(_ORDER, text):
        has_order = True
        text = text[order.end():].removeprefix("的")
    if _WITHDRAW_SUBJECT.fullmatch(text):
        return _Request("refund_withdraw", has_order, False)

    intent = None
    reason = None
    for part in re.split("[，,]", text.lstrip("，,")):
        if part == "谢谢":
            continue
        if _REASON.fullmatch(part):
            if reason is not None:
                return None
            reason = part
            continue
        if re.fullmatch(_ORDER, part):
            has_order = True
            continue
        if intent is not None:
            return None
        if cancel_amount_cents(part) is not None:
            intent = "cancel_by_amount"
        elif has_order and re.fullmatch(rf"{_PREFIX}取消(?:吧)?", part):
            intent = "cancel_by_id"
        elif after_eligibility and re.fullmatch(r"(?:那就)?(?:请)?帮我申请(?:吧)?", part):
            intent = "refund_apply"
        else:
            intent = next((kind for kind, pattern in _COMMANDS.items() if pattern.fullmatch(part)), None)
            if intent is None:
                return None
            has_order = has_order or re.search(_ID, part) is not None
    if intent is None or (intent == "cancel_by_amount" and has_order):
        return None
    if reason in _CANCEL_REASON_SHORT_ANSWERS and intent not in {"cancel_by_id", "cancel_by_amount"}:
        return None
    return _Request(intent, has_order, reason is not None)


def resolve_turn_intent(message: str, previous_user_message: str, *, pending_question: bool) -> str:
    if pending_question:
        return "pending_question"
    if asks_refund_eligibility(message):
        return "refund_eligibility"
    request = _request(message, after_eligibility=asks_refund_eligibility(previous_user_message))
    if request:
        return request.intent

    # 只有紧邻的用户指令缺少对应字段时，才接受单独的订单号或原因。
    detail = _text(message)
    previous = _request(previous_user_message)
    if previous and previous.intent != "cancel_by_amount":
        if not previous.has_order and re.fullmatch(_ORDER, detail):
            return previous.intent
        if not previous.has_reason and _REASON.fullmatch(detail):
            if previous.intent == "cancel_by_id":
                return previous.intent
            if previous.intent == "refund_apply" and detail not in _CANCEL_REASON_SHORT_ANSWERS:
                return previous.intent
    return "read_only"


# 规则未命中时，模型只能补充识别当前单笔订单的明确请求，不能授权咨询或多个动作。
_NON_ACTION = re.compile(
    r"[？?吗么“”「」\"'\n]|怎么|如何|能否|可以|能不|是否|查询|查一?下|看看|进度|政策|条件"
    r"|请问|如果|要是|假如|别|不要|不用|不想|暂时|不需要|不必|不打算|再说|然后|或者|说过|举例"
)
_ACTION_WORDS = {
    "refund_withdraw": re.compile(r"撤回|撤销|撤掉|收回"),
    "cancel_by_id": re.compile(r"取消|撤单|关掉|作废"),
    "refund_apply": re.compile(r"退款|退钱|退回|退给|钱退|退还"),
}


def classify_action_request(client, message: str, *, timeout: float, trace_id: str) -> tuple[str, str | None]:
    """模型与原话中的单一动作都匹配才开放工具。目标由本轮原话提供。"""
    text = _text(message)
    order_ids = re.findall(rf"(?<![A-Za-z0-9_-]){_ID}(?![A-Za-z0-9_-])", message)
    if len(order_ids) != 1 or _NON_ACTION.search(text) or not re.search(
        r"帮我|给我|替我|麻烦|(?<!申)请|我要|我想|我需要|劳烦", text,
    ):
        return "read_only", None
    # “撤回退款申请”中的退款是操作对象。
    action_text = text.replace("退款申请", "申请") if _ACTION_WORDS["refund_withdraw"].search(text) else text
    matches = [name for name, pattern in _ACTION_WORDS.items() if pattern.search(action_text)]
    if len(matches) != 1:
        return "read_only", None
    intent = classify_turn(client, message, pending_order_id=None, timeout=timeout, trace_id=trace_id)
    if intent != matches[0]:
        return "read_only", None
    return intent, order_ids[0].upper()


def resolve_order_focus(client, message: str, order_id: str, *, timeout: float, trace_id: str) -> str:
    """明确换单已由运行时拦截。待确认时，只有明确延续当前话题才保留简短批准。"""
    text = _text(message).rstrip("？?")
    if re.fullmatch(
        r"(?:请问|那)?(?:这笔|这个|这单|当前|该)?(?:订单|退款申请|退款|取消)?"
        r"(?:确认(?:提交|撤回|取消)?后|取消后|提交后|撤回后|的?金额|的?政策|的?规则|的?退款进度)"
        r"(?:会怎样|会怎么样|会发生什么|会退款吗|能退多少钱|会退多少钱|是多少|是什么|如何)?", text,
    ):
        return "same_order"
    result = classify_turn(client, message, pending_order_id=order_id, timeout=timeout, trace_id=trace_id)
    # 仅凭时间、商品等线索无法证明是原单，即使模型误报 same_order 也要核对。
    if result == "same_order" and order_id.upper() not in text.upper() and not re.search(
        r"这[一]?[笔个单件]|本单|当前|该订单|待确认|确认|提交|撤回|取消|退款|政策|规则", text,
    ):
        return "uncertain"
    return result
