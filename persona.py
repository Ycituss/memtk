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
1.4.0 起它只影响「嘴上怎么说」（想不想吃饭、讨不讨饭），不再影响话长和主动性
——那是精力的活。余额绝不真的拦截回复：真拦了会变成「饭没了就不理人」，
那是最难查的一类问题（用户只会觉得机器人挂了）。

1.5.0 起白饭会自己找吃的：低于 28 碗又没人喂，隔 40 分钟~2 小时自己加 3~8 碗
（只补到 28 碗，剩下 12 碗得靠人喂），碗越少越容易偷到多的；夜里（0-10 点）
不吃，这段时间掉饭也从 3 小时一碗改成 5 小时一碗。加饭这件事可以「被看见」——
Bot 那边会按概率让它小声嘟囔一句偷吃的话（台词从 25 条池子里随机抽）。

精力（energy）是第二条轨：群里有真人说话就回一点，自己说话就掉一点，没人说话
按小时自然衰减。它才是行为参数——话长系数和主动概率都乘它。分开的原因很实在：
白饭只有投喂能加，而「群里没人发投喂指令」是纯玩法的事，不该让行为状态永久
踩在地板上。1.3.x 就是这么坏的：碗 0 → 字数系数 0.35 → 看着像它坏了。
"""

import json
import os
import random
import re
import tempfile
import time
from collections import deque
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=float(os.environ.get("QQ_TZ_OFFSET", "8"))))

# 纯图消息的占位符（qq_chat.IMG_PLACEHOLDER）。老 ctx 里存过它，这里渲染时
# 清掉：它长得像全角括号动作，留着会被模型当成自己的句式照抄。
IMG_PH = re.compile(r"[（(]\s*发\s*了\s*[一1]?\s*张图\s*[)）]")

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

# 同一对坐标，说法随性格档走。
#
# 为什么要分：这几句是直接写进提示词的「内心状态」，「嘴硬着」「有点摆烂」
# 写在里面，它下一句就真的会摆烂——性格档说换乖巧，这里还留着傲娇的词，
# 换了等于没换。反过来也一样：想要傲娇的时候，「小声应了」会把脾气抹平。
STYLE_MOODS = {
    "cute": {
        "normal": "平常",
        "happy": "心情很好，尾巴晃个不停",
        "shy": "被夸得有点不好意思，小声应了",
        "grumpy": "有点小情绪，说话还是软软的",
        "sleepy": "困得直点头，说话含含糊糊",
        "sulky": "有点失落，声音变小了",
    },
    "tsundere": {
        "normal": "平常",
        "happy": "心情不错，有点雀跃",
        "shy": "有点害羞，嘴硬着",
        "grumpy": "在闹小脾气，有点摆烂",
        "sleepy": "犯困，眼皮打架",
        "sulky": "有点委屈，蔫蔫的",
    },
}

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
        # 自愈加饭的待播报队列：settle() 里可能加饭，但「要不要说一句」只有
        # Bot 那边能定（要知道群在不在应答、有没有人在连发）。所以这里只把
        # 「刚吃了几碗」记下来，由 worker 循环取走。
        self.pending_snacks: list[tuple[str, float, float]] = []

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
        # 这一轮「被连喊」是否已经罚过。10 分钟窗口只罚第一次，否则每条
        # 消息都叠一份 -0.34，情绪会当场撞底。
        st.setdefault("at_fined", False)
        # 最近一次被投喂的时刻。自愈要判「多久没人喂了」，没有这个字段就只能
        # 从 last_feed_by 里取最大值——那个人删了就丢了，还会被「同一个人」
        # 的间隔误伤。
        st.setdefault("last_feed_at", 0.0)
        # 下次可以自己扒拉两口的时间点，0 = 还没排。到点先看饭量：不饿就
        # 不排下一顿，等它真掉到阈值以下再重新计时（避免「一直守着表」）。
        st.setdefault("snack_at", 0.0)
        st.setdefault("snack_talk_at", 0.0)
        # 精力：和白饭分开的行为参数。首次见到这个群按配置给个起始值，
        # 时间戳也一起补——不补的话第一次读会按「从未更新」算出一段巨大衰减。
        st.setdefault("energy", float(self.cfg.get("energy.start", 0.7)))
        st.setdefault("energy_at", now)
        # 会话窗口回复的每小时计数。和 chatter_count 分开：两个通道各算各的，
        # 否则窗口里刚回两句，主动插话的额度就没了。
        st.setdefault("follow_hour", -1)
        st.setdefault("follow_count", 0)
        gs[str(gid)] = st
        return st

    # ── 白饭 ─────────────────────────────────────────────
    def _in_night(self, ts: float) -> bool:
        """是不是夜里（默认 00:00–10:00）。这段不吃夜宵，掉饭也慢。"""
        frm = int(self.cfg.get("persona.night_from", 0) or 0)
        to = int(self.cfg.get("persona.night_to", 10) or 0)
        if frm == to:
            return False                     # 起止相同 = 不分昼夜
        h = datetime.fromtimestamp(ts, TZ).hour
        if frm < to:
            return frm <= h < to
        return h >= frm or h < to            # 跨零点

    def _day_start(self, ts: float) -> float:
        """ts 所在这一天的白天开始时刻（night_to 点，默认今早 10:00）。"""
        to = int(self.cfg.get("persona.night_to", 10) or 0)
        d = datetime.fromtimestamp(ts, TZ)
        return d.replace(hour=to, minute=0, second=0, microsecond=0).timestamp()

    def _day_break(self, ts: float) -> float:
        """下一个白天开始时刻：夜里算今早 10:00，过了就是明早 10:00。"""
        start = self._day_start(ts)
        return start if start > ts else start + 86400

    def _cycle_hours(self, ts: float) -> float:
        """这一刻的自然消耗周期：白天 decay_hours，夜里 night_decay_hours。

        按「每一圈当时是几点」取，不做平均：22 点到次日 8 点明明只有 10 个
        小时，按白天速度算会多饿好几碗，而这个偏差刚好落在没人看的凌晨。
        """
        day = float(self.cfg.get("persona.decay_hours", 3) or 0)
        night = float(self.cfg.get("persona.night_decay_hours", 0) or 0)
        if night <= 0:
            return day
        return night if self._in_night(ts) else day

    def settle(self, gid: str, now: float | None = None) -> dict:
        """按流逝的时间扣饭，顺手看一眼要不要自己找点吃的。

        白天每 persona.decay_hours 小时掉一碗，夜里（night_from~night_to，默认
        0–10 点）改成 night_decay_hours 小时掉一碗——半夜没人说话，没道理还按
        白天的速度饿。

        扣完把 settled_at 往后推整数个周期、**保留零头**。直接设成 now 的话，
        频繁调用会让零头反复清零——本该 3 小时掉一碗，可能 5 小时都不掉。

        逐圈推进而不是 `span // 周期`：昼夜周期不一样，一次性除会把跨夜那段
        算错。碗数见底就停，剩下的时间直接算「已经饿到底」，不陪着空转。
        """
        now = time.time() if now is None else now
        st = self.g(gid, now)
        settled = float(st.get("settled_at") or now)
        guard = 0
        while settled < now and guard < 5000:
            guard += 1
            hours = self._cycle_hours(settled)
            if hours <= 0:
                # 关掉自然消耗时也要跟上时间，否则下次开启会一次扣一堆
                settled = now
                break
            step = hours * 3600
            if settled + step > now:
                break
            settled += step
            if float(st["bowl"]) <= 0:
                st["bowl"] = 0.0
                settled = now
                break
            st["bowl"] = float(st["bowl"]) - 1
            self.dirty = True
        st["settled_at"] = settled
        self._maybe_snack(gid, st, now)
        return st

    def _maybe_snack(self, gid: str, st: dict, now: float) -> float:
        """白饭自愈：饿着又没人喂，就自己溜去扒拉两口。返回这次吃了几碗。

        四个条件缺一不可：

          · `persona.snack_enabled` 开着
          · 碗数 < `snack_below`（默认 28，也就是「不到偷吃上限」）
          · 距上次被投喂 / 上次自己偷吃，已经过了随机间隔（默认 40–120 分钟）
          · 不在夜里 —— 半夜连偷吃都不许，早上再说

        夜里到点的那一顿不会冻着等到 10 点整：一到 10 点闸门打开，冻着的计时
        立刻满足，它就当场扑上来，跟定了闹钟一样。所以夜里到期时直接重排到
        「10 点 + 新的随机间隔」，早上这顿和白天任何一顿一样，是等出来的。

        间隔和分量都随机是刻意的：定时定量会让「讨饭」变成可预测的表演，
        随机一点才像活物自己摸去厨房。间隔到了但饭已经够吃，就把计时清零，
        等它真掉下来再重新开始，不提前守着一个表。

        偷吃只补到 `snack_cap`（默认 28），不会一路吃到 bowl_max（40）——
        那 12 碗的空档就是「投喂」这个玩法的位置：自愈负责别饿死，喂饭负责
        喂到饱。分量见 `_snack_amount`：碗越少，偷到多的概率越大。
        """
        if not self.cfg.get("persona.snack_enabled", True):
            return 0.0
        below = float(self.cfg.get("persona.snack_below", 28) or 0)
        if below <= 0:
            return 0.0
        bowl = float(st.get("bowl") or 0)
        if bowl >= below:
            st["snack_at"] = 0.0             # 不饿就别惦记，等真掉下来再计时
            return 0.0
        nxt = float(st.get("snack_at") or 0)
        if self._in_night(now):
            # 夜里不许吃。但欠着的这一顿不能留到早上：昨晚排的计时一到点就被
            # 冻住，10 点整闸门一开它当场扑上来，像定了闹钟——用户报的就是
            # 这个。所以夜里到期时把计时重排成「白天开始 + 新的随机间隔」，
            # 让早上这顿跟白天任何一顿一样，是等出来的。
            if nxt > 0 and now >= nxt:
                st["snack_at"] = self._day_break(now) + self._snack_gap()
                self.dirty = True
                print(f"  [bowl] 夜里到点不许吃，重排到 "
                      f"{int((st['snack_at'] - now) / 60)} 分钟后（10 点后）")
            return 0.0
        if nxt > 0 and now >= nxt and nxt < self._day_start(now):
            # 停机跨夜：早上起来发现计时早过了（可能是昨晚排的、也可能是老
            # 版本冻着的），同样不能一睁眼就吃，重新随机等一段。
            st["snack_at"] = now + self._snack_gap()
            self.dirty = True
            return 0.0
        if nxt <= 0:
            st["snack_at"] = now + self._snack_gap()
            self.dirty = True
            return 0.0
        if now < nxt:
            return 0.0
        lo = int(self.cfg.get("persona.snack_amount_min", 3) or 3)
        hi = int(self.cfg.get("persona.snack_amount_max", 8) or 8)
        if hi < lo:
            hi = lo
        cap = float(self.cfg.get("persona.snack_cap", below) or 0)
        if cap <= 0:
            cap = float(self.cfg.get("persona.bowl_max", 40))
        add = self._snack_amount(bowl, cap, lo, hi)
        st["bowl"] = min(cap, bowl + add)
        got = float(st["bowl"]) - bowl
        st["snack_at"] = now + self._snack_gap()
        self.dirty = True
        if got > 0:
            self.pending_snacks.append((str(gid), got, now))
            if len(self.pending_snacks) > 50:      # 没人取走时别无限长
                del self.pending_snacks[:-50]
            print(f"  [bowl] 饿到 {bowl:g} 碗，自己扒拉了两口 +{got:g}"
                  f" → {st['bowl']:g} 碗｜下一顿 {int((st['snack_at'] - now) / 60)} 分钟后")
        return got

    def _snack_amount(self, bowl: float, cap: float, lo: int, hi: int) -> float:
        """这次偷吃几碗。碗越少，越容易偷到多的。

        为什么不是均匀随机：均匀随机会出现「饿到 1 碗，只扒了两口变 3 碗」，
        下一顿还得等 40 分钟——饿的时候反而吃得更少，观感是它不紧不慢。
        真人饿狠了一次吃得多，快饱的时候才挑两口，所以用三角分布把众数按
        「离吃饱还有多远」插值：空碗时众数贴着 hi，快到时贴着 lo。

        ±0.5 是为了让两端的整数也真能抽到（不加的话 triangular 的端点
        密度趋近 0，3 碗和 8 碗几乎不出现）。
        """
        lo = max(1, lo)
        hi = max(lo, hi)
        if hi == lo or cap <= 0:
            return float(lo)
        ratio = max(0.0, min(1.0, bowl / cap))      # 0 = 空碗，1 = 已经到偷吃上限
        mode = hi - (hi - lo) * ratio
        n = int(round(random.triangular(lo - 0.5, hi + 0.5, mode)))
        return float(max(lo, min(hi, n)))

    def _snack_gap(self) -> float:
        """下次允许偷吃的间隔（秒）。40~120 分钟之间随机。"""
        lo = float(self.cfg.get("persona.snack_gap_min", 40) or 40) * 60
        hi = float(self.cfg.get("persona.snack_gap_max", 120) or 120) * 60
        if hi < lo:
            hi = lo
        return random.uniform(lo, hi)

    def drain_snacks(self) -> list[tuple[str, float, float]]:
        """取走「刚偷吃」的记录。由 Bot 在 worker 线程里调，决定要不要出声。"""
        if not self.pending_snacks:
            return []
        out = self.pending_snacks[:]
        self.pending_snacks.clear()
        return out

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
        # 投喂优先于自愈：正好到点有人喂了，就不该同一秒又自己扒拉一口——
        # 现场会变成「我喂了它，它还说偷偷吃了两口」，白白多两碗。
        # 所以先把下一顿往后推，再结算时间。
        st0 = self.g(gid, now)
        st0["snack_at"] = now + self._snack_gap()
        st = self.settle(gid, now)
        gap = float(self.cfg.get("persona.feed_gap_s", 60) or 0)
        by = st.get("last_feed_by") or {}
        if qq and gap > 0 and now - float(by.get(qq, 0)) < gap:
            return float(st["bowl"]), False
        cap = float(self.cfg.get("persona.bowl_max", 40))
        st["bowl"] = min(cap, float(st["bowl"]) + float(amount))
        # 有人喂了，下一顿自然往后推：「没人投喂才自己找吃的」是靠这条成立的。
        # 不重置的话，刚被喂完照样按旧表去偷吃，看着就像它贪得无厌。
        st["last_feed_at"] = now
        st["snack_at"] = now + self._snack_gap()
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
        v, a = self._va(gid, now)
        # 累瘫了盖过一切情绪：没力气还雀跃不合理。
        # 1.4.0 起这一条看精力，不看白饭——白饭是玩法，饿了可以不高兴，
        # 但不该因为「没人发投喂指令」就一整周都蔫着。
        if self.energy(gid, now) <= 0.12:
            return self.mood_desc("sleepy"), "没什么精神"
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
                return self.mood_desc("sleepy"), "这个点困了"
            return self.mood_desc("normal"), st.get("mood_reason") or ""
        return self.mood_desc(tag), st.get("mood_reason") or ""

    def mood_desc(self, tag: str) -> str:
        """标签 → 这个性格档下的一句说法。

        说法本身会影响它的表现（这是提示词里的内心状态），所以不能混档：
        乖巧档里写「有点摆烂」，下一句它就真的摆烂。
        """
        st = str(self.cfg.get("persona.style", "cute") or "cute").strip().lower()
        table = STYLE_MOODS.get(st) or STYLE_MOODS["cute"]
        return table.get(tag) or MOODS.get(tag, MOODS["normal"])[0]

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
        """情绪 + 精力 → 说话长短的系数。低落时话少，兴奋时话多一点，累了话更少。

        这是让情绪和状态「真的有用」的地方：只写进提示词，模型多半当背景音
        忽略；把上限一起调了，低落时才真的说不出长句。

        1.4.0 起系数里的「饿」换成「精力」：白饭是投喂玩法，精力才是行为参数。
        混在一起的后果是「没人发投喂指令」这种纯玩法的事，把话长永久压到底，
        看着像坏了。现在碗只影响它嘴上怎么说（status_line），不再掐长度。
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
        return round(min(1.10, k * self.energy_factor(gid, now)), 4)

    # ── 精力（和白饭分开的第二条轨）───────────────────────
    def energy(self, gid: str, now: float | None = None) -> float:
        """当前精力 0~1。读的时候按流逝时间折算衰减，和情绪坐标同一套做法。

        为什么不放在 settle() 里按整周期扣：精力是连续的（一条消息 +0.05），
        整周期取整会让「聊了半小时」和「一句话没说」算出一样的结果。

        为什么要一小时一小时推进、而不是一次乘出总衰减：白天是往下掉，夜里
        是慢慢回血（睡着的那段本来就该缓过来）。不按钟点分段的话，一夜过去
        照样扣 1.2、早上一起床就是 0 —— 那又回到「怎么聊都提不起劲」。
        """
        now = time.time() if now is None else now
        st = self.g(gid, now)
        if not self.cfg.get("energy.enabled", True):
            return 1.0
        try:
            e = float(st.get("energy"))
        except (TypeError, ValueError):
            e = float(self.cfg.get("energy.start", 0.7))
        at = float(st.get("energy_at") or now)
        day = float(self.cfg.get("energy.decay_per_hour", 0.08) or 0)
        night = float(self.cfg.get("energy.night_gain_per_hour", 0.05) or 0)
        if now > at:
            t = at
            # 最多推一周：再长的空档两端早就撞到 0 / 1 了，继续算没有意义，
            # 顺带防住 energy_at 是脏数据（比如 0）时在这里空转。
            for _ in range(24 * 7):
                if t >= now:
                    break
                step = min(3600.0, now - t)
                h = step / 3600.0
                if night > 0 and self._in_night(t):
                    e = min(1.0, e + night * h)
                elif day > 0:
                    e = max(0.0, e - day * h)
                t += step
        e = max(0.0, min(1.0, e))
        # 只有真的变了才写脏标记：这个函数每条消息都会调，
        # 每次都置 dirty 会让 save() 每 20 秒都在写盘。
        if abs(e - float(st.get("energy") or 0)) > 1e-6:
            self.dirty = True
        st["energy"] = e
        st["energy_at"] = now
        return e

    def note_activity(self, gid: str, n: int = 1, now: float | None = None) -> float:
        """群里有真人说话 → 回一点精力。这是「聊天多的群不该一直蔫」的落点。"""
        now = time.time() if now is None else now
        if not self.cfg.get("energy.enabled", True):
            return 1.0
        e = self.energy(gid, now)
        gain = float(self.cfg.get("energy.per_msg", 0.02) or 0) * max(1, int(n))
        st = self.g(gid, now)
        st["energy"] = max(0.0, min(1.0, e + gain))
        st["energy_at"] = now
        self.dirty = True
        return st["energy"]

    def spend_energy(self, gid: str, now: float | None = None) -> float:
        """说一句扣精力。扣到 0 也不拦回复，只是话更短、更不主动。"""
        now = time.time() if now is None else now
        if not self.cfg.get("energy.enabled", True):
            return 1.0
        e = self.energy(gid, now)
        cost = float(self.cfg.get("energy.per_reply", 0.08) or 0)
        st = self.g(gid, now)
        st["energy"] = max(0.0, e - cost)
        st["energy_at"] = now
        self.dirty = True
        return st["energy"]

    def energy_factor(self, gid: str, now: float | None = None) -> float:
        """精力对「话多话少 / 主不主动」的折减系数。1.0 = 精神，0.45 = 累瘫。

        分段而不是线性一道到底：0.25 以下才明显压，是因为「中等精力」的
        表现本来就该和「精神」差不多——只在两端有差别，才像个状态而不是旋钮。
        """
        if not self.cfg.get("energy.enabled", True):
            return 1.0
        try:
            e = self.energy(gid, now)
        except Exception:
            return 1.0
        low = float(self.cfg.get("energy.low", 0.25) or 0)
        high = float(self.cfg.get("energy.high", 0.60) or 0)
        if e <= 0:
            return 0.45
        if e < low:
            return round(0.45 + (e / low) * 0.45, 4)      # 0~0.25 → 0.45~0.90
        if e < high:
            span = max(1e-6, high - low)
            return round(0.90 + ((e - low) / span) * 0.20, 4)   # 0.25~0.6 → 0.90~1.10
        return 1.10

    def energy_desc(self, gid: str, now: float | None = None) -> str:
        """给提示词看的一句人话。模型看「精力 63%」没感觉，看「还算有劲」才演得出来。"""
        e = self.energy(gid, now)
        low = float(self.cfg.get("energy.low", 0.25) or 0)
        high = float(self.cfg.get("energy.high", 0.60) or 0)
        if e <= 0.05:
            return "累得不想开口"
        if e < low:
            return "有点没劲，懒得说长句"
        if e < high:
            return "还算有劲"
        return "精神头很足"


    def note_at(self, gid: str, now: float | None = None,
                real: bool = True) -> int:
        """记一次「被 @ / 被使唤」，返回最近 10 分钟内的次数。

        连着被使唤三次以上就该闹脾气了——规则里明确说了讨厌被命令、被催。

        `real=False` 是引用回复：那是「接着这句话往下说」，不是使唤。算进去的
        后果很直接——一晚上正常引用着聊，计数一路涨到 7、每条都罚一次，v 被按
        到 -0.99，看着像坏了。引用该回，但不该算进「烦」的账上。
        """
        now = time.time() if now is None else now
        st = self.g(gid, now)
        ts = [t for t in (st.get("at_ts") or []) if now - float(t) < 600]
        if real:
            ts.append(now)
        st["at_ts"] = ts[-10:]
        # 窗口滑回门槛以下 = 这一轮「被连喊」过去了，下次跨过才能再罚一次
        if len(ts) < 3:
            st["at_fined"] = False
        self.dirty = True
        return len(ts)

    def at_fine_due(self, gid: str, n: int, now: float | None = None) -> bool:
        """这一轮「被连喊」该不该罚一次。同一个 10 分钟窗口里只罚第一次。

        原来的写法是「n ≥ 3 就每条消息叠一次 -0.34」，一分钟七条就是 -2.38，
        情绪坐标当场撞底 —— 撞底之后半衰期都救不回来，一次热闹的晚上能把
        它按死在「闹小脾气」。烦躁是「被连着使唤」这件事本身，不是每条消息
        各罚一笔。
        """
        st = self.g(gid, now)
        if n < 3 or st.get("at_fined"):
            return False
        st["at_fined"] = True
        self.dirty = True
        return True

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

    # ── 会话窗口回复的限流（和 chatter 各算各的）──────────
    def follow_allowed(self, gid: str, now: float | None = None) -> tuple[bool, str]:
        """窗口内回复能不能发。

        为什么不复用 chatter_allowed：那边有 10 分钟最小间隔，是给「群里没人
        叫它、它自己想插一句」用的。窗口内是接着聊，10 分钟间隔等于上来就掐断
        对话——一个功能做了却不生效，比没做更糟。这里只留每小时一个总闸。
        """
        now = time.time() if now is None else now
        st = self.g(gid, now)
        cap = int(self.cfg.get("follow.max_per_hour", 12) or 0)
        hour = int(now // 3600)
        if st.get("follow_hour") != hour:
            st["follow_hour"] = hour
            st["follow_count"] = 0
        if cap > 0 and int(st.get("follow_count") or 0) >= cap:
            return False, f"这一小时跟着聊了 {cap} 次"
        return True, ""

    def note_follow(self, gid: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        st = self.g(gid, now)
        hour = int(now // 3600)
        if st.get("follow_hour") != hour:
            st["follow_hour"] = hour
            st["follow_count"] = 0
        st["follow_count"] = int(st.get("follow_count") or 0) + 1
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
                     exclude_last: bool = False,
                     skip_ts: set | None = None) -> str:
        """最近 n 条群聊，拼成提示词里的一段。

        exclude_last 用于「正在回应的就是最后一条」的场合：不排掉的话，
        【刚才群里在聊】和「他刚说」会出现同一句话，模型会当成两个人各说了一遍。

        skip_ts 是「连发合并」用的：一轮合并了三条消息，这三条都已经在
        「他刚说」里逐行列出，上下文里再各出现一次，模型会以为讲了六遍。
        按时间戳精确剔除，不用「排掉最后 N 条」——那 N 条之间可能插了别人的话。
        """
        dq = self.ctx.get(str(gid))
        if not dq:
            return ""
        n = int(n if n is not None else self.cfg.get("chatter.context_n", 20))
        rows = list(dq)[-max(1, n):]
        if exclude_last and rows:
            rows = rows[:-1]
        if skip_ts:
            rows = [r for r in rows if r[0] not in skip_ts]
        out = []
        for ts, nick, text, src in rows:
            hhmm = datetime.fromtimestamp(ts, TZ).strftime("%H:%M")
            who = "我" if src == "bot" else nick
            # 图片按消息分流：当前这句的图由调用方转成 image_url 块，
            # 窗口里更早的图用生成好的文字描述代替——模型记住「那张图是什么」，
            # 不用再传图片块，也不会对不上号。没描述成功才留通用标记。
            def _img_text(m):
                parts = m.group(1).split("|", 1)
                return f"[图：{parts[1]}]" if len(parts) > 1 and parts[1] else "[之前发过一张图]"

            text = re.sub(r"\[IMG:([^\]]+)\]", _img_text, text or "")
            # 老 ctx 里可能还留着「（发了一张图）」：图已由上面的标记表示，
            # 这句只是重复，而且会被模型照抄成自己的动作。
            text = " ".join(IMG_PH.sub(" ", text).split())
            if not text:
                text = "[图]"
            out.append(f"[{hhmm}] {who}: {text}")
        return "\n".join(out)

    def context_images(self, gid: str, ts_set: set | None = None,
                       limit: int = 8) -> list[str]:
        """取「这次正在回应的消息」里的图片，不取窗口里的历史图。

        为什么要收紧：原来把整个窗口的图片都找出来一起塞给模型，多张图堆在
        user 末尾，而文字上下文里只有一串「（图）」——模型分不清哪张图是
        谁在什么时候发的，回答常常张冠李戴。现在只认 ts_set（来自合并槽的
        精确时间戳）里的图，那些就是「当前这句」带的图，关系天然清楚。
        ts_set 为空时返回空——不会退回「取全部」那种模糊行为。
        """
        if not ts_set:
            return []
        dq = self.ctx.get(str(gid))
        if not dq:
            return []
        out: list[str] = []
        for ts, _nick, text, _src in dq:
            if float(ts) not in {float(t) for t in ts_set}:
                continue
            for u in re.findall(r"\[IMG:([^\]]+)\]", text or ""):
                # 标记格式 [IMG:文件名|描述]，只取文件名
                key = u.split("|", 1)[0]
                if key not in out:
                    out.append(key)
        return out[-max(1, limit):]

    def attach_image_desc(self, gid: str, ts_set: set, key: str,
                          desc: str) -> bool:
        """给当前消息的那条 ctx 记录补上图片描述，返回有没有改到。

        描述只在确认要回复时才生成（收图时还不知道会不会用）。生成后写回
        ctx，之后这张图在上下文里就是「[图：描述]」文字，不必再传图片块。
        只改 ts_set 里的记录——那是当前正在回应的消息，别误改别人的。
        """
        if not desc or not ts_set or not key:
            return False
        dq = self.ctx.get(str(gid))
        if not dq:
            return False
        wanted = {float(t) for t in ts_set}
        mark_old = f"[IMG:{key}]"
        mark_new = f"[IMG:{key}|{desc}]"
        hit = False
        for i, (ts, nick, text, src) in enumerate(dq):
            if float(ts) not in wanted or mark_old not in (text or ""):
                continue
            dq[i] = (ts, nick, text.replace(mark_old, mark_new), src)
            hit = True
        if hit:
            self.dirty = True
        return hit

    # ── 状态小结（给 #状态 用）────────────────────────────
    def status_line(self, gid: str, now: float | None = None) -> str:
        """喂给提示词的一行状态。口语化，模型才好顺着它的语气说话。

        1.4.0 起「精力」和「白饭」分开写：精力决定它说不说得动（行为），
        白饭只决定它想不想吃饭（玩法）。原来只有白饭，于是没人喂就永久
        「饿得说不出话」，而实际上群里聊得正欢——状态和行为自相矛盾。
        """
        now = time.time() if now is None else now
        b, bdesc = self.bowl_state(gid, now)
        m, why = self.mood(gid, now)
        e = self.energy(gid, now)
        edesc = self.energy_desc(gid, now)
        s = f"精力 {e * 100:.0f}%（{edesc}），白饭 {b:g} 碗（{bdesc}），心情：{m}"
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
        b, bdesc = self.bowl_state(gid, now)
        cap = self.cfg.get("persona.bowl_max", 40)
        e = self.energy(gid, now)
        s = (f"精力 {e * 100:.0f}%（{self.energy_desc(gid, now)}）"
             f"｜白饭 {b:g} 碗（上限 {cap}，{bdesc}）"
             f"｜心情：{self.mood_detail(gid, now)}")
        # 自愈的下一顿。人肉排查「它为什么加饭了 / 为什么没加」全靠这一行，
        # 否则只能去翻 persona.json 里那个时间戳自己换算。
        st = self.g(gid, now)
        nxt = float(st.get("snack_at") or 0)
        if not self.cfg.get("persona.snack_enabled", True):
            s += "｜偷吃：关"
        elif b >= float(self.cfg.get("persona.snack_below", 28) or 0):
            s += "｜偷吃：不饿，没排表"
        elif nxt <= 0:
            s += "｜偷吃：饿着，等着排表"
        elif self._in_night(now):
            # 夜里的计时是排给「10 点之后」的，直接显示绝对值没意义，
            # 换成「10 点后再等多久」，跟白天那句读法一致。
            left = max(0, int((nxt - self._day_break(now)) / 60)) if nxt > 0 else 0
            s += f"｜偷吃：夜里不吃，10 点后再等 {left} 分钟"
        else:
            s += f"｜偷吃：{max(0, int((nxt - now) / 60))} 分钟后"
        return s
