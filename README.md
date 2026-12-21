# 大肥鱼（memtk）

> 一个跑在 QQ 群里的「有记忆、会接话、要投喂」的机器人。它记得谁说过什么、有自己的白饭和心情、会主动接话也会复读队形；管理员私聊它可以改一切行为参数。

单进程、单工作线程、SQLite 本地记忆，无外部数据库、无队列中间件。通过 NapCat（OneBot v11）接入 QQ。

---

## 目录

- [它怎么工作](#它怎么工作)
- [快速开始](#快速开始)
- [发什么能看到回应](#发什么能看到回应)
- [指令速查](#指令速查)
- [功能全景](#功能全景)
- [功能树图](#功能树图)
- [配置](#配置)
- [部署与发版](#部署与发版)
- [目录结构](#目录结构)
- [测试](#测试)
- [安全与隐私](#安全与隐私)

---

## 它怎么工作

一条群消息进来，大致走这条链：

```
NapCat 上报 → HTTP 入口（鉴权/去重）→ 工作线程队列
  → 入口过滤（只听群 / 屏蔽名单 / 占位符）
  → 解析（@、引用、图片、投喂、命令）
  → 早退型指令（#投喂 等即时回，不进合并槽）
  → 采集与记账（记入库、token 账单）
  → 合并窗口（同人连发等几秒一起看）
  → 判定走哪条发言路径 → 生成回复 → 收尾（入库/表情包/扣饭）
```

**八条发言路径**（决定它回不回、怎么回）：

| 路径 | 触发 | 特点 |
|---|---|---|
| `reply` | 被 @ / 被叫名字 | 穿透静默，一定回 |
| `feed` | 投喂白饭 | 即时回、不扣饭；连喂分档应对 |
| `follow` | 跟人接着聊 | 有轮次上限、冷却 |
| `join` | 别人接话时插一句 | 复用 follow 窗口 |
| `chatter` | 主动接话 | 低概率、限频、可静默 |
| `idle` | 冷场冒泡 | 半夜安静时段不响 |
| `sneak` | 偷吃嘟囔 | 没饭时自己加，碎碎念 |
| `echo` | 群里同一句刷够次数 | 跟着复读，零模型不扣饭 |

另有一条 **mimic（被复读）**：有人照抄机器人刚发的原话，它会回一句轻调侃 + 表情包，但不 @、不切当前对话对象。

**记忆体系**：群消息写入 SQLite → 中文二字切片 + BM25（可选向量）检索 → 取 8 条、300 token 预算渲染进提示词。画像记录常用词和称呼，按半衰期衰减；记忆每 24 小时整理一次。

**状态与情感**：白饭（10~40 碗）会随发言消耗、可投喂补充；精力 0~1 随时间恢复；情绪坐标向静息点回归。这些都影响回不回、说多长。

---

## 快速开始

```bash
# 1. 准备 Python 3.10+（项目基本只用标准库，无需 pip install）

# 2. 准备配置（复制示例后改）
cp deploy/bot_config.example.json bot_config.json
#   编辑 bot_config.json：admins/groups 改成自己的 QQ/群号
#   llm.base_url / model / api_key 可用环境变量 MEMKIT_BASE_URL / MEMKIT_MODEL / MEMKIT_API_KEY 提供

# 3. 启动（需要先跑起来的 NapCat，OneBot v11，默认 http 端口 3000）
python qq_chat.py --group <你的群号> --token <NapCat token>
```

启动时参数（`python qq_chat.py --help` 亦有）：

| 参数 | 作用 |
|---|---|
| `--db` | 记忆库路径，默认 `qq_memory.db` |
| `--scope` | 作用域隔离名 |
| `--self-id` | 机器人自己的 QQ 号 |
| `--napcat-api` | NapCat HTTP 地址 |
| `--token` | NapCat 鉴权 token |
| `--model` | 覆盖模型名 |
| `--dry-run` | 不真的发消息，只打日志 |
| `--simulate` | 模拟模式 |

> 生产环境推荐 Docker 部署，见 [`deploy/README.md`](deploy/README.md) 与 [`deploy/DEPLOY.md`](deploy/DEPLOY.md)。

**依赖**：项目基本只用 Python 标准库（3.10+），无需 `pip install`。调用大模型走标准库 HTTP，图片处理本地实现。

---

## 发什么能看到回应

- **@ 它 / 叫它名字** → 一定回（被叫穿透静默）
- **投喂**：群发 `#投喂`（+10 碗）或聊天里顺口说「给你饭 / 吃白饭」（+3 碗）→ 即时道谢
  - 同一人 10 秒（可配）内只能喂一次；碗快满或连喂太多次会换说法回「别急 / 吃撑了 / 又是你」
- **跟它接着聊** → 它在 follow 窗口里会接话，有轮次上限，不会没完没了
- **刷同一句话** → 刷够次数它会跟着复读一句
- **照抄它刚说的话** → 它会调侃一句 + 发表情包
- **发图片** → 会看图、记下描述（可关）
- **管理员私聊** → 全套管理命令

**群里普通成员能用的只有四种**：`#投喂`、`今日菜价`（@ 它）、屏蔽 / 解除屏蔽、自定义图关键词。其余管理命令一律私聊。

---

## 指令速查

admin 私聊命令（前缀 `#`，可改），按用途分组：

**概览**

| 命令 | 作用 |
|---|---|
| `#帮助` | 完整帮助 |
| `#可调 [组名]` | 列出可调配置项 |
| `#状态` | 当前白饭/精力/情绪等状态 |
| `#账单` | token 用量与估算花费，可按时段/群/日期查 |
| `#重载` | 热重载配置 |
| `#版本` | 当前版本 + 最近更新简介 |
| `#更新` | 手动触发更新（正常发版全自动，这是兜底） |

**管人和群**

| 命令 | 作用 |
|---|---|
| `#群` / `#群 加 群号` / `#群 删 群号` | 应答群列表 |
| `#群 听 加/删/列出 群号` | 只听群（照记不发言） |
| `#管理` | 管理号列表 |
| `#记录 开/关`、`#记录 全部/仅at` | 记忆开关与范围 |
| `#人物 [名字]`、`#人物 称呼 加/删` | 人物画像 |
| `#曾用名`、`#发言` | 换过的昵称 / 发言统计 |

**怎么说话**

| 命令 | 作用 |
|---|---|
| `#性格` / `#说法` | 切换性格档、说话风格 |
| `#画像` / `#表达` | 画像与表达学习 |
| `#表情包` / `#图` / `#梗` | 表情包池、自定义图关键词、梗 |

**改数值**

| 命令 | 作用 |
|---|---|
| `#设置 名字 值` | 改单个配置项（别名见 `#可调`） |
| `#设置 k 清空` | 恢复默认 |
| `#设置 webhook地址 https://域名` | 配 webhook 公网前缀 |

**群消息 webhook**（外部脚本往群里发文字/图片）

```
私聊：#webhook 生成 群号     # 拿 token（只显示一次）
私聊：#webhook 格式          # 看完整发送格式要求
```

发帖格式：

```bash
curl -X POST https://你的域名/webhook/<token> \
  -H 'Content-Type: application/json' \
  -d '{"content":"正文","images":["data:image/png;base64,..."]}'
```

- `content`（兼容旧名 `text`）与 `images` 至少一个，可同时给
- **图片 base64 只认 `data:image/png;base64,...`**（或 `data:image/jpeg;base64,...`），裸 `base64:` 前缀不支持
- 另有公网 URL、`[#编号]` 表情包两种写法
- `title` 标题、`targetTime`（`YYYYMMDDHHMMSS` 本地时间）定时到秒，都可选
- 正文里 `[@qq号]` 会 @ 那个人；正文 ≤2000 字、标题 ≤200 字、一次 ≤5 张图
- webhook 默认关；token 私聊生成，明文只在生成时显示

完整说明以 `#webhook 格式` 为准。

---

## 功能全景

功能按 10 个专题组织（一份可交互的网页版功能地图，见下方 [功能树图](#功能树图)）：

1. **综合总览** — 接入调度、消息流程、指令、记忆、状态、八条路径、人设的总图
2. **消息流程** — 入口过滤到生成收尾的完整链路
3. **指令系统** — 全部命令与语义
4. **记忆体系** — 写入、检索、画像、整理、表达
5. **状态与情感** — 白饭、精力、情绪、额度、短期上下文
6. **发言路径** — 八条路径的触发与互斥
7. **人设与提示词** — 外形、性格档、注入块、硬规则
8. **图片与多媒体** — 看图描述、表情包池、自定义图、菜价卡片
9. **配置与运维** — 16 组可调配置、打包上线、可靠性、运行态
10. **迭代记录** — 每个版本改了什么、为什么

**关键口径**（已核对）：22 个主命令 / 76 个叫法 / 206 个设置别名 → 132 个配置点 / 16 个可调分组；表情包 1577 张（curated 池 36）；记忆整理 24h、半衰期 60 天；画像半衰期 45 天；去重窗口 300s、记 800 条。

---

## 功能树图

一份可交互的网页版功能地图：1 张综合树 + 8 张专题树 + 迭代记录，点开看每个模块怎么触发、改过什么、为什么改。

<!-- memtk-tree:start -->
- **在线看**：<https://www.ycitus.cn/other/memtk/>（每次发版自动同步更新）
- **当前版本**：1.29.0
<!-- memtk-tree:end -->

本地源文件在仓库外的 `docs/memtk-功能树图.html`；发版时由 `deploy/pages_sync.py` 同步到个人站仓库的 `other/memtk/index.html` 并推送。树图的「迭代记录」与 `release_notes.json` 同源，版本号随发版一起更新。

---

## 配置

配置分 16 组，保存在 `bot_config.json`（运行时自动生成，不进仓库）：

`llm` · `billing` · `record` · `persona` · `energy` · `meme` · `vision` · `veg` · `custom` · `webhook` · `merge` · `follow` · `chatter` · `portrait` · `reply` · `expression` · `log`

改配置的三种方式：

1. **私聊 `#设置 名字 值`**（推荐，改完自动写回、立刻生效）
2. **`#可调 组名`** 看某组有哪些项
3. **直接改 `bot_config.json`** 然后 `#重载`

配置升级会保留手调项，不会因新版本覆盖你的设置。

**敏感项**：`llm.api_key`、`webhook.tokens`、1Panel 面板密钥都**不进仓库**。用 [`deploy/bot_config.example.json`](deploy/bot_config.example.json) 和 [`deploy/1panel.example.json`](deploy/1panel.example.json) 作为模板，真实文件按 `.gitignore` 排除。

---

## 部署与发版

生产用 Docker + 1Panel，完整手册见 [`deploy/README.md`](deploy/README.md) 与 [`deploy/DEPLOY.md`](deploy/DEPLOY.md)。

**发版是全自动的**：

```bash
python deploy/pack.py --note "这次改了什么"
```

打包 → 经 1Panel API 把包和 `.sha256` 传到服务器 `/tmp/memtk` → 自动写更新桥接请求 → 宿主机 cron 每分钟领走执行 `update.sh` → 重启后机器人私信管理号。无需手动私聊 `#更新`，也无需手动跑 `update.sh`。（固定部署指令 `bash /opt/qqbot/update.sh` 保留作兜底口径。）

更新桥接靠 `/data/update_bridge.json` 文件信箱：机器人容器碰不到宿主机，宿主机 cron 跑 `update_bridge.py watch`，状态机 `pending → running → done/fail → reported`。

**每次发版会同步推送到本仓库**（`main` 分支）：`pack.py` 打包上传成功后自动调用 `deploy/github_sync.py`，把本地改动提交并推送。凭据从本机凭据文件读取（不进仓库、不打印、不写进 git 配置），一次推不动时逐 commit 重试。同步失败只告警、不影响打包与服务器更新；也可单独跑 `python deploy/github_sync.py` 补推。

> 部署细节、Cloudflare Tunnel 配置、Windows 换行坑、桥接脚本的 Python 3.6 兼容约束，都在 `deploy/` 文档里。

---

## 目录结构

```
memtk/
├── qq_chat.py            # 主程序：HTTP 入口、工作线程、handle 分发、发言路径
├── bot_admin.py          # 私聊管理命令与帮助文本
├── bot_config.py         # 配置默认值、校验、升级
├── persona.py            # 白饭/精力/情绪/短期上下文
├── memory.py             # SQLite 记忆：写入、检索、整理
├── portrait.py           # 人物画像
├── expression.py         # 表达学习
├── meme_pack.py          # 表情包池
├── token_ledger.py       # token 用量记账
├── update_bridge.py      # 更新桥接（宿主机 cron 跑）
├── release_notes.json    # #版本 显示的最近版本简介（发版同步）
├── VERSION               # 当前版本
├── meme_blocklist.txt    # 表情包屏蔽名单（随包下发）
├── tests/                # 15 套测试
└── deploy/
    ├── pack.py               # 打包 + 上传 + 触发更新 + 同步 GitHub
    ├── github_sync.py        # 发版同步到 GitHub
    ├── update.sh             # 服务器更新脚本
    ├── setup_update_bridge.py
    ├── upload_1panel.py
    ├── docker-compose.yml
    ├── DEPLOY.md / README.md # 部署手册
    ├── bot_config.example.json
    └── 1panel.example.json
```

---

## 测试

15 套测试，全部纯内存/假对象，不连网、不连 NapCat、不连真数据库：

```bash
for t in tests/test_*.py; do python "$t" || break; done
```

覆盖：复读与被复读、投喂应对、视觉、跟随、静默、自定义图、webhook、账单、屏蔽名单、配置可调、更新桥接、部署上传等。

---

## 安全与隐私

- **绝不脚本自动群发**——这是硬规则，所有发送都需要明确触发
- 密钥类文件（`bot_config.json`、`1panel.json`、`.env`、数据库、构建产物）全部被 `.gitignore` 排除，从未进入 git 历史
- 公开的示例配置里群号/管理号都是占位符 `123456789`，webhook token 留空由运行时生成
- 仓库里出现的 QQ 号/群号仅用于测试常量和文档示例，不是真实凭据
- 表情包屏蔽名单随包下发，不放数据卷（避免回滚丢失）
