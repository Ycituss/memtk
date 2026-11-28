#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""expression.py — 学这个群「怎么说话」，运行时一条模型调用都不加

和 portrait.py 的分工：
  portrait     谁是什么人、谁跟谁熟、群里常出现哪些词（纯统计，零调用）
  expression   **怎么说话**——句子长短、语气词、调侃的句式（离线学，运行时只读）

为什么必须离线：
  MaiBot 那套表达学习是「攒一批消息就调一次模型」，学得细但一直在花钱。
  这个项目的底线是「一次回复 = 一次模型调用」，所以把「学」挪到命令行里：
  人手跑一次 learn，把结果落进表，聊天时只按场景挑两条塞进提示词。
  代价是学到的调子会慢慢过时，所以 learn 支持反复跑，新结果覆盖旧的。

表在 profiles.db 里（和画像共库），备份只需要搬一个文件。

用法：
  python expression.py learn --config /data/bot_config.json --db /data/qq_memory.db
  python expression.py learn --config ... --db ... --scope group:123456 --samples 300
  python expression.py list  --config /data/bot_config.json
  python expression.py prune --config /data/bot_config.json --keep 40
"""

import argparse
import json
import os
import random
import re
import sqlite3
import sys
import time

import memory as M

SCHEMA = """
CREATE TABLE IF NOT EXISTS expressions(
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    gid     TEXT NOT NULL,
    scene   TEXT NOT NULL DEFAULT '',
    text    TEXT NOT NULL,
    score   REAL NOT NULL DEFAULT 0.5,
    n_used  INTEGER NOT NULL DEFAULT 0,
    made_at REAL NOT NULL DEFAULT 0,
    UNIQUE(gid, text)
);
CREATE INDEX IF NOT EXISTS ix_exp_gid ON expressions(gid, score DESC);
"""

SCENES = ("日常", "调侃", "抱怨", "关心", "附和", "惊讶")

# 记忆库正文是 "A: 内容"。开头那个 A 不是 QQ 号，是 qq_import.make_uid()
# 生成的极短代号（A、B、…、AA）。这里原来写的是 \d{5,12}，对真实数据
# 一条都匹配不上——每批样本都带着 "A:" 喂进提示词，模型会把它当成
# 「这个群的人喜欢用字母开头」。
UID_RE = re.compile(r"^\s*[A-Z]{1,3}\s*[:：]\s*")
# 剥 @昵称、[回复 …]、CQ 码统一走 portrait.strip_noise。这里原来自己写了一份
# `@[^\s…]{1,16}` + `\[[^\]]{1,20}\]`，和画像那边各演进各的：画像的方括号
# 规则只认 1~6 字，这个认 1~20 字，同一个引用块在两个模块里剥出两种结果。
# 学「怎么说话」的地方多一条脏样本就多学错一句，所以只留一份规则。

LEARN_PROMPT = """你在研究一个 QQ 群说话的味道。下面是这个群里的一些原话（已去掉昵称和 QQ 号）：

{samples}

请提炼这个群的**说话方式**，不要复述他们在聊什么。具体看这四件事：
1. 句子长短、标点习惯（爱不爱用省略号、感叹号、波浪号，句子断不断）
2. 常用的语气词和收尾方式
3. 调侃、抱怨、附和的时候各自的句式习惯
4. 有没有方言味或行业黑话味

输出 JSON 数组，8~12 条。每一条是一句「可以直接照着说的样子」，不超过 20 字：
[{{"scene":"日常","text":"这话说的，我直接好家伙"}}]

硬规则：
- scene 只能从这些里选：{scenes}
- 不要照抄样本里的原句，要提炼出语气
- 不要出现具体人名、QQ 号、数字、产品型号
- 不要解释，不要 markdown 代码围栏，只输出 JSON 数组"""


def _parse_json_array(s: str) -> list:
    """模型偶尔会带 ```json 围栏或前后废话，这里只捞最外层的数组。"""
    s = (s or "").strip()
    s = re.sub(r"^```(?:json)?|```$", "", s, flags=re.M).strip()
    i, j = s.find("["), s.rfind("]")
    if i < 0 or j <= i:
        return []
    try:
        d = json.loads(s[i:j + 1])
        return d if isinstance(d, list) else []
    except json.JSONDecodeError:
        return []


class Expression:
    """运行时只读的那一半。所有方法在 worker 线程里调用。"""

    def __init__(self, path: str, cfg):
        self.path = path
        self.cfg = cfg
        self.conn = None
        self._ready = False
        # 运行时只在内存里记「这条被用过几次」，退出时一次写库。
        # 为什么不在 pick 里直接 UPDATE：画像每 20 条才提交一次，那段时间它
        # 握着写锁；表达再来抢就成了 database is locked，而这条 SQL 只是用来
        # 避免重复挑同一条，失败的代价远小于每条回复都可能卡一下。
        self._used: dict[int, int] = {}
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            self.conn = sqlite3.connect(path, timeout=10)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)
            self.conn.commit()
            self._ready = True
        except Exception as e:
            print(f"[expression] 打不开 {path}（{e}），本次不加表达")

    @property
    def enabled(self) -> bool:
        if not self._ready or self.conn is None:
            return False
        if self.cfg is None:
            return True
        return bool(self.cfg.get("expression.enabled", True))

    def pick(self, gid: str) -> str:
        """挑几条这个群的说话样子，拼成提示词里的一行。零模型调用。

        挑法是「用得越少越容易被选中」而不是纯随机：学出来的表达一般就
        二三十条，纯随机会让几条高分的反复出现，其余的永远见不到天日。
        """
        if not self.enabled or not self.cfg.get("expression.inject", True):
            return ""
        try:
            rows = self.conn.execute(
                "SELECT id, text, scene, n_used, score, made_at FROM expressions"
                " WHERE gid=? ORDER BY score DESC, made_at DESC LIMIT 60",
                (str(gid),)).fetchall()
            if not rows:
                return ""
            budget = int(self.cfg.get("expression.budget", 60) or 60)
            want = int(self.cfg.get("expression.pick", 2) or 0)
            if want <= 0:
                return ""
            # 权重 ∝ 分数 / (用过次数 + 1)，避免同几条霸屏。
            # 次数是「库里记的」加上「本次运行用过的」，后者退出时才落盘。
            pool = [(r, float(r["score"]) /
                    (int(r["n_used"] or 0) + self._used.get(int(r["id"]), 0) + 1))
                    for r in rows]
            picked, out, used = [], [], 0
            while pool and len(picked) < want:
                total = sum(w for _, w in pool)
                if total <= 0:
                    break
                x = random.random() * total
                acc = 0.0
                for k, (r, w) in enumerate(pool):
                    acc += w
                    if acc >= x:
                        break
                r, _ = pool.pop(k)
                line = r["text"].strip()
                if not line or used + len(line) + 3 > budget:
                    continue
                picked.append(int(r["id"]))
                out.append(line)
                used += len(line) + 3
            if not out:
                return ""
            for i in picked:
                self._used[i] = self._used.get(i, 0) + 1
            return "；".join(out)
        except Exception as e:
            print(f"  [expression] 取表达失败（忽略）: {type(e).__name__}: {e}")
            return ""

    def flush_usage(self) -> None:
        """把「这次运行用过几次」写回库。退出时调一次，失败就算了。

        这些计数只影响「下次挑哪条」，丢了最多多重复几条，绝不能因为它
        在关停时抛异常——那会让容器停不下来。
        """
        if not self.conn or not self._used:
            return
        try:
            self.conn.executemany(
                "UPDATE expressions SET n_used=n_used+? WHERE id=?",
                [(n, i) for i, n in self._used.items()])
            self.conn.commit()
            self._used.clear()
        except Exception as e:
            print(f"  [expression] 回写使用次数失败（不影响使用）: {type(e).__name__}: {e}")

    def stats(self, gid: str) -> str:
        if not self.enabled:
            return "表达：关"
        try:
            r = self.conn.execute(
                "SELECT COUNT(*) c FROM expressions WHERE gid=?", (str(gid),)).fetchone()
            return f"表达：{int(r['c'] or 0)} 条"
        except Exception:
            return "表达：读取失败"

    def detail(self, gid: str) -> dict:
        """#表达 要看的那些数：条数、分数、场景分布、最近学习时间。

        原来只回「表达：N 条」，看着像在报一个永远不动的数字——没有「上次
        什么时候学的」「分数在不在涨」，就没法判断该不该再学一遍。
        """
        out: dict = {"n": 0}
        if not self.conn:
            return out
        try:
            r = self.conn.execute(
                "SELECT COUNT(*) c, AVG(score) a, MAX(score) hi, MIN(score) lo,"
                " MAX(made_at) last, SUM(n_used) used"
                " FROM expressions WHERE gid=?", (str(gid),)).fetchone()
            out.update({
                "n": int(r["c"] or 0), "avg": float(r["a"] or 0),
                "hi": float(r["hi"] or 0), "lo": float(r["lo"] or 0),
                "last": float(r["last"] or 0), "used": int(r["used"] or 0),
            })
            out["scenes"] = [(x["scene"], int(x["c"])) for x in self.conn.execute(
                "SELECT scene, COUNT(*) c FROM expressions WHERE gid=?"
                " GROUP BY scene ORDER BY c DESC", (str(gid),))]
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"
        return out

    # ── 离线学（唯一花 token 的地方，命令行或管理号私聊触发）──────────
    def learn(self, gid: str, samples: list[str], chat_fn, llm_args,
              batch: int = 60, dry_run: bool = False) -> dict:
        """把样本分批喂给模型，提炼出说话的样子，写进表。

        batch 决定调用几次：200 条样本、batch=60 就是 4 次调用。别一次塞
        500 条——模型会开始摘抄原句，学出来的是「他们在聊什么」而不是「怎么聊」。
        """
        if not self.conn:
            return {"added": 0, "calls": 0, "error": "库打不开"}
        samples = [s for s in (samples or []) if s and len(s) <= 80]
        if not samples:
            return {"added": 0, "calls": 0, "error": "没有可用样本"}
        batch = max(10, int(batch))
        calls, kept = 0, []
        for i in range(0, len(samples), batch):
            chunk = samples[i:i + batch]
            prompt = LEARN_PROMPT.format(
                samples="\n".join(f"- {s}" for s in chunk),
                scenes="、".join(SCENES))
            try:
                ans = chat_fn([{"role": "user", "content": prompt}], llm_args,
                              temperature=0.5, max_tokens=700)
                calls += 1
            except Exception as e:
                print(f"  学第 {i // batch + 1} 批失败：{type(e).__name__}: {e}")
                continue
            items = _parse_json_array(ans)
            for it in items:
                if not isinstance(it, dict):
                    continue
                text = str(it.get("text") or "").strip()
                scene = str(it.get("scene") or "日常").strip()
                # 长度卡死：表达是半个句子，不是一段话；超过 24 字一定是复述
                if not (3 <= len(text) <= 24):
                    continue
                if scene not in SCENES:
                    scene = "日常"
                kept.append((scene, text))
            print(f"  第 {i // batch + 1} 批：收到 {len(items)} 条，累计可用 {len(kept)} 条")

        # 去重后写入。score 按「同一句被多少批独立提出来」加分：
        # 两批都提到它，说明它确实是这个群的典型，不是某一批的偶然产物。
        seen: dict[str, tuple[str, float]] = {}
        for scene, text in kept:
            old = seen.get(text)
            if old:
                seen[text] = (old[0], min(1.0, old[1] + 0.2))
            else:
                seen[text] = (scene, 0.5)
        if dry_run:
            return {"added": 0, "calls": calls, "preview": [
                {"scene": s, "text": t, "score": round(sc, 2)} for t, (s, sc) in seen.items()]}
        now = time.time()
        # 先取库里已有的句子：upsert 写进去的行，分不清是新增还是给旧句加分，
        # 而这两件事对看结果的人意思完全不同——「又入库 12 条」和「12 条各加了
        # 一次分」，一个说明语料还新鲜，一个说明这批是同一批人的老习惯。
        try:
            exist = {r["text"] for r in self.conn.execute(
                "SELECT text FROM expressions WHERE gid=?", (str(gid),))}
        except Exception:
            exist = set()
        for text, (scene, score) in seen.items():
            self.conn.execute(
                "INSERT INTO expressions(gid,scene,text,score,n_used,made_at)"
                " VALUES(?,?,?,?,0,?)"
                " ON CONFLICT(gid,text) DO UPDATE SET"
                # 这里必须是「加」不是 MAX：MAX 只会留下第一次的值，注释里说的
                # 「两批都提到它说明它典型」就永远不成立——重复学同一句话分数不动，
                # 挑表达时它和只出现过一次的句子同分。上限 1.0 防止刷满。
                "  scene=excluded.scene,"
                "  score=MIN(1.0, score+0.15),"
                "  made_at=excluded.made_at",
                (str(gid), scene, text, float(score), now))
        self.conn.commit()
        fresh = sum(1 for t in seen if t not in exist)
        return {"added": len(seen), "calls": calls,
                "new": fresh, "bumped": len(seen) - fresh}

    def prune(self, gid: str, keep: int = 40) -> str:
        """只留分数最高的 keep 条。学多了会稀释——提示词预算就那么多，
        库里有 200 条和 30 条，对模型来说没区别，但挑中的那两条会越来越随机。"""
        if not self.conn:
            return "库打不开"
        try:
            cut = self.conn.execute(
                "DELETE FROM expressions WHERE gid=? AND id NOT IN ("
                " SELECT id FROM expressions WHERE gid=? ORDER BY score DESC,"
                " made_at DESC LIMIT ?)", (str(gid), str(gid), int(keep)))
            self.conn.commit()
            return f"表达清理：删掉 {max(0, cut.rowcount)} 条，保留 {int(keep)} 条"
        except Exception as e:
            return f"清理失败：{e}"

    def list_all(self, gid: str) -> list[dict]:
        if not self.conn:
            return []
        try:
            return [dict(r) for r in self.conn.execute(
                "SELECT scene, text, score, n_used FROM expressions WHERE gid=?"
                " ORDER BY score DESC, made_at DESC", (str(gid),))]
        except Exception:
            return []


# ───────────────────────────── 命令行 ──────────────────────────────────

def _data_dir(cfg_path: str) -> str:
    return os.path.dirname(os.path.abspath(cfg_path)) or "."


def _pick_gid(scope: str, cfg, override: str = "") -> str:
    """这条 scope 的语料该算到哪个群号上。

    复用回填那套四步决策（--gid → record.group → 合并群列表只 1 个 →
    scope 末段），不要再写第二遍。这个文件原来把 gid 直接当 scope 用：
    拿 cfg.groups() 里的号码去查 memories.scope，而 scope 是 group:bt，
    结果是「一条样本都查不到」或者「学到了运行时不会去查的群号上」——
    和 1.2.2 回填踩的是同一个坑。
    """
    try:
        from backfill import _pick_gid as pick
        return pick(scope, cfg, override)
    except Exception:
        return str(override or "").strip() or scope.split(":", 1)[-1]


def _samples(conn, scope: str, n: int, nicks=None) -> list[str]:
    """从记忆库里抽 n 条「像人话」的样本。

    一条记忆是一个 chunk：同一个人连着说的几句话，用 " / " 拼起来。
    整段拿去学会把「一个人连说五句」误读成「这个群说话很长」，所以先
    拆句；再逐句过噪声——「发起了语音通话」「撤回了一条消息」这类系统
    提示学不出任何语气。

    多取几倍再筛：库里三成是十来个字的系统提示，按 n 条直接取会不够用。

    nicks 是群里的昵称表。@ 昵称剥不干净时，学出来的「表达」会变成一句句
    「@某某 你怎么看」——语气没学到，人名学会了。清洗统一走 portrait 的
    strip_noise，不要在这里另写一份正则：这个文件原来就有一套自己的 AT_RE，
    两边规则一改就不同步，同一个坑得踩两遍。
    """
    try:
        from qq_analyze import is_noise
    except Exception:
        def is_noise(t, prev_text=None):
            return not (t or "").strip()
    try:
        from portrait import strip_noise
    except Exception:
        def strip_noise(t, nicks=None):
            return (t or "").strip()

    rows = conn.execute(
        "SELECT text FROM memories WHERE scope=? AND kind='note'"
        " AND length(text) BETWEEN 8 AND 400"
        " ORDER BY RANDOM() LIMIT ?", (scope, max(int(n) * 6, 400))).fetchall()
    out: list[str] = []
    for r in rows:
        body = UID_RE.sub("", r["text"] or "")
        for seg in body.split(" / "):
            seg = strip_noise(seg, nicks).strip()
            if not (6 <= len(seg) <= 70) or seg.startswith("#"):
                continue
            if is_noise(seg):
                continue
            # 带 6 位以上连续数字的多半是 QQ 号、房间号、订单号；
            # 学表达要的是语气，不是号码（提示词里明确要求不许出现数字）
            if re.search(r"\d{6,}", seg):
                continue
            out.append(seg)
            if len(out) >= int(n):
                return out
    return out


def _scope_for(conn, cfg, gid: str, override: str = "") -> str:
    """反过来找：这个群号在记忆库里对应哪个 scope。

    learn 要两样东西——从哪个 scope 取语料、结果记到哪个 gid。命令行有人手
    写 --scope，聊天里没有（管理号只会说「#表达 学」），只能反着推：把库里
    每个 scope 按 _pick_gid 折算成 gid，命中哪个就用哪个。

    多个 scope 折算出同一个 gid 时取语料最多的那个。这是记忆库单 scope 时代
    的近似：真要做到「两个群各学各的」，得让它们各自一个 scope。
    """
    gid = str(gid or "").strip()
    if not gid:
        return ""
    try:
        rows = conn.execute(
            "SELECT scope, COUNT(*) c FROM memories WHERE kind='note'"
            " GROUP BY scope ORDER BY c DESC").fetchall()
    except Exception:
        return ""
    for r in rows:
        if _pick_gid(r["scope"], cfg, override) == gid:
            return r["scope"]
    return ""


def _nicks_for(conn, gid: str) -> set[str]:
    """这个群出现过的昵称，给 _samples 剥 @ 用。

    conn 要传 profiles.db 的连接（画像库），不是记忆库——昵称在画像库里。
    取不到就返回空集：宁可剥不干净，也不能因为一句 SQL 让「#表达 学」整个失败。
    """
    try:
        return {r["nick"] for r in conn.execute(
            "SELECT nick FROM members_profile WHERE gid=? AND nick<>''", (str(gid),))}
    except Exception:
        return set()


def teach(exp, conn, cfg, gid: str, chat_fn, llm_args,
          samples: int = 120, batch: int = 60, dry_run: bool = False) -> dict:
    """采样 + 学，命令行和聊天命令共用这一份。

    返回值统一成 dict，调用方只管格式化：命令行打日志，bot_admin 回消息。
    出错也走返回值而不是抛异常——「#表达 学」失败不该让整条命令没反应。
    """
    t0 = time.time()
    if not (cfg.llm().get("api_key") or "").strip():
        return {"error": "没有可用的 api_key，学不了"}
    scope = _scope_for(conn, cfg, gid)
    if not scope:
        return {"error": f"记忆库里找不到属于 {gid} 的语料"
                         f"（scope 没对上？先用 #设置 归属群 指定主群）"}
    got = _samples(conn, scope, int(samples), _nicks_for(exp.conn, gid))
    if not got:
        return {"error": f"scope {scope} 里没采到像人话的样本"
                         f"（都是短句或系统提示）"}
    r = exp.learn(str(gid), got, chat_fn, llm_args,
                  batch=int(batch), dry_run=dry_run)
    r.update({"scope": scope, "samples": len(got),
              "seconds": round(time.time() - t0, 1)})
    return r


def _known_gids(exp) -> list[str]:
    """库里真正有表达的群号。不能拿 cfg.groups() 充数——主群通常在
    listen_only 里，不在 groups 中，那样 list 永远显示不了学到的东西。"""
    try:
        return [r["gid"] for r in exp.conn.execute(
            "SELECT DISTINCT gid FROM expressions ORDER BY gid")]
    except Exception:
        return []


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="学这个群怎么说话（离线跑，运行时零调用）")
    ap.add_argument("cmd", choices=["learn", "list", "prune"])
    ap.add_argument("--config", default="/data/bot_config.json", help="bot_config.json 路径")
    ap.add_argument("--db", default="", help="记忆库路径，默认 /data/qq_memory.db")
    ap.add_argument("--scope", default="", help="只从某个 scope 学，如 group:bt（默认：库里所有群聊）")
    ap.add_argument("--gid", default="", help="学到的表达记在哪个群号上（默认按 #设置 归属群）")
    ap.add_argument("--samples", type=int, default=200, help="采样条数")
    ap.add_argument("--batch", type=int, default=60, help="每批多少条（决定调用次数）")
    ap.add_argument("--keep", type=int, default=40, help="prune 保留几条")
    ap.add_argument("--dry-run", action="store_true", help="只打印学到的结果，不写库")
    a = ap.parse_args(argv)

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import bot_config as BC

    cfg = BC.Config.load(a.config)
    cdir = _data_dir(a.config)
    exp = Expression(os.path.join(cdir, "profiles.db"), cfg)

    db = a.db or os.path.join(cdir, "qq_memory.db")
    if not os.path.exists(db):
        print(f"找不到记忆库 {db}（用 --db 指定）")
        return 2

    if a.cmd == "list":
        for gid in ([a.gid] if a.gid else _known_gids(exp)):
            rows = exp.list_all(gid)
            print(f"\n── {gid}：{len(rows)} 条")
            for r in rows:
                print(f"  [{r['scene']}] {r['text']}  (score={r['score']:.2f} 用过 {r['n_used']} 次)")
        return 0

    if a.cmd == "prune":
        for gid in ([a.gid] if a.gid else _known_gids(exp)):
            print(f"{gid}: {exp.prune(gid, a.keep)}")
        return 0

    # learn：scope 决定「从哪批语料学」，gid 决定「学到的东西记在谁名下」。
    # 两者本来就不同（scope 是 group:bt，gid 是 751244359），混用就会
    # 要么查不到样本、要么学到运行时不会去查的群号上。
    store = M.Store(db)
    if a.scope:
        scopes = [a.scope]
    else:
        scopes = [r["scope"] for r in store.conn.execute(
            "SELECT scope, COUNT(*) c FROM memories WHERE kind='note'"
            " GROUP BY scope ORDER BY c DESC")]
    if not scopes:
        print("记忆库里没有群聊记录（还没导入？）")
        return 2
    llm_args = type("A", (), {
        "base_url": cfg.llm()["base_url"], "api_key": cfg.llm()["api_key"],
        "model": cfg.llm()["model"], "embed_model": None})()
    if not cfg.llm()["api_key"]:
        print("缺少 api_key（配置文件或 MEMKIT_API_KEY），学不了")
        return 2

    for scope in scopes:
        gid = _pick_gid(scope, cfg, a.gid)
        samples = _samples(store.conn, scope, a.samples, _nicks_for(exp.conn, gid))
        print(f"\n── {scope} → gid {gid}：采样 {len(samples)} 条，batch={a.batch}")
        if not samples:
            print("  这个 scope 没有可用样本（记忆库是空的？）")
            continue
        r = exp.learn(gid, samples, M.chat, llm_args,
                      batch=a.batch, dry_run=a.dry_run)
        if r.get("error"):
            print(f"  失败：{r['error']}")
            continue
        print(f"  调用 {r['calls']} 次，入库 {r['added']} 条")
        if a.dry_run:
            for it in r.get("preview") or []:
                print(f"    [{it['scene']}] {it['text']}  ({it['score']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
