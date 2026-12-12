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

print("\n3b. 包 + sha256 一次传，两个文件都进请求")
sha = Path(d) / "memtk-9.9.9.tar.gz.sha256"
sha.write_text("deadbeef  memtk-9.9.9.tar.gz\n", encoding="utf-8")
sent = []


def many_opener(req, timeout):
    sent.append(req.data)
    return Resp(json.dumps({"code": 200, "message": "success", "data": None}))


many = U.upload_many([pkg, sha], conf, many_opener)
ok(len(many) == 2 and all(r["ok"] for r in many), "upload_many 返回两条成功")
ok(len(sent) == 2, "确实发了两次上传请求")
ok(b"memtk-9.9.9.tar.gz.sha256" in sent[1] and b"deadbeef" in sent[1],
   "第二个请求带 sha256 文件名和内容")
ok(b"memtk-9.9.9.tar.gz\"\r\n" in sent[0], "第一个请求仍是包本身")

print("\n3c. 运维脚本单独上传到指定目录/改名（update.sh 不随包走）")
seen2 = {}
def rename_opener(req, timeout):
    seen2["body"] = req.data
    return Resp(json.dumps({"code": 200, "message": "success", "data": None}))
c2 = dict(conf, target_dir="/opt/qqbot", _rename="update.sh")
r4 = U.upload(pkg, c2, rename_opener)
ok(r4["ok"] and "/opt/qqbot/update.sh" in r4["message"], "目标目录与改名生效", str(r4))
ok(b'name="path"\r\n\r\n/opt/qqbot' in seen2["body"], "远端目录进了 path 字段")
ok(b'filename="update.sh"' in seen2["body"], "远端文件名是 update.sh")

print("\n3d. 默认包目录是 /tmp/memtk（不再直接堆在 /tmp）")
src1 = (ROOT / "deploy" / "upload_1panel.py").read_text(encoding="utf-8")
sh1 = (ROOT / "deploy" / "update.sh").read_text(encoding="utf-8")
conf1 = json.loads((ROOT / "deploy" / "1panel.json").read_text(encoding="utf-8"))
ok('conf.get("target_dir") or "/tmp/memtk"' in src1, "上传脚本默认目录 /tmp/memtk")
ok('QQBOT_PKG_DIR:-/tmp/memtk' in sh1, "update.sh 选包目录 /tmp/memtk")
ok(conf1.get("target_dir") == "/tmp/memtk", "1panel.json 目标目录已改")

# 首次部署 /tmp/memtk 不存在，上传脚本要先建目录
def mkdir_opener(req, timeout):
    body = (req.data or b"").decode("utf-8", "replace")
    return Resp(json.dumps({"code": 200, "message": "success"}))
mr = U.ensure_dir(conf, mkdir_opener)
ok(mr["ok"] and "目录就绪" in mr["message"], "建目标目录不阻断上传", str(mr))
src3 = (ROOT / "deploy" / "upload_1panel.py").read_text(encoding="utf-8")
ok('ensure_dir(c)' in src3, "上传前调用建目录")

print("\n4. 配置没填就跳过，不影响打包")
ok(not U.ready(None), "没配置文件跳过")
ok(not U.ready({"enabled": True, "base_url": "https://1panel.example.com:9000",
                "api_key": "在这里填面板生成的 API-Key"}), "占位地址/密钥跳过")
ok(U.ready({"enabled": True, "base_url": "https://panel.real.test:9000",
            "api_key": "a-real-long-key"}), "填好的配置才上传")

print("\n4b. 打包后自动触发：写 pending 请求（自动更新，无需私聊）")
spec2 = importlib.util.spec_from_file_location("memtk_setup", ROOT / "deploy" / "setup_update_bridge.py")
S = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(S)

calls = []
def trigger_opener(req, timeout):
    calls.append(req.data)
    body = (req.data or b"").decode("utf-8", "replace")
    if "/files/content" in req.full_url:
        return Resp(json.dumps({"code": 200, "data": {"content": "{}"}}))
    return Resp(json.dumps({"code": 200, "message": "success"}))

tconf = dict(conf)
tr = S.trigger_update(tconf, trigger_opener)
ok(tr["ok"] and tr["action"] == "triggered", "空信箱→自动触发成功", str(tr))
saved = []
for c in calls:
    try:
        d0 = json.loads(c.decode("utf-8", "replace"))
    except Exception:
        continue
    content = d0.get("content")
    if isinstance(content, str) and '"state"' in content:
        saved.append(content)
ok(len(saved) == 1 and '"state": "pending"' in saved[0], "写进去的是 pending 请求", str(saved)[:120])
ok(saved and '"qq": ""' in saved[0], "自动触发不带发起号（回报回落管理号）")

# 已有未完成请求时跳过，避免重复更新
def busy_opener(req, timeout):
    if "/files/content" in req.full_url:
        return Resp(json.dumps({"code": 200, "data": {"content": '{"state":"running"}'}}))
    return Resp(json.dumps({"code": 200}))
tr2 = S.trigger_update(tconf, busy_opener)
ok(tr2["ok"] and tr2["action"] == "skip", "已有 running 就跳过，不重复触发", str(tr2))

# pack.py 上传成功后要调 --trigger
src2 = (ROOT / "deploy" / "pack.py").read_text(encoding="utf-8")
ok('"--trigger"' in src2 and "uploaded and trig.exists()" in src2,
   "pack.py 上传成功后自动调触发脚本")

print("\n5. 配置文件不进发布包")
spec = importlib.util.spec_from_file_location("memtk_pack", ROOT / "deploy" / "pack.py")
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)
files = [p.name for p in P.collect()]
ok("1panel.json" not in files, "带密钥的配置不进包")
ok("upload_1panel.py" in files, "上传脚本进包")
ok("bot_config.example.json" in files, "原有示例配置仍进包")

# pack.py 打包后要把包和它对应的 .sha256 一起交给上传脚本
src = (ROOT / "deploy" / "pack.py").read_text(encoding="utf-8")
ok('str(DIST / (name + ".sha256"))' in src,
   "pack.py 调用上传时带上了 sha256 路径")

print()
if fails:
    print(f"{len(fails)} 项失败：{fails}")
    sys.exit(1)
print("全部通过")
