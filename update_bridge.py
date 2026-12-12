#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""私聊 #更新 与宿主机 update.sh 之间的文件信箱。

为什么是文件，不是直接调用：
  · 机器人跑在 qq-chat 容器里，只挂了 /app 和 /data，没有 docker.sock，
    碰不到宿主机的 /opt/qqbot/update.sh；
  · 更新会 force-recreate qq-chat，机器人进程当场被杀，没法「边执行边等结果」。
所以走 /data 下的一个 JSON 状态文件：容器和宿主机都看得见它，重启也不丢。

状态流转（单文件状态机，路径默认 /data/update_bridge.json）：
    pending  机器人写，带发起 QQ
      ↓ watcher（宿主机 crond，每分钟）原子抢占
    running  watcher 执行 update.sh
      ↓
    done / fail  watcher 写回简化日志
      ↓ 机器人 worker 每轮检查，私聊发起号
    reported=true（不再重复私聊）

防重复的两道闸：
  1. 机器人只在「没有未完成请求」时才接受新的 #更新；
  2. watcher 用 os.replace 原子把 pending 改成 running，抢到的那一个才执行；
  3. 回报后写 reported，进程重启也不会把同一条日志再发一遍。

命令行（给宿主机计划任务用）：
    python /opt/qqbot/app/update_bridge.py watch      # 处理一次 pending 请求
    python /opt/qqbot/app/update_bridge.py check      # 打印待回报的结果（调试用）

环境变量 MEMTK_BRIDGE 可覆盖状态文件路径，仅供测试；线上别设。
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# 容器里看到的是 /data，宿主机上同一目录是 /opt/qqbot/data。
# 同一个脚本两处都要跑（容器里 import 用、宿主机 cron 用），按存在的目录自动选。
DEFAULT_BRIDGE = "/data/update_bridge.json"
if not os.path.isdir("/data") and os.path.isdir("/opt/qqbot/data"):
    DEFAULT_BRIDGE = "/opt/qqbot/data/update_bridge.json"
# 更新历史：每次更新完成追加一条，给私聊 #版本 看「最近几次更新」。
# 跟信箱同目录（容器 /data、宿主机 /opt/qqbot/data，是同一份 bind mount）。
HISTORY_NAME = "update_history.json"
HISTORY_KEEP = 10
# 更新脚本在宿主机上的位置（不在容器里，watcher 在宿主机跑）
UPDATE_SH = "/opt/qqbot/update.sh"
# 请求超过这个秒数还没被 watcher 领走，就当计划任务没跑，允许重新发起
STALE_AFTER = 10 * 60
# 一次更新最长算多久，超时按失败回报（update.sh 自己有 40 秒健康检查，
# 加快照/语法检查/回滚，给 5 分钟足够）
RUN_TIMEOUT = 5 * 60


def bridge_path():
    return Path(os.environ.get("MEMTK_BRIDGE") or DEFAULT_BRIDGE)


def read(path=None):
    p = Path(path or bridge_path())
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write(p, d):
    """同目录临时文件 + os.replace：读的人永远看到完整 JSON，不会读到半截。"""
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".bridge-", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, p)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _active(s):
    """还有没有未完成的请求。pending 要看有没有过期，running 一律算占用。"""
    st = s.get("state")
    if st in ("running",):
        return True
    if st == "pending":
        return time.time() - float(s.get("requested_at") or 0) < STALE_AFTER
    return False


def request(qq, path=None):
    """机器人发起更新。返回 {"ok", "message"}。"""
    p = Path(path or bridge_path())
    s = read(p)
    if _active(s):
        return {"ok": False,
                "message": "更新请求还在队列里或正在执行，等这次结束再说。"}
    now = time.time()
    d = {
        "version": 1,
        "id": time.strftime("%Y%m%d-%H%M%S", time.localtime(now)),
        "qq": str(qq or ""),
        "requested_at": now,
        "state": "pending",
        "started_at": 0,
        "finished_at": 0,
        "ok": False,
        "summary": "",
        "reported": False,
    }
    _write(p, d)
    return {"ok": True, "message": "更新请求已记下，计划任务每分钟检查一次，"
                                  "完成后会把结果私聊给你。"}


def _claim(p, s):
    """抢占 pending → running。单文件信箱里 watcher 只有一个（计划任务每分钟
    一次），靠状态字段就够；真有多个 watcher 并发时，_write 的原子替换保证
    读到的要么是 pending 要么是 running，不会读到半截 JSON。"""
    if s.get("state") != "pending":
        return False
    s["state"] = "running"
    s["started_at"] = time.time()
    _write(p, s)
    return True


def _summary(text, ok):
    """从更新日志里挑关键行，压成能塞进一条私聊的简化版。"""
    lines = (text or "").splitlines()
    keep = []
    pat = re.compile(r"^\[(ver|ok|fail|warn|update)\]|^更新完成|Traceback|Error:")
    for ln in lines:
        ln = ln.rstrip()
        if pat.search(ln) or "→" in ln:
            keep.append(ln[:140])
    if not keep:
        keep = [ln[:140] for ln in lines[-8:] if ln.strip()] or ["（无日志输出）"]
    head = "更新完成" if ok else "更新失败"
    # 一条 QQ 消息别太长，留 12 行、每行 140 字已经够看
    return head + "\n" + "\n".join(keep[:12])


def parse_versions(summary):
    """从简化日志里抠出 old → new 两个版本号，抠不到返回空串。"""
    m = re.search(r"(\d+\.\d+\.\d+)\s*→\s*(\d+\.\d+\.\d+)", summary or "")
    return (m.group(1), m.group(2)) if m else ("", "")


def history_path():
    """历史记录跟信箱同目录，叫 update_history.json。"""
    p = bridge_path()
    return p.parent / "update_history.json"


def append_history(result, path=None):
    """每次更新结束追加一条，给 #版本 查最近几次用。只留最近 20 条。"""
    hp = Path(path or history_path())
    s = read(hp)
    items = s.get("items") if isinstance(s.get("items"), list) else []
    old_v, new_v = parse_versions(result.get("summary", ""))
    items.append({
        "id": str(result.get("id") or ""),
        "at": float(result.get("finished_at") or time.time()),
        "ok": bool(result.get("ok")),
        "from": old_v,
        "to": new_v,
        "qq": str(result.get("qq") or ""),
        "brief": str(result.get("summary") or "").splitlines()[0] if result.get("summary") else "",
    })
    _write(hp, {"version": 1, "items": items[-20:]})


def read_history(limit=5, path=None):
    """最近的更新记录，新的在前。文件不存在返回空列表。"""
    hp = Path(path or history_path())
    s = read(hp)
    items = s.get("items") if isinstance(s.get("items"), list) else []
    return sorted(items, key=lambda x: float(x.get("at") or 0), reverse=True)[:limit]


def release_notes_path():
    """版本简介跟代码一起进包，放在模块同目录（容器 /app）。"""
    return Path(__file__).resolve().parent / "release_notes.json"


def read_release_notes(limit=5, path=None):
    """读 release_notes.json 里的最近版本简介，文件里已按新→旧排好。

    返回 [{"v", "date", "title", "brief"}, ...]。文件不存在/坏掉返回空列表，
    让调用方退回只看 update_history，不能因为一个说明文件挂掉 #版本。
    """
    p = Path(path or release_notes_path())
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    items = d.get("versions") if isinstance(d, dict) else d
    if not isinstance(items, list):
        return []
    out = []
    for it in items[:limit]:
        if not isinstance(it, dict):
            continue
        v = str(it.get("v") or "").strip()
        if not v:
            continue
        out.append({"v": v,
                    "date": str(it.get("date") or "").strip(),
                    "title": str(it.get("title") or "").strip(),
                    "brief": str(it.get("brief") or "").strip()})
    return out


def watch(path=None, runner=None):
    """宿主机计划任务每分钟调一次：领走 pending，执行 update.sh，写回结果。"""
    p = Path(path or bridge_path())
    s = read(p)
    if s.get("state") != "pending":
        return {"ok": True, "action": "skip", "message": "没有待处理的更新请求"}
    if not _claim(p, s):
        return {"ok": True, "action": "skip", "message": "没抢到（已被别的任务领走）"}

    cmd = ["bash", UPDATE_SH]
    try:
        if runner is None:
            # 宿主 python3 可能是 3.6：capture_output 是 3.7 才加的，用 PIPE 兼容
            cp = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, timeout=RUN_TIMEOUT)
            out = (cp.stdout or "") + (cp.stderr or "")
            ok = cp.returncode == 0
        else:
            # 单测注入：runner() -> (输出文本, 退出码)
            out, code = runner()
            ok = code == 0
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes)
               else (e.stdout or "")) + "\n[fail] 更新超时（超过 %d 秒）" % RUN_TIMEOUT
        ok = False
    except Exception as e:
        out = f"[fail] 启动更新失败：{type(e).__name__}: {e}"
        ok = False

    s["state"] = "done" if ok else "fail"
    s["ok"] = ok
    s["finished_at"] = time.time()
    s["summary"] = _summary(out, ok)
    s["reported"] = False
    _write(p, s)
    # 追加历史（自动更新没有发起号，也照样记一条，供 #版本 查）
    try:
        append_history(s, p.parent / HISTORY_NAME)
    except Exception as e:
        print("[bridge] 写更新历史失败（不影响更新）：%s: %s" % (type(e).__name__, e))
    return {"ok": True, "action": "ran", "message": s["summary"]}


def take_result(path=None):
    """机器人每轮检查：有「已完成且未回报」的结果就取走并标记，避免重复私聊。"""
    p = Path(path or bridge_path())
    s = read(p)
    if s.get("state") not in ("done", "fail") or s.get("reported"):
        return None
    s["reported"] = True
    _write(p, s)
    return {"qq": str(s.get("qq") or ""), "ok": bool(s.get("ok")),
            "summary": str(s.get("summary") or ""), "id": str(s.get("id") or "")}


def _cli():
    act = sys.argv[1] if len(sys.argv) > 1 else ""
    if act == "watch":
        r = watch()
    elif act == "check":
        s = read()
        print(json.dumps(s, ensure_ascii=False, indent=2))
        return 0
    elif act == "request" and len(sys.argv) > 2:
        r = request(sys.argv[2])
    else:
        print(__doc__)
        return 2
    print(r.get("summary") or r.get("message") or "")
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
