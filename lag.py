#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""净值披露时效（T+1 / T+2 / ...）统一口径。

定义：以晚间采集日的前一工作日为 T+1 基准，产品最新净值日落后 N-1 个
工作日即为 T+N。T+1 表示上一工作日净值已披露，T+2 表示再慢一个工作日。
标签只在晚间批次（北京时间 >= 18:00）更新并持久化，白天沿用上次结果，
避免早晚批次之间标签来回跳动。所有日期均以北京时间（UTC+8）为准。
"""
import datetime as dt
import json
import os

CN_TZ = dt.timezone(dt.timedelta(hours=8))


def cn_now():
    """北京时间当前时刻。"""
    return dt.datetime.now(CN_TZ)


def cn_today():
    """北京时间今天日期。"""
    return cn_now().date()


def prev_workday(d):
    x = d - dt.timedelta(days=1)
    while x.weekday() >= 5:
        x -= dt.timedelta(days=1)
    return x


def workday_diff(a, b):
    """b -> a 之间的工作日数（a >= b）。"""
    if a <= b:
        return 0
    n = 0
    x = b
    while x < a:
        x += dt.timedelta(days=1)
        if x.weekday() < 5:
            n += 1
    return n


def tier_of(last_date, capture_date=None):
    """由产品最新净值日与采集日推算披露时效字符串。"""
    if not last_date:
        return "T+?"
    try:
        ld = dt.date.fromisoformat(str(last_date)[:10])
        cap = dt.date.fromisoformat(str(capture_date)[:10]) if capture_date else cn_today()
    except ValueError:
        return "T+?"
    base = prev_workday(cap)
    if ld > base:
        return "T+1"
    return f"T+{workday_diff(base, ld) + 1}"


def is_evening():
    return cn_now().hour >= 18


def load_tags(path):
    if not os.path.exists(path):
        return {}
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        return {}


def save_tags(path, tags):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(tags, f, ensure_ascii=False, indent=1, sort_keys=True)


def update_tags(path, pairs, capture_date=None):
    """pairs: [(code, last_date), ...]；仅晚间批次调用，按当晚采集日写入标签。"""
    cap = str(capture_date or cn_today().isoformat())
    tags = load_tags(path)
    for code, last_date in pairs:
        tier = tier_of(last_date, cap)
        tags[code] = {"tier": tier, "last_date": str(last_date)[:10], "updated": cap}
    tags["_evening"] = {"date": cap, "updated": cn_now().strftime("%Y-%m-%d %H:%M:%S")}
    save_tags(path, tags)
    return tags


def evening_date(path):
    """最近一次晚间采集日；白天渲染/回退计算一律以此为准，绝不用白天日期。"""
    tags = load_tags(path)
    ev = tags.get("_evening")
    if isinstance(ev, dict) and ev.get("date"):
        return ev["date"]
    # 兼容旧标签文件：updated 原本仅在晚间批次写入
    dates = [v.get("updated") for k, v in tags.items()
             if isinstance(v, dict) and v.get("updated")]
    return max(dates) if dates else None
