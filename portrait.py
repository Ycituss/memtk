#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""portrait.py — 谁是谁、谁跟谁熟、这个群怎么说话、我是谁

和另外两个存储的分工，先划清楚，不然很快就会互相打架：

  qq_memory.db   这个群四年来说过的话，208MB，按语义检索（「断丝怎么解决」）
  persona_state  此刻的状态：几碗饭、什么心情、刚才二十句（JSON，频繁改写）
  profiles.db    稳定的社会结构：谁是什么人、谁跟谁熟、群里常用的说法（本文件）

为什么单独一个库而不是塞进 persona_state.json：
  · 这里的写入是「每条消息都动」，而 persona_state 是每 20 秒整体重写成 JSON。
    几十个人的口头禅、几百个群术语塞进去，每次重写都要序列化一遍，白费 CPU。
  · 这些数据是「累计统计」，天然适合 SQL 聚合（谁最活跃、群里的说法有哪些），
    JSON 里做同样的事得先全部读进内存再排序。

成本约束（这是设计前提，不是优化项）：
  · observe() 每条消息只做几次 INSERT/UPDATE，**不调用任何模型**，成本为 0。
  · 注入给提示词的画像块控制在 100 token 上下，相对 1300 token 的基线不到 10%。
  · 唯一需要花 token 的是「自我认知」自我总结，默认关闭（portrait.self_enabled）。
  · 因此这套东西开着也不会让「一次回复变成三五次模型调用」——那正是另一套
    方案（MaiBot）贵的地方，这里刻意不学。
"""

import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=float(os.environ.get("QQ_TZ_OFFSET", "8"))))

SCHEMA = """
CREATE TABLE IF NOT EXISTS members_profile(
    gid      TEXT NOT NULL,
    qq       TEXT NOT NULL,
    nick     TEXT NOT NULL DEFAULT '',
    msg_n    INTEGER NOT NULL DEFAULT 0,
    char_n   INTEGER NOT NULL DEFAULT 0,
    first_at REAL NOT NULL DEFAULT 0,
    last_at  REAL NOT NULL DEFAULT 0,
    hours    INTEGER NOT NULL DEFAULT 0,   -- 24 位掩码：历史累计哪几个小时说过话
    recent_hours INTEGER NOT NULL DEFAULT 0, -- 近 30 天的同一张掩码，用来分辨「以前」和「现在」
    recent_at REAL NOT NULL DEFAULT 0,     -- recent_hours 的窗口起点
    feed_n   INTEGER NOT NULL DEFAULT 0,   -- 喂过机器人几次
    at_bot_n INTEGER NOT NULL DEFAULT 0,   -- 喊过机器人几次
    got_n    INTEGER NOT NULL DEFAULT 0,   -- 机器人回过他几次
    PRIMARY KEY(gid, qq)
);

CREATE TABLE IF NOT EXISTS member_terms(
    gid TEXT NOT NULL, qq TEXT NOT NULL, term TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 1, last_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(gid, qq, term)
);

-- 关系：n 是双向合计，n_out 是 a 主动找 b，n_in 是 b 主动找 a。
-- 为什么必须分方向：「我 @ 他十次」和「他 @ 我十次」在社交上完全不是一回事，
-- 只留合计会把单方面热情的人和互相捧场的人算成一样。
CREATE TABLE IF NOT EXISTS relations(
    gid TEXT NOT NULL, a TEXT NOT NULL, b TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 1,
    n_out INTEGER NOT NULL DEFAULT 0,
    n_in INTEGER NOT NULL DEFAULT 0,
    last_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(gid, a, b)
);

CREATE TABLE IF NOT EXISTS group_terms(
    gid TEXT NOT NULL, term TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 1, first_at REAL NOT NULL DEFAULT 0,
    last_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(gid, term)
);

-- 称呼：群里怎么叫某个人。这是「老张」「印刷佬」这类叫法和 QQ 号之间
-- 唯一能落地的桥——昵称表里根本没有这些词，任何模糊匹配都命中不了。
-- 一个称呼可以指向多个号（群里两个「老张」很正常），所以主键带上 qq，
-- 解析时按 conf / hit 排序取最可信的那个，并在回显里把 QQ 号带出来让人核对。
--   source: manual（管理号登记，最可信）/ cooccur（从历史 @ 共现挖出来的候选）
CREATE TABLE IF NOT EXISTS aliases(
    gid     TEXT NOT NULL,
    alias   TEXT NOT NULL,
    qq      TEXT NOT NULL,
    source  TEXT NOT NULL DEFAULT 'manual',
    conf    REAL NOT NULL DEFAULT 1.0,
    hit     INTEGER NOT NULL DEFAULT 0,
    made_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(gid, alias, qq)
);
CREATE INDEX IF NOT EXISTS ix_alias_lookup ON aliases(gid, alias);

-- 机器人对自己的认知。低频、由模型总结、默认关闭。
CREATE TABLE IF NOT EXISTS self_notes(
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    gid     TEXT NOT NULL,
    text    TEXT NOT NULL,
    made_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_self_gid ON self_notes(gid, made_at DESC);
-- 词表的读法永远是「这个群/这个人里出现最多的几个」。没有这两个索引，
-- 每次 injection 都要全表扫——两万条消息就能堆出十万行，扫一次几十毫秒，
-- 而注入是每条回复都要做的。
CREATE INDEX IF NOT EXISTS ix_mt_lookup ON member_terms(gid, qq, n DESC);
CREATE INDEX IF NOT EXISTS ix_mt_term ON member_terms(gid, term);
CREATE INDEX IF NOT EXISTS ix_gt_lookup ON group_terms(gid, n DESC);
CREATE INDEX IF NOT EXISTS ix_rel_lookup ON relations(gid, a, n DESC);

-- 表达：这个群「怎么说话」。由 expression.py 离线学出来，运行时只读不写，
-- 所以聊天里一条模型调用都不会多。放在同一个库是为了备份时只搬一个文件。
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

-- 回填水位：记「这个群的历史已经处理到 memories 的哪一条」。
-- 没有这张表，backfill.py 每跑一次就把 msg_n / 词频 / 关系全量再加一遍——
-- 跑两遍「说过 2000 句」变 4000 句，而用户完全看不出是重复计数。
-- last_id 用的是 memories.id（自增，实测与 created_at 同序），
-- 所以只存一个整数就够，不用存已处理 id 集合。
CREATE TABLE IF NOT EXISTS backfill_state(
    gid     TEXT PRIMARY KEY,
    last_id INTEGER NOT NULL DEFAULT 0,
    done_at REAL NOT NULL DEFAULT 0
);
"""

# 老库升级：CREATE TABLE IF NOT EXISTS 不会给已存在的表补列，必须单独 ALTER。
# 只加列不加索引，全是带默认值的，几十万行也是一瞬间的事。
MIGRATIONS = (
    ("members_profile", "recent_hours", "INTEGER NOT NULL DEFAULT 0"),
    ("members_profile", "recent_at", "REAL NOT NULL DEFAULT 0"),
    ("relations", "n_out", "INTEGER NOT NULL DEFAULT 0"),
    ("relations", "n_in", "INTEGER NOT NULL DEFAULT 0"),
)

# 按标点和空白切短语。切完的片段本身就是候选「说法」——群里的黑话几乎都是
# 逗号之间那几个字（「搞不定」「含水率超标」），不需要分词器。
PHRASE_SPLIT = re.compile(r"[，。！？、；：\s,.!?;:~…/\[\]（）()\"'“”‘’【】《》<>]+")

# ── 切分前先剥掉的噪音 ─────────────────────────────────────
# 分层剥，每层只解决一类，别揉成一个正则：
#   · CQ 码（[CQ:at,qq=…]）：实时消息里的 @ 是它
#   · 引用块（[回复 张三]）：导入的历史记录里，引用回复长这样
#   · @昵称：字符串形态的 @，或者客户端把 at 段拼进正文
#
# 原来是一整条 `@[^\s…]{1,16}`，实测漏得很厉害：
#   「@厦门-阿随 你看」→ 昵称里带 `-` 能剥，但带空格的「@阿随 老板」只剥掉前半截，
#                        残留的「老板」成了高频词；
#   「[回复 厦门-阿随]」→ 旧的方括号规则只认 1~6 字，这条 8 个字，整块留下，
#                        被 PHRASE_SPLIT 按 [] 和空格切开，「回复」「厦门-阿随」
#                        双双进词表——用户看到的「口头禅是一串群昵称」就是这么来的。
CQ_RE = re.compile(r"\[CQ:[^\]]*\]")
REPLY_REF_RE = re.compile(r"\[回复[^\]]{0,40}\]")
# 兜底：@ 后面跟 QQ 号，或者跟一段没有空格/标点的字符。只在昵称表没命中时生效，
# 所以宁可保守（遇到空格、标点就停），剥不干净也比把正文一起吃掉强。
AT_BARE_RE = re.compile(r"[@＠](?:\d{5,12}|[^\s@＠，,。！？!?、；;:：]{1,16})")
SHORT_BRACKET_RE = re.compile(r"\[[^\[\]]{1,6}\]")

# 称呼的合法字符：中文、字母、数字，不许空格/标点/@。
# 不是洁癖——称呼要拿来在一句话里做包含匹配，带空格的称呼边界根本划不出来，
# 带 @ 的会被剥 @ 的规则先吃掉。
_NICK_OK = re.compile(r"^[\w\u4e00-\u9fff·\-]+$")

# 昵称表的最长长度缓存（按集合内容做键）。一次回填里昵称集固定，算一次就够。
_NICK_MAX_CACHE: dict[frozenset, int] = {}


def _nick_key(nicks) -> tuple[frozenset, int]:
    """昵称集合 → (集合本身, 最长几个字)。

    回填会把昵称集以 frozenset 传进来，直接拿它当键，避免每条消息都重建
    一次（四十万条 × 上千个昵称的哈希，白白多花几秒）。
    """
    key = nicks if isinstance(nicks, frozenset) else frozenset(n for n in nicks or () if n)
    ml = _NICK_MAX_CACHE.get(key)
    if ml is None:
        ml = max((len(x) for x in key), default=0)
        _NICK_MAX_CACHE[key] = ml
    # 群名片上限 60 字节，再长不可能是昵称；封顶只是防止脏数据把扫描窗口拉爆
    return key, min(ml, 30)


def _strip_at_table(t: str, nicks) -> str:
    """在 @ 后面按昵称表做最长匹配，命中就整段删掉。

    为什么不用「一条大正则把上千个昵称拼成 alternation」：试过，且踩了两个坑。
    一是正则分支数一多就得截断（原来卡 400 个），而实测 482 人的群曾用名轻松
    过千——截断意味着大半个词典根本没生效，剥不掉的昵称照样进词表；二是不截断
    的话，四十万条消息每条都要让引擎试上千个分支，白烧时间。

    查表法是 O(1) 的：@ 后面长度从长到短试 set 成员，最多几十次哈希，词典多大
    都不影响速度，也就不需要任何上限。中文消息里 @ 本来就少，整体比正则还快。
    """
    key, max_len = _nick_key(nicks)
    if not key or max_len <= 0:
        return t
    n = len(t)
    out: list[str] = []
    i = 0
    while i < n:
        ch = t[i]
        if ch == "@" or ch == "＠":
            # 从长到短试：@阿随的猫 不该被 阿随 抢走
            hit = 0
            for L in range(min(max_len, n - i - 1), 0, -1):
                if t[i + 1:i + 1 + L] in key:
                    hit = L
                    break
            if hit:
                out.append(" ")
                i += 1 + hit
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def strip_noise(text: str, nicks=None) -> str:
    """剥掉 CQ 码、引用块、@昵称，只留人说的话。

    nicks 给的是「这个群里所有出现过的昵称」，给了才能精确剥；不给就只走兜底
    正则，能剥掉大部分，但含空格、和正文连写的昵称会留残渣。
    """
    t = CQ_RE.sub(" ", text or "")
    t = REPLY_REF_RE.sub(" ", t)
    if nicks:
        t = _strip_at_table(t, nicks)
    head = t
    t = AT_BARE_RE.sub(" ", t)
    # 兜底正则是贪婪的，昵称表没命中时会把「@李四你看这个」整句吃掉。
    # 吃正文比留昵称严重得多——一个人说的话被清空，画像会直接失真。
    # 所以剥完几乎什么都不剩时，退一步只删 @ 符号，把句子还回去。
    if len(head.strip()) >= 4 and len(t.strip()) < 2:
        t = re.sub(r"[@＠]", " ", head)
    t = SHORT_BRACKET_RE.sub(" ", t)
    return t


def nick_hit(term: str, nicks) -> bool:
    """这个词是不是（或包含）某人的昵称。

    精确相等远远不够：全局过滤时昵称被切成 2~3 字滑窗，「厦门-阿随」会漏出
    「厦门」「阿随」；名字只写一半也会漏。所以按「互相包含」判——词是昵称的
    片段、昵称是词的片段，都算命中。代价是有人昵称恰好叫「搞不定」时，这个
    真口癖会被误挡：极罕见，且误挡只是少一条词，不会说错话。
    """
    if not term or not nicks:
        return False
    if term in nicks:
        return True
    if len(term) < 2:
        return False
    for n in nicks:
        if len(n) >= 2 and (term in n or n in term):
            return True
    return False

# 只由这些字组成的片段没有信息量（「我也」「就是」「不是」）。用「全部字都是
# 功能字」判，比维护一张短语黑名单稳：中文的虚词组合是穷举不完的。
FUNC_CHARS = set(
    "的了着过吗呢吧啊呀哈嗯哦呃是在有和跟就都也还很太不没别让把被给对从向为以与及或但而"
    "且如因所以这那个我你他她它您咱啥又再才更最")

# 纯套话，出现再多也不值得当成这个群的特色
STOP_PHRASES = {
    "哈哈", "哈哈哈", "哈哈哈哈", "呵呵", "嗯嗯", "好的", "收到", "在吗", "你好",
    "可以", "没有", "什么", "怎么", "这个", "那个", "我们", "你们", "他们",
    "不是", "就是", "还是", "然后", "所以", "但是", "因为", "如果", "已经",
    "今天", "现在", "时候", "问题", "东西", "事情", "知道", "觉得", "应该",
}

# 以这些字开头的短片段几乎不可能是口头禅，只会是滑窗切出来的半截话。
# 例子：从「这个料又断丝了」滑出「个料又」——频次够高、也不是任何已选词的
# 子串，光靠 _dedupe_terms 压不掉。真正的口头禅极少以虚词开头（「搞不定」
# 「离谱」「绝了」都不），所以这条规则误伤的代价很小。
STOP_HEADS = set("的了个这那就又也还都很不没在是有和跟把被让给去来上下中里着过地得要会能")

# 高频通用词。为什么要一张人工表而不是统计过滤：试过「多少人说过」的比例
# 判据，但一个 161 人的群里真正活跃的只有三四十人，「真的」「喜欢」的覆盖率
# 也才 15%，跟「离谱」拉不开差距。没有通用语料做基准时，词表是最直接的解法。
# 代价是会漏掉一些新的通用词，但那只是多一条噪音，不会说错话。
COMMON_WORDS = {
    "真的", "看看", "喜欢", "好看", "一个", "可以", "觉得", "知道", "什么", "这个",
    "那个", "现在", "时候", "就是", "不是", "我们", "你们", "他们", "没有", "还是",
    "因为", "所以", "如果", "已经", "今天", "明天", "昨天", "东西", "事情", "问题",
    "感觉", "可能", "应该", "需要", "希望", "开心", "难过", "厉害", "可爱", "漂亮",
    "不错", "好玩", "谢谢", "晚安", "早安", "吃饭", "睡觉", "上班", "下班", "工作",
    "学习", "游戏", "手机", "电脑", "照片", "视频", "表情", "图片", "语音", "红包",
    "群里", "大家", "朋友", "兄弟", "姐妹", "老板", "老师", "同学", "自己", "这样",
    "那样", "一下", "一点", "有点", "很多", "非常", "特别", "一直", "总是", "刚才",
    "马上", "后来", "然后", "但是", "而且", "或者", "虽然", "不过", "其实", "确实",
    "反正", "简单", "麻烦", "重要", "主要", "开始", "结束", "出来", "进去", "回来",
    "过去", "起来", "下来", "上来", "好像", "大概", "差不多", "有意思", "为什么",
    "怎么办", "什么样", "怎么样", "是不是", "有没有", "能不能", "对不对", "好的",
    "行吧", "算了", "没事", "有空", "一起", "准备", "发现", "记得", "告诉", "看到",
    "听到", "想到", "做到", "找到", "遇到", "跑到", "拿到", "回到", "不到", "得到",
    # 「我 + 单字动词」这类组合出现频率天然高，但完全没有群的特色。
    # 注意不要连「我服了」「我说真的」一起挡掉——那些是真口癖，很好用。
    "我要", "我想", "我看", "我说", "我也", "我就", "我的", "我们", "直接", "但是",
    "不过", "然后", "还有", "没有", "你们", "他们", "啥都", "啥也",
}


def phrases(text: str, nicks=None, lo: int = 2, hi: int = 10) -> list[str]:
    """切出候选短语。太短的没信息量，太长的塞不进预算。

    nicks 传了就先按昵称表剥 @，再切；没传也能切，只是漏网概率高一些。
    nicks 放在第二个位置：写 `phrases(t, nicks)` 是自解释的，
    塞在 lo/hi 后面很容易像测试里那样把昵称集当成最小长度传进去。
    """
    out = []
    for seg in PHRASE_SPLIT.split(strip_noise(text, nicks)):
        seg = seg.strip()
        if not (lo <= len(seg) <= hi):
            continue
        if seg.isdigit() or seg in STOP_PHRASES or seg in COMMON_WORDS:
            continue
        # 纯符号/纯英文字母的片段对判断「怎么说话」没帮助
        if not any("\u4e00" <= ch <= "\u9fff" for ch in seg):
            continue
        # 「我也」「就是啊」这类纯虚词拼出来的片段：看着像词，实际谁都会说
        if all(ch in FUNC_CHARS for ch in seg):
            continue
        out.append(seg)
    return out


def subphrases(seg: str, lo: int = 2, hi: int = 3) -> list[str]:
    """把片段切成 2~3 字的滑窗，用来抓「嵌在句子里」的口头禅。

    只按标点切是不够的：张总说「我这边搞不定」「还是搞不定就找你」，真正的口头禅
    「搞不定」横跨两种上下文，整段短语统计永远抓不到它。

    噪音靠阈值挡：真实口头禅会重复十几次，「边搞定」「还是搞」这类只出现一两次，
    在 member_term_min（默认 3）下面自然被过滤。所以不做更聪明的切分——中文没有
    分词器时，滑窗 + 高阈值是最省事又够准的做法。
    """
    if len(seg) > 12:
        return []          # 更长的片段本身已经不像口头禅了
    out = []
    for n in range(lo, min(hi, len(seg)) + 1):
        for i in range(len(seg) - n + 1):
            piece = seg[i:i + n]
            if piece in STOP_PHRASES or piece in COMMON_WORDS:
                continue
            # 「70」「0度」这种带数字的碎片不进词表，灌进去只会污染统计
            if not any("\u4e00" <= ch <= "\u9fff" for ch in piece):
                continue
            if all(ch in FUNC_CHARS for ch in piece):
                continue
            out.append(piece)
    return out


def _hour_bit(ts: float) -> int:
    return 1 << datetime.fromtimestamp(ts, TZ).hour


def _val(row, key, default=None):
    """读 Row 里可能不存在的列。

    老版本的 profiles.db 没有 recent_hours 这些列（迁移只在新库/升级时补），
    这里用 getattr 式的宽容读法，缺列就当默认值，不让一句 SQL 把整个画像搞挂。
    """
    try:
        v = row[key]
        return default if v is None else v
    except (IndexError, KeyError, TypeError):
        return default


def _span_text(first: float, last: float, now: float) -> str:
    """把「认识多久、还在不在」说成一句人话。

    「还在不在」这半句不能省：一个人半年前很活跃、之后再没露过面，如果只说
    「认识 1 年」，模型会把他当常客，回复时按熟人语气说话，落差很明显。
    """
    if not first:
        return ""
    days = (now - first) / 86400
    if days < 1:
        return "今天刚冒头"
    if days < 7:
        span = f"认识 {int(days)} 天"
    elif days < 60:
        span = f"认识 {int(days // 7)} 周"
    elif days < 730:
        span = f"认识 {int(days // 30)} 个月"
    else:
        span = f"认识 {int(days // 365)} 年"
    # 一个月没露面就点一句。40 天而不是 30 天：偶尔出个差、放个假很正常，
    # 把「最近一次说话在 31 天前」写进提示词只会让模型说话变得小心翼翼。
    if last and (now - last) / 86400 >= 40:
        gone = int((now - last) / 86400)
        # 两年以上按年说：「最近 48 个月没露面」是人话里不会出现的说法
        if gone >= 720:
            return f"{span}，但最近 {gone // 365} 年没露面"
        return f"{span}，但最近 {gone // 30} 个月没露面"
    return span


def _ym(ts: float) -> str:
    """时间戳 → 2022-02。固定按北京时间算，不依赖容器 TZ。"""
    return time.strftime("%Y-%m", time.gmtime(float(ts) + 8 * 3600))


def _active_hours(mask: int) -> str:
    """24 位掩码 → 「常在下午/晚上」这种说法。"""
    if not mask:
        return ""
    buckets = {"凌晨": (0, 6), "上午": (6, 12), "下午": (12, 18), "晚上": (18, 24)}
    best, best_n = "", -1
    for name, (lo, hi) in buckets.items():
        n = sum(1 for h in range(lo, hi) if mask & (1 << h))
        if n > best_n:
            best, best_n = name, n
    return f"常在{best}" if best_n > 0 else ""


def _hour_ranges(mask: int, limit: int = 3) -> str:
    """24 位掩码 → 「20-23 点、12-13 点」。

    _active_hours 只回答「上午还是晚上」，够提示词用；人看详细卡片时想知道
    具体钟点——「他 8 点在线还是 11 点在线」直接决定现在发消息会不会有人回。

    只列最长的三段：掩码里常混着零散的单点，全列出来是一串乱码。
    """
    if not mask:
        return ""
    hours = [h for h in range(24) if mask & (1 << h)]
    segs: list[tuple[int, int]] = []
    lo = hi = hours[0]
    for h in hours[1:]:
        if h == hi + 1:
            hi = h
            continue
        segs.append((lo, hi))
        lo = hi = h
    segs.append((lo, hi))
    segs.sort(key=lambda s: (-(s[1] - s[0]), s[0]))
    picked = sorted(segs[:int(limit)])
    return "、".join(f"{a} 点" if a == b else f"{a}-{b} 点" for a, b in picked)


def _ymd(ts: float) -> str:
    """时间戳 → 2022-02-19 21:03（北京时间）。"""
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(float(ts) + 8 * 3600))


def _md(ts: float) -> str:
    """时间戳 → 11-20，用在「最近 11-20」这种短标记上。"""
    return time.strftime("%m-%d", time.gmtime(float(ts) + 8 * 3600))


def _ago(ts: float, now: float) -> str:
    """「多久以前」说成人话。"""
    if not ts:
        return "没记录"
    d = (now - float(ts)) / 86400
    if d < 1 / 24:
        return "刚刚"
    if d < 1:
        return f"{max(1, int((now - float(ts)) / 3600))} 小时前"
    if d < 2:
        return "昨天"
    if d < 40:
        return f"{int(d)} 天前"
    if d < 720:
        return f"{int(d // 30)} 个月前"
    return f"{int(d // 365)} 年前"


def _dedupe_terms(rows, limit: int) -> list[str]:
    """按次数排序后压掉互为子串的碎片。

    滑窗会把「搞不定」和「不定」「搞不」同时记进去。如果短的是已选长词的子串、
    且次数没明显更多，说明它只是碎片，丢掉——否则会输出「搞不定/不定/搞不」，
    看着像程序坏了。反过来，如果短词次数远高于长词，说明长词才是偶然组合，替换掉。
    """
    picked: list[tuple[str, float]] = []
    for r in rows:
        t, n = r["term"], float(r["n"])
        # 短的已在表里、次数又接近 → 这个更长的只是它的变体（「搞不定」和
        # 「搞不定啊」同时出现，模型看着像复读）。反过来，长词次数远高于短词，
        # 说明长词才是真正常用的组合，下面那条把短词换掉。
        if any(t != p and t in p and n <= pn * 1.5 for p, pn in picked):
            continue
        if any(t != p and p in t and pn <= n * 1.5 for p, pn in picked):
            continue
        picked = [(p, pn) for p, pn in picked if not (p in t and pn <= n)]
        picked.append((t, n))
        if len(picked) >= int(limit):
            break
    return [t for t, _ in picked]


class Portrait:
    """一个群一份画像。所有方法都在 worker 线程里调用，单线程访问 SQLite。"""

    def __init__(self, path: str, cfg, self_qq: str = ""):
        self.path = path
        self.cfg = cfg
        # 机器人自己的 QQ。必须显式传进来：cfg 是配置对象，里面没有这个字段，
        # 原先靠 getattr(cfg, "self_qq") 兜底，实际永远拿到空串，于是
        # 「别人 @ 机器人」会被当成两个人的关系记下来。
        self.self_qq = str(self_qq or "")
        self._ready = False       # 库打开成功才算可用
        self._pending = 0
        self._batch = 20          # 攒 20 次改动提交一次，别每条消息都 fsync
        self.conn = None
        # 昵称缓存：每条消息都要用它剥 @，不能每条都查一次库。60 秒过期——
        # 新成员进群后最多一分钟内 @ 他剥不干净，这点延迟没有任何影响。
        self._nick_cache: dict[str, tuple[float, set[str]]] = {}
        # 称呼表缓存，同上：剥 @、认人、拼事实卡都要用
        self._alias_cache: dict[str, tuple[float, list]] = {}
        # 外部补进来的历史昵称（导入库里一个号换过几十个名字，全都在）。
        # 正常运行时为空：live 消息里的 @ 早就被 parse_rich 换成 at_list 了。
        self.nick_extra: set[str] = set()
        self._open_failed = False  # 开库失败过就别反复重试，每次报同样的错很吵
        # 构造时就明确关掉的话，连库都不建——不落一个空文件让人以为它在工作。
        # 但「关着启动、之后 #设置 画像 开」必须能生效，所以真正建库的逻辑
        # 放在 _open() 里，由 enabled 懒加载触发（见下面的 property）。
        if cfg is not None and not cfg.get("portrait.enabled", True):
            return
        self._open()

    def _open(self) -> None:
        """建库 + 建表 + 补列。重复调用安全（已经打开就直接返回）。"""
        if self._ready and self.conn is not None:
            return
        if self._open_failed:
            return
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            self.conn = sqlite3.connect(self.path, timeout=15)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)
            self._migrate()
            self.conn.commit()
            self._ready = True
        except Exception as e:
            # 画像挂了不能让机器人起不来：它只是让回复更像人，不是主流程
            print(f"[portrait] 打不开 {self.path}（{e}），本次运行不记画像")
            self.conn = None
            self._open_failed = True

    def _migrate(self) -> None:
        """把老库补到当前表结构。重复执行安全，加过的列会被跳过。"""
        for table, col, decl in MIGRATIONS:
            try:
                cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            except Exception:
                continue
            if not cols or col in cols:
                continue
            try:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                print(f"[portrait] 升级表结构：{table}.{col}")
            except Exception as e:
                print(f"[portrait] 补列 {table}.{col} 失败（不影响使用）: {e}")

    @property
    def enabled(self) -> bool:
        """动态读开关，并且支持「关着启动、之后打开」。

        不能在构造时把配置快照下来：那样 `#设置 画像 关` 要重启才生效，
        而这个项目的所有设置都是「改完立刻生效」，多一个例外就多一个坑。

        反方向（启动时关、运行中开）原来也是坏的：构造时直接 return 不建库，
        `_ready` 永远是 False，`#设置 画像 开` 提示成功但什么都不做。
        所以这里在「配置说开、但还没建库」时补一次懒加载——代价只是第一次
        开关后多一次建库，而建的是带 IF NOT EXISTS 的幂等 DDL。
        """
        if self.cfg is not None and not self.cfg.get("portrait.enabled", True):
            return False
        if not self._ready or self.conn is None:
            self._open()
        return bool(self._ready and self.conn is not None)

    # ── 采集 ─────────────────────────────────────────────
    def observe(self, gid: str, qq: str, nick: str, text: str, ts: float,
                at_list: list[str] | None = None, to_qq: str = "",
                terms: bool = True, nicks=None, n_msg: int = 1) -> None:
        """每条群消息调一次。纯 SQL，不调模型，正常耗时在 1 毫秒以内。

        at_list  这条消息 @ 了谁（关系的最强信号）
        to_qq    这条消息在回复谁（引用回复，次强信号）
        terms    要不要同时更新词表。历史回填时传 False：四十万条消息生成的
                 滑窗碎片能把 member_terms 灌到上千万行，而其中 99% 只会出现
                 一次——那是纯噪音，事后还得清理。
        nicks    该群所有出现过的昵称，用来精确剥 @。回填时由调用方一次算好
                 传进来（导入库里有全部历史昵称）；不传就按本库的当前昵称兜底。
        n_msg    这段 text 里装了几条消息。实时路径永远 1；回填必须传真实条数，
                 因为一条记忆是一个 chunk（同一个人连着说的几句用 " / " 拼的）。
                 不传就会把「连说 5 句」记成「说了 1 句」——#人物 里的「说话 N 条」
                 因此长期偏低两成以上，实测 341 块 = 424 条。
        """
        if not self.enabled or not self.conn or not qq:
            return
        try:
            self._observe(gid, qq, nick, text, ts, at_list or [], to_qq, terms,
                          nicks, max(1, int(n_msg)))
            self._pending += 1
            if self._pending >= self._batch:
                self.conn.commit()
                self._pending = 0
        except Exception as e:
            # 画像是附加价值，出错只打一行，绝不打断回复
            print(f"  [portrait] 记录失败（不影响回复）: {type(e).__name__}: {e}")

    def _observe(self, gid, qq, nick, text, ts, at_list, to_qq, terms=True, nicks=None,
                 n_msg=1):
        gid, qq = str(gid), str(qq)
        text = (text or "").strip()
        # 学词和字数都只认「人说的话」：@昵称、引用块、CQ 码剥掉以后再统计。
        # 不剥的话，被 @ 的昵称频次天然比任何口癖都高，字数也会被引用块撑虚。
        if nicks is None:
            nicks = self._nicks(gid)
        clean = strip_noise(text, nicks)
        c = self.conn
        bit = _hour_bit(ts)
        # 近 30 天窗口：超过一个窗口没说话，就把「近期活跃时段」清零重算。
        # 这样换班、换时区、长期潜水的成员不会一直挂着两年前的作息。
        win = float(self.cfg.get("portrait.recent_window_days", 30) or 30) * 86400
        old = c.execute(
            "SELECT recent_at FROM members_profile WHERE gid=? AND qq=?", (gid, qq)).fetchone()
        reset = old is not None and ts - float(old["recent_at"] or 0) > win
        # 单条 UPSERT：第一次出现就插，之后累加。用 ON CONFLICT 而不是先查再写，
        # 少一次往返，也不会在两个分支里写两份字段。
        c.execute(
            "INSERT INTO members_profile(gid,qq,nick,msg_n,char_n,first_at,last_at,"
            " hours,recent_hours,recent_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(gid,qq) DO UPDATE SET"
            "  nick=CASE WHEN excluded.nick<>'' THEN excluded.nick ELSE members_profile.nick END,"
            "  msg_n=msg_n+?, char_n=char_n+?,"
            "  first_at=CASE WHEN first_at=0 THEN excluded.first_at ELSE first_at END,"
            "  last_at=MAX(last_at, excluded.last_at),"
            "  hours=hours|?,"
            "  recent_hours=CASE WHEN ?=1 THEN excluded.recent_hours"
            "                   ELSE recent_hours|excluded.recent_hours END,"
            "  recent_at=CASE WHEN ?=1 THEN excluded.recent_at"
            "                ELSE MAX(recent_at, excluded.recent_at) END",
            (gid, qq, nick or "", n_msg, len(clean), ts, ts, bit, bit, ts,
             n_msg, len(clean), bit, 1 if reset else 0, 1 if reset else 0))

        if terms:
            # 这个人的口头禅：整段短语 + 2~3 字滑窗，前者抓「含水率超标」，后者抓
            # 「搞不定」这种嵌在句子里的短词。两者都进同一张表，展示时再去重。
            # 传 clean 而不是原文：@ 昵称在上一行已经按昵称表剥掉了。
            ps = phrases(clean)
            cands = set(ps)
            for p in ps:
                cands.update(subphrases(p))

            for p in cands:
                c.execute(
                    "INSERT INTO member_terms(gid,qq,term,n,last_at) VALUES(?,?,?,1,?)"
                    " ON CONFLICT(gid,qq,term) DO UPDATE SET n=n+1, last_at=MAX(last_at,excluded.last_at)",
                    (gid, qq, p, ts))

            # 群表达：全群共用一份，用来知道「这个群说话是什么调调」
            for p in cands:
                c.execute(
                    "INSERT INTO group_terms(gid,term,n,first_at,last_at) VALUES(?,?,1,?,?)"
                    " ON CONFLICT(gid,term) DO UPDATE SET n=n+1, last_at=MAX(last_at,excluded.last_at)",
                    (gid, p, ts, ts))

        # 关系：@ 是显式的，引用回复也是显式的，两者都记。机器人的号不记（那是
        # 另一个维度，走 at_bot_n，混进来会把「谁跟谁熟」算歪）。
        self_id = str(getattr(self, "self_qq", "") or "") or str(getattr(self.cfg, "self_qq", "") or "")
        for target in at_list:
            target = str(target)
            if target and target != qq and target != self_id:
                self._bump_relation(gid, qq, target, ts, out=True)
                self._bump_relation(gid, target, qq, ts, out=False)   # 互动的对称性
        if to_qq and to_qq != qq and to_qq != self_id:
            self._bump_relation(gid, qq, to_qq, ts, out=True)

    def _bump_relation(self, gid, a, b, ts, out: bool = True):
        """a 和 b 之间加一次互动。out=True 表示这次是 a 主动找 b。

        n 仍然维护成合计，是为了兼容老库和老查询；方向信息在 n_out/n_in 里。
        """
        self.conn.execute(
            "INSERT INTO relations(gid,a,b,n,n_out,n_in,last_at) VALUES(?,?,?,1,?,?,?)"
            " ON CONFLICT(gid,a,b) DO UPDATE SET n=n+1,"
            "  n_out=n_out+?, n_in=n_in+?, last_at=MAX(last_at,excluded.last_at)",
            (gid, a, b, 1 if out else 0, 0 if out else 1, ts,
             1 if out else 0, 0 if out else 1))

    def note_feed(self, gid: str, qq: str) -> None:
        if not self.enabled or not self.conn or not qq:
            return
        try:
            self.conn.execute(
                "UPDATE members_profile SET feed_n=feed_n+1 WHERE gid=? AND qq=?", (str(gid), str(qq)))
            self.conn.commit()
        except Exception as e:
            print(f"  [portrait] 记投喂失败: {e}")

    def note_at_bot(self, gid: str, qq: str) -> None:
        if not self.enabled or not self.conn or not qq:
            return
        try:
            self.conn.execute(
                "UPDATE members_profile SET at_bot_n=at_bot_n+1 WHERE gid=? AND qq=?", (str(gid), str(qq)))
            # 这三个 note_* 都是低频事件（投喂/被喊/被回），而且它们是判断
            # 「这人跟机器人什么关系」的唯一证据。原来只有 note_feed 提交，
            # 另两个挂在 observe 的批量提交上——进程被杀就白记了。
            self.conn.commit()
        except Exception as e:
            print(f"  [portrait] 记喊人失败: {e}")

    def note_got(self, gid: str, qq: str) -> None:
        """机器人回过他一次。用来判断「他是不是常跟我说话的人」。"""
        if not self.enabled or not self.conn or not qq:
            return
        try:
            self.conn.execute(
                "UPDATE members_profile SET got_n=got_n+1 WHERE gid=? AND qq=?", (str(gid), str(qq)))
            self.conn.commit()
        except Exception as e:
            print(f"  [portrait] 记回复失败: {e}")

    def flush(self) -> None:
        if self.conn:
            try:
                self.conn.commit()
            except Exception:
                pass

    # ── 回填水位 ─────────────────────────────────────────
    def backfill_mark(self, gid: str) -> int:
        """这个群的历史已经处理到哪条 memories.id。没跑过回填返回 0。"""
        if not self.conn:
            return 0
        try:
            r = self.conn.execute(
                "SELECT last_id FROM backfill_state WHERE gid=?", (str(gid),)).fetchone()
            return int(r["last_id"] or 0) if r else 0
        except Exception:
            return 0

    def backfill_advance(self, gid: str, last_id: int, commit: bool = True) -> None:
        """把水位推到 last_id。只增不减——回填是顺序处理的，倒退会让旧消息重算。"""
        if not self.conn:
            return
        try:
            self.conn.execute(
                "INSERT INTO backfill_state(gid,last_id,done_at) VALUES(?,?,?)"
                " ON CONFLICT(gid) DO UPDATE SET"
                "  last_id=MAX(last_id, excluded.last_id), done_at=excluded.done_at",
                (str(gid), int(last_id), time.time()))
            if commit:
                self.conn.commit()
        except Exception as e:
            print(f"  [portrait] 记回填水位失败: {type(e).__name__}: {e}")

    def backfill_reset(self, gid: str = "") -> str:
        """清水位，让下一次回填从头上重算。

        重算等于把计数再加一遍，所以只在画像库被清空过、或者历史导入顺序乱了
        的时候才该用。调用方必须明确知道这一点。
        """
        if not self.conn:
            return "库打不开"
        try:
            if gid:
                cur = self.conn.execute("DELETE FROM backfill_state WHERE gid=?", (str(gid),))
            else:
                cur = self.conn.execute("DELETE FROM backfill_state")
            self.conn.commit()
            return f"水位已清（{max(0, cur.rowcount)} 个群）"
        except Exception as e:
            return f"清水位失败：{type(e).__name__}: {e}"

    # ── 取用（拼注入块）───────────────────────────────────
    def member_card(self, gid: str, qq: str, now: float | None = None) -> str:
        """这个人的一句话介绍。没有记录时返回空串，绝不编。"""
        if not self.enabled or not self.conn or not qq:
            return ""
        now = time.time() if now is None else now
        try:
            r = self.conn.execute(
                "SELECT * FROM members_profile WHERE gid=? AND qq=?", (str(gid), str(qq))).fetchone()
            if not r:
                return ""
            rel = self._rel_text(r)
            bits = []
            # 只说过一两句的人，硬写「今天刚冒头、常在上午」等于什么都没说，
            # 白占预算还容易让模型编出「这是老朋友」。这类人只在有关系时才提。
            if int(r["msg_n"] or 0) >= 3:
                bits.append(f"说过 {r['msg_n']} 次话")
                span = _span_text(r["first_at"], r["last_at"], now)
                if span:
                    bits.append(span)
                # 近期作息优先于历史作息：问的是「他现在什么时候在线」，
                # 不是「他这四年都是什么时候在线」。
                mask = int(_val(r, "recent_hours") or 0) or int(r["hours"] or 0)
                act = _active_hours(mask)
                if act:
                    bits.append(act)
                terms = self._top_terms(
                    gid, qq, limit=2,
                    min_n=int(self.cfg.get("portrait.member_term_min", 3)))
                if terms:
                    bits.append("口头禅「" + "」「".join(terms) + "」")
            out = "，".join(bits)
            # 关系接在同一个句子里而不是另起一段：省一个「他跟谁」的标签，
            # 也读得顺——「喂过你 5 碗饭，常主动找老王」比两行更像人说的话。
            rel = self._rel_text(r)
            who = self.relations_text(gid, qq, now=now)
            tail = "，".join(x for x in (rel, who) if x)
            if tail:
                out = (out + "。" if out else "") + tail
            return out
        except Exception as e:
            print(f"  [portrait] 取画像失败: {e}")
            return ""

    def member_facts(self, gid: str, qq: str, now: float | None = None,
                     terms: int = 3) -> list[str]:
        """关于某个人的「确知事实」，一条一句，没有的项直接不写。

        和 member_card 的分工：card 是一句概括，塞进【你对眼前这些人的印象】，
        用来调节语气；这个是分条陈述，接在【你确知的事】下面，配合「不许编」
        的指令。问「我是谁」「咱俩什么关系」时走这条——因为那类问句做字面检索
        命中的永远是「谁是谁」这种句子，模型只能现编。

        每条都必须是库里真的有的数。宁可少写一条，也不写「大概挺活跃」——
        模型看到模糊表述会顺着展开，那正是「临时编的」的来源。
        """
        if not self.enabled or not self.conn or not qq:
            return []
        now = time.time() if now is None else now
        try:
            r = self.conn.execute(
                "SELECT * FROM members_profile WHERE gid=? AND qq=?",
                (str(gid), str(qq))).fetchone()
            if not r:
                return []
            nick = (r["nick"] or "").strip()
            msg_n = int(r["msg_n"] or 0)
            first_at = float(r["first_at"] or 0)
            last_at = float(r["last_at"] or 0)
            out: list[str] = []

            who = f"他叫{nick}（{qq}）" if nick else f"他的 QQ 是 {qq}"
            al = self.aliases_of(gid, qq)
            if al:
                who += "，群里有人叫他「" + "」「".join(al) + "」"
            out.append(who + "。")

            if msg_n >= 3:
                span = _span_text(first_at, last_at, now)
                if span:
                    out.append(f"{span}" + (f"（第一句是 {_ymd(first_at)}）" if first_at else "") + "。")
                if last_at:
                    out.append(f"他最近一次说话是 {_ago(last_at, now)}。")
            else:
                out.append(f"他在这个群一共只说过 {msg_n} 句，你对他基本没印象。")

            feed_n = int(r["feed_n"] or 0)
            atb = int(r["at_bot_n"] or 0)
            got = int(r["got_n"] or 0)
            bits = []
            if feed_n:
                bits.append(f"喂过你 {feed_n} 碗饭")
            if atb:
                bits.append(f"叫过你 {atb} 次")
            if got:
                bits.append(f"你回过他 {got} 次")
            if bits:
                out.append("，".join(bits) + "。")

            ts = self._term_details(gid, qq, limit=int(terms))
            if ts:
                out.append("他常挂嘴边的词：「" + "」「".join(t for t, _n, _l in ts) + "」。")

            rel = self._top_relations(gid, qq, now=now, limit=1)
            if rel:
                b, o, i, _last = rel[0]
                nm = self._nick(gid, b) or b
                way = "主要他主动找人家" if o > i * 2 else (
                    "主要人家找他" if i > o * 2 else "有来有回")
                out.append(f"群里跟他走得最近的是{nm}（约 {int(round(o + i))} 次，{way}）。")
            return out
        except Exception as e:
            print(f"  [portrait] 取事实卡失败: {type(e).__name__}: {e}")
            return []

    def group_facts(self, gid: str, top: int = 3) -> list[str]:
        """这个群本身的确知事实：# 人、跨了多久、谁最活跃。"""
        if not self.enabled or not self.conn:
            return []
        try:
            r = self.conn.execute(
                "SELECT COUNT(*) c, COALESCE(SUM(msg_n),0) m,"
                " MIN(first_at) a, MAX(last_at) b FROM members_profile WHERE gid=?",
                (str(gid),)).fetchone()
            people, msgs = int(r["c"] or 0), int(r["m"] or 0)
            if people <= 0:
                return []
            out = []
            span = ""
            if r["a"] and r["b"]:
                span = f"，从 {_ymd(r['a'])} 到今天"
            out.append(f"这个群你认识 {people} 个人，{msgs:,} 句话{span}。")
            tops = self.top_members(gid, int(top))
            if tops:
                out.append("说得最多的是" + "、".join(
                    f"{x['nick'] or x['qq']}（{x['msg_n']} 句）" for x in tops) + "。")
            return out
        except Exception:
            return []

    def member_detail(self, gid: str, qq: str, now: float | None = None,
                      terms: int = 6, rels: int = 5) -> str:
        """某个人的详细卡片（#人物 QQ 用）。全部本地统计，不调模型。

        和 member_card 的分工：那个要塞进提示词，只有一句话、100 token 内的预算；
        这个是给人看的，可以铺开——但每一行都必须是库里真有的数，没有的项直接
        不写，绝不补一句「大概是个挺活跃的人」这种模型味的废话。

        顺序是按「查一个人时想先知道什么」排的：说了多少话 → 什么时候在 →
        他爱说什么 → 跟我和群里谁近。
        """
        if not self.enabled or not self.conn or not qq:
            return ""
        now = time.time() if now is None else now
        try:
            r = self.conn.execute(
                "SELECT * FROM members_profile WHERE gid=? AND qq=?",
                (str(gid), str(qq))).fetchone()
            if not r:
                return ""
            msg_n = int(r["msg_n"] or 0)
            char_n = int(r["char_n"] or 0)
            first_at = float(r["first_at"] or 0)
            last_at = float(r["last_at"] or 0)
            lines: list[str] = []

            bits = [f"说话：{msg_n} 条"]
            if char_n:
                avg = f"（平均 {char_n // msg_n} 字/条）" if msg_n else ""
                bits.append(f"合计 {char_n:,} 字{avg}")
            lines.append("｜".join(bits))
            al = self.alias_rows(gid, qq)
            if al:
                lines.append("群里叫他：" + "、".join(
                    x["alias"] + ("（挖出来的，可能不准）" if x["source"] == "cooccur" else "")
                    for x in al[:6]))
            if first_at:
                lines.append(f"第一次：{_ymd(first_at)}")
                lines.append(f"最后一次：{_ymd(last_at)}（{_ago(last_at, now)}）")
                span = _span_text(first_at, last_at, now)
                if span:
                    lines.append(f"跨度：{span}")

            hist = _hour_ranges(int(r["hours"] or 0))
            if hist:
                lines.append(f"作息（全部）：{hist}")
            # 近 30 天单独一行：「以前晚上在线、现在改成凌晨」这种人换班、
            # 换时区的情况很常见，只看历史掩码会一直给旧答案。
            if int(_val(r, "recent_hours") or 0):
                lines.append(f"作息（近 30 天）：{_hour_ranges(int(r['recent_hours']))}")

            ts = self._term_details(gid, qq, limit=int(terms))
            if ts:
                lines.append("口头禅：")
                for term, n, last in ts:
                    lines.append(f"  · {term} ×{n}，最近 {_md(last)}")

            feed_n = int(r["feed_n"] or 0)
            atb = int(r["at_bot_n"] or 0)
            got = int(r["got_n"] or 0)
            bits = []
            if feed_n:
                bits.append(f"喂过你 {feed_n} 碗饭")
            if atb:
                bits.append(f"喊过你 {atb} 次")
            if got:
                bits.append(f"你回过他 {got} 次")
            if bits:
                lines.append("跟你的往来：" + "，".join(bits))

            rel = self._top_relations(gid, qq, now=now, limit=int(rels))
            if rel:
                lines.append("群里最常来往：")
                for b, out, inn, last in rel:
                    nm = self._nick(gid, b) or b
                    # 方向和 member_card 里同一套逻辑：一头热和互相搭话是两种人
                    if out > inn * 2:
                        way = "主要他主动"
                    elif inn > out * 2:
                        way = "主要对方主动"
                    else:
                        way = "有来有回"
                    lines.append(f"  · {nm}：约 {int(round(out + inn))} 次（{way}），最近 {_md(last)}")

            return "\n".join(lines)
        except Exception as e:
            print(f"  [portrait] 取详细画像失败: {type(e).__name__}: {e}")
            return ""

    def _term_details(self, gid: str, qq: str, limit: int = 6) -> list[tuple[str, int, float]]:
        """口头禅的明细版：返回 (词, 原始次数, 最后一次)。

        排序仍按半衰期加权（理由见 _weight），但显示给原始次数——「搞不定 ×42」
        是事实，「加权 12.7」只有我自己看得懂。
        """
        min_n = int(self.cfg.get("portrait.member_term_min", 3))
        now = time.time()
        rows = self.conn.execute(
            "SELECT term, n, last_at FROM member_terms WHERE gid=? AND qq=? AND n>=?"
            " AND length(term)<=6 ORDER BY n DESC, length(term) DESC LIMIT 48",
            (str(gid), str(qq), min_n)).fetchall()
        nicks = self._nicks(gid)
        scored = sorted(
            ((r["term"], self._weight(r["n"], r["last_at"], now)) for r in rows
             if r["term"] and r["term"][0] not in STOP_HEADS
             and not nick_hit(r["term"], nicks)
             and r["term"] not in COMMON_WORDS and r["term"] not in STOP_PHRASES
             and self._weight(r["n"], r["last_at"], now) >= 1.0),
            key=lambda x: x[1], reverse=True)
        raw = {r["term"]: (int(r["n"]), float(r["last_at"])) for r in rows}
        picked = _dedupe_terms([{"term": t, "n": w} for t, w in scored], int(limit))
        return [(t, raw[t][0], raw[t][1]) for t in picked if t in raw]

    def _top_relations(self, gid: str, qq: str, now: float | None = None,
                       limit: int = 5) -> list[tuple[str, float, float, float]]:
        """他跟谁来往最多：返回 (对方 QQ, 他主动的加权次数, 对方主动的, 最后时间)。

        门槛和 relations_text 一致（加权 3 次），免得命令里显示的名单
        和提示词里说的「常找谁」对不上——两处口径不同最难解释。
        """
        now = time.time() if now is None else now
        try:
            rows = self.conn.execute(
                "SELECT b, n_out, n_in, last_at FROM relations WHERE gid=? AND a=?"
                " ORDER BY n DESC LIMIT 40", (str(gid), str(qq))).fetchall()
        except Exception:
            return []
        scored = []
        for r in rows:
            out = self._weight(r["n_out"], r["last_at"], now)
            inn = self._weight(r["n_in"], r["last_at"], now)
            if out + inn * 0.5 >= 3:
                scored.append((r["b"], out, inn, float(r["last_at"] or 0)))
        scored.sort(key=lambda x: -(x[1] + x[2]))
        return scored[:int(limit)]

    def _half_life(self) -> float:
        """词表与关系的半衰期（天）。0 或负数 = 不衰减，退回纯次数排序。"""
        try:
            return float(self.cfg.get("portrait.half_life_days", 45) or 0)
        except Exception:
            return 45.0

    def _weight(self, n: float, last_at: float, now: float) -> float:
        """把「出现过 n 次、最后一次在 last_at」折算成当前权重。

        为什么要衰减：口头禅是会长出来的东西。三年前挂嘴边的「绝了」和这个月
        天天说的「搞不定」在累加计数里一样重，模型就会照着三年前的调子说话。
        改成半衰期加权后，不做任何定时任务、不写库，读的时候顺手算一遍。
        """
        hl = self._half_life()
        if hl <= 0 or not last_at:
            return float(n)
        age_days = max(0.0, (now - float(last_at)) / 86400)
        return float(n) * (0.5 ** (age_days / hl))

    def _top_terms(self, gid: str, qq: str, limit: int = 3, min_n: int = 3) -> list[str]:
        """取口头禅，压掉「搞不定/不定/搞不」这类互为子串的碎片。

        长度卡在 6 字以内：口头禅是词不是句子。整句高频通常说明他在反复说同一件事
        （测试里 20 条一样的话会把「今天那个料又断丝了」顶上来），那是话题不是口癖，
        塞进「口头禅」里很别扭。

        SQL 只负责粗筛（多取一倍候选），加权排序放在 Python 里做：SQLite 的
        pow() 不是所有编译版本都有，缺了会直接抛「no such function」。
        """
        now = time.time()
        rows = self.conn.execute(
            "SELECT term, n, last_at FROM member_terms WHERE gid=? AND qq=? AND n>=?"
            " AND length(term)<=6"
            " ORDER BY n DESC, length(term) DESC LIMIT 48",
            (str(gid), str(qq), int(min_n))).fetchall()
        scored = sorted(
            ((r["term"], self._weight(r["n"], r["last_at"], now)) for r in rows
             if r["term"] and r["term"][0] not in STOP_HEADS),
            key=lambda x: x[1], reverse=True)
        # 绝对门槛：衰减到「等效不足一次」就不算现在还在说的口癖。
        # 只靠排序不够——一个人最近不说话时，三年前的口癖会独占前几名。
        nicks = self._nicks(gid)
        scored = [(t, w) for t, w in scored
                  if w >= 1.0 and not nick_hit(t, nicks)
                  and t not in COMMON_WORDS and t not in STOP_PHRASES]
        return _dedupe_terms([{"term": t, "n": w} for t, w in scored], int(limit))

    def _rel_text(self, row) -> str:
        """把「喂过几次、喊过几次」说成一句关系判断。"""
        feed = int(row["feed_n"] or 0)
        got = int(row["got_n"] or 0)
        atb = int(row["at_bot_n"] or 0)
        bits = []
        if feed >= 5:
            bits.append(f"喂过你 {feed} 碗饭，是老朋友了")
        elif feed > 0:
            bits.append(f"喂过你 {feed} 碗饭")
        if got >= 20:
            bits.append("跟你说话最多的人之一")
        elif got >= 5:
            bits.append("跟你挺熟")
        if atb >= 10:
            bits.append(f"喊过你 {atb} 次")
        return "，".join(bits)

    def relationship(self, gid: str, a: str, b: str) -> tuple[str, int]:
        """a 跟 b 的互动次数与说法。用于「你俩熟不熟」和 #人物 命令。

        次数按半衰期折算过：三年里 @ 过 40 次、但最后一次在去年，不该算「很熟」。
        返回的 n 是折算后的有效次数（整数），档位阈值保持原样。
        """
        if not self.enabled or not self.conn:
            return "", 0
        try:
            r = self.conn.execute(
                "SELECT n, last_at FROM relations WHERE gid=? AND a=? AND b=?",
                (str(gid), str(a), str(b))).fetchone()
            n = int(self._weight(r["n"], r["last_at"], time.time())) if r else 0
            if n >= 30:
                return "很熟", n
            if n >= 8:
                return "认识", n
            if n >= 1:
                return "打过照面", n
            return "", 0
        except Exception:
            return "", 0

    def relations_text(self, gid: str, qq: str, limit: int = 2,
                       now: float | None = None) -> str:
        """他跟群里谁走得近，一句话。没料时返回空串。

        方向和强度都要看：两个人都主动找对方，是「常来回搭话」；只有他主动、
        对方从不回，那是「他老找人搭话」——后者对判断这个人挺有用，别混成一个说法。
        """
        if not self.enabled or not self.conn or not qq:
            return ""
        now = time.time() if now is None else now
        try:
            rows = self.conn.execute(
                "SELECT b, n_out, n_in, last_at FROM relations WHERE gid=? AND a=?"
                " ORDER BY n DESC LIMIT 40", (str(gid), str(qq))).fetchall()
            if not rows:
                return ""
            scored = []
            for r in rows:
                out = self._weight(r["n_out"], r["last_at"], now)
                inn = self._weight(r["n_in"], r["last_at"], now)
                # 主动发起的信号比被动接收强：主动 @ 一个人，基本说明在意他
                w = out + inn * 0.5
                # 门槛 3：算上半个来回，大约等于「至少三次主动互动」。
                # 太低会把「问过一次路」写成「常跟老王搭话」，太高则小群
                # 永远出不来——小群的互动本来就少。
                if w >= 3:
                    scored.append((r["b"], w, out, inn))
            if not scored:
                return ""
            scored.sort(key=lambda x: x[1], reverse=True)
            picked = scored[:max(1, int(limit))]
            names = [self._nick(gid, b) for b, _, _, _ in picked]
            names = [n for n in names if n]
            if not names:
                return ""
            two_way = sum(1 for _, _, out, inn in picked if inn >= out * 0.5)
            verb = "常来回搭话" if two_way == len(picked) else (
                   "常主动找" if two_way == 0 else "常跟")
            return f"{verb}{'、'.join(names)}"
        except Exception:
            return ""

    def clean_text(self, gid: str, text: str) -> str:
        """按这个群的昵称表和称呼表剥干净一句原话（给「他最近说过什么」用）。"""
        if not self.enabled or not self.conn:
            return (text or "").strip()
        return strip_noise(text, self._nicks(gid)).strip()

    def nick_of(self, gid: str, qq: str) -> str:
        return self._nick(gid, qq)

    def _nick(self, gid: str, qq: str) -> str:
        try:
            r = self.conn.execute(
                "SELECT nick FROM members_profile WHERE gid=? AND qq=?",
                (str(gid), str(qq))).fetchone()
            return (r["nick"] or "") if r else ""
        except Exception:
            return ""

    def term_diag(self, gid: str) -> dict:
        """#说法 为空时，回答「为什么空」。

        这个命令原来只会说「还没攒出这个群的说法（一个词至少出现 5 次才算）」，
        可原因有三种完全不同的情况，处理方式也不一样：门牌挂错（一个词都没有）、
        消息太少（没一个够门槛）、被当通用词全过滤了。三种都打同一句话，
        等于把人往错的方向赶。
        """
        g = str(gid)
        try:
            need = int(self.cfg.get("portrait.term_min", 5))
            all_n = int(self.conn.execute(
                "SELECT COUNT(*) c FROM group_terms WHERE gid=?", (g,)).fetchone()["c"])
            ge_n = int(self.conn.execute(
                "SELECT COUNT(*) c FROM group_terms WHERE gid=? AND n>=? AND length(term)<=8",
                (g, need)).fetchone()["c"])
            passed = len(self.group_style(g, limit=999))
            return {"all": all_n, "ge": ge_n, "passed": passed, "need": need}
        except Exception:
            return {"all": 0, "ge": 0, "passed": 0, "need": 5}

    def group_style(self, gid: str, limit: int = 4) -> list[str]:
        """这个群反复出现的说法。数量够了才算「这个群的调调」。

        长度卡 8 字：再长的基本是某句完整发言，占预算又不像「说法」。

        要剔掉成员昵称：群里天天有人被 @、被喊名字，昵称的频次天然比任何
        口癖都高。不剔的话，「群里常这么说：小王 / 老李 / 阿晴」——这不是
        说话方式，是把花名册抄了一遍。
        """
        if not self.enabled or not self.conn:
            return []
        try:
            min_n = int(self.cfg.get("portrait.term_min", 5))
            rows = self.conn.execute(
                "SELECT term, n, last_at FROM group_terms WHERE gid=? AND n>=?"
                " AND length(term)<=8 ORDER BY n DESC LIMIT 60",
                (str(gid), min_n)).fetchall()
            now = time.time()
            # 「多少个人说过」是区分「群梗」和「普通话」的关键：
            # 「真的」「好看」全群都在用，是语言本身；「绝了」「离谱」只有
            # 一部分人反复说，那才是这个群的调调。光看总次数分不出这两类——
            # 通用词的总次数一定更高。
            total = max(1, self.conn.execute(
                "SELECT COUNT(*) c FROM members_profile WHERE gid=?", (str(gid),)).fetchone()["c"])
            spread = {r["term"]: int(r["c"]) for r in self.conn.execute(
                "SELECT term, COUNT(*) c FROM member_terms WHERE gid=? AND term IN ("
                " SELECT term FROM group_terms WHERE gid=? AND n>=? AND length(term)<=8"
                " ORDER BY n DESC LIMIT 60) GROUP BY term",
                (str(gid), str(gid), min_n))}
            ratio = float(self.cfg.get("portrait.common_ratio", 0.45) or 0.45)
            scored = []
            for r in rows:
                t = r["term"]
                if not t or t[0] in STOP_HEADS:
                    continue
                # 老库里已经灌进去的通用词也要挡住——清洗规则改了，
                # 存量数据不会自己变干净
                if t in COMMON_WORDS or t in STOP_PHRASES:
                    continue
                # 超过这个比例的成员都说过 → 当成普通话，不进「群说法」
                if spread.get(t, 0) / total > ratio:
                    continue
                scored.append((t, self._weight(r["n"], r["last_at"], now)))
            scored.sort(key=lambda x: x[1], reverse=True)
            nicks = self._nicks(gid)
            picked = _dedupe_terms(
                # 用 nick_hit 而不是 `t not in nicks`：昵称被滑窗切成碎片以后
                # （「厦门-阿随」→「厦门」「阿随」）永远不可能与昵称全等，
                # 精确匹配挡不住历史脏词，这条兜底是给存量数据留的。
                [{"term": t, "n": w} for t, w in scored if not nick_hit(t, nicks)],
                int(limit) * 2)
            return picked[:int(limit)]
        except Exception:
            return []

    def _nicks(self, gid: str, fresh: bool = False) -> frozenset:
        """这个群出现过的昵称。剥 @ 和过滤群说法都靠它。

        缓存 60 秒：live 每条消息都要调一次，哪怕一次只查 2 毫秒，一分钟几十条
        也是白烧；而昵称本身变化极慢，晚一分钟认出新名字毫无影响。

        返回 frozenset 而不是 set：strip_noise 拿它当缓存键算「最长昵称几个字」，
        换成 set 的话每条消息都要重建一遍键，实测每条多花 500 微秒。
        """
        now = time.time()
        g = str(gid)
        hit = self._nick_cache.get(g)
        if hit and not fresh and now < hit[0]:
            return hit[1]
        s = set(self.nick_extra)
        try:
            for r in self.conn.execute(
                    "SELECT nick FROM members_profile WHERE gid=? AND nick<>''", (g,)):
                if r["nick"]:
                    s.add(r["nick"])
            # 群里 @ 的是称呼而不是昵称是常态（@老张，而他 QQ 昵称叫「张三」）。
            # 不把称呼并进这张表，剥 @ 的时候就只能靠兜底正则，遇到
            # 「@老张你看这个」会把正文前半句一起吃掉。
            for alias, _qq, _c in self.alias_map(g):
                s.add(alias)
        except Exception:
            pass
        fs = frozenset(s)
        self._nick_cache[g] = (now + 60, fs)
        return fs

    def add_nicks(self, names) -> None:
        """补一批外部昵称（回填时注入导入库的历史昵称）。"""
        add = {str(n) for n in names or () if n}
        if add:
            self.nick_extra |= add
            self._nick_cache.clear()

    def inject(self, gid: str, qq: str,
               now: float | None = None, budget: int | None = None) -> str:
        """拼成提示词里的一段。没有内容就返回空串，让调用方保持原样。

        预算按字符粗控（中文 1 字≈1 token），超了宁可少说一条，也不截半个词。
        """
        if not self.enabled or not self.cfg.get("portrait.inject", True):
            return ""
        now = time.time() if now is None else now
        budget = int(self.cfg.get("portrait.budget", 160) if budget is None else budget)
        parts, used = [], 0

        card = self.member_card(gid, qq, now)
        if card:
            line = f"这个人：{card}"
            if len(line) <= budget:
                parts.append(line)
                used += len(line)
            elif card:
                # 预算不够时截到句号前，宁可只说身份，不输出半句话
                head = f"这个人：{card.split('。')[0]}"
                if len(head) < budget:
                    parts.append(head)
                    used += len(head)

        # 顺序是「越具体越靠前」：是谁 → 群里怎么说话 → 我怎么看自己。
        # 预算不够时砍后面的，因为越靠前的越影响这次回复。
        style = self.group_style(gid)
        if style:
            line = "群里常这么说：" + " / ".join(style)
            if used + len(line) <= budget:
                parts.append(line)
                used += len(line)

        selftxt = self.self_card(gid)
        if selftxt and used + len(selftxt) + 8 <= budget:
            parts.append(selftxt)

        return "\n".join(parts)

    # ── 自我认知（唯一花 token 的部分，默认关闭）──────────────
    def self_card(self, gid: str) -> str:
        if not self.enabled or not self.conn:
            return ""
        try:
            rows = self.conn.execute(
                "SELECT text FROM self_notes WHERE gid=? ORDER BY made_at DESC LIMIT ?",
                (str(gid), int(self.cfg.get("portrait.self_keep", 3)))).fetchall()
            if not rows:
                return ""
            return "关于我自己：" + "；".join(r["text"] for r in rows)
        except Exception:
            return ""

    def maybe_reflect(self, gid: str, chat_fn, llm_args, now: float | None = None) -> str:
        """攒够消息就让模型总结一次「我在这个群是什么处境」。

        chat_fn / llm_args 由调用方传进来，本模块不直接依赖网络层——这样
        测试时可以塞一个假模型，也避免 portrait 与 memory 互相 import。

        默认关闭（portrait.self_enabled=false）：这是一天一次的低频调用，
        但开着就一定有成本，值不值得由使用者自己定。
        """
        if not self.enabled or not self.conn:
            return ""
        if not self.cfg.get("portrait.self_enabled", False):
            return ""
        now = time.time() if now is None else now
        try:
            # 门槛看「有没有足够的料」：至少两个人、至少 20 句。
            # 只看人数会把小群永远排除（三个人的群照样有自己的氛围），
            # 只看句数又会让一个人在自言自语时总结出「他们」。
            row = self.conn.execute(
                "SELECT COUNT(*) c, COALESCE(SUM(msg_n),0) m FROM members_profile WHERE gid=?",
                (str(gid),)).fetchone()
            people, msgs = int(row["c"] or 0), int(row["m"] or 0)
            last = self.conn.execute(
                "SELECT made_at FROM self_notes WHERE gid=? ORDER BY made_at DESC LIMIT 1",
                (str(gid),)).fetchone()
            # 硬冷却：就算调用方算错了频率，也不会短时间内反复烧 token
            if last and now - float(last["made_at"]) < 6 * 3600:
                return ""
            if people < 2 or msgs < 20:
                return ""
        except Exception:
            return ""

        try:
            terms = self.group_style(gid, limit=8)
            top = self.conn.execute(
                "SELECT nick,msg_n,feed_n,got_n FROM members_profile WHERE gid=?"
                " ORDER BY msg_n DESC LIMIT 5", (str(gid),)).fetchall()
            who = "、".join(f"{r['nick'] or '某人'}({r['msg_n']}句)" for r in top)
            prompt = (
                f"你在一个 QQ 群里当「大肥鱼」。群里常出现的说法：{'、'.join(terms) or '（还没摸清）'}。\n"
                f"说话最多的人：{who or '（没有）'}。\n"
                "用三句话总结：你在这些人里是什么处境、他们对你的态度、你该怎么跟他们相处。\n"
                "每句不超过 20 字，只输出三句，用「；」分隔，不要编号，不要解释。"
            )
            out = chat_fn([{"role": "user", "content": prompt}], llm_args,
                          temperature=0.6, max_tokens=120)
            text = " ".join((out or "").split())
            if not text:
                return ""
            pieces = [p.strip() for p in text.replace("\n", "；").split("；") if p.strip()][:3]
            if not pieces:
                return ""
            self.conn.execute("DELETE FROM self_notes WHERE gid=?", (str(gid),))
            for p in pieces:
                self.conn.execute(
                    "INSERT INTO self_notes(gid,text,made_at) VALUES(?,?,?)", (str(gid), p[:60], now))
            self.conn.commit()
            print(f"  [portrait] 自我认知更新：{'；'.join(pieces)}")
            return "；".join(pieces)
        except Exception as e:
            print(f"  [portrait] 自我总结失败（不影响回复）: {type(e).__name__}: {e}")
            return ""

    # ── 运维 ─────────────────────────────────────────────
    def stats(self, gid: str) -> str:
        if not self.enabled or not self.conn:
            return "画像：关"
        try:
            r = self.conn.execute(
                "SELECT COUNT(*) c, SUM(msg_n) m FROM members_profile WHERE gid=?", (str(gid),)).fetchone()
            t = self.conn.execute("SELECT COUNT(*) c FROM group_terms WHERE gid=?", (str(gid),)).fetchone()
            rel = self.conn.execute("SELECT COUNT(*) c FROM relations WHERE gid=?", (str(gid),)).fetchone()
            # 时间跨度放在这里是有用的：1.2.4 及更早导入的库把四十万条历史
            # 全部记成了「导入那一刻」，画像只会说「认识 3 天」。一眼看到
            # 2026-11 ~ 2026-11 就知道该跑 --fix-time 了。
            sp = self.conn.execute(
                "SELECT MIN(first_at) a, MAX(last_at) b FROM members_profile"
                " WHERE gid=? AND first_at>0", (str(gid),)).fetchone()
            people = int(r["c"] or 0)
            msgs = int(r["m"] or 0)
            span = ""
            if sp and sp["a"]:
                span = f" / {_ym(sp['a'])}~{_ym(sp['b'] or sp['a'])}"
            # 水位放在这里是有用的：用户看到「回填至 id 4000」就知道跑过、
            # 跑到哪，而不是每次都得翻日志猜「到底补没补上历史」。
            mark = self.backfill_mark(gid)
            tail = f" / 回填至 id {mark}" if mark else " / 未回填历史"
            # 称呼条数也报出来：它要手动登记（#人物 称呼 加），不显示的话
            # 用户根本不知道这个能力存在，更不会知道填过几条。
            try:
                al = self.conn.execute(
                    "SELECT COUNT(*) c FROM aliases WHERE gid=?", (str(gid),)).fetchone()["c"]
            except Exception:
                al = 0
            return (f"画像：{people} 人 / {msgs} 句{span} / 群说法 {t['c']} 个 / 关系 {rel['c']} 对"
                    f" / 称呼 {al} 个"
                    f" / 自我认知{'开' if self.cfg.get('portrait.self_enabled') else '关'}"
                    + tail)
        except Exception as e:
            return f"画像：读取失败（{type(e).__name__}）"

    def top_members(self, gid: str, limit: int = 5) -> list[dict]:
        if not self.enabled or not self.conn:
            return []
        try:
            rows = self.conn.execute(
                "SELECT nick,qq,msg_n,feed_n,got_n FROM members_profile WHERE gid=?"
                " ORDER BY msg_n DESC LIMIT ?", (str(gid), int(limit))).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    # ── 称呼（别名）──────────────────────────────────────
    def add_alias(self, gid: str, alias: str, qq: str,
                  source: str = "manual", conf: float = 1.0) -> str:
        """登记一个称呼。同一个称呼可以指向多个人，重复登记只更新可信度。"""
        if not self.enabled or not self.conn:
            return "画像未启用"
        alias = (alias or "").strip()
        qq = str(qq or "").strip()
        if len(alias) < 1 or len(alias) > 12:
            return "称呼要是 1~12 个字"
        if not _NICK_OK.match(alias):
            return "称呼里别有空格、@ 或标点，系统分不清边界"
        try:
            r = self.conn.execute(
                "SELECT nick FROM members_profile WHERE gid=? AND qq=?",
                (str(gid), qq)).fetchone()
            if not r:
                return f"群里没有 {qq} 的记录。让他先说句话，或者先跑一遍回填"
            self.conn.execute(
                "INSERT INTO aliases(gid,alias,qq,source,conf,made_at) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(gid,alias,qq) DO UPDATE SET"
                "  source=excluded.source, conf=excluded.conf",
                (str(gid), alias, qq, source, float(conf), time.time()))
            self.conn.commit()
            self._alias_cache.clear()
            self._nick_cache.clear()      # 称呼也参与剥 @，让缓存立刻失效
            nm = r["nick"] or qq
            return f"记下了：叫「{alias}」的就是 {nm}（{qq}）"
        except Exception as e:
            return f"登记失败：{type(e).__name__}: {e}"

    def del_alias(self, gid: str, alias: str = "", qq: str = "") -> str:
        """删称呼。只给 alias 就删这个称呼的所有指向，再给 qq 只删那一条。"""
        if not self.enabled or not self.conn:
            return "画像未启用"
        alias = (alias or "").strip()
        if not alias:
            return "要删哪个称呼？发 #人物 称呼 删 老张"
        try:
            if qq:
                n = self.conn.execute(
                    "DELETE FROM aliases WHERE gid=? AND alias=? AND qq=?",
                    (str(gid), alias, str(qq))).rowcount
            else:
                n = self.conn.execute(
                    "DELETE FROM aliases WHERE gid=? AND alias=?",
                    (str(gid), alias)).rowcount
            self.conn.commit()
            self._alias_cache.clear()
            self._nick_cache.clear()
            return f"删掉了 {n} 条" if n else f"没找到「{alias}」这个称呼"
        except Exception as e:
            return f"删除失败：{e}"

    def alias_rows(self, gid: str, qq: str = "", limit: int = 40) -> list[dict]:
        if not self.enabled or not self.conn:
            return []
        try:
            if qq:
                rows = self.conn.execute(
                    "SELECT * FROM aliases WHERE gid=? AND qq=?"
                    " ORDER BY conf DESC, hit DESC, alias", (str(gid), str(qq))).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM aliases WHERE gid=?"
                    " ORDER BY conf DESC, hit DESC, alias LIMIT ?",
                    (str(gid), int(limit))).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def aliases_of(self, gid: str, qq: str, limit: int = 4) -> list[str]:
        """「别人都怎么叫他」。只取可信度够的，挖出来的低分候选不进提示词。"""
        return [r["alias"] for r in self.alias_rows(gid, qq)
                if float(r["conf"] or 0) >= 0.5][:int(limit)]

    def alias_map(self, gid: str) -> list[tuple[str, str, float]]:
        """(称呼, QQ, 可信度)，按称呼长度降序 —— 在一句话里找称呼时长的优先。

        缓存 60 秒，和昵称表同一套理由：每条消息都要用，而称呼几乎不变。
        """
        g = str(gid)
        now = time.time()
        hit = self._alias_cache.get(g)
        if hit and now < hit[0]:
            return hit[1]
        rows = []
        try:
            for r in self.conn.execute(
                    "SELECT alias,qq,conf FROM aliases WHERE gid=? AND conf>=0.4"
                    " ORDER BY conf DESC, hit DESC", (g,)):
                rows.append((r["alias"], r["qq"], float(r["conf"] or 0)))
        except Exception:
            pass
        rows.sort(key=lambda x: len(x[0]), reverse=True)
        self._alias_cache[g] = (now + 60, rows)
        return rows

    def match_alias(self, gid: str, text: str, limit: int = 3) -> list[tuple[str, str]]:
        """在一句话里找「叫了谁」。返回 [(称呼, QQ)]，去重，长的优先。

        用在「老张是谁」「老张最近说什么了」这类问句上：不认称呼的话，
        模型只能从字面检索里瞎猜，而群里四年说的话里没有一个字叫「老张」。
        """
        t = text or ""
        if not t:
            return []
        out, seen = [], set()
        found = set()
        for alias, qq, _conf in self.alias_map(gid):
            # 同一个称呼指向多个号时只保留最可信的那个：提示词里写两遍
            # 「老张」会让模型以为群里有两个人叫老张。
            if alias in found or qq in seen:
                continue
            if alias not in t:
                continue
            # 单字称呼太容易误中（「王」「哥」遍地都是），只在整句就是它时才算
            if len(alias) < 2 and t.strip() != alias:
                continue
            out.append((alias, qq))
            found.add(alias)
            seen.add(qq)
            if len(out) >= limit:
                break
        return out

    def note_alias_hit(self, gid: str, alias: str, qq: str) -> None:
        """记一次命中：用着用着越用越准，「最常被用来叫谁」也就有了排序依据。"""
        try:
            self.conn.execute(
                "UPDATE aliases SET hit=hit+1 WHERE gid=? AND alias=? AND qq=?",
                (str(gid), alias, str(qq)))
        except Exception:
            pass

    def find_member(self, gid: str, kw: str) -> dict | None:
        """按 QQ 号精确找，其次按称呼精确找，最后按昵称模糊找（取说话最多的）。

        顺序是刻意的：称呼比昵称模糊匹配更准——「老张」精确指向一个人，
        而昵称 LIKE '%老张%' 可能同时命中「老张的儿子」。昵称不唯一是常态，
        所以模糊匹配按发言量排序，取最活跃的那个，回显里带上 QQ 号让人核对。
        """
        if not self.enabled or not self.conn or not kw:
            return None
        try:
            kw = kw.strip()
            r = self.conn.execute(
                "SELECT nick,qq FROM members_profile WHERE gid=? AND qq=?",
                (str(gid), kw)).fetchone()
            if r:
                return dict(r)
            # 称呼精确命中：撞到多个号时按 hit / conf 取，回显会把号带出来
            a = self.conn.execute(
                "SELECT qq FROM aliases WHERE gid=? AND alias=?"
                " ORDER BY conf DESC, hit DESC LIMIT 1", (str(gid), kw)).fetchone()
            if a:
                r = self.conn.execute(
                    "SELECT nick,qq FROM members_profile WHERE gid=? AND qq=?",
                    (str(gid), a["qq"])).fetchone()
                if r:
                    self.note_alias_hit(gid, kw, a["qq"])
                    return dict(r)
            r = self.conn.execute(
                "SELECT nick,qq FROM members_profile WHERE gid=? AND nick LIKE ?"
                " ORDER BY msg_n DESC LIMIT 1", (str(gid), f"%{kw}%")).fetchone()
            return dict(r) if r else None
        except Exception:
            return None

    def wipe(self, gid: str) -> str:
        """把这个群的画像删干净，从零重算（回填的 --rebuild 用）。

        为什么必须删而不能靠重跑覆盖：members_profile 的 first_at 用的是
        「只有为 0 时才写入」，一旦写错就永远是错的——1.2.4 及更早的库里
        四十万人全是「认识 3 天」，重跑一遍还是 3 天。

        表达（expressions）不动：那是模型学出来的口吻，跟消息时间无关，
        删掉就得再花 token 学一遍。自我认知也不动，它有自己的清理节奏。
        """
        if not self.enabled or not self.conn:
            return "画像未启用"
        try:
            cut = {}
            for t in ("members_profile", "member_terms", "relations", "group_terms"):
                cut[t] = self.conn.execute(
                    f"DELETE FROM {t} WHERE gid=?", (str(gid),)).rowcount
            self.conn.execute("DELETE FROM backfill_state WHERE gid=?", (str(gid),))
            self.conn.commit()
            return ("清空：成员 -{members_profile}，个人词 -{member_terms}，"
                    "关系 -{relations}，群说法 -{group_terms}".format(**cut))
        except Exception as e:
            return f"清空失败：{e}"

    def prune(self, gid: str, keep_terms: int = 400, min_n: int = 2) -> str:
        """清理只出现过一次的长尾短语。群说法会无限增长，得定期收。"""
        if not self.enabled or not self.conn:
            return "画像未启用"
        try:
            cut = self.conn.execute(
                "DELETE FROM group_terms WHERE gid=? AND n<? AND term NOT IN ("
                " SELECT term FROM group_terms WHERE gid=? ORDER BY n DESC LIMIT ?)",
                (str(gid), int(min_n), str(gid), int(keep_terms)))
            cut2 = self.conn.execute(
                "DELETE FROM member_terms WHERE gid=? AND n<?", (str(gid), int(min_n)))
            self.conn.commit()
            return f"清理：群说法 -{cut.rowcount if cut.rowcount > 0 else 0}，个人词 -{cut2.rowcount if cut2.rowcount > 0 else 0}"
        except Exception as e:
            return f"清理失败：{e}"

    def close(self) -> None:
        if self.conn:
            try:
                self.conn.commit()
                self.conn.close()
            except Exception:
                pass
            finally:
                # 关掉之后连 enabled 也要变成 False：不这么标，_ready 还是 True、
                # conn 是个已关闭的连接对象，懒加载会以为「已经打开了」而放行，
                # 之后每条 SQL 都抛 "Cannot operate on a closed database"。
                self.conn = None
                self._ready = False
                self._open_failed = True   # 关了就别再自动开
