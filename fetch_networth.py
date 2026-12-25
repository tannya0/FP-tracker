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
import os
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

# 产品库每只产品保留的近期净值点数（14日均值需要 15 个点，留一点余量）
CAT_SERIES_N = 20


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
    # 键值缓存（例如中银理财产品清单，避免每天重复拉 1700 条）
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TEXT
        )
    """)
    # 产品搜索库的「近期净值序列」：让网页上新添加（未进入每日跟踪清单）的产品
    # 也能算当日万份收益 / 7日、14日日均 / 年化。每只产品只留最近 CAT_SERIES_N 期。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cat_hist (
            code TEXT PRIMARY KEY,
            series TEXT,
            annual REAL,
            n INTEGER,
            tried TEXT
        )
    """)
    conn.commit()
    return conn


def meta_get(conn, key):
    try:
        row = conn.execute("SELECT value, updated_at FROM meta WHERE key=?", (key,)).fetchone()
        if row:
            return row[0], row[1] or ""
    except Exception:
        pass
    return None, ""


def meta_set(conn, key, value, updated_at=None):
    if conn is None:
        return
    try:
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S") if updated_at is None else updated_at
        conn.execute("INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES (?,?,?)",
                     (key, value, ts))
        conn.commit()
    except Exception:
        pass


# ---------------- 产品库近期净值序列（cat_hist） ----------------
def _cat_series_parse(s):
    pts = []
    for seg in (s or "").split(";"):
        if ":" not in seg:
            continue
        d, _, v = seg.partition(":")
        try:
            pts.append((d, float(v)))
        except ValueError:
            pass
    return pts


def _cat_series_dump(pts):
    pts = sorted({d: v for d, v in pts}.items())[-CAT_SERIES_N:]
    return ";".join(f"{d}:{round(v, 6):g}" for d, v in pts)


def cat_hist_load(conn):
    """读入全部产品的近期净值序列。返回 {code: {pts, annual, n, tried}}。"""
    out = {}
    if conn is None:
        return out
    try:
        for code, series, annual, n, tried in conn.execute(
                "SELECT code, series, annual, n, tried FROM cat_hist"):
            out[code] = {"pts": _cat_series_parse(series), "annual": annual,
                         "n": n or 0, "tried": tried or ""}
    except Exception:
        pass
    return out


def cat_hist_save(conn, code, pts, annual=None, n=None, tried=None):
    if conn is None:
        return
    try:
        conn.execute(
            "INSERT INTO cat_hist (code, series, annual, n, tried) VALUES (?,?,?,?,?) "
            "ON CONFLICT(code) DO UPDATE SET series=excluded.series, "
            "annual=excluded.annual, n=excluded.n, tried=excluded.tried",
            (code, _cat_series_dump(pts), annual, n, tried))
    except Exception:
        pass


def cat_metrics(pts, annual=None):
    """由近期序列算指标（复用 compute_metrics 口径）；annual 优先用全历史年化。"""
    recs = [{"date": d, "nav": v} for d, v in pts]
    m = compute_metrics(recs) if recs else {}
    an = annual if annual is not None else m.get("annual")
    return [m.get("wanfen"), m.get("avg7"), m.get("avg14"), an]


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


def _clean_cell(x):
    import re
    return re.sub(r"<[^>]+>", "", x).replace("\xa0", " ").strip()


def _is_code(s):
    """产品代码：4~16 位字母数字且至少含一位数字。"""
    return bool(s) and 4 <= len(s) <= 16 and s.isalnum() and any(c.isdigit() for c in s)


def parse_daixiao_pages(target_codes):
    """扫描代销板块全部页。

    返回 (results, catalog)：
      results: {code: (records, name)} 仅 target_codes 中命中的产品（含当日净值）
      catalog: {code: (name, nav, date)} 全量在售产品清单，供网页「模糊搜索」建库
    """
    import re
    results = {}
    catalog = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=DAIXIAO_WORKERS) as ex:
        pages = list(ex.map(_scan_page, range(0, DAIXIAO_PAGE_MAX)))

    today = datetime.date.today().isoformat()
    for t in pages:
        if not t:
            continue
        for m in re.finditer(r"<tr[^>]*>(.*?)</tr>", t, re.S):
            row = m.group(1)
            # 按列位解析（保留空单元格，避免列错位）
            cells = [_clean_cell(x) for x in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
            if len(cells) < 3:
                continue
            code = cells[0]
            if not _is_code(code):
                continue
            name = cells[1]
            # 有效数据行：第二列是中文产品名称、第三列是单位净值
            if not name or not any("\u4e00" <= ch <= "\u9fff" for ch in name):
                continue
            try:
                navf = float(cells[2])
            except ValueError:
                continue
            date = today
            dm = re.search(r"(\d{4}/\d{2}/\d{2})", row)
            if dm:
                date = dm.group(1).replace("/", "-")
            catalog[code] = (name, navf, date)
            if code not in target_codes:
                continue
            try:
                cumf = float(cells[3])
            except (ValueError, IndexError):
                cumf = navf
            results[code] = ([{"date": date, "nav": navf, "cum": cumf}], name)
    return results, catalog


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


# ---------------- 产品搜索库（供网页模糊查询） ----------------
BOCWM_ORG = "中银理财有限责任公司"
CATALOG_CACHE_KEY = "bocwm_catalog_v1"


def fetch_bocwm_catalog(conn=None, force=False):
    """拉取中银理财全部产品清单（代码/名称/最新净值/登记编码）。

    平台按机构查询最多 50 条/页、约 1700 只，全量刷新需要三十多次请求且频繁
    503 限流，所以结果缓存在 history.db 的 meta 表里，7 天内不重复拉取。
    """
    cached_raw, updated = meta_get(conn, CATALOG_CACHE_KEY) if conn is not None else (None, "")
    cache = {}
    if cached_raw:
        try:
            cache = json.loads(cached_raw)
            if updated and (datetime.datetime.now() -
                            datetime.datetime.strptime(updated[:19], "%Y-%m-%d %H:%M:%S")).days < 7 \
                    and not force and cache.get("items"):
                print(f"  [产品库] 中银理财清单沿用缓存（{len(cache['items'])} 只，更新于 {updated}）")
                return cache
        except Exception:
            cache = {}

    try:
        from chinawealth_api import ChinaWealthClient
        client = ChinaWealthClient()
    except Exception as e:
        print(f"  [产品库] 中银理财清单刷新跳过: {e}")
        return cache if cache.get("items") else {"items": {}}

    def get_page(page):
        """平台频繁 503 限流：逐次退避重试，拿不到返回空。"""
        for attempt in range(6):
            try:
                code, txt = client.query("/product/getProductList", {
                    "orgName": BOCWM_ORG, "prodName": "", "prodRegCode": "",
                    "pageNum": page, "pageSize": 50,
                })
                if code == 200 and txt.lstrip().startswith("{"):
                    data = (json.loads(txt).get("data") or {})
                    lst = data.get("list") or []
                    if lst:
                        return lst, int(data.get("total") or 0)
            except Exception:
                pass
            time.sleep(3 + attempt * 2)
        return [], 0

    old_items = (cache.get("items") or {}) if isinstance(cache, dict) else {}

    def take(lst, into):
        for x in lst:
            code = (x.get("subShareCode") or "").strip()
            name = (x.get("prodName") or "").strip()
            if not code or not name:
                continue
            nav = x.get("subShareValue") or x.get("prodNetVal")
            try:
                navf = round(float(nav), 6) if nav not in (None, "") else None
            except (TypeError, ValueError):
                navf = None
            into[code] = {
                "n": name,
                "nav": navf,
                "d": (x.get("subShareDate") or "")[:10],
                "r": (x.get("prodRegCode") or "").strip(),
            }

    items = {}
    first, total = get_page(1)
    if not first:
        print("  [产品库] 中银理财清单首页多次重试未成功")
        return cache if cache.get("items") else {"items": {}}
    take(first, items)
    max_page = min(45, (total + 49) // 50) if total else 35
    pages = list(range(2, max_page + 1))
    tries = {}
    while pages:
        page = pages.pop(0)
        lst, _ = get_page(page)
        if not lst:
            tries[page] = tries.get(page, 0) + 1
            if tries[page] <= 2:
                pages.append(page)          # 放到队尾，等一会儿再补
            else:
                print(f"  [产品库] 中银理财第 {page} 页重试失败，跳过")
            continue
        take(lst, items)
        time.sleep(1.5)

    # 平台按机构分页存在重复行且深度分页有上限（约 27 页 / 1350 条），
    # 实际能拿到的唯一产品约为 total 的 80%，因此 75% 即视为本次可收工；
    # 每 7 天刷新一次，缺的由下次刷新与旧缓存合并补齐
    complete = bool(total) and len(items) >= total * 0.75
    # 与旧缓存合并：分页偶发缺失时用旧数据补齐，保证清单只增不减
    merged = dict(old_items)
    merged.update(items)
    cache = {"total": total or len(merged), "items": merged}
    meta_set(conn, CATALOG_CACHE_KEY,
             json.dumps(cache, ensure_ascii=False, separators=(",", ":")),
             updated_at=None if complete else "")
    if complete:
        print(f"  [产品库] 中银理财清单已刷新：{len(items)} 只")
    else:
        print(f"  [产品库] 中银理财清单本次拿到 {len(items)}/{total} 只，并入缓存共 {len(merged)} 只（明日自动补齐）")
    return cache


def _fetch_bocwm_retry(code, tries=3):
    """官网接口并发时偶发返回非 JSON（限流），失败退避重试。"""
    for i in range(tries):
        res = fetch_bocwm(code)
        if res and res[0]:
            return res
        time.sleep(1.2 + 1.2 * i)
    return None


def _backfill_series(conn, hist, items, budget=300):
    """给还没有近期序列的产品补历史。

    中银理财系产品（含中行代销的中银理财子份额）用官网单产品接口，快；
    其他理财子公司的产品用中国理财网披露平台，按产品名精确匹配份额代码后拉取，慢，按时限限量。
    """
    started = time.time()
    today = datetime.date.today().isoformat()
    stale_short = (datetime.date.today() - datetime.timedelta(days=10)).isoformat()
    stale_long = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()

    def need(code):
        h = hist.get(code) or {}
        pts = h.get("pts") or []
        if len(pts) >= CAT_SERIES_N - 2 and h.get("annual") is not None:
            return False
        tried = h.get("tried") or ""
        if not tried:
            return True
        # 拿到过历史的 10 天后可再补；从来查不到的 30 天后再试，避免反复占用配额
        return tried <= (stale_long if len(pts) <= 2 else stale_short)

    boc = [c for c, r in sorted(items.items())
           if (r[2] == "a" or (r[1] or "").startswith("中银理财")) and need(c)]
    cw = [c for c, r in sorted(items.items())
          if r[2] == "b" and not (r[1] or "").startswith("中银理财") and need(c)]

    # ---- 中银理财官网接口 ----
    n_boc = 0
    boc_deadline = started + budget * 0.6
    for i in range(0, len(boc), 20):
        if time.time() > boc_deadline:
            break
        chunk = boc[i:i + 20]
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            resmap = dict(zip(chunk, ex.map(_fetch_bocwm_retry, chunk)))
        for code, res in resmap.items():
            h = hist.setdefault(code, {"pts": [], "annual": None, "n": 0, "tried": ""})
            if res and res[0]:
                recs = res[0]
                h["pts"] = [(r["date"], r["nav"]) for r in recs][-CAT_SERIES_N:]
                h["annual"] = compute_metrics(recs)["annual"]
                h["n"] = len(recs)
            h["tried"] = today
            n_boc += 1

    # 官网没查到的（含代销的中银理财子份额）交给中国理财网再试一次
    got = {c for c in boc if (hist.get(c) or {}).get("pts")}
    cw = cw + [c for c in boc if c not in got]

    # ---- 中国理财网（其他理财子公司）----
    n_cw = 0
    if cw and time.time() < started + budget:
        import threading
        tls = threading.local()

        def cw_one(code):
            try:
                if getattr(tls, "client", None) is None:
                    from chinawealth_api import ChinaWealthClient
                    tls.client = ChinaWealthClient()
                client = tls.client
            except Exception:
                return code, [], None, 0
            name = items[code][1]
            hit = None
            try:
                q = client.query_json("/product/getProductList", {
                    "orgName": "", "prodName": name, "prodRegCode": "",
                    "pageNum": 1, "pageSize": 10}, retries=2, retry_wait=4)
                lst = (q.get("data") or {}).get("list") or []
                hit = next((x for x in lst
                            if (x.get("subShareCode") or "").strip() == code), None)
            except Exception:
                hit = None
            pts, annual, n = [], None, 0
            if hit:
                try:
                    hist_list = client.get_net_value_history(hit.get("prodRegCode"), code)
                except Exception:
                    hist_list = []
                if hist_list:
                    pts = [(r["date"], r["nav"]) for r in hist_list][-CAT_SERIES_N:]
                    annual = compute_metrics(hist_list)["annual"]
                    n = len(hist_list)
            time.sleep(0.6)
            return code, pts, annual, n

        deadline = started + budget
        CHUNK = 12
        for i in range(0, len(cw), CHUNK):
            if time.time() > deadline:
                break
            chunk = cw[i:i + CHUNK]
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
                for code, pts, annual, n in ex.map(cw_one, chunk):
                    h = hist.setdefault(code, {"pts": [], "annual": None, "n": 0, "tried": ""})
                    if pts:
                        h["pts"] = pts
                        h["annual"] = annual
                        h["n"] = n
                    h["tried"] = today
                    n_cw += 1
    if n_boc or n_cw:
        print(f"  [产品库] 回填历史：中银理财 {n_boc} 只、其他机构 {n_cw} 只")
    return n_boc + n_cw


def build_catalog(output, b_catalog, conn=None, backfill=True, budget=None):
    """生成网页「添加产品」模糊搜索用的产品库。

    每行：[代码, 名称, 来源(a=中银理财/b=中行代销), 最新净值, 净值日期, 登记编码,
           指标[当日万份收益, 7日均, 14日均, 成立以来年化] 或 null, 近期序列点数]

    来源：中行官网代销当日快照全量 + 中国理财网中银理财全量清单 + 当前跟踪产品最新值。
    指标来自 cat_hist 里保存的「近期净值序列」：新加入表格但未进入每日跟踪清单的产品，
    靠这份序列也能显示万份收益与均线指标；缺历史的产品会在每次运行时自动回填。
    """
    if budget is None:
        try:
            budget = int(os.environ.get("CAT_BACKFILL_BUDGET", "300"))
        except ValueError:
            budget = 300
    cw = {}
    try:
        cw = json.loads(CW_MAP_FILE.read_text(encoding="utf-8")) if CW_MAP_FILE.exists() else {}
    except Exception:
        cw = {}

    items = {}
    for code, (name, nav, date) in (b_catalog or {}).items():
        reg = (cw.get(code) or {}).get("prod_reg_code") or ""
        items[code] = [code, name, "b", round(nav, 6) if nav is not None else None, date, reg, None, 0]

    bw = fetch_bocwm_catalog(conn)
    for code, x in (bw.get("items") or {}).items():
        reg = x.get("r") or (cw.get(code) or {}).get("prod_reg_code") or ""
        items[code] = [code, x.get("n") or code, "a", x.get("nav"), x.get("d") or "", reg, None, 0]

    # 已跟踪产品以本地数据为准（最新净值/名称更准确）
    for p in output.get("products", []):
        code = p["code"]
        m = p.get("metrics") or {}
        old = items.get(code)
        reg = (old[5] if old and old[5] else "") or (cw.get(code) or {}).get("prod_reg_code") or ""
        items[code] = [code, p.get("name") or code,
                       "a" if p.get("source") == "中银理财" else "b",
                       m.get("nav"), (m.get("date") or "")[:10], reg, None, 0]

    # 1) 每次运行都用当日快照补上最新一点
    hist = cat_hist_load(conn)
    for code, row in items.items():
        nav, date = row[3], row[4]
        if nav is None or not date:
            continue
        h = hist.setdefault(code, {"pts": [], "annual": None, "n": 0, "tried": ""})
        pts = [(d, v) for d, v in h["pts"] if d != date]
        pts.append((date, float(nav)))
        h["pts"] = sorted(pts)[-CAT_SERIES_N:]

    # 2) 回填缺历史的产品（每天限量，多跑几天补齐）
    if backfill and conn is not None:
        try:
            _backfill_series(conn, hist, items, budget=budget)
        except Exception as e:
            print(f"  [产品库] 历史回填异常: {e}")

    # 3) 落库 + 附指标
    for code, row in items.items():
        h = hist.get(code) or {}
        pts = h.get("pts") or []
        # 年化只用全历史回填值，避免把「记录了几天」当成成立以来年化
        row[6] = cat_metrics(pts, h.get("annual")) if pts else None
        row[7] = len(pts)
        if conn is not None:
            cat_hist_save(conn, code, pts, h.get("annual"), h.get("n"), h.get("tried") or "")
    if conn is not None:
        try:
            conn.commit()
        except Exception:
            pass

    rows = sorted(items.values(), key=lambda r: r[0])
    return {"updated_at": output.get("updated_at"), "count": len(rows), "items": rows}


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
    ap.add_argument("--catalog-only", action="store_true",
                    help="不抓净值，只刷新网页模糊搜索用的产品库")
    args = ap.parse_args()

    if args.catalog_only:
        conn = init_db()
        old = {"products": [], "updated_at": ""}
        if OUT_FILE.exists():
            try:
                old = json.loads(OUT_FILE.read_text(encoding="utf-8"))
            except Exception:
                pass
        print("=== 仅刷新产品搜索库 ===")
        _, b_catalog = parse_daixiao_pages(set())
        print(f"  中行代销在售产品 {len(b_catalog)} 只")
        catalog = build_catalog(old, b_catalog, conn=conn)
        sync_static_html(old, catalog)
        print(f"=== 完成：产品库 {catalog['count']} 只已嵌入 index.html ===")
        conn.close()
        return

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
    # 同时顺带拿到全部在售代销清单，用于生成网页模糊搜索用的产品库。
    b_results = {}
    b_catalog = {}
    if need_history:
        print(f"  扫描中行代销板块核对当日快照 {len(need_history)} 个...")
    b_results, b_catalog = parse_daixiao_pages(set(need_history))
    if need_history:
        print(f"  中行代销在售产品 {len(b_catalog)} 只（产品搜索库用）")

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
    catalog = None
    if not args.code:
        catalog = build_catalog(output, b_catalog, conn=conn)
        print(f"  ✓ 产品搜索库：{catalog['count']} 只")
    sync_static_html(output, catalog)
    conn.close()


def sync_static_html(output, catalog=None):
    """把最新数据同步内嵌到独立静态版 index.html，双击打开也能每天更新。

    catalog 为产品搜索库（模糊查询用），传入时才更新对应内嵌块。
    """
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
            html = new_html
        if catalog is not None:
            cat_payload = json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
            new_html, n = re.subn(
                r'(<script type="application/json" id="catalog-data">).*?(</script>)',
                lambda m: m.group(1) + cat_payload + m.group(2),
                html, count=1, flags=re.S)
            if n:
                html = new_html
        html_file.write_text(html, encoding="utf-8")
        print(f"  ✓ 已同步内嵌数据到 {html_file.name}（{len(html)//1024} KB）")
    except Exception as e:
        print(f"  ✗ 同步静态页失败: {e}")


if __name__ == "__main__":
    main()
