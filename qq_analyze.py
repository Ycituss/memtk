#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QQ 群导出记录分析器 —— 用真实数据校准记忆方案的各项预估。

用法：
  python qq_analyze.py --file "C:/Ycitus/全员bt.txt" --start 2023-04-02 --end 2023-04-15
"""

import argparse
import json
import re
import sys
from collections import Counter, defaultdict

# 昵称可能为空（QQ 未设昵称时导出成 `时间 (1234567)`），所以用 .*? 而不是 .+?
HEAD_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{1,2}):(\d{2}):(\d{2}) (.*?)\((\d{5,12})\)\s*$")
# 部分账号显示为「昵称<邮箱>」或「昵称<手机号/QQ号>」而非「昵称(QQ号)」，都要认
ANGLE_HEAD_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}) (\d{1,2}):(\d{2}):(\d{2}) (.*?)<([^<>\s]+)>\s*$"
)
# 兼容旧名
MAIL_HEAD_RE = ANGLE_HEAD_RE
CJK_RANGES = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF),
              (0x3040, 0x30FF), (0xAC00, 0xD7AF))


def is_cjk(ch):
    o = ord(ch)
    return any(lo <= o <= hi for lo, hi in CJK_RANGES)


def est_tokens(s):
    """与 memory.py 一致的口径：中文 1 字≈1 token，其余 ≈ 1/3.2。"""
    if not s:
        return 0
    cjk = sum(1 for c in s if is_cjk(c))
    return int(cjk + (len(s) - cjk) / 3.2) + 1


def parse(path, start, end):
    """流式解析，21MB/81万行不爆内存。"""
    msgs = []
    cur = None
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            m = HEAD_RE.match(line) or ANGLE_HEAD_RE.match(line)
            if m:
                date = m.group(1)
                if date < start or date > end:
                    cur = None
                    continue
                # 组 2/3/4 = 时/分/秒（QQ 导出小时不补零，如 0:00:03）
                # 组 5 = 昵称，组 6 = QQ号 或 邮箱
                ident = m.group(6)
                if "@" in ident:
                    # 邮箱账号：用 @ 前的本地部分做稳定标识（QQ号不可得）
                    ident = "mail:" + ident.split("@")[0].lower()
                nick = m.group(5).strip()
                if nick.startswith("系统消息"):
                    ident = "system"
                cur = {"date": date, "time": f"{int(m.group(2)):02d}:{m.group(3)}:{m.group(4)}",
                       "nick": nick, "qq": ident, "text": ""}
                msgs.append(cur)
            elif cur is not None:
                # 正文可能多行；空行是消息间的分隔，不计入内容
                if line.strip():
                    cur["text"] = (cur["text"] + "\n" + line).strip()
    return msgs


NOISE_EXACT = {
    "哈哈哈", "哈哈哈哈", "哈哈哈哈哈哈", "哈哈", "hhh", "666", "+1", "＋1",
    "好耶", "来了来了", "嗯嗯", "嗯", "ok", "OK", "卧槽", "在吗", "在",
    "牛", "草", "蝶", "笑死", "乐", "？", "?", "。", "1", "啊这", "好",
    "可以", "确实", "是的", "对啊", "对对对", "同上", "混",
}
PLACEHOLDER = re.compile(r"^\[(图片|表情|动画表情|语音|视频|文件|名片|链接|位置|红包)\]$")


def is_noise(text, prev_text=None):
    t = (text or "").strip()
    if not t:
        return True                                  # 空消息（表情占位在图里常为空）
    if PLACEHOLDER.match(t):
        return True                                  # 纯占位符
    if t in NOISE_EXACT:
        return True
    # 纯标点/纯符号
    if all((not c.isalnum()) for c in t):
        return True
    # 复读：与上一条完全相同且很短
    if prev_text and t == prev_text and len(t) <= 6:
        return True
    # 重复字符构成的（哈哈哈哈/eeeeee）
    core = re.sub(r"[\s\W]", "", t)
    if core and len(set(core)) <= 2 and len(core) >= 4:
        return True
    # 极短且无信息（≤2 个可见字符）
    if len(core) <= 2 and not any(ch.isdigit() for ch in core):
        return True
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    msgs = parse(a.file, a.start, a.end)
    n = len(msgs)
    if n == 0:
        print("该时间段无消息", file=sys.stderr)
        return 1

    print(f"窗口 {a.start} ~ {a.end}")
    print(f"总消息 {n} 条, 涉及 {len({m['qq'] for m in msgs})} 个 QQ 号\n")

    # ── 1. 真实 token 体量 ──
    tok_nick = sum(est_tokens(m["nick"]) + 3 for m in msgs)   # 昵称+分隔符
    tok_body = sum(est_tokens(m["text"]) for m in msgs)
    total = tok_nick + tok_body

    # ── 2. 噪声判定 ──
    noise_cnt = noise_tok = 0
    prev = None
    clean = []
    for m in msgs:
        nz = is_noise(m["text"], prev)
        t = est_tokens(m["nick"]) + 3 + est_tokens(m["text"])
        if nz:
            noise_cnt += 1
            noise_tok += t
        else:
            clean.append(m)
        prev = m["text"]

    print("=" * 62)
    print("【1】真实体量（这是你前面要的校准数据）")
    print("=" * 62)
    print(f"  正文 token      : {tok_body:>10,}")
    print(f"  昵称+前缀 token : {tok_nick:>10,}   ({100*tok_nick/total:.1f}%)")
    print(f"  合计            : {total:>10,}")
    print(f"  单条平均        : {total/n:>10.1f} token")
    print()
    print(f"  噪声消息        : {noise_cnt:,} 条 ({100*noise_cnt/n:.1f}%)")
    print(f"  噪声 token      : {noise_tok:,} ({100*noise_tok/total:.1f}%)")
    print(f"  有效消息        : {len(clean):,} 条 ({100*len(clean)/n:.1f}%)")
    print(f"  有效 token      : {total-noise_tok:,} ({100*(total-noise_tok)/total:.1f}%)")

    days = (len({m["date"] for m in msgs}) or 1)
    print()
    print(f"  日均消息        : {n/days:,.0f} 条/天")
    print(f"  日均 token      : {total/days:,.0f} token/天")
    print(f"  过滤后日均 token: {(total-noise_tok)/days:,.0f} token/天 (降 {100*noise_tok/total:.0f}%)")

    # ── 3. 窗口容量 ──
    print()
    print("=" * 62)
    print("【2】按本群真实均值，各窗口能装多少条")
    print("=" * 62)
    avg = total / n
    for win, label in ((32768, "32K"), (65536, "64K"), (131072, "128K"), (200000, "200K")):
        reserve = 8000
        cap_full = int((win - reserve) / avg)
        # 过滤噪声后的等效条数
        avg_c = (total - noise_tok) / len(clean) if clean else avg
        cap_clean = int((win - reserve) / avg_c) if avg_c else 0
        print(f"  {label:>5}: 全量 {cap_full:>6,} 条 → 不再塞噪声后等效 {cap_clean:>6,} 条")

    # ── 4. 累计成本 O(N^2) ──
    print()
    print("=" * 62)
    print("【3】累计成本（每轮重发 = O(N^2)）")
    print("=" * 62)
    for k in (int(n), 50000, 100000, 270000):
        tot = sum(i * avg for i in range(1, k + 1))
        print(f"  聊到 {k:>7,} 条 → 累计 {tot/1e6:>9,.1f} M tokens")
    print(f"  本群全部 {n:,} 条若一轮轮重发到底，累计约 "
          f"{sum(i*avg for i in range(1,n+1))/1e9:,.2f} B tokens")

    # ── 5. 角色分布 ──
    print()
    print("=" * 62)
    print("【4】角色分布（决定分角色存储的价值）")
    print("=" * 62)
    cnt = Counter(m["qq"] for m in msgs)
    nickmap = {}
    for m in msgs:
        nickmap.setdefault(m["qq"], Counter())[m["nick"]] += 1
    print(f"  发言账号 {len(cnt)} 个")
    print(f"  前 15 名发言量:")
    cum = 0
    for i, (qq, c) in enumerate(cnt.most_common(15), 1):
        nick = nickmap[qq].most_common(1)[0][0]
        cum += c
        print(f"    {i:>2}. {nick[:16]:<18} {c:>6,} 条 ({100*c/n:>4.1f}%)")
    top3 = sum(c for _, c in cnt.most_common(3))
    top10 = sum(c for _, c in cnt.most_common(10))
    print(f"  TOP3 占 {100*top3/n:.1f}%  |  TOP10 占 {100*top10/n:.1f}%")
    single = sum(1 for _, c in cnt.items() if c == 1)
    print(f"  只说过 1 句话的账号: {single} 个 ({100*single/len(cnt):.1f}% of 账号)")
    print(f"  人均发言: {n/len(cnt):.1f} 条 (中位数 {sorted(cnt.values())[len(cnt)//2]} 条)")

    # ── 6. 话题碎片化 ──
    print()
    print("=" * 62)
    print("【5】话题碎片化（这是比条数更致命的问题）")
    print("=" * 62)
    by_qq = defaultdict(list)
    for i, m in enumerate(msgs):
        by_qq[m["qq"]].append(i)
    # 同一人连续两句话之间，插了多少条别人的消息
    gaps = []
    for qq, idxs in by_qq.items():
        for j in range(len(idxs) - 1):
            gaps.append(idxs[j + 1] - idxs[j] - 1)
    if gaps:
        gaps.sort()
        print(f"  同一人相邻发言之间夹入的他人消息：")
        print(f"    中位数 {gaps[len(gaps)//2]} 条 | 均值 {sum(gaps)/len(gaps):.1f} 条 | "
              f"90分位 {gaps[int(len(gaps)*0.9)]} 条")
        stuck = sum(1 for g in gaps if g >= 5)
        print(f"    有 {100*stuck/len(gaps):.1f}% 的上下文被 ≥5 条他人消息打断")

    # 连续对话段长度（判断一个话题能连续多久）
    runs, cur_len, prev_qq = [], 1, msgs[0]["qq"]
    for m in msgs[1:]:
        if m["qq"] == prev_qq:
            cur_len += 1
        else:
            runs.append(cur_len)
            cur_len, prev_qq = 1, m["qq"]
    runs.append(cur_len)
    runs.sort()
    print(f"  同一人连续发言段长度：中位数 {runs[len(runs)//2]} 条，"
          f"均值 {sum(runs)/len(runs):.1f} 条，最长 {runs[-1]} 条")

    # ── 7. 时间聚集 / 突发 ──
    print()
    print("=" * 62)
    print("【6】时间分布（决定滑动窗口怎么设）")
    print("=" * 62)
    hourly = Counter(m["time"][:2] for m in msgs)
    peak = hourly.most_common(5)
    print(f"  高峰时段(整点): " + ", ".join(f"{h}点({c:,}条)" for h, c in peak))
    per_min = Counter(m["date"] + " " + m["time"][:16] for m in msgs)
    bursts = per_min.most_common(5)
    print(f"  最密集的分钟: " + ", ".join(f"{t}({c}条)" for t, c in bursts))
    print(f"  平均每活跃分钟 {n/len(per_min):.1f} 条")

    # ── 8. 短消息长度分布 ──
    print()
    print("=" * 62)
    print("【7】消息长度分布（校验我上一轮的 8.2 token 估计）")
    print("=" * 62)
    lens = sorted(len(m["text"]) for m in msgs)
    pct = lambda p: lens[min(len(lens) - 1, int(len(lens) * p))]
    print(f"  字符长度: 中位 {pct(.5)} | 均值 {sum(lens)/len(lens):.1f} | "
          f"p25 {pct(.25)} | p75 {pct(.75)} | p95 {pct(.95)} | 最长 {lens[-1]}")
    empty = sum(1 for m in msgs if not m["text"].strip())
    print(f"  空正文消息: {empty:,} 条 ({100*empty/n:.1f}%)  ← 表情/图片占位")

    if a.json:
        print()
        print(json.dumps({"n": n, "total_token": total, "noise_token": noise_tok,
                          "avg": avg, "accounts": len(cnt)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
