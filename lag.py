#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""净值披露时效（T+1 / T+2 / ...）统一口径与稳定锁定。

定义：以晚间采集日的前一工作日为 T+1 基准，产品最新净值日落后 N-1 个
工作日即为 T+N。T+1 表示上一工作日净值已披露，T+2 表示再慢一个工作日。

规则：
  - 标签只在晚间批次（北京时间 >= 18:00）更新并持久化，白天沿用上次结果；
  - 同一产品连续 3 次（含第 3 次）晚间判定为相同标签后即锁定，此后不再
    重新计算，仅刷新观测日期；若净值日相对锁定日漂移 >= 3 个工作日才解锁重算；
  - 状态存于 SQLite 的 lag_state 表（随样本库缓存/提交跨次运行保留），
    lag_tags.json 仅作导出备份与旧数据迁移来源。
所有日期均以北京时间（UTC+8）为准。
"""
import datetime as dt
import json
import os

CN_TZ = dt.timezone(dt.timedelta(hours=8))
STABLE_RUNS = 3          # 连续判定相同次数达到该值即锁定
UNLOCK_WORKDAYS = 3      # 净值日漂移达到该工作日数才解锁重算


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


def workday_gap(a, b):
    """两个日期之间的工作日差（绝对值）。"""
    try:
        d1 = dt.date.fromisoformat(str(a)[:10])
        d2 = dt.date.fromisoformat(str(b)[:10])
    except Exception:
        return 99
    if d1 > d2:
        d1, d2 = d2, d1
    return workday_diff(d2, d1)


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


# ---------- 持久化状态（SQLite，随缓存/提交跨次运行保留） ----------

def init_state_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS lag_state(
        code TEXT PRIMARY KEY, tier TEXT, streak INTEGER, locked INTEGER,
        last_date TEXT, updated TEXT)""")
    conn.commit()


def load_state(conn):
    init_state_table(conn)
    return {r[0]: {"tier": r[1], "streak": r[2], "locked": bool(r[3]),
                   "last_date": r[4], "updated": r[5]}
            for r in conn.execute(
                "SELECT code,tier,streak,locked,last_date,updated FROM lag_state")}


def seed_from_tags(conn, path):
    """把旧 lag_tags.json 中的已有标签迁入 lag_state（记为第 1 次判定）。"""
    tags = load_tags(path)
    if not tags:
        return 0
    init_state_table(conn)
    n = 0
    for code, v in tags.items():
        if not isinstance(v, dict) or not v.get("tier"):
            continue
        if conn.execute("SELECT 1 FROM lag_state WHERE code=?", (code,)).fetchone():
            continue
        conn.execute("INSERT OR REPLACE INTO lag_state VALUES(?,?,?,?,?,?)",
                     (code, v["tier"], 1, 0,
                      str(v.get("last_date") or "")[:10], str(v.get("updated") or "")[:10]))
        n += 1
    conn.commit()
    return n


def update_state(conn, pairs, capture_date=None):
    """晚间批次调用：连续 STABLE_RUNS 次相同标签即锁定，锁定后不再重算。

    pairs: [(code, last_date), ...]；返回 (state, locked_count)。
    """
    cap = str(capture_date or cn_today().isoformat())
    init_state_table(conn)
    state = load_state(conn)
    locked = 0
    for code, last_date in pairs:
        ld = str(last_date or "")[:10]
        prev = state.get(code) or {}
        if prev.get("locked"):
            if workday_gap(prev.get("last_date"), ld) < UNLOCK_WORKDAYS:
                conn.execute("UPDATE lag_state SET last_date=?,updated=? WHERE code=?",
                             (ld, cap, code))
                locked += 1
                continue
            streak = 0
        else:
            streak = int(prev.get("streak") or 0)
        tier = tier_of(ld, cap)
        streak = streak + 1 if tier == prev.get("tier") else 1
        is_locked = 1 if streak >= STABLE_RUNS else 0
        conn.execute("INSERT OR REPLACE INTO lag_state VALUES(?,?,?,?,?,?)",
                     (code, tier, streak, is_locked, ld, cap))
    conn.commit()
    return load_state(conn), locked


def evening_state_date(conn):
    """最近一次晚间采集日；白天渲染/回退计算一律以此为准，绝不用白天日期。"""
    init_state_table(conn)
    row = conn.execute("SELECT max(updated) FROM lag_state").fetchone()[0]
    return row or evening_date(None)


def export_json(conn, path):
    """把稳定状态导出为 lag_tags.json（兼容旧格式，附 streak/locked）。"""
    state = load_state(conn)
    out = {code: {"tier": v["tier"], "last_date": v["last_date"],
                  "updated": v["updated"], "streak": v["streak"],
                  "locked": v["locked"]} for code, v in state.items()}
    ev = evening_state_date(conn)
    if ev:
        out["_evening"] = {"date": ev, "updated": cn_now().strftime("%Y-%m-%d %H:%M:%S")}
    save_tags(path, out)
    return out


# ---------- 旧文件接口（兼容与迁移） ----------

def load_tags(path):
    if not path or not os.path.exists(path):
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
    """从旧标签文件读取最近一次晚间采集日。"""
    tags = load_tags(path)
    ev = tags.get("_evening")
    if isinstance(ev, dict) and ev.get("date"):
        return ev["date"]
    dates = [v.get("updated") for k, v in tags.items()
             if isinstance(v, dict) and v.get("updated")]
    return max(dates) if dates else None
