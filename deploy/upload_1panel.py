#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把打好的更新包通过 1Panel API 传到服务器 /tmp/memtk（只上传，不执行更新）。

接口依据官方文档 + 后端源码核实：
  · 鉴权 header：1Panel-Token / 1Panel-Timestamp
    https://docs.fit2cloud.com/1panel/dev_manual/api_manual/
    新接入推荐 HMAC-SHA256：hmac_sha256(API-Key, '1panel:' + 秒级时间戳)
    老版本兼容 MD5：md5('1panel' + API-Key + 秒级时间戳)
  · 上传接口：POST {base_url}{api_prefix}/files/upload，multipart/form-data
    文件字段名 file、目标目录字段名 path、覆盖开关 overwrite
    源码 backend/app/api/v1/file.go 的 UploadFiles
  · 业务错误是 HTTP 200 + body.code != 200，不能只看状态码

配置文件 deploy/1panel.json（地址/密钥只放这里，绝不进发布包）。
用法：
    python deploy/upload_1panel.py                    # 传 dist 里最新的包
    python deploy/upload_1panel.py dist/memtk-1.18.1.tar.gz
配置没填时不报错、不阻断打包，只提示一行。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONF = Path(os.environ.get("MEMTK_1PANEL_CONF") or (ROOT / "deploy" / "1panel.json"))

# 这些值说明用户还没填，跳过而不是拿假密钥去请求
# 注意别把空串放进来："" in any_string 永远是 True，会把所有配置都判成没填
PLACEHOLDERS = ("填", "replace", "example", "your_", "change", "xxx", "todo")


def load_conf(path: Path | None = None) -> dict | None:
    p = Path(path or CONF)
    if not p.exists():
        return None
    try:
        c = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"  [1panel] 配置读不了：{type(e).__name__}: {e}")
        return None
    return c if isinstance(c, dict) else None


def ready(c: dict | None) -> bool:
    """配置填好了才传。没填/关掉都当跳过。"""
    if not c or not c.get("enabled", True):
        return False
    key = str(c.get("api_key") or "").strip()
    url = str(c.get("base_url") or "").strip()
    if any(x in key.lower() for x in PLACEHOLDERS) or len(key) < 8:
        return False
    if any(x in url.lower() for x in ("example", "replace", "your_", "xxx")):
        return False
    return url.startswith(("http://", "https://"))


def sign(api_key: str, ts: str, auth: str = "hmac") -> str:
    """两种官方算法都支持；默认推荐 HMAC-SHA256。"""
    if str(auth).lower() in ("md5", "legacy"):
        return hashlib.md5(f"1panel{api_key}{ts}".encode()).hexdigest()
    return hmac.new(api_key.encode(), f"1panel:{ts}".encode(),
                    hashlib.sha256).hexdigest()


def multipart(fields: dict, file_name: str, file_data: bytes) -> tuple[str, bytes]:
    """手工拼 multipart，零第三方依赖。字段名按 1Panel 后端源码。"""
    b = "----memtk" + uuid.uuid4().hex
    buf = bytearray()
    for k, v in fields.items():
        buf += (f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n"
                f"{v}\r\n").encode("utf-8")
    buf += (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{file_name}\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n").encode("utf-8")
    buf += file_data
    buf += f"\r\n--{b}--\r\n".encode("utf-8")
    return b, bytes(buf)


def upload(package: Path | str, conf: dict, opener=None) -> dict:
    """传一个包。opener 可注入用于测试；返回 {"ok":..., "message":...}。"""
    p = Path(package)
    if not p.exists():
        return {"ok": False, "message": f"包不存在：{p}"}
    key = str(conf.get("api_key") or "").strip()
    base = str(conf.get("base_url") or "").rstrip("/")
    prefix = str(conf.get("api_prefix") or "/api/v2").rstrip("/")
    url = base + prefix + "/files/upload"
    dest = str(conf.get("target_dir") or "/tmp/memtk")
    # 1Panel 后端要求 path 里带 "/"，否则直接 BadRequest
    if "/" not in dest:
        dest = "/" + dest
    ts = str(int(time.time()))
    # 运维脚本单独上传时可能需要改远端文件名（本地 staging 名 → update.sh）
    remote_file = str(conf.get("_rename") or p.name)
    boundary, body = multipart(
        {"path": dest, "overwrite": "true" if conf.get("overwrite", True) else "false"},
        remote_file, p.read_bytes())
    headers = {
        "1Panel-Token": sign(key, ts, conf.get("auth", "hmac")),
        "1Panel-Timestamp": ts,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    ctx = None
    if not conf.get("verify_ssl", True):
        ctx = ssl._create_unverified_context()
    try:
        open_it = opener or urllib.request.urlopen
        with open_it(req, timeout=float(conf.get("timeout", 30))) as r:
            text = r.read().decode("utf-8", "replace")
        try:
            data = json.loads(text)
        except Exception:
            return {"ok": False, "message": f"返回不是 JSON：{text[:120]}"}
        code = data.get("code")
        if code == 200:
            return {"ok": True, "message": f"已上传到 {dest}/{remote_file}"}
        return {"ok": False,
                "message": f"1Panel 返回 code={code}：{data.get('message') or text[:120]}"}
    except urllib.error.HTTPError as e:
        return {"ok": False, "message": f"HTTP {e.code}（检查 API 接口是否启用、IP 白名单、api_prefix）"}
    except Exception as e:
        return {"ok": False, "message": f"{type(e).__name__}: {str(e)[:160]}"}


def ensure_dir(conf: dict, opener=None) -> dict:
    """确保目标目录存在。1Panel 上传接口不会自动建多级目录，/tmp/memtk
    首次部署时不存在会直接失败，所以传包前先建一次（已存在会返回非 200，
    当作成功忽略）。"""
    dest = str(conf.get("target_dir") or "/tmp/memtk")
    if "/" not in dest:
        dest = "/" + dest
    ts = str(int(time.time()))
    headers = {
        "1Panel-Token": sign(str(conf.get("api_key") or ""), ts, conf.get("auth", "hmac")),
        "1Panel-Timestamp": ts,
        "Content-Type": "application/json",
    }
    url = str(conf.get("base_url") or "").rstrip("/") + \
        str(conf.get("api_prefix") or "/api/v2").rstrip("/") + "/files"
    body = json.dumps({"path": dest, "isDir": True, "mode": 0o755}).encode()
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    ctx = None
    if not conf.get("verify_ssl", True):
        ctx = ssl._create_unverified_context()
    try:
        with (opener or urllib.request.urlopen)(req,
                timeout=float(conf.get("timeout", 30))) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        return {"ok": True, "message": "目录就绪：" + dest, "code": d.get("code")}
    except Exception as e:
        # 建目录失败不直接判定致命——目录可能已存在（面板返回业务错），
        # 让后续上传自己报错更准确
        return {"ok": True, "message": "建目录跳过（%s）" % type(e).__name__,
                "code": None}


def latest_package() -> Path | None:
    ps = sorted((ROOT / "dist").glob("memtk-*.tar.gz"),
                key=lambda p: p.stat().st_mtime, reverse=True)
    return ps[0] if ps else None


def upload_many(paths, conf: dict, opener=None) -> list[dict]:
    """一次传多个文件（包 + 它对应的 .sha256），逐个返回 {"ok", "message"}。"""
    return [upload(p, conf, opener) for p in paths]


def main() -> int:
    c = load_conf()
    # --ops：把运维脚本（update.sh 等）单独送到服务器的 /opt/qqbot/。
    # update.sh 在 deploy/ 里，而服务器 rsync 排除 deploy/，靠包永远带不上去。
    # 路径写死在代码里，不收命令行参数——Git Bash 会把 `/opt/qqbot` 这种
    # 参数自动转成 Windows 路径（C:/.../PortableGit/opt/qqbot），传错地方。
    # 可选 --dir <目录> --name <文件名> 供测试/特殊场景用（同样有上述转换风险）。
    remote_dir = remote_name = None
    argv = list(sys.argv[1:])
    if "--ops" in argv:
        argv.remove("--ops")
        remote_dir = "/opt/qqbot"
        # 文件名沿用源文件（update.sh 就是 update.sh），不改名
    for flag, key in (("--dir", "dir"), ("--name", "name")):
        if flag in argv:
            i = argv.index(flag)
            if i + 1 < len(argv):
                val = argv.pop(i + 1)
                argv.pop(i)
                if key == "dir":
                    remote_dir = val
                else:
                    remote_name = val
    if remote_dir:
        c = dict(c or {})
        c["target_dir"] = remote_dir
    if remote_name:
        c = dict(c or {})
        c["_rename"] = remote_name
    args = [Path(x) for x in argv]
    if args:
        pkgs = args
    else:
        p = latest_package()
        pkgs = [p] if p else []
    if not pkgs:
        print("  [1panel] dist 下没有包，先跑 python deploy/pack.py")
        return 0
    if not c:
        print(f"  [1panel] 没找到配置文件 {CONF}，跳过上传（不影响打包）")
        return 0
    if not ready(c):
        print(f"  [1panel] 配置没填完整，跳过上传。改 {CONF}")
        return 0
    ensure_dir(c)
    results = upload_many(pkgs, c)
    for r in results:
        print(("  [1panel] " if r["ok"] else "  [1panel] 上传失败：") + r["message"])
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
