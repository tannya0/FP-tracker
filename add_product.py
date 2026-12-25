#!/usr/bin/env python3
"""添加一个理财产品到跟踪清单并立即抓取其净值历史。

用法：
    python3 add_product.py 109064V

流程：写入 products.json → 调用 fetch_networth.py --code 单抓 → 校验是否抓到数据。
抓取失败会自动把该代码从 products.json 移除（保持清单干净）。
供 GitHub Actions（add-product 工作流）与本地命令行共同使用。
"""
import json
import re
import subprocess
import sys

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PRODUCTS_FILE = BASE_DIR / "products.json"
OUT_FILE = BASE_DIR / "data" / "networth.json"
CODE_RE = re.compile(r"^[A-Za-z0-9]{4,16}$")


def read_cfg():
    return json.loads(PRODUCTS_FILE.read_text(encoding="utf-8"))


def write_cfg(cfg):
    PRODUCTS_FILE.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    if len(sys.argv) < 2:
        print("用法: python3 add_product.py <产品代码>")
        return 2
    code = sys.argv[1].strip().upper()
    if not CODE_RE.match(code):
        print(f"产品代码格式不合法: {code}（应为 4~16 位字母数字）")
        return 2

    cfg = read_cfg()
    existed = any(p["code"] == code for p in cfg["products"])
    if not existed:
        cfg["products"].append({"code": code, "name": ""})
        write_cfg(cfg)
        print(f"已加入跟踪清单: {code}")

    print(f"开始抓取 {code} ...")
    proc = subprocess.run(
        [sys.executable, str(BASE_DIR / "fetch_networth.py"), "--code", code],
        capture_output=True, text=True)
    out = (proc.stdout or "") + (proc.stderr or "")
    # 打印关键行，避免日志过长
    for line in out.splitlines():
        if any(k in line for k in ("✓", "✗", "源C", "源B", "开始抓取", "完成", "失败")):
            print(line)

    hit = None
    if OUT_FILE.exists():
        data = json.loads(OUT_FILE.read_text(encoding="utf-8"))
        hit = next((p for p in data.get("products", []) if p["code"] == code), None)

    if hit and hit.get("count"):
        print(f"==RESULT== OK|{code}|{hit['name']}|{hit['source']}|{hit['count']}")
        return 0

    # 失败回滚：从清单移除（原先就存在的保留）
    if not existed:
        cfg = read_cfg()
        cfg["products"] = [p for p in cfg["products"] if p["code"] != code]
        write_cfg(cfg)
        print(f"==RESULT== FAIL|{code}|未获取到净值，已从清单移除")
    else:
        print(f"==RESULT== FAIL|{code}|刷新失败，保留原有数据")
    return 1


if __name__ == "__main__":
    sys.exit(main())
