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

# 记忆库里每条是 "123456: 内容"。学表达只看内容，不看是谁说的——
# 说话的是谁不重要，一个群的味道是全群混出来的。
PREFIX_RE = re.compile(r"^\s*\d{5,12}\s*[:：]\s*")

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

    # ── 离线学（唯一花 token 的地方，只在命令行里跑）──────────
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
        added, calls, kept = 0, 0, []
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
            print(f"  第 {i // batch + 1} 批：收到 {len(items)} 条，入库 {len(items) and len(kept)} 累计")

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
            added += 1
        self.conn.commit()
        return {"added": added, "calls": calls}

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


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="学这个群怎么说话（离线跑，运行时零调用）")
    ap.add_argument("cmd", choices=["learn", "list", "prune"])
    ap.add_argument("--config", default="/data/bot_config.json", help="bot_config.json 路径")
    ap.add_argument("--db", default="", help="记忆库路径，默认 /data/qq_memory.db")
    ap.add_argument("--scope", default="", help="只学某个群，如 group:123456")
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
        groups = [a.scope] if a.scope else cfg.groups()
        for gid in groups:
            rows = exp.list_all(gid)
            print(f"\n── {gid}：{len(rows)} 条")
            for r in rows:
                print(f"  [{r['scene']}] {r['text']}  (score={r['score']:.2f} 用过 {r['n_used']} 次)")
        return 0

    if a.cmd == "prune":
        groups = [a.scope] if a.scope else cfg.groups()
        for gid in groups:
            print(f"{gid}: {exp.prune(gid, a.keep)}")
        return 0

    # learn
    store = M.Store(db)
    groups = [a.scope] if a.scope else cfg.groups()
    if not groups:
        print("配置里没有群（groups 为空），用 --scope group:xxx 指定")
        return 2
    llm_args = type("A", (), {
        "base_url": cfg.llm()["base_url"], "api_key": cfg.llm()["api_key"],
        "model": cfg.llm()["model"], "embed_model": None})()
    if not cfg.llm()["api_key"]:
        print("缺少 api_key（配置文件或 MEMKIT_API_KEY），学不了")
        return 2

    for gid in groups:
        rows = store.conn.execute(
            "SELECT text FROM memories WHERE scope=? AND kind='note'"
            " AND length(text) BETWEEN 8 AND 70"
            " ORDER BY RANDOM() LIMIT ?", (gid, int(a.samples))).fetchall()
        samples = [PREFIX_RE.sub("", r["text"]).strip() for r in rows]
        samples = [s for s in samples if 6 <= len(s) <= 70 and not s.startswith("#")]
        print(f"\n── {gid}：采样 {len(samples)} 条，batch={a.batch}")
        if not samples:
            print("  这个群没有可用样本（记忆库是空的？scope 对吗？）")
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
