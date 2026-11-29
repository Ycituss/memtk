#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""persona.py — 角色的「状态」：白饭（token）、情绪、眼前这点上下文

和记忆库的分工要分清，不然很快会乱：

  记忆库（qq_memory.db）  这个群 2022 到 2026 年说过的话，40 万条，长期
  persona（本文件）       此刻这几件事：还有几碗饭、什么心情、刚才十句在聊啥

为什么单独存一个文件而不是塞进记忆库：
  · 状态是「此刻」，记忆是「历史」，混在一张表里，检索时的过滤条件会很难写对
  · 状态要频繁改写（每句话都动），记忆库是只增不改的，写放大没必要
  · 出问题时用编辑器打开就能看懂，不用 sqlite3 敲命令

白饭就是 token 的实体化：说一句话扣一碗，隔一段时间自然掉一碗，被人投喂能加。
余额只影响「说话的语气和长度」，绝不真的拦截回复——真拦了会变成「饭没了就不
理人」，那是最难查的一类问题（用户只会觉得机器人挂了）。
"""

import json
import os
import tempfile
import time
from collections import deque
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=float(os.environ.get("QQ_TZ_OFFSET", "8"))))

# 情绪 → (给模型看的说法, 默认持续时间分钟)
# 这些不是给用户看的标签，是喂给提示词的内心状态；输出里绝不出现「【情绪】」。
#
# 注意：这张表现在只是「说法的字典」，不是情绪本身。真正存的是 valence/arousal
# 两个连续值，标签由它们推导出来——原因见 MOOD_VA 下面那段。
MOODS = {
    "normal": ("平常", 0),
    "happy": ("心情不错，有点雀跃", 20),
    "shy": ("有点害羞，嘴硬着", 15),
    "grumpy": ("在闹小脾气，有点摆烂", 25),
    "sleepy": ("犯困，眼皮打架", 40),
    "sulky": ("有点委屈，蔫蔫的", 25),
}

# 每种标签对应的情绪坐标（valence 愉悦度 -1~1，arousal 唤醒度 0~1）。
# 为什么要有这张表：set_mood("grumpy") 这种调用已经在代码里散着好几处，
# 不能为了改成连续值就把调用方全翻一遍。保留标签 API，内部换算成坐标。
MOOD_VA = {
    "normal": (0.0, 0.35),
    "happy": (0.55, 0.60),
    "shy": (0.30, 0.42),
    "grumpy": (-0.45, 0.65),
    "sleepy": (-0.10, 0.10),
    "sulky": (-0.40, 0.25),
}

# 情绪的静息点。回归是往这里靠，不是往 0 靠：一条鱼平时不悲不喜，但也不呆滞。
VA_BASE = (0.0, 0.35)

CTX_MAX = 40          # 内存里最多留 40 条，注入时再按配置截取


class Persona:
    """每个群一份状态。所有方法都在 worker 那个线程里调用，不用加锁。"""

    def __init__(self, path: str, cfg):
        self.path = path
        self.cfg = cfg
        self.last_save = 0.0
        self.dirty = False
        self.ctx: dict[str, deque] = {}
        self.state = self._load()
        self._roll_day = None

    # ── 读写 ─────────────────────────────────────────────
    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("groups"), dict):
                return d
        except FileNotFoundError:
            pass
        except (OSError, json.JSONDecodeError) as e:
            # 状态文件坏了不能拦启动：里面只是「几碗饭、什么心情」，
            # 比让机器人起不来轻得多。坏文件留个副本便于事后看。
            print(f"[persona] 状态文件读不动（{e}），按初始状态开始")
            try:
                os.replace(self.path, self.path + ".broken")
            except OSError:
                pass
        return {"groups": {}}

    def save(self, force: bool = False) -> None:
        """原子写。默认 20 秒最多落一次盘：每句话都写会把磁盘刷成噪音。"""
        now = time.time()
        if not force and now - self.last_save < 20:
            self.dirty = True
            return
        d = os.path.dirname(os.path.abspath(self.path)) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".persona.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            self.last_save = now
            self.dirty = False
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def flush(self) -> None:
        """退出时把攒着的改动落盘。"""
        if self.dirty:
            try:
                self.save(force=True)
            except OSError as e:
                print(f"[persona] 退出前保存失败：{e}")

    # ── 取某个群的状态 ────────────────────────────────────
    def g(self, gid: str, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        gs = self.state.setdefault("groups", {})
        st = gs.get(str(gid))
        if not isinstance(st, dict):
            st = {}
        # 缺字段一律补默认，不依赖「文件里写过」——手改文件时最容易漏
        st.setdefault("bowl", float(self.cfg.get("persona.bowl_start", 10)))
        st.setdefault("settled_at", now)
        st.setdefault("mood", "normal")
        st.setdefault("mood_until", 0.0)
        st.setdefault("mood_reason", "")
        # 情绪坐标。老状态文件里没有这两项——第一次读时按 mood 标签反推，
        # 所以升级到连续情绪不会让「正在闹脾气」的群突然变回平常。
        st.setdefault("va", None)
        st.setdefault("va_at", 0.0)
        st.setdefault("last_chatter", 0.0)
        st.setdefault("chatter_hour", -1)
        st.setdefault("chatter_count", 0)
        st.setdefault("last_feed_by", {})
        st.setdefault("at_ts", [])
        gs[str(gid)] = st
        return st

    # ── 白饭 ─────────────────────────────────────────────
    def settle(self, gid: str, now: float | None = None) -> dict:
        """按流逝的时间扣饭。慢速：每 persona.decay_hours 小时掉一碗。

        扣完把 settled_at 往后推整数个周期、**保留零头**。直接设成 now 的话，
        频繁调用会让零头反复清零——本该 3 小时掉一碗，可能 5 小时都不掉。
        """
        now = time.time() if now is None else now
        st = self.g(gid, now)
        hours = float(self.cfg.get("persona.decay_hours", 3) or 0)
        if hours <= 0:
            st["settled_at"] = now      # 关掉自然消耗时也要跟上，否则下次开启会一次扣一堆
            return st
        span = now - float(st.get("settled_at") or now)
        cycles = int(span // (hours * 3600))
        if cycles > 0:
            st["bowl"] = max(0.0, float(st["bowl"]) - cycles)
            st["settled_at"] = float(st["settled_at"]) + cycles * hours * 3600
            self.dirty = True
        return st

    def spend(self, gid: str, n: float = 1, now: float | None = None) -> float:
        """说一句话扣饭。返回扣完的余额。"""
        now = time.time() if now is None else now
        st = self.settle(gid, now)
        st["bowl"] = max(0.0, float(st["bowl"]) - float(n))
        self.dirty = True
        return st["bowl"]

    def feed(self, gid: str, amount: float, qq: str = "",
             now: float | None = None) -> tuple[float, bool]:
        """投喂。返回 (新余额, 是否真的加上了)。

        同一个人 60 秒内只能喂一次：不然一个人连发十句「投喂」就能把饭刷满，
        这个玩法就没意义了。
        """
        now = time.time() if now is None else now
        st = self.settle(gid, now)
        gap = float(self.cfg.get("persona.feed_gap_s", 60) or 0)
        by = st.get("last_feed_by") or {}
        if qq and gap > 0 and now - float(by.get(qq, 0)) < gap:
            return float(st["bowl"]), False
        cap = float(self.cfg.get("persona.bowl_max", 20))
        st["bowl"] = min(cap, float(st["bowl"]) + float(amount))
        if qq:
            by[qq] = now
            # 只留最近 50 个人的记录，防长期运行攒成大对象
            if len(by) > 50:
                for k in sorted(by, key=by.get)[:len(by) - 50]:
                    by.pop(k, None)
            st["last_feed_by"] = by
        self.dirty = True
        # 投喂是最强的正向事件，用增量叠上去：连着被喂三碗会越来越飘，
        # 这比每次都「重置成开心」更像活物。
        self.bump(gid, dv=+0.30, da=+0.22, now=now, reason="有人投喂")
        return float(st["bowl"]), True

    def bowl_state(self, gid: str, now: float | None = None) -> tuple[float, str]:
        """返回 (余额, 状态说明)。状态说明直接喂给提示词。"""
        st = self.settle(gid, now)
        b = float(st["bowl"])
        weak = float(self.cfg.get("persona.weak_below", 3))
        if b <= 0:
            return b, "白饭见底了，饿得说不出话"
        if b < weak:
            return b, "白饭快没了，蔫蔫的、没力气"
        if b < weak * 2:
            return b, "白饭不多了，有点想被投喂"
        return b, "白饭够吃，饱饱的有力气"

    # ── 情绪 ─────────────────────────────────────────────
    def _va(self, gid: str, now: float | None = None) -> list[float]:
        """取当前情绪坐标，顺手按半衰期往静息点回归。

        为什么回归放在「读」的时候而不是定时任务里：这个进程可能几天不重启，
        也可能一小时重启三次，定时器两种情况下都不准。按「上次计算到现在过了
        多久」折算，任何时候读都是对的，而且不写库、不加线程。
        """
        now = time.time() if now is None else now
        st = self.g(gid, now)
        va = st.get("va")
        if not isinstance(va, (list, tuple)) or len(va) != 2:
            base = MOOD_VA.get(st.get("mood") or "normal", VA_BASE)
            va = [float(base[0]), float(base[1])]
            st["va_at"] = now
        at = float(st.get("va_at") or now)
        hl = float(self.cfg.get("persona.va_half_life_min", 45) or 0)
        dt = max(0.0, now - at) / 60.0
        if hl > 0 and dt > 0:
            k = 0.5 ** (dt / hl)
            va = [VA_BASE[0] + (float(va[0]) - VA_BASE[0]) * k,
                  VA_BASE[1] + (float(va[1]) - VA_BASE[1]) * k]
        st["va"] = [round(max(-1.0, min(1.0, float(va[0]))), 4),
                    round(max(0.0, min(1.0, float(va[1]))), 4)]
        st["va_at"] = now
        return st["va"]

    def bump(self, gid: str, dv: float = 0.0, da: float = 0.0,
             now: float | None = None, reason: str = "") -> list[float]:
        """在情绪坐标上叠一次影响，而不是整个换掉。

        这是连续值和标签最大的区别：「被夸」让愉悦度 +0.2，如果本来就高兴，
        会更高；本来就蔫，只是没那么蔫。换成 set_mood("shy") 就丢掉这个差别。
        """
        now = time.time() if now is None else now
        st = self.g(gid, now)
        v, a = self._va(gid, now)
        st["va"] = [round(max(-1.0, min(1.0, v + float(dv))), 4),
                    round(max(0.0, min(1.0, a + float(da))), 4)]
        st["va_at"] = now
        if reason:
            st["mood_reason"] = reason
        self.dirty = True
        return st["va"]

    def set_mood(self, gid: str, mood: str, now: float | None = None,
                 reason: str = "", minutes: float | None = None) -> None:
        """强事件直接把情绪拉到某个坐标。保留标签式 API 给既有调用方用。

        和 bump 的分工：投喂、被骂这种「确定了的事」用 set_mood；日常的语气
        微调（说了句好笑的、被冷落）用 bump。两者最终都落在同一对坐标上。
        """
        if mood not in MOODS:
            mood = "normal"
        now = time.time() if now is None else now
        st = self.g(gid, now)
        mins = MOODS[mood][1] if minutes is None else minutes
        v, a = MOOD_VA.get(mood, VA_BASE)
        st["va"] = [float(v), float(a)]
        st["va_at"] = now
        st["mood"] = mood
        st["mood_until"] = now + mins * 60
        st["mood_reason"] = reason
        self.dirty = True

    def _mood_of(self, v: float, a: float) -> str:
        """(愉悦度, 唤醒度) → 最接近的标签。只是给说法用的，不影响存储。

        判断顺序有讲究：先看「高唤醒 + 低愉悦」= 烦躁（被连着使唤就是这种），
        再看「低唤醒 + 低愉悦」= 委屈。反过来的话，被催三次会被说成「蔫蔫的」，
        而实际表现应该是「烦」。
        """
        if v >= 0.32 and a >= 0.50:
            return "happy"
        if v <= -0.30 and a >= 0.42:
            return "grumpy"
        if v <= -0.28:
            return "sulky"
        if a <= 0.18:
            return "sleepy"
        if v >= 0.18 and a < 0.45:
            return "shy"
        return "normal"

    def mood(self, gid: str, now: float | None = None) -> tuple[str, str]:
        """当前情绪 → (给模型看的一句话, 触发原因)。"""
        now = time.time() if now is None else now
        st = self.g(gid, now)
        b, _ = self.bowl_state(gid, now)
        weak = float(self.cfg.get("persona.weak_below", 3))
        v, a = self._va(gid, now)
        # 饿肚子盖过一切情绪：饿着还雀跃不合理
        if b < weak:
            return MOODS["sulky"][0] if b > 0 else MOODS["sleepy"][0], "白饭不够"
        tag = self._mood_of(v, a)
        # 陈旧的情绪标签不能一直挂着：坐标已经回归静息点，标签就该跟着掉
        if st.get("mood") != tag:
            st["mood"] = tag
            if tag == "normal":
                st["mood_reason"] = ""
            self.dirty = True
        if tag == "normal":
            h = datetime.fromtimestamp(now, TZ).hour
            if 1 <= h < 6:          # 北京时间凌晨，犯困是自然的
                return MOODS["sleepy"][0], "这个点困了"
            return MOODS["normal"][0], st.get("mood_reason") or ""
        return MOODS.get(tag, MOODS["normal"])[0], st.get("mood_reason") or ""

    def mood_detail(self, gid: str, now: float | None = None) -> str:
        """给 #状态 看的带数值版本。提示词里不用这个——模型看数字没意义。"""
        now = time.time() if now is None else now
        v, a = self._va(gid, now)
        m, why = self.mood(gid, now)
        s = f"{m}（v={v:+.2f} a={a:.2f}"
        if why:
            s += f"，{why}"
        return s + "）"

    def verbosity(self, gid: str, now: float | None = None) -> float:
        """情绪 + 饱腹 → 说话长短的系数。低落时话少，兴奋时话多一点，饿了话更少。

        这是让情绪和状态「真的有用」的地方：只写进提示词，模型多半当背景音
        忽略；把上限一起调了，低落时才真的说不出长句。

        白饭原来只影响提示词里那句「饿得说不出话」，实测一点用都没有——
        刚被投喂过（va 上去了）就算 0 碗，字数系数还是 1.0，嘴上说饿、说着
        长篇大论，这种不一致比完全不影响更伤角色。所以饿也进这个系数。
        """
        now = time.time() if now is None else now
        v, a = self._va(gid, now)
        if v <= -0.45:
            k = 0.75
        elif v <= -0.20:
            k = 0.88
        elif v >= 0.45 and a >= 0.5:
            k = 1.10
        else:
            k = 1.0
        return round(min(1.10, k * self.hunger_factor(gid, now)), 4)

    def hunger_factor(self, gid: str, now: float | None = None) -> float:
        """饱腹对「话多话少 / 主不主动」的折减系数。1.0 = 不饿。

        0 碗不拦回复（那会变成「饭没了就不理人」，是最难查的故障），
        只是让它话短一点、少主动一点——饿是语气，不是闸门。
        """
        if not self.cfg.get("persona.bowl_affects", True):
            return 1.0
        try:
            b, _desc = self.bowl_state(gid, now)
        except Exception:
            return 1.0
        weak = float(self.cfg.get("persona.weak_below", 3) or 0)
        if b <= 0:
            return 0.35
        if b < weak:
            return 0.7
        return 1.0

    def note_at(self, gid: str, now: float | None = None) -> int:
        """记一次「被 @ / 被使唤」，返回最近 10 分钟内的次数。

        连着被使唤三次以上就该闹脾气了——规则里明确说了讨厌被命令、被催。
        """
        now = time.time() if now is None else now
        st = self.g(gid, now)
        ts = [t for t in (st.get("at_ts") or []) if now - float(t) < 600]
        ts.append(now)
        st["at_ts"] = ts[-10:]
        self.dirty = True
        return len(ts)

    # ── 免打扰时段 ────────────────────────────────────────
    def in_quiet_hours(self, now: float | None = None) -> bool:
        """现在是不是「不该自己冒泡」的钟点。

        只管冒泡。插话是「群里正聊到某句，被吸引」——有人说话的时候凌晨也算
        有动静；冒泡是没有人在说话、自己主动开口，才需要压低。

        跨零点要支持（比如 22 到 6）：直接 `from <= h < to` 会把 22-6 判成
        空区间，永远不静音。所以 from > to 时拆成两段判断。
        """
        now = time.time() if now is None else now
        frm = int(self.cfg.get("chatter.idle_quiet_from", 0) or 0)
        to = int(self.cfg.get("chatter.idle_quiet_to", 9) or 0)
        if frm == to:
            return False                     # 起止相同 = 不设免打扰
        h = datetime.fromtimestamp(now, TZ).hour
        if frm < to:
            return frm <= h < to
        return h >= frm or h < to            # 跨零点：22-24 和 0-6 两段

    # ── 主动发言限流 ──────────────────────────────────────
    def chatter_allowed(self, gid: str, now: float | None = None) -> tuple[bool, str]:
        now = time.time() if now is None else now
        st = self.g(gid, now)
        gap = float(self.cfg.get("chatter.min_gap_min", 10) or 0)
        if gap > 0 and now - float(st.get("last_chatter") or 0) < gap * 60:
            return False, "刚说过话"
        cap = int(self.cfg.get("chatter.max_per_hour", 2) or 0)
        hour = int(now // 3600)
        if st.get("chatter_hour") != hour:
            st["chatter_hour"] = hour
            st["chatter_count"] = 0
        if cap > 0 and int(st.get("chatter_count") or 0) >= cap:
            return False, "这小时说得够多了"
        return True, ""

    def note_chatter(self, gid: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        st = self.g(gid, now)
        st["last_chatter"] = now
        st["chatter_count"] = int(st.get("chatter_count") or 0) + 1
        self.dirty = True

    # ── 短期上下文（只有内存，重启就忘，这没问题）──────────
    def push_ctx(self, gid: str, nick: str, text: str,
                 now: float | None = None, src: str = "human") -> None:
        text = (text or "").strip()
        if not text:
            return
        now = time.time() if now is None else now
        dq = self.ctx.get(str(gid))
        if dq is None:
            dq = deque(maxlen=CTX_MAX)
            self.ctx[str(gid)] = dq
        dq.append((now, nick or "某人", text[:300], src))

    def context_text(self, gid: str, n: int | None = None,
                     exclude_last: bool = False) -> str:
        """最近 n 条群聊，拼成提示词里的一段。

        exclude_last 用于「正在回应的就是最后一条」的场合：不排掉的话，
        【刚才群里在聊】和「他刚说」会出现同一句话，模型会当成两个人各说了一遍。
        """
        dq = self.ctx.get(str(gid))
        if not dq:
            return ""
        n = int(n if n is not None else self.cfg.get("chatter.context_n", 20))
        rows = list(dq)[-max(1, n):]
        if exclude_last and rows:
            rows = rows[:-1]
        out = []
        for ts, nick, text, src in rows:
            hhmm = datetime.fromtimestamp(ts, TZ).strftime("%H:%M")
            who = "我" if src == "bot" else nick
            out.append(f"[{hhmm}] {who}: {text}")
        return "\n".join(out)

    # ── 状态小结（给 #状态 用）────────────────────────────
    def status_line(self, gid: str, now: float | None = None) -> str:
        """喂给提示词的一行状态。口语化，模型才好顺着它的语气说话。"""
        now = time.time() if now is None else now
        b, desc = self.bowl_state(gid, now)
        m, why = self.mood(gid, now)
        cap = self.cfg.get("persona.bowl_max", 20)
        s = f"白饭 {b:g} 碗（上限 {cap}，{desc}），心情：{m}"
        if why:
            s += f"（{why}）"
        return s

    def summary(self, gid: str, now: float | None = None) -> str:
        return self.status_line(gid, now)

    def status_text(self, gid: str, now: float | None = None) -> str:
        """给 #状态 用的人话版：带情绪坐标，看得出「在往哪边走」。

        status_line 是喂给模型的，故意不带数字——模型看「v=+0.55」没有意义，
        反而容易在回复里把数字念出来。这个给人看，所以带上。
        """
        now = time.time() if now is None else now
        b, desc = self.bowl_state(gid, now)
        cap = self.cfg.get("persona.bowl_max", 20)
        return (f"白饭 {b:g} 碗（上限 {cap}，{desc}）"
                f"｜心情：{self.mood_detail(gid, now)}")
