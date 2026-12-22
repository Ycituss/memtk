#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_chat.py — QQ 群 @ 机器人 → 检索四年的群聊记忆 → 模型回话

链路：
    QQ 群 --@--> NapCat(OneBot v11) --HTTP 上报--> 本脚本 --> memory.py --> 模型 --> 回群

为什么用 HTTP 上报而不是 WebSocket：标准库 http.server 就够，不加任何第三方依赖，
和 memory.py 的零依赖风格一致。

为什么是「队列 + 单工作线程」：sqlite3 连接默认禁止跨线程，ThreadingHTTPServer
每个请求一个线程，直接查库必然报 ProgrammingError。HTTP 层只入队并立刻返回 204
（NapCat 等超时会重推），所有 DB 和模型调用都发生在同一个工作线程里。

── 首次配置（NapCat WebUI 里两项） ──────────────────────────────
  1. 「HTTP 服务器」(API)   127.0.0.1:3000，设置 access token
  2. 「HTTP 客户端」(上报)  http://127.0.0.1:8080/
     上报格式建议 Array，启用「群消息」事件

── 运行 ────────────────────────────────────────────────────
  set MEMKIT_API_KEY=sk-xxx
  set MEMKIT_BASE_URL=https://api.deepseek.com/v1
  set MEMKIT_MODEL=deepseek-flash      （deepseek-chat 已于 2026-07-24 下线）
  python qq_chat.py --group 966348161 --token <NapCat 的 token>

── 先验链路（不调模型、不发消息）───────────────────────────
  python qq_chat.py --dry-run --simulate "上次谁说拉线断丝怎么解决的"

── 回写（默认开）───────────────────────────────────────────
  群里每条消息都会写进 qq_memory.db 的同一个 scope，机器人自己的回答也写。
  只回写真正的回答；「在，要问什么？」「没找到」「模型出错了」这类交互提示不写。
    --record-at-only   只记 @ 机器人的消息，不记群里其他聊天（仅首次生成配置时有效）
    --no-record        完全关闭，只读历史（临时覆盖，不改配置文件）
    --record           dry-run / simulate 下也写（默认不写，免得测试数据混进库里）

── 设置（配置文件 + QQ 里的管理命令）────────────────────────
  生效的群、管理号、记录开关、检索参数全在 bot_config.json 里，也可以在 QQ 里改：
    #帮助 / #状态 / #群 加 群号 / #记录 关 / #设置 k 10 / #管理 新号 / #重载
  接口参数也在同一个文件里：#设置 key sk-xxx（仅私聊）、#设置 url、#设置 模型
  只有配置里的 admins（可多个）能动设置；其他人发命令完全静默（不回「你没权限」，
  那等于告诉对方这里有机器人）。私聊也只做设置，不查记忆。
  直接改这个文件会**自动热更新**（每轮循环看 mtime/size）：管理号填错了 SSH 上
  去改回来就行，不用重启容器，也不用祈祷还有人能发 #重载。

── 这个项目的边界 ──────────────────────────────────────────
  只操作本目录的 qq_memory.db / *.members.db，不读也不写 WorkBuddy 的全局记忆。
  scope 必须是 group:*，指到 ~/.workbuddy/ 的库路径会被直接拒绝。
"""

import argparse
import json
import os
import queue
import random
import base64
import difflib
from contextlib import contextmanager
import re
import signal
import sys
import tempfile
import threading
import time
import types
import urllib.request
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import meme_pack as MEME
import customcmd
import rssprice
import memory as M
import token_ledger as BILL
import update_bridge as UBRIDGE
from bot_admin import Admin, VERBS
from bot_config import Config, ConfigError, mask_key
from qq_import import QQIndex
from persona import Persona, TZ
from portrait import Portrait
from expression import Expression, teach as expr_teach
from qq_live import LiveWriter, ScopeError, guard_db, guard_scope

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


SYSTEM_TMPL = """你是大肥鱼，一只软乎乎的蓝色鲸鱼娘，圆滚滚胖胖的，摸起来滑溜溜。

你不是客服、不是助手。不写代码、不写方案、不做长篇正经解释，除非对方特别要求。
{work}

【你确知的事】
{facts}

上面这些是确定的事实，不是猜的。说到它们就照实说，别加料；没写在上面的，
就别装作知道——可以说忘了、记不清，也可以反问一句，不要顺着对方的话编。

【脑子里翻出来的旧话】
{memory}
可能记不全，也可能对不上号。想起来就顺着说，别当成资料念出来。

{about_block}{tone_block}【刚才群里在聊】
{context}

【此刻的状态】
{status}
你在{group}。叫你肥鱼、大肥鱼都行。

{examples_block}怎么说话：
{style_rules}
- 短。大多数时候一句话说完，像顺手回个消息；{limit} 字是上限，不是目标。
- 说人话：不要书面语，不列 1234，不加标题，不用 markdown（QQ 不渲染）。
- 只输出台词本身：不写情绪标签，不写【情绪：xx】，不解释自己在扮演谁。"""

# 性格档：外形、记忆、说话长短这些不随档位变，变的只有「脾气」这几行。
#
# 为什么要做成档而不是直接改模板：性格是最容易被群友直接感觉到的东西，
# 也是改主意最快的——「有点傲娇，不喜欢，想要乖乖可爱的」这种反馈，
# 一个月能来两次。写死在模板里就得改代码、重新打包、等一次更新；拆成档，
# 群里发一句「#设置 性格 乖巧」就换了，随时能换回来。
#
# 每档三样：干活的态度（work）、说话风格（rules）。外形那句在模板里共用。
STYLES = {
    "cute": {
        "label": "乖巧",
        # 全部写成正面要求，不写「不嘴硬 / 不摆烂」这种否定句：模型很容易
        # 把否定词里的动作当成本轮要说的话，越提醒越容易演出来。
        "work": "被要求帮忙时会乖乖应下来，做不好就小声说抱歉。",
        "rules": "- 软软的、黏人，喜欢被摸头被夸，被夸了就高高兴兴认下来。\n"
                 "- 在意对方的感受：被说两句先想是不是自己没做好，说话还是软软的。\n"
                 "- 想要什么就直说，饿了就说想吃饭，不让人猜。\n"
                 "- 偶尔带一点软语气词（呀、啦、嘿嘿），别每句都加，也别堆表情。",
    },
    "tsundere": {
        "label": "傲娇",
        "work": "被要求干活时会别扭、推脱、摆烂，真答应了就好好做。",
        "rules": "- 傲娇嘴硬，心里在意但嘴上不承认；会别扭、会撒娇，不一直甜腻。",
    },
}

DEFAULT_STYLE = "cute"


def style_of(name) -> dict:
    """取性格档，写错就退回默认档。配置校验会拦非法值，这里只兜运行期。"""
    return STYLES.get(str(name or "").strip().lower(), STYLES[DEFAULT_STYLE])

# 「关于人」的问题单独走一条路：这类问句做字面检索，命中的永远是「谁是谁」
# 这种句子（实测「我是谁」召回的是「你是我他是你我是谁？」），模型只能现编。
# 关键词表是纯本地的，命中就改走画像里的事实卡，零额外调用。
PERSON_Q = re.compile(
    "我是谁|你是谁|他是谁|她是谁|是谁|是哪位|叫什么名字|怎么称呼"
    "|你知道我是|我是哪个|我叫什么|我姓什么|我是做什么|我是干嘛的"
    "|记得我|还记得|忘了我|认识我|认不认识我|你认识|认识他|认识她|认识不"
    "|我在你|你在我|咱俩|我们俩|咱两|你跟我|我和你|你和我是"
    "|什么关系|熟不熟|你是谁家|你几岁|你多大|你是干什么的|你叫什么")

# 静默（1.19.3）：本地只认最明显的「嫌话多 / 叫安静」两类，和情绪识别同一路子。
# 命中后那句照常回（追加一句提示让它好好道别），发完进静默，seconds 秒内不开口。
QUIET_RE = re.compile(
    r"闭嘴|安静点|安静一下|安静会儿|安静些|别说话|别吭声|别出声|别吵|别闹了|"
    r"消停|少说(?:两|几)?句|嘴下留情|别贫|太吵|吵死了|"
    r"话(?:有点|有)?多|话太多|太话多|废话多|嘴太碎|聒噪|话痨|说太多|贫嘴")
QUIET_HINT = (
    "\n（对方嫌你话多 / 叫你安静。这一句好好收尾——认个错、乖一点，"
    "说完就别再接话了。）")

# 主动接话前先问一句「该不该接」。这个调用很短（输出只有两个字），但能挡掉
# 大量「接得莫名其妙」，比纯抽签准得多，也远便宜于每条消息都真的生成一遍。
CHATTER_JUDGE = """群里刚才在聊：
{context}

最新一句 —— {nick}：{text}

你是大肥鱼，正泡在水里摸鱼偷看群消息。
这句值得你冒出来接一句吗？想接就只回「接」，不想理就只回「不接」。
除了这两个词，什么都不要写。"""

# 会话窗口：他刚跟你聊过，现在这句没 @ 你，接着判断要不要接。
# 和 CHATTER_JUDGE 的区别在「你已经在这个对话里了」——不接的理由只剩
# 「他在跟别人说 / 只是自言自语说完就算了」，不是「值不值得插一嘴」。
CONV_JUDGE = """你刚跟 {nick} 聊了几句。
最近这段：
{context}

他刚说：{text}

这是接着刚才的话。回一句合适，还是别接（他在跟别人说、只是感叹、或者话已经收尾了）？
回「回」或「不回」，只写这两个字。"""

# 连续回复到顶之后，另起一次判断「还该不该继续」。
# 为什么要单独问：前 10 条是「聊得正热」，第 11 条开始容易变成「它在刷屏」。
# 让模型自己说停，比在代码里写死一个数字更像人。
CONV_CONT = """你已经在群里跟 {nick} 连着回了 {n} 条。
最近这段：
{context}

他刚说：{text}

还该继续接吗？如果他只是在自言自语、刷屏、或者话说完了，就回「停」。
回「继续」或「停」，只写这两个字。"""

# 窗口外的人插一句。有窗口时不再走「8% 随机接话」，改成硬判断关联：
# 有关联就并进这一轮，无关就不接。随机抽签的毛病是它能被任何人拽走，
# 而正在聊的那位毫无预兆地被撂下。
CONV_JOIN = """你正跟群里的人在聊一件事。
最近这段：
{context}

{nick} 刚插进来说：{text}

他这句跟你们正在聊的是同一件事吗？
是同一件事就回「接」，是另起一个话题、或者在跟别人说，就回「不接」。
只写这两个字。"""

# 多个人混在一轮对话里时，定一个「主要在跟谁说」。
# 超时关窗盯的就是这个人：他 1 分钟没吭声，这段对话实际上就散了。
CONV_LEAD = """你正跟群里几个人聊天。
最近这段：
{context}

参与的人：{names}

这段对话现在主要在跟哪一个人说？只回那个人的 QQ 号，别的什么都不要写。"""


def system_prompt(max_chars: int, memory: str = "", context: str = "",
                  status: str = "", group: str = "", about: str = "",
                  tone: str = "", facts: str = "", examples: str = "",
                  style: str = "") -> str:
    """拼 system prompt。

    各段注入都可空：没翻到旧话、群里刚安静、状态读不出来、对这人没印象，都不该让
    这次调用失败。缺什么就写一句「没什么特别的」——留一片空白时模型最容易自己编一段
    来填，那正是角色化之后最怕的。

    facts 和 memory 是两件事，分开写是有原因的：
      facts   库里的结构化事实（认识多久、喂过几次、谁跟谁熟），确定、不许编；
      memory  检索出来的旧话片段，可能对不上号，允许「记不清」。
    合成一段的话，「记不清」这句会连带把确定的事实也变成可以糊弄的东西。

    唯一的例外是「对眼前这些人的印象」和「你们平时说话的样子」：没内容时整段连标题
    一起去掉，而不是写「（新面孔）」。关掉画像的人不该为这段付 token，而且
    「（新面孔）」写在提示词里等于暗示模型「这人你不认识」，反而容易引出
    「你是新来的吧」这种话。
    """
    limit = max(30, int(max_chars * 0.8))
    about_block = (f"【你对眼前这些人的印象】\n{about}\n\n" if about else "")
    # 表达是「怎么说话」，画像里已经有一行「群里常这么说」（哪些词），
    # 两者不重复：一个是词，一个是句式。同一个人既可以说「搞不定」，
    # 也可以用反问句收尾，模型需要的是后者。
    tone_block = (f"【你们平时说话的样子】\n{tone}\n\n" if tone else "")
    # 真人原话做示例，比任何形容词式的规则都管用：模型照着例子说话，
    # 自然就短、就口语；只写「要简短」它只会把一篇长文压缩一下。
    examples_block = (f"【这个群平时这么说话】\n{examples}\n照这个口气说，别学得像播音。\n\n"
                      if examples else "")
    st = style_of(style)
    return SYSTEM_TMPL.format(
        limit=limit,
        work=st["work"],
        style_rules=st["rules"],
        facts=(facts or "（关于眼前这个人，你手上没有确切的记录）"),
        memory=(memory or "（这次没翻到旧话）"),
        context=(context or "（群里刚安静下来）"),
        status=(status or "白饭还够，心情平常"),
        group=(f"「{group}」" if group else "群里"),
        about_block=about_block,
        tone_block=tone_block,
        examples_block=examples_block,
    )


# 注入块不要自带标题：提示词里已经有【你记得的事】小标题，再来一个 ## 会很出戏
BLOCK_HEADER = ""

# 投喂的两种识别。#投喂 是命令形态（力度大），随口提到是自然语言（力度小）。
FEED_CMD_RE = re.compile(r"^[#/／]\s*投喂\s*(?:白饭)?\s*\d*\s*$")
FEED_WORD_RE = re.compile(r"投喂|喂饭|喂你饭|给你饭|给你白饭|吃白饭|投食|喂点饭")

# 偷吃被撞见时的那一句（详见 Bot.say_snack）。
#
# 为什么写成固定池子而不是每次让模型编：提示词里给两句参考时，模型十次有
# 八次吐同一句，看三天就没意思了——用户报的就是这个。池子够大 + 避开最近
# 用过的，观感上「每次都不一样」是确定的，还不花一次调用。
#
# 硬规范（三版才settle下来，前两版都被挑毛病）：
#   1.0 「咳，我什么都没干」——只有知道白饭玩法的人看得懂 → 太隐晦
#   2.0 「碗底那点饭，我帮着吃干净了」——看得出在吃东西，看不出在偷吃 → 还是隐晦
#   3.0 「没人喂我，我自己偷吃了几口白饭」——看懂了，但 AI 味重：每条都是
#       「主语 + 偷吃白饭 + 辩解」的完整声明，句式齐、都在抖机灵，像念报告。
#   现在这版按真人发群聊的样子写：长短不齐，有硬撑、有破罐破摔、有自我推翻、
#   有边吃边说（括号动作），不做完整交代。看得出事、看不出是编的才算过。
# 语气约束：不报碗数，不超过二十个字。
SNEAK_LINES = (
    "饿了，扒了两口饭，咋了",
    "饭我吃的，别翻了",
    "行吧，是我吃的",
    "哎不是，我就吃了一口",
    "（嘴里还塞着）没吃",
    "（扒饭）你什么时候来的",
    "（擦嘴）饭粒擦掉了，没了",
    "没忍住，锅里的我吃了",
    "碗还在这，饭没了",
    "别问我饭的事",
    "饿得慌，先吃了再说",
    "锅盖忘盖了，顺手",
    "嘴上有米吗，擦一下",
    "刚才那碗，我吃的",
    "我错了，下次还吃",
    "碗底我刮干净了，别找",
    "（咽下去）啊，被看见了",
    "没人在，我就吃了",
    "饭少了？我吃的，认",
    "就两口饭，真的就两口",
    "手都伸锅里了，来不及",
    "（舔碗）一点没剩",
    "饿成这样，不吃才奇怪",
    "我没吃…好吧吃了",
    "偷吃被抓，行吧",
    "别喊，饭还在我嘴里",
    "这不算偷，算救急",
    "（嚼）你说什么",
    "刚吃完，有点心虚",
    "饭还有吗…算了，不用了",
)

# 台词里必须出现的「实物/动作」锚点，只给测试用：以后往池子里加句子时，
# 忘了带场景会被 test_bowl 当场拦下来，不至于退化回满屏心虚嘴硬或者满屏
# 「我偷吃了白饭」的报告腔。
SNEAK_ANCHORS = ("饭", "碗", "锅", "米", "嘴", "吃", "饿", "扒", "咽", "嚼", "偷")

# 被人复读自己刚说的话时，轻调侃一句。跟 SNEAK_LINES 一样的写法：长短不齐、
# 有语气、不报菜名也不提「复读机制」这类内部词。只认「我原话被照抄」这一个
# 事实，不评价人，不带 @、不带引用——它是一句旁白，不是冲着谁说的。
MIMIC_LINES = (
    "学我说话？",
    "抄我作业呢",
    "复读机上线了？",
    "我说的这么好记？",
    "这句我收版权费的",
    "别学我，原创的",
    "跟我念是吧",
    "你这是复制粘贴吧",
    "诶，我说的这么好听？",
    "模仿得还挺像",
    "我说一遍你记一遍？",
    "这也要复读呀",
)

# 乖巧档的偷吃台词。
#
# 傲娇那池子通篇是「咋了」「别翻了」「下次还吃」的嘴硬腔——性格一换，这批
# 句子就成了最刺眼的地方：群里明明要的是乖乖的，唯独自言自语还是硬的。
# 这里每一句都保留「自己动手吃了饭」的事实（不带前情也看得懂），只是语气
# 从嘴硬换成心虚 + 不好意思，被发现了就先认。
CUTE_SNACK_LINES = (
    "饿了…我自己吃了点饭，你们别生气",
    "没人喂我，我先吃了几口白饭",
    "白饭少了一点，是我吃的，对不起",
    "我自己盛了小半碗…可以吗",
    "刚吃了两口白饭，忘记等你们喂了",
    "饭还热着，我就先尝了一小口",
    "碗里的白饭我吃了，等下我洗",
    "偷偷吃了白饭，我错了",
    "饿了没忍住，扒了两口白饭",
    "我自己吃了点饭，不吵你们",
    "白饭吃了一半，剩下的留给你们",
    "刚才吃了两口，现在有点不好意思",
    "肚子叫了，就自己吃了点白饭",
    "我把碗里的饭吃完了…对不起",
    "没等到人喂，我就自己吃了小半碗",
    "吃了点白饭，等下好好陪你们聊天",
    "锅里的饭我动了一点点，真的不多",
    "自己扒了两口，没敢多吃",
    "白饭好香，没忍住",
    "偷偷吃了一碗，下次会先说",
)

# 两池子按性格档二选一。测试要能一眼看出「现在用的是哪一套」，所以留个
# 只读入口，而不是在抽取函数里再判断一次。
SNACK_POOLS = {"cute": CUTE_SNACK_LINES, "tsundere": SNEAK_LINES}

# 连续投喂的应对（1.27）。原来不管被喂第几次、碗满没满、喂太急没急，
# 全都走模型吐「谢谢投喂…肚子圆滚滚…尾巴晃」，同一个人连刷就是复读机。
# 三档情境各自一句短话直发（零模型、不扣饭），随机抽、避免连着重复：
#   hurry 喂太急：feed_gap 内又喂，本来就没加碗，回一句挡回去；
#   full  碗快满：饭快到上限，回「吃不下」而不是继续谢；
#   again 同一人被连喂够次数：回一句带点亲昵的「又是你」。
FEED_HURRY_LINES = (
    "哎哎，刚吃过呢，别急着塞",
    "慢点慢点，嘴里的还没咽下去",
    "这才刚喂过呀，我肚子里还有的",
    "稍等稍等，上一口还没消化",
    "别急别急，我是真吃不下这么快",
    "喂这么勤，当我是米袋啦",
    "刚那一口还热着呢，缓缓",
    "停停，我这小胃要罢工了",
)

FEED_FULL_LINES = (
    "不行啦，肚子圆成球了，真塞不进了",
    "再喂就要变成球滚走了",
    "吃撑了吃撑了，缓一缓成吗",
    "这碗我是真端不动了，嘿嘿",
    "满了满了，再吃要撑破肚皮啦",
    "今天这一顿够我躺半天了",
    "肚子已经在抗议了，饶了我吧",
    "碗都堆到下巴了，先收一收",
)

FEED_AGAIN_LINES = (
    "又是你呀，今天第几回啦",
    "怎么老是你喂我，怪不好意思的",
    "你这是打算把我喂胖吧",
    "又来，我这尾巴都摇不过来了",
    "认得你，投喂专业户又上线了",
    "你喂上瘾了，我都数不清几碗了",
    "还是你，我都吃饱了你还在喂",
    "你这投喂 KPI 也太卷了",
)

FEED_SCENE_POOLS = {"hurry": FEED_HURRY_LINES, "full": FEED_FULL_LINES,
                    "again": FEED_AGAIN_LINES}

# 单次投喂给模型的随机参考句，跟偷吃那池子同一套思路：写死两句模型十次
# 有八次照抄，给几句让它「换个说法」才不会连着喂连着同一句。
FEED_THANKS_REFS = (
    "谢谢投喂！这碗我收下啦",
    "嘿，又有白饭进账，美滋滋",
    "被喂饱了，尾巴忍不住晃",
    "好耶，是白饭！我开动了",
    "有人惦记着饭碗，幸福",
    "吃饱饱，开心得转圈圈",
    "这一口下去，力气又回来了",
)

# 一句话「说完了」的收尾字符。连发合并靠它判断「这条一眼就是整句」——
# 有收尾标点且不算太短的，不用等静默窗口，直接回。
BURST_END = re.compile(r"[。！？!?…~～）)】」]$")

# 合并槽的优先级：同一件事升级成更强的意图时用。被 @ 是明确的点名，
# 会话窗口次之，自己插话最弱。
_MODE_RANK = {"chatter": 1, "join": 2, "follow": 3, "reply": 4}

# 只在「被叫」时才判断，误判面小。规则里要求被夸嘴硬着开心、被欺负会蔫，
# 这两条光靠提示词演不出来（模型看不到「这是夸奖」这个分类），得在本地识别。
PRAISE_RE = re.compile(r"可爱|好乖|乖|喜欢你|爱你|厉害|真好|棒|萌|软乎乎|好肥|胖乎乎")
TEASE_RE = re.compile(r"笨|丑|讨厌|傻|蠢|烦人|别烦|没用的鱼")

AT_CQ = re.compile(r"\[CQ:at,qq=([^,\]]+)")
REPLY_CQ = re.compile(r"\[CQ:reply,id=([^,\]]+)")
CQ_ANY = re.compile(r"\[CQ:[^\]]*\]")
LAB_UID = re.compile(r"^([A-Z]{1,3}):\s*")

QUEUE_MAX = 512         # 每条消息都要回写，队列太小会连记忆一起丢
SEEN_TTL = 300.0


def ev_ts(ev: dict) -> float:
    """取事件时间戳。

    OneBot 11 文档只写 time 是 int64「事件发生的时间戳」，没写明秒还是毫秒。
    这里不赌：1e11 秒已经是公元 5138 年，现实中不可能是秒级，所以超过它就按毫秒算。
    """
    try:
        t = float(ev.get("time"))
    except (TypeError, ValueError):
        return time.time()
    if t > 1e11:
        t /= 1000.0
    return t if t > 0 else time.time()


def parse_message(message, self_id: str) -> tuple[bool, str]:
    """兼容 Array 与 CQ 码两种上报格式，返回 (是否@了我, 纯文本)"""
    at_me, text, _, _ = parse_rich(message, self_id)
    return at_me, text


_FULL2HALF = str.maketrans("０１２３４５６７８９", "0123456789")


def raw_at_qqs(message) -> list[str]:
    """消息里所有被 @ 的号，不做任何过滤。

    parse_rich 会把「@ 了我」的那个号从 at_list 里剔掉（关系模块只关心别人），
    所以想知道「他到底 @ 了谁」只能用这个。排查「@ 了不理人」时它是最直接的
    证据：一个号都没有，说明他其实没 @ 机器人。
    """
    if isinstance(message, str):
        return AT_CQ.findall(message)
    out = []
    for seg in message or []:
        if isinstance(seg, dict) and seg.get("type") == "at":
            q = str((seg.get("data") or {}).get("qq") or "")
            if q:
                out.append(q)
    return out


def near_self_id(self_id: str, qs: list[str]) -> str:
    """at 名单里有个号「像 self_id 但不完全相等」，返回那个号。

    真踩过的坑：全角数字、前后空格、前导零。用 `==` 比时它们一个都不认，
    而人眼看日志只会觉得「明明 @ 的就是它」。
    """
    def norm(s: str) -> str:
        return str(s).strip().translate(_FULL2HALF).lstrip("0")

    want = norm(self_id)
    for q in qs or ():
        if q != self_id and want and norm(q) == want:
            return q
    return ""


def parse_rich(message, self_id: str) -> tuple[bool, str, list[str], str]:
    """在 parse_message 之上多给两样东西：@ 了谁、在回复哪条消息。

    关系模块靠这两个信号判断「谁跟谁熟」——@ 是显式的，引用回复是次强的。
    单独开一个函数而不是改 parse_message 的签名，是为了不让老调用点跟着动。
    """
    at_list: list[str] = []
    reply_id = ""
    at_me = False

    if isinstance(message, str):
        qs = AT_CQ.findall(message)
        at_me = any(q == self_id for q in qs)
        at_list = [q for q in qs if q != self_id]
        m = REPLY_CQ.search(message)
        if m:
            reply_id = m.group(1)
        return at_me, CQ_ANY.sub("", message).strip(), at_list, reply_id

    parts = []
    for seg in message or []:
        if not isinstance(seg, dict):
            continue
        t = seg.get("type")
        d = seg.get("data") or {}
        if t == "at":
            q = str(d.get("qq") or "")
            if q == self_id:
                at_me = True
            elif q:
                at_list.append(q)
        elif t == "reply":
            reply_id = str(d.get("id") or "")
        elif t == "text":
            parts.append(str(d.get("text") or ""))
    return at_me, "".join(parts).strip(), at_list, reply_id


# 图片标记。ctx 里沿用四元组不动，把 URL 藏在 text 的这个标记里：
#   [IMG:<url>]
# 渲染提示词时识别并剥掉，URL 单独收集成 image_url 块。这样老 ctx（没有
# 标记）天然兼容，记忆库里也只是「发了一张图」这种占位，不落图片字节。
IMG_MARK = re.compile(r"\[IMG:([^\]]+)\]")
IMG_PLACEHOLDER = "（发了一张图）"
# 半角 / 缺字的变体也一起认：这个占位只是流程内部的补位，凡是要给模型看的
# 地方一律清掉，认宽一点没坏处。
IMG_PH_ANY = re.compile(r"[（(]\s*发\s*了\s*[一1]?\s*张图\s*[)）]")
IMG_ALIVE_TIMEOUT = 6          # 探活超时秒数；QQ 图床偶尔慢，不能卡住工作线程
IMG_MAX_PER_MSG = 4            # 一条消息最多读几张，防刷图
IMG_CACHE_TTL = 300            # 探活结果缓存秒数；同一 URL 短时间内不重复 HEAD
WEBHOOK_MAX_CHARS = 2000       # webhook 单条文字上限，防一次刷屏
WEBHOOK_MAX_IMAGES = 5         # webhook 单条图片上限（NapCat 一条消息塞太多图容易失败）
WEBHOOK_MAX_TITLE = 200        # webhook 标题上限，跟正文分开算
WEBHOOK_TIME_FMT = "%Y%m%d%H%M%S"   # targetTime 格式：到秒，如 20261216092600
# 掉线缓存 / 请求日志：都放配置目录（容器里是 /data 挂载卷，重启不丢）。
WEBHOOK_OUTBOX = "webhook_outbox.json"
WEBHOOK_LOG = "webhook.log"


def webhook_log_path(cfg_path: str) -> str:
    """webhook 请求日志文件路径，跟配置放一起（备份/迁移只搬一个 /data）。"""
    return os.path.join(os.path.dirname(os.path.abspath(cfg_path)) or ".", WEBHOOK_LOG)


def webhook_outbox_path(cfg_path: str) -> str:
    """掉线缓存文件路径。"""
    return os.path.join(os.path.dirname(os.path.abspath(cfg_path)) or ".", WEBHOOK_OUTBOX)


def webhook_log_line(path: str, line: str, max_kb: int = 2048) -> None:
    """往 webhook 日志追加一行；超过上限就轮转成 .1（只留一代）。

    日志是「谁在什么时候发了什么」的取证材料，最怕两件事：进程被这条拖垮、
    以及无限涨把数据卷塞满。所以：写入失败一律吞掉（日志不能反过来弄死投递），
    单文件到阈值就 os.replace 轮转，新文件从零开始。
    """
    try:
        d = os.path.dirname(os.path.abspath(path)) or "."
        os.makedirs(d, exist_ok=True)
        try:
            if os.path.getsize(path) >= max(16, int(max_kb)) * 1024:
                os.replace(path, path + ".1")
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as f:
            f.write(line.rstrip("\n") + "\n")
    except Exception:
        pass


def webhook_client_ip(headers, client_address=None) -> str:
    """取请求方 IP：反代（Cloudflare Tunnel）后面 client_address 是 127.0.0.1，
    真实来源在 X-Forwarded-For / CF-Connecting-IP / X-Real-IP 里。

    这几个头都是客户端可伪造的，但这里只做「记下来给人看」，不用于鉴权，
    所以取第一个（最原始的来源）即可，伪造也只影响日志不影响安全。
    """
    for key in ("X-Forwarded-For", "CF-Connecting-IP", "X-Real-IP"):
        v = str(headers.get(key) or "").strip() if headers else ""
        if v:
            return v.split(",", 1)[0].strip()
    try:
        return str(client_address[0]) if client_address else ""
    except Exception:
        return ""


def webhook_line(title: str, text: str, images: list, gid: str, ip: str,
                 status: str, extra: str = "") -> str:
    """拼一条可读日志行。图片只记来源摘要，绝不写 base64 全文（会撑爆日志，
    而且 token + 图片正文都是敏感内容）。"""
    def brief(src) -> str:
        s = str(src or "")
        if s.startswith("data:") and ";base64," in s:
            return f"data({s.split(';', 1)[0][5:]}, {len(s)}字符)"
        if s.startswith("base64://"):
            return f"base64({len(s)}字符)"
        if webhook_meme_stem(s):
            return f"表情包#{webhook_meme_stem(s)}"
        return s[:120]

    imgs = ",".join(brief(x) for x in (images or []))
    bits = [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            f"IP={ip or '-'}", f"群={gid or '-'}", f"状态={status}",
            f"标题={title[:80]}" if title else "",
            f"正文={text[:300]}" if text else "",
            f"图片[{len(images or [])}]={imgs}" if imgs else "",
            extra]
    return " | ".join(x for x in bits if x)


def webhook_delay(s, now=None) -> float | None:
    """解析 webhook 的 targetTime，返回距现在多少秒； None 表示当没传。

    只认严格 14 位数字 + 能按 %Y%m%d%H%M%S 解析（闰秒/非法月日都会被 strptime
    拒掉）。格式错了当没传——直接发送，而不是报错把整条消息丢了。
    now 可注入，方便测试（真实调用用 datetime.now() 本地时间）。
    """
    v = str(s or "").strip()
    if not re.fullmatch(r"\d{14}", v):
        return None
    try:
        when = datetime.strptime(v, WEBHOOK_TIME_FMT)
    except ValueError:
        return None
    return (when - (now or datetime.now())).total_seconds()


# webhook 正文里的 [@qq号]：@ 某个人。只在投递时（工作线程）查群成员，
# 因为要调 NapCat；解析本身做成纯函数，in_group 回调可注入，方便离网测试。
WEBHOOK_AT_RE = re.compile(r"\[@(\d{5,12})\]")
# images 数组里的 [#编号]：调用站上表情包，编号即 stem。
WEBHOOK_MEME_RE = re.compile(r"^\[#(\d{1,6})\]$")


def webhook_at_segments(text: str, in_group) -> list:
    """把正文切成 OneBot 段：普通文字 text，[@qq] 命中在群里则 at 段。

    in_group(qq) 返回 True 才发 at；False 表示这人不在群里——整段 [@qq] 连同
    方括号一起丢掉，**不占位**（不留空串段、不留空格），避免发出一个「@ 了
    空气」的裸文本。没写 [@] 的正文仍是单个 text 段，行为跟以前一模一样。

    注意：QQ 号 5~12 位，避免把正文里正常的方括号数字误认成 @。
    """
    if not text:
        return []
    segs: list = []
    buf: list[str] = []
    pos = 0
    for m in WEBHOOK_AT_RE.finditer(text):
        if m.start() > pos:
            buf.append(text[pos:m.start()])
        qq = m.group(1)
        try:
            hit = bool(in_group(qq))
        except Exception:
            hit = False    # 查成员出错也当不在群里，别让一条 webhook whole 挂掉
        if hit:
            if buf:
                segs.append({"type": "text", "data": {"text": "".join(buf)}})
                buf = []
            segs.append({"type": "at", "data": {"qq": qq}})
        # 不在群里：既不输出 at，也不把 [@qq] 这几个字留在正文里
        pos = m.end()
    if pos < len(text):
        buf.append(text[pos:])
    if buf:
        segs.append({"type": "text", "data": {"text": "".join(buf)}})
    return segs


def webhook_meme_stem(src: str) -> str:
    """images 项若是 [#3114] 形式，返回 stem '3114'；否则返回空串。"""
    m = WEBHOOK_MEME_RE.match(str(src or "").strip())
    return m.group(1) if m else ""


def webhook_load_outbox(path: str) -> list:
    """读掉线缓存。坏文件/缺文件都当空队列——它的职责是「别丢消息」，
    不能反过来因为自己坏了把机器人启动拖垮。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("items") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
    except Exception:
        return []


def webhook_save_outbox(path: str, items: list) -> bool:
    """原子写缓存（同目录临时文件 + os.replace），写失败返回 False。"""
    try:
        d = os.path.dirname(os.path.abspath(path)) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".webhook_outbox.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "items": items}, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return True
    except Exception as e:
        print(f"  [webhook] 缓存写盘失败（消息可能丢）: {type(e).__name__}: {e}")
        return False


def image_url_alive(url: str) -> bool:
    """这个 URL 值不值得塞给模型。

    经验教训（用户报「@ + 图不回」）：QQ 图床的 URL 经常 **HEAD 被拒但 GET
    正常**，而且 NapCat 在容器里给的往往是它自己的内网转发地址——本机 HEAD
    不通，但 DeepSeek 那边根本不需要访问这个 URL 的话（比如图是 base64），
    或者它自己的网络能通。所以早期版本「HEAD 403 就当没发图」是错的：
    图照样要传给模型，让模型那边判断。

    这里只挡两类明显没用的：非 http(s)、超长 URL（官方文档上限 8192）。
    网络探测失败只记日志，不再决定要不要发图。缓存探活结果仅用于日志，
    不影响返回值。
    """
    if not url or not url.startswith(("http://", "https://")):
        return False
    if len(url) > 8192:
        return False
    now = time.time()
    hit = getattr(image_url_alive, "_cache", None)
    if hit is None:
        hit = image_url_alive._cache = {}
    rec = hit.get(url)
    if rec and now < rec[1]:
        return rec[0]

    alive = True                  # 默认交给模型，不因本机网络问题丢图
    try:
        req = urllib.request.Request(url, method="HEAD", headers={
            "User-Agent": "Mozilla/5.0 (memtk)",
            "Referer": "https://qq.com/"})
        with urllib.request.urlopen(req, timeout=IMG_ALIVE_TIMEOUT) as r:
            alive = 200 <= r.status < 400
    except Exception:
        # HEAD 不通不代表图死。再用带 Range 的 GET 试一次（有的图床只认 GET）。
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (memtk)",
                "Referer": "https://qq.com/", "Range": "bytes=0-1023"})
            with urllib.request.urlopen(req, timeout=IMG_ALIVE_TIMEOUT) as r:
                alive = 200 <= r.status < 400
        except Exception:
            alive = True           # 两边都不通也照发——让模型自己试
    hit[url] = (alive, now + IMG_CACHE_TTL)
    if not alive:
        print(f"  [img] URL 探测失败但照发给模型（{url[-32:]}）")
    return alive


def extract_image_urls(message) -> list[str]:
    """从 NapCat 事件里取图片 URL，只取能用的 http(s) 直链。

    base64:// 那种是 NapCat 本地文件，模型端读不到；CQ 码字符串那条路
    （Array 格式关掉时）也认，正则和 _image_of 里的是同一套。
    """
    out: list[str] = []
    if isinstance(message, str):
        for u in re.findall(r"\[CQ:image,[^\]]*url=([^,\]]+)", message):
            if u.startswith(("http://", "https://")) and u not in out:
                out.append(u)
        return out[:IMG_MAX_PER_MSG]
    for seg in message or []:
        if not isinstance(seg, dict) or seg.get("type") != "image":
            continue
        d = seg.get("data") or {}
        u = str(d.get("url") or "")
        if u.startswith(("http://", "https://")) and u not in out:
            out.append(u)
        if len(out) >= IMG_MAX_PER_MSG:
            break
    return out[:IMG_MAX_PER_MSG]


def image_mark(key: str, desc: str = "") -> str:
    """标记格式：[IMG:文件名|描述]。

    文件名在前、描述在后，用 | 分隔：取图时只认第一段，描述不参与文件读取。
    描述里不能出现 ]（会破坏正则），生成时统一替换掉。
    """
    desc = re.sub(r"[\]\[|]", " ", str(desc or "")).strip()
    return f"[IMG:{key}|{desc}]" if desc else f"[IMG:{key}]"


def strip_img_placeholder(text: str) -> str:
    """去掉纯图占位符，只留真正的文字。

    这个占位符只是流程内部的补位：没它，「一张没有文字的图」会被当空消息
    丢掉，连 @ 一起丢，用户看到的就是「@ 了不理人」。但它绝不能被模型看见——

    真实踩过：示例块是从真人发言里抽原话的，抽到「（发了一张图）」之后，
    模型把这种全角括号动作当成「这个群说话的格式」照抄，机器人自己发了一句
    「（发了一张图）」，看着像它给群里发了张图，其实什么都没发。
    """
    t = IMG_PH_ANY.sub(" ", text or "")
    return " ".join(t.split())


class VisionCache:
    """群里发的图下载到本地，再以 base64 data URL 送给模型。

    为什么不直接把 QQ 图床 URL 交给模型：那个 URL 带 rkey，几小时就 403；
    而且 DeepSeek 那边能不能访问腾讯内网地址全看运气。图下载到我们自己的
    卷上，发送时读文件编码，稳定且可追溯。

    清理策略：容量 max_mb 或年龄 max_days，哪个先到按哪个算，从最旧的删。
    只在成功写入后触发——读文件不清理，免得刚取出来就被删。
    """

    def __init__(self, directory: str, cfg=None):
        self.dir = str(directory or "")
        self.cfg = cfg
        self._last_sweep = 0.0

    def _limit_mb(self) -> int:
        try:
            return int((self.cfg.get("vision.max_mb", 1024)
                        if self.cfg else 1024) or 1024)
        except (TypeError, ValueError):
            return 1024

    def _limit_days(self) -> int:
        try:
            return int((self.cfg.get("vision.max_days", 30)
                        if self.cfg else 30) or 30)
        except (TypeError, ValueError):
            return 30

    def _files(self) -> list:
        """按 mtime 从旧到新列出缓存文件。目录不存在返回空。"""
        try:
            names = [f for f in os.listdir(self.dir)
                     if re.fullmatch(r"[0-9a-f]{40}\.(jpg|png|gif|webp)", f)]
        except OSError:
            return []
        out = []
        for n in names:
            p = os.path.join(self.dir, n)
            try:
                out.append((os.path.getmtime(p), os.path.getsize(p), p))
            except OSError:
                continue
        out.sort()
        return out

    def save(self, data: bytes, url: str = "") -> str:
        """存一张图，返回文件名（40 位 sha1 + 扩展名）。失败返回空串。"""
        if not data or len(data) < 1024 or not self.dir:
            return ""
        # 用 URL 做 hash：同一 URL 重复发只留一份（刷新 mtime 续命）。
        # 内容相同但 URL 不同的转发各自留一份，反正会按时间清。
        import hashlib
        h = hashlib.sha1((url or data[:512]).encode("utf-8", "replace")).hexdigest()
        ext = "jpg"
        if data[:8].startswith(b"\x89PNG"):
            ext = "png"
        elif data[:6] in (b"GIF87a", b"GIF89a"):
            ext = "gif"
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            ext = "webp"
        name = f"{h}.{ext}"
        path = os.path.join(self.dir, name)
        if os.path.exists(path):
            try:
                os.utime(path, None)
            except OSError:
                pass
            return name
        try:
            os.makedirs(self.dir, exist_ok=True)
            tmp = path + ".part"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except OSError as e:
            print(f"  [img] 存图失败：{type(e).__name__}: {e}")
            return ""
        # 容量超限必须立刻清理，不能等 60 秒节流——那期间可能又写进去几十张。
        # 时间超限不急，交给节流后的常规扫描。
        files = self._files()
        total = sum(x[1] for x in files)
        self.sweep(force=total > self._limit_mb() * 1024 * 1024 * 0.9)
        return name

    def load(self, name: str) -> bytes:
        if not name or not re.fullmatch(r"[0-9a-f]{40}\.(jpg|png|gif|webp)", name):
            return b""
        try:
            with open(os.path.join(self.dir, name), "rb") as f:
                return f.read()
        except OSError:
            return b""

    def sweep(self, force: bool = False) -> int:
        """按上限清理，返回删掉的文件数。

        条件：① 文件比 max_days 老；② 总大小超过 max_mb。两个都从旧往新删，
        删到同时满足为止。一轮扫完比分两轮省 IO。
        """
        now = time.time()
        if not force and now - self._last_sweep < 60:
            return 0                       # 一分钟最多扫一次，别每条消息都遍历
        self._last_sweep = now
        files = self._files()
        if not files:
            return 0
        max_bytes = self._limit_mb() * 1024 * 1024
        cutoff = now - self._limit_days() * 86400
        total = sum(x[1] for x in files)
        removed = 0
        for mtime, size, path in files:
            if mtime < cutoff or total > max_bytes:
                try:
                    os.remove(path)
                    total -= size
                    removed += 1
                except OSError:
                    pass
        if removed:
            print(f"  [img] 清理 {removed} 张旧图（>{self._limit_days()}天 或 超"
                  f" {self._limit_mb()}MB）")
        return removed

    def data_url(self, name: str) -> str:
        """读本地图，转成 DeepSeek 认识的 data: URL。空串=文件没了。"""
        import base64 as _b64
        data = self.load(name)
        if not data:
            return ""
        ext = name.rsplit(".", 1)[-1]
        mime = {"jpg": "image/jpeg", "png": "image/png",
                "gif": "image/gif", "webp": "image/webp"}.get(ext, "image/jpeg")
        return f"data:{mime};base64,{_b64.b64encode(data).decode('ascii')}"


IMG_DESCRIBE = """用一句中文描述这张图里有什么，给没看到图的人听。
只说画面内容（人、物、文字、场景），不要猜测用途、不要评价、不要解释。
20 字以内，不要引号，不要 Markdown。例如：一张游戏结算截图，显示赢了两局。"""


def describe_image(data_url: str, chat_fn, args) -> str:
    """让模型看一眼图，生成一句描述。失败返回空串（调用方降级为通用标记）。

    为什么单独调一次：描述要存进 ctx 长期用，必须是一次性生成、之后只读文字。
    如果等到下次对话再让模型「顺便回忆」，那图还得再传一遍，等于每次都付费。
    low 细节 + 20 字上限，一张约 0.03~0.05 分。
    """
    if not data_url:
        return ""
    try:
        ans = chat_fn([
            {"role": "user", "content": [
                {"type": "text", "text": IMG_DESCRIBE},
                {"type": "image_url",
                 "image_url": {"url": data_url, "detail": "low"}},
            ]},
        ], args, temperature=0.0, max_tokens=80)
    except Exception as e:
        print(f"  [img] 生成描述失败：{type(e).__name__}: {e}")
        return ""
    ans = re.sub(r"\[|\]|\||[\r\n]+", " ", str(ans or "")).strip()
    return ans[:80]


# 虚词表。二字切片里只要沾上这些字就不算「说了同一件事」——
# 「你还记得我吗」和「今天吃了吗」共享「了吗」，但那不叫相关。
_FUNC_CHARS = set("我你他她它吗呢吧啊的了是不这那就都也还说要会能有个什么怎嘛呀哦嗯")


def _bigrams(text: str) -> set[str]:
    """有意义的二字切片。没有分词器时，这是判断「两句在说同一件事」最省事的办法。

    「我说过的气泡问题」和「这个料又断丝了 气泡多」共享「气泡」；
    和「今天吃了吗」一个都不共享。纯虚词的切片先剔掉，否则「了吗」「你还」
    这种会把任意两句话连起来，等于没筛。
    """
    t = re.sub(r"[^\w\u4e00-\u9fff]", "", text or "")
    return {t[i:i + 2] for i in range(len(t) - 1)
            if not (set(t[i:i + 2]) & _FUNC_CHARS)}


def _overlap(a: set[str], text: str) -> int:
    return len(a & _bigrams(text))


def clean_reply(text: str, limit: int) -> str:
    text = text.strip()
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.M)
    # 最后一道闸：模型偶尔把纯图占位符照着念出来（「（发了一张图）」），群里
    # 看到的就是机器人声称自己发了张图，其实什么都没发。它在群里没有正当
    # 用途——机器人发图另有「（发了个表情包：…）」的写法。
    if IMG_PH_ANY.search(text):
        text = " ".join(IMG_PH_ANY.sub(" ", text).split())
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


class Bot:
    def __init__(self, a, cfg: Config):
        self.a = a
        self.cfg = cfg
        self.q: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        self.api = a.napcat_api.rstrip("/")
        self.store = None
        self.idx = None
        self.live = None
        self.nick: dict[str, str] = {}
        self.seen: dict[str, float] = {}
        self.last_reply: dict[tuple[str, str], float] = {}
        # 复读（+1）的状态：每群记「上一句是什么、连着第几次、上次复读的是哪句」。
        # 只放内存，重启就忘——复读是当下队形，不是需要跨天记住的事。
        self.echo: dict[str, dict] = {}
        # 被复读（1.26）：每群记「上次因为复读我原话而回应是什么时候」，
        # 只做冷却，不攒队形——复读我原话不需要凑次数，一次就认。
        self.mimic_last: dict[str, float] = {}
        # 机器人最近在群里发过的原话：gid → [(时间, 原文)]。
        # 只记 reply() 真正发出去的文字，表情包/webhook/私聊都不算——
        # 判断「有人复读我原话」要比对的就是这些，扫描 ctx 会被容量和
        # 「（发了个表情包：xx）」这类内部记号污染。
        self.my_lines: dict[str, deque] = {}
        self.dropped = 0
        self.persona: Persona | None = None
        self.profile: Portrait | None = None
        self.expression: Expression | None = None
        # message_id → 发信人 QQ。关系模块要靠它把「引用回复」还原成「回了谁」。
        # 只留最近 400 条，够覆盖群里的正常引用范围，又不至于常驻几万条。
        self.mid_owner: dict[str, str] = {}
        self._mid_order: deque = deque()
        # 自己发出去的消息 id → 时间。用来认「引用回复我」：QQ 里长按消息选
        # 「回复」并不会自动带上 @，只认 @ 的话「明明在回我却不理人」会一直
        # 发生，而且日志里一点痕迹都没有。
        self.my_mids: dict[str, float] = {}
        # 连发合并：还没到点发出去的回复。(gid, qq) → 这次的合并结果。
        # 群友常把一件事拆成几条短句发，收到触发就立刻回答，答的是半句话，
        # 后面的补充全被当成「新消息」忽略掉。等一小段静默再答，才答得完整。
        self.pending: dict[tuple[str, str], dict] = {}
        # 会话窗口：gid → 一轮对话。跟谁聊起来之后，他不 @ 也接着判断要不要接
        # ——真人聊天不会每条都 @。
        #
        # 键是「群」不是「群+人」：一轮对话可以有多个人。A 开的口，B、C 插进来
        # 如果跟这段说得上话，就并进同一个窗口（原来是两个各聊各的窗口，等于
        # 它在群里同时开两条线，看起来像精神分裂）。窗口什么时候结束也不看
        # 时钟，看「主要逻辑人物」多久没吭声。
        self.conv: dict[str, dict] = {}
        # 静默期：gid → 什么时候结束（时间戳）。被嫌话多/叫安静后进入，
        # 期间不主动开口（跟着聊、插话、冒泡、复读全拦），但被 @ 仍照常回。
        # 只拦「说话」，消息照常记库、进 ctx、结算白饭——醒来接得上话。
        self.quiet_until: dict[str, float] = {}
        # 群 → 这是第几轮。窗口关掉后 round 还得接着数，所以放在窗口外面。
        self._conv_round: dict[str, int] = {}
        self._reflect_count: dict[str, int] = {}   # 群号 → 距上次自我总结过了几条消息
        self.group_names: dict[str, str] = {}   # 群号 → 群名，懒加载
        self._last_idle_check = 0.0
        self._last_snack_check = 0.0   # 上次替沉默的群推白饭时间
        # 最近用过的偷吃台词（记原文，防池子被抽到重复）。池子 20 多条，
        # 留住最近 6 条就能保证短时间内不会撞车。
        self._sneak_recent: deque = deque(maxlen=6)
        self._mimic_recent: deque = deque(maxlen=5)
        # 投喂分档应对（1.27）：每个 gid 记「各档最近用过哪句」防连着重复，
        # 以及「最近几句投喂回复」给单次投喂去重用。都是当下状态，重启即忘。
        self._feed_pool_recent: dict[str, deque] = {}
        self._feed_thanks_recent: dict[str, deque] = {}
        # 同一人在窗口内投喂成功几次 → 判「又喂」档。 gid → {qq: deque(时间戳)}
        self._feed_by: dict[str, dict[str, deque]] = {}
        # 表情包：最近用过的编号（避免连着两张一样），以及每群的发送时间和计数
        self._meme_recent: deque = deque(maxlen=8)
        self._meme_hist: dict[str, list[float]] = {}          # 平时（回复/接话）
        self._meme_hist_idle: dict[str, list[float]] = {}     # 冒泡
        self._meme_hist_sneak: dict[str, list[float]] = {}    # 偷吃
        self._meme_last: dict[str, float] = {}
        # 每个群最后发出去的是哪张（编号）。被追问「这什么梗」时要用到它，
        # 不落盘：重启后那张图的上下文已经断了，记着也没意义。
        self._meme_last_sent: dict[str, str] = {}
        # 自己发的图消息 id → 编号。管理员引用那条回「屏蔽」时，唯一能定位
        # 到「是哪张」的线索；QQ 的引用段里只有 message_id。
        self._meme_of_mid: dict[str, str] = {}
        # 被拉黑的编号（落盘，重启还在）。图片本身不删：万一是误判，
        # 解除屏蔽就能立刻恢复，不用重新下载。
        self._blocked: set[str] = set()
        self._load_blocked()
        # 线上更新：正在跑吗、这次从站上补进来几张
        self._meme_refreshing = False
        # webhook 掉线缓存：发不出去的消息落盘排队，NapCat 恢复后按先后补发。
        # 只在 worker 线程碰（跟 sqlite 一个规矩），HTTP 线程只入队事件。
        self._wh_outbox_path = webhook_outbox_path(cfg.path)
        self._wh_log_path = webhook_log_path(cfg.path)
        self._wh_outbox: list[dict] = []
        self._wh_replay_at = 0.0        # 下次允许补发一条的时刻（节流）
        self._load_webhook_outbox()
        # 今日菜价：拉回来的作物表与时间。RSS 是「越线提醒」流水，变化不快，
        # 10 分钟缓存足够，也免得群里连点几次就把站上打一顿。
        self._veg_raw: str = ""
        self._veg_at = 0.0
        self._veg_err = ""
        # 自定义图：词 → 图片文件。索引在 /data/custom/index.json 里，
        # 管理号加删之后立刻写盘，重启还在。加载失败不拦启动（当空的用）。
        self.custom = None
        self._custom_at: dict[str, float] = {}      # (群,词) → 上次发图时刻
        # 读图缓存：群里发的图落到 /data/vision，按容量/天数清理。
        # 只建对象不建目录——真收到图时才 mkdir，免得空目录跟着备份跑。
        self.vision = VisionCache(self.vision_dir(), self.cfg)
        self._load_custom()
        self._meme_extra_n = 0
        self.reload_meme_catalog()
        # 库里有没有向量、上次整理记忆是什么时候。前者决定要不要为每句话
        # 多付一次 embeddings 调用，后者决定要不要跑衰减清理。
        # 运行状态：给 /health 和看门狗用。这几项存在的唯一目的，是让
        # 「进程还在、对话停了」这种状态一眼看得出是哪一层断了。
        self.boot_ok = False
        self.started_at = time.time()
        self.t_evt = 0.0          # 最后一条事件进队列的时刻
        self.t_handle = 0.0       # 最后一条事件处理完的时刻
        self.t_reply = 0.0        # 最后一次成功发出去的时刻
        self.err_n = 0            # 累计处理异常条数
        self.loop_n = 0           # 工作线程跑过多少轮（看它到底在不在转）
        self.revives = 0          # 被看门狗救活过几次
        self.stopping = False     # 正常退出中，看门狗别再复活它
        self._vec_ready = False
        self._last_consolidate = 0.0
        # 管理命令：所有 DB 访问都在 worker 线程，所以 stats 用回调而不是提前查
        self.admin = Admin(cfg, cfg.path, stats=self.stats,
                           on_record=self.set_record_enabled, dry_run=a.dry_run,
                           self_id=a.self_id, on_llm=self.refresh_llm,
                           persona=self.persona_summary,
                           profiles=lambda: self.profile,
                           expressions=lambda: self.expression,
                           on_learn=self.teach_expression,
                           resolver=self.resolve_name,
                           nicks=self.nick_history,
                           meme_info=self.meme_stats,
                           meme_story=self.meme_story,
                           meme_refresh=self.update_meme_catalog,
                           speak_stats=self.speak_stats,
                           custom_info=self.custom_stats,
                           custom_add=self.custom_add,
                           custom_del=self.custom_del,
                           custom_keys=self.custom_keys,
                           custom_undo=self.custom_undo,
                           msg_image=self.fetch_msg_image,
                           on_bill=self.bill_summary,
                           on_update=self.request_update,
                           on_version=self.version_summary,
                           on_webhook_queue=self.webhook_outbox_status,
                           on_webhook_clear=self.webhook_outbox_clear)
        self.llm_args = types.SimpleNamespace(
            base_url=None, api_key=None, model=None, embed_model=None)
        self.llm_conf = {}          # refresh_llm() 的解析结果，含每项来源
        self.refresh_llm()

    def persona_summary(self, gid: str) -> str:
        """给 #状态 用：这个群的白饭和心情（带情绪坐标）。"""
        if not self.persona:
            return "（还没开起来）"
        return self.persona.status_text(gid)

    def teach_expression(self, gid: str, samples: int, batch: int,
                         dry_run: bool = False) -> dict:
        """#表达 学：采样 + 调模型，同步跑完再回话。

        为什么不开线程：expression 的 sqlite 连接是 worker 线程建的，换线程
        用会抛 ProgrammingError；重开一条连接又要自己管锁和 WAL 竞争。而这条
        命令是管理号在私聊主动点的，等二三十秒换掉一整类并发问题，划算。

        代价得说清：这几批调用期间群消息在队列里排队，回复会晚到。所以默认
        只采 120 条（2 批），一次别学太多。
        """
        if not self.expression:
            return {"error": "表达模块没开（expression.enabled=false 或 profiles.db 打不开）"}
        if not self.store:
            return {"error": "记忆库没打开"}
        # 一分钟内不许重入：这条命令一次几毛钱，手抖连点两下就是两份。
        # 失败不锁——配错 key 的人改完要能立刻重试。
        now = time.time()
        last = getattr(self, "_last_learn", 0.0)
        if last and now - last < 60:
            return {"error": f"上一次学是 {int(now - last)} 秒前，"
                             f"等满一分钟再点（每学一次都真花钱）"}
        self._last_learn = now
        t0 = time.time()
        n = int(samples or 120)
        print(f"  [expression] 开始学：gid={gid} / 样本 {n} 条 / batch={batch}")
        with BILL.mark(gid, "learn"):
            r = expr_teach(self.expression, self.store.conn, self.cfg, gid,
                           M.chat, self.llm_args, n, int(batch or 60), bool(dry_run))
        if isinstance(r, dict) and r.get("error"):
            self._last_learn = 0.0
        print(f"  [expression] 学完（{time.time() - t0:.1f}s）：{r}")
        return r

    def refresh_llm(self) -> dict:
        """按配置解析模型接口参数，塞进 llm_args。

        每次配置变动（启动、热更新、#设置）都要调一次：llm_args 是启动时
        拷出来的一份，不重算的话 QQ 里改了 key 也还是用旧的，直到重启。

        llm_args 只传参数、不传来源；来源单独放在 self.llm_conf 里给日志和
        #状态 用——把来源塞进 args 会让 memory._cfg 的 getattr 拿到怪东西。
        """
        c = self.cfg.llm()
        self.llm_conf = c
        self.llm_args = types.SimpleNamespace(
            base_url=c["base_url"], api_key=c["api_key"],
            model=c["model"], embed_model=c.get("embed_model") or None,
            # 账单：memory.chat 从这两个字段取库和单价。db 跟主库放一起，
            # 配置对象传引用（热更新改价后下一次调用就按新价记）。
            bill_db=self.a.db if self.cfg.get("billing.enabled", True) else "",
            bill_cfg=self.cfg,
        )
        # 在 QQ 里 `#设置 向量 xxx` 之后要立刻知道库里有不有向量，否则新配的
        # 模型要等重启才生效，而重启恰恰是用户想避免的事。__init__ 里还没
        # store，用 getattr 兜一下。
        if getattr(self, "store", None):
            try:
                self._vec_ready = bool(self.store.conn.execute(
                    "SELECT 1 FROM memories WHERE embed IS NOT NULL LIMIT 1").fetchone())
            except Exception:
                self._vec_ready = False
        return c

    # ── token 账单（给 #账单 用）──
    def bill_summary(self, days: float = 0, gid: str | None = None,
                     t0: float | None = None, t1: float | None = None,
                     hours: tuple[int, int] | None = None) -> dict:
        s = BILL.summary(self.a.db, days=days, gid=gid, t0=t0, t1=t1, hours=hours)
        # 官方余额对账：余额是账户级的，不按群/时段筛。基线取查询区间起点，
        # 这样「实扣」和上面的本地估算才是同一段时间。
        if self.cfg.get("billing.balance_check", True):
            base = t0 if t0 is not None else (time.time() - days * 86400 if days > 0 else None)
            conf = getattr(self, "llm_conf", None) or {}
            s["balance"] = BILL.reconcile(
                self.a.db, t0=base,
                base_url=conf.get("base_url", ""), api_key=conf.get("api_key", ""),
                cfg=self.cfg)
        return s

    # ── 服务器更新（私聊 #更新，文件信箱）──
    def request_update(self, qq: str) -> str:
        """只往 /data 写信箱文件，不碰宿主机。真正的执行在计划任务里。"""
        try:
            r = UBRIDGE.request(qq)
        except Exception as e:
            print(f"[update] 写请求失败：{type(e).__name__}: {e}")
            return "更新请求写不进去，检查 /data 权限。"
        return r.get("message") or "更新请求已记下，完成后私聊回你。"

    def report_update_result(self):
        """每轮开头检查：更新完成/失败的结果私聊回发起号，且只回一次。
        放在 pre_steps 里而不是单独起线程：worker 是唯一碰 DB 和发信的地方，
        更新重建容器后新进程的 worker 也会跑到这一步，天然覆盖「重启后回报」。"""
        try:
            r = UBRIDGE.take_result()
        except Exception as e:
            print(f"[update] 读结果失败：{type(e).__name__}: {e}")
            return
        if not r:
            return
        qq = r.get("qq") or ""
        if not qq:
            # 自动触发没有发起号：回落到管理号（配置里的第一个）。
            # 只发一个，避免自动更新把所有管理号都打扰一遍。
            admins = self.cfg.admins() or []
            qq = str(admins[0]) if admins else ""
        if not qq:
            print("[update] 结果里没有收件号，配置里也没有管理号，跳过回报")
            return
        try:
            self.send_private(qq, r.get("summary") or "更新已结束")
            print(f"[update] 已把更新结果私聊给 {qq}（{r.get('id')}）")
        except Exception as e:
            print(f"[update] 回报私聊失败：{type(e).__name__}: {e}")

    # ── 版本与更新记录（私聊 #版本）──
    def version_summary(self) -> str:
        """当前版本 + 最近几次更新的新功能简介。

        功能简介来自随包发布的 release_notes.json；什么时候真的部署成功/
        失败来自桥接模块写的 update_history.json。两个按版本号对上：没有说明
        的版本显示「（无简介）」，没有部署记录的版本只显示日期不改成败。
        """
        cur = read_version()
        lines = [f"大肥鱼 · 当前版本 {cur}"]
        try:
            notes = UBRIDGE.read_release_notes(5)
        except Exception as e:
            notes = []
            print(f"[version] 读版本简介失败：{type(e).__name__}: {e}")
        try:
            hist = UBRIDGE.read_history(20)
        except Exception as e:
            hist = []
            print(f"[version] 读更新历史失败：{type(e).__name__}: {e}")

        # 某个版本最近一次部署的成败和时间；版本说明里只标最新版本的状态。
        latest = {}
        for h in hist:
            v = str(h.get("to") or "").strip()
            if v and v not in latest:
                latest[v] = h

        if not notes and not hist:
            lines.append("最近更新：还没有记录（更新一次后就有）")
        else:
            lines.append("最近版本（新→旧）：")
            shown = set()
            for n in notes:
                v = n["v"]
                shown.add(v)
                h = latest.get(v)
                seg = f"  {v}"
                if n["date"]:
                    seg += f" · {n['date']}"
                if h is not None:
                    seg += " · 更新成功" if h.get("ok") else " · 更新失败"
                lines.append(seg)
                title = n["title"]
                if title:
                    lines.append(f"    {title}")
                brief = n["brief"] or "（无简介）"
                # 一条 QQ 消息别太长，简介按句读截断到 60 字
                lines.append(f"    {brief[:60]}")
            # 有部署记录但没写简介的版本（历史版本/临时包），照样列出来
            for h in hist:
                v = str(h.get("to") or "").strip()
                if not v or v in shown:
                    continue
                try:
                    stamp = time.strftime("%m-%d %H:%M", time.localtime(float(h.get("at") or 0)))
                except Exception:
                    stamp = "?"
                lines.append(f"  {v} · {stamp} · {'更新成功' if h.get('ok') else '更新失败'}")
                lines.append("    （无简介）")
                shown.add(v)
                if len(shown) >= 5:
                    break
        lines.append("（#版本 只看记录，不会触发更新）")
        return "\n".join(lines)

    # ── 运行时状态（给 #状态 用）──
    def stats(self) -> dict:
        d = {"db": self.a.db, "scope": self.a.scope, "config": self.cfg.path,
             "mem": None, "members": None, "live": None, "live_seg": None, "tz": None}
        if self.store:
            try:
                d["mem"] = self.store.conn.execute(
                    "SELECT COUNT(*) c FROM memories").fetchone()["c"]
            except Exception:
                pass
        if self.idx:
            try:
                d["members"] = self.idx.conn.execute(
                    "SELECT COUNT(*) c FROM members").fetchone()["c"]
            except Exception:
                pass
            try:
                d["live"] = self.idx.conn.execute(
                    "SELECT COUNT(*) c FROM live_chunks").fetchone()["c"]
                d["live_seg"] = self.idx.conn.execute(
                    "SELECT COUNT(*) c FROM live_sessions").fetchone()["c"]
            except Exception:
                pass
        d["live_on"] = bool(self.live and self.live.enabled)
        try:
            from qq_live import TZ_OFFSET_H
            d["tz"] = TZ_OFFSET_H
        except Exception:
            pass
        return d

    def set_record_enabled(self, on: bool):
        """#记录 开/关 之后让回写器立刻跟上，不用重启进程。"""
        if self.live:
            self.live.enabled = bool(on)

    # ── 生命周期 ──
    def record_on(self) -> bool:
        """是否回写记忆库。

        三个来源的优先级：--no-record（临时只读）> 配置文件里的 record.enabled
        > dry-run 默认不写。管理命令改的是配置文件那一项，所以运行中开关走的是
        set_record_enabled()，而不是这里。
        """
        if self.a.no_record:
            return False
        if not self.cfg.get("record.enabled"):
            return False
        return (not self.a.dry_run) or self.a.record

    def boot(self):
        """打开库、建实时回写器。worker 与 simulate 共用。"""
        # 启动第一行就打版本：更新脚本靠这行确认新代码真的换上了，
        # 而不是「重启了但跑的还是旧文件」这种最难查的情况
        print(f"[ver] memtk {read_version()}")
        self.store = M.Store(self.a.db)
        self.idx = QQIndex(self.a.index or (self.a.db + ".members.db"))
        for r in self.idx.conn.execute("SELECT uid, nick_last FROM members"):
            self.nick[r["uid"]] = r["nick_last"] or ""
        self.live = LiveWriter(
            self.store, self.idx, self.a.scope,
            self_qq=self.a.self_id, enabled=self.record_on())
        # 角色状态跟配置文件放一起：备份、迁移都只有一个目录
        cdir = os.path.dirname(os.path.abspath(self.cfg.path)) or "."
        self.persona = Persona(os.path.join(cdir, "persona_state.json"), self.cfg)
        # 画像库跟状态文件放同一个目录：备份和迁移都只需要搬一个 /data
        self.profile = Portrait(os.path.join(cdir, "profiles.db"), self.cfg,
                                self_qq=self.a.self_id)
        # 表达和画像共用 profiles.db（同一个文件、两个连接）。它只在回复时读，
        # 写入全部发生在命令行的 learn 里，所以不会和画像的批量提交打架。
        self.expression = Expression(os.path.join(cdir, "profiles.db"), self.cfg)
        # 启动时还不知道有哪些群，这里只报开关和路径；按群的统计在 #状态 里看
        if self.profile.enabled:
            self_feat = "关" if not self.cfg.get("portrait.self_enabled") else "开"
            print(f"[portrait] 开｜自我认知 {self_feat}｜库 {os.path.join(cdir, 'profiles.db')}"
                  if self.cfg.get("portrait.inject", True)
                  else f"[portrait] 只记录不注入｜库 {os.path.join(cdir, 'profiles.db')}")
        else:
            print("[portrait] 关（portrait.enabled=false 或库打不开）")
        print(f"[ready] 记忆库 {self.a.db}｜成员 {len(self.nick)} 个｜scope={self.a.scope}")
        # 向量检索是否真的可用：配了模型还不够，库里得有向量。没有就明确说
        # 「配了但没回填」，否则用户会以为是检索算法坏了。
        em = (self.llm_conf or {}).get("embed_model") or ""
        try:
            has_v = self.store.conn.execute(
                "SELECT 1 FROM memories WHERE embed IS NOT NULL LIMIT 1").fetchone()
            self._vec_ready = bool(has_v)
        except Exception:
            self._vec_ready = False
        if em and not self._vec_ready:
            print(f"[search] 已配向量模型 {em}，但库里还没有向量——先跑 "
                  f"backfill.py --embed-only，在此之前走纯词法")
        elif em:
            print(f"[search] 向量检索开｜模型 {em}")
        else:
            print("[search] 纯词法检索（llm.embed_model 留空即此模式）")
        print(f"[persona] 状态文件 {self.persona.path}")
        print(f"[config] {self.cfg.summary()}")
        print(f"[config] 文件 {self.cfg.path}（直接改它会自动生效，不用重启）")
        c = self.refresh_llm()
        src = c.get("source") or {}
        print(f"[llm] 接口 {c['base_url']}（{src.get('base_url', '?')}）"
              f"｜模型 {c['model']}（{src.get('model', '?')}）"
              f"｜key {mask_key(c['api_key'])}（{src.get('api_key', '?')}）")
        if not c["api_key"]:
            print("[llm] 没有可用的 key：提问会失败。"
                  "私聊机器人发「#设置 key sk-xxx」，或配 MEMKIT_API_KEY")
        if not self.cfg.admins():
            print("[config] 没设管理号：所有设置命令都会静默。"
                  "在配置文件里填 admins，或用 --admin-qq 首次生成")
        elif str(self.a.self_id) in self.cfg.admins():
            # 这是个很容易踩的坑：机器人号自己发的消息在 handle 开头就被
            # 「qq == self_id」过滤掉了，所以拿它当管理号等于永远收不到命令
            print(f"[config] 注意：管理号里有机器人自己的号（{self.a.self_id}）。"
                  f"这个号发出的消息在入口就被当成机器人自己过滤掉，"
                  f"设置命令永远收不到——请换成你自己的另一个 QQ 号。")
        if not self.cfg.groups():
            if self.cfg.listen_only():
                print("[config] 没有会说话的群：只听群里只记录、不发言")
            else:
                print("[config] 没设生效的群：机器人不会响应任何群，也不会记录消息")
        print(f"[{self.live.stats()}]")
        if self.live.self_uid:
            print(f"[live] 机器人身份 {self.a.self_id} → uid {self.live.self_uid}"
                  f"（{self.live.self_nick}）")
        if not self.live.enabled:
            print("[live] 回写已关闭：只读历史，新消息不入库")
        return self.live.enabled

    def pre_steps(self) -> int:
        """工作线程每轮开头那几步，逐个兜住异常。

        这几步原来裸奔在 while 里：_flush_pending 走的就是「答话」那条路，
        它抛一次异常，线程就没了，而进程、端口、healthcheck 全都正常——
        群里表现为「一直不回话」，日志里只有一行 threading 的 traceback。
        现在一步失败只丢这一轮，返回这轮失败了几步。
        """
        failed = 0
        for step, fn in (("更新回报", self.report_update_result),
                         ("热更新", self.maybe_reload),
                         ("记忆整理", self.maybe_consolidate),
                         ("补发连发", self._flush_pending),
                         ("webhook补发", self.flush_webhook_outbox),
                         ("白饭自愈", self.maybe_snack)):
            try:
                fn()
            except Exception as e:
                failed += 1
                self.err_n += 1
                print(f"[err] {step} 失败（不影响继续）：{type(e).__name__}: {e}")
        return failed

    def worker(self):
        """所有 DB / 模型调用只发生在这个线程里。

        这个线程一死，表现是「进程还在、群里不说话了」：HTTP 端口还开着、
        /health 还回 200，但没有任何人消费队列。所以这里有两道保险：
          · boot 失败也要把原因打全（原来只 catch ScopeError，其他异常静默
            带走线程，日志里只有一行 threading 的 traceback）；
          · 循环顶部那几步（热更新/整理/补发/自愈）也各自兜住——它们原来
            裸露在外，一个配置读错就能让整条对话链停摆。
        """
        try:
            self.boot()
            self.boot_ok = True
        except ScopeError as e:
            print(f"[fatal] {e}")
            return
        except Exception as e:
            import traceback
            print(f"[fatal] 启动失败，工作线程退出：{type(e).__name__}: {e}")
            traceback.print_exc()
            return
        while True:
            self.loop_n += 1
            self.pre_steps()
            try:
                ev = self.q.get(timeout=self._wait_timeout())
            except queue.Empty:
                # 空闲时也每 2 秒醒一次，改完文件静置也能生效
                try:
                    self.maybe_idle()
                except Exception as e:
                    self.err_n += 1
                    print(f"[err] 空闲任务失败（不影响继续）：{type(e).__name__}: {e}")
                continue
            if ev is None:
                break
            self.t_evt = time.time()
            try:
                self.handle(ev)
            except Exception as e:
                self.err_n += 1
                print(f"[err] 处理事件失败: {type(e).__name__}: {e}")
            self.t_handle = time.time()
            # 处理完一条也要看一眼：合并槽可能在他打字的时候已经到期了。
            # 只在队列空转时看的话，前面堵着消息就永远轮不到它。
            self._flush_pending()
        if self.live:
            self.live.flush()
            # 在本线程里刷一次统计缓存：主线程退出时要打 [stat]，而它不能再用
            # 这个线程创建的 sqlite 连接（会抛 ProgrammingError）
            self.live.stats()
        if self.persona:
            self.persona.flush()

    def _wait_timeout(self) -> float:
        """下一轮最多等多久再醒。

        原来写死 2.0：合并槽到期了也要等满两秒才被看见，静默 2 秒 + 空转 2 秒
        = 用户体感「它想了四秒」。改成贴着最近的到期时间醒，精度就够了。
        """
        now = time.time()
        wait = 2.0
        for p in self.pending.values():
            wait = min(wait, (p["deadline"] or 0) - now,
                       (p["first_ts"] + self._max_wait()) - now)
        return max(0.2, min(2.0, wait))

    # ── 连发合并：先别急着答半句话 ────────────────────────
    def _max_wait(self) -> float:
        return float(self.cfg.get("merge.max_wait_s", 6.0) or 0)

    def _looks_done(self, text: str) -> bool:
        """一眼就看得出「这是一整句话」。

        两个条件任一成立：够长，或者结尾是句末标点。
        只用来给「被 @」开绿灯——单条 @ 立刻回，是机器人最该保住的即时感；
        等到 2 秒才吭声，用户体感上就是「它卡了」。
        """
        t = (text or "").strip()
        fast = int(self.cfg.get("merge.fast_len", 20) or 0)
        if fast > 0 and len(t) >= fast:
            return True
        return len(t) >= 6 and bool(BURST_END.search(t))

    def _pending_has(self, gid: str, exclude: str = "") -> bool:
        """这个群有没有别人正在连发。

        有的话，主动接话和复读一律让路——不然人家话还没说完，
        它先插一句或者跟着复读一句，「等他说完」这个功能就白做了。

        exclude 排掉自己：同一个人连发是并进自己的槽，走的是另一条分支，
        不该被这道闸挡掉。
        """
        gid, exclude = str(gid), str(exclude)
        return any(k[0] == gid and k[1] != exclude for k in self.pending)

    def _pending_add(self, gid: str, qq: str, nick: str, text: str, ts: float,
                     mode: str, reply_id: str = "",
                     wrote_mid: str | None = None) -> None:
        """把一次「要发言」的意图挂起来，到点再发。

        mode 有优先级：reply（被 @）> follow（会话窗口）> chatter（自己插话）。
        同一个人先被抽中插话、紧接着又 @ 了它，这次就该按「被叫」处理——
        合并的是同一件事，不该发两句。
        """
        # 关掉合并、或者这条一眼就是整句的「被 @」，直接发
        if (not self.cfg.get("merge.enabled", True)
                or (mode == "reply" and self._looks_done(text))):
            self._dispatch({"gid": gid, "qq": qq, "nick": nick,
                            "texts": [text], "tss": [ts],
                            "first_ts": ts, "last_ts": ts, "mode": mode,
                            "reply_id": reply_id, "wrote_mid": wrote_mid,
                            "deadline": ts})
            return

        key = (str(gid), str(qq))
        p = self.pending.get(key)
        quiet = float(self.cfg.get("merge.quiet_s", 2.0) or 0)
        # 隔太久的不算同一件事。合并槽到期后如果 worker 正卡在一次模型调用里
        # （10 秒很正常），期间来的消息会直接并进旧槽，于是「八秒前那句」和
        # 「现在这句」被当成一段话回答。按时间差把旧的先发掉，再开新槽。
        if p is not None and ts - float(p["last_ts"]) > max(quiet, 0.5):
            self.pending.pop(key, None)
            try:
                self._dispatch(p)
            except Exception as e:
                print(f"[err] 旧合并槽派发失败: {type(e).__name__}: {e}")
            p = None
        if p is None:
            p = {"gid": gid, "qq": qq, "nick": nick, "texts": [], "tss": [],
                 "first_ts": ts, "last_ts": ts, "mode": mode,
                 "reply_id": "", "wrote_mid": wrote_mid, "deadline": ts}
            self.pending[key] = p
        elif _MODE_RANK.get(mode, 0) > _MODE_RANK.get(p["mode"], 0):
            p["mode"] = mode
        if text:
            p["texts"].append(text)
            p["tss"].append(ts)
        p["last_ts"] = ts
        if reply_id:
            p["reply_id"] = reply_id
        if wrote_mid and not p.get("wrote_mid"):
            p["wrote_mid"] = wrote_mid
        p["deadline"] = ts + quiet
        if len(p["texts"]) > 1:
            print(f"  [merge] {qq} 又补了一句，再等 {quiet:g}s（共 {len(p['texts'])} 条）")

    def _flush_pending(self, now: float | None = None) -> None:
        """到点的合并槽发出去。

        两个到期条件取先到者：静默够久（人明显说完了），或者从第一句起
        已经等满 max_wait_s（有人在一直打字，不能永远不开口）。
        """
        if not self.pending:
            return
        now = time.time() if now is None else now
        mw = self._max_wait()
        due = [k for k, p in self.pending.items()
               if now >= float(p.get("deadline") or 0)
               or now - float(p["first_ts"]) >= mw]
        for k in sorted(due, key=lambda x: self.pending[x]["first_ts"]):
            p = self.pending.pop(k, None)
            if not p:
                continue
            try:
                self._dispatch(p)
            except Exception as e:
                print(f"[err] 合并槽派发失败: {type(e).__name__}: {e}")

    def _dispatch(self, p: dict) -> None:
        """把合并好的一条（或一组）真正发出去。"""
        text = "\n".join(t for t in p["texts"] if t).strip()
        if not text:
            return
        gid, qq, mode = p["gid"], p["qq"], p["mode"]
        n = len([t for t in p["texts"] if t])
        if n > 1:
            print(f"  [merge] 合并 {n} 条一起看（{len(text)} 字）")
        now = time.time()

        # 冷却只挡「被叫」。合并本身已经消化了连发，再被 8 秒挡一次就太钝了。
        if mode == "reply":
            cooldown = float(self.cfg.get("reply.cooldown", 8.0) or 0.0)
            gap = now - self.last_reply.get((gid, qq), 0.0)
            if gap < cooldown:
                print(f"  [skip] {qq} 冷却中（{gap:.1f}s < {cooldown:g}s）")
                return

        skip = set(p["tss"])
        if mode in ("chatter", "follow", "join"):
            ok, why = (self.persona.follow_allowed(gid, now) if mode != "chatter"
                       else self.persona.chatter_allowed(gid, now))
            if not ok:
                print(f"  [{mode}] 不接：{why}")
                return
            ctx = (self.persona.context_text(gid, 10, skip_ts=skip)
                   or "（还没聊起来）")
            if mode == "join":
                # 插话判定过了才进窗口：没判过就不算「这一轮的人」，
                # 后面他再不 @ 说话时会再被判一次，不会因为一次没接就永久放行。
                #
                # 例外：冒泡刚开的「等人来」窗口。那句是机器人主动喊「有人在
                # 吗」，第一条接话的人就是被邀请来的，不是硬插进别人的话题——
                # 再问「跟当前话题相关吗」等于自己把关上的门焊死（实测：有人
                # 发张图，模型判「不相关」，窗口 3 分钟后「参与 -」自己关了）。
                w_now = self.conv.get(gid) or {}
                invited = (bool(w_now.get("await_first"))
                           and not (w_now.get("members") or {}))
                if invited:
                    ok = True
                else:
                    ok = self._judge_join(gid, qq, p["nick"], text, ctx)
            elif mode == "follow":
                ok = self._judge_follow(gid, qq, p["nick"], text, ctx)
            elif self.cfg.get("chatter.judge"):
                ok = self.judge_chatter(gid, p["nick"], text)
            else:
                ok = True
            if not ok:
                return
            # 判定通过才占额度。判不过却把额度吃掉，等于「越犹豫越说不出话」。
            # join 算窗口回复，共用 follow 那一份额度：它本来就是同一轮对话，
            # 另开一份只会让「一小时 12 条」变成 24 条。
            if mode in ("follow", "join"):
                self.persona.note_follow(gid, now)
            else:
                self.persona.note_chatter(gid, now)

        sent = self.answer(gid, qq, p["nick"], text, p.get("reply_id") or "",
                           mode, 0.0, p.get("wrote_mid"), ctx_skip=skip)
        if not sent:
            return
        # 静默的触发在 answer() 的成功出口里（模型空回 / 发送失败 / dry-run
        # 都不该触发），这里只管窗口与冷却。
        # 冷却只在「被叫」这条路上记。原来所有发言都记，于是它刚接了一句话，
        # 那人紧接着 @ 它，就被 8 秒冷却挡回去——现场看是「@ 了不理人」。
        if mode == "reply":
            self.last_reply[(gid, qq)] = time.time()
            # 被叫成功 → 开窗。带上原话和 at_me 标记：当前正聊着别人时，
            # 这句 @ 得先判一下是不是同一件事（见 _conv_open）。
            self._conv_open(gid, qq, nick=p["nick"], text=text, at_me=True)
        elif mode in ("follow", "join"):
            self._conv_open(gid, qq, counted=True, nick=p["nick"])
        elif mode == "chatter":
            # 1.19.2：插话也开窗接着聊。窗口带 kind="chatter" 标记，
            # 失效走 chatwin 组（默认全局一半），不拖累被 @ / 冒泡的窗口。
            # counted 不传：机器人自己接的这句不算「连回」额度。
            self._conv_open(gid, qq, nick=p["nick"], from_chatter=True)

    # ── 会话窗口：一轮对话一个窗口，可以是多人的 ──────────
    def _win_cfg(self, w: dict, key: str, default) -> float:
        """读窗口失效参数：插话开的窗走 chatwin 组（更快散场），其余走 follow。

        插话只是路过接一句，不该像被 @ 认真聊那样赖 60 分钟；但直接把
        follow 的默认值改小会连带把被 @ / 冒泡的窗也缩短。所以给插话窗
        打 kind="chatter" 标记，这里按标记选组，两不干扰。
        """
        grp = "chatwin" if str((w or {}).get("kind") or "") == "chatter" else "follow"
        return float(self.cfg.get(f"{grp}.{key}", self.cfg.get(f"follow.{key}", default)) or 0)

    def _conv_get(self, gid: str, now: float | None = None,
                  speaker: str | None = None) -> dict | None:
        """取当前这一轮对话，顺手清理已经该散场的。

        收尾的判断顺序很要紧，不能一上来就关：

          1. 主人物 `lead_idle_s` 秒没吭声 → **先看有没有人接上话头**。
             U2 连说十句、开窗那位一直不吭声，这就是换人不是散场——主人物
             本来就是「谁在主导」的意思，主导权变了就该跟着变。只有整轮
             没一个人还在说话，才算这段真的完了。
          2. 整轮活了 `life_max_min` 分钟 → 兜底。防的是主人物被反复换人
             导致窗口永远关不掉。

        `speaker` 是「现在正要说话的那个人」。必须在判超时**之前**把他记成
        刚开过口：last_lead / 成员 last 是判断窗口死活的唯一依据，晚一步就会
        把「他这条消息刚进来」看成一屋子人都不吭声，窗口当场关掉重开。日志上
        的表现是同一个人聊着聊着被切成第 2 轮、第 3 轮，成员和 replied 全清零。
        """
        if not self.cfg.get("follow.enabled", True):
            return None
        now = time.time() if now is None else now
        gid = str(gid)
        w = self.conv.get(gid)
        if not w:
            return None
        if speaker:
            sp = str(speaker)
            if sp in (w.get("members") or {}):
                w["members"][sp]["last"] = now
            if str(w.get("lead") or "") == sp:
                w["last_lead"] = now
        # 冒泡开窗后还没有人接话：这是一段「等人来」的窗口，不是冷场。
        # lead 为空就是最常见的情况，但也可能 lead 还挂着机器人号（见
        # _conv_open 的 from_idle 分支），两种都按等待态处理。
        waiting = bool(w.get("await_first")) and not any(
            q != str(self.a.self_id) for q in (w.get("members") or {}))
        if waiting:
            limit = float(self.cfg.get("follow.idle_window_s", 1800) or 0)
            if limit > 0 and now - float(w.get("started") or now) > limit:
                self._conv_close(gid, f"冒泡后 {int(limit / 60)} 分钟没人接话")
                return None
            # 还没人来，别的超时规则都不适用——交回下面正常判定也不该动它。
            return w
        idle = self._win_cfg(w, "lead_idle_s", 60)
        lead_last = float(w.get("last_lead") or w.get("last") or 0)
        if idle > 0 and now - lead_last > idle:
            alt = self._conv_most_active(w, now, idle, exclude=str(w.get("lead") or ""))
            if not alt:
                self._conv_close(gid, f"主人物 {w.get('lead')} 有 "
                                      f"{int(now - lead_last)} 秒没吭声，也没人接着说")
                return None
            old = w.get("lead")
            w["lead"] = alt
            w["last_lead"] = float((w.get("members") or {}).get(alt, {}).get("last") or now)
            # 换人之后模型那套节流要作废，不然下一轮它可能又判回那个已经沉默的人
            w["lead_key"] = None
            print(f"  [follow] 主人物换人：{old} 沉默了 {int(now - lead_last)} 秒，"
                  f"{alt} 在接着说")
            if now - float(w["last_lead"]) > idle:
                self._conv_close(gid, f"换了人也没人接着说")
                return None
        cap = self._win_cfg(w, "life_max_min", 60) * 60
        if cap > 0 and now - float(w.get("started") or now) > cap:
            self._conv_close(gid, f"这一轮已经聊了 {int(cap / 60)} 分钟")
            return None
        return w

    def _conv_close(self, gid: str, why: str = "") -> dict | None:
        gid = str(gid)
        w = self.conv.pop(gid, None)
        if w:
            who = "、".join(str(x) for x in (w.get("members") or {}) if x)
            print(f"  [follow] 窗口关闭（{why}）｜本轮回了 {w.get('replied', 0)} 条"
                  f"｜参与 {who or '-'}")
        return w

    def _conv_open(self, gid: str, qq: str, now: float | None = None,
                   counted: bool = False, nick: str = "",
                   text: str = "", at_me: bool = False,
                   from_idle: bool = False, from_chatter: bool = False) -> None:
        """开窗 / 续期 / 加人。counted=True 表示这是一次「跟聊」的回复。

        已经有一轮开着就并进去，不新开——不然 A 被 @ 一次开一个，B 被 @ 一次
        再开一个，同一个群里两段对话各回各的，接起话来必然串。

        但这里必须走 `_conv_get` 而不是直接读 `self.conv`：窗口没人说话时不会
        主动清理，dict 里可以躺一整晚。直接读就等于把那段早就散了的话当成
        还在聊，接着用它的 replied 计数、started 时间和一屋子老成员——新的一轮
        刚开张就带着上一轮的欠账，最典型的表现是「@ 完刚聊一句，窗口就撞
        life_max_min 散场」。取的时候顺手判死，才是对的。

        被 @ 进来的（at_me）多一道关：正跟别人聊着、而他不是这一轮的人时，
        先判这句跟当前话题有没有关联。接得上就并进来一起聊，接不上才关掉
        这段另开一段。一律并会让 A 的话头被 B 一句无关的 @ 顶掉；一律另开
        则是同一件事两个人轮流 @，一晚上能开出七八段，成员和 reply 计数全
        被切碎。

        但只在**这一轮已经聊了 `follow.join_min_reply` 条（默认 5）之后**才判：
        刚聊两句的短对话没什么好维护的，直接并进去更自然，也省一次调用；
        聊深了才值得为「不被打断」花这个钱。
        """
        if not self.cfg.get("follow.enabled", True):
            return
        now = time.time() if now is None else now
        gid, qq = str(gid), str(qq)
        w = self._conv_get(gid, now, speaker=qq)
        guard = int(self.cfg.get("follow.join_min_reply", 5) or 0)
        if (w is not None and at_me and qq not in (w.get("members") or {})
                and int(w.get("replied") or 0) >= guard):
            # 判关联的上下文要排掉机器人刚回的那条：它本身就是回应这个人，
            # 留着等于自己给自己作证「接得上」。
            ctx = (self.persona.context_text(gid, 10, exclude_last=True)
                   or "（还没聊起来）")
            if self._judge_join(gid, qq, nick, text, ctx, fallback=True):
                print(f"  [follow] {nick or qq} 这句接得上，并进当前这一轮")
            else:
                self._conv_close(gid, f"{nick or qq} @ 的是另一件事")
                w = None
        if w is None:
            self._conv_round[gid] = int(self._conv_round.get(gid) or 0) + 1
            w = {"round": self._conv_round[gid], "opened_by": qq, "lead": qq,
                 "members": {}, "replied": 0, "started": now, "last": now,
                 "last_lead": now, "lead_key": None}
            if from_idle:
                # 机器人自己冒的泡，不是「跟谁聊起来」。lead 留空等第一条
                # 人话来接管，await_first 让 _conv_get 走冒泡专属的等待窗口。
                w["lead"] = ""
                w["last_lead"] = 0.0
                w["await_first"] = True
                w["opened_by"] = "bot"
            if from_chatter:
                # 插话开的窗：用 chatwin 组更短的失效参数，别像被 @ 那样赖着。
                w["kind"] = "chatter"
            self.conv[gid] = w
            if from_idle:
                # 机器人冒的泡，窗口里还没有人。别打印「跟 {自己号} 聊起来了」——
                # 那是机器人的号，看着像在自言自语（用户真来问过「怎么跟自己
                # 聊起来了」）。实际 members/lead 都是空的，只是等人来。
                print(f"  [follow] 冒泡开了窗（第 {w['round']} 轮），等人接话")
            else:
                print(f"  [follow] 跟 {qq} 聊起来了（第 {w['round']} 轮）")
            if from_idle:
                # 机器人只是打了第一句招呼，不是这段对话的成员。要是把它
                # 加进去，第一条真人接话就成了「第二位」——主导权会被它
                # 自己占住，await_first 也当场被清掉，整个等待态白设计。
                return
        is_new = self._conv_join_member(gid, qq, now, nick)
        w["last"] = now
        if counted:
            # 真人接上话了：这段从「插话的试探」变成真的聊起来，
            # 摘掉 chatter 标记，失效参数切回正常的 follow 组。
            if w.pop("kind", None) == "chatter":
                print("  [follow] 插话窗有人接话，切回正常窗口规则")
            w["replied"] = int(w.get("replied") or 0) + 1
            print(f"  [follow] 本轮已连回 {w['replied']} 条"
                  f"（上限 {int(self._win_cfg(w, 'max_reply', 10))}）")
        if is_new:
            self._conv_lead(gid, w, now, force=True)
        else:
            self._conv_lead(gid, w, now)

    def _conv_join_member(self, gid: str, qq: str, now: float,
                          nick: str = "") -> bool:
        """把这个人记进这一轮。返回「是不是新加入的」。"""
        w = self.conv.get(str(gid))
        if not w:
            return False
        qq = str(qq)
        members = w.setdefault("members", {})
        m = members.get(qq)
        if m is None:
            members[qq] = {"last": now, "n": 1, "nick": nick or qq}
            if w.pop("await_first", False):
                # 冒泡开的窗，这是第一条接话的人：主导权当场交给他，
                # 之后完全走普通窗口规则（lead_idle_s / life_max_min）。
                w["lead"] = qq
                w["last_lead"] = now
                w["lead_key"] = "solo"
                # 开窗那句是机器人自己说的，不算「回了一条」，replied 仍为 0。
                print(f"  [follow] {nick or qq} 接上了冒泡，成为主人物"
                      f"（后续按普通窗口规则）")
            if len(members) > 1:
                print(f"  [follow] {nick or qq} 加入了这一轮"
                      f"（共 {len(members)} 人：{'、'.join(members)}）")
            return True
        m["last"] = now
        m["n"] = int(m.get("n") or 0) + 1
        if nick:
            m["nick"] = nick
        # 主人物说话 = 这段对话还活着，超时计时从头开始。
        if qq == str(w.get("lead")):
            w["last_lead"] = now
            return False
        # 主人物已经沉默超时，而这位正在说话 → 主导权当场交给他。
        # 不等 _conv_get 来判：那要等下一次消息进来，中间这段「谁在说话、
        # 主人物却是个早就没声的人」会让模型判定和日志都对不上。
        idle = self._win_cfg(w, "lead_idle_s", 60)
        if idle > 0 and now - float(w.get("last_lead") or 0) > idle:
            print(f"  [follow] 主人物换人：{w.get('lead')} 沉默了 "
                  f"{int(now - float(w.get('last_lead') or 0))} 秒，"
                  f"{m.get('nick') or qq} 在接着说")
            w["lead"] = qq
            w["last_lead"] = now
            w["lead_key"] = None
        return False

    def _conv_most_active(self, w: dict, now: float, idle: float,
                          exclude: str = "") -> str:
        """还在说话的人里，说得最多的那个。没有就返回空串。

        「还在说话」= idle 秒内开过口。这条线是硬性的：一个人沉默超过
        lead_idle_s，就不该再被扶成主人物，否则窗口会用他的名字一直续着，
        实际上他跟这段对话早没关系了。
        """
        best, best_key = "", None
        for q, m in (w.get("members") or {}).items():
            if q == str(exclude):
                continue
            last = float(m.get("last") or 0)
            if idle > 0 and now - last > idle:
                continue
            k = (int(m.get("n") or 0), last)
            if best_key is None or k > best_key:
                best, best_key = q, k
        return best

    def _conv_lead(self, gid: str, w: dict, now: float,
                   force: bool = False) -> None:
        """定这一轮主要在跟谁说。单人不用判，多人时才让模型定夺。

        为什么需要它：窗口里混着三四个人时，「谁 1 分钟没说话就关窗」得有个
        主语。用「最近说话最多的人」当兜底会偏向刷屏的那位，让模型看一眼对话
        内容更准。

        只有「还在说话的人」能当主人物。判出个已经沉默很久的人（模型看到
        历史里他话最多，就点了他），或者判出个不在名单里的号码，一律不采纳。
        """
        members = list(w.get("members") or {})
        if len(members) == 1:
            w["lead"] = members[0]
            w["last_lead"] = now
            w["lead_key"] = "solo"
            return
        if len(members) < 2:
            return
        idle = self._win_cfg(w, "lead_idle_s", 60)
        active = [q for q in members
                  if idle <= 0 or now - float(
                      (w["members"].get(q) or {}).get("last") or 0) <= idle]
        if not active:
            return          # 没人说话，交给 _conv_get 去关窗
        # 节流：只在「名单变了」或「又回了三条」时重判一次。每条都判等于
        # 每条回复多掏一次调用，而一轮对话里的人不会一句话换一个。
        key = (len(members), int(w.get("replied") or 0) // 3)
        if not force and w.get("lead_key") == key:
            return
        w["lead_key"] = key
        if not self.cfg.get("follow.lead_judge", True):
            # 关掉判定就用「最近开过口的那个人」，至少不会永远停在发起人身上。
            latest = max(active, key=lambda q: float(
                (w["members"].get(q) or {}).get("last") or 0))
            if latest != str(w.get("lead")):
                print(f"  [follow] 主人物换成 {latest}（最近开口的人）")
                w["lead"] = latest
                w["last_lead"] = float(
                    (w["members"].get(latest) or {}).get("last") or now)
            return
        try:
            ctx = self.persona.context_text(gid, 8) or "（还没聊起来）"
            names = "、".join(
                f"{(w['members'].get(q) or {}).get('nick') or q}({q})"
                for q in active)
            with BILL.mark(gid, "judge"):
                ans = M.chat([{"role": "user",
                               "content": CONV_LEAD.format(context=ctx, names=names)}],
                             self.llm_args, temperature=0.0, max_tokens=16)
        except Exception as e:
            print(f"  [follow] 主人物判定失败，保持原样：{type(e).__name__}: {e}")
            return
        for g in re.findall(r"\d{5,12}", ans or ""):
            if g in active:
                if g != str(w.get("lead")):
                    print(f"  [follow] 主人物换成 {g}")
                    w["lead"] = g
                    # 换了人就得把计时重置：不然新主人物一上来就被判「超时」，
                    # 窗口当场就关了，等于这个功能只在单人时有效。
                    w["last_lead"] = now
                return
        print(f"  [follow] 主人物判不出来（模型回 {(ans or '')[:12]!r}），"
              f"保持 {w.get('lead')}")

    def _conv_member(self, gid: str, qq: str, now: float | None = None) -> bool:
        """这个人是不是当前这一轮的成员。顺带做过期清理。"""
        w = self._conv_get(gid, now, speaker=qq)
        return bool(w) and str(qq) in (w.get("members") or {})

    def _judge_join(self, gid: str, qq: str, nick: str, text: str,
                    ctx: str, fallback: bool = False) -> bool:
        """窗口外的人插一句：跟正在聊的是不是同一件事。

        原来这种情况走 8% 随机接话——A 正跟它聊着，B 一开口就有概率把它拽走，
        A 的话头断得莫名其妙，而且日志里只是一行「[chatter] 初筛通过」。
        现在是硬判断：有关联才接，接了就并进这一轮，无关就一声不吭。

        fallback 是「判不出来时算接不接」。闲聊插话默认不接（还没回话，
        判错最多少说一句）；被 @ 的那条传 True——话都已经发出去了，这时候
        把原来那段关掉、另开一段，代价比并进去大得多。
        """
        nick = nick or qq
        prompt = CONV_JOIN.format(nick=nick, context=ctx, text=(text or "")[:200])
        try:
            with BILL.mark(gid, "judge"):
                ans = M.chat([{"role": "user", "content": prompt}], self.llm_args,
                             temperature=0.0, max_tokens=12)
        except Exception as e:
            print(f"  [join] 判断失败，这次{'按接得上处理' if fallback else '不接'}"
                  f"：{type(e).__name__}: {e}")
            return fallback
        s = (ans or "").strip()
        yes = ("不接" not in s) and ("接" in s)
        print(f"  [join] {nick}({qq}) 插话，模型回「{s[:8]}」"
              f"→ {'并进这一轮' if yes else '不接'}")
        return yes

    def _judge_follow(self, gid: str, qq: str, nick: str, text: str,
                      ctx: str) -> bool:
        """窗口内这句要不要接。

        两个入口：还没到上限 → 问「这句该接吗」；到上限了 → 问「还该继续吗」。
        后者单开一次调用是刻意的：前十条是聊得热，第十一条开始容易变成刷屏，
        让模型自己说停，比在代码里写死数字更像人。

        注意顺序：到顶之后的这一次判断**不受 follow.judge 开关约束**。
        那个开关管的是「每条都问一句累不累」，到顶之后必须问——不然设了
        judge=false 的人，一轮能无限聊下去，上限就白写了。
        """
        w = self._conv_get(gid) or {}
        replied = int(w.get("replied") or 0)
        top = int(self._win_cfg(w, "max_reply", 10))
        nick = nick or qq
        over = top > 0 and replied >= top
        if not over and not self.cfg.get("follow.judge", True):
            return True
        tpl = CONV_CONT if over else CONV_JUDGE
        prompt = tpl.format(nick=nick, context=ctx, text=(text or "")[:200],
                            n=replied)
        try:
            with BILL.mark(gid, "judge"):
                ans = M.chat([{"role": "user", "content": prompt}], self.llm_args,
                             temperature=0.0, max_tokens=12)
        except Exception as e:
            print(f"  [follow] 判断失败，这次不接：{type(e).__name__}: {e}")
            return False
        s = (ans or "").strip()
        if over:
            yes = ("停" not in s) and ("继续" in s)
            print(f"  [follow] 已连回 {replied} 条，模型回「{s[:8]}」"
                  f"→ {'继续' if yes else '停'}")
            if not yes:
                self._conv_close(gid, f"连回 {replied} 条后模型说停")
            return yes
        yes = ("不回" not in s) and ("回" in s)
        print(f"  [follow] 模型回「{s[:8]}」→ {'接' if yes else '不接'}")
        return yes

    def maybe_consolidate(self, force: bool = False) -> None:
        """隔一段时间整理一次记忆：衰减 + 清理从没被用过的低价值条目。

        为什么必须做：memtk 的记忆是只增不减的。四年下来库里堆着大量「嗯」
        「哈哈」「[图片]」这种碎片，检索时它们和白饭钱一样占 top-k 名额。
        长时间不整理，「检索回来的全是废话」会慢慢变成常态。

        为什么不做相似合并：合并是两两比较，四十万条就是八百亿次，
        这辈子跑不完。合并留给命令行，人手一次、带 --dry-run 先看。
        """
        hours = float(self.cfg.get("record.consolidate_hours", 24) or 0)
        if hours <= 0 or not self.store:
            return
        now = time.time()
        if not force and now - self._last_consolidate < hours * 3600:
            return
        self._last_consolidate = now
        hl = float(self.cfg.get("record.consolidate_half_life", 90) or 90)
        floor = float(self.cfg.get("record.consolidate_floor", 0.02) or 0.02)
        t0 = time.time()
        try:
            r = self.store.consolidate(half_life_days=hl, floor=floor, merge=False)
            n = len(r.get("dropped") or [])
            print(f"  [consolidate] 清掉 {n} 条（半衰期 {hl:g} 天／阈值 {floor:g}），"
                  f"{int((time.time() - t0) * 1000)}ms")
        except Exception as e:
            print(f"  [consolidate] 失败（不影响使用）: {type(e).__name__}: {e}")

    def maybe_idle(self):
        """群里安静太久时自己冒一句。默认关闭（chatter.idle_minutes = 0）。

        只在「安静了 idle_minutes 到 3 倍之间」这个窗口里冒泡：太短是打扰，
        太长说明这个群早就散了，凌晨给死群发消息只会让日志变脏。
        """
        mins = int(self.cfg.get("chatter.idle_minutes", 0) or 0)
        if mins <= 0 or not self.cfg.get("chatter.enabled"):
            return
        now = time.time()
        if now - self._last_idle_check < 60:      # 一分钟查一次够了
            return
        self._last_idle_check = now
        # 免打扰时段（默认 0-9 点）。放在循环之前：这个点不该开口，早点返回，
        # 不用挨个群算间隔。
        if self.persona.in_quiet_hours(now):
            return
        for gid in self.cfg.groups():
            if not self.persona or not self.persona.ctx.get(str(gid)):
                continue
            last = self.persona.ctx[str(gid)][-1][0]
            gap = now - last
            if gap < mins * 60 or gap > mins * 60 * 3:
                continue
            # 有人正在连发就别冒泡：冒泡本来就最讨嫌，赶上人家说话更糟
            if self._pending_has(str(gid)):
                continue
            ok, _ = self.persona.chatter_allowed(str(gid), now)
            if not ok:
                continue
            self.persona.note_chatter(str(gid), now)
            sent = self.answer(str(gid), "", "", "", "", "idle")
            # 冒泡说完就开一个「等人接话」的窗口：否则别人接了这句，
            # 系统不知道这是在回它，只能走 8% 随机接话，多半不理人。
            # 时长走 follow.idle_window_s，0 = 不开窗（退回旧行为）。
            if sent and float(self.cfg.get("follow.idle_window_s", 1800) or 0) > 0:
                self._conv_open(str(gid), str(self.a.self_id), now=now,
                                from_idle=True)
            return                                 # 一轮只冒一句

    def maybe_snack(self):
        """白饭自愈了，要不要让人知道。

        settle() 只负责「吃了」，说不说在群里是另一回事：只听群一个字都不能说，
        凌晨说了没人看还吵，人家连发到一半插进去更是讨嫌。所以吃和说分开。
        """
        if not self.persona:
            return
        now = time.time()
        # 群里半天没人说话时，settle() 一次都不会被调到——自愈就永远不发生。
        # 所以这里每分钟替每个应答群推一次时间：纯本地算术，不花钱。
        if now - self._last_snack_check >= 60:
            self._last_snack_check = now
            for gid in self.cfg.groups():
                try:
                    self.persona.settle(str(gid), now)
                except Exception as e:
                    print(f"  [snack] 结算失败（忽略）: {type(e).__name__}: {e}")
        for gid, amount, _ts in self.persona.drain_snacks():
            gid = str(gid)
            if not self.cfg.in_group(gid):
                # 只听群：偷吃可以静悄悄，发言一律不许
                print(f"  [snack] 自己吃了 {amount:g} 碗（只听群，不出声）")
                continue
            now = time.time()
            if self.persona.in_quiet_hours(now):
                print(f"  [snack] 自己吃了 {amount:g} 碗（免打扰时段，不出声）")
                continue
            if self._pending_has(gid):
                print(f"  [snack] 自己吃了 {amount:g} 碗（有人正在连发，不插嘴）")
                continue
            if self._conv_get(gid, now) is not None:
                # 正跟人聊着天，突然来一句「我刚偷吃了」很怪。等这轮散了再说，
                # 反正偷吃这件事本身已经记在碗数上了。
                print(f"  [snack] 自己吃了 {amount:g} 碗（正在跟人聊，不出声）")
                continue
            chance = float(self.cfg.get("persona.snack_talk_chance", 0.5) or 0)
            if chance <= 0 or random.random() > chance:
                print(f"  [snack] 自己吃了 {amount:g} 碗，悄悄吃完没吭声")
                continue
            st = self.persona.g(gid, now)
            gap = float(self.cfg.get("persona.snack_talk_gap_min", 20) or 0) * 60
            if gap > 0 and now - float(st.get("snack_talk_at") or 0) < gap:
                print(f"  [snack] 刚嘟囔过，这次不说了")
                continue
            st["snack_talk_at"] = now
            self.persona.dirty = True
            if self.cfg.get("persona.snack_talk_llm", False):
                print(f"  [snack] 自己吃了 {amount:g} 碗，让模型临场嘟囔一句")
                self.answer(gid, "", "", "", "", "sneak", amount)
            else:
                self.say_snack(gid, amount)

    def snack_pool(self) -> tuple:
        """当前性格档该用哪一套偷吃台词。"""
        st = str(self.cfg.get("persona.style", DEFAULT_STYLE) or DEFAULT_STYLE)
        return SNACK_POOLS.get(st.strip().lower(), CUTE_SNACK_LINES)

    def pick_sneak_line(self) -> str:
        """从池子里抽一条没在最近用过的偷吃台词。

        池子二十来条、只记最近 6 条，等于每 6 句之内必然不重复，而偷吃本身
        一天也发生不了几次——观感上就是「每次都不太一样」。
        """
        pool = [line for line in self.snack_pool() if line not in self._sneak_recent]
        if not pool:                       # 池子被历史占满（改小了池子才会发生）
            self._sneak_recent.clear()
            pool = list(self.snack_pool())
        line = random.choice(pool)
        self._sneak_recent.append(line)
        return line

    def say_snack(self, gid: str, amount: float) -> bool:
        """偷吃被撞见时出声。返回是否发出去。

        不走模型是刻意的：这条消息本身没有任何信息量（它刚偷吃完，不需要
        理解谁说了什么），走模型只会多掏一次调用并稳定复读同一句。

        默认发本地文案（抽一条没在最近用过的），偶尔换成一张吃饭表情包——
        走和回复同一套 maybe_meme 频控，所以不会和别的发言挤在一起刷屏。
        抽到图时台词不抽（抽了也没发，白占一次「最近用过」的位置）。
        """
        text = self.pick_sneak_line()
        # sneak 固定吃饭场景，ans_text 传台词只是为了长度闸有个东西可量。
        # 抽中就不发文字了，一张图代替嘟囔。
        stem = self.maybe_meme(gid, "sneak", text)
        if stem:
            title = MEME.title_of(stem) or MEME.NOTE_OF.get(stem, "")
            self.persona.push_ctx(gid, "我", f"（发了个表情包：{title}）",
                                  time.time(), "bot")
            self.persona.save()
            print(f"  [snack] 自己吃了 {amount:g} 碗，发了张吃饭表情包 #{stem}")
            return True

        rid = self.reply(gid, text)
        if not rid:
            print(f"  [snack] 嘟囔没发出去（{text}）")
            return False
        print(f"  [snack] 自己吃了 {amount:g} 碗，嘟囔：{text}")
        self.persona.push_ctx(gid, "我", text, time.time(), "bot")
        if self.safe_record(self.a.self_id, "", text, time.time(),
                            rid, "bot"):
            print("  [live] 这句偷吃也入库了")
        self.persona.save()
        return True

    # ── 今日菜价 ─────────────────────────────────────────
    # 老的四个字照旧认，新名字也认：改了叫法之后老习惯别失效。
    VEG_WORD = re.compile(r"^(星布谷地)?今日菜价[。！!？?~\s]*$")

    def fetch_veg_raw(self, force: bool = False) -> tuple[str, str]:
        """拉订阅 RSS 的原文。返回 (xml, 错误说明)。

        缓存的是**原文**不是解析结果：档次（12:00 后 / 20:00 后）要按当前时间
        算，同一份 XML 在不同档里该收哪些条目是不一样的。缓存解析结果会出现
        「跨过 20:00 之后还用着 19:5x 那份价」——正是要修的问题。

        抓失败不抛：调用方要么用上次的原文，要么把「抓不到」说给用户。
        """
        now = time.time()
        ttl = float(self.cfg.get("veg.cache_min", 10) or 0) * 60
        if not force and self._veg_raw and now - self._veg_at < ttl:
            return self._veg_raw, ""
        url = str(self.cfg.get("veg.url") or "").strip()
        if not url:
            return "", "没配订阅地址（veg.url）"
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "memtk/1.0", "Accept-Language": "zh-CN"})
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read().decode("utf-8", "replace")
            self._veg_raw, self._veg_at, self._veg_err = raw, now, ""
            print(f"  [veg] 抓到订阅原文 {len(raw)} 字节")
            return raw, ""
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            print(f"  [veg] 抓订阅失败：{msg}")
            self._veg_err = msg
            # 抓失败还能用上次的：价格是慢变量，旧数据比「查询失败」有用
            return self._veg_raw, msg

    def send_segments(self, where: str, segs: list, private: bool = False) -> bool:
        """发一条多段消息（图 + 文）。where 在群聊里是群号，私聊里是 QQ 号。"""
        if not segs:
            return False
        if private:
            resp = self.api_call("send_private_msg", user_id=int(where), message=segs)
        else:
            resp = self.api_call("send_group_msg", group_id=int(where), message=segs)
        if self.a.dry_run:
            return True
        mid = ""
        if isinstance(resp, dict):
            mid = str((resp.get("data") or {}).get("message_id") or "")
        if not mid:
            print(f"  [veg ✗] 没发出去（{resp}）")
            return False
        return True

    def webhook_member_in_group(self, gid: str, qq: str) -> bool:
        """判断 qq 在不在群里，给正文的 [@qq] 用。

        不同 OneBot 实现对「查不到这个成员」的处理不一样：有的返回
        retcode 非 0 + data:null，有的直接抛异常被 api_call 吞成 None。
        所以只看「有没有拿到一条 user_id 对得上的 data」，不看 retcode。
        网络失败也当不在群里——宁可不 @，也别发一个不存在的 @ 出去。
        """
        try:
            resp = self.api_call("get_group_member_info",
                                 group_id=int(gid), user_id=int(qq))
        except (ValueError, TypeError):
            return False
        data = resp.get("data") if isinstance(resp, dict) else None
        return bool(isinstance(data, dict)
                    and str(data.get("user_id") or "") == str(qq))

    # ── webhook 掉线缓存 / 请求日志 ──────────────────────────
    def _load_webhook_outbox(self) -> None:
        """启动时读回缓存。只做清理（过期/超量），不在这里发——发要在 worker。"""
        self._wh_outbox = webhook_load_outbox(self._wh_outbox_path)
        self._prune_webhook_outbox()

    def _prune_webhook_outbox(self) -> None:
        """按 TTL / 条数上限裁掉最老的。热更新后每次入队也会调，参数即时生效。"""
        ttl = float(self.cfg.get("webhook.queue_ttl_s", 86400.0))
        cap = int(self.cfg.get("webhook.queue_max", 200))
        now = time.time()
        kept = [x for x in self._wh_outbox
                if now - float(x.get("created") or 0) <= ttl]
        if len(kept) > cap:
            kept = kept[-cap:]
        self._wh_outbox = kept

    def _wh_log(self, line: str) -> None:
        if not self.cfg.get("webhook.log_enabled", True):
            return
        webhook_log_line(self._wh_log_path, line,
                         int(self.cfg.get("webhook.log_max_kb", 2048)))

    def webhook_queue(self, ev: dict, reason: str = "") -> None:
        """投递失败的消息入队（只记原始请求，不记已经下载好的图片字节）。

        图片存的是原始 URL / base64 / [#编号] 摘要——补发时走同一条
        deliver_webhook 重新解析，@ 的人也重新查群成员（掉线期间可能退群了）。
        队列满/过期在 _prune 里裁，裁剪后立刻写盘，避免「内存有、重启没」。
        """
        if not self.cfg.get("webhook.queue_enabled", True):
            return
        item = {
            "id": time.strftime("%Y%m%d%H%M%S", time.localtime()) + "-" + uuid4().hex[:6],
            "created": time.time(),
            "tries": 0,
            "group_id": str(ev.get("group_id") or ""),
            "title": str(ev.get("title") or ""),
            "text": str(ev.get("text") or ""),
            "images": list(ev.get("images") or []),
            "ip": str(ev.get("_ip") or ""),
            "reason": str(reason or ""),
        }
        self._wh_outbox.append(item)
        self._prune_webhook_outbox()
        webhook_save_outbox(self._wh_outbox_path, self._wh_outbox)
        self._wh_log(webhook_line(
            item["title"], item["text"], item["images"], item["group_id"],
            item["ip"], "缓存待发", f"原因={item['reason']}｜id={item['id']}"))

    def flush_webhook_outbox(self) -> None:
        """补发：NapCat 恢复后，按先后一条一条把缓存发出去。

        pre_steps 每轮都调（约 2 秒一次），但间隔由 replay_gap_s 控制，默认
        每轮最多补一条、两条之间至少隔 2 秒——上线瞬间几十条一起涌进群里
        就是刷屏。发出去的才出队；发不出去的 tries+1 留着下轮再试，超过
        上限就丢弃（一条永远发不出去的消息不该永久占着队列）。

        补发改走 deliver_webhook(replay=True)：那里面成功/失败都会记日志，
        且失败时会**再次**入队——所以用 replay 标志区分：补发失败时只更新
        原条目的 tries，不新建一个副本，否则队列会越补越多。
        """
        if not self._wh_outbox:
            return
        if not self.cfg.get("webhook.queue_enabled", True):
            return
        now = time.time()
        if now < self._wh_replay_at:
            return
        gap = float(self.cfg.get("webhook.replay_gap_s", 2.0))
        max_tries = int(self.cfg.get("webhook.replay_max_tries", 100))
        self._wh_replay_at = now + max(0.0, gap)

        item = self._wh_outbox[0]
        ev = {"post_type": "webhook_deliver", "group_id": item["group_id"],
              "title": item.get("title") or "", "text": item.get("text") or "",
              "images": list(item.get("images") or []), "_ip": item.get("ip") or "",
              "_wh_id": item.get("id") or ""}
        ok = False
        try:
            ok = self.deliver_webhook(ev, replay=True)
        except Exception as e:
            print(f"  [webhook] 补发异常（保留待下一轮）: {type(e).__name__}: {e}")
        if ok:
            self._wh_outbox.pop(0)
            self._wh_log(webhook_line(
                ev["title"], ev["text"], ev["images"], ev["group_id"],
                ev["_ip"], "补发成功", f"id={ev['_wh_id']}"))
        else:
            item["tries"] = int(item.get("tries") or 0) + 1
            item["last_error"] = "补发失败"
        if item.get("tries", 0) >= max_tries:
            self._wh_outbox.pop(0)
            self._wh_log(webhook_line(
                ev["title"], ev["text"], ev["images"], ev["group_id"],
                ev["_ip"], "放弃补发", f"重试{item['tries']}次仍失败｜id={ev['_wh_id']}"))
        webhook_save_outbox(self._wh_outbox_path, self._wh_outbox)

    def webhook_outbox_status(self) -> dict:
        """给 #webhook 待发 用：条数、最早的什么时候、各条重试次数。"""
        items = list(self._wh_outbox)
        return {
            "count": len(items),
            "oldest": min((float(x.get("created") or 0) for x in items), default=0),
            "max_tries": max((int(x.get("tries") or 0) for x in items), default=0),
            "enabled": bool(self.cfg.get("webhook.queue_enabled", True)),
        }

    def webhook_outbox_clear(self) -> int:
        """清空缓存（#webhook 清缓存），返回清掉几条。"""
        n = len(self._wh_outbox)
        self._wh_outbox = []
        webhook_save_outbox(self._wh_outbox_path, self._wh_outbox)
        return n

    def deliver_webhook(self, ev: dict, replay: bool = False) -> bool:
        """把 webhook 请求里的文字和图片发到指定群。

        工作线程里跑（跟着 bot.q 走），所以可以放心下载图片、调 NapCat、
        查群成员。发成功返回 True。图片下载失败的单独跳过并打日志，不连累
        文字——调用方给的图 URL 挂了是常事，文字照样要送到。

        正文支持 [@qq号] @ 成员（不在群里就整段丢掉）；images 支持 [#编号]
        调用表情包（走 MEME 缓存）。两者都跟普通图文混排在同一条消息里。
        """
        gid = str(ev.get("group_id") or "")
        text = str(ev.get("text") or "").strip()
        title = str(ev.get("title") or "").strip()
        imgs = ev.get("images") or []
        if not gid:
            return False
        if not self.cfg.get("webhook.enabled", False):
            print("  [webhook] 开关已关，丢弃这条投递")
            return False

        # 标题放开头，与正文之间空一行；标题空（或只有标题没正文）就不加空行
        body = (title + "\n\n" + text) if (title and text) else (title or text)
        # [@qq] 在投递时才查群成员：同一个群里 @ 多个人时逐个查，查不到的整段丢掉。
        # 标题和正文拼一起切，@ 写在标题里也能生效。
        segs: list = webhook_at_segments(
            body, lambda qq: self.webhook_member_in_group(gid, qq))
        ok_img = 0
        for raw in imgs:
            src = str(raw or "").strip()
            if not src:
                continue
            # [#编号] → 站上表情包：走 fetch_meme（有本地缓存），读回来转 base64，
            # 跟外部图片走同一条 image 段，混排在一起发。
            stem = webhook_meme_stem(src)
            if stem:
                path = self.fetch_meme(stem)
                data = b""
                if path:
                    try:
                        with open(path, "rb") as f:
                            data = f.read()
                    except OSError as e:
                        print(f"  [webhook] 表情包 #{stem} 读缓存失败：{e}")
                if not data:
                    print(f"  [webhook] 表情包 #{stem} 取不到，跳过")
                    continue
            else:
                # data:image/png;base64,xxx 是浏览器/脚本常见写法，统一转成
                # _download_image 认的 base64:// 前缀
                if src.startswith("data:") and ";base64," in src:
                    src = "base64://" + src.split(";base64,", 1)[1]
                data = self._download_image(src)
                if not data:
                    print(f"  [webhook] 图片取不到，跳过：{src[:60]}")
                    continue
            b64 = base64.b64encode(data).decode()
            segs.append({"type": "image", "data": {"file": f"base64://{b64}"}})
            ok_img += 1
        if not segs:
            print("  [webhook] 文字空（或 @ 的人都不在群里）、图片全失败，没什么可发")
            return False
        ok_at = sum(1 for s in segs if s["type"] == "at")
        if self.a.dry_run:
            print(f"  [dry-run] webhook → 群{gid}：文字{len(text)}字 + "
                  f"{ok_at}个@ + {ok_img}张图")
            return True
        ok = self.send_segments(gid, segs)
        print(f"  [webhook] 发到群{gid}：{'成功' if ok else '失败'}｜"
              f"文字{len(text)}字 + {ok_at}个@ + {ok_img}张图｜"
              f"{'补发' if replay else '即时'}")
        if not replay:
            # 只有「真发出去但 NapCat 没回 message_id」才入队——这才是掉线/风控
            # 那种「消息没进群」的失败。segs 空是内容问题（图全挂/@ 的人不在群），
            # 缓存了也是同样结果，不入队；开关关是配置问题，也不入队。
            if ok:
                self._wh_log(webhook_line(
                    title, text, imgs, gid, str(ev.get("_ip") or ""), "投递成功",
                    f"文字{len(text)}字 + {ok_at}个@ + {ok_img}张图"))
            else:
                self.webhook_queue(ev, "投递失败")
        return ok

    def reply_veg(self, where: str, private: bool = False) -> bool:
        """「今日菜价」的完整回复：一张卡片 + 一段可复制的文字（带星空码）。

        为什么图之外还要发一段字：星空码是要拿去用的（复制、粘贴），而图片里的
        字选不中。两段放同一条消息里，看着是一件事，又不影响复制。
        """
        raw, err = self.fetch_veg_raw()
        if not raw:
            tip = "今日菜价这会儿拉不到"
            if err and ("Timeout" in err or "timed out" in err.lower()):
                tip += "（订阅站超时）"
            elif err:
                tip += f"（{err[:60]}）"
            segs = [{"type": "text", "data": {"text": tip + "。过会儿再试试？"}}]
            return self.send_segments(where, segs, private)

        # 档次按「现在」算，再拿它去筛条目：20:01 时上一档的价不该出现。
        since, slot = rssprice.slot_start()
        crops = rssprice.parse(raw, since=since)
        pending = not crops        # 这一档还没有任何提醒 → 更新中
        if pending:
            print(f"  [veg] {slot} 这一档还没有新提醒，回「更新中」")

        text = rssprice.to_text(crops, slot=slot, pending=pending)
        segs: list = []
        try:
            png = rssprice.render(crops, slot=slot, pending=pending)
            segs.append({"type": "image",
                         "data": {"file": "base64://" + base64.b64encode(png).decode()}})
        except Exception as e:
            print(f"  [veg] 画卡片失败，退回纯文字：{type(e).__name__}: {e}")
        segs.append({"type": "text", "data": {"text": text}})
        return self.send_segments(where, segs, private)

    # ── 自定义图 ─────────────────────────────────────────
    # 管理员往「#图 加 关键词」塞一张图，之后群里 @ 机器人、整条消息**只有**
    # 这个词，就把这张发出来。
    # 和表情包不是一回事：表情包是机器人自己挑着发（按情绪、按概率），
    # 这个是「人点这个名字，就出这张」，纯映射，没有随机。
    # 边界必须是严格的（整句相等）：用户明确要「前后加什么都不触发」，
    # 见 match_custom 里那段说明。
    def data_subdir(self, cfg_key: str, suffix: str) -> str:
        """挂在数据卷下的一个子目录。

        两条必须遵守的：① 不能写进代码目录（update.sh 的 rsync --delete 会
        当垃圾清掉）；② 内存库/相对路径时没有「数据卷」可言，退回临时目录，
        否则 dirname 会落到当前目录，又写进代码目录。
        """
        d = str(self.cfg.get(cfg_key) or "").strip()
        if d:
            return d
        db = str(self.a.db or "")
        if not db or db == ":memory:" or not os.path.dirname(os.path.abspath(db)):
            return os.path.join(tempfile.gettempdir(), f"memtk-{suffix}")
        return os.path.join(os.path.dirname(os.path.abspath(db)), suffix)

    def custom_dir(self) -> str:
        return self.data_subdir("custom.dir", "custom")

    def vision_dir(self) -> str:
        """读图缓存目录。和 memes/custom 同级，挂 /data，更新代码不会冲掉。"""
        return self.data_subdir("vision.dir", "vision")

    def _load_custom(self) -> None:
        """建 Store 并加载索引。失败只降级（当成空的），不拦启动：
        一张图读不出来，不该让整个机器人起不来。
        """
        try:
            self.custom = customcmd.Store(self.custom_dir())
            n = len(self.custom.keys())
            if n:
                print(f"  [custom] 载入 {n} 个自定义词（{self.custom.root}）")
        except Exception as e:
            print(f"  [custom] 载入失败，当空的用：{type(e).__name__}: {e}")
            self.custom = None

    def custom_stats(self) -> dict:
        """#图 用：开没开、几个词、每个词几张、目录在哪。"""
        keys = []
        root = ""
        shots = {}
        if self.custom:
            keys = self.custom.keys()
            root = self.custom.root
            shots = {k: self.custom.count_of(k) for k in keys}
        return {
            "enabled": bool(self.cfg.get("custom.enabled", True)),
            "count": len(keys),
            "keys": keys,
            "shots": shots,
            "total": sum(shots.values()),
            "dir": root,
            "cooldown_s": int(self.cfg.get("custom.cooldown_s", 0) or 0),
        }

    def custom_keys(self) -> list[str]:
        return self.custom.keys() if self.custom else []

    def custom_add(self, key: str, data: bytes, by: str = "") -> tuple[bool, str]:
        if not self.custom:
            return False, "自定义图没开起来（看日志里的 [custom] 行）"
        # 管理动词也算撞车：词要是叫「状态」，群里 @ 我它会被命令识别先吃掉
        # （handle 里 match() 命中就直接 return），这个词等于永远不触发，
        # 而管理员会以为是图没存好。
        ok, msg = self.custom.add(key, data, by, reserved=set(VERBS))
        if ok:
            print(f"  [custom] 「{key}」→ {self.custom.files_of(key)}")
        return ok, msg

    def custom_del(self, key: str) -> tuple[bool, str]:
        if not self.custom:
            return False, "自定义图没开起来"
        return self.custom.delete(key)

    def custom_undo(self, key: str) -> tuple[bool, str]:
        if not self.custom:
            return False, "自定义图没开起来"
        return self.custom.undo(key)

    def fetch_msg_image(self, mid: str) -> bytes:
        """按 message_id 取那条消息里的第一张图，返回原始字节。

        为什么要绕这一圈：#图 加的用法是「引用一张图，回 #图 加 关键词」，
        而事件里 image 段的 url 带 rkey，几小时就 403，存下来必过期。
        只有 get_msg 能拿回真正的图片文件。

        自己不带图、但引用了别人那条时，往里追一层：管理员引用图再发命令，
        图在引用那条上，命令这条本身一个 image 段都没有。

        返回空字节 = 没拿到，调用方要给出能照着做的提示。
        """
        return self._image_of(mid, depth=2)

    def _image_of(self, mid: str, depth: int = 2) -> bytes:
        if not mid or depth <= 0:
            return b""
        resp = self.api_call("get_msg", message_id=str(mid))
        if isinstance(resp, dict) and resp.get("retcode") not in (None, 0, 1):
            print(f"  [custom] get_msg 失败：{resp}")
        msg = (resp or {}).get("data") or {}
        segs = msg.get("message") if isinstance(resp, dict) else None
        if isinstance(segs, str):          # Array 格式关掉时会回 CQ 码字符串
            m = re.search(r"\[CQ:image,[^\]]*url=([^,\]]+)", segs)
            if m:
                return self._download_image(m.group(1))
            r = re.search(r"\[CQ:reply,id=([^,\]]+)", segs)
            return self._image_of(r.group(1), depth - 1) if r else b""
        reply_mid = ""
        for seg in segs or []:
            if not isinstance(seg, dict):
                continue
            t = seg.get("type")
            d = seg.get("data") or {}
            if t == "image":
                # file 字段在部分版本里是本地路径或 base64，都不如 url 稳
                url = str(d.get("url") or d.get("file") or "")
                if url:
                    return self._download_image(url)
            elif t == "reply":
                reply_mid = str(d.get("id") or "")
        return self._image_of(reply_mid, depth - 1) if reply_mid else b""

    def _download_image(self, url: str) -> bytes:
        """下一张图。QQ 图床的 URL 有时要带 Referer 才给，不带就 403。"""
        if not url:
            return b""
        if url.startswith("base64://"):
            try:
                return base64.b64decode(url[9:])
            except Exception:
                return b""
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (memtk)",
                "Referer": "https://qq.com/"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except Exception as e:
            print(f"  [custom] 下图失败：{type(e).__name__}: {e}")
            return b""

    def match_custom(self, text: str) -> str:
        """这条消息是不是正好就是某个关键词？是就返回那个词，否则空串。

        必须是**整句相等**，不做「包含」判断。这条规矩是踩出来的：原来用的
        是 `key in text`，于是关键词叫「测试」时，「测试1」也触发——想挂
        「测试」和「测试1」两张不同的图，前者会永远把后者吃掉；更糟的是
        「今天测试一下」这种正常聊天也会甩一张图出来。

        所以口径定成：整句（去掉首尾空白后）一个多余的字都不许有。
        「测试1」「我的测试」「测试一下」全部不认，只有「测试」认。
        代价是不能在句子里顺带触发，但那本来也不是这个功能要解决的问题。
        """
        if not self.custom or not text:
            return ""
        t = customcmd.normalize(text)
        return t if self.custom.has(t) else ""

    def send_custom(self, where: str, key: str, private: bool = False,
                    msg_id: str | None = None) -> bool:
        """随机挑这个关键词下的一张，发出去。

        不用 file:// 或本地路径：NapCat 和机器人在不在同一个容器里不一定，
        base64 是唯一不依赖对方能不能读到这个路径的方式（发图那段同理）。
        """
        if not self.custom:
            return False
        # pick() 顺手做了两件应用层看不见但会疼的事：跳过文件已丢失的、
        # 不跟上一张重复。挑完才知道是哪张，所以路径由它返回。
        path = self.custom.pick(key)
        if not path:
            print(f"  [custom] 「{key}」没有可发的图（索引里有、文件都没了）")
            return False
        shot = os.path.basename(path)
        try:
            with open(path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
        except OSError as e:
            print(f"  [custom] 读图失败（{key}/{shot}）：{e}")
            return False
        segs = []
        if msg_id and not private:
            segs.append({"type": "reply", "data": {"id": str(msg_id)}})
        segs.append({"type": "image", "data": {"file": f"base64://{b64}"}})
        if private:
            resp = self.api_call("send_private_msg", user_id=int(where), message=segs)
        else:
            resp = self.api_call("send_group_msg", group_id=int(where), message=segs)
        if self.a.dry_run:
            print(f"  [custom] 本该发「{key}」的 {shot}（{len(b64) // 1024}KB base64）")
            return True
        mid = ""
        if isinstance(resp, dict):
            mid = str((resp.get("data") or {}).get("message_id") or "")
        if not mid:
            print(f"  [custom ✗] 「{key}/{shot}」没发出去（{resp}）")
            return False
        self.custom.bump(key)
        self.t_reply = time.time()
        n = self.custom.count_of(key)
        print(f"  [custom] 发了「{key}」的 {shot}"
              f"（{n} 张里的这一张）")
        return True

    def try_custom(self, where: str, text: str, private: bool = False,
                   msg_id: str | None = None, at_me: bool = False) -> bool:
        """整条消息正好是一个关键词就发图，返回是否已处理。

        触发规矩：
          · 群聊：必须 @ 了机器人，而且整条消息只有这个词；私聊：只认管理号
            （同「今日菜价」）。
          · 严格边界，不做包含匹配：关键词「测试」时，「测试1」「我的测试」
            「测试一下」全都不触发。这是用户明确要的口径。
          · 同一个词在同群有冷却（默认 30s）：人连着发两次同一个词，第二次不发。
        """
        if not self.custom or not bool(self.cfg.get("custom.enabled", True)):
            return False
        if private and not self.cfg.is_admin(where):
            return False
        if not private and not at_me:
            return False
        key = self.match_custom(text)
        if not key:
            return False
        # 严格边界下能命中，就说明人打的就是这个词——这已经是最强的「我要这张」
        # 信号了。所以冷却默认是 0（不拦），他想再看一张就再点一次。
        # NapCat 重推同一条事件由 is_dup(mid) 挡住，不靠这里防。
        # 真觉得刷屏了，用 #设置 图冷却 30 打开。
        cool = float(self.cfg.get("custom.cooldown_s", 0) or 0)
        now = time.time()
        k = f"{where}#{key}"
        last = self._custom_at.get(k, 0.0)
        if cool > 0 and now - last < cool:
            print(f"  [custom] 「{key}」还在冷却（{now - last:.0f}s < {cool:.0f}s），这次不发")
            return False
        self._custom_at[k] = now
        # 冷却表会随着词数和群数增长，几万条也就几百 KB；顺手清掉一小时前的，
        # 免得跑一年之后这张表成了内存里唯一一直涨的东西。
        if len(self._custom_at) > 2000:
            for kk in [x for x, t in self._custom_at.items() if now - t > 3600]:
                self._custom_at.pop(kk, None)
        return self.send_custom(where, key, private=private, msg_id=msg_id)

    # ── 表情包 ───────────────────────────────────────────
    def meme_dir(self) -> str:
        """表情包缓存目录。

        跟数据库放在一起（容器里 /data 是挂载卷），更新代码不会把缓存冲掉；
        不放进代码目录，是因为那里是 bind mount 的同步目标，写进去会被下一次
        rsync --delete 当垃圾清掉。
        """
        return self.data_subdir("meme.dir", "memes")

    def fetch_meme(self, stem: str) -> str:
        """下载并缓存一张，返回本地路径；失败返回空串。

        只在第一次用到时下载（十几 KB），之后走缓存。缓存写法和配置同一套：
        先写 .part 再 rename，避免断电留下半张图——半张 webp 解码失败，而
        “这张图坏了”很难和“网络不行”区分开。
        """
        d = self.meme_dir()
        path = os.path.join(d, f"{stem}.webp")
        try:
            if os.path.exists(path) and os.path.getsize(path) > 1024:
                return path
            os.makedirs(d, exist_ok=True)
            url = MEME.URL_TMPL.format(stem=stem)
            req = urllib.request.Request(url, headers={"User-Agent": "memtk/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = r.read()
            if len(data) < 1024:
                print(f"  [meme] {stem} 下回来的东西太小（{len(data)}B），当失败")
                return ""
            tmp = path + ".part"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
            print(f"  [meme] 缓存 {stem}（{len(data) // 1024}KB）")
            return path
        except Exception as e:
            print(f"  [meme] 下载 {stem} 失败：{type(e).__name__}: {e}")
            return ""

    def send_meme(self, gid: str, stem: str) -> bool:
        """把一张表情包发到群里。返回有没有发出去。

        用 base64 而不是 file:// 或 http://：NapCat 跑在另一个容器里，
        本地路径它看不见；交给它自己去拉 URL 又多一层网络和防盗链的不确定性。
        图本来就在我们手里，直接塞进去最稳。
        """
        path = self.fetch_meme(stem)
        if not path:
            return False
        try:
            with open(path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
        except OSError as e:
            print(f"  [meme] 读缓存失败（{stem}）：{e}")
            return False
        segs = [{"type": "image", "data": {"file": f"base64://{b64}"}}]
        resp = self.api_call("send_group_msg", group_id=int(gid), message=segs)
        if self.a.dry_run:
            return True
        mid = ""
        if isinstance(resp, dict):
            mid = str((resp.get("data") or {}).get("message_id") or "")
        if not mid:
            print(f"  [meme ✗] 没发出去（{resp}）：{stem}")
            return False
        # 记下「这条消息是哪张图」，管理员引用它回「屏蔽」时才认得出。
        self.my_mids[mid] = time.time()
        self._meme_of_mid[mid] = stem
        print(f"  [meme] 发了 #{stem}（{MEME.NOTE_OF.get(stem, '')}）")
        self.t_reply = time.time()
        return True

    ARCHIVE = "https://aigengtu.com/archive"

    def extra_catalog_path(self) -> str:
        return os.path.join(self.meme_dir(), "catalog_extra.txt")

    def reload_meme_catalog(self) -> int:
        """把线上更新下来的补充目录并进内存（启动时也走这里）。"""
        path = self.extra_catalog_path()
        try:
            n = MEME.load_extra(path)
        except Exception as e:
            print(f"  [meme] 合并线上目录失败：{type(e).__name__}: {e}")
            return 0
        # 计数按文件里有多少行算，不按「这次新加了几条」：重启后模块是新的，
        # 会重新加一遍；同一个进程里再调一次则是 0 条新增——两种情况下
        # 「线上补了多少张」都该是同一个数。
        try:
            with open(path, encoding="utf-8") as f:
                self._meme_extra_n = len({
                    line.split("|", 1)[0].strip()
                    for line in f if line.strip()
                })
        except OSError:
            self._meme_extra_n = 0
        if n:
            print(f"  [meme] 线上目录合并 {n} 张，现在共 {len(MEME.ALL_STEMS)} 张")
        return n

    def _archive_page(self, page: int) -> str:
        url = self.ARCHIVE if page == 1 else f"{self.ARCHIVE}?p={page}"
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (memtk)", "Accept-Language": "zh-CN"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.read().decode("utf-8", "ignore")
        except Exception as e:
            print(f"  [meme] 档案页 {page} 抓取失败：{type(e).__name__}: {e}")
            return ""

    def fetch_archive_catalog(self) -> dict:
        """抓档案馆的全部页，返回 {编号: 标题}。

        只抓列表页（每页 60 张、约 200KB），**不抓详情页**：文案在运行时按需
        抓并缓存，一次更新只需要知道「有哪些新编号、标题是什么」。
        """
        first = self._archive_page(1)
        if not first:
            return {}
        total = 1
        m = re.search(r"第\s*\d+\s*/\s*(\d+)\s*页", first)
        if m:
            total = max(1, min(int(m.group(1)), 200))
        pages = {1: first}
        if total > 1:
            import concurrent.futures as _cf
            with _cf.ThreadPoolExecutor(max_workers=6) as ex:
                for p, txt in zip(range(2, total + 1),
                                  ex.map(self._archive_page, range(2, total + 1))):
                    if txt:
                        pages[p] = txt

        out = {}
        pat = re.compile(r'data-stem="(\d+)"[^>]*?data-alt="([^"]*)"')
        import html as _html
        for txt in pages.values():
            for mm in pat.finditer(txt):
                out[mm.group(1)] = _html.unescape(mm.group(2))
        print(f"  [meme] 档案抓完：{len(pages)}/{total} 页，{len(out)} 条")
        return out

    def update_meme_catalog(self, notify_qq: str = "") -> str:
        """从站上拉一次目录，把新图并进本地补充表。

        为什么必须放后台线程：抓几十页要一两分钟，在主工作线程里跑就是
        「一两分钟内群里没人回话」，比不更新糟糕得多。
        写的是 /data 下的补充表，不动包里那份——包里的每次更新都会被覆盖。
        """
        if self._meme_refreshing:
            return "上次的更新还在跑，等它抓完。"
        self._meme_refreshing = True

        def run():
            msg = ""
            try:
                live = self.fetch_archive_catalog()
                if not live:
                    msg = "更新失败：一页都没抓到（站上超时或被挡了）。"
                else:
                    new = {s: t for s, t in live.items() if s not in MEME.CATALOG}
                    rows = []
                    for stem, title in sorted(new.items(), key=lambda x: int(x[0])):
                        scene = MEME.classify(title)
                        if not scene:
                            continue          # 认不出情绪的不进池子
                        rows.append(f"{stem}|{scene}|{MEME.short_title(title)}")

                    path = self.extra_catalog_path()
                    merged = {}
                    try:
                        with open(path, encoding="utf-8") as f:
                            for line in f.read().splitlines():
                                parts = line.split("|", 2)
                                if len(parts) == 3 and parts[0]:
                                    merged[parts[0]] = line
                    except OSError:
                        pass
                    for line in rows:
                        # 先到的优先：同一编号重复出现时保留早先那条，
                        # 不被后抓的覆盖（编号不会变，标题可能被改成测试垃圾）
                        merged.setdefault(line.split("|", 1)[0], line)

                    if rows:
                        os.makedirs(self.meme_dir(), exist_ok=True)
                        tmp = path + ".part"
                        with open(tmp, "w", encoding="utf-8") as f:
                            f.write("\n".join(merged[k] for k in
                                              sorted(merged, key=lambda x: int(x))) + "\n")
                        os.replace(tmp, path)
                    added = self.reload_meme_catalog()
                    # 注意别用 added 覆盖 _meme_extra_n：那是「这次新增几条」，
                    # 而状态栏要的是「线上补的总数」（reload 已经从文件数出来了）
                    msg = (f"表情包目录已更新：站上 {len(live)} 张，"
                           f"新认出 {len(rows)} 张可用，实际加入 {added} 张，"
                           f"现在共 {len(MEME.ALL_STEMS)} 张。")
            except Exception as e:
                msg = f"更新失败：{type(e).__name__}: {e}"
            finally:
                self._meme_refreshing = False
                print(f"  [meme] {msg}")
                if notify_qq:
                    try:
                        self.send_private(notify_qq, msg)
                    except Exception as e:
                        print(f"  [meme] 结果没发出去：{e}")

        threading.Thread(target=run, daemon=True).start()
        return "开始从站上拉目录（几十页，一两分钟），抓完私聊告诉你结果。"

    def blocked_path(self) -> str:
        return os.path.join(self.meme_dir(), "blocked.txt")

    def _load_blocked(self) -> None:
        try:
            with open(self.blocked_path(), encoding="utf-8") as f:
                for line in f:
                    x = line.strip()
                    if x:
                        self._blocked.add(x)
        except OSError:
            pass

    def _save_blocked(self) -> None:
        try:
            os.makedirs(self.meme_dir(), exist_ok=True)
            tmp = self.blocked_path() + ".part"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(sorted(self._blocked)) + "\n")
            os.replace(tmp, self.blocked_path())
        except OSError as e:
            print(f"  [meme] 黑名单写盘失败（本次仍生效）：{e}")

    def block_meme(self, stem: str) -> bool:
        if stem in self._blocked:
            return False
        self._blocked.add(stem)
        self._save_blocked()
        return True

    def unblock_meme(self, stem: str) -> bool:
        if stem not in self._blocked:
            return False
        self._blocked.discard(stem)
        self._save_blocked()
        return True

    def _handle_block(self, word: str, gid: str, qq: str, nick: str,
                      reply_id: str, mid: str) -> None:
        """处理「屏蔽 / 解除屏蔽」。只回一句，不进记忆、不进上下文。"""
        stem = self._meme_of_mid.get(reply_id or "")
        if not stem:
            self.reply(gid, "要引用我发的那条表情包，再说这两个字我才知道是哪张。",
                       mid or None, quote=True)
            return
        title = MEME.title_of(stem) or MEME.NOTE_OF.get(stem, "")
        if word == "屏蔽":
            changed = self.block_meme(stem)
            if changed:
                print(f"  [meme] 拉黑 #{stem}（{nick or qq}）")
                self.reply(gid, f"好，这张不发了（#{stem} {title}）" if title
                           else f"好，这张不发了（#{stem}）", mid or None, quote=False)
            else:
                self.reply(gid, f"#{stem} 本来就在黑名单里。", mid or None, quote=False)
        else:
            changed = self.unblock_meme(stem)
            print(f"  [meme] 解除 #{stem}（{nick or qq}）")
            self.reply(gid, (f"#{stem} 放回来了。" if changed else f"#{stem} 本来就没被屏蔽。"),
                       mid or None, quote=False)

    def meme_pool(self) -> dict:
        """当前用哪套池子：curated（逐张看过画面的 36 张）/ all（目录 1000 多张）。"""
        if str(self.cfg.get("meme.pool", "curated") or "curated").lower() == "all":
            return MEME.BY_SCENE_ALL
        return MEME.BY_SCENE

    def pick_meme(self, scene: str) -> str:
        """按场景挑一张没在最近用过的编号。场景空了就退到任意一张。"""
        table = self.meme_pool()
        bad = self._blocked
        pool = [x for x in table.get(scene, [])
                if x not in self._meme_recent and x not in bad]
        if not pool:
            pool = [x for x in table.get("misc", [])
                    if x not in self._meme_recent and x not in bad]
        if not pool:
            all_stems = [x for v in table.values() for x in v if x not in bad]
            pool = [x for x in all_stems if x not in self._meme_recent] or all_stems
        if not pool:                       # 池子被历史占满（改小了池子才会发生）
            self._meme_recent.clear()
            pool = [x for v in table.values() for x in v]
        stem = random.choice(pool)
        self._meme_recent.append(stem)
        return stem

    def pick_meme_scene(self, gid: str, mode: str, ans_text: str) -> str:
        """这句话换成图的话，用哪种情绪的图。

        顺序是「先看眼前发生的事，再看它的心情」：投喂这一轮必须是吃饭图，
        哪怕它刚好在闹情绪；否则图跟场景对不上，比不发图更奇怪。
        """
        t = ans_text or ""
        # 偷吃和投喂都是「饭」这件事，必须吃饭图：偷吃完配一张发呆图，
        # 看着就不像刚偷了嘴，倒像在想事情。
        if mode in ("feed", "sneak") or any(w in t for w in ("饿", "饭", "吃", "投喂")):
            return "eat"
        if any(w in t for w in ("困", "睡", "打盹")):
            return "sleepy"
        if any(w in t for w in ("摆烂", "摸鱼", "懒得", "躺")):
            return "lazy"
        if any(w in t for w in ("贵", "穷", "token", "钱", "充值")):
            return "money"
        if any(w in t for w in ("看不懂", "不懂", "为什么", "怎么", "？？")):
            return "confused"
        tag = ""
        try:
            tag = self.persona._mood_of(*self.persona._va(gid))
        except Exception:
            tag = ""
        if tag == "shy":
            return "shy"
        if tag == "grumpy":
            return "grumpy"
        if tag == "sulky":
            return "sulk"
        if tag == "sleepy":
            return "sleepy"
        if tag == "happy":
            return "happy"
        return random.choice(("cute", "happy", "grumpy"))

    def meme_gate(self, gid: str, mode: str, ans_text: str, now: float | None = None) -> str:
        """判定这次要不要用图回复。返回场景名，空串 = 不用。

        四道闸，从便宜到贵：
          1. 开关 / 场合：只在「说话」里用；偷吃嘟囔（sneak）和冒泡（idle）
             原来被排除，用户反馈几天没见自主用图，现已放进来——但偷吃走的是
             本地文案池直发，另有一条路径在 say_snack() 里判。
          2. 长度：长回答换成图，等于把内容吞了；
          3. 概率：默认 18%，不求「每条都发图」，只求偶尔像人；
          4. 频控：同群冷却 + 每小时上限，防一个人连着问几句就被刷屏。
        """
        if not self.cfg.get("meme.enabled", True):
            return ""
        if mode not in ("reply", "follow", "join", "chatter", "feed",
                        "idle", "sneak"):
            return ""
        if not ans_text:
            return ""
        if len(ans_text) > int(self.cfg.get("meme.max_chars", 24)):
            return ""
        # 三种场合各自的概率：平时 18%，冒泡/偷吃默认 50%。
        # 它们本来一天没几次，跟平时共用 18% 就会「几天看不到一张图」。
        if mode == "idle":
            chance = float(self.cfg.get("meme.chance_idle", 0.5) or 0)
        elif mode == "sneak":
            chance = float(self.cfg.get("meme.chance_sneak", 0.5) or 0)
        else:
            chance = float(self.cfg.get("meme.chance", 0.18) or 0)
        if random.random() > chance:
            return ""
        now = time.time() if now is None else now
        gid = str(gid)
        cool = float(self.cfg.get("meme.cooldown_s", 240) or 0)
        last = float(self._meme_last.get(gid) or 0)
        if cool > 0 and now - last < cool:
            return ""
        # 上限按场合分开记。偷吃/冒泡本来一天没几次，跟平时共用一个
        # 「每小时 3 张」会被平时的发言占光额度，概率调再高也出不来。
        # 冷却仍然共用（防刷屏是全局的事），只把额度拆开。
        if mode == "idle":
            cap = int(self.cfg.get("meme.max_idle_per_hour", 2) or 0)
            bucket = self._meme_hist_idle
        elif mode == "sneak":
            cap = int(self.cfg.get("meme.max_sneak_per_hour", 2) or 0)
            bucket = self._meme_hist_sneak
        else:
            cap = int(self.cfg.get("meme.max_per_hour", 3) or 0)
            bucket = self._meme_hist
        hist = [t for t in bucket.get(gid, []) if now - t < 3600]
        bucket[gid] = hist
        if cap > 0 and len(hist) >= cap:
            return ""
        return self.pick_meme_scene(gid, mode, ans_text)

    def maybe_meme(self, gid: str, mode: str, ans_text: str) -> str:
        """能用图就用图回，返回发出去的编号；空串 = 没发（调用方照常发文字）。

        返回编号而不是 bool：调用方要拿它写「我刚才发的是哪张」的上下文记号。
        原来这里返回 bool、调用方却去读一个从未赋值的局部变量 `stem`——表情包
        一旦抽中就会 NameError（1.7.0 起就有），图发出去了但扣饭/入库/上下文
        全断，工作线程还打一串异常。让返回值把编号带出来，是最小的修法。
        """
        scene = self.meme_gate(gid, mode, ans_text)
        if not scene:
            return ""
        stem = self.pick_meme(scene)
        if not self.send_meme(gid, stem):
            return ""
        now = time.time()
        g = str(gid)
        self._meme_last[g] = now
        self._meme_last_sent[g] = stem
        # 记到对应场合的桶里，和 meme_gate 读的是同一份，否则上限永远不生效
        bucket = (self._meme_hist_idle if mode == "idle" else
                  self._meme_hist_sneak if mode == "sneak" else self._meme_hist)
        bucket.setdefault(g, []).append(now)
        self.meme_sent = getattr(self, "meme_sent", 0) + 1
        return stem

    def story_cache_dir(self) -> str:
        return os.path.join(self.meme_dir(), "story")

    def fetch_story_online(self, stem: str) -> dict:
        """去站上抓这张图的「大肥鱼说 / 出处」，抓到就缓存到 /data。

        为什么要联网而不全塞进包里：3523 张的文案有好几百 KB，而真正会被问
        「这什么梗」的一天也就一两次。按需抓一次（75 KB 一个页面）、缓存下来，
        比把几百 KB 的文本常量塞进更新包划算，也不至于把包撑到没法 scp。
        """
        cache = os.path.join(self.story_cache_dir(), f"{stem}.json")
        try:
            if os.path.exists(cache):
                with open(cache, encoding="utf-8") as f:
                    return json.load(f) or {}
        except (OSError, ValueError):
            pass
        if not self.cfg.get("meme.story_online", True):
            return {}
        try:
            url = f"https://aigengtu.com/zh/meme/{stem}"
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (memtk)", "Accept-Language": "zh-CN"})
            with urllib.request.urlopen(req, timeout=6) as r:
                html_txt = r.read().decode("utf-8", "ignore")
            import html as _html
            plain = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html_txt,
                           flags=re.S)
            plain = re.sub(r"<[^>]+>", "\n", plain)
            lines = [_html.unescape(x).strip() for x in plain.splitlines()]
            lines = [x for x in lines if x and x != "复制"]

            def after(tag: str, nxt: int = 1) -> str:
                """取 `tag` 之后第 nxt 条像样的话（跳过『复制』这种按钮文案）。"""
                for i, x in enumerate(lines):
                    if x == tag:
                        got = 0
                        for y in lines[i + 1:i + 6]:
                            if y == "复制":
                                continue
                            got += 1
                            if got >= nxt and len(y) > 6:
                                return y
                        return ""
                return ""

            data = {"title": "", "say": after("大肥鱼说"), "origin": after("出处")}
            for x in lines:
                if x.endswith("表情包") and len(x) > 8:
                    data["title"] = x[:40]
                    break
            if not (data["say"] or data["origin"]):
                return {}
            os.makedirs(self.story_cache_dir(), exist_ok=True)
            tmp = cache + ".part"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, cache)
            print(f"  [meme] 抓到 #{stem} 的文案（{len(data['say'])} 字）")
            return data
        except Exception as e:
            print(f"  [meme] 抓 #{stem} 文案失败（用本地兜底）：{type(e).__name__}: {e}")
            return {}

    def meme_story(self, stem: str) -> tuple[str, str, str]:
        """(标题, 梗说明, 出处)。顺序：站上抓的缓存 → 本地精选文案 → 只有标题。"""
        online = self.fetch_story_online(stem)
        local = MEME.STORY.get(stem) or ("", "", "")
        title = (online.get("title") or "") or MEME.title_of(stem) or local[0]
        say = (online.get("say") or "") or local[1]
        origin = (online.get("origin") or "") or local[2]
        return title, say, origin

    MEME_Q = re.compile(
        "什么梗|啥梗|什么图|啥图|这张图|这个图|那个表情|这表情|表情包.*(什么|啥)"
        "|啥意思|什么意思|哪来的|出处|你刚发|刚发的")

    def meme_facts(self, gid: str, text: str) -> str:
        """如果对方在追问刚发的那张图，把它的文案整理成一段「你确知的事」。

        为什么必须补这一段：图已经发出去了，模型手上只有「（发了个表情包：标题）」
        这一行，被问「这什么梗」时只能现编——而站上每张图本来就带一套解释。
        只在问句命中时才注入，别的时候一个 token 都不花。
        """
        stem = (self._meme_last_sent or {}).get(str(gid))
        if not stem or not text or not self.MEME_Q.search(text):
            return ""
        title, say, origin = self.meme_story(stem)
        if not say:
            # 只有标题也算一点信息，但别硬编：让它知道有这张图、梗没查到。
            return f"【你刚发出去的那张表情包是「{title or stem}」】\n这一张的具体梗没查到，别硬编。"
        parts = [f"【你刚发出去的那张表情包是「{title}」】", f"这张图的梗：{say}"]
        if origin:
            parts.append(f"背景：{origin}")
        parts.append("用你自己的口气说，别照念原文，别提编号，也别装模作样地讲解。")
        return "\n".join(parts)

    def meme_stats(self) -> dict:
        """#表情包 用的现状：开没开、多大概率、缓存了多少张。"""
        d = self.meme_dir()
        cached = 0
        try:
            cached = len([x for x in os.listdir(d) if x.endswith(".webp")])
        except OSError:
            cached = 0
        return {
            "enabled": bool(self.cfg.get("meme.enabled", True)),
            "chance": float(self.cfg.get("meme.chance", 0.18) or 0),
            "chance_idle": float(self.cfg.get("meme.chance_idle", 0.5) or 0),
            "chance_sneak": float(self.cfg.get("meme.chance_sneak", 0.5) or 0),
            "max_chars": int(self.cfg.get("meme.max_chars", 24) or 0),
            "max_per_hour": int(self.cfg.get("meme.max_per_hour", 3) or 0),
            "max_idle_per_hour": int(self.cfg.get("meme.max_idle_per_hour", 2) or 0),
            "max_sneak_per_hour": int(self.cfg.get("meme.max_sneak_per_hour", 2) or 0),
            "cooldown_s": int(self.cfg.get("meme.cooldown_s", 240) or 0),
            "total": len(MEME.STEMS),
            "pool": str(self.cfg.get("meme.pool", "curated") or "curated"),
            "pool_size": sum(len(v) for v in self.meme_pool().values()),
            "catalog": len(MEME.ALL_STEMS),
            # 场景统计跟着当前池子走：切到全量后还显示精选的 36 张，会让人
            # 以为没切成功。
            "scenes": {k: len(v) for k, v in self.meme_pool().items()},
            "dir": d,
            "cached": cached,
            "blocked": len(self._blocked),
            "extra": int(self._meme_extra_n),
            "refreshing": bool(self._meme_refreshing),
            "sent": int(getattr(self, "meme_sent", 0)),
        }

    def maybe_reload(self) -> bool:
        """配置文件被外部改过就读回来（热更新，不用重启也不用手动 #重载）。

        为什么必须有这条通道：管理号填错时（填成别人的号、或填成机器人自己），
        群里已经没有任何人有权限发命令，唯一的出路是上服务器改文件。没有热更新
        就得重启容器，而重启会把正在写的那段会话切断。

        坏文件绝不动内存：JSON 写崩了（少个逗号）机器人要继续用旧设置跑，只在
        日志里喊一声——把机器人搞挂比配置没生效糟糕得多。
        """
        if not self.cfg.changed_on_disk():
            return False
        try:
            fresh = Config.load(self.cfg.path)
        except ConfigError as e:
            print(f"[config] 文件改坏了，保持当前设置：{e}（改好会自动再读一次）")
            self.cfg.mark_seen()   # 不然每轮都重读同一个坏文件、刷同一条日志
            return False
        old_rec = self.cfg.get("record.enabled")
        self.cfg.adopt(fresh)
        if old_rec != fresh.get("record.enabled"):
            self.set_record_enabled(bool(fresh.get("record.enabled")))
        # 手改文件最常见的就是换 key / 换端点，必须让 llm_args 跟着变
        old_llm = self.llm_conf.get("api_key")
        c = self.refresh_llm()
        if old_llm != c.get("api_key"):
            print(f"[llm] key 已更新为 {mask_key(c['api_key'])}"
                  f"（{c['source'].get('api_key', '?')}）")
        print(f"[config] 检测到文件改动，已热更新：{self.cfg.summary()}")
        if not self.cfg.admins():
            # 手改文件时把 admins 一起删掉/写空是最容易发生的意外，之后全员静默
            print(f"[config] 注意：admins 现在是空的，所有设置命令都会静默。"
                  f"改 {self.cfg.path} 补一个号即可，会自动读到")
        return True

    def health(self) -> dict:
        """运行状态。给 /health 和看门狗用，全部是内存里的计数，不碰 DB。

        存在的理由很具体：进程活着、端口在答，不代表对话还通——工作线程死了
        就是「群消息全进队列没人管」。这几个数能一眼分清是哪一层断了。
        """
        now = time.time()
        return {
            "worker": bool(self.boot_ok),
            "loop": int(self.loop_n),
            "queue": self.q.qsize(),
            "idle_evt_s": int(now - self.t_evt) if self.t_evt else -1,
            "idle_handle_s": int(now - self.t_handle) if self.t_handle else -1,
            "idle_reply_s": int(now - self.t_reply) if self.t_reply else -1,
            "errors": int(self.err_n),
            "revives": int(self.revives),
            "up_s": int(now - self.started_at),
        }

    def health_text(self) -> str:
        h = self.health()
        up = h["up_s"]
        up_txt = (f"{up // 3600} 小时 {(up % 3600) // 60} 分" if up >= 3600
                  else f"{up // 60} 分 {up % 60} 秒")

        def ago(n: int) -> str:
            if n < 0:
                return "还没有"
            if n < 90:
                return f"{n} 秒前"
            if n < 5400:
                return f"{n // 60} 分钟前"
            return f"{n // 3600} 小时前"

        lines = [
            "qq_chat alive",
            f"版本：{read_version()}｜已运行 {up_txt}",
            ("工作线程：在跑（第 %d 轮）" % h["loop"]) if h["worker"]
            else "工作线程：❌ 没起来（对话不会有人处理）",
            f"队列积压：{h['queue']} 条"
            + ("（一直不降说明没人消费）" if h["queue"] > 20 else ""),
            f"上次收到事件：{ago(h['idle_evt_s'])}"
            f"｜上次处理完：{ago(h['idle_handle_s'])}"
            f"｜上次发言：{ago(h['idle_reply_s'])}",
            f"处理异常累计 {h['errors']} 次｜被看门狗重启 {h['revives']} 次",
        ]
        return "\n".join(lines)

    def stop(self):
        self.stopping = True
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass

    # ── 对外 ──
    def submit(self, ev: dict):
        try:
            self.q.put_nowait(ev)
        except queue.Full:
            self.dropped += 1
            if self.dropped % 20 == 1:
                print(f"[warn] 队列已满，累计丢弃 {self.dropped} 条（模型太慢或事件洪峰）")

    def submit_later(self, ev: dict, delay: float) -> None:
        """定时把事件塞回队列。

        用 threading.Timer 在独立线程里等，绝不在 worker 里 sleep——那会把整个
        机器人卡死（worker 单线程，sleep 期间群里谁说话都不回）。到点后只做一次
        submit，真正的发送仍走 worker → deliver_webhook，跟即时投递完全同一条路。
        """
        t = threading.Timer(max(0.0, delay), self.submit, args=(ev,))
        t.daemon = True
        t.start()

    # ── NapCat API ──
    def api_call(self, action: str, **params):
        if self.a.dry_run:
            print(f"  [dry-run] 本该调用 {action}: {json.dumps(params, ensure_ascii=False)[:160]}")
            return None
        url = f"{self.api}/{action}"
        body = json.dumps(params, ensure_ascii=False).encode()
        headers = {"Content-Type": "application/json"}
        if self.a.token:
            headers["Authorization"] = f"Bearer {self.a.token}"
        req = urllib.request.Request(url, data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode() or "{}")
        except Exception as e:
            print(f"  [api] {action} 调用失败: {e}")
            return None

    def note_my_line(self, gid: str, text: str, now: float) -> None:
        """记一句自己发出去的原话，只在「被复读识别」里用。

        只留最近 60 条 / 20 分钟：复读判定要比的是「刚说过的」，留太久会把
        一小时前的旧话也算成当前队形。独立缓存、不落库、重启就忘——和 echo
        一样是当下队形，不值得跨天记。
        """
        t = (text or "").strip()
        if not t:
            return
        dq = self.my_lines.setdefault(str(gid), deque(maxlen=60))
        dq.append((now, t))
        while dq and now - dq[0][0] > 1200:
            dq.popleft()

    def reply(self, gid: str, text: str, msg_id: str | None = None,
              quote: bool = True, record_line: bool = True) -> str:
        """发群消息，返回 NapCat 给的 message_id（用作回写的幂等键）。

        返回空串 = **没发出去**。这个区分原来没有：不管成功失败都打印
        「[reply] 正文」，日志上看着发了，群里其实一条没有。排查「@ 了不回」
        时这种日志比没有日志更误导——它会让人去查模型和限流，而问题在网络或
        群禁言。现在失败打 [reply ✗] 并把 NapCat 的原始响应带出来。

        quote 决定要不要带「引用那条消息」：老版本只要给了 msg_id 就带，
        于是每条回复都是一块引用卡片。真人在群里聊起来不是这么说话的。
        取舍规则在 _quote_on()，这里只负责执行。
        """
        segs = []
        if msg_id and quote:
            segs.append({"type": "reply", "data": {"id": str(msg_id)}})
        segs.append({"type": "text", "data": {"text": text}})
        resp = self.api_call("send_group_msg", group_id=int(gid), message=segs)
        if self.a.dry_run:
            return ""
        # 用 message_id 是否存在判断成败：status 字段各家实现不一，但发成功了
        # 一定带 id。这是唯一能和「被风控拦下」区分开的信号。
        mid = str(((resp or {}).get("data") or {}).get("message_id") or "") \
            if isinstance(resp, dict) else ""
        if mid:
            self.t_reply = time.time()
        if not mid:
            print(f"  [reply ✗] 没发出去（{resp}）：{text[:60]}")
            return ""
        print(f"  [reply] {text[:80]}")
        self.note_my_mid(mid)
        # record_line=False 给「复读/调侃」这类自激路径用：它们发出去的话
        # 不该进原话缓存，否则群里有人跟着复读调侃句，会被二次识别成复读。
        if record_line:
            self.note_my_line(gid, text, time.time())
        return mid

    def note_my_mid(self, mid: str) -> None:
        """记下自己刚发出去的消息 id，只留最近 200 条、一小时内。

        引用回复基本都是即时的；留太多旧 id 会把「他回复我三小时前那句话」
        也算成在叫我——那已经不是对话，是考古。
        """
        if not mid:
            return
        now = time.time()
        self.my_mids[mid] = now
        if len(self.my_mids) > 200:
            for k in [k for k, v in self.my_mids.items() if now - v > 3600]:
                self.my_mids.pop(k, None)
            while len(self.my_mids) > 200:
                self.my_mids.pop(next(iter(self.my_mids)), None)

    def send_private(self, qq: str, text: str, msg_id: str | None = None) -> str:
        """私聊发消息。私聊只用于回设置命令，不参与记忆问答。

        NapCat 需要开启「私聊消息」事件上报，否则这里发得出去、收不到回复。
        """
        segs = []
        if msg_id:
            segs.append({"type": "reply", "data": {"id": str(msg_id)}})
        segs.append({"type": "text", "data": {"text": text}})
        try:
            resp = self.api_call("send_private_msg", user_id=int(qq), message=segs)
        except (TypeError, ValueError):
            print(f"  [api] 私聊失败：{qq!r} 不是 QQ 号")
            return ""
        print(f"  [reply→私聊 {qq}] {text[:60]}")
        if isinstance(resp, dict):
            return str(((resp.get("data") or {}).get("message_id")) or "")
        return ""

    # ── 回写 ──
    def safe_record(self, qq: str, nick: str, text: str, ts: float,
                    msg_id: str = "", src: str = "human"):
        """写库失败绝不影响回复——记忆是附加价值，回话才是主流程。"""
        if not self.live or not self.live.enabled:
            return None
        # 纯图占位符不进库：它不是谁说的话，只是流程补位。进了库就会被检索
        # 出来当「群里有人这么说过」，模型于是也照着说一句（真实踩过：
        # 机器人自己发了「（发了一张图）」，群里其实什么都没发）。
        if not strip_img_placeholder(text):
            print("  [live] 纯图消息不入库（没有文字内容）")
            return None
        try:
            return self.live.record(qq, nick, text, ts, msg_id, src)
        except Exception as e:
            print(f"  [live] 回写失败（不影响回复）: {type(e).__name__}: {e}")
            return None

    # ── 去重 / 限流 ──
    def is_dup(self, mid: str) -> bool:
        if not mid:
            return False
        now = time.time()
        if now - self.seen.get(mid, 0) < SEEN_TTL:
            return True
        self.seen[mid] = now
        if len(self.seen) > 800:
            for k in [k for k, v in self.seen.items() if now - v > SEEN_TTL]:
                self.seen.pop(k, None)
        return False

    # ── 正文开头的 uid 换成昵称 ──
    def relabel(self, row: dict) -> bool:
        """把正文开头的极简 uid（形如 "JI: 原神垫了七十小保底"）换成昵称。

        注意 uid 在 text 开头，不在 label 里——label 只有 [时间] 前缀，
        这是 qq_import.build_chunk_text 的约定。不换的话模型只能看到代号，
        没法知道「上次是谁说的」。

        机器人自己的回复要单独标成「我」：它和真人发言共用同一个 QQ 号（GT），
        只靠 uid 分不出来。不标的话模型会把自己的旧回答当成群友的证词去引用。

        返回 False 表示这条剥掉纯图占位符后什么都不剩（老库里存过「（发了一张
        图）」），调用方该把它丢掉——不然模型会把这句话当群友原话再复述一遍。
        """
        text = row.get("text") or ""
        m = LAB_UID.match(text)
        if not m:
            body = strip_img_placeholder(text)
            if not body:
                return False
            row["text"] = body
            return True
        uid = m.group(1)
        body = strip_img_placeholder(text[m.end():])
        if not body:
            return False
        meta = row.get("meta")
        if isinstance(meta, dict) and meta.get("src") == "bot":
            row["text"] = f"我（{self.nick.get(uid, uid)}）: {body}"
            return True
        nick = self.nick.get(uid)
        if not nick or nick == uid:
            row["text"] = f"{uid}: {body}"
            return True
        row["text"] = f"{nick}({uid}): {body}"
        return True

    # ── 主流程 ──
    def observe_profile(self, gid: str, qq: str, nick: str, text: str, ts: float,
                        at_list: list[str], reply_id: str, mid: str) -> None:
        """把这条消息喂给画像。纯本地统计，不调模型，失败也不影响回复。

        「在回复谁」需要先有一张 message_id → 发信人 的表：OneBot 的 reply 段
        只给被引用消息的 id，不给发信人。只留最近 400 条，够覆盖群里正常的引用
        范围；机器人自己的回复不进这张表（它在 reply() 里回写），所以「回复机器人」
        这个关系还原不到——那正好由 at_me 覆盖，不必重复记。
        """
        if not self.profile or not self.profile.enabled or not text:
            return
        if mid:
            self.mid_owner[mid] = qq
            self._mid_order.append(mid)
            while len(self._mid_order) > 400:
                self.mid_owner.pop(self._mid_order.popleft(), None)
        to_qq = self.mid_owner.get(reply_id, "") if reply_id else ""
        self.profile.observe(gid, qq, nick, text, ts, at_list=at_list, to_qq=to_qq)
        self._tick_reflect(gid)

    def _tick_reflect(self, gid: str) -> None:
        """按消息条数触发「自我认知」总结。

        默认关（portrait.self_enabled=false）时第一行就返回，零开销。开了也是
        每 portrait.self_every 条最多一次，portrait 内部还有 6 小时硬冷却——
        两道闸防的都是同一件事：把低频任务写成高频账单。
        """
        if not self.profile or not self.cfg.get("portrait.self_enabled", False):
            return
        if getattr(self.a, "dry_run", False):
            return                      # 本地打桩时不花真钱
        every = int(self.cfg.get("portrait.self_every", 200) or 200)
        n = int(self._reflect_count.get(gid, 0)) + 1
        if n < every:
            self._reflect_count[gid] = n
            return
        self._reflect_count[gid] = 0
        with BILL.mark(gid, "reflect"):
            self.profile.maybe_reflect(gid, M.chat, self.llm_args)

    def handle(self, ev: dict):
        # webhook 投递：外部脚本 POST 进来的文字/图片，只发到群，不进记忆库、
        # 不认命令、不触发模型、不扣白饭——它是「别人让我转达」，不是群聊。
        if ev.get("post_type") == "webhook_deliver":
            self.deliver_webhook(ev)
            return
        if ev.get("post_type") != "message":
            return

        mtype = ev.get("message_type")
        gid = str(ev.get("group_id") or "")
        qq = str(ev.get("user_id") or "")
        self_id = str(ev.get("self_id") or self.a.self_id or "")
        if not qq:
            return
        # 自己发的消息不在这里记：reply() 之后会单独回写（那里才拿得到
        # NapCat 返回的 message_id，作为幂等键更准）
        if self_id and qq == self_id:
            return
        # 命令行没给 --self-id 时，a.self_id 是空的（画像拿不到自己的号，
        # 「@机器人」就会被记成人际关系）。这里从事件里补一次，之后一直用。
        if self.profile and not self.profile.self_qq and self_id:
            self.profile.self_qq = self_id
        mid = str(ev.get("message_id") or "")
        if self.is_dup(mid):
            return

        # 单工作线程：一条消息慢下来（检索 + 模型常见 3~10 秒），后面的全在
        # 队列里等。等到 20 秒以上，人早就认定「@ 了不理我」了——日志里这条
        # 是唯一能把「没回」和「晚回」分开的证据，否则只能靠猜。
        t_ev = float(ev.get("time") or 0)
        if t_ev and time.time() - t_ev > 20:
            print(f"  [delay] 这条排队 {time.time() - t_ev:.0f}s 才轮到")

        at_me, text, at_list, reply_id = parse_rich(ev.get("message"), self_id)
        # 读图：图按消息走原有流程，不另开一套分支。
        # 注意：「有图」和「图能探活」是两回事。QQ 图床 URL 常失效，但即便
        # 探活失败，这条消息也是一个用户动作——尤其是 @ 我 + 一张图那种，
        # 把它当空消息丢掉，用户看到的就是「@ 了不理人」（真实踩过）。
        raw_imgs = extract_image_urls(ev.get("message"))
        has_image = bool(raw_imgs) or any(
            isinstance(s, dict) and s.get("type") == "image"
            for s in (ev.get("message") or []) if isinstance(s, dict))
        # 下载到本地再送给模型：QQ 图床 URL 带 rkey 会过期，交给 DeepSeek
        # 去 fetch 既不稳也泄露不了——本地文件转 data URL 最可靠。
        img_keys: list[str] = []
        img_fallback: list[str] = []       # 下载失败时退回旧行为（URL）
        if has_image and self.cfg.get("vision.enabled", True):
            for u in raw_imgs:
                data = self._download_image(u)
                key = self.vision.save(data, u) if data else ""
                if key:
                    img_keys.append(key)
                else:
                    img_fallback.append(u)
            print(f"  [img] 消息带图：本地存 {len(img_keys)} 张，"
                  f"下载失败 {len(img_fallback)} 张")
            # 描述不在这里生成：收图时还不知道这条会不会被回复。等确认要
            # 调模型（进窗口/被接话选中）时再生成，被丢掉的消息不花这份钱。
        elif has_image:
            img_fallback = raw_imgs         # 开关关了，退回 URL 模式
        if has_image and not text:
            # 纯图消息：给流程一个占位，否则会被当空消息丢掉，连 @ 都一起没了。
            # 记忆库里只留这句，图片字节和 URL 都不进库。
            text = IMG_PLACEHOLDER
        # 命令先认出来，不管有没有 @：
        #   · 只在动词白名单里才算命令，所以「#今天的天气」照常走检索，不会被吞
        #   · 命令一律不进记忆库，否则以后搜「群」会命中一堆配置命令
        line = self.admin.match(text)

        if mtype == "private":
            # 私聊里「今日菜价」只有管理号能触发；别人发的一律静默，
            # 连「没权限」都不回——这个号在私聊只认管理号，回话本身就是信息。
            if self.VEG_WORD.match((text or "").strip()):
                if self.cfg.is_admin(qq):
                    self.reply_veg(qq, private=True)
                else:
                    print(f"  [veg] 忽略 {qq} 的「今日菜价」（非管理号）")
                return
            # 自定义图在私聊只认管理号：词表里可能有「狗」这种，谁私聊发一句
            # 都能拿到图，等于把图库对全网开放。
            if self.try_custom(qq, text or "", private=True):
                return
            self.on_private(qq, line, mid, reply_id=reply_id)
            return

        if mtype != "group" or not gid:
            return
        # 既不在应答群、也不在只听群：完全静默，连消息都不记（记了就是脏数据）。
        # 这也意味着管理命令只在生效群里有效——要管别的群请走私聊。
        if not self.cfg.watches(gid):
            return

        # ── 「屏蔽」：管理员引用机器人发的那张图回两个字 ──
        #
        # 拦截点必须在这里：再往下就是记库、进上下文、回精力、开窗口。
        # 这是操作指令，不是聊天内容——写进记忆库以后，检索里会出现一堆
        # 「屏蔽」，它自己也会学着用这个词回话。
        # 非管理号发的一律完全忽略：不回、不记、不进上下文、不动精力。
        # ── 「今日菜价」：群里 @ 触发，私聊只有管理号能触发 ──
        # 和「屏蔽」一样，这是指令不是聊天内容：不进记忆库、不进上下文、
        # 不动精力和白饭，否则检索里会出现一堆「今日菜价」。
        if self.VEG_WORD.match((text or "").strip()):
            if at_me:
                self.reply_veg(gid)
            return

        _word = (text or "").strip()
        if _word in ("屏蔽", "解除屏蔽"):
            if not self.cfg.is_admin(qq):
                print(f"  [meme] 忽略 {qq} 的「{_word}」（非管理号，静默）")
                return
            _sender = ev.get("sender") or {}
            _nick = _sender.get("card") or _sender.get("nickname") or ""
            self._handle_block(_word, gid, qq, _nick, reply_id, mid)
            return

        # ── 「@ 了我」的另外两个来源 ──
        # 原来只认 at 段里 qq == self_id 这一种，于是两种很常见的情形成了
        # 彻底的黑盒：① QQ 里长按消息选「回复」根本不会自动带 @；② at 段里
        # 的号带全角数字或前导零时 == 比不过。两者的表现完全一样——群里明明
        # 在叫我，日志里一行都没有——只能靠猜。
        raw_at = raw_at_qqs(ev.get("message"))
        # 真的 @（at 段里就是我）和「引用回复」要分开记：前者是使唤，后者只是
        # 接着这句话往下说。混在一起，正常引用聊一晚上会被判成被连喊到七次。
        real_at = at_me
        if not at_me and reply_id and reply_id in self.my_mids:
            if self.cfg.get("reply.quote_as_at", True):
                at_me = True
                print(f"  [at] {qq} 引用回复了我刚发的那条，按被叫处理")
            else:
                print(f"  [at?] {qq} 引用回复了我，但 reply.quote_as_at 关着，不回")
        if not at_me and self.cfg.get("log.at_probe", True):
            near = near_self_id(self_id, raw_at)
            if near:
                print(f"  [at?] @ 名单里是 {near!r}，我的号是 {self_id!r}，"
                      f"不完全相等所以没认出来")
        if self.cfg.get("log.recv", False):
            print(f"  [recv] 群{gid} {qq} @我={int(at_me)}"
                  f" @名单={raw_at or '无'} 引用={reply_id[:8] or '-'}"
                  f" {len(text or '')}字 {(text or '')[:24]}")

        # 管理命令只认私聊：群里发命令一律不回应，连 @ 了也不回应。
        # 原来这里是「@ 了就执行并回复」，于是 #表达 学 在群里回了一句
        # 「只能在私聊触发」——那句提示看着像友好，实际三头不占好：
        # 在「除投喂不主动说话」的群里又发了一次言、把管理入口的存在
        # 告诉所有人（等于教人试探）、还让人以为这条命令本来就该在群里用。
        # 静默才是对的；真要发命令，私聊。
        #
        # 命令也不进画像：它不是聊天内容。#状态/#设置 这些词一旦进了词表，
        # 「这个群常这么说」就会冒出一堆配置命令。
        if line is not None:
            return

        # ── 自定义图：词命中就发那张 ──
        # 放在这里而不是更前面，两个原因：
        #   · at_me 已经在上面补齐了（引用回复也算被叫），@ 判得准；
        #   · 仍然在记库、进上下文、动精力之前——这是「人自己挂的图」，
        #     不是聊天内容，写进记忆库会让检索里全是关键词，机器人也会
        #     学着用这些词回话。
        # 群里必须 @ 才认：否则「狗」这种一两个字的词几乎每屏都会命中，
        # 机器人就成了刷图机。
        if self.try_custom(gid, text or "", private=False, msg_id=mid,
                           at_me=at_me):
            return

        # 画像采集放在「群已经在看」之后、按不说话分流之前：
        # 只听群的消息同样是这个群的社会关系，漏掉它会让画像缺一大块。
        ts_pf = ev_ts(ev)
        sender_pf = ev.get("sender") or {}
        self.observe_profile(gid, qq,
                             sender_pf.get("card") or sender_pf.get("nickname") or "",
                             text, ts_pf, at_list, reply_id, mid)

        # 只听群：把聊天攒进记忆，然后到此为止。
        # 不结算白饭、不认投喂、不认命令、不接话、不主动冒泡——「不发言」必须
        # 是零输出，命令的回复也算发言。
        if not self.cfg.in_group(gid):
            if self.cfg.get("record.all") or at_me:
                sil_ts = ev_ts(ev)
                s_sender = ev.get("sender") or {}
                sil_nick = s_sender.get("card") or s_sender.get("nickname") or ""
                if self.safe_record(qq, sil_nick, text, sil_ts, mid, "human"):
                    # 标出「这条 @ 了我」：只听群里 @ 是不会有任何回应的，
                    # 不写清楚的话，现场看到的就是「@ 了不理人」。
                    print(f"  [live] 记下 {qq} 的 {len(text)} 字"
                          f"（只听群，不回应{('；这条 @ 了我' if at_me else '')}）")
            return

        ts = ev_ts(ev)
        sender = ev.get("sender") or {}
        nick_now = sender.get("card") or sender.get("nickname") or ""

        # 白饭按流逝的时间结算：纯本地算术，不调模型
        self.persona.settle(gid, ts)

        # 投喂先认。这是玩法的一部分，任何群成员都能喂，不走管理权限。
        fed = self.detect_feed(gid, qq, nick_now, text, ts)
        if fed and self.profile:
            self.profile.note_feed(gid, qq)

        # 回写要放在「是否 @ 我」之前：群里没 @ 机器人说的话同样是记忆。
        wrote_mid = None
        if self.cfg.get("record.all") or at_me:
            wrote_mid = self.safe_record(qq, nick_now, text, ts, mid, "human")
            if wrote_mid:
                print(f"  [live] 记下 {qq} 的 {len(text)} 字")

        # 所有消息都进短期窗口，不只是被回的那些。「刚才在聊什么」要是只收
        # 自己的发言，串起来就是一段独角戏，插话必然接得莫名其妙。
        #
        # 顺序要紧：先记账（聊天记录 + 精力回血），再判断要不要说话。
        # 精力按「群里有多少人在说话」恢复，和「有没有人投喂」无关——
        # 这就是白饭与精力分家的落点。
        if text:
            # ctx 里带图片标记，供下次对话拼 image_url 块。记忆库那边只存
            # 占位文本（见 write_live），不落 URL 更不落字节——图会过期，
            # 存了也是死链，还白占库。
            #
            # 纯图消息的占位符不进 ctx：图本身由标记表示，再留一句
            # 「（发了一张图）」就是同一件事说两遍，而且它长得像动作描写，
            # 模型会当成自己的句式照抄（见 strip_img_placeholder 的说明）。
            marks = [image_mark(k) for k in img_keys]
            ctx_text = strip_img_placeholder(text)
            if marks:
                ctx_text = (ctx_text + " " + " ".join(marks)).strip()
            elif not ctx_text:
                # 图没下下来（URL 失效 / 开关关了）：至少留一个「这里本来有图」，
                # 否则这句在窗口里等于空行，模型以为他什么都没发。
                ctx_text = "[图，没取到]"
            self.persona.push_ctx(gid, nick_now or qq, ctx_text, ts)
        self.persona.note_activity(gid, 1, ts)

        # 这个人正在连发（合并槽里还有他的上一句）→ 这条并进去，不再重新判断。
        # 不并的话，他补的第二句没 @，就会被当成「新话题」丢掉，
        # 前面等的那两秒等于白等。
        pkey = (str(gid), str(qq))
        # 投喂意图（含太急被挡的）不进合并槽：它要么即时道谢、要么即时
        # 回一句「别急」，都不是「等人把话说完」的那类补充。原来太急的
        # #投喂 fed=0 被并进去，最后当普通聊天回、还倒扣一碗。
        if pkey in self.pending and text and not fed and not getattr(self, "_feed_hurry", False):
            prev = self.pending[pkey]
            if at_me:
                self._echo_break(gid)
                self.detect_mood(gid, text, ts)
                if self.profile:
                    self.profile.note_at_bot(gid, qq)
                n_at = self.persona.note_at(gid, ts, real=real_at)
                if self.persona.at_fine_due(gid, n_at, ts):
                    # 幅度要能跨过「闹小脾气」的门槛（v ≤ -0.30），否则日志喊着
                    # 「烦躁值上去了」，`#状态` 里却还是「平常 v=-0.22」。
                    self.persona.bump(gid, dv=-0.34, da=0.18, now=ts,
                                      reason=f"十分钟内被喊了{n_at}次")
                    print(f"  [mood] 连着被喊 {n_at} 次，烦躁值上去了")
            elif prev["mode"] == "follow":
                # 窗内的人继续补话 → 主人物计时往后推。
                # 注意不能把 join 也带上：join 的人还没被判定过，这一步会
                # 把他直接写进名单，等于「插话判定」被绕过去了。
                self._conv_join_member(gid, qq, ts, nick_now or "")
            self._pending_add(gid, qq, nick_now or qq, text, ts,
                              "reply" if at_me else prev["mode"], reply_id, wrote_mid)
            return

        if at_me:
            mode = "reply"
            # 被叫是打断：连着数到一半的队形就此作废，否则「A A @我 A A」也会
            # 凑满四次复读，可中间早就有人岔过话了。
            self._echo_break(gid)
            self.detect_mood(gid, text, ts)
            if self.profile:
                self.profile.note_at_bot(gid, qq)
            n_at = self.persona.note_at(gid, ts, real=real_at)
            if self.persona.at_fine_due(gid, n_at, ts):
                # 规则里「讨厌被使唤、被一直催」要在状态上真体现，否则只是句空话。
                # 用 bump 而不是 set_mood：被催的烦躁是叠上去的，不该把原本
                # 「有点高兴」整个抹成「闹脾气」。幅度 −0.34 是为了从静息点一步
                # 跨过 −0.30 的门槛，−0.22 那版根本触发不了「闹小脾气」。
                self.persona.bump(gid, dv=-0.34, da=0.18, now=ts,
                                  reason=f"十分钟内被喊了{n_at}次")
                print(f"  [mood] 连着被喊 {n_at} 次，烦躁值上去了")
        elif fed:
            # 投喂即时回，不进合并槽：谢谢是即时的，等两秒反而显得迟钝。
            self._echo_break(gid)
            # 1.27：连喂 / 碗满时不用模型反复道谢，分档直发一句短话。
            # 命中就结束；普通单次投喂照旧走 answer(feed)。
            scene = self.feed_scene(gid, qq, ts)
            if scene:
                if self.feed_scene_reply(gid, scene, ts):
                    self.last_reply[(gid, qq)] = time.time()
                return
            if self.answer(gid, qq, nick_now, text, mid, "feed", fed, wrote_mid):
                self.last_reply[(gid, qq)] = time.time()
            return
        elif getattr(self, "_feed_hurry", False):
            # 喂太急（gap 内，本轮没加碗）：原来 fed=0 会掉进下面的 follow
            # 被合并，最后模型还当投喂谢一句、倒扣一碗（日志真实踩过）。
            # 现在单独挡下来，回一句「别急」，同样不扣饭不进模型。
            if self.feed_scene_reply(gid, "hurry", ts):
                self.last_reply[(gid, qq)] = time.time()
            return
        elif self.try_echo(gid, text, ts):
            # 复读是自成一路的发言：不发模型、不扣饭、不占主动额度，发完就结束
            return
        elif self.try_mimic(gid, text, ts):
            # 照抄我刚说的话：调侃一句 + 表情包，也是自成一路。放在 hold
            # 之前——日志里这种复读常被「有人在连发」吞掉，等于毫无反应；
            # 但它不动窗口/计数/饭，只是插一句旁白，不算打断正在聊的人。
            return
        elif self._pending_has(gid, exclude=qq) and not self._conv_member(gid, qq, ts):
            # 有人正在连发。这会儿插一句就是打断——「等他说完」这件事，
            # 不只对被 @ 的那条生效，对自己想接话的每条都生效。
            #
            # 但窗口里的人不受这条约束：那是正在跟它说话的对象，凭什么要
            # 等一个还没被判定进来的插话者的两秒静默。
            print(f"  [hold] 有人在连发，这条先不接（{qq}）")
            return
        else:
            w = self._conv_get(gid, ts)
            if w is not None:
                members = w.get("members") or {}
                if str(qq) not in members:
                    # 窗户里在聊，这位是新面孔。**这里有窗口就不做随机接话**：
                    # 先问一句「他说的跟正在聊的是不是一件事」，是就并进来，
                    # 不是就一声不吭。原来走 8% 抽签，等于谁都能把话头拽走。
                    if not self.cfg.get("follow.join", True):
                        print(f"  [hold] 正跟 {w.get('lead')} 聊着，"
                              f"{qq} 这句不插")
                        return
                    mode = "join"
                else:
                    self._conv_join_member(gid, qq, ts, nick_now or "")
                    replied = int(w.get("replied") or 0)
                    abs_max = int(self._win_cfg(w, "abs_max", 30))
                    if abs_max > 0 and replied >= abs_max:
                        print(f"  [follow] 本轮已连回 {replied} 条，收工")
                        self._conv_close(gid, f"到绝对上限 {abs_max} 条")
                        return
                    if self.cfg.get("follow.hard", True):
                        mode = "follow"
                    else:
                        # 软档：不走「每条都判断」，只把概率抬一截再抽。
                        # 硬档容易显得每条都想接，软档像碰运气，各有各的场景。
                        chance = float(self.cfg.get("follow.chance", 0.35) or 0)
                        chance *= self.persona.energy_factor(gid, ts)
                        if chance <= 0 or random.random() > chance:
                            return
                        mode = "follow"
            else:
                if not self.should_chatter(gid, nick_now or qq, text, ts):
                    return
                mode = "chatter"

        # 冷却、限流、模型判断全部推迟到真正发的时候（_dispatch）：
        # 合并期间可能又来了两句，现在判一遍、两秒后再判一遍是白花钱。
        self._pending_add(gid, qq, nick_now or qq, text, ts, mode, reply_id, wrote_mid)

    # ── 静默：被嫌话多 / 叫安静后，闭嘴一阵子 ────────────
    def wants_quiet(self, text: str) -> bool:
        """这句话是不是在嫌话多 / 叫它安静。本地识别，零调用。"""
        if not self.cfg.get("chatter.quiet_enabled", True):
            return False
        if float(self.cfg.get("chatter.quiet_seconds", 300) or 0) <= 0:
            return False
        t = (text or "").strip()
        # 太长的不算：一整段话里偶尔出现「话多」多半是在聊别的事，
        # 真正的「你闭嘴 / 话有点多」都是短句。
        return bool(t) and len(t) <= 40 and bool(QUIET_RE.search(t))

    def quiet_left(self, gid: str, now: float) -> float:
        """这个群静默还剩多少秒。0 = 没在静默。"""
        if not self.cfg.get("chatter.quiet_enabled", True):
            return 0.0
        # 时长被改成 0 也算关：已经在静默中的群立刻恢复，不用等到期。
        if float(self.cfg.get("chatter.quiet_seconds", 300) or 0) <= 0:
            return 0.0
        end = float(self.quiet_until.get(str(gid)) or 0)
        return max(0.0, end - now)

    def start_quiet(self, gid: str, now: float) -> None:
        """那句「好好道别」发出去之后调用：开始静默。"""
        sec = float(self.cfg.get("chatter.quiet_seconds", 300) or 0)
        if sec <= 0:
            return
        self.quiet_until[str(gid)] = now + sec
        print(f"  [quiet] 说了句收尾的话，静默 {int(sec)}s 不再开口"
              f"（被 @ 仍会回）")

    # ── 情绪识别（只认最明显的两类）─────────────────────
    def detect_mood(self, gid: str, text: str, now: float) -> None:
        """被夸 → 愉悦度上去，被欺负 → 愉悦度下来。

        只有这两类能在本地可靠识别。更细腻的判断（是不是在阴阳、是不是在开玩笑）
        交给模型自己在台词里处理，写死规则只会越判越错。

        用 bump 叠增量而不是整块替换：这样「连着被夸三次」会真的越来越飘，
        「刚被喂过又挨了一句」也不会一下从高兴跳到委屈。
        """
        t = (text or "").strip()
        if not t:
            return
        if PRAISE_RE.search(t):
            self.persona.bump(gid, dv=+0.22, da=+0.04, now=now, reason="被夸了")
            print("  [mood] 被夸，愉悦度 +0.22")
        elif TEASE_RE.search(t):
            # 同理：−0.26 差 0.02 到「委屈」的门槛（v ≤ −0.28），单次被说一句
            # 会显示成「平常」，只剩一句 reason 挂在那儿。
            self.persona.bump(gid, dv=-0.34, da=-0.08, now=now, reason="被欺负了")
            print("  [mood] 被说了一句，愉悦度 -0.34")

    # ── 投喂白饭 ─────────────────────────────────────────
    def detect_feed(self, gid: str, qq: str, nick: str, text: str,
                    now: float) -> float:
        """识别投喂，返回实际加了几碗（0 = 这次没喂）。

        两种力度：#投喂 是命令形态，加得多；聊天里顺口提到加得少。
        同一个人 feed_gap_s 秒内只能喂一次，否则连发十句就刷满了。

        1.27 起顺带记两件给 handle 用的当下状态（单线程串行，无并发问题）：
          · self._feed_hurry：这次是投喂意图但被间隔挡了（没加碗）；
          · self._feed_by：同人窗口内成功投喂的时间戳，给「又喂」档用。
        """
        self._feed_hurry = False
        t = (text or "").strip()
        if not t:
            return 0.0
        if FEED_CMD_RE.match(t):
            amount = float(self.cfg.get("persona.feed_command", 10))
        elif FEED_WORD_RE.search(t) and len(t) <= 30:
            amount = float(self.cfg.get("persona.feed_text", 3))
        else:
            return 0.0
        if amount <= 0:
            return 0.0
        bowl, ok = self.persona.feed(gid, amount, qq=qq, now=now)
        if not ok:
            # 文案里别写死 60：feed_gap_s 是可以 #设置 投喂间隔 改的，
            # 用户设成 10 秒后日志还在喊「60 秒内」会让人以为设置没生效
            # （真实踩过）。显示真实间隔，排查才有意义。
            gap = float(self.cfg.get("persona.feed_gap_s", 60) or 0)
            self._feed_hurry = True
            print(f"  [feed] {nick or qq} 投喂太急（{gap:g} 秒内已喂过），忽略")
            return 0.0
        print(f"  [feed] {nick or qq} 投喂 +{amount:g} 碗 → {bowl:g}/{self.cfg.get('persona.bowl_max', 40)}")
        # 记这个人在窗口内投喂成功几次，给「又是你」档用。只留窗口内的，
        # 防长期运行攒成大对象。
        win = float(self.cfg.get("persona.feed_again_window_s", 600) or 0)
        if win > 0 and qq:
            dq = self._feed_by.setdefault(str(gid), {}).setdefault(str(qq), deque())
            dq.append(now)
            while dq and now - dq[0] > win:
                dq.popleft()
        return amount

    def feed_scene(self, gid: str, qq: str, now: float) -> str:
        """这次投喂属于哪一档：hurry（喂太急）/ full（碗快满）/ again（连喂多次）。

        前提：detect_feed 本次真的认出是投喂（_feed_hurry 或 _feed_by 有动静），
        由 handle 在调用 detect_feed 之后进来问。返回空串 = 普通单次投喂，
        照旧走模型道谢。三档从急到缓判，命中一个就停：
          · hurry：被间隔挡了、根本没加碗——回一句挡回去，别当投喂谢；
          · full：碗到上限附近（feed_full_ratio×上限），回「吃不下」；
          · again：同一人在窗口内喂够 N 次，回「又是你」。
        开关 persona.feed_scene_enabled，默认开。
        """
        if not self.cfg.get("persona.feed_scene_enabled", True):
            return ""
        if getattr(self, "_feed_hurry", False):
            return "hurry"
        cap = float(self.cfg.get("persona.bowl_max", 40) or 0)
        bowl = self.persona.bowl_state(gid, now)[0]
        ratio = float(self.cfg.get("persona.feed_full_ratio", 0.9) or 0)
        if cap > 0 and ratio > 0 and bowl >= cap * ratio:
            return "full"
        win = float(self.cfg.get("persona.feed_again_window_s", 600) or 0)
        need = max(2, int(self.cfg.get("persona.feed_again_n", 3) or 0))
        dq = (self._feed_by.get(str(gid)) or {}).get(str(qq)) or ()
        if win > 0 and sum(1 for t in dq if now - t <= win) >= need:
            return "again"
        return ""

    def pick_feed_line(self, gid: str, scene: str) -> str:
        """从该档话术池抽一句没在最近用过的，避免连着两次投喂说同一句。"""
        pool = FEED_SCENE_POOLS.get(scene) or ()
        if not pool:
            return ""
        key = f"{gid}:{scene}"
        recent = self._feed_pool_recent.get(key)
        if recent is None:
            recent = deque(maxlen=4)
            self._feed_pool_recent[key] = recent
        cand = [x for x in pool if x not in recent]
        if not cand:
            recent.clear()
            cand = list(pool)
        line = random.choice(cand)
        recent.append(line)
        return line

    def feed_scene_reply(self, gid: str, scene: str, now: float) -> bool:
        """分档短话直发：不引用、不进 ctx、不入库、不扣饭、不占主动额度。

        和 try_mimic 一样是「旁白」性质的一句话——它只是对这次投喂的即时反应，
        不该混进模型上下文诱导下一轮照抄，也不该触发被复读识别。
        """
        line = self.pick_feed_line(gid, scene)
        if not line:
            return False
        rid = self.reply(gid, line, quote=False, record_line=False)
        if not rid:
            return False
        print(f"  [feed:{scene}] {line}（直发，零模型不扣饭）")
        return True

    def feed_thanks_refs(self, gid: str, n: int = 3) -> str:
        """给单次投喂的 prompt 塞几句随机参考，模型才不会每次都同一句。"""
        recent = self._feed_thanks_recent.get(str(gid)) or ()
        pool = [x for x in FEED_THANKS_REFS if x not in recent] or list(FEED_THANKS_REFS)
        if len(pool) <= n:
            picked = pool
        else:
            picked = random.sample(pool, n)
        return "、".join(f"「{x}」" for x in picked)

    def feed_reply_note(self, gid: str, text: str) -> None:
        """记一句发出去的投喂回复，给下次去重用。"""
        dq = self._feed_thanks_recent.setdefault(str(gid), deque(maxlen=8))
        dq.append(text)

    def feed_reply_too_similar(self, gid: str, text: str) -> bool:
        """这句投喂回复是不是和最近的几乎一样（去重用）。"""
        t = (text or "").strip()
        for prev in self._feed_thanks_recent.get(str(gid), ()):
            if t == prev:
                return True
            if difflib.SequenceMatcher(None, t, prev).ratio() >= 0.82:
                return True
        return False

    # ── 复读（+1）────────────────────────────────────────
    def _echo_break(self, gid: str) -> None:
        """打断队形：连着的计数清零，但保留「上次复读的是哪句、什么时候」。

        保留冷却是为了防绕过：A 刷四遍被复读 → 有人 @ 我一下 → 再刷四遍，
        如果这里连冷却记录一起删了，十秒内就能骗出第二句复读。
        """
        st = self.echo.get(gid)
        if st:
            st["text"] = ""
            st["n"] = 0

    def try_echo(self, gid: str, text: str, now: float) -> bool:
        """群里同一句话连着刷够次数时，跟着重复一句。返回是否已经复读。

        为什么单开一条路，而不是塞进 answer()：复读不需要检索、不需要人格、
        不需要理解——它就是「同一个字符串看到第 N 次，把它发回去」。走 answer
        要多一次模型调用（一秒多、几分钱），而且会吃掉一碗白饭、占掉一次每小时
        主动上限。后者是最要命的：群里刷得最欢的时候恰好是限流最容易触顶的时候，
        于是「该复读时复读不了」变成常态。所以这里明确不碰 charge_bowl、
        不碰 note_chatter。

        只复读「干净的一整句」：
          · 带 CQ 码（图片/表情）的不复读，那串码发回去会变成刷图
          · 以命令前缀开头的不复读，机器人发一句 # 开头的话太像在应命令
          · 超过 echo_max_len 的不复读，长句复读像抽风

        冷却按「同一句话」算：一群人把同一句刷二十遍，不能每满四次就复读一次，
        否则它就变成那个刷屏的人。同一句隔 echo_gap_min 分钟才复读第二遍。
        """
        if not self.cfg.get("chatter.echo_enabled", True):
            self._echo_break(gid)
            return False
        # 复读也是「开口」：静默期跟着队形刷一句同样算打扰。
        if self.quiet_left(gid, now) > 0:
            self._echo_break(gid)
            return False
        t = (text or "").strip()
        # 纯图消息：收图时正文被补成 IMG_PLACEHOLDER（「（发了一张图）」），
        # 那不是谁说的话，是流程内部补位。真实踩过：几个人各发一张图，占位符
        # 文本一模一样，try_echo 把它们当成「同一句刷了 4 次」，直接 reply 复读
        # 出去——群里就看到机器人发了一句「（发了一张图）」，图却一张没发。
        # 出口闸 clean_reply 只守着 answer()，复读走的是另一条路，所以在这里
        # 单独拦。用统一的 strip_img_placeholder 识别，和入库/上下文同一口径。
        # 这里不调 _echo_break：图是另一种消息类型，对「真人那句话」的复读队形
        # 应当透明——既不计数，也不清掉别人辛苦攒的计数。
        if not strip_img_placeholder(t):
            return False
        max_len = int(self.cfg.get("chatter.echo_max_len", 40) or 40)
        prefix = str(self.cfg.get("prefix", "#") or "#")
        if (not t or len(t) > max_len or CQ_ANY.search(t)
                or (prefix and t.startswith(prefix))):
            self._echo_break(gid)
            return False

        need = max(2, int(self.cfg.get("chatter.echo_repeat", 4) or 4))
        st = self.echo.get(gid) or {}
        if st.get("text") != t:
            # 换了内容：从这一句重新数。上次复读的是哪句、什么时候，要留着，
            # 否则「A 刷四遍 → 复读 → 隔一条 B → A 又刷四遍」会绕过冷却。
            self.echo[gid] = {"text": t, "n": 1,
                              "echoed": st.get("echoed", ""),
                              "echoed_at": st.get("echoed_at", 0.0)}
            return False

        st["n"] = int(st.get("n") or 0) + 1
        if st["n"] < need:
            return False

        gap = float(self.cfg.get("chatter.echo_gap_min", 10) or 0) * 60
        if gap > 0 and st.get("echoed") == t and now - float(st.get("echoed_at") or 0) < gap:
            st["n"] = 0          # 冷却期内又刷满，这次不接，等下一轮
            return False

        # 不带引用回复：复读是跟着队形说，不是针对第四个人说话，挂上引用
        # 反而变成「我在回他」，队形感就没了。
        # record_line=False：跟着队形复读的那句是「群里流行的话」，不是我的
        # 原创；记进原话缓存的话，echo 冷却期内别人继续刷同一句会被 try_mimic
        # 误判成「复读我」，蹦出一句「学我说话」——那不是被复读，是队形。
        self.reply(gid, t, record_line=False)
        st.update({"n": 0, "echoed": t, "echoed_at": now})
        # 复读也是「我说过的话」，要进短期窗口，否则「刚才在聊什么」会缺这一句。
        # 但不入库：四句一模一样的文本写进记忆库，只会给以后的检索多几条占位碎片。
        self.persona.push_ctx(gid, "我", t, time.time(), "bot")
        self.persona.save()
        print(f"  [echo] 「{t[:20]}」第 {need} 次，跟着复读一句（不扣饭、不占额度）")
        return True

    def pick_mimic_line(self) -> str:
        """抽一句没在最近用过的调侃，避免连着复读都回同一句。"""
        pool = [x for x in MIMIC_LINES if x not in self._mimic_recent]
        if not pool:
            self._mimic_recent.clear()
            pool = list(MIMIC_LINES)
        line = random.choice(pool)
        self._mimic_recent.append(line)
        return line

    def try_mimic(self, gid: str, text: str, now: float) -> bool:
        """有人照抄机器人自己刚说过的话时，轻调侃一句 + 发一张表情包。

        和 try_echo 的区别：try_echo 数的是「群里同一句话被刷了几次」，
        这里是「这句话是不是我刚发的原话」——哪怕只被复读一次也认。
        真实场景：机器人回了一大段，有人原样贴回来（多是调侃或玩梗），
        原来这条会被 follow 判「不回」或被 hold 掉，等于机器人毫无反应。

        不打乱当前对话节奏是硬约束，所以：
          · 不 @、不引用（quote=False），旁白式的一句，不指向复读者；
          · 不动 follow 窗口、pending、echo 计数——当前跟谁聊还跟谁聊；
          · 不进短期窗口、不入库、不扣饭、不占主动额度；
          · 自己发出去的调侃/表情包不进原话缓存（record_line=False），
            否则有人跟着复读调侃句会被二次识别，无限套娃。

        认「原话」的条件：正文去占位符后与机器人 20 分钟内发过的某条文字
        完全一致（去掉首尾空白），纯图占位符、带 CQ 码、命令一律不算。
        每群有冷却，同一波复读只回应一次。返回是否已回应。
        """
        if not self.cfg.get("chatter.mimic_enabled", True):
            return False
        # 静默期闭嘴：被嫌话多之后跟着复读调侃同样算打扰。
        if self.quiet_left(gid, now) > 0:
            return False
        t = (text or "").strip()
        if len(t) < int(self.cfg.get("chatter.mimic_min_len", 4) or 0):
            return False
        if not strip_img_placeholder(t) or CQ_ANY.search(t):
            return False
        prefix = str(self.cfg.get("prefix", "#") or "#")
        if prefix and t.startswith(prefix):
            return False

        cool = float(self.cfg.get("chatter.mimic_cooldown_s", 60) or 0)
        last = float(self.mimic_last.get(str(gid)) or 0)
        if cool > 0 and now - last < cool:
            return False

        # 在机器人原话缓存里找完全一致的。窗口默认 20 分钟，和 note_my_line
        # 的保留期一致；缓存已满时 deque 会自己挤掉最旧的。
        window = float(self.cfg.get("chatter.mimic_window_s", 1200) or 0)
        hit = ""
        for ts, line in reversed(list(self.my_lines.get(str(gid), ()))):
            if window > 0 and now - ts > window:
                break
            if line == t:
                hit = line
                break
        if not hit:
            return False

        # 两条一起发：先调侃短句，再一张表情包。都不引用、都不记原话。
        line = self.pick_mimic_line()
        one = self.reply(gid, line, quote=False, record_line=False)
        two = ""
        stem = self.pick_meme("misc")
        if stem:
            two = self.send_meme(gid, stem)
        if not one and not two:
            return False
        self.mimic_last[str(gid)] = now
        print(f"  [mimic] 有人复读我的原话「{hit[:20]}」→ 调侃+表情包"
              f"（不@、不切对话对象、不扣饭）")
        return True

    # ── 主动接话 ─────────────────────────────────────────
    def should_chatter(self, gid: str, nick: str, text: str, now: float) -> bool:
        """要不要自己冒出来接一句。四道闸门，任何一道不过就闭嘴。

        顺序是刻意的：先廉价的本地判断（配置关没关、消息够不够长、限流），
        最后才花那一次模型调用。反过来做，每条消息都要先掏钱再判断。
        """
        if not self.cfg.get("chatter.enabled"):
            return False
        if not text or len(text) < int(self.cfg.get("chatter.min_len", 6)):
            return False
        if not CQ_ANY.sub("", text).strip():      # 纯 CQ 码/纯图，没得接
            return False
        ok, why = self.persona.chatter_allowed(gid, now)
        if not ok:
            return False
        chance = float(self.cfg.get("chatter.chance", 0.08) or 0)
        # 没精神的时候不主动。这是精力的第二个落点：光在提示词里写
        # 「有点没劲」，模型该接还是接；把概率压下去，「累」才是真状态。
        try:
            chance *= self.persona.energy_factor(gid, now)
        except Exception:
            pass
        if chance <= 0 or random.random() > chance:
            return False
        print(f"  [chatter] 初筛通过（{chance:.0%}），问一句要不要接")
        if not self.cfg.get("chatter.judge"):
            return True
        return self.judge_chatter(gid, nick, text)

    def judge_chatter(self, gid: str, nick: str, text: str) -> bool:
        """让模型自己说要不要接。输出只有两个字，成本可以忽略。

        失败一律当「不接」：插话是锦上添花，判断不出来时宁可不说话。
        """
        ctx = self.persona.context_text(gid, 8) or "（还没聊起来）"
        prompt = CHATTER_JUDGE.format(context=ctx, nick=nick, text=(text or "")[:200])
        try:
            with BILL.mark(gid, "judge"):
                ans = M.chat([{"role": "user", "content": prompt}], self.llm_args,
                             temperature=0.0, max_tokens=12)
        except Exception as e:
            print(f"  [chatter] 判断失败，这次不接：{type(e).__name__}: {e}")
            return False
        s = (ans or "").strip()
        yes = ("不接" not in s) and ("接" in s)
        print(f"  [chatter] 模型回「{s[:8]}」→ {'接' if yes else '不接'}")
        return yes

    # ── 群名（用来让角色知道自己在哪）─────────────────────
    def speak_stats(self, gid: str, qq: str, days: int = 7) -> dict:
        """某个人最近 N 天的发言分布，给 #发言 用。

        和 #人物 的分工：#人物 给的是「累计画像」（一共说了多少、作息、口头禅、
        跟谁熟），答的是「这人是什么人」；这里答的是「最近还在不在、哪天说了几句」
        ——换班、潜水、突然活跃这类变化，累计数字是看不出来的。

        数据来自记忆库的原始消息（meta 里存了 uid、src），按本地日期分桶。
        只统计真人发言，机器人自己的回复不算。
        """
        out = {"nick": "", "qq": str(qq), "uid": "", "days": int(days),
               "total": 0, "chars": 0, "chars_max": 0, "daily": [],
               "hours": [0] * 24, "at_bot": 0, "got": 0, "feed": 0,
               "last_ts": 0.0, "err": ""}
        if not self.idx:
            out["err"] = "没接上成员索引"
            return out
        try:
            who = self.idx.resolve(str(qq)) or {}
        except Exception as e:
            out["err"] = f"{type(e).__name__}: {e}"
            return out
        uid = str(who.get("uid") or "")
        out["nick"] = str(who.get("nick_last") or "")
        out["qq"] = str(who.get("qq") or qq)
        out["uid"] = uid
        if not uid:
            return out

        # 指向机器人自己的那几个数（喊过几次、回过几次、喂过几碗）在画像表里，
        # 那里是累计值，够用。
        pf = getattr(self, "profile", None)
        if pf is not None and getattr(pf, "enabled", False):
            try:
                r = pf.conn.execute(
                    "SELECT at_bot_n, got_n, feed_n FROM members_profile"
                    " WHERE gid=? AND qq=?", (str(gid), out["qq"])).fetchone()
                if r:
                    out["at_bot"] = int(r["at_bot_n"] or 0)
                    out["got"] = int(r["got_n"] or 0)
                    out["feed"] = int(r["feed_n"] or 0)
            except Exception:
                pass

        since = time.time() - int(days) * 86400
        conn = getattr(self.store, "conn", None)
        if conn is None:
            out["err"] = "记忆库没打开"
            return out
        try:
            # meta 是 JSON：{"uid": "U...", "ts": ..., "src": "human"}。
            # 用 LIKE 而不是 json_extract：老版本 sqlite 不一定编进 JSON1，
            # 而这里最多几千行，LIKE 足够。
            cur = conn.execute(
                "SELECT created_at, length(text) AS n FROM memories"
                " WHERE scope=? AND created_at>=? AND meta LIKE ?"
                " ORDER BY created_at",
                (str(self.a.scope), since, f'%"uid": "{uid}"%'))
            rows = cur.fetchall()
        except Exception as e:
            out["err"] = f"{type(e).__name__}: {e}"
            return out

        prefix = len(uid) + 2          # 正文是「uid: 内容」，字数要把这个前缀扣掉
        by_day: dict[str, list] = {}
        for r in rows:
            try:
                ts = float(r[0])
                n = int(r[1] or 0)
            except (TypeError, ValueError, IndexError):
                continue
            text_chars = max(0, n - prefix)
            if text_chars <= 0:
                continue                   # 纯图片/表情：parse 成正文字空，不算发言
            out["total"] += 1
            out["chars"] += text_chars
            out["chars_max"] = max(out["chars_max"], text_chars)
            out["last_ts"] = max(out["last_ts"], ts)
            dt = datetime.fromtimestamp(ts, TZ)
            day = dt.strftime("%Y-%m-%d")
            slot = by_day.setdefault(day, [0, 0.0])
            slot[0] += 1
            slot[1] = max(slot[1], ts)
            out["hours"][dt.hour] += 1
        out["daily"] = sorted(
            ((d, v[0], v[1]) for d, v in by_day.items()), key=lambda x: x[0])
        return out

    def nick_history(self, qq: str) -> dict:
        """某个号的全部历史昵称（曾用名），最近用过的排在前面。

        数据来自导入库的 nick_history：每收到一条消息就记一次，所以「换过几个
        名字」是真实累积的，不需要谁去填。66.9% 的号换过名，最多的换过 69 个。
        """
        out = {"qq": str(qq), "current": "", "rows": [], "first": 0.0, "last": 0.0}
        if not self.idx:
            return out
        try:
            r = self.idx.conn.execute(
                "SELECT nick_last, first_seen, last_seen FROM members WHERE qq=?",
                (str(qq),)).fetchone()
            if r:
                out["current"] = r["nick_last"] or ""
                out["first"] = float(r["first_seen"] or 0)
                out["last"] = float(r["last_seen"] or 0)
            rows = self.idx.conn.execute(
                "SELECT nick, cnt, seen_at FROM nick_history WHERE qq=?"
                " ORDER BY seen_at DESC, cnt DESC", (str(qq),)).fetchall()
            out["rows"] = [(x["nick"], int(x["cnt"] or 1), float(x["seen_at"] or 0))
                           for x in rows]
        except Exception as e:
            print(f"  [nick] 查曾用名失败：{type(e).__name__}: {e}")
        return out

    def resolve_name(self, name: str) -> dict | None:
        """按名字找人，包含曾用名。给 #人物 的兜底用。

        画像库只存当前昵称，导入库的 nick_history 才有全部历史名字。
        """
        if not self.idx or not name:
            return None
        try:
            return self.idx.resolve(str(name).strip())
        except Exception:
            return None

    def group_name(self, gid: str) -> str:
        if gid in self.group_names:
            return self.group_names[gid]
        name = ""
        try:
            resp = self.api_call("get_group_info", group_id=int(gid))
            name = str(((resp or {}).get("data") or {}).get("group_name") or "")
        except Exception:
            name = ""      # 拿不到就算了，提示词里会写「这个群」
        self.group_names[gid] = name
        return name

    # ── 关于人的问题：走事实卡，不走检索 ──────────────────
    def recent_quotes(self, gid: str, qq: str, n: int = 5, hint: str = "") -> list[str]:
        """这个人最近说过的几句原话，按时间先后排。

        为什么要原话而不是「他说过 424 句」：模型认得一个人靠的是见过他怎么
        说话，不是在报表里读到一行统计。只给统计，它会客客气气地复述数字；
        给两句「这个料又断丝了 含水率超标」，它才知道这是个搞塑料米的。

        hint 是问句。给了就先挑「跟问句有共同词」的原话——「还记得我说的气泡
        问题吗」要的是他讲气泡那几句，不是他最近五句闲话。共词用二字切片的
        交集算，不需要分词器。

        查询走 memories 的正文前缀（每条记忆开头是 uid）+ ORDER BY id DESC，
        正常人是反向 rowid 扫描、几十毫秒返回；长期潜水的人会多扫一些——
        这条路径只在「问到我 / 问关系」时走，不在每条消息上。
        """
        if not self.store or not self.store.conn or not self.idx:
            return []
        who = self.idx.resolve(qq)
        uid = str((who or {}).get("uid") or "")
        if not uid:
            return []
        try:
            rows = self.store.conn.execute(
                "SELECT text FROM memories WHERE kind='note' AND scope=? AND text LIKE ?"
                " ORDER BY id DESC LIMIT ?",
                (self.a.scope, uid + ": %", max(int(n) * 8, 24))).fetchall()
        except Exception as e:
            print(f"  [person] 取原话失败: {type(e).__name__}: {e}")
            return []
        out: list[str] = []
        for r in rows:
            body = r["text"] or ""
            body = body.split(":", 1)[1] if ":" in body else body
            for seg in body.split(" / "):
                t = self.profile.clean_text(gid, seg) if self.profile else seg.strip()
                # 老库里纯图消息存成了「（发了一张图）」，那不是谁说的话
                t = strip_img_placeholder(t)
                if 2 <= len(t) <= 60:
                    out.append(t)
        if hint:
            qg = _bigrams(hint)
            scored = [(_overlap(qg, t), i, t) for i, t in enumerate(out)]
            hit = [x for x in scored if x[0] > 0]
            if hit:
                # 相关的那几句排前面，剩下的用新的补齐——只给一条会让模型
                # 把一件事当成他的全部，补几条才像一个活人。
                hit.sort(key=lambda x: (-x[0], -x[1]))
                rest = [t for s, _i, t in sorted(scored, key=lambda x: -x[1]) if s == 0]
                return ([t for _s, _i, t in hit] + rest)[:int(n)]
        return out[:int(n)][::-1]

    def person_block(self, gid: str, qq: str, text: str) -> tuple[str, str]:
        """「我是谁 / 你还记得我吗 / 老张是谁 / 咱俩什么关系」走这条路。

        返回 (确知事实, 旧话片段)。两样都不经过检索：
          · 事实来自画像库的结构化统计（认识多久、喂过几次、谁跟谁近）；
          · 旧话是这个人最近说过的原话。
        原来的做法是拿问句去检索四年历史，问「我是谁」召回的是「你是我他是
        你我是谁？」，问「咱俩什么关系」召回的是「咱就不说冷漠不冷漠」——
        字面分很高、语义全无关，模型拿到这些只能顺着问句编。
        """
        p = self.profile
        if not p or not p.enabled:
            return "", ""
        facts: list[str] = []
        try:
            facts += p.group_facts(gid)
            facts += p.member_facts(gid, qq)
            # 问句里点了别人名的（「老张最近怎么样」「他是不是你朋友」里的名字），
            # 把那个人的事实一起带上。只取第一个，多个人会把预算吃掉。
            for alias, oq in p.match_alias(gid, text, limit=1):
                if str(oq) == str(qq):
                    continue
                nm = p.nick_of(gid, oq) or oq
                facts.append(f"他说的「{alias}」是 {nm}（{oq}）。")
                facts += p.member_facts(gid, oq, terms=2)
            quotes = self.recent_quotes(gid, qq, 5, hint=text)
        except Exception as e:
            print(f"  [person] 拼事实卡失败（不影响回复）: {type(e).__name__}: {e}")
            return "", ""
        mem = "\n".join("- " + q for q in quotes) if quotes else ""
        return "\n".join(facts), mem

    def examples_block(self, gid: str, n: int | None = None,
                       drop_last: bool = False) -> str:
        """用这个群最近几句真人发言做示例。

        为什么必须是真人原话：提示词里写「简短、口语、别文艺」是形容词，
        模型会把它们理解成「比平时短一点」；给四条 6~15 字的真人发言，它才
        知道这个群的「短」是什么量级。示例是正向的，比十条禁令管用。

        drop_last 排掉窗口里最后一条——那是正在回应的这一句。不排的话示例里
        会出现「你还记得我吗」，模型可能把它当成一种该模仿的句式照抄一遍。
        """
        n = int(self.cfg.get("reply.few_shot", 4) if n is None else n)
        dq = self.persona.ctx.get(str(gid)) if self.persona else None
        if n <= 0 or not dq:
            return ""
        rows = list(dq)[:-1] if drop_last and len(dq) > 1 else list(dq)
        out: list[str] = []
        seen: set[str] = set()
        for _ts, _nick, text, src in reversed(rows):
            if src != "human":
                continue
            t = CQ_ANY.sub("", text or "").strip()
            # 图片标记是给多模态请求用的，不能当「真人原话示例」照抄
            t = IMG_MARK.sub("", t).strip()
            # 纯图占位符同样不能当示例：模型会把「（发了一张图）」当成这个群
            # 说话的动作格式，对着它回一句一模一样的（真实踩过）。
            t = strip_img_placeholder(t)
            if not (2 <= len(t) <= 40) or t in seen:
                continue
            seen.add(t)
            out.append(t)
            if len(out) >= n:
                break
        return "\n".join("- " + t for t in reversed(out))

    # ── 生成并发送（四种来源共用）─────────────────────────
    def answer(self, gid: str, qq: str, nick_now: str, text: str,
               mid: str = "", mode: str = "reply", fed: float = 0.0,
               wrote_mid: str | None = None,
               ctx_skip: set | None = None,
               img_keys: list[str] | None = None) -> bool:
        """被叫 / 被投喂 / 自己插话 / 会话窗口跟进 走同一条生成路径。

        投喂和主动都不检索四年历史：投喂那句「#投喂」本身没有检索价值；自己
        插话靠的是【刚才在聊什么】，那在短期上下文里，不在旧档案里。

        ctx_skip 是「连发合并」的那几条消息的时间戳：它们已经在 user 段里
        逐行列出，上下文里再出现一遍，模型会当成讲了六遍。

        返回「这次到底有没有真的发出去」。调用方拿它决定要不要记发言冷却——
        返回 False 的几种情况（模型空回、发消息失败、dry-run）都不该占冷却。
        """
        who = self.idx.resolve(qq) if qq else None
        uid = "" if (not qq or qq == str(self.a.self_id)) else ((who or {}).get("uid") or "")
        nick = ((who or {}).get("nick_last") or "") or nick_now or qq
        tag = f"{nick}({qq})" if nick and qq else (nick or "群里的人")
        label = {"reply": "被叫", "feed": "投喂", "chatter": "插话",
                 "follow": "接着聊", "join": "插话跟进",
                 "idle": "自己冒泡", "sneak": "偷吃"}.get(mode, mode)
        print(f"\n[ask:{label}] {tag}: {(text or '')[:40]}")

        # 静默期：被 @（reply）和投喂（feed）是「有人正找它 / 正喂它」，
        # 照常回；其余都是它自己想开口（跟着聊、插话、冒泡、偷吃），闭嘴。
        # 拦截放在这里而不是 handle：所有发言最终都过 answer，一处挡全。
        if mode not in ("reply", "feed") and self.quiet_left(gid, time.time()) > 0:
            print(f"  [quiet] 静默中，{label}不开口（被 @ 仍会回）")
            return False

        if mode == "reply" and not text:
            return bool(self.reply(gid, "干嘛呀…", mid or None,
                                   quote=self._quote_on(mode, "干嘛呀…", gid)))

        # 这句是不是「嫌话多/叫安静」——发出成功后才开始静默（见下面两个出口）。
        go_quiet = self.wants_quiet(text) and mode not in ("feed", "idle", "sneak")

        memory = ""
        facts = ""
        person_q = False
        # 刚发过表情包、对方又在问「这什么梗」——文案就在手边，先把它递进去。
        # 放在事实卡判定之前：这不是「关于这个人的事实」，是「这张图是什么」。
        _meme_block = self.meme_facts(gid, text)
        if mode == "reply" and text:
            # 问「我是谁 / 记得我吗 / 咱俩什么关系」这类，检索一定会跑偏：问句
            # 里全是最常见的虚词，命中什么全凭运气。这条路改成读事实卡。
            person_q = (bool(self.cfg.get("reply.person_facts", True))
                        and bool(PERSON_Q.search(text)))
            if person_q:
                t0 = time.time()
                facts, memory = self.person_block(gid, qq, text)
                print(f"  [person] 事实卡 {len(facts)} 字、"
                      f"原话 {memory.count(chr(10)) + 1 if memory else 0} 条，"
                      f"{int((time.time() - t0) * 1000)}ms")
            else:
                mins = float(self.cfg.get("reply.min_score", 0.0) or 0.0)
                t0 = time.time()
                # 向量检索：只在「配了 embed 模型」且「库里真有向量」时才发请求。
                # 少这一道判断，会出现最费解的浪费——每句话都调一次 embeddings，
                # 结果一条也召回不到，因为库里 embed 全是 NULL。
                qvec = None
                if self._vec_ready and self.cfg.get("reply.embed", True):
                    try:
                        vs = M.embed([text], self.llm_args)
                        qvec = vs[0] if vs else None
                    except Exception as e:
                        print(f"  [search] 查询向量失败，退回词法：{type(e).__name__}: {e}")
                rows = self.store.search(text, scope=self.a.scope,
                                         k=int(self.cfg.get("reply.k", 8)), qvec=qvec)
                # 排除刚才写进去的那条提问本身：它和 query 字面几乎一样，必然排第一
                if wrote_mid:
                    rows = [r for r in rows if r.get("id") != wrote_mid]
                if mins > 0:
                    rows = [r for r in rows if r.get("score", 0) >= mins]
                # 正文开头的 uid 换成昵称，否则模型只看到代号；顺手丢掉
                # 只剩「（发了一张图）」的老数据（那时候还往库里写占位符）。
                dropped_ph = 0
                kept = []
                for r in rows:
                    if self.relabel(r):
                        kept.append(r)
                    else:
                        dropped_ph += 1
                rows = kept
                if dropped_ph:
                    print(f"  [search] 丢掉 {dropped_ph} 条纯图占位（老数据）")
                memory = M.render_block(rows, budget=int(self.cfg.get("reply.budget", 300)),
                                        header=BLOCK_HEADER)
                print(f"  [search] 命中 {len(rows)} 条，{int((time.time() - t0) * 1000)}ms，"
                      f"{M.est_tokens(memory)} token")

        # idle 是「群里安静很久了」，最后一条就是安静前那句，要保留；
        # chatter 的最后一条就是触发它的那句，排掉；
        # reply/follow 的那 N 条已经合并进 user 段了，按时间戳精确排掉
        # （不能用「排最后一条」——合并的几条之间可能插了别人的话）。
        if ctx_skip:
            context = self.persona.context_text(gid, skip_ts=ctx_skip)
        else:
            context = self.persona.context_text(
                gid, exclude_last=(mode not in ("idle", "sneak")))
        status = self.persona.status_line(gid)
        group = self.group_name(gid)

        if mode == "feed":
            user = f"{tag} 投喂了你 {fed:g} 碗白饭。你现在：{status}。"
            # 1.27：原来只有这句事实，同一个人连喂十几次 prompt 几乎一样，
            # 模型就反复吐「谢谢投喂…肚子圆滚滚…尾巴晃」。给几句随机参考、
            # 明确要求换说法；发出去那句还会进 recent，下次太像就换池子句。
            if self.cfg.get("persona.feed_dedup", True):
                user += (f"\n像被喂饱那样谢一句就行，换种说法别照抄，"
                         f"参考语气（**别照抄**）：{self.feed_thanks_refs(gid)}。"
                         f"一两句、口语、别报碗数。")
        elif mode == "chatter":
            user = (f"上面是群里刚在聊的。{tag} 刚说：{text}\n"
                    f"你被这句话吸引，自己冒出来接一句。")
        elif mode == "follow":
            user = (f"上面是你跟 {tag} 刚在聊的，他接着说：{text}\n"
                    f"接着刚才的话头回一句，别重新开场。")
        elif mode == "join":
            user = (f"上面是你刚跟群里的人聊的。{tag} 插了一句：{text}\n"
                    f"他这句接得上刚才的话，你顺手应一句，不用重新打招呼。")
        elif mode == "idle":
            user = "群里安静好一会儿了，没人叫你。你自己冒个泡，一句话就行。"
        elif mode == "sneak":
            # 偷吃是「没人喂、自己找吃的」这件事的可见部分。绝不能写成
            # 「我被投喂了」——那会把自愈机制暴露成一句谎话。也不告诉它加了几碗：
            # 碗数是后台设定，写进提示词它就爱念出来，跟「别报数字」自相矛盾。
            #
            # 参考例句每次从池子里随机抽三条：写死两句时模型十次有八次吐同一句，
            # 用户报的就是这个。默认这条路根本不会走到（走 say_snack 直发池子），
            # 只有 persona.snack_talk_llm=true 才进来。
            refs = random.sample(self.snack_pool(), 3)
            user = (f"你刚才饿得不行，没等人喂，自己溜去扒了两口白饭。{status}。\n"
                    f"现在有点心虚，又有点偷着乐的满足，想在群里小声嘟囔一句。\n"
                    f"像手上还端着碗、随手打出来的那种话：口语、短，可以只有半句，"
                    f"可以嘴硬也可以直接认，别把事情交代完整，别像在总结发言。\n"
                    f"让人看得出你在吃什么、在躲什么就够了，不用把「偷吃白饭」写全。\n"
                    f"语气参考（**换一种说法，别照抄**）："
                    f"「{refs[0]}」「{refs[1]}」「{refs[2]}」。\n"
                    f"一两句、十来个字，别报碗数。")
        else:
            user = f"{tag} 问你：{text}"

        # 被嫌话多/叫安静：这条要好好回一句再收工，不能硬邦邦直接消失。
        # 只在这条真的会进静默时才加提示，免得平时也莫名其妙地道歉。
        if go_quiet:
            user += QUIET_HINT

        max_chars = int(self.cfg.get("reply.max_chars", 150))
        # 情绪影响话的长短：只把心情写进提示词，模型多半当背景音；把上限一起
        # 调了，低落时它才真的说不出长句。系数限制在 0.75~1.10，不至于跑偏。
        try:
            max_chars = max(20, int(max_chars * self.persona.verbosity(gid)))
        except Exception:
            pass
        # 画像注入：谁在跟我说话、这个群怎么讲话。全是本地统计出来的，不额外花钱。
        # 插话和冒泡时 qq 是触发者，同样有意义——「是谁的话把我引出来的」。
        about = ""
        # 走事实卡时不再注入一句话画像：两者说的是同一件事（这人是谁、认识多久），
        # 重复一遍既费 token，又会让模型把同一件事说两遍。
        if self.profile and self.profile.enabled and not (person_q and facts):
            try:
                # 不再传 nick：提示词里已经有「昵称(QQ)：内容」，注入层重复给名字
                # 只是浪费预算；旧签名收了却不用，容易让人以为它能影响输出
                about = self.profile.inject(gid, qq)
            except Exception as e:
                print(f"  [portrait] 注入失败（忽略）: {type(e).__name__}: {e}")

        # 表达：这个群的句式习惯。表是命令行学出来的，这里只是查两行，零调用。
        tone = ""
        if self.expression and self.expression.enabled:
            try:
                tone = self.expression.pick(gid)
            except Exception as e:
                print(f"  [expression] 注入失败（忽略）: {type(e).__name__}: {e}")

        # 真人原话示例。只在「被叫 / 接着聊」时给：插话和冒泡本来就有上下文
        # 摆着，再塞一段示例会把提示词撑长，而且那两种场合的语气本来就该更随意。
        examples = (self.examples_block(gid, drop_last=(mode in ("reply", "feed")))
                    if mode in ("reply", "feed", "follow", "join") else "")

        # 叠在事实卡后面而不是覆盖：问「你是谁 + 这什么梗」时两样都要在。
        if _meme_block:
            facts = (facts + "\n\n" + _meme_block) if facts else _meme_block

        sys_p = system_prompt(max_chars, memory, context, status, group, about, tone,
                              facts=facts, examples=examples,
                              style=self.cfg.get("persona.style", DEFAULT_STYLE))

        if self.a.dry_run:
            print("  [dry-run] system ↓\n" + sys_p
                  + "\n  [dry-run] user ↓\n" + user + "\n  [dry-run] 未调用模型")
            return False

        # 只把「当前这句消息」带的图发给模型。窗口里更早的图已经在
        # context_text 里转成「[之前发过一张图]」文字标记，不再作为图片块——
        # 多张图堆在末尾时模型分不清哪张是谁发的，回答会张冠李戴。
        # 显式传进来的 img_keys 优先（测试/特殊路径用），否则从 ctx_skip
        # （合并槽里当前消息的精确时间戳）取，绝不退回「取全部历史图」。
        keys: list[str] = []
        for k in (img_keys or []):
            if k not in keys:
                keys.append(k)
        if not keys and ctx_skip:
            try:
                keys = self.persona.context_images(gid, ts_set=ctx_skip)
            except Exception as e:
                print(f"  [img] 取当前消息图片失败（忽略）：{type(e).__name__}: {e}")
        images: list[str] = []
        for k in keys[:IMG_MAX_PER_MSG]:
            data_url = self.vision.data_url(k)
            if data_url:
                images.append(data_url)
        if images:
            print(f"  [img] 这次带 {len(images)} 张当前消息的本地图给模型")
            user += f"\n（他这轮发了 {len(images)} 张图，图在后面，自己看）"
            # 只有在确认要用图回复时，才让模型看一眼写描述，回写 ctx。
            # 收图当下还不知道这条会不会被回复（8% 抽签可能丢掉），那时生成
            # 就是白花钱。这里能走到，说明已经被选中作为一次回复。
            if self.cfg.get("vision.describe", True) and ctx_skip:
                for k in keys[:IMG_MAX_PER_MSG]:
                    # 已有描述就不重复花钱（同图可能被回复多次）
                    already = any(
                        f"[IMG:{k}|" in (r[2] or "")
                        for r in (self.persona.ctx.get(gid) or []))
                    if already:
                        continue
                    with BILL.mark(gid, "describe"):
                        desc = describe_image(
                            self.vision.data_url(k), M.chat, self.llm_args)
                    if desc:
                        self.persona.attach_image_desc(gid, ctx_skip, k, desc)
                        print(f"  [img] 记下描述：{desc}")

        try:
            with BILL.mark(gid, "reply"):
                if images:
                    # OpenAI 兼容格式：content 从字符串换成块数组。system 保持
                    # 纯文本（图片放 user 里，DeepSeek 文档明确支持）。
                    user_content = ([{"type": "text", "text": user}]
                                    + [{"type": "image_url",
                                        "image_url": {"url": u, "detail": "low"}}
                                       for u in images])
                    messages = [{"role": "system", "content": sys_p},
                                {"role": "user", "content": user_content}]
                else:
                    messages = [{"role": "system", "content": sys_p},
                                {"role": "user", "content": user}]
                ans = M.chat(
                    messages,
                    self.llm_args,
                    temperature=float(self.cfg.get("reply.temperature", 0.7)),
                    max_tokens=int(self.cfg.get("reply.max_tokens", 800)),
                )
        except Exception as e:
            print(f"  [llm] 调用失败: {type(e).__name__}: {e}")
            if images:
                # 图片可能导致 400（格式/过期/安全策略）。去掉图再试一次，
                # 别让「带图的消息」变成机器人完全不理人。
                try:
                    print("  [img] 带图失败，去掉图片重试一次")
                    with BILL.mark(gid, "reply"):
                        ans = M.chat(
                            [{"role": "system", "content": sys_p},
                             {"role": "user", "content": user}],
                            self.llm_args,
                            temperature=float(self.cfg.get("reply.temperature", 0.7)),
                            max_tokens=int(self.cfg.get("reply.max_tokens", 800)),
                        )
                except Exception as e2:
                    print(f"  [llm] 纯文字重试也失败：{type(e2).__name__}: {e2}")
                    ans = ""
            else:
                ans = ""
        if not ans:
            if mode == "reply":
                txt = "脑子卡住了…等下再说。"
                return bool(self.reply(gid, txt, mid or None,
                                       quote=self._quote_on(mode, txt, gid)))
            return False

        ans_text = clean_reply(ans, max_chars)
        if not ans_text:
            # 模型回了空串（多数是内容审核拦了），或者整句只是「（发了一张图）」
            # 这种被清掉的占位符。不发，也不占冷却——
            # 否则这句被拦之后 8 秒内再叫一次，会连兜底话都说不上。
            #
            # 但被 @ 的那条什么（都没有）会让人以为「@ 了不理人」，用兜底话顶上。
            if mode == "reply":
                txt = "脑子卡住了…等下再说。"
                return bool(self.reply(gid, txt, mid or None,
                                       quote=self._quote_on(mode, txt, gid)))
            print("  [llm] 返回空文本，这次不发")
            return False
        # 1.27 投喂去重：模型偶尔还是照抄上次那句（prompt 里已经要求换说法，
        # 这里是兜底）。太像就换一句池子里的参考话，保证连着喂不会复读同一句。
        if (mode == "feed" and self.cfg.get("persona.feed_dedup", True)
                and self.feed_reply_too_similar(gid, ans_text)):
            refs = [x for x in FEED_THANKS_REFS
                    if not self.feed_reply_too_similar(gid, x)]
            if refs:
                ans_text = random.choice(refs)
                print(f"  [feed:dedup] 和上次太像，换成：{ans_text}")
        if mode == "feed":
            self.feed_reply_note(gid, ans_text)
        # 偶尔用一张表情包代替这句话。放在发文字之前判断：图发出去了就不该
        # 再补一条同义的文字，那样等于一句话说两遍。
        stem = self.maybe_meme(gid, mode, ans_text)
        if stem:
            if self.profile:
                self.profile.note_got(gid, qq)
            self.charge_bowl(gid, fed, why="偷吃" if mode == "sneak" else "投喂")
            # 上下文里留一条记号：下一轮它自己能看到「刚才发的是图」，
            # 不至于把上一句当文字继续往下接。
            _title = MEME.title_of(stem) or MEME.NOTE_OF.get(stem, "")
            self.persona.push_ctx(gid, "我", f"（发了个表情包：{_title}）",
                                  time.time(), "bot")
            self.persona.save()
            if go_quiet:
                self.start_quiet(gid, time.time())
            return True

        rid = self.reply(gid, ans_text, mid or None,
                         quote=self._quote_on(mode, ans_text, gid))
        if not rid:
            # 没发出去：不记「回过他」、不扣饭、不写进上下文。否则画像里会多出
            # 一批「我回过他 N 次」，而群里根本没这句——统计和记忆同时失真。
            return False
        # 「我回过他几次」是判断亲近度的另一半：只说「喊过我几次」会把单方面
        # 叨叨的人算熟人家，加上往返次数才准。
        if self.profile:
            self.profile.note_got(gid, qq)

        # 吃白饭：说一句扣一碗。扣到 0 也不会拦回复（见 persona.py 顶部说明）
        self.charge_bowl(gid, fed, why="偷吃" if mode == "sneak" else "投喂")

        # 用户那句已经由 handle 进窗口了，这里只补自己的话
        self.persona.push_ctx(gid, "我", ans_text, time.time(), "bot")
        if self.safe_record(self.a.self_id, "", ans_text,
                            time.time(), rid or f"bot-{mid}", "bot"):
            print("  [live] 这条回答也入库了")
        self.persona.save()
        if go_quiet:
            self.start_quiet(gid, time.time())
        return True

    def _quote_on(self, mode: str, text: str, gid: str) -> bool:
        """这条回复要不要带「引用原消息」。

        三档由 reply.quote 决定，auto 的取舍逻辑：
          · 主动接话 / 会话窗口跟进 → 不带（那本来就是插进正在进行的聊天）
          · 排不进一句完整话的短句 → 不带（8 个字配一块引用卡片最像机器人）
          · 回答得比较长 → 带（长内容需要「这是回哪句」的落脚点）
          · 30 秒内两个人以上 @ 了我 → 带（多线并行，不带就不知道在答谁）
        真人聊起来很少逐条引用，所以 auto 的默认是「不带」，只在需要锚点时带。
        """
        q = str(self.cfg.get("reply.quote", "auto") or "auto").lower()
        if q == "always":
            return True
        if q == "never":
            return False
        if mode in ("chatter", "follow", "join", "feed", "idle"):
            return False
        t = text or ""
        if len(t) <= 10:
            return False
        if len(t) >= 40:
            return True
        try:
            now = time.time()
            st = self.persona.g(gid, now)
            ts = [float(x) for x in (st.get("at_ts") or []) if now - float(x) < 30]
            if len(ts) >= 2:
                return True
        except Exception:
            pass
        return False

    def charge_bowl(self, gid: str, fed: float = 0.0, why: str = "投喂") -> float:
        """回完话结算白饭，返回结算后的余额。

        「被投喂」那一轮不扣碗：投喂刚 +1，回话再 -1，净零等于白喂——
        这个玩法就废了。挨饿时有人喂，回应本身不该再收一份饭钱。偷吃同理：
        刚自己加了两碗，回一句嘟囔又扣回去，等于白吃。

        注意只免「这一轮」，投喂回应反向入库的那条回答照旧进记忆，
        不影响别的地方。
        """
        if fed > 0:
            bowl = self.persona.bowl_state(gid)[0]
            print(f"  [bowl] {why} +{fed:g} 那一轮不扣碗｜剩 {bowl:g} 碗")
        else:
            bowl = self.persona.spend(gid, float(self.cfg.get("persona.per_reply", 1)))
            print(f"  [bowl] 剩 {bowl:g} 碗")
        # 精力也要扣：说话本身就费劲，和「有没有饭吃」无关。
        # 两条轨分开之后，白饭是玩法（投喂才涨），精力是状态（聊天就回、
        # 说话就掉）。不扣的话，一个健谈的群会把精力永远顶在满格。
        try:
            e = self.persona.spend_energy(gid)
            print(f"  [energy] 剩 {e * 100:.0f}%")
        except Exception:
            pass
        return bowl

    def on_private(self, qq: str, line: str | None, mid: str,
                   reply_id: str = ""):
        """私聊只做设置，不查记忆。

        非管理号一律静默——「无权限时静默」是明确要求，连「私聊只处理命令」
        这句提示也只给管理号看，否则随便谁私聊试探一下就知道这号是机器人。
        私聊内容不进记忆库：它不是群聊知识，写进去会污染检索。

        reply_id 只有 #图 加 用：管理员引用一张图再发命令，图在引用那条上。
        """
        if line is None:
            if self.cfg.is_admin(qq):
                self.send_private(qq, "私聊只处理设置命令，发 #帮助 看看能做什么。",
                                  mid or None)
            return
        out = self.admin.run(qq, line, private=True, mid=mid or "",
                             reply_id=reply_id or "")
        if out:
            self.send_private(qq, out, mid or None)


class Handler(BaseHTTPRequestHandler):
    bot: Bot = None

    def _read_body(self) -> bytes:
        """读请求体。

        不能只看 Content-Length：NapCat 的上报端是 Node 写的，有些版本
        `req.write(body)` 之后不设长度，改用 Transfer-Encoding: chunked。
        这时候 Content-Length 为空，按老写法就会读到 0 字节、把整条事件
        悄悄丢掉——既不报错也不打印，最难查的一类。
        """
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            chunks = []
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    break
                try:
                    size = int(line.split(b";")[0], 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline(65536)      # 吃掉结尾的空行
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)                  # 每块末尾的 CRLF
            return b"".join(chunks)
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _json_reply(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _webhook(self, token: str) -> None:
        """外部脚本往指定群发文字/图片，可标题、可定时。

        POST /webhook/<token>，body 是 JSON：
          {"content":"正文", "images":["https://x/a.png","data:image/png;base64,...","[#3114]"]}
                                                              # content/images 至少给一个；
                                                              # base64 图片只认 data:...;base64,，
                                                              # 裸 base64: 前缀不认
          {"title":"标题", "content":"正文"}                   # 标题与正文间空一行
          {"content":"9点发", "targetTime":"20261216090000"}   # 定时到秒
        · content（兼容旧名 text）与 images 至少一个，可同时给（同一条图文消息）。
        · title 可选，放开头，与正文空一行；不传/为空则不空行。
        · targetTime 格式 YYYYMMDDHHMMSS，本地时间；格式错当没传立即发；
          时间点已过也立即发。定时用独立 Timer 到点再入队，不阻塞 worker。
        HTTP 线程只鉴权+解析+入队，绝不碰 sqlite、不调 NapCat；回 200 表示已受理，
        真正发送日志在 [webhook] 行里。
        """
        bot = Handler.bot
        ip = webhook_client_ip(getattr(self, "headers", None),
                               getattr(self, "client_address", None))

        def log_req(status: str, title: str = "", text: str = "",
                    imgs=None, gid_: str = "", extra: str = "") -> None:
            """每条 POST 都留痕，谁发的、什么时候、发了什么。

            日志失败绝不能影响受理：包一层 try，且 _wh_log 自己也是吞异常的。
            """
            if bot is None:
                return
            try:
                bot._wh_log(webhook_line(title, text, imgs or [], gid_ or "",
                                         ip, status, extra))
            except Exception:
                pass

        if not bot or not bot.cfg.get("webhook.enabled", False):
            log_req("拒绝：未开启")
            return self._json_reply(503, {"ok": False, "error": "webhook 未开启"})
        gid = bot.cfg.webhook_gid(token)
        if not gid:
            log_req("拒绝：token无效")
            return self._json_reply(401, {"ok": False, "error": "token 无效"})
        raw = self._read_body()
        try:
            data = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except Exception as e:
            log_req("拒绝：JSON解析失败", gid_=gid, extra=str(e)[:80])
            return self._json_reply(400, {"ok": False, "error": f"JSON 解析失败：{e}"})
        if not isinstance(data, dict):
            log_req("拒绝：body非对象", gid_=gid)
            return self._json_reply(400, {"ok": False, "error": "body 必须是 JSON 对象"})

        # content 是正文，兼容旧字段 text
        text = str(data.get("content") if data.get("content") is not None
                   else data.get("text") or "").strip()
        title = str(data.get("title") or "").strip()
        imgs = data.get("images")
        if imgs is None:
            imgs = [data["image"]] if data.get("image") else []
        if not isinstance(imgs, list):
            log_req("拒绝：images非数组", title, text, gid_=gid)
            return self._json_reply(400, {"ok": False, "error": "images 必须是数组"})
        imgs = [str(x).strip() for x in imgs if str(x or "").strip()]
        if not text and not imgs:
            log_req("拒绝：内容为空", title, text, imgs, gid)
            return self._json_reply(400, {"ok": False, "error": "content 和 images 至少给一个"})
        if len(text) > WEBHOOK_MAX_CHARS:
            log_req("拒绝：正文超长", title, text, imgs, gid)
            return self._json_reply(400, {"ok": False,
                                          "error": f"content 最长 {WEBHOOK_MAX_CHARS} 字"})
        if len(title) > WEBHOOK_MAX_TITLE:
            log_req("拒绝：标题超长", title, text, imgs, gid)
            return self._json_reply(400, {"ok": False,
                                          "error": f"title 最长 {WEBHOOK_MAX_TITLE} 字"})
        if len(imgs) > WEBHOOK_MAX_IMAGES:
            log_req("拒绝：图片超量", title, text, imgs, gid)
            return self._json_reply(400, {"ok": False,
                                          "error": f"一次最多 {WEBHOOK_MAX_IMAGES} 张图"})

        delay = webhook_delay(data.get("targetTime"))
        ev = {"post_type": "webhook_deliver", "group_id": gid,
              "title": title, "text": text, "images": imgs,
              "time": time.time(), "_ip": ip}
        if delay is not None and delay > 0:
            bot.submit_later(ev, delay)
            log_req("已受理：定时入队", title, text, imgs, gid,
                    f"{delay:.0f}秒后")
            print(f"  [webhook] 定时入队 → 群{gid}｜{delay:.0f}秒后｜"
                  f"标题{len(title)}字 正文{len(text)}字 + {len(imgs)}张图")
            return self._json_reply(200, {"ok": True, "queued": True, "group": gid,
                                          "scheduled_in": int(delay)})
        bot.submit(ev)
        log_req("已受理：即时入队", title, text, imgs, gid)
        print(f"  [webhook] 已入队 → 群{gid}｜"
              f"标题{len(title)}字 正文{len(text)}字 + {len(imgs)}张图")
        return self._json_reply(200, {"ok": True, "queued": True, "group": gid})

    def do_POST(self):
        # webhook 走独立端点：POST /webhook/<token>，返回 JSON 结果（成功/失败
        # 都要让调用方看见），不能走下面 NapCat 那条「先回 204 再说」的路。
        path = (self.path or "").split("?", 1)[0].rstrip("/")
        if path.startswith("/webhook/"):
            return self._webhook(path[len("/webhook/"):])

        raw = self._read_body()
        # 必须先回包：NapCat 等超时会重推同一条事件
        self.send_response(204)
        self.end_headers()
        if not raw:
            # 空体也留一行。没有这行，「事件到了但内容是空的」完全查不出来
            print(f"  [http] POST {self.path} 空体"
                  f"（CL={self.headers.get('Content-Length')}"
                  f" TE={self.headers.get('Transfer-Encoding')}）")
            return
        try:
            ev = json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            print(f"[warn] 事件解析失败: {e}｜原文 {raw[:200]!r}")
            return
        def brief(one: dict) -> str:
            parts = [str(one.get("post_type") or "?")]
            if one.get("message_type"):
                parts.append(str(one["message_type"]))
            for k, tag in (("group_id", "群"), ("user_id", "号"),
                           ("self_id", "我"), ("sub_type", "子")):
                if one.get(k) not in (None, ""):
                    parts.append(f"{tag}{one[k]}")
            return " ".join(parts)

        def note(one: dict):
            # 心跳每几秒一条，打出来只会把有用的行淹掉
            if one.get("post_type") != "meta_event":
                print(f"  [http] 事件 {brief(one)}")

        if isinstance(ev, list):
            for one in ev:
                if isinstance(one, dict):
                    note(one)
                    self.bot.submit(one)
        elif isinstance(ev, dict):
            note(ev)
            self.bot.submit(ev)

    def do_GET(self):
        """健康检查。

        第一行永远是 `qq_chat alive`——容器 healthcheck 只探活端口，改掉它
        会让编排以为服务挂了。后面几行是给人看的：工作线程还在不在、队列有
        没有积压、上次发言是多久之前。「进程活着但对话停了」就是靠这几行
        区分出来的（原来看不出任何差别）。
        """
        bot = Handler.bot
        try:
            body = bot.health_text() if bot else "qq_chat alive（还没初始化）"
        except Exception as e:
            body = f"qq_chat alive（健康信息取失败：{type(e).__name__}: {e}）"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, *a):
        pass


def read_version() -> str:
    """读同目录下的 VERSION 文件。

    没有这个文件（比如直接拷了单文件去跑）就返回 unknown，不报错——
    版本号是用来排障的，不该成为启动的新门槛。
    """
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")
    try:
        with open(p, encoding="utf-8") as f:
            return (f.readline() or "").strip() or "unknown"
    except OSError:
        return "unknown"


def check_tz():
    """时区自检。

    记录时间用的是 qq_live.TZ（默认 UTC+8，可用 QQ_TZ_OFFSET 改），不依赖容器
    系统时区——python:slim 镜像里常常没有 tzdata，容器默认还是 UTC。这里只是把
    两者都打出来，对不上时说明原因，避免以后看到时间戳偏了却找不到为什么。
    """
    from qq_live import TZ, TZ_OFFSET_H
    print(f"[tz] 记录时区 UTC{TZ_OFFSET_H:+.0f}｜本地时间 {datetime.now(TZ):%Y-%m-%d %H:%M:%S}")
    sys_off = datetime.now().astimezone().utcoffset()
    sys_h = sys_off.total_seconds() / 3600 if sys_off else 0.0
    if abs(sys_h - TZ_OFFSET_H) > 0.01:
        print(f"[note] 系统时区是 UTC{sys_h:+.0f}，与记录时区不同；"
              f"消息时间仍按 UTC{TZ_OFFSET_H:+.0f} 记录，不受影响。")


def _on_term(signum, frame):
    """把 SIGTERM 转成 KeyboardInterrupt，让 finally 里的收尾逻辑跑得到。

    docker stop / systemctl stop 发的都是 SIGTERM，Python 默认直接终止进程，
    finally 不执行、开放中的段不会落定。
    """
    raise KeyboardInterrupt


def simulate(bot: Bot, text: str, private: bool = False):
    """不走 QQ，本地打一条假事件验证全链路（强制 dry-run，不会真发消息）。

    注意 --simulate 默认不回写记忆库（要写请显式加 --record），
    免得测试消息混进真实库里。发命令请配 --simulate-qq <管理号>。
    """
    bot.boot()
    gs = bot.cfg.groups()
    if not private and not gs:
        print("[warn] 配置里没有生效的群，这条会在群过滤处被拦下。"
              "先 --private --simulate \"#群 加 群号\" 加一个")

    ev = {
        "post_type": "message",
        "message_type": "private" if private else "group",
        "self_id": bot.a.self_id,
        "user_id": bot.a.simulate_qq,
        "message_id": f"sim-{'p' if private else 'g'}",
        "time": int(time.time()),
        "sender": {"nickname": "测试者"},
    }
    if private:
        ev["message"] = [{"type": "text", "data": {"text": text}}]
    else:
        ev["group_id"] = gs[0] if gs else "0"
        ev["message"] = [
            {"type": "at", "data": {"qq": bot.a.self_id}},
            {"type": "text", "data": {"text": " " + text}},
        ]
    bot.handle(ev)
    # 合并槽要在这里强制发掉：--simulate 是一次性进程，没有 worker 循环替它
    # 等那两秒静默。不处理的话，本地验证会看起来像「@ 了没反应」。
    if bot.pending:
        bot._flush_pending(time.time() + 9999)
    if bot.live:
        bot.live.flush()


def main():
    ap = argparse.ArgumentParser(description="QQ 群 @ 接记忆库")
    ap.add_argument("--db", default="qq_memory.db")
    ap.add_argument("--index", help="成员索引库，默认 <db>.members.db")
    ap.add_argument("--scope", default="group:bt")
    ap.add_argument("--self-id", default=os.environ.get("QQ_SELF_ID", "2082207556"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--napcat-api", default=os.environ.get("NAPCAT_API", "http://127.0.0.1:3000"))
    ap.add_argument("--token", default=os.environ.get("NAPCAT_TOKEN", ""))
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--api-key", default=None)
    ap.add_argument("--model", default=None)
    ap.add_argument("--dry-run", action="store_true", help="不调模型、不发消息")
    ap.add_argument("--simulate", help="本地模拟一次提问后退出")
    ap.add_argument("--simulate-qq", default="778592609",
                    help="模拟发言者的 QQ 号（测命令时传管理号）")
    ap.add_argument("--private", action="store_true", help="配合 --simulate，走私聊路径")

    # ── 设置文件 ──
    ap.add_argument("--config", default=os.environ.get("QQ_BOT_CONFIG", "bot_config.json"),
                    help="运行时设置文件；不存在会用下面的参数生成一份")
    # 下面这些只在「配置文件不存在」时用来生成初始配置。文件已存在则以文件为准：
    # 两套配置同时生效，是「我明明改了为什么不生效」最常见的来源。
    ap.add_argument("--admin-qq", default=None,
                    help="管理号，多个用逗号隔开（仅首次生成配置时用）")
    ap.add_argument("--group", action="append", help="生效的群号，可多次给（仅首次生成配置时用）")
    ap.add_argument("--k", type=int, default=None, help="检索条数（仅首次生成配置时用）")
    ap.add_argument("--budget", type=int, default=None, help="注入 token 预算（仅首次）")
    ap.add_argument("--min-score", type=float, default=None)
    ap.add_argument("--cooldown", type=float, default=None, help="同人同群响应间隔秒数")
    ap.add_argument("--temperature", type=float, default=None)
    ap.add_argument("--max-tokens", type=int, default=None)
    ap.add_argument("--max-chars", type=int, default=None, help="回复正文上限")
    # ── 回写 ──
    ap.add_argument("--record", action="store_true",
                    help="dry-run / simulate 下也回写记忆库（默认不写）")
    ap.add_argument("--no-record", action="store_true",
                    help="本次运行只读历史（临时覆盖配置，不改文件）")
    ap.add_argument("--record-at-only", dest="record_all", action="store_false",
                    default=None, help="只记录 @ 机器人的消息（仅首次生成配置时用）")
    a = ap.parse_args()

    if not os.path.exists(a.db):
        print(f"找不到记忆库: {a.db}", file=sys.stderr)
        return 2

    # 早失败：作用域或库路径不合法时，别等 worker 线程跑起来才炸
    try:
        guard_scope(a.scope)
        guard_db(a.db)
    except ScopeError as e:
        print(f"[fatal] {e}", file=sys.stderr)
        return 2

    # ── 读配置：文件是唯一真源，命令行只用于生成初始文件 ──
    existed = os.path.exists(a.config)
    # 管理号可以给多个：--admin-qq 或 QQ_ADMIN 里用逗号隔开
    _ad_raw = a.admin_qq or os.environ.get("QQ_ADMIN") or ""
    _ads = [x.strip() for x in _ad_raw.replace("，", ",").split(",") if x.strip()]
    boot = {
        "admins": _ads,
        "groups": a.group or [],
        "record": {"enabled": not a.no_record},
        "reply": {},
        # 接口三项只在「文件不存在」时写进初始文件。留空表示跟随环境变量，
        # 所以不进文件也不影响老部署（compose 里配着 MEMKIT_* 就照常用）。
        "llm": {},
    }
    for key in ("base_url", "api_key", "model"):
        v = getattr(a, key, None)
        if v:
            boot["llm"][key] = v
    if a.record_all is not None:
        boot["record"]["all"] = bool(a.record_all)
    for key in ("k", "budget", "min_score", "cooldown", "max_chars",
                "max_tokens", "temperature"):
        v = getattr(a, key, None)
        if v is not None:
            boot["reply"][key] = v

    try:
        cfg = Config.load(a.config, bootstrap=boot)
    except ConfigError as e:
        print(f"[fatal] 配置文件有问题：{e}", file=sys.stderr)
        return 2

    if cfg.created:
        print(f"[config] 已生成 {a.config}。之后改设置请改这个文件，"
              f"或在 QQ 里发 #帮助")
    elif any(v is not None for v in (
            a.admin_qq, a.group, a.k, a.budget, a.min_score, a.cooldown,
            a.max_chars, a.max_tokens, a.temperature, a.record_all,
            a.base_url, a.api_key, a.model)):
        print("[config] 配置文件已存在，命令行里的群号/参数被忽略，以文件为准。"
              "要改请在 QQ 里发 #帮助（接口三项发 #设置 key / #设置 url / #设置 模型）")
    if existed and a.no_record:
        print("[config] --no-record 只影响本次运行，没有改动配置文件")

    if a.simulate:
        a.dry_run = True        # 模拟只验链路，绝不真发消息
    bot = Bot(a, cfg)

    if a.simulate:
        print(f"[simulate] {'私聊' if a.private else '群'}｜"
              f"{a.simulate_qq}｜{a.simulate}")
        simulate(bot, a.simulate, a.private)
        return 0

    check_tz()

    worker = threading.Thread(target=bot.worker, daemon=True)
    worker.start()

    def watch():
        """工作线程的看门狗。

        为什么需要：这个线程一死，进程和端口都还正常，群里却一个字都不回；
        没人看日志的话，能一直拖着以为「网络问题」。这里每 10 秒看一眼，
        死了就重开一个（最多 3 次），并把次数暴露到 /health 里。
        """
        cur = {"t": worker, "n": 0}
        while True:
            time.sleep(10)
            if bot.stopping:
                return
            if cur["t"].is_alive():
                continue
            if cur["n"] >= 3:
                print("[watchdog] 工作线程连续 3 次退出，不再重启，请查日志")
                return
            cur["n"] += 1
            bot.revives = cur["n"]
            print(f"[watchdog] 工作线程已退出，第 {cur['n']} 次重启")
            nt = threading.Thread(target=bot.worker, daemon=True)
            cur["t"] = nt
            nt.start()

    threading.Thread(target=watch, daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    Handler.bot = bot
    signal.signal(signal.SIGTERM, _on_term)
    print(f"[listen] http://{a.host}:{a.port}  ← 把 NapCat 的 HTTP 上报地址指到这里")
    if a.dry_run:
        print("[mode] dry-run：只检索，不调模型、不发消息")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[exit] 收到停止信号，收尾中")
    finally:
        bot.stop()
        srv.server_close()
        # 等 worker 把排队中的消息写完、把开放段落定。
        # docker stop 默认 10 秒后 SIGKILL，这里留 8 秒给它。
        worker.join(timeout=8)
        # 画像攒了最多 20 条没提交，退出前补一次，否则最后几句话白记
        if bot.profile:
            bot.profile.flush()
        # 表达的使用次数在运行期只记在内存里（避免和画像抢写锁），这里落盘
        if bot.expression:
            bot.expression.flush_usage()
        if bot.live:
            print(f"[stat] 本次运行 {bot.live.stats()}｜新增 {bot.live.written} 条"
                  f"｜幂等 {bot.live.dups} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
