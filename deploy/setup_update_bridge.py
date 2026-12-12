#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""装好「自动更新」的宿主机侧 watcher（用 1Panel API，零 SSH）。

做三件事：
  1. 用 /files/upload 把 update_bridge.py 放到 /opt/qqbot/app/（它必须跟机器人代码在一起，
     因为机器人容器 import 它；rsync 会把根目录 *.py 同步进 app）；
  2. 用 /files/content + /files/save 写 /etc/cron.d/memtk-update，
     让系统 crond 每分钟调一次 watch；
  3. --trigger：打包上传后自动写一条 pending 请求（不再需要 QQ 私聊 #更新）。

  本脚本只做文件写入，不执行更新——更新由系统 crond 的 watch 完成。

为什么不用 1Panel「计划任务」：实测这台面板 /cronjobs/handle 返回 success 但
不产生执行记录、script 也不落盘，不可靠；系统 crond 是确定的。

用法：python deploy/setup_update_bridge.py           # 装 watcher + cron
      python deploy/setup_update_bridge.py --remove # 卸载 cron（保留脚本）
      python deploy/setup_update_bridge.py --trigger # 自动触发一次更新（打包后调用）
配置读 deploy/1panel.json（已 gitignore）。密钥只在本机。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import upload_1panel as U

APP = "/opt/qqbot/app/update_bridge.py"
CRON = "/etc/cron.d/memtk-update"
BRIDGE = "/opt/qqbot/data/update_bridge.json"
CRON_LINE = ("* * * * * root /usr/bin/python3 /opt/qqbot/app/update_bridge.py watch "
             ">> /var/log/memtk-update.log 2>&1\n")


def api(cfg: dict, path: str, body: dict | None = None, method: str = "POST",
        opener=None) -> dict:
    ts = str(int(time.time()))
    headers = {
        "1Panel-Token": U.sign(cfg["api_key"], ts, cfg.get("auth", "hmac")),
        "1Panel-Timestamp": ts,
        "Content-Type": "application/json",
    }
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + cfg.get("api_prefix", "/api/v2").rstrip("/") + path,
        data=data, headers=headers, method=method)
    with (opener or urllib.request.urlopen)(req, timeout=float(cfg.get("timeout", 30))) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def remove_cron(cfg: dict) -> dict:
    """通过 API 删除 cron 文件（系统 crond 会在下一分钟自然失效）。"""
    return api(cfg, "/files/del", {"paths": [CRON]})


def read_bridge(cfg: dict, opener=None) -> dict:
    """读现有信箱状态；文件不存在或读不懂都当作空，不阻断触发。"""
    try:
        d = api(cfg, "/files/content", {"path": BRIDGE}, opener=opener)
        if d.get("code") != 200:
            return {}
        content = ((d.get("data") or {}).get("content") or "")
        obj = json.loads(content)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def trigger_update(cfg: dict, opener=None) -> dict:
    """打包上传后自动触发一次更新：往信箱写一条 pending 请求。

    qq 留空——这是自动触发，没有「发起号」；机器人回报时会自动回落到
    配置里的管理号（见 qq_chat.report_update_result）。

    已有未完成请求（pending/running）就跳过，避免重复执行。cron 每分钟
    领走 pending，最多约 1 分钟后开始更新。
    """
    cur = read_bridge(cfg, opener)
    if cur.get("state") in ("pending", "running"):
        return {"ok": True, "action": "skip",
                "message": "已有更新在进行中（%s），不重复触发" % cur.get("state")}
    now = time.time()
    req = {
        "version": 1,
        "id": time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + "-auto",
        "qq": "",
        "requested_at": now,
        "state": "pending",
        "started_at": 0,
        "finished_at": 0,
        "ok": False,
        "summary": "",
        "reported": False,
    }
    content = json.dumps(req, ensure_ascii=False, indent=2) + "\n"
    # 文件不存在时 /files/save 会失败，先用 /files 建一个空的
    api(cfg, "/files", {"path": BRIDGE, "content": "", "mode": 0o644}, opener=opener)
    r = api(cfg, "/files/save", {"path": BRIDGE, "content": content}, opener=opener)
    if r.get("code") != 200:
        return {"ok": False, "action": "fail",
                "message": "写更新请求失败：" + str(r.get("message"))}
    return {"ok": True, "action": "triggered",
            "message": "已自动触发更新，cron 每分钟检查，完成后私信管理号"}


def setup(cfg: dict) -> dict:
    # 上传桥接脚本到 /opt/qqbot/app/（和 update.sh 用的 app 目录是同一份）
    r = U.upload(ROOT / "update_bridge.py", dict(cfg, target_dir="/opt/qqbot/app"))
    if not r["ok"]:
        return {"ok": False, "message": "上传 update_bridge.py 失败：" + r["message"]}
    # 写 cron 文件：1Panel /files/save 需要先有文件，不存在就用 /files 创建
    api(cfg, "/files", {"path": CRON, "content": "", "mode": 0o644})
    r2 = api(cfg, "/files/save", {"path": CRON, "content": CRON_LINE})
    if r2.get("code") != 200:
        return {"ok": False, "message": "写 cron 失败：" + str(r2.get("message"))}
    return {"ok": True, "message": f"已装好：{APP} + cron（每分钟）"}


def main() -> int:
    ap = argparse.ArgumentParser(description="安装/卸载自动更新桥接的宿主机 watcher")
    ap.add_argument("--remove", action="store_true", help="卸载 cron（保留脚本）")
    ap.add_argument("--trigger", action="store_true", help="自动触发一次更新（写 pending 请求）")
    a = ap.parse_args()
    cfg = U.load_conf()
    if not cfg or not U.ready(cfg):
        print("deploy/1panel.json 没填好，先填。")
        return 1
    if a.trigger:
        r = trigger_update(cfg)
        tag = "[trigger] "
    else:
        r = remove_cron(cfg) if a.remove else setup(cfg)
        tag = "[setup] "
    print((tag if r["ok"] else "[失败] ") + r["message"])
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
