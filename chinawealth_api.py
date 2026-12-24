#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
中国理财网·理财行业统一信息披露平台（xinxipilu.chinawealth.com.cn）客户端

官方统一披露源，覆盖全部 32 家理财公司，可按产品名称精确匹配登记编码
(prodRegCode) 与份额代码 (subShareCode)，再拉取该份额自成立以来的完整净值历史。

协议要点（复现自前端 JS）：
  1. RSA-1024 密钥交换：客户端生成密钥对，公钥发 /m/n，服务端返回用公钥加密的
     AES 密钥，客户端用私钥解密得到 manageKey（AES-256 密钥，base64）。
  2. 每次业务请求：JSON 字符串用 AES-ECB-PKCS7 加密，附 X-Nonce / X-Timestamp /
     X-Sign（SHA256 排序拼接 + 固定 signKey）请求头。
  3. 首次调用 /product/getInitData 获取服务端下发的 RSA 私钥 licenseStr，
     后续请求对明文做 SHA256withRSA 签名放入 signature 头。
  4. 平台有频率限制（503），需控制节奏并退避重试。
"""

import base64
import hashlib
import json
import random
import string
import time
import requests

from cryptography.hazmat.primitives.asymmetric import rsa, padding
from cryptography.hazmat.primitives import serialization, hashes
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

SIGN_KEY = "hold?fish:palm"
BASE = "https://xinxipilu.chinawealth.com.cn/lcxp-platService"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


class ChinaWealthClient:
    def __init__(self, timeout=25):
        self.timeout = timeout
        self.s = requests.Session()
        self.h = {
            "User-Agent": UA,
            "Content-Type": "application/json;charset=UTF-8",
            "Referer": "https://xinxipilu.chinawealth.com.cn/",
            "Accept": "application/json, text/plain, */*",
        }
        self._handshake()

    def _uuid(self):
        chars = "0123456789abcdef"
        a = [random.choice(chars) for _ in range(36)]
        a[14] = "4"
        a[19] = random.choice(chars[8:12])
        return "".join(a)

    def _handshake(self):
        """RSA 密钥交换 + 获取 licenseStr。"""
        self.captcha_id = self._uuid()
        key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        pub = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        r = self.s.post(BASE + "/m/n",
                        data=json.dumps(base64.b64encode(pub).decode()),
                        headers=self.h, timeout=self.timeout)
        self.aes_key = base64.b64decode(
            key.decrypt(base64.b64decode(r.text.strip()), padding.PKCS1v15()))
        self.license_str = None
        code, txt = self.query("/product/getInitData", {})
        try:
            d = json.loads(txt)
            if d.get("code") == 200:
                self.license_str = d.get("data")
        except Exception:
            pass

    def _aes_encrypt(self, text):
        return base64.b64encode(
            AES.new(self.aes_key, AES.MODE_ECB).encrypt(pad(text.encode(), 16))
        ).decode()

    def _gen_sign(self, params):
        s = "".join(f"{k}={params[k]}&" for k in sorted(params)) + "signKey=" + SIGN_KEY
        return hashlib.sha256(s.encode()).hexdigest()

    def _rsa_sign(self, data_str):
        priv = serialization.load_pem_private_key(self.license_str.encode(), password=None)
        return base64.b64encode(
            priv.sign(data_str.encode(), padding.PKCS1v15(), hashes.SHA256())
        ).decode()

    def query(self, path, obj):
        """发一次加密签名请求，返回 (http_code, text)。"""
        transformed = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        enc = self._aes_encrypt(transformed)
        ts = str(int(time.time() * 1000))
        nonce = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
        h = dict(self.h)
        h.update({
            "X-Nonce": nonce,
            "X-Timestamp": ts,
            "X-Sign": self._gen_sign({"data": enc, "timestamp": ts, "nonce": nonce}),
            "lcxp-uuid": self.captcha_id,
        })
        if self.license_str:
            h["signature"] = self._rsa_sign(transformed)
        r = self.s.post(BASE + path, data=enc, headers=h, timeout=self.timeout)
        return r.status_code, r.text

    def query_json(self, path, obj, retries=3, retry_wait=6):
        """带 503 退避重试的 JSON 请求，返回解析后的 dict。"""
        for attempt in range(retries):
            try:
                code, txt = self.query(path, obj)
                if code == 200 and txt.lstrip().startswith("{"):
                    return json.loads(txt)
            except Exception:
                pass
            if attempt < retries - 1:
                time.sleep(retry_wait * (attempt + 1))
                # 503 通常是会话/限流问题，重建握手
                try:
                    self._handshake()
                except Exception:
                    pass
        return {}

    def find_product(self, name, retry_wait=6):
        """按产品名称精确匹配，返回 (prodRegCode, subShareCode, 平台名) 或 None。"""
        d = self.query_json("/product/getProductList", {
            "orgName": "", "prodName": name, "prodRegCode": "",
            "pageNum": 1, "pageSize": 20,
        }, retries=3, retry_wait=retry_wait)
        data = d.get("data") or {}
        lst = data.get("list") or []
        if not lst:
            return None
        # 精确名称优先
        for x in lst:
            if x.get("prodName") == name:
                return x.get("prodRegCode"), x.get("subShareCode"), x.get("prodName")
        # 否则取第一条（名称高度相似）
        x = lst[0]
        return x.get("prodRegCode"), x.get("subShareCode"), x.get("prodName")

    def get_net_value_history(self, prod_reg_code, sub_share_code, retry_wait=6):
        """拉取该份额自成立以来的完整净值历史，返回记录列表。"""
        d = self.query_json("/product/getNetValueLine", {
            "subShareCode": sub_share_code,
            "timeType": "1",
            "prodRegCode": prod_reg_code,
        }, retries=3, retry_wait=retry_wait)
        line = (d.get("data") or {}).get("prodNetValueLine") or []
        recs = []
        for x in line:
            date = (x.get("netValueDate") or "")[:10]
            nav = x.get("shareNetVal")
            if not date or nav in (None, ""):
                continue
            try:
                navf = float(nav)
            except ValueError:
                continue
            cum = x.get("acumltNetVal")
            recs.append({
                "date": date,
                "nav": navf,
                "cum": float(cum) if cum not in (None, "") else navf,
                "yieldSevenDay": x.get("yieldSevenDay") or None,
                "yieldPerMyriad": x.get("yieldPerMyriad") or None,
            })
        # 按日期升序去重
        dedup = {r["date"]: r for r in recs}
        return [dedup[k] for k in sorted(dedup)]


if __name__ == "__main__":
    c = ChinaWealthClient()
    print("握手成功, licenseStr:", bool(c.license_str))
    hit = c.find_product("招银理财招睿增利（指南针）30天持有期3号固定收益类理财计划")
    print("匹配:", hit)
    if hit:
        hist = c.get_net_value_history(hit[0], hit[1])
        print("历史条数:", len(hist), "| 首:", hist[0] if hist else None, "| 末:", hist[-1] if hist else None)
