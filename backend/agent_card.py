"""TradingAgents report horizons. Only explicit forecasts can enter the ledger."""
import json
import math
import re

HORIZONS = (1, 3, 5)


def instruction(symbol, day, close):
    return (
        f"\n请针对 {symbol}，以 {day} 的基准价 {close} 分别研判第 1、3、5 个交易日的累计涨跌幅。"
        "各期独立估算，单位为百分数，负值代表下跌。禁止把同一终值拆分或插值。"
        "只输出研判，禁止调用写入工具。正文后单独一行输出如下格式的预测卡，"
        "将 A、B、C 换成不带百分号的 JSON 数字，资料不足时不要编造预测卡。\n"
        f'QH135 {{"symbol":"{symbol}","base_date":"{day}","base_close":{close},'
        '"returns_pct":{"1":A,"3":B,"5":C}}'
    )


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("预测卡字段重复")
    return obj


def parse_card(text, symbol, day, close):
    markers = list(re.finditer(r"(?m)^[ \t]*QH135\s+", text))
    if len(markers) != 1:
        raise ValueError("未收到唯一的 1/3/5 日预测卡，请重试全面研判")
    try:
        card, _ = json.JSONDecoder(object_pairs_hook=_unique).raw_decode(text[markers[0].end():])
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("1/3/5 日预测卡格式不完整") from exc
    if (not isinstance(card, dict) or card.get("symbol") != symbol or card.get("base_date") != day
            or type(card.get("base_close")) not in (int, float) or card["base_close"] != close):
        raise ValueError("预测卡标的、基准日期或基准价与研判快照不符")
    values = card.get("returns_pct")
    if not isinstance(values, dict) or set(values) != {str(h) for h in HORIZONS}:
        raise ValueError("预测卡必须同时提供 1、3、5 日预测")
    for v in values.values():
        if type(v) not in (float, int) or not -100 < v <= 1000 or not math.isfinite(v):
            raise ValueError("预测卡涨跌幅无效")
    return {h: values[str(h)] for h in HORIZONS}
