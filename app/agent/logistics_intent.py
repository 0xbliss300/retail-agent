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


def logistics_query_order_id(message: str) -> str | None:
    """只匹配完整句式，以订单号为唯一查询目标。"""
    text = message.strip().rstrip("。！？!?.").strip()
    for pattern in _QUERY_PATTERNS:
        if match := pattern.fullmatch(text):
            return match["order_id"].upper()
    return None
