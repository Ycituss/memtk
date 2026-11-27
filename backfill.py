#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backfill.py — 把记忆库里的历史消息灌进画像，顺便回填向量

为什么需要它：
  画像是「每来一条消息记一笔」长出来的。但升级到 1.2.0 之前，那些消息早就
  躺在 qq_memory.db 里了（一个群四年、几十万条），画像却只能从部署那天开始
  从零长。等于手上有一整柜档案，却从头认识每个人。

它只做三件事，都不动记忆库的正文：
  1) 扫历史消息 → members_profile（说话次数、活跃时段、首末时间）
  2) 扫历史消息 → relations（@ 谁、回复谁；引用关系历史里还原不出来，只算 @）
  3) 可选：给 memories 批量生成向量（--embed），让语义检索真正可用

词表（口头禅、群说法）默认只从最近一段时间的消息里学：
  四十万条消息做 2~3 字滑窗，会产生上千万行绝大多数只出现一次的碎片，
  既慢又污染统计。要全量就显式 --terms-all。

用法：
  python backfill.py --config /data/bot_config.json
  python backfill.py --config /data/bot_config.json --scope group:123456 --limit 50000
  python backfill.py --config /data/bot_config.json --dry-run
  python backfill.py --config /data/bot_config.json --embed-only --embed-limit 2000
"""

import argparse
import os
import re
import sqlite3
import sys
import time

# 记忆库里的原始格式是 "A: 内容"。开头那个不是 QQ 号，是 qq_import.make_uid()
# 生成的极短代号（A、B、…、AA）——真正的 QQ 号在 members 表里，必须反查。
# 这一点很容易看错：库里写着 "B: 艹，2/2"，B 只是第 2 个进群的人。
UID_RE = re.compile(r"^\s*([A-Z]{1,3})\s*[:：]\s*(.*)$", re.S)
# 历史语料里的 @ 大多已经被转成纯文本（"@五月 啊，咋了"），不是 CQ 码，
# 所以还要按昵称反查一次。同名的人只能取最活跃的那个，关系本来就是近似。
CQ_AT_RE = re.compile(r"\[CQ:at,qq=(\d{5,12})[^\]]*\]")
AT_NICK_RE = re.compile(r"@([^\s@，,。！？!?]{1,16})")
# 机器人自己的回复在库里用同一个 uid 体系，只能靠 --self-id 显式排掉


def _data_dir(cfg_path: str) -> str:
    return os.path.dirname(os.path.abspath(cfg_path)) or "."


class _ForcePortraitCfg:
    """回填时强制认为画像开着。

    有人可能把 portrait.enabled 关了（只想记录不想注入）。那不该妨碍回填——
    回填恰恰是「把过去的料补上」，补完他想开就开。所以这里包一层，
    只对 portrait.enabled 恒返回 True，其余照原样。
    """

    def __init__(self, cfg):
        self._c = cfg

    def get(self, path, default=None):
        if path == "portrait.enabled":
            return True
        return self._c.get(path, default)

    def __getattr__(self, name):
        return getattr(self._c, name)


def _members(members_db: str) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """从成员库拿三张表：uid→QQ、uid→昵称、昵称→QQ。"""
    uid2qq: dict[str, str] = {}
    uid2nick: dict[str, str] = {}
    nick2qq: dict[str, str] = {}
    if not members_db or not os.path.exists(members_db):
        return uid2qq, uid2nick, nick2qq
    try:
        conn = sqlite3.connect(f"file:{members_db}?mode=ro", uri=True)
        for r in conn.execute(
                "SELECT uid, qq, nick_last, msg_count FROM members"
                " ORDER BY msg_count ASC"):
            uid, qq, nick = str(r[0] or ""), str(r[1] or ""), str(r[2] or "")
            if not uid or not qq:
                continue
            uid2qq[uid] = qq
            uid2nick[uid] = nick
            # 按 msg_count 升序写入，后写的覆盖先写的 → 重名时保留最活跃的那个
            if nick:
                nick2qq[nick] = qq
        conn.close()
    except Exception as e:
        print(f"  成员库读不了（不影响计数）：{type(e).__name__}: {e}")
    return uid2qq, uid2nick, nick2qq


def main(argv=None):
    ap = argparse.ArgumentParser(description="把历史消息灌进画像")
    ap.add_argument("--config", default="/data/bot_config.json")
    ap.add_argument("--db", default="", help="记忆库，默认 /data/qq_memory.db")
    ap.add_argument("--members", default="", help="成员库，默认 <db>.members.db")
    ap.add_argument("--scope", default="", help="只处理某个群，如 group:123456")
    ap.add_argument("--since", default="", help="只处理这个时间之后的，如 2025-01-01")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少条（0=全部）")
    ap.add_argument("--self-id", default="", help="机器人自己的 QQ，给了就跳过它的发言")
    ap.add_argument("--terms-days", type=int, default=60,
                    help="词表只从最近多少天的消息里学（0=不学词表）")
    ap.add_argument("--terms-all", action="store_true", help="词表也对全部历史生效（很慢）")
    ap.add_argument("--batch", type=int, default=500, help="每多少条打印一次进度")
    ap.add_argument("--no-prune", dest="prune", action="store_false",
                    help="回填后不清理只出现过一次的短语（不建议）")
    ap.set_defaults(prune=True)
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    ap.add_argument("--replay", action="store_true",
                    help="忽略水位，从头上重算（会把计数再加一遍，只在库被清空后该用）")
    ap.add_argument("--reset", action="store_true", help="清掉回填水位后退出")
    ap.add_argument("--embed", action="store_true", help="顺带给记忆生成向量")
    ap.add_argument("--embed-only", action="store_true",
                    help="只补向量，不碰画像（补向量时用这个，别用 --embed）")
    ap.add_argument("--embed-limit", type=int, default=2000,
                    help="最多给多少条生成向量（每条一次 API，按需调）")
    ap.add_argument("--embed-batch", type=int, default=32)
    a = ap.parse_args(argv)

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import bot_config as BC
    import memory as M
    from portrait import Portrait

    cfg = BC.Config.load(a.config)
    cdir = _data_dir(a.config)
    db = a.db or os.path.join(cdir, "qq_memory.db")
    if not os.path.exists(db):
        print(f"找不到记忆库 {db}（用 --db 指定）")
        return 2
    members = a.members or (db + ".members.db")
    uid2qq, uid2nick, nick2qq = _members(members)
    print(f"记忆库 {db}")
    print(f"成员库 {members}（{len(uid2qq)} 个成员）")
    if not uid2qq:
        print("警告：成员库是空的，历史消息里的 A/B/C 反查不到 QQ 号，回填会几乎没有效果")

    since = 0.0
    if a.since:
        try:
            since = time.mktime(time.strptime(a.since, "%Y-%m-%d"))
        except ValueError:
            print(f"--since 格式要像 2025-01-01，你给的是「{a.since}」")
            return 2

    # 只读打开记忆库：回填绝不能改正文，连 WAL 都不该碰
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row

    # ── 纯补向量：不碰画像，也就不需要 scopes ──────────────
    # 这条分支是为「已经回填过、只想补向量」准备的。原来的写法只给 --embed，
    # 会把画像全量重算一遍，用户的「说过 N 句」当场翻倍（实测 2000→4000）。
    if a.embed_only:
        need = max(1, int(a.embed_limit))
        em = (cfg.llm().get("embed_model") or "").strip()
        if not em:
            print("没有配 llm.embed_model，跳过向量回填")
            src.close()
            return 1
        if a.dry_run:
            left = src.execute(
                "SELECT COUNT(*) c FROM memories WHERE embed IS NULL AND kind='note'"
            ).fetchone()["c"]
            print(f"--dry-run：库里还有 {left} 条没有向量，"
                  f"本次最多处理 {need} 条")
            src.close()
            return 0
        _embed(a, cfg, db, need, M)
        src.close()
        return 0

    pf = Portrait(os.path.join(cdir, "profiles.db"), _ForcePortraitCfg(cfg),
                  self_qq=getattr(cfg, "self_qq", "") or "")
    if not pf.enabled:
        print("画像库打不开，退出")
        return 2

    # 清水位只需要画像库，所以放在「记忆库有没有数据」之前：库格式错乱时
    # 恰恰最需要这个出口。
    if a.reset:
        print(pf.backfill_reset(a.scope.split(":", 1)[-1] if a.scope else ""))
        pf.close()
        src.close()
        return 0

    scopes = [a.scope] if a.scope else [r[0] for r in src.execute(
        "SELECT DISTINCT scope FROM memories WHERE scope LIKE 'group:%' ORDER BY scope")]
    if not scopes:
        print("记忆库里没有 group:* 的数据")
        src.close()
        return 1

    terms_cut = 0.0
    if a.terms_all:
        terms_cut = 0.0
    elif a.terms_days > 0:
        terms_cut = time.time() - a.terms_days * 86400
    if a.dry_run:
        terms_cut = 0.0        # dry-run 只数数，不学词

    t_all = time.time()
    for scope in scopes:
        gid = scope.split(":", 1)[-1] if ":" in scope else scope
        # 水位：上次处理到哪条就接着往下走。这是防重复计数的唯一手段——
        # 没有它，换个参数再跑一次（比如补 --embed）就把 msg_n 全加一遍。
        water = 0 if a.replay else pf.backfill_mark(gid)
        sql = ("SELECT id, text, created_at FROM memories WHERE scope=?"
               " AND kind='note' AND created_at>=? AND id>?")
        args = [scope, since, water]
        # 按 id 排序而不是 created_at：水位存的是 id，两者实测同序（前 5 万条
        # 零倒退），按 id 走才能保证「水位之后的都还没处理」。
        if a.limit:
            sql += " ORDER BY id ASC LIMIT ?"
            args.append(int(a.limit))
        else:
            sql += " ORDER BY id ASC"
        if water:
            print(f"── {gid}：从 id>{water} 接着跑（水位来自上次回填）")

        rows = src.execute(sql, args)
        n = kept = skipped = terms_n = 0
        last_id = water
        t0 = time.time()
        for r in rows:
            n += 1
            last_id = max(last_id, int(r["id"] or 0))
            m = UID_RE.match(r["text"] or "")
            if not m:
                skipped += 1
                continue
            uid, body = m.group(1), m.group(2).strip()
            qq = uid2qq.get(uid, "")
            # 反查不到 QQ 的（成员表被重建过、或那条是系统提示）直接跳过：
            # 用 uid 当主键会在画像里造出一批「不存在的人」，比不记更糟。
            if not qq or not body:
                skipped += 1
                continue
            if a.self_id and qq == a.self_id:
                skipped += 1
                continue
            ts = float(r["created_at"] or 0)
            ats = CQ_AT_RE.findall(body)
            for nm in AT_NICK_RE.findall(body):
                t = nick2qq.get(nm)
                if t and t not in ats:
                    ats.append(t)
            use_terms = terms_cut == 0.0 and not a.dry_run
            if terms_cut and ts >= terms_cut:
                use_terms = True
                terms_n += 1
            if not a.dry_run:
                pf.observe(gid, qq, uid2nick.get(uid, ""), body, ts,
                           at_list=ats, to_qq="", terms=use_terms)
            kept += 1
            if a.batch and n % a.batch == 0:
                # 水位跟着进度走：中途 Ctrl-C 或者断网，下次不用从头上重来。
                # 断在一条没跳过的消息上最稳——跳过的消息不写库，但水位推过去
                # 也没损失（它们本来就该忽略）。
                if not a.dry_run:
                    pf.flush()
                    pf.backfill_advance(gid, last_id, commit=False)
                    pf.flush()
                rate = n / max(0.001, time.time() - t0)
                print(f"  {gid}: {n} 条已读（{rate:.0f}/s，词表 {terms_n} 条）")
        pf.flush()
        if not a.dry_run and last_id > water:
            pf.backfill_advance(gid, last_id)
        print(f"── {gid}：读 {n} 条，有效 {kept}，跳过 {skipped}，"
              f"其中 {terms_n} 条进了词表，{time.time() - t0:.1f}s"
              + (f"，水位 {water}→{last_id}" if not a.dry_run else ""))

    src.close()

    if not a.dry_run:
        # 回填留下的长尾必须当场清掉：两万条消息就能产生十万个「只出现过一次」
        # 的短语，四十万条会到两百万——注入时用不上，查询时全表扫，只会拖慢。
        if a.prune:
            print("\n清理长尾词：")
            for scope in scopes:
                gid = scope.split(":", 1)[-1] if ":" in scope else scope
                print(f"  {gid}: {pf.prune(gid)}")
        print("\n画像规模：")
        for scope in scopes:
            gid = scope.split(":", 1)[-1] if ":" in scope else scope
            print(f"  {gid}: {pf.stats(gid)}")

    # ── 向量回填 ──────────────────────────────────────
    if a.embed:
        need = max(1, min(int(a.embed_limit), 200000))
        em = (cfg.llm().get("embed_model") or "").strip()
        if not em:
            print("\n没有配 llm.embed_model，跳过向量回填")
        elif a.dry_run:
            print("\n--dry-run 不生成向量")
        else:
            _embed(a, cfg, db, need, M)

    print(f"\n总耗时 {time.time() - t_all:.1f}s")
    pf.close()
    return 0


def _embed(a, cfg, db, need: int, M):
    """给还没有向量的记忆补向量。

    只处理 embed IS NULL 的，所以可以反复跑、断点续跑。每批 32 条，
    失败就停（多半是 key 或模型名不对，继续跑只会刷一堆同样的报错）。
    """
    llm = cfg.llm()
    args = type("A", (), {
        "base_url": llm["base_url"], "api_key": llm["api_key"],
        "model": llm["model"], "embed_model": llm["embed_model"]})()
    if not llm["api_key"]:
        print("缺少 api_key，跳过向量回填")
        return
    store = M.Store(db)
    todo = store.conn.execute(
        "SELECT id, text FROM memories WHERE embed IS NULL AND kind='note'"
        " ORDER BY created_at DESC LIMIT ?", (int(need),)).fetchall()
    print(f"\n向量回填：待处理 {len(todo)} 条（模型 {llm['embed_model']}）")
    if not todo:
        return
    done = 0
    t0 = time.time()
    for i in range(0, len(todo), int(a.embed_batch)):
        chunk = todo[i:i + int(a.embed_batch)]
        # 去掉 "123456: " 前缀再算向量：检索时查的是人的原话，不带号码
        texts = [UID_RE.sub(r"\2", r["text"]) or r["text"] for r in chunk]
        try:
            vecs = M.embed(texts, args)
        except Exception as e:
            print(f"  第 {i // int(a.embed_batch) + 1} 批失败，停止："
                  f"{type(e).__name__}: {e}")
            break
        if not vecs:
            print("  模型没返回向量，停止")
            break
        for r, v in zip(chunk, vecs):
            store.conn.execute("UPDATE memories SET embed=? WHERE id=?",
                               (M._pack(v), r["id"]))
        store.conn.commit()
        done += len(chunk)
        if done % (int(a.embed_batch) * 10) == 0 or done >= len(todo):
            rate = done / max(0.001, time.time() - t0)
            print(f"  {done}/{len(todo)}（{rate:.1f}/s）")
    print(f"向量回填完成：{done} 条，{time.time() - t0:.1f}s")
    store.conn.close()


if __name__ == "__main__":
    sys.exit(main())
