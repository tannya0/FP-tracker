#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
中银理财净值跟踪 - Web 服务
提供网页展示 + 产品增删 API + 手动刷新

启动：python3 app.py   然后访问 http://localhost:8866
"""

import json
import subprocess
import sys
from pathlib import Path

from flask import Flask, render_template, jsonify, request

BASE_DIR = Path(__file__).resolve().parent
PRODUCTS_FILE = BASE_DIR / "products.json"
DATA_FILE = BASE_DIR / "data" / "networth.json"
FETCH_SCRIPT = BASE_DIR / "fetch_networth.py"

app = Flask(__name__)


def read_products():
    return json.loads(PRODUCTS_FILE.read_text(encoding="utf-8"))


def write_products(cfg):
    PRODUCTS_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def run_fetch():
    """调用抓取脚本，返回 (success, message)。"""
    try:
        r = subprocess.run([sys.executable, str(FETCH_SCRIPT)],
                           capture_output=True, text=True, timeout=240)
        if r.returncode == 0:
            return True, "抓取完成"
        return False, r.stderr[-500:] or r.stdout[-500:]
    except Exception as e:
        return False, str(e)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/data")
def api_data():
    if not DATA_FILE.exists():
        return jsonify({"updated_at": "", "products": []})
    return jsonify(json.loads(DATA_FILE.read_text(encoding="utf-8")))


@app.route("/api/products")
def api_products():
    return jsonify(read_products()["products"])


@app.route("/api/add", methods=["POST"])
def api_add():
    """添加产品：写配置 -> 抓取 -> 返回是否识别成功。"""
    code = (request.json.get("code") or "").strip().upper()
    if not code:
        return jsonify({"ok": False, "msg": "产品代码不能为空"})
    cfg = read_products()
    if any(p["code"] == code for p in cfg["products"]):
        return jsonify({"ok": False, "msg": f"{code} 已在跟踪列表中"})
    cfg["products"].append({"code": code, "name": ""})
    write_products(cfg)

    ok, msg = run_fetch()
    data = json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else {"products": []}
    hit = next((p for p in data["products"] if p["code"] == code), None)
    if hit:
        return jsonify({"ok": True, "msg": "已添加并抓取成功",
                        "name": hit["name"], "source": hit["source"], "count": hit["count"]})
    # 未识别则回滚
    cfg = read_products()
    cfg["products"] = [p for p in cfg["products"] if p["code"] != code]
    write_products(cfg)
    return jsonify({"ok": False, "msg": "未能识别该产品代码，请确认代码是否正确（滚动到底部有说明）"})


@app.route("/api/remove", methods=["POST"])
def api_remove():
    code = (request.json.get("code") or "").strip().upper()
    cfg = read_products()
    before = len(cfg["products"])
    cfg["products"] = [p for p in cfg["products"] if p["code"] != code]
    write_products(cfg)
    run_fetch()
    return jsonify({"ok": len(cfg["products"]) < before, "msg": "已删除"})


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    ok, msg = run_fetch()
    return jsonify({"ok": ok, "msg": msg})


if __name__ == "__main__":
    print("启动服务：http://localhost:8866")
    app.run(host="0.0.0.0", port=8866, debug=False, threaded=True)
