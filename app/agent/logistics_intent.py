"""识别单笔订单的明确物流查询。"""

import re

_ORDER = r"(?:订单\s*)?(?P<quote>`?)(?P<order_id>(?ai:ORD-[A-Z0-9]+(?:-[A-Z0-9]+)*))(?P=quote)"
_LOGISTICS = r"(?:物流(?:信息|轨迹|进度)?|快递(?:信息|进度)?|运单(?:号|信息)?)"
_LOCATION = r"(?:现在\s*)?(?:到哪(?:儿|里)?了|到什么地方了)"
_QUERY_PATTERNS = (
    re.compile(
        r"(?:请|麻烦)?\s*(?:帮我|给我)?\s*(?:查询(?:一下)?|查(?:一下|下)?|看(?:一下|看|下))\s*"
        rf"{_ORDER}\s*的?\s*{_LOGISTICS}(?:\s*{_LOCATION})?"
    ),
    re.compile(rf"{_ORDER}\s*的?\s*{_LOGISTICS}\s*{_LOCATION}"),
    re.compile(rf"{_ORDER}\s*有\s*{_LOGISTICS}\s*吗"),
)
_AMOUNT_QUERY = re.compile(
    r"(?:请|麻烦)?\s*(?:帮我|给我)?\s*(?:查询(?:一下)?|查(?:一下|下)?|看(?:一下|看|下))\s*"
    rf"(?P<yuan>[0-9]{{1,9}})(?:\.(?P<cents>[0-9]{{1,2}}))?\s*元\s*(?:的|那笔|这笔)?\s*"
    rf"订单\s*的?\s*{_LOGISTICS}(?:\s*{_LOCATION})?"
)
_CANDIDATE_QUERY = re.compile(
    r"(?:那就|就)?\s*(?:请|麻烦)?\s*(?:帮我|给我)?\s*(?:查询(?:一下)?|查(?:一下|下)?|看(?:一下|看|下))\s*"
    r"(?P<list_reference>刚才(?:的)?(?:候选)?列表(?:里(?:的)?|中的)?|候选列表(?:里(?:的)?|中的)?|你(?:刚才)?列的)?\s*"
    r"第\s*(?P<number>[0-9]{1,2}|[零一二三四五六七八九十两])\s*(?:笔|个)(?:订单)?"
    rf"\s*(?P<logistics>的?\s*{_LOGISTICS}(?:\s*{_LOCATION})?)?"
)
_CHINESE_ORDINALS = {digit: index for index, digit in enumerate("零一二三四五六七八九十")}
_CHINESE_ORDINALS["两"] = 2


def logistics_query_order_id(message: str) -> str | None:
    """只匹配完整句式，以订单号为唯一查询目标。"""
    text = message.strip().rstrip("。！？!?.").strip()
    for pattern in _QUERY_PATTERNS:
        if match := pattern.fullmatch(text):
            return match["order_id"].upper()
    return None


def logistics_query_amount_cents(message: str) -> int | None:
    """识别按实付金额查询一笔订单物流的明确请求。"""
    text = message.strip().rstrip("。！？!?.").strip()
    match = _AMOUNT_QUERY.fullmatch(text)
    if match is None:
        return None
    return int(match["yuan"]) * 100 + int((match["cents"] or "").ljust(2, "0"))


def logistics_query_candidate_number(message: str, *, has_candidates: bool) -> int | None:
    """识别物流序号；已有物流候选时也接受只提及列表的短答。"""
    text = message.strip().rstrip("。！？!?.").strip()
    match = _CANDIDATE_QUERY.fullmatch(text)
    if match is None or not (match["logistics"] or (has_candidates and match["list_reference"])):
        return None
    number = match["number"]
    return int(number) if number.isascii() else _CHINESE_ORDINALS[number]
