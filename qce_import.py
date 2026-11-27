#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qce_import.py —— 把 qq-chat-exporter(QCE) 导出的 JSON / JSONL 灌进记忆库。

为什么需要这一层：
  新版 QQ（NT 架构）的消息管理器只能导出 .bak，不再提供「文本文件(*.txt)」。
  而 QCE 的 JSON 比 txt 更全——sender.uin 就是真实 QQ 号，timestamp 是毫秒级，
  因此直接读 JSON 比「先转 txt 再正则解析」更可靠，也不用改 qq_import.py。

完整链路：
  手机QQ 备份聊天记录到电脑(.bak)
    → 电脑QQ 侧边栏【更多】/聊天记录管理/导入历史版本聊天记录
    → QCE 扫码登录 → 导出 JSON
    → 本脚本 → qq_memory.db（与既有 txt 数据共用同一套成员索引）

用法：
  python qce_import.py --file export.json --dry-run
  python qce_import.py --file export.json --scope group:bt        # 并入已有社群
  python qce_import.py --file export.jsonl --start 2023-08-01 --end 2023-12-31
"""

import argparse
import glob
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memory as M                                              # noqa: E402
from qq_analyze import est_tokens, is_noise                      # noqa: E402
from qq_import import (QQIndex, sessionize, attach_uid,          # noqa: E402
                       chunk_session, build_chunk_text, chunk_label, msg_ts)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

TZ = timezone(timedelta(hours=8))

# QCE 会把表情/图片等转成 [表情5]、[图片:md5.jpg] 这类占位符。
# 图片名是 32 位 MD5 + 扩展名，所以中括号里可能是几十个字符，不能只允许 0~4。
PH_BODY = (r"\[(?:表情|动画表情|表情包|图片|语音|视频|文件|名片|链接|位置|红包|闪照|戳一戳)"
           r"[^\]]{0,120}\]")
PH_RE = re.compile(PH_BODY)
ONLY_PH = re.compile(rf"^(?:\s*{PH_BODY}\s*)+$")


# ─────────────────────────── 读取 ───────────────────────────

def _is_jsonl(path: str) -> bool:
    """QCE 支持标准 JSON 和 JSONL 两种。顶层有 "messages" 键就是标准 JSON。"""
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        head = f.read(65536)
    return '"messages"' not in head


def iter_qce(path: str):
    """逐条产出 (chatInfo, message)。JSONL 走流式，标准 JSON 整体载入。"""
    if _is_jsonl(path):
        info = {}
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                line = line.strip().rstrip(",")
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "messages" in obj:                       # 头部块
                    info = obj.get("chatInfo") or info
                    for m in obj["messages"]:
                        yield info, m
                elif "chatInfo" in obj and "sender" not in obj:
                    info = obj["chatInfo"] or info
                elif "sender" in obj or "content" in obj:   # 单条消息
                    yield info, obj
    else:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            data = json.load(f)
        info = data.get("chatInfo") or {}
        for m in data.get("messages") or []:
            yield info, m


# ─────────────────────── QCE → 记忆库消息 ───────────────────────

def _ts_to_dt(raw: dict):
    """优先用毫秒 timestamp（不受 time 字段时区写法影响），退回解析 time。"""
    ts = raw.get("timestamp")
    if isinstance(ts, (int, float)) and ts > 1e11:
        return datetime.fromtimestamp(ts / 1000, TZ)
    t = (raw.get("time") or "").strip()
    if not t:
        return None
    try:
        dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def to_msg(raw: dict):
    """转成 qq_import 同款五字段；不值得入库的返回 None。"""
    if raw.get("system") or raw.get("recalled"):
        return "system"
    content = raw.get("content") or {}
    raw_text = (content.get("text") or "").strip()
    if not raw_text:
        return "empty"
    # 占位符本身没有检索价值（图片没做 OCR），从正文里剔掉；
    # 一条既有文字又有图的消息，剔完还剩文字就保留
    text = re.sub(r"[ \t]{2,}", " ", PH_RE.sub(" ", raw_text)).strip()
    if not text:
        return "placeholder"

    dt = _ts_to_dt(raw)
    if dt is None:
        return "badtime"

    s = raw.get("sender") or {}
    uin = str(s.get("uin") or "").strip()
    # uin 才是真实 QQ 号，能和既有 txt 数据的身份锚点对上；
    # 拿不到时退化为 QCE 的 uid，但这类账号无法与历史数据合并，需在报告里暴露。
    if uin.isdigit() and 5 <= len(uin) <= 12:
        qq = uin
    else:
        uid_raw = str(s.get("uid") or "").strip()
        qq = "qce:" + (uid_raw or s.get("name") or "unknown")

    # 昵称取 QQ 昵称（与消息管理器 txt 口径一致），没有才退群名片/备注
    nick = (s.get("nickname") or s.get("name") or s.get("groupCard")
            or s.get("remark") or "").strip()

    return {"date": dt.strftime("%Y-%m-%d"),
            "time": dt.strftime("%H:%M:%S"),
            "qq": qq, "nick": nick, "text": text}


def main():
    ap = argparse.ArgumentParser(description="导入 qq-chat-exporter 导出的 JSON 到记忆库")
    ap.add_argument("--file", required=True, nargs="+",
                    help="一个或多个 QCE 导出文件，支持通配符；"
                         "分年导出的多个文件会合并后统一按时间排序")
    ap.add_argument("--scope", default=None,
                    help="记忆作用域。并入已有社群请显式传 group:bt；"
                         "缺省按群名生成，会与历史数据分开检索")
    ap.add_argument("--db", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                 "qq_memory.db"))
    ap.add_argument("--index", default=None, help="成员索引库，默认 <db>.members.db")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--gap", type=int, default=300)
    ap.add_argument("--max-session-tok", type=int, default=1200)
    ap.add_argument("--max-chunk-tok", type=int, default=400)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--show", type=int, default=3)
    a = ap.parse_args()

    # 展开通配符 + 去重；分年导出常是 group_xxx_YYYY0101.json 这种一批文件
    paths = []
    for pat in a.file:
        paths.extend(sorted(glob.glob(pat)) or [pat])
    paths = [p for p in dict.fromkeys(paths) if os.path.exists(p)]
    if not paths:
        print(f"找不到文件: {a.file}", file=sys.stderr)
        return 2

    # ── 解析 + 过滤 ──
    msgs, chat_info = [], {}
    drop = {"system": 0, "empty": 0, "placeholder": 0, "badtime": 0}
    no_uin = 0
    for path in paths:
        n0 = len(msgs)
        for info, raw in iter_qce(path):
            if info and not chat_info:
                chat_info = info
            m = to_msg(raw)
            if isinstance(m, str):
                drop[m] = drop.get(m, 0) + 1
                continue
            if m["qq"].startswith("qce:"):
                no_uin += 1
            if a.start and m["date"] < a.start:
                continue
            if a.end and m["date"] > a.end:
                continue
            msgs.append(m)
        if len(paths) > 1:
            print(f"  {os.path.basename(path)}: +{len(msgs) - n0:,} 条")

    if not msgs:
        print("没有解析到可入库的消息。样本结构可能是非 QCE V5 格式，"
              "先用 --dry-run 检查前面的过滤统计。", file=sys.stderr)
        return 1

    msgs.sort(key=lambda m: (m["date"], m["time"]))     # QCE 分文件导出时可能乱序

    print(f"会话: {chat_info.get('name', '?')}  类型: {chat_info.get('type', '?')}")
    print(f"解析 {len(msgs):,} 条  "
          f"(跳过 系统/撤回 {drop['system']:,}｜空正文 {drop['empty']:,}｜"
          f"纯占位 {drop['placeholder']:,}｜时间异常 {drop['badtime']:,})")
    if no_uin:
        print(f"⚠️  {no_uin:,} 条拿不到真实 QQ 号（sender.uin 缺失），"
              f"这批账号无法与历史数据合并", file=sys.stderr)

    scope = a.scope
    if not scope:
        name = re.sub(r"[^\w\u4e00-\u9fff]+", "_", chat_info.get("name") or "qce").strip("_")
        scope = f"group:{name or 'qce'}"
        print(f"⚠️  未指定 --scope，按群名生成 {scope}。"
              f"要并入已有社群请加 --scope group:bt", file=sys.stderr)

    # ── 去噪（系统消息已在 to_msg 里处理）──
    prev, clean = None, []
    for m in msgs:
        if not is_noise(m["text"], prev):
            clean.append(m)
        prev = m["text"]
    print(f"去噪后 {len(clean):,} 条 (丢弃 {len(msgs)-len(clean):,})")

    sessions = sessionize(clean, a.gap, a.max_session_tok)
    print(f"切分 {len(sessions):,} 个会话段 (间隔>{a.gap}s, 上限{a.max_session_tok}tok)")

    # ── 入库 ──
    # dry-run 也要走 attach_uid 才能看到 uid，但那会写 members/nick_history。
    # 所以 dry-run 单独用临时索引库，绝不碰真实数据。
    tmpdir = None
    if a.dry_run:
        tmpdir = tempfile.mkdtemp(prefix="qce_dry_")
        idx_path = os.path.join(tmpdir, "dry.members.db")
        store = None
    else:
        idx_path = a.index or (a.db + ".members.db")
        store = M.Store(a.db)
        store.batch = 2000
    idx = QQIndex(idx_path)
    written = merged = n_chunk = 0
    samples = []
    try:
        for sess in sessions:
            attach_uid(sess, idx)
            sid = None if a.dry_run else idx.save_session(sess)
            for seq, (uid, cmsgs) in enumerate(chunk_session(sess, a.max_chunk_tok)):
                text = build_chunk_text(uid, cmsgs)
                if not text.strip():
                    continue
                meta = json.dumps({"uid": uid,
                                   "ts": f'{cmsgs[0]["date"]} {cmsgs[0]["time"]}'},
                                  ensure_ascii=False)
                n_chunk += 1
                if a.dry_run:
                    written += 1
                    if len(samples) < a.show:
                        samples.append(chunk_label(cmsgs) + text)
                    continue
                imp = min(0.65, 0.45 + 0.03 * len(cmsgs))
                mid, new = store.add(text, "note", scope, imp, meta=meta, dedup=False,
                                     created_at=msg_ts(cmsgs[0]))
                written += 1 if new else 0
                merged += 0 if new else 1
                idx.link_chunk(mid, sid, seq, uid,
                               f'{cmsgs[0]["date"]} {cmsgs[0]["time"]}')
                if len(samples) < a.show:
                    samples.append(chunk_label(cmsgs) + text)
            if sid is not None:
                idx.commit()
        idx.commit()
        if store is not None:
            store.flush()
    finally:
        idx.conn.commit()
        idx.conn.close()
        if store is not None:
            store.close()
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)

    print(f"\n{'[dry-run] ' if a.dry_run else ''}生成记忆 {written:,} 条"
          f"（来自 {len(sessions):,} 段 / {n_chunk:,} 个定位单元）"
          f"，scope={scope}" + (f", 幂等命中 {merged}" if merged else ""))
    print(f"成员索引: {idx_path}  |  记忆库: {a.db}")

    print(f"\n=== 前 {min(a.show, len(samples))} 条 chunk ===")
    for s in samples:
        print(f"  {s[:200]}{'…' if len(s) > 200 else ''}")
        print(f"     [{est_tokens(s)} token]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
