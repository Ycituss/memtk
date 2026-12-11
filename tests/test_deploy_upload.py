#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1Panel 自动上传测试：签名 / multipart / 业务码 / 配置兜底 / 不进包。全程不打网络。"""
import hashlib
import hmac
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))
import upload_1panel as U

fails = []


def ok(cond, name, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        fails.append(name)


class Resp:
    def __init__(self, text):
        self.text = text

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.text.encode("utf-8")


print("1. 官方两种签名算法")
key, ts = "abcdefgh1234567890", "1700000000"
ok(U.sign(key, ts, "hmac") == hmac.new(key.encode(), f"1panel:{ts}".encode(),
                                      hashlib.sha256).hexdigest(), "HMAC-SHA256 = md5 之外的推荐算法")
ok(U.sign(key, ts, "md5") == hashlib.md5(f"1panel{key}{ts}".encode()).hexdigest(),
   "MD5 旧版兼容：1panel + key + ts（无冒号）")
ok(U.sign(key, ts, "hmac") != U.sign(key, ts, "md5"), "两种算法不同，别把冒号写错")

print("\n2. multipart 字段按后端源码")
b, body = U.multipart({"path": "/tmp", "overwrite": "true"}, "memtk-9.9.9.tar.gz", b"PK\x03\x04")
s = body.decode("utf-8", "replace")
ok(f"boundary={b}" not in s and f"--{b}" in s, "边界一致")
ok('name="file"' in s and 'filename="memtk-9.9.9.tar.gz"' in s, "文件字段名 file")
ok('name="path"' in s and "/tmp" in s, "目标目录字段名 path")
ok('name="overwrite"' in s, "覆盖开关字段名 overwrite")

print("\n3. 上传请求与业务码")
d = tempfile.mkdtemp()
pkg = Path(d) / "memtk-9.9.9.tar.gz"
pkg.write_bytes(b"fake package")
conf = {"base_url": "https://panel.test:8888", "api_prefix": "/api/v2",
        "api_key": key, "auth": "hmac", "target_dir": "/tmp", "overwrite": True,
        "verify_ssl": True, "timeout": 5}
seen = {}


def opener(req, timeout):
    seen["url"] = req.full_url
    seen["headers"] = {k.lower(): v for k, v in req.headers.items()}
    seen["body"] = req.data
    seen["timeout"] = timeout
    return Resp(json.dumps({"code": 200, "message": "success", "data": None}))


r = U.upload(pkg, conf, opener)
ok(r["ok"], "code=200 算成功", str(r))
ok(seen["url"] == "https://panel.test:8888/api/v2/files/upload", "URL 拼接", seen["url"])
ok(seen["headers"].get("1panel-token") == U.sign(key, seen["headers"]["1panel-timestamp"], "hmac"),
   "header 带签名和时间戳")
ok(seen["timeout"] == 5, "超时传到了请求")
ok(b"memtk-9.9.9.tar.gz" in seen["body"], "包内容进了请求体")

r2 = U.upload(pkg, conf, lambda req, timeout: Resp(json.dumps({"code": 401, "message": "API 接口密钥错误"})))
ok(not r2["ok"] and "401" in r2["message"], "HTTP 200 + body.code!=200 要当失败", str(r2))
r3 = U.upload(pkg, conf, lambda req, timeout: Resp("not json"))
ok(not r3["ok"], "返回非 JSON 不当成功")

print("\n4. 配置没填就跳过，不影响打包")
ok(not U.ready(None), "没配置文件跳过")
ok(not U.ready({"enabled": True, "base_url": "https://1panel.example.com:9000",
                "api_key": "在这里填面板生成的 API-Key"}), "占位地址/密钥跳过")
ok(U.ready({"enabled": True, "base_url": "https://panel.real.test:9000",
            "api_key": "a-real-long-key"}), "填好的配置才上传")

print("\n5. 配置文件不进发布包")
spec = importlib.util.spec_from_file_location("memtk_pack", ROOT / "deploy" / "pack.py")
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)
files = [p.name for p in P.collect()]
ok("1panel.json" not in files, "带密钥的配置不进包")
ok("upload_1panel.py" in files, "上传脚本进包")
ok("bot_config.example.json" in files, "原有示例配置仍进包")

print()
if fails:
    print(f"{len(fails)} 项失败：{fails}")
    sys.exit(1)
print("全部通过")
