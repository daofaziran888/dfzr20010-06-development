"""接力赛政策：有效棒次上限、替补名单人数上限与名单解析校验。

核定规则：
- 接力最多四个有效棒次；
- 常规替补、候补各有核定上限，合计不超过棒次数；
- 同一运动员不能同时占用两个棒次；
- 替补必须来自当前代表队已审核的本赛项名单（在检录环节核验）。
"""
from __future__ import annotations

import re

RELAY_LEG_LIMIT = 4          # 接力最多四个有效棒次
RELAY_SUBSTITUTE_LIMIT = 2   # 常规替补人数上限
RELAY_RESERVE_LIMIT = 2      # 候补人数上限
RELAY_BENCH_LIMIT = 4        # 常规替补与候补合计上限（与棒次数一致）
DEFAULT_SUBSTITUTE_QUOTA = 2  # 名册未申报时的默认常规替补上限

RELAY_KEYWORD = "接力"

KIND_STARTER = "正选"
KIND_SUBSTITUTE = "常规替补"
KIND_RESERVE = "候补"
KINDS = (KIND_STARTER, KIND_SUBSTITUTE, KIND_RESERVE)


def is_relay_event(event_name: str) -> bool:
    """赛项名称含「接力」即为接力项目。"""
    return RELAY_KEYWORD in (event_name or "")


def split_names(text) -> list[str]:
    """把顿号/逗号/分号/空白分隔的名单文本解析为去空白后的姓名列表。"""
    if text is None:
        return []
    if isinstance(text, (list, tuple)):
        parts = [str(item) for item in text]
    else:
        parts = re.split(r"[、,，;；\s]+", str(text))
    return [part.strip() for part in parts if part and part.strip()]


def parse_quota(raw) -> tuple[int | None, str | None]:
    """解析名册申报的替补人数上限，返回 (上限, 错误信息)。"""
    if raw is None or str(raw).strip() == "":
        return None, None
    try:
        quota = int(str(raw).strip())
    except (TypeError, ValueError):
        return None, f"替补人数上限「{raw}」不是有效数字"
    if quota < 0 or quota > RELAY_SUBSTITUTE_LIMIT:
        return None, f"替补人数上限「{quota}」超出核定范围 0-{RELAY_SUBSTITUTE_LIMIT}"
    return quota, None


def validate_substitute_lists(substitutes, reserves, quota_raw=None) -> str | None:
    """核定接力替补名单的人数上限与格式，返回错误信息或 None。"""
    subs = split_names(substitutes)
    resvs = split_names(reserves)
    quota, error = parse_quota(quota_raw)
    if error:
        return error
    effective = quota if quota is not None else DEFAULT_SUBSTITUTE_QUOTA
    if len(subs) != len(set(subs)) or len(resvs) != len(set(resvs)):
        return "接力替补名单存在重复姓名"
    if set(subs) & set(resvs):
        return "常规替补与候补名单存在重叠姓名"
    if len(subs) > effective:
        return f"常规替补 {len(subs)} 人超过核定上限 {effective} 人"
    if len(resvs) > RELAY_RESERVE_LIMIT:
        return f"候补 {len(resvs)} 人超过核定上限 {RELAY_RESERVE_LIMIT} 人"
    if len(subs) + len(resvs) > RELAY_BENCH_LIMIT:
        return f"常规替补与候补合计 {len(subs) + len(resvs)} 人超过核定上限 {RELAY_BENCH_LIMIT} 人"
    return None
