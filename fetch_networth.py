#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
中行/中银理财净值抓取脚本（多源自动路由 + 历史累积）

数据源：
  源A 中银理财门户 API  —— 中银理财自家产品（CYQ/WF 等代码），可取全历史
  源B 中行官网代销快照  —— 代销产品（招银/交银/光大/汇华/信银等），每日快照，逐日累积

用法：
    python3 fetch_networth.py              # 抓取 products.json 中所有产品
    python3 fetch_networth.py --code XXXX  # 只抓单个产品（用于添加产品时探测）

产品管理：直接编辑 products.json 的 products 数组即可增删产品。
输出：data/networth.json（供网页读取）+ data/history.db（SQLite 历史库，逐日累积）
"""

import json
import sys
import time
import sqlite3
import argparse
import datetime
import concurrent.futures
from pathlib import Path

try:
    import requests
except ImportError:
    raise SystemExit("请先安装依赖：pip3 install requests")

BASE_DIR = Path(__file__).resolve().parent
PRODUCTS_FILE = BASE_DIR / "products.json"
CW_MAP_FILE = BASE_DIR / "chinawealth_map.json"
DATA_DIR = BASE_DIR / "data"
OUT_FILE = DATA_DIR / "networth.json"
DB_FILE = DATA_DIR / "history.db"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 源A：中银理财门户 API
BOCWM_API = "https://www.bocwm.cn/webApi/cms/productNetWorth/getNetWorthByCode"
# 源B：中行官网当日代销理财产品净值（分页静态页）
DAIXIAO_BASE = "https://www.bankofchina.com/sourcedb/srfd6_2024/"
DAIXIAO_PAGE_MAX = 75       # 扫描页数上限（覆盖全部产品）
DAIXIAO_WORKERS = 12        # 并发数


# ---------------- 数据库 ----------------
def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_FILE)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS nav (
            code TEXT NOT NULL,
            date TEXT NOT NULL,
            nav REAL,
            cum REAL,
            name TEXT,
            source TEXT,
            PRIMARY KEY (code, date)
        )
    """)
    conn.commit()
    return conn


def compute_metrics(records):
    """基于净值序列计算列表展示指标。

    当日万份收益 = (今日单位净值 - 上期单位净值) × 10000
      —— 等价于持有 1 万份当日赚取的金额，是净值型产品折算万份收益的通用口径。
    7日/14日日均万份收益 = 最近 7 / 14 个估值日的「当日万份收益」算术平均。
    年化 = 成立以来年化收益率（复合年化 CAGR）= (最新净值/首期净值)^(365/自然日数) - 1，
      单位 %；需至少 7 个自然日，避免新加入产品样本不足导致数值失真。
    数据不足（如新加入的代销产品只有 1~2 期）时对应字段为 None。
    """
    recs = sorted(records, key=lambda x: x["date"])
    daily = []  # [(date, 当日万份收益)]
    for i in range(1, len(recs)):
        prev, cur = recs[i - 1]["nav"], recs[i]["nav"]
        if prev:
            daily.append((recs[i]["date"], (cur - prev) * 10000))

    def avg_n(n):
        if len(daily) < n:
            return None
        return sum(v for _, v in daily[-n:]) / n

    wanfen = daily[-1][1] if daily else None
    a7 = avg_n(7)
    a14 = avg_n(14)

    # 成立以来年化（CAGR）
    annual = None
    if len(recs) >= 2 and recs[0]["nav"] and recs[-1]["nav"]:
        try:
            d1 = datetime.date.fromisoformat(recs[0]["date"][:10])
            d2 = datetime.date.fromisoformat(recs[-1]["date"][:10])
            days = (d2 - d1).days
            if days >= 7:
                annual = ((recs[-1]["nav"] / recs[0]["nav"]) ** (365 / days) - 1) * 100
        except (ValueError, ZeroDivisionError):
            pass

    return {
        "nav": recs[-1]["nav"] if recs else None,
        "date": recs[-1]["date"] if recs else None,
        "wanfen": round(wanfen, 4) if wanfen is not None else None,
        "avg7": round(a7, 4) if a7 is not None else None,
        "avg14": round(a14, 4) if a14 is not None else None,
        "annual": round(annual, 2) if annual is not None else None,
    }


def save_records(conn, code, name, source, records):
    """写入历史库，同日同产品去重（后写覆盖）。"""
    rows = [(code, r["date"], r["nav"], r.get("cum", r["nav"]), name, source)
            for r in records]
    conn.executemany(
        "INSERT OR REPLACE INTO nav (code,date,nav,cum,name,source) VALUES (?,?,?,?,?,?)",
        rows)
    conn.commit()


def load_records(conn, code):
    cur = conn.execute(
        "SELECT date,nav,cum,name,source FROM nav WHERE code=? ORDER BY date", (code,))
    out = []
    for d, nav, cum, name, source in cur.fetchall():
        out.append({"date": d, "nav": nav, "cum": cum})
    name, source = "", ""
    cur2 = conn.execute("SELECT name,source FROM nav WHERE code=? ORDER BY date DESC LIMIT 1", (code,))
    row = cur2.fetchone()
    if row:
        name, source = row[0] or "", row[1] or ""
    return out, name, source


# ---------------- 源A：中银理财 API ----------------
def fetch_bocwm(code):
    """从中银理财门户 API 抓取全历史。返回 (records, name) 或 None。"""
    h = dict(HEADERS)
    h.update({"Referer": "https://www.bocwm.cn/", "X-Requested-With": "XMLHttpRequest"})
    try:
        r = requests.get(BOCWM_API,
                         params={"productCode": code, "pageNo": 1, "pageSize": 3000},
                         headers=h, timeout=30)
        p = r.json()
        rows = p.get("data") or []
        if not rows:
            return None
        recs = []
        for x in rows:
            d = (x.get("releaseDate") or "")[:10]
            nav = x.get("shareNetWorth")
            if not d or nav in (None, ""):
                continue
            cum = x.get("cumulativeNetWorth")
            recs.append({"date": d, "nav": float(nav),
                         "cum": float(cum) if cum not in (None, "") else float(nav)})
        dedup = {x["date"]: x for x in recs}
        recs = [dedup[k] for k in sorted(dedup)]
        name = next((str(x.get("productName")) for x in rows if x.get("productName")), "")
        return recs, name
    except Exception as e:
        print(f"    [源A] {code} 失败: {e}")
        return None


# ---------------- 源B：中行代销快照 ----------------
def _scan_page(i):
    url = DAIXIAO_BASE + ("index.html" if i == 0 else f"index_{i}.html")
    try:
        t = requests.get(url, headers=HEADERS, timeout=15).content.decode("utf-8", "ignore")
        return t
    except Exception:
        return ""


def parse_daixiao_pages(target_codes):
    """扫描代销板块所有页，返回 {code: (records, name)}。"""
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=DAIXIAO_WORKERS) as ex:
        pages = list(ex.map(_scan_page, range(0, DAIXIAO_PAGE_MAX)))

    import re
    today = datetime.date.today().isoformat()
    for t in pages:
        if not t:
            continue
        for m in re.finditer(r"<tr[^>]*>(.*?)</tr>", t, re.S):
            row = m.group(1)
            cs = [re.sub(r"<[^>]+>", "", x).replace("\xa0", " ").strip()
                  for x in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
            cs = [x for x in cs if x]
            if len(cs) < 3 or cs[0] not in target_codes:
                continue
            code = cs[0]
            name = cs[1]
            nav = cs[2]
            cum = cs[3] if len(cs) > 3 else nav
            try:
                navf = float(nav)
                cumf = float(cum)
            except ValueError:
                continue
            date = today
            dm = re.search(r"(\d{4}/\d{2}/\d{2})", row)
            if dm:
                date = dm.group(1).replace("/", "-")
            results[code] = ([{"date": date, "nav": navf, "cum": cumf}], name)
    return results


# ---------------- 源C：中国理财网统一信息披露平台 ----------------
def fetch_chinawealth(codes, names_map):
    """按中国理财网登记编码映射拉取自成立以来完整历史。
    返回 {code: (records, name)}。仅对有映射表的代销产品调用，串行+限流。
    """
    if not codes:
        return {}
    try:
        from chinawealth_api import ChinaWealthClient
    except ImportError as e:
        print(f"  [源C] 模块不可用: {e}")
        return {}

    cw_map = json.loads(CW_MAP_FILE.read_text(encoding="utf-8")) if CW_MAP_FILE.exists() else {}
    results = {}
    try:
        client = ChinaWealthClient()
    except Exception as e:
        print(f"  [源C] 握手失败: {e}")
        return results

    for code in codes:
        entry = cw_map.get(code)
        if not entry:
            continue
        reg = entry.get("prod_reg_code")
        sub = entry.get("sub_share_code", "")
        if not reg:
            continue
        try:
            hist = client.get_net_value_history(reg, sub)
            recs = [{"date": r["date"], "nav": r["nav"], "cum": r["cum"]} for r in hist]
            if recs:
                results[code] = (recs, names_map.get(code, ""))
                print(f"    [源C] {code:16s} 全历史 {len(recs)} 期")
        except Exception as e:
            print(f"    [源C] {code} 失败: {e}")
        time.sleep(2)  # 平台限流，控制节奏
    return results


# ---------------- 统一抓取入口 ----------------
def detect_and_fetch(code, daixiao_cache=None):
    """自动识别来源并抓取。返回 (records, name, source) 或 None。"""
    # 先试源A
    a = fetch_bocwm(code)
    if a:
        return a[0], a[1], "中银理财"
    # 再试源B
    if daixiao_cache is not None:
        hit = daixiao_cache.get(code)
        if hit:
            return hit[0], hit[1], "中行代销"
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", help="只抓单个产品（探测用）")
    args = ap.parse_args()

    cfg = json.loads(PRODUCTS_FILE.read_text(encoding="utf-8"))
    products = cfg["products"]
    if args.code:
        products = [p for p in products if p["code"] == args.code] or [{"code": args.code, "name": ""}]

    codes = [p["code"] for p in products]
    conn = init_db()

    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"=== 开始抓取 {now}，共 {len(codes)} 个产品 ===")

    # 先用源A并发探测，失败的归入源B
    a_results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(fetch_bocwm, c): c for c in codes}
        for fut in concurrent.futures.as_completed(futs):
            c = futs[fut]
            try:
                res = fut.result()
            except Exception:
                res = None
            if res:
                a_results[c] = res

    # 源A 未命中的，先走源C（中国理财网统一披露平台，拉自成立以来全历史）
    need_history = [c for c in codes if c not in a_results]
    names_map = {p["code"]: p.get("name", "") for p in products}
    c_results = {}
    if need_history:
        print(f"  源A命中 {len(a_results)} 个，尝试中国理财网拉全历史 {len(need_history)} 个...")
        c_results = fetch_chinawealth(need_history, names_map)

    # 源B：对所有代销产品扫描中行官网当日快照。
    # 中国理财网(源C)对个别产品披露滞后，需以中行官网当日净值为准覆盖同日数据。
    b_results = {}
    if need_history:
        print(f"  扫描中行代销板块核对当日快照 {len(need_history)} 个...")
        b_results = parse_daixiao_pages(set(need_history))

    final = []
    for p in products:
        code = p["code"]
        source = ""
        fresh = None
        if code in a_results:
            fresh, name_a = a_results[code]
            source = "中银理财"
            name = p.get("name") or name_a
        elif code in c_results or code in b_results:
            # 源C 全历史打底，源B 当日快照按日期覆盖（后者更及时准确）
            c_recs, c_name = c_results.get(code, ([], ""))
            b_recs, b_name = b_results.get(code, ([], ""))
            merged = {r["date"]: r for r in c_recs}
            for r in b_recs:
                merged[r["date"]] = r
            fresh = [merged[k] for k in sorted(merged)]
            source = "中行代销"
            name = p.get("name") or c_name or b_name
        else:
            print(f"  ✗ {code} 未找到数据（检查代码是否正确）")
            continue

        # 名称保护：优先配置 > 本次抓取 > 历史库里已有的名称
        if not name:
            old = conn.execute("SELECT name FROM nav WHERE code=? AND name<>'' LIMIT 1",
                               (code,)).fetchone()
            name = old[0] if old else ""

        # 累积入库
        save_records(conn, code, name, source, fresh)
        records, db_name, db_source = load_records(conn, code)
        final.append({
            "code": code,
            "name": name or db_name or code,
            "source": source or db_source,
            "count": len(records),
            "metrics": compute_metrics(records),
            "records": records,
        })
        last = records[-1] if records else {}
        print(f"  ✓ {code:18s} [{source}] {len(records):4d}条 最新 {last.get('date','-')} 净值 {last.get('nav','-')}")

    # 单抓模式（--code）：只更新该产品，其余产品保留原值
    if args.code and OUT_FILE.exists():
        try:
            old_out = json.loads(OUT_FILE.read_text(encoding="utf-8"))
            merged = {x["code"]: x for x in old_out.get("products", [])}
            for x in final:
                merged[x["code"]] = x
            # 按配置文件顺序排序
            order = [p["code"] for p in cfg["products"]]
            final = [merged[c] for c in order if c in merged]
        except Exception:
            pass

    output = {
        "updated_at": now,
        "source_note": "源A=中银理财门户API；源C=中国理财网统一信息披露平台（代销产品全历史）；源B=中行官网当日代销净值（兜底）",
        "products": final,
    }
    OUT_FILE.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"=== 完成，已写入 {OUT_FILE}（{len(final)}/{len(codes)} 个产品）===")
    sync_static_html(output)
    conn.close()


def sync_static_html(output):
    """把最新数据同步内嵌到独立静态版 index.html，双击打开也能每天更新。"""
    html_file = BASE_DIR / "index.html"
    if not html_file.exists():
        return
    try:
        html = html_file.read_text(encoding="utf-8")
        # 转义 < 避免 JSON 中出现 </script> 破坏标签
        payload = json.dumps(output, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
        import re
        new_html, n = re.subn(
            r'(<script type="application/json" id="embedded-data">).*?(</script>)',
            lambda m: m.group(1) + payload + m.group(2),
            html, count=1, flags=re.S)
        if n:
            html_file.write_text(new_html, encoding="utf-8")
            print(f"  ✓ 已同步内嵌数据到 {html_file.name}")
    except Exception as e:
        print(f"  ✗ 同步静态页失败: {e}")


if __name__ == "__main__":
    main()
