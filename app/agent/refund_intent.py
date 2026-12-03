"""识别单笔订单的明确退款资格问句。"""

import re

_ORDER = r"(?:订单\s*)?(?P<quote>`?)(?ai:ORD-[A-Z0-9]+(?:-[A-Z0-9]+)*)(?P=quote)"
_REFUND = r"(?:申请\s*)?退款"
_ELIGIBILITY_QUESTION = re.compile(
    rf"(?:(?:请问|查一下|帮我查一下)\s*)?{_ORDER}\s*(?:现在\s*)?"
    rf"(?:(?:能不能|可不可以|能否|是否可以)\s*{_REFUND}\s*呢?"
    rf"|还?(?:能|可以)\s*{_REFUND}\s*吗)"
)


def asks_refund_eligibility(message: str) -> bool:
    """只匹配整句，避免把申请指令或复合请求当成资格查询。"""
    text = message.strip().rstrip("。！？!?.").strip()
    return _ELIGIBILITY_QUESTION.fullmatch(text) is not None
