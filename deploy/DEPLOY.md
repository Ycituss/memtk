# 部署与更新手册（Docker + 1Panel，Debian 系 / RHEL 系通用）

这份是**操作的顺序**，照着从上到下敲就行。原理和排错的细节在 `README.md`。

三条原则，先记住，后面所有内容都是它们的展开：

1. **代码和数据分开放。** 代码在 `/opt/qqbot/app`，随时可换；记忆库、配置、角色状态在 `/opt/qqbot/data`，永远不动。
2. **更新只换 `app/` 里的 `.py`，不碰 compose。** compose 只在「启动参数或目录结构变了」时才改。改动它等于给每次更新多引入一个变量。
3. **每次更新前自动留快照，起不来自动退回去。** 你不用手动备份代码。

---

## 一、最终目录长什么样

```
/opt/qqbot/
├── app/                        ← 代码（bind mount 到容器的 /app）
│   ├── qq_chat.py  memory.py  persona.py  portrait.py  bot_config.py  bot_admin.py
│   ├── qq_live.py  qq_import.py  qq_analyze.py  qce_import.py
│   ├── VERSION                 ← 版本号，更新后靠它确认真的换上了
│   └── .updated                ← update.sh 留下的时间戳，不参与运行
├── data/                       ← 数据（bind mount 到容器的 /data）★备份这个
│   ├── qq_memory.db            记忆库，400 万条，200MB+
│   ├── qq_memory.db.members.db 成员索引
│   ├── profiles.db             画像库：谁是谁、谁跟谁熟、群里怎么说话（几 MB）
│   ├── bot_config.json         群、管理号、接口、角色参数（权限 600）
│   └── persona_state.json      白饭余额、情绪、最近上下文
├── napcat/
│   ├── qq/                     登录态，删了要重新扫码 ★
│   ├── config/                 OneBot 的 HTTP 服务器/客户端配置
│   └── cache/qrcode.png        登录二维码落这里
├── releases/                   ← 代码快照，回滚用，自动保留最近 5 份
├── backups/                    ← 数据备份，默认留 14 份
├── docker-compose.yml
├── update.sh                   更新 / 回滚
└── backup.sh                   备份数据
```

`app/` 和 `data/` 是宿主机上的真实目录，容器重建不会丢东西。

---

## 二、前置检查（5 分钟，跳过会踩坑）

SSH 上服务器，逐条跑：

```bash
# 1. 系统版本（Debian 系、RHEL 系都行，只是装包命令不同）
cat /etc/os-release | head -3

# 2. docker 在跑没有（1Panel 已装的话这步就过了）
docker version --format '{{.Server.Version}}'
systemctl is-active docker

# 3. compose 插件（命令是 docker compose，中间有空格的 V2）
docker compose version

# 4. 磁盘（记忆库 200MB+，备份要留空间，至少 5G 空闲）
df -h /opt
```

> **唯一可能卡住的是 compose 插件。** `docker compose version` 报
> 「is not a docker command」就是缺它，按系统挑一条：
>
> | 系统 | 命令 |
> |---|---|
> | Alibaba Cloud Linux / Rocky / CentOS 8+ | `dnf install -y docker-compose-plugin` |
> | CentOS 7 | `yum install -y docker-compose-plugin` |
> | Ubuntu / Debian | `apt install -y docker-compose-v2` |
>
> 别去装老的 `docker-compose`（Python 版，已废弃，和 V2 的 compose 文件语法有出入）。
>
> **脚本不写死包管理器。** `update.sh` / `bootstrap.sh` 用 `pkg_install` 按存在
> 的命令依次试 `apt-get → dnf → yum → microdnf → apk`，同一份脚本在两种系上都能跑。
> 1.0.5 起才是这样；更早的版本写死 `apt-get`，在 RHEL 系机器上会直接报
> `apt-get: command not found`（RHEL 系根本没有这个命令，不是脚本坏了）。
>
> Ubuntu 26.04 专属的一个坑：装 docker 时 `apt` 报 `Unsupported distribution`，
> 因为 Docker 官方源里还没有 26.04 的代号。用系统自带的 `docker.io` 就够
> （本项目只用 docker 的基础功能）：`apt install -y docker.io docker-compose-v2`。
> **不要**为此去改系统代号。

端口方面，这套东西**不需要在安全组/防火墙放行任何新端口**：

| 端口 | 用途 | 暴露范围 |
|---|---|---|
| 6099 | NapCat WebUI | 只绑 `127.0.0.1`，走 SSH 隧道 |
| 3000 | NapCat 的 HTTP API | 只在 docker 内网 |
| 8080 | qqchat 收消息 | 只在 docker 内网，**没有** ports 映射 |

---

## 三、首次部署

### 3.1 本地打包

在 Windows 上，项目根目录（`memtk/`，里面有 `qq_chat.py` 那一层）：

```bash
python deploy/pack.py
```

会打印：

```
版本   1.0.0
文件   ...\memtk\dist\memtk-1.0.0.tar.gz
大小   168.3 KB / 26 个文件
sha256 9f2c...
```

`dist/` 下会得到 `memtk-1.0.0.tar.gz` 和 `.sha256` 两个文件。

> 包里只放 `.py` 和 `deploy/` 下的脚本，数据库不进包。`pack.py` 顺手做了两件
> Windows 特有的事：把 `.sh` 的 CRLF 换成 LF（不然服务器上报
> `bash\r: No such file`），给 `.sh` 补上 755 权限（Windows 没有可执行位）。

### 3.2 传上去

任选一种：

```bash
# A. 命令行（推荐，能看到进度）
scp dist/memtk-1.0.0.tar.gz dist/memtk-1.0.0.tar.gz.sha256 root@<服务器>:/tmp/

# B. 1Panel 网页：文件 → /tmp → 上传（两个文件一起传）
```

### 3.3 一条命令装完

```bash
ssh root@<服务器>
# 先只解出 bootstrap.sh 再执行它（脚本本身也就能被后续版本替换）
mkdir -p /tmp/memtk && tar xzf /tmp/memtk-1.0.0.tar.gz -C /tmp/memtk deploy/bootstrap.sh
bash /tmp/memtk/deploy/bootstrap.sh /tmp/memtk-1.0.0.tar.gz \
     --admin 778592609 --group 966348161
```

`--admin` 填你自己的 QQ 号（**不能填机器人号 2082207556**，那个号发的消息在入口就被
当成自己过滤掉，命令永远收不到）；多个用逗号隔开：`--admin 111,222`。

脚本会依次：检查 docker → 建目录 → 解包 → 装 `update.sh`/`backup.sh` 到
`/opt/qqbot` → 写 compose → 生成 `bot_config.json` → 拉镜像 → 起容器 → 等健康检查
→ 打印下一步。跑完最后是一段「下一步」，照着做。

> **不想用脚本、想在 1Panel 面板里点？** 看第十节，两种方式只能选一种，
> 不要两边都建——会变成两个 compose 文件抢同一个容器名。

### 3.4 扫码登录

1Panel → 文件 → `/opt/qqbot/napcat/cache/qrcode.png` → 下载到手机 → 手机 QQ 扫。

二维码约 2 分钟过期，过期就重启 napcat 容器再等一张：

```bash
docker restart qq-napcat && sleep 20 && ls -l /opt/qqbot/napcat/cache/qrcode.png
```

扫码成功后日志里会有 `[Core] [Login] 登录成功` 之类的话。**登录态存在
`/opt/qqbot/napcat/qq`**，以后重启不用再扫；这个目录删了就得重扫。

### 3.5 配 OneBot 通路（最容易错的一步）

两头都要配。

```bash
# 本机开隧道（另开一个终端，别关）
ssh -L 6099:127.0.0.1:6099 root@<服务器>
```

浏览器开 `http://127.0.0.1:6099/webui`，token 在这里拿：

```bash
docker logs qq-napcat 2>&1 | grep -i "WebUi Token"
```

进「网络配置」，各建一个：

| 类型 | 字段 | 值 | 为什么 |
|---|---|---|---|
| **HTTP 服务器** | Host | `0.0.0.0` | 填 `127.0.0.1` 的话 qqchat 容器连不进来 |
| | Port | `3000` | 和 compose 里 `--napcat-api http://napcat:3000` 对应 |
| | Token | 留空 | 只在 docker 内网通信，没暴露到宿主机 |
| **HTTP 客户端** | URL | `http://qqchat:8080/` | 用 compose 的**服务名**，不要写 `127.0.0.1` |
| | 消息格式 | `Array` | 代码按数组格式解析 |
| | 启用 | 是 | |

### 3.6 填 API key

二选一（推荐第一种，改完立刻生效、文件权限自动收紧）：

```text
私聊机器人发：  #设置 key sk-xxxxxxxx
```

或者直接改 `/opt/qqbot/data/bot_config.json` 的 `llm.api_key`（改完 2 秒内自动生效，
不用重启）。也可以顺手把 `llm.model` 填上，比如换第三方端点：

```json
"llm": {
  "base_url": "https://api.deepseek.com/v1",
  "model": "deepseek-flash",
  "api_key": "sk-xxxxxxxx"
}
```

三项留空 = 跟随环境变量 `MEMKIT_*`，环境变量也没有 = 代码内置默认
（`deepseek` + `deepseek-flash`）。**优先级：配置文件 > 环境变量 > 内置默认。**

### 3.7 验收

```bash
docker logs --tail 20 qq-chat
```

应该看到（顺序可能略有不同）：

```
[ver] memtk 1.0.0
[tz] 记录时区 UTC+8｜本地时间 2026-11-25 12:00:00
[ready] 记忆库 /data/qq_memory.db｜成员 482 个｜scope=group:bt
[config] 群 966348161｜管理号 778592609｜记录 开（全部）
[llm] 接口 https://api.deepseek.com/v1（配置文件）｜模型 deepseek-flash（配置文件）｜key sk-…abcd（配置文件）
[live] 机器人身份 2082207556 → uid xxx（昵称）
[listen] http://0.0.0.0:8080
```

三行必须对得上，不对就别往下走：

| 行 | 要确认的 |
|---|---|
| `[ver]` | 和你打的包版本一致 |
| `[config] 群/管理号` | 是你填的，不是占位值 `10000001` |
| `[llm] key` | 不是空的，括号里是「配置文件」而不是「默认」 |

然后群里 @机器人 说句话，能回就通了。

---

## 四、日常改配置（不重启、不动代码）

三个入口，改哪个都行，效果一样——因为容器里只有一个配置对象，文件一变就热加载：

| 入口 | 适合改 | 生效 |
|---|---|---|
| QQ 里发命令（`#帮助`） | 群、管理号、字数、温度、key、开关 | 立刻 |
| 1Panel 文件编辑 `bot_config.json` | 一次改多项、改错了直接看原文 | 2 秒内 |
| 命令行 `docker exec` | 不建议，没必要 | — |

几条实操要点：

- 改错了不用怕：`save()` 在写盘**之前**会留一个 `bot_config.json.bak`，正好是上一个正确版本，`cp` 回去就行。
- **管理命令只在私聊生效**：群里发什么命令都静默，连 @ 了也不回——唯一例外是
  `#投喂`（那是玩法，不是设置）。所以命令结果的提示、报错、拒绝都不会出现在群里。
- `#设置 key` 只能在私聊里发：不是因为它被拒绝会提示，而是群里压根不响应。
- 管理号列表支持一行多个：`#管理 111 222 333`。
- 删管理号删到最后一个会被拒绝——防的是「远程把自己锁在门外，只能上服务器改文件」。
- 字数改了但回复还是被截断？那多半是 `max_tokens` 不够。`#设置 字数 150` 时如果
  `字数×1.2 > max_tokens`，机器人会当场提醒你该改哪个。
- **冒泡的免打扰时段**默认 `0-9` 点（`chatter.idle_quiet_from` / `idle_quiet_to`），
  这个钟点群里本来没人，冒一句只会在别人锁屏上弹通知。改起止：
  `#设置 静音起 23` / `#设置 静音止 7`；起 > 止表示跨零点；两项设成一样等于不设。
  只作用于冒泡，不拦插话（插话是有人说的话引起的，那不算「无缘无故开口」）。
  注意冒泡总开关 `#设置 冒泡 30` 不打开的话，免打扰无从谈起（默认就是关的）。

---

## 五、更新（以后 90% 的操作都是这一节）

### 5.1 三步走

> **先确认 `update.sh` 在不在。** 它是 `deploy/` 里的文件，`bootstrap.sh` 会替你装到
> `/opt/qqbot/`；但**手动部署（附录 A）那套没跑 bootstrap，服务器上就没有这个脚本**，
> 直接敲 `bash /opt/qqbot/update.sh` 只会得到 `No such file or directory`。
>
> ```bash
> ls -l /opt/qqbot/update.sh          # 没有就往下走
> mkdir -p /tmp/u && tar xzf /tmp/memtk-1.1.0.tar.gz -C /tmp/u deploy/update.sh deploy/backup.sh
> install -m 755 /tmp/u/deploy/update.sh /opt/qqbot/update.sh
> install -m 755 /tmp/u/deploy/backup.sh /opt/qqbot/backup.sh
> ```
>
> 只装一次。1.0.4 起脚本会自动从运行中的 `qq-chat` 容器读出编排文件的实际位置
> （1Panel 那份在 `/opt/1panel/docker/compose/qqbot/docker-compose.yml`），
> 不用你改路径；探测不到时用 `QQBOT_COMPOSE=... bash /opt/qqbot/update.sh ...` 指定。

```bash
# ① 本地：改完代码，改版本号，打包
#    只改小功能 → 1.0.1；加了一段逻辑 → 1.1.0
echo 1.0.1 > VERSION          # Windows 下用编辑器改 VERSION 文件也行
python deploy/pack.py

# ② 传上去
scp dist/memtk-1.0.1.tar.gz dist/memtk-1.0.1.tar.gz.sha256 root@<服务器>:/tmp/

# ③ 服务器：一条命令
bash /opt/qqbot/update.sh /tmp/memtk-1.0.1.tar.gz
```

成功时是这样：

```
[update] 校验 sha256
[update] 当前代码快照 → releases/code-20261125-1215.tar.gz（版本 1.0.0）
[update] 语法检查
  9 个 .py 文件全部通过
[update] 同步代码 1.0.0 → 1.0.1
[update] 重建容器
[ok] 更新完成：1.0.0 → 1.0.1
```

失败时会自己退回去，并且不会留下半新半旧的状态：

```
[warn] 启动自检失败，自动回滚
    Traceback ...
[ok] 已回滚并恢复正常，当前版本 1.0.0
[fail] 本次更新已撤销，服务在 1.0.0 上继续跑。
```

### 5.2 它内部做了什么（为什么这样设计）

| 步骤 | 做了什么 | 为什么 |
|---|---|---|
| 1 | 校验 `.sha256` | 传一半的包解开后是「少几个文件」，报错会指向莫名其妙的 ImportError |
| 2 | 快照当前代码到 `releases/` | 回滚的原料。只快照代码，几百 KB，不用心疼 |
| 3 | 解到 `releases/stage-*` 做 `ast` 语法检查 | 语法错误在**换文件之前**就拦住，服务器一个字节都没动 |
| 4 | `rsync -a --delete` 同步进 `app/` | `--delete` 保证改名/删掉的文件不会残留（残留的 py 会被 import，是最阴的一类 bug） |
| 5 | `up -d --force-recreate qqchat` | **必须重建**：代码目录是 bind mount，普通 `restart` 不会重新解析挂载源 |
| 6 | 轮询 `127.0.0.1:8080` 40 秒 | 真正的「能干活」检查，比 `docker ps` 看着 Running 靠谱 |
| 7 | 失败 → 从快照 rsync 回去 → 再重建 | 自动兜底，夜里更新不用守着 |

几个刻意的选择：

- **不用 `git pull`。** 这个项目带着配置和 200MB 记忆库，不适合推公开仓库；而且服务器上没装 git 的话又是一条新依赖。
- **不删目录重解压。** 删掉 `app/` 再建，容器挂的还是旧 inode，必须连带重建容器，失败面比 rsync 大得多。
- **不重启 napcat。** `--no-deps` 就是为了这个，否则每次更新都掉一次线、重连一次。
- **`deploy/` 不进 `app/`。** 脚本和 compose 住 `/opt/qqbot`，`app/` 里只留能跑的代码，`rsync --delete` 才不会把脚本扫掉。

### 5.3 版本号规则

| 改动 | 版本号 | 例子 |
|---|---|---|
| 改提示词、改文案、修 bug | `1.0.1 → 1.0.2` | 第三位 +1 |
| 加功能、改行为 | `1.0.2 → 1.1.0` | 第二位 +1 |
| 改了 compose / 目录结构 / 依赖 | `1.1.0 → 2.0.0` | 第一位 +1，**并且要读 5.5** |

版本号会打在日志第一行 `[ver] memtk x.y.z`，更新脚本也会核对
「日志里的版本」和「包里的版本」是否一致——不一致说明挂载指错了地方。

**1.0.8 起脚本自己找对目录。** 代码目录不再死认 `/opt/qqbot/app`，而是问 docker
要 `qq-chat` 容器的 `/app` 挂载源，写进去的永远是容器真正读的那份。1Panel「编排」
生成的 compose 常用相对路径（`./app:/app`），解析出来是
`/opt/1panel/docker/compose/<项目>/app`——和 `/opt/qqbot/app` 是两个目录。之前脚本
按后者更新，结果是「语法检查通过、容器重建成功、日志干净」，只有版本号不动，
收尾打一句「更新完成 1.0.5 → 1.0.5」，很难看出根因。

现在遇到这种情况会先警告：

```
[warn] 代码目录按容器实际挂载取：/opt/1panel/docker/compose/qqbot/app
[warn] （/opt/qqbot/app 不是容器读的那份，写进去等于没更新）
```

想强制指到某处用 `QQBOT_APP=/path bash update.sh <包>`。确认容器实际挂载：

```bash
docker inspect -f '{{range .Mounts}}{{.Source}} => {{.Destination}}{{"\n"}}{{end}}' qq-chat
```

同样的坑在数据目录上也存在：`/data` 挂在哪，`bot_config.json` 就在哪。脚本会顺带
打一行提示，改配置前先看那行，别改到一个容器不读的文件上。

**「同步成功但版本号不动」的第二种原因（1.0.9 修）。** rsync 默认用「大小 + mtime」
快速判断文件变没变。`pack.py` 早期把包里所有文件的 mtime 固定成 0，而 `VERSION`
从 `1.0.5` 改成 `1.0.8` 字节数一模一样（都是 5 字节），于是 rsync 认定「没改」直接
跳过：代码同步了、容器重建了、日志干净，只有版本号原地不动。现在两头都堵上了——
`pack.py` 写构建时刻，`update.sh` 用 `rsync --checksum` 按内容比对。

同一件事对 Python 也有影响：`.pyc` 的失效判断看「源文件 mtime + 大小」，恒定 mtime
会让容器继续加载旧字节码，表现是「文件是新的、跑的是旧的」。所以脚本同步完会删掉
`app/__pycache__` 让它重编。

### 5.4 只想临时改一行（不走打包）

代码是 bind mount，直接改文件就生效：

```bash
# 1Panel 文件管理 或 vim 改 /opt/qqbot/app/xxx.py
vim /opt/qqbot/app/qq_chat.py
docker restart qq-chat
```

**但记住：下次 `update.sh` 会把它覆盖掉。** 这个通道只适合「线上救火」，
改完当天要把同样的改动回到本地项目里，否则下次更新就白改了。

### 5.5 更新了 compose 怎么办（2.0.0 那类）

compose 改动不能靠 `update.sh`（它只管 `app/`）。流程是多一步：

```bash
# 包里已经带了新的 deploy/docker-compose.yml
bash /opt/qqbot/update.sh /tmp/memtk-2.0.0.tar.gz   # 先换代码
diff /opt/qqbot/docker-compose.yml /tmp/memtk/deploy/docker-compose.yml   # 看清楚差什么
cp /opt/qqbot/docker-compose.yml /opt/qqbot/docker-compose.yml.bak
cp /tmp/memtk/deploy/docker-compose.yml /opt/qqbot/docker-compose.yml
docker compose -f /opt/qqbot/docker-compose.yml up -d --force-recreate qqchat
```

> `cp` 之前一定要 `diff` 一眼。compose 里可能有你手改过的群号、路径，
> 直接覆盖会把它们冲掉。

---

### 5.6 1.2.0 之后要手动做两件事（各一次）

更新本身不用管这些，但这两步不做，新功能等于没开。

**① 回填画像** —— 把记忆库里的历史消息灌进画像。不跑的话，画像只能从
更新那一刻开始长，几十万条旧档案白放着。

```bash
# 先进容器，脚本都在 app 目录
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json'

# 先看看会处理多少、不写库
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --dry-run'

# 只想补某个群、或者只补最近一年
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json \
  --scope group:123456789 --since 2025-01-01'
```

跑完最后会打「清理长尾词」和「画像规模」两段，看一眼人数对不对。

**回填有水位，可以反复跑。** 每处理 500 条就把「读到第几条」记进画像库
（`backfill_state` 表），下次从那里接着走，不会把「说过 2000 句」加成 4000。
所以：

- 先 `--limit 2000` 试水，满意了去掉 `--limit` 继续——它只会处理剩下的。
- 中途断了（Ctrl-C / 掉线）直接重跑，从断点开始。
- 确实要从头重算（画像库被清空过、或导入顺序乱了）：先 `--reset` 清水位，
  或者单次加 `--replay`。**这两个都会把计数再加一遍**，只在明确知道后果时才用。

**耗时取决于学不学全量词表，差二十倍。** 默认只对最近 60 天的消息学词
（`--terms-days 60`），四十万条 3~5 分钟；加 `--terms-all` 让每条消息都学词，
实测掉到 **80 条/秒、四十万条跑了 85 分钟**，因为每条要跑几十个候选短语、
每个候选两次 UPSERT。慢下来的代价不止时间：学进去的碎片九成只出现一两次，
`prune` 之后仍会剩三十多万行躺在那儿，不参与注入（注入只取 `n>=5` 的前 8 个）。
**除非确实想吃全历史的口头禅，否则别加 `--terms-all`。**

```bash
# 清水位（不清数据），之后下一次回填从头开始
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --reset'
```

**「认识 3 天」是时间戳被写错了，不是画像算错。** 1.2.4 及更早导入的库，
`memories.created_at` 全部等于「导入那一刻」（`memory.add()` 只会写
`time.time()`），四十万条 2022~2024 的聊天记录因此挤在同一天：画像对每个
老成员都说「认识 3 天」，半衰期衰减也算不出谁早谁晚。真实时间其实一直存在
`meta{"ts": "2022-02-16 21:33:45"}` 里，只是没人读。

1.2.5 起回填优先读 `meta.ts`，并给了两条补救命令：

```bash
# ① 按 meta 里的原始时间重写 created_at（八秒，只动这一列）
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --fix-time'

# ② 重算画像（first_at 只在为 0 时写入，不删就永远是「认识 3 天」）
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --rebuild'
```

`--fix-time` 不动 `last_used_at`，这是刻意的：每日整理靠它判断「久未使用」，
四十万条老消息一旦被标成「2022 年就没再用过」，下一次整理会按衰减阈值把
短碎话成批删掉。`--rebuild` 会先清这个群的成员/词表/关系再重算，表达和
自我认知不动。

`--rebuild` 默认只对最近 60 天学词，而修好时间后「最近 60 天」才真是最近
60 天，所以群说法会从三十多万个降到几千个——这才是「这个群现在的调调」。
想要全历史的说法就加 `--terms-all`（85 分钟）。

**「说话 N 条」数的是记忆块，不是发言条数。** 一条记忆是一个 chunk：同一个人
连着说的几句被 `" / "` 拼在一起（检索单元要比单条消息长一点才有上下文）。回填
最早每块只 `+1`，于是 `#人物` 读到的是块数——实测某人 341 块对应 424 条，少两成。
1.3.3 起回填按块内句数累加，老数据用一条命令校正（几秒，不用重跑回填）：

```bash
# 先看差多少
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --fix-count --dry-run'
# 确认后真写
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --fix-count'
```

别拿成员库的 `msg_count` 当基准：重复导入同一段记录时 `memories` 靠 salt 幂等
不涨，`uid_for` 却每条都 `+1`，那个数会虚高（本地副本实测高 37%）。

**词表里的群昵称要清一次。** 清洗规则改了，存量数据不会自己变干净。1.3.1 起：

```bash
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --scrub --dry-run'
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --scrub'
```

`--scrub` 只删词表里含昵称/`@`/`[回复 …]` 的条目和带人名的表达，几秒钟，
不重跑回填，也不动 `msg_n`。

**群里怎么叫某人，得单独登记。** 这是「口头称呼对不上 QQ 号」的根因：群里叫
「老张」「印刷佬」，而他 QQ 昵称可能叫「张三」，一个字都不沾，任何模糊匹配都
查不到——不是算法不够好，是信息根本不在库里。三种来源：

```bash
# ① 手填（最可信，一次一条，私聊发）
#人物 称呼 加 老张 2799282971
#人物 称呼          看已登记的叫法
#人物 称呼 删 老张   删（群里两个老张时，后面再带 QQ 号只删那一条）

# ② 从历史 @ 共现里挖候选（纯字符串统计，不调模型）
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --mine-alias --dry-run'
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --mine-alias'
```

挖掘的原理只有一条：`@老张 印刷佬你这批料不行` —— **紧跟在他名字后面那几个字，
往往就是叫他的另一种方式**。三道过滤挡噪音：候选必须是这个群里反复出现的说法、
同一人至少出现 3 次（`--alias-min` 可调）、**70% 以上都指向同一个人**（否则
「老哥」这种泛称会被当成某人的名字）。挖出来的在 `#人物 称呼` 里标「挖出来的」，
删错一句命令就回去了。

登记完的效果：`#人物 老张` 能查到人、提示词里多一行「别人叫他」、问句里的
叫法能换成真名。

**③ 曾用名不用登记**：`#人物` 查不到时会去导入库的 `nick_history` 里找。
66.9% 的号换过名，叫人家三年前的名字是最常见的情形。

**画像记在哪个群号上，必须和运行时一致。** 记忆库是单 scope 的，而 scope 是
人起的名字（默认 `group:bt`，见 `qq_chat.py` 的 `--scope`），里面没有「这是
哪个群」的信息。回填只能靠下面四步决定 gid，从可信到不可信：

1. `--gid 966348161` 显式指定
2. 配置 `record.group`（群里发 `#设置 归属群 966348161`）——**推荐，填一次以后都对**
3. `groups` + `listen_only` 合起来只有一个群时，用它
4. 都不成立 → 用 scope 末段，并打印警告

第 4 步**不再替你挑群**。主群往往是只听不说的那个，按顺序取「第一个」正好
会取到测试群，那比不猜更糟。

**画像类命令都在私聊里发**，而私聊没有「当前群」。所以 `#人物` / `#说法` /
`#画像` / `#表达` 一律默认看 `record.group`（主群）；要看别的群，把群号写在
命令最前面：`#人物 966348161 张三`。`#状态` 则把每个在看的群各列一行，
主群标 ★。

1.2.2 及更早回填过的库，数据可能全挂在 `bt` 这个 gid 下，表现为
`#状态` 显示「画像：0 人」而回填日志说「482 人」。**不用重跑**，改个名就行：

```bash
# 先看一眼错挂在哪
docker exec -i qq-chat python - <<'PY'
import sqlite3
c = sqlite3.connect("/data/profiles.db")
for r in c.execute("SELECT gid,COUNT(*),SUM(msg_n) FROM members_profile GROUP BY gid"):
    print(r)
PY

# 改名（自动处理目标 gid 已有的实时数据）
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --regid bt:966348161'
```

多个群共用一个 scope 时，回填分不出哪条消息属于哪个群，只能记到
`record.group` 指定的那个；要给每个群独立画像，得让它们各自一个 scope。

**② 学表达**（可选，会花 token）—— 让模型读一批群聊，提炼这个群的说话方式。
一次 120 条样本、分 2 批调用，几毛钱。

**日常就在私聊里学，不用上服务器**（管理号，私聊）：

```
#表达            看：条数、平均分、场景分布、多久前学的
#表达 学 120     学一遍（默认 120 条，范围 30~400）
#表达 清 40      只留分数最高的 40 条
```

学的两道锁：**管理号 + 私聊**。群里发**不会有任何回应**——不是「拒绝并提示」，
是完全不响应。这句很重要：群里每一句回话都是一次发言，而群规是「除投喂不
主动说话」；回一句「只能在私聊发」既说了话，又把管理入口的存在告诉了所有人。
私聊是一对一，谁花钱谁自己点。

跑的时候**同步阻塞 20~40 秒**：这几批模型调用期间群消息在队列里排队，回复
会晚到。所以默认只采 120 条（2 批），一次别学太多。同一分钟内重复触发会被
拦下（防手抖连点）。

命令行方式仍在，适合想先 `--dry-run` 看效果、或一次跑很大批量：

```bash
docker exec -it qq-chat sh -c 'cd /app && python expression.py learn \
  --config /data/bot_config.json --samples 200 --dry-run'   # 先看学到什么

docker exec -it qq-chat sh -c 'cd /app && python expression.py learn \
  --config /data/bot_config.json --samples 300'              # 满意了再写库
```

**`--scope` 和 `--gid` 是两件事，别混。** `--scope` 是记忆库里的命名空间
（`group:bt`），决定「从哪批语料里学」；`--gid` 是真实群号
（`966348161`），决定「学到的东西记在谁名下」。

不带参数时就是最常用的那种：从库里所有群聊采样，记到 `record.group`
指定的群号上——也就是运行时会去查的那个。1.2.5 及更早把 gid 直接当
scope 用（拿群号去查 `scope='group:bt'`），结果一条样本都采不到，或者
采到了却写到运行时不会查的群号上。

```bash
# 想指定：这批语料记到主群名下
python expression.py learn --config /data/bot_config.json --scope group:bt --gid 966348161

# 看学了什么 / 只留分数最高的 40 条
python expression.py list  --config /data/bot_config.json
python expression.py prune --config /data/bot_config.json --keep 40
```

**主群只听不说的时候也可以先学。** 学到的东西按 gid 存着，哪天主群进了
`groups`、机器人开口，`inject()` 立刻就能用上——不用等它先在新群里从零
积累。反复跑不会重复入库：同一句只加分数（0.5 → 0.65 → 0.8），最多 1.0。

学完发 `#表达` 能看到清单、分数和「最近学于什么时候」。**别把它做成自动的**
——表达学习要调模型，群里任何人都能触发的话，账号很快会被刷空。现在这条
路只有管理号私聊能走，其余一律拒绝。

**③ 向量检索（可选，要先有 embedding 服务）**

DeepSeek 只有 chat 接口，没有 `/embeddings`，填 deepseek 的模型名会 404。
要开就配一个真正提供 embeddings 的服务：

```
#设置 向量 bge-m3        （或你服务商的实际模型名）
#设置 url https://...    （如果 embedding 和 chat 不在同一个端点）
```

然后回填向量（只处理还没有向量的，可以反复跑）：

```bash
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json \
  --embed-only --embed-limit 2000'
```

`#状态` 里会显示「向量：xxx」；如果配了但库里没向量，启动日志会直说
「先跑 backfill.py --embed-only」。

**④ 1.3.6 起的三处行为变化（不用手改，升级自动生效）**

配置版本 10 → 11。老配置文件里「仍然是旧默认值」的三项会被改掉（你手动调过的
不动，启动日志会打 `[config] 默认值升级：…`）：

| 项 | 旧 | 新 | 为什么 |
|---|---|---|---|
| `reply.max_chars` | 150 | 50 | 76000 条真人发言的中位数是 **7 个字**，84% 在 15 字以内，P99 才 47。150 是「长文」量级，写多少遍「要简短」都改不过来 |
| `reply.max_tokens` | 800 | 200 | 上限留太多，模型一定会铺垫 |
| `reply.temperature` | 0.7 | 0.9 | 0.7 配合规则式提示词容易滑进「标准答案腔」 |

新增两项：

- **`reply.person_facts`（默认开）**：问「我是谁 / 你还记得我吗 / 咱俩什么关系 /
  老张是谁」时，**不再做字面检索**，改读画像里的结构化事实（认识多久、喂过几次、
  常来往的人）+ 这个人最近说过的原话。原因是那类问句的检索结果毫无意义——实测
  问「我是谁」召回的是「你是我他是你我是谁？」，「咱俩什么关系」召回的是「咱就不
  说冷漠不冷漠」，字面分很高、语义全无关，模型只能顺着问句编。
- **`reply.few_shot`（默认 4）**：拿这个群最近几条**真人发言**当示例。示例是正向
  的，比十条「要短、要口语、要像人」管用。置 0 会明显回到 AI 味。
- **`persona.bowl_affects`（默认开）**：白饭终于影响行为了——0 碗时字数系数降到
  0.35、主动接话概率乘 0.35；快没饭时 0.7。**仍然不拦回复**（那会变成「饭没了
  就不理人」，最难查）。想退回「白饭只是文案」就 `#设置 饱腹 关`。

对应的调参命令：`#设置 字数 40` / `#设置 示例 0` / `#设置 事实卡 关` / `#设置 饱腹 关`。

---

**⑤ 1.4.0 起的四处行为变化（不用手改，升级自动生效）**

配置版本 11 → 12，只新增三个段（`energy` / `merge` / `follow`）和一个
`reply.quote`，**不改任何已有默认值**，所以老配置一个字都不用动。
1.4.1 配置版本 12 → 13，给 `follow` 加了 `lead_idle_s` / `life_max_min` /
`join` / `lead_judge`，`window_min` 不再使用（留在文件里也无害）。

| 变化 | 默认 | 一句话 |
|---|---|---|
| 连发合并 | 静默 2 秒 / 最多等 6 秒 | 群友把一件事拆几条短句发时，等他说完再一起看 |
| 会话窗口 | 一轮一人主管 / 60 秒空档散场 | 聊起来之后不 @ 也接着判断；这一轮可以是多人的 |
| 引用回复 | `auto` | 短句和插话不再带引用卡片 |
| 精力 | 起始 0.7 | 白饭和精力分家，聊天多的群不会再长期「饿」 |

**① 连发合并（`merge`）** 解决的是「答非所问」，不是「被打断」：原来收到 @
立刻跑模型，群友第 2、3 条补充还在队列里排队，答的是半句话。

- `merge.quiet_s = 2.0`：静默这么久算说完。`merge.max_wait_s = 6.0`：从第一句
  起最多等这么久，防止对方一直打字。
- `merge.fast_len = 20`：够长、或结尾是句末标点的「被 @」消息不等，直接回。
  单条 @ 的即时感靠这一条保住。
- 合并期间**主动接话和复读一律让路**；合并后只扣一碗饭、只占一次冷却。
- 想退回逐条回：`#设置 合并 关`；只想调等待：`#设置 合并等待 3`。

**② 会话窗口（`follow`）** 解决的是「他一停 @，对话就断」。

1.4.1 起窗口是**按群开的一轮对话，可以有多个人**，不再是「群+某个人」各开
一个——原来 A 和 B 同时跟它聊，等于它在群里开两条线，接起话来必然串。

- 被 @ 回成功 → 开一轮（或并进正在聊的那一轮），默认他当「主要逻辑人物」。
  **并进去之前先判上一轮死没死**：窗口没人说话时不会主动清理，能在内存里躺
  一整晚；直接接上就等于让新的一轮背着上一轮的连回计数、起始时间和老成员，
  最典型的表现是「@ 完刚聊一句，窗口就撞 60 分钟兜底散场」。已经散了的直接
  开新一轮，计数归零、成员清空。
- **窗口内成员说话**：跳过 8% 抽签，直接让模型判断接不接（`follow.hard = true`；
  设 `false` 则改成 35% 概率抽查，更不粘人）。
- **窗口外的人插话**：不再是随机接话，改为先问一句「他这句跟正在聊的是不是
  一件事」（`follow.join = true`）。有关就并进这一轮，无关就一声不吭。
  关掉 = 谁都不许插，`#设置 插话 关`。
- **窗口什么时候结束，盯人不盯表**：多人时会判一个「主要逻辑人物」（按对话
  内容，判不出来就用发起人）。他超过 `follow.lead_idle_s`（默认 60 秒）没吭声，
  **先看有没有别人接上话头**——有就把主导权交给还在说话的那个人，窗口继续；
  整轮没一个人还在说话，才算散场。U2 连说十句、开窗那位一声不吭，这时候该做的
  是换主人物，不是关窗。已经沉默的人也不能被模型点成主人物。
- 兜底 `follow.life_max_min = 60`：一轮最长活 60 分钟，防主人物被反复换人
  导致窗口永不关闭（0 = 不限）。
- **限流独立**：`follow.max_per_hour = 12`，插话跟进也共用这一份额度，不占
  `chatter` 那套 10 分钟间隔。一小时内无论几个人在聊，最多回 12 条。
- **单轮连续回复上限 10 条**（`follow.max_reply`）。到顶之后不再无条件接，
  每条都单独问一次模型「还该继续吗」，模型说停就关窗。
- 绝对上限 30 条（`follow.abs_max`）：到这儿连问都不问，直接收工——防模型
  一直说「继续」变成刷屏。
- 关掉：`#设置 跟聊 关`。调上限：`#设置 连回上限 15`。调整空档：
  `#设置 空档 90`（主人物 90 秒不说话才散）。

**③ 引用回复三档（`reply.quote`）** 原来只要给了 message_id 就带引用，于是
每条回复都是一块引用卡片，"8 个字配一个大引用块"是最像机器人的组合。

- `auto`（默认）：主动接话 / 会话窗口 / 短句 不带；回答较长、或 30 秒内两个
  人以上 @ 了我 才带。
- `always` 每条都带（老行为），`never` 从不带。
- 命令：`#设置 引用 自动` / `#设置 引用 从不` / `#设置 引用 总是`。

**④ 精力与白饭分家（`energy` + `persona`）** 这是本次最要紧的一处。

原来的问题是：白饭只有两个入口（`#投喂` +5、聊天里提到「投喂」+1），却有两个
出口（每 3 小时 -1、每回一句 -1）。**群里没人说"投喂"这两个字，10 句就见底，
之后永久 0**——而 0 碗会把话长系数压到 0.35、主动概率压到 2.8%。于是"没人玩
投喂"这件纯玩法的事，变成了"它坏了"。

现在拆成两条轨：

| | 白饭 `bowl` | 精力 `energy` |
|---|---|---|
| 怎么涨 | 投喂，或饿着自己偷吃（见下） | 每条真人消息 +0.02 |
| 怎么掉 | 每句 -1、白天每 3 小时 -1、夜里每 5 小时 -1 | 每句 -0.08、每小时 -0.15 |
| 影响什么 | **只影响提示词里的语气**（想不想吃饭） | 话长系数 + 主动概率 |

一个群只要有人在聊天，精力就自己回上来；冷群自然蔫。`status_line` 现在同时
报两项：`精力 72%（精神头很足），白饭 30 碗（白饭够吃，饱饱的有力气）`。

**白饭自愈** 白饭原来只有投喂一个入口，没人发「投喂」就永久见底，最后变成
「它越来越没劲」——一件纯玩法的事坏成了行为故障。现在补了一条：

- 低于 `snack_below`（默认 28 碗）且没人喂，隔 `snack_gap_min~max`（默认
  40~120 分钟，随机）自己加 `snack_amount_min~max`（默认 3~8 碗，随机）。
- **碗越少越容易偷到多的**：众数按「离吃饱还有多远」插值，空碗时贴着 8 碗，
  快满时贴着 3 碗。均匀随机的话会出现「饿到 1 碗只扒两口」的怪观感。
- 只补到 `snack_cap`（默认 28 碗），**吃不满**。上限 40 碗还是只能靠投喂——
  那 12 碗的空档就是投喂玩法的位置。
- 到点但饭已经够吃（≥28 碗），计时直接清零，等真掉下来再重新排，不提前守着表。
- 有人投喂就把下一顿往后推，不会出现「我喂了它，它还说偷偷吃了两口」。
- **夜里（`night_from`~`night_to`，默认 0-10 点）不偷吃**，这段时间自然消耗也
  从 3 小时一碗改成 `night_decay_hours`（默认 5 小时一碗）。逐圈按当时钟点算，
  跨夜那段不会按白天速度错算。
- 吃完按 `snack_talk_chance`（默认 0.3）在群里嘟囔一句，语气是「自己偷吃」，
  不报数字、不说「我被投喂了」。这句**从本地 25 条文案池随机抽、避开最近 6 条**
  直发，不走模型——走模型十次有八次吐同一句。以下四种情况一律不出声：只听群、
  免打扰时段、正在跟人聊（有会话窗口）、有人正在连发。同一个群 20 分钟内最多
  嘟囔一次。
- 群里半天没人说话也不会漏：worker 每分钟替每个应答群推一次时间，不靠消息触发。

投喂：`#投喂` 10 碗，聊天里顺口提到（「投喂」「喂饭」「给你白饭」…）3 碗，
同一人 60 秒内只能喂一次。

调参：`#设置 偷吃 关` / `#设置 偷吃线 20` / `#设置 偷吃上限 28` /
`#设置 偷吃概率 0.3` / `#设置 偷吃台词 开`（改成让模型临场编）/
`#设置 夜耗 6` / `#设置 投喂量 8`。`#状态` 里多了「偷吃：X 分钟后」
或「偷吃：夜里，不吃」「偷吃：不饿，没排表」，不用去 persona.json 换算时间戳。

- 精力 0 → 话长系数 0.45、主动概率 ×0.45，但**仍然不拦回复**。
- 关掉：`#设置 energy.enabled false`（退回 1.3.x 的「饿就蔫」行为）。

---

## 六、回滚

```bash
bash /opt/qqbot/update.sh --list        # 看有哪些快照
bash /opt/qqbot/update.sh --rollback    # 退回最近一次更新之前
bash /opt/qqbot/update.sh --rollback 20261125-1215   # 退回指定快照
```

`--list` 的输出：

```
时间戳                 版本       大小
20261125-1215          1.0.0      176K
20261124-0930          0.9.3      172K
```

回滚只换代码，**不动数据**。记忆库的 schema 至今没变过，回滚是安全的。

唯一有变化的是 `profiles.db`（画像库）：1.2.0 给它加了几列（关系方向、
近期作息），升级时自动 `ALTER TABLE` 补上。退回到 1.1.0 时多出来的列会被
忽略（代码按列名取值，不是按位置），不会报错；退回去再升上来也不会重复加。

如果连容器都起不来了、脚本也跑不动，最后手段是手动铺一遍：

```bash
tar xzf /opt/qqbot/releases/code-20261125-1215.tar.gz -C /opt/qqbot/app
docker compose -f /opt/qqbot/docker-compose.yml up -d --force-recreate qqchat
```

---

## 七、备份与恢复

### 7.1 手动备份

```bash
bash /opt/qqbot/backup.sh
```

产物：`/opt/qqbot/backups/data-20261125-0300.tar.gz`，里面是

```
.bk-20261125-0300/qq_memory.db          在线一致性备份
.bk-20261125-0300/qq_memory.db.members.db
.bk-20261125-0300/profiles.db           画像库（删了不致命，但要重新攒）
bot_config.json                         含 key，注意别乱传
persona_state.json
_meta/VERSION  _meta/README.txt
```

默认保留最近 14 份。

> 为什么不是直接 `cp` 那个 `.db`：SQLite 在写事务中途被复制，可能拿到半个
> 事务。脚本是在容器里用 `sqlite3` 的在线备份 API 读的，拷出来的库能直接打开。

### 7.2 挂到 1Panel 计划任务

1Panel → 计划任务 → 创建：

| 项 | 填 |
|---|---|
| 任务类型 | 脚本任务 |
| 名称 | memtk 数据备份 |
| 执行周期 | 每天 03:00 |
| 脚本内容 | `bash /opt/qqbot/backup.sh` |

（建议顺手把备份目录同步到对象存储/另一块盘。1Panel 的「备份账号」能做这个。）

### 7.3 恢复

```bash
# 1. 停机器人（只停 qqchat，napcat 可以留着）
docker stop qq-chat

# 2. 解开备份
cd /opt/qqbot/backups
tar xzf data-20261125-0300.tar.gz
mv data/qq_memory.db /opt/qqbot/data/qq_memory.db.bad    # 先改名，别删
mv data/qq_memory.db.members.db /opt/qqbot/data/qq_memory.db.members.db.bad
cp .bk-20261125-0300/*.db /opt/qqbot/data/
cp .bk-20261125-0300/bot_config.json /opt/qqbot/data/     # key 丢了才需要这个
cp .bk-20261125-0300/persona_state.json /opt/qqbot/data/  # 白饭余额回到那时候
chown -R root:root /opt/qqbot/data

# 3. 起回来
docker start qq-chat
docker logs --tail 20 qq-chat
```

`bot_config.json` 里 `admins` 填错了导致没人能管，也是这条路径——把正确版本的
`bot_config.json` 拷贝回去，2 秒内热加载生效，连重启都不用。

---

## 八、1Panel 里的几个注意点

**1. 编排只用一个来源。** 你有两条路：

| 方式 | 操作 | 适合 |
|---|---|---|
| **A. 命令行（推荐）** | `bootstrap.sh` 建好，面板只用来**看**容器和日志 | 更新全靠脚本，路径固定，最省心 |
| **B. 面板编排** | 面板「容器 → 编排 → 创建」，粘贴 `deploy/docker-compose.yml` | 想在网页里点 |

选 B 的话：面板会把它复制到 1Panel 自己的 compose 目录
（`/opt/1panel/docker/compose/<项目>/docker-compose.yml`）。**更新仍然用命令行
`update.sh`**，1.0.4 起它会从容器标签里读出这份文件的真实路径，并把项目名
（`-p`）一并锁死——项目名一变网络名就从 `qqbot_qqbot` 变成别的，napcat 立刻
解析不到 qqchat，表现是「容器都活着但消息进不来」。
唯一要保证的是两处 compose 内容一致；最省事的仍是选 A，然后面板那边什么都别建，
容器列表里照样能看到这两个容器（1Panel 列的是 docker 里的容器，不管是谁创建的）。

**2. 日志看哪里。** 面板「容器 → qq-chat → 日志」和 `docker logs -f qq-chat` 是同一份。
compose 里已经限制成 `10m × 3` 个文件，不会撑爆磁盘。

**3. 不要用面板的「重建」按钮代替更新。** 它只重建容器，不会换代码。反过来，
`update.sh` 已经包含重建，也不用你手动点。

**4. 面板自身升级不影响这套东西。** 两个容器是 `restart: unless-stopped`，docker
守护进程重启后自己就起来了。升级 1Panel 前不用停机器人。

**5. 系统大版本升级前先备份。** `bash /opt/qqbot/backup.sh`，
然后把 `/opt/qqbot` 整个目录（不含 `backups`）复制一份到别的地方，
尤其是 `data/`（记忆库重建不了）和 `napcat/qq`（登录态，丢了要重扫码）。

---

## 九、排错速查

| 现象 | 大概率原因 | 怎么办 |
|---|---|---|
| `update.sh` 报 `apt-get: command not found` | 机器是 RHEL 系（Alibaba Cloud Linux / CentOS / Rocky），没有 apt | 1.0.5 起脚本会自己认包管理器；旧脚本先手动 `dnf install -y rsync`（CentOS 7 用 `yum`）再重跑 |
| `update.sh` 报「找不到编排文件」 | compose 在 1Panel 自己的目录，且容器没在跑（探测不到） | `QQBOT_COMPOSE=/opt/1panel/docker/compose/qqbot/docker-compose.yml bash /opt/qqbot/update.sh ...` |
| `update.sh: No such file or directory` | 手动部署路线没跑 bootstrap，运维脚本没装上 | 从包里取：见 5.1 开头 |
| 容器起来又退出 | 代码语法错误（`update.sh` 会拦住，手改文件则不会） | `docker logs qq-chat` 第一段 Traceback |
| 日志停在 `[llm] 没有可用的 key` | key 没配 | 私聊 `#设置 key sk-xxx` |
| 日志 `[config] 没设生效的群` | `groups` 空 | `#群 加 群号` |
| 日志 `[config] 管理号里有机器人自己的号` | admins 填成了 2082207556 | 换成你自己的号 |
| 发命令没反应 | 私聊发的是「#帮助」但管理号没设；或群里没 @ | 先确认 `[config]` 那行 |
| 群里有消息但机器人不回 | NapCat 的 HTTP 客户端没配 / URL 写成 127.0.0.1 | 改成 `http://qqchat:8080/` |
| 能收消息但发不出去 | NapCat 的 HTTP 服务器 Host 不是 `0.0.0.0` | 改 |

### @ 了不回复，按日志对号

`@` 只有一道限流：**同一个人在 `reply.cooldown`（默认 8 秒）内叫第二次**。每小时
上限、白饭余额、主动接话的额度都不作用于 `@`。所以「@ 不回」基本都能从日志一眼
定死是哪种：

| 日志 | 原因 | 怎么办 |
|---|---|---|
| 连 `[ask:被叫]` 都没有 | 群在 `listen_only`（只听不说）里，或者群号没配进 `groups` | `#状态` 看它列在「群：」还是「只听群：」下；只听群要挪进应答群。1.3.5 起这种消息的日志会写「只听群，不回应；这条 @ 了我」 |
| `[at?] @ 名单里是 'xxx'，我的号是 'yyy'` | at 段里的号和 `self_id` 不完全相等（全角数字、前导零、空格） | 1.3.5 起会打这行；把 `--self-id` 改成跟 at 段一致的写法，或回帖告知 |
| `[at?] ... 引用回复了我，但 reply.quote_as_at 关着` | 他是长按消息「回复」，没带 @，而开关被关了 | `#设置 引用算@ 开`（默认就是开） |
| `[at] ... 引用回复了我刚发的那条` | 正常：按引用认成「在叫我」 | 不用管，这是 1.3.5 起的行为 |
| 什么都没有，连 `[http] 事件` 都没有 | NapCat 没把这条消息推过来 | 查 NapCat 的日志和上报配置（HTTP 上报地址、事件类型里要勾群消息） |
| `[skip] ... 冷却中（3.2s < 8s）` | 同一个人 8 秒内叫了第二次 | 等两秒再叫；要放宽 `#设置 冷却 3` |
| `[delay] 这条排队 34s 才轮到` | 单工作线程被前面的慢消息堵着 | 等它跑完；频繁出现说明模型或检索太慢 |
| `[reply ✗] 没发出去（...）` | NapCat 侧没发成功：风控、群禁言、掉线 | 看括号里的 retcode，对照 NapCat 自己的日志 |
| `[llm] 返回空文本，这次不发` | 生成被内容审核拦了 | 换个说法；连续出现要查 system prompt |
| `[llm] 调用失败` 后面紧跟「脑子卡住了」 | 接口不通 / key 失效 | 私聊 `#设置 key sk-xxx`，再看 `#状态` 的 llm 来源 |

### 两个「认人」的开关（1.3.5）

QQ 里长按消息选「回复」**不会**自动带上 `@`，所以只认 at 段的话，「明明在回我却在
装死」会一直发生，而且日志里一点痕迹都没有。现在两种情况都算在叫我：

- `at` 段里有机器人的号（原有行为）
- 这条消息**引用回复**的是机器人刚发的某条（`reply.quote_as_at`，默认开）

要关：`#设置 引用算@ 关`。关了以后引用回复不触发回复，但日志仍会留一行 `[at?]`。

查「到底有没有收到消息」时可以临时开收信日志，每条群消息打一行「谁、@了谁、多少字」：

```
#设置 收信日志 开      # 排查完记得关，正常运行时每行日志都该有信息量
#设置 收信日志 关
```

这个开关走的是配置热更新，发完命令就生效，不用重启容器。


排到 `[reply ✗]` 和空文本这两种时**不占冷却**：这条没发出去，紧接着再叫一次是
会正常回的。1.3.4 之前不是这样——发送失败也照样记 8 秒冷却，表现是连着 @ 三次
三次都不理，而日志里三条全写着「发了」。

### 其它常见故障

| 现象 | 原因 | 怎么办 |
|---|---|---|
| WebUI 打不开 | 没开隧道，或 6099 端口被占 | `ssh -L 6099:127.0.0.1:6099 ...` |
| `bash\r: No such file or directory` | 脚本被 Windows 编辑器存成 CRLF | `sed -i 's/\r$//' /opt/qqbot/*.sh` |
| 回复被截成半句 | `max_tokens` 不够，或被 thinking 抢了 | `#设置 字数 150`，并确认 `MEMKIT_THINKING=disabled` |
| 更新后版本号没变 | ① 挂载指到了别的目录（1Panel 编排常用 `./app:/app`）② rsync 按「大小+mtime」跳过了同长度文件 | ① 1.0.8 起脚本自动以容器的 `/app` 挂载源为准 ② 1.0.9 起 `pack.py` 写真实 mtime + `rsync --checksum`。旧脚本手动 `rsync -ac` 或 `cp` 覆盖 |
| 日志 `[ver]` 和包里的版本一致，但新功能没生效 | 改了 `.py` 但没 `--force-recreate`（`restart` 不重解析 bind mount） | `update.sh` 会强制重建；手动的要 `docker compose up -d --no-deps --force-recreate qqchat` |
| `update.sh` 报 sha256 对不上 | 传输中断 | 重传，两个文件一起传 |
| 记忆库起不来，日志提 FTS5 | 用了 alpine 镜像 | 镜像必须是 `python:3.11-slim-bookworm` |
| `#状态` 里画像一直是 0 人 | ① 没跑过回填，或画像被 `#设置 画像 关` 关了 ② **回填跑过、日志说几百人，状态仍是 0**：数据挂在了 scope 名（如 `bt`）上，和运行时的真实群号对不上 | ① 先 `backfill.py`，再确认 `#画像` 显示「开」 ② 先 `#设置 归属群 <主群号>`，再 `backfill.py --regid bt:<主群号>` 改名，不用重跑 |
| `#人物` 里每个人都「认识 3 天」 | `created_at` 被写成了导入时刻（1.2.4 及更早的 `memory.add()` 只写 `time.time()`），四十万条历史挤在同一天 | `backfill.py --fix-time` 再 `--rebuild`；`#状态` 那行的「2026-11~2026-11」就是症状 |
| `#说法` 说一个词都没有 | 三种原因，命令会自己说是哪种：① 这个词表挂在别的群号上（门牌错）② 没有词够门槛 ③ 够门槛的全被当通用词/昵称过滤 | ① `#设置 归属群` + `--regid` ② 多聊几天 ③ `#设置 通用词 0.8` 放宽 |
| 配了 `#设置 向量` 但检索没变好 | 库里没有向量（新配的模型不会自动补历史） | 跑 `backfill.py --embed-only --embed-limit 2000`（不要用 `--embed`，那会顺带重算画像） |
| 回填后 `#人物` 说「数据太少」 | 只回填了很少的 `--limit`，或者成员库对不上（日志里会警告「成员库是空的」） | 去掉 `--limit` 全量跑一次 |
| `#人物` 里「说过 N 次话」明显超过记忆库条数 | 1.2.0 及更早的回填没有水位，同一批消息被算了两遍 | 1.2.1 起有水位不会再翻倍；历史脏数据只能清掉 `profiles.db` 重跑，或接受偏差（画像只是语气参考） |
| 表达一直是「还没学过」 | 没学过（学要花 token，默认不会自己跑） | 私聊发 `#表达 学 120`，或命令行 `expression.py learn` |
| 群里发 `#状态` 完全没反应 | **这是对的**：管理命令只认私聊，群里哪怕 @ 了也不响应（1.2.8 起）。之前会回一句「只能在私聊发」，那是多余的一次发言 | 私聊发。`#投喂` 是唯一在群里会回应命令 |
| `#表达 学` 回「找不到属于 X 的语料」 | `record.group` 没设，或者记忆库的 scope 折不出这个群号 | `#设置 归属群 <主群号>`，再 `#状态` 确认画像行有数据 |
| `#表达 学` 回「等满一分钟」 | 一分钟内点了第二次（防手抖连点） | 等一分钟。失败不锁，配错 key 改完可以立刻重试 |

---

## 十、命令卡片

```bash
# ── 更新 ──────────────────────────────────────────
bash /opt/qqbot/update.sh /tmp/memtk-1.0.1.tar.gz   # 更新
bash /opt/qqbot/update.sh --list                    # 历史快照
bash /opt/qqbot/update.sh --rollback                # 退回上一版

# ── 数据 ──────────────────────────────────────────
bash /opt/qqbot/backup.sh                           # 备份一次
du -sh /opt/qqbot/data /opt/qqbot/backups           # 看占用

# ── 画像 / 表达（在容器里跑，不在宿主机）────────────
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --dry-run'
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json'
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --reset'        # 清水位（下次回填从头）
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --fix-time'     # 按 meta.ts 修 created_at（「认识 3 天」）
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --rebuild'      # 删掉画像重算（配合上一条）
docker exec -it qq-chat sh -c 'cd /app && python backfill.py --config /data/bot_config.json --embed-only --embed-limit 2000'  # 只补向量
docker exec -it qq-chat sh -c 'cd /app && python expression.py learn --config /data/bot_config.json --samples 200 --dry-run'
docker exec -it qq-chat sh -c 'cd /app && python expression.py list --config /data/bot_config.json'

# ── 日常 ──────────────────────────────────────────
docker logs -f --tail 50 qq-chat                    # 跟日志
docker restart qq-chat                              # 重启机器人（不动 napcat）
docker compose -f /opt/qqbot/docker-compose.yml ps   # 看两个容器状态
cat /opt/qqbot/data/bot_config.json                 # 看当前配置
cat /opt/qqbot/app/VERSION                          # 看代码版本

# ── 登录 ──────────────────────────────────────────
ls -l /opt/qqbot/napcat/cache/qrcode.png            # 二维码
docker logs qq-napcat 2>&1 | grep -i "WebUi Token"  # WebUI token

# ── 打包（本地 Windows）───────────────────────────
python deploy/pack.py
python deploy/pack.py --version 1.0.1 --note "改白饭衰减"
```

---

## 附录 A：全手动部署（1Panel 容器管理，不用任何脚本）

适合「就想在面板里点，代码自己拖上去」的用法。和前面脚本方式是**等价**的，
区别只是文件谁放、容器谁建。两条路别混用（混用会出现两份 compose 抢容器名）。

### A.1 先建目录（终端一条命令更快，文件管理里点太碎）

```bash
mkdir -p /opt/qqbot/{app,data,napcat/qq,napcat/config,napcat/cache}
chmod 755 /opt/qqbot /opt/qqbot/app /opt/qqbot/data /opt/qqbot/napcat
```

### A.2 文件放哪（对着这张表拖）

本地项目根目录就是有 `qq_chat.py` 的那一层。

| 本地文件 | 服务器路径 | 必需 | 说明 |
|---|---|---|---|
| `qq_chat.py` | `/opt/qqbot/app/` | ✅ | 主程序 |
| `memory.py` | `/opt/qqbot/app/` | ✅ | 记忆库读写 |
| `persona.py` | `/opt/qqbot/app/` | ✅ | 白饭 / 情绪 / 上下文 |
| `bot_config.py` | `/opt/qqbot/app/` | ✅ | 配置层 |
| `bot_admin.py` | `/opt/qqbot/app/` | ✅ | 命令层 |
| `qq_live.py` | `/opt/qqbot/app/` | ✅ | 新消息回写 |
| `qq_import.py` | `/opt/qqbot/app/` | ✅ | `qq_live` 依赖它，**不能省** |
| `qq_analyze.py` | `/opt/qqbot/app/` | ✅ | `qq_import` 依赖它，**不能省** |
| `portrait.py` | `/opt/qqbot/app/` | ✅ | 人物画像/关系/群说法，1.1.0 起 `qq_chat` 直接 import，**缺了起不来** |
| `expression.py` | `/opt/qqbot/app/` | ✅ | 表达学习，1.2.0 起同上，**缺了起不来** |
| `backfill.py` | `/opt/qqbot/app/` | ⭕ | 画像回填工具，跑着不用它（但升级后建议跑一次） |
| `VERSION` | `/opt/qqbot/app/VERSION` | ✅ | 日志第一行 `[ver]`，用来确认版本 |
| `qce_import.py` | `/opt/qqbot/app/` | ⭕ | QCE 历史导入工具，跑着不用它 |
| `deploy/docker-compose.yml` | 不用上传，内容**粘贴进面板编排**（见 A.5） | ✅ | 想以后用脚本方式，才需要放到 `/opt/qqbot/docker-compose.yml` |
| `deploy/bot_config.example.json` | `/opt/qqbot/data/bot_config.json` | ✅ | **要改名**，再去改 admins/groups/llm |
| `qq_memory.db` | `/opt/qqbot/data/qq_memory.db` | ✅ | 217MB，建议压缩后传 |
| `qq_memory.db.members.db` | `/opt/qqbot/data/qq_memory.db.members.db` | ✅ | 文件名必须一字不差 |
| `qq_memory.db.bak_qce`、`*.members.db.bak_qce` | — | ❌ | 本地备份，传上去白占 180MB |
| `persona_state.json` | — | ❌ | 首次启动自动生成 |
| `deploy/pack.py`、`update.sh`、`backup.sh`、`README.md` | — | ❌ | 走脚本方式才需要 |
| `dist/`、`__pycache__/` | — | ❌ | 打包产物 |

> 记忆库上传：217MB 直接拖会很慢，文本型 db 压缩率很高。
> ```bash
> # 本地
> tar czf db.tar.gz qq_memory.db qq_memory.db.members.db
> # 传上去之后
> cd /opt/qqbot/data && tar xzf /tmp/db.tar.gz && rm /tmp/db.tar.gz
> ```
> **如果服务器上已经有一份能用的库，就别覆盖它**——旧库里有近期的新消息。

传完设一下权限（`bot_config.json` 里有 API key）：

```bash
chown -R root:root /opt/qqbot
chmod 600 /opt/qqbot/data/bot_config.json
```

### A.3 改配置（传完第一件事）

编辑 `/opt/qqbot/data/bot_config.json`，三处必改：

```json
{
  "admins": ["你自己的QQ号"],        // 不能填机器人号 2082207556
  "groups": ["966348161"],           // 会说话：回复 + 记录
  "listen_only": [],                 // 只听群：只记录，绝不发言
  "llm": {
    "base_url": "https://api.deepseek.com/v1",
    "model": "deepseek-flash",
    "api_key": "sk-xxxxxxxx"        // 先填好，省得起来之后再去私聊设置
  }
}
```

**两类群的区别**：`groups` 里的群会回复、会主动接话、能发管理命令；`listen_only`
里的群**只往记忆库里记消息，一个字都不说**——不回复、不插话、不认命令，连投喂
也不生效。适合「想攒语料但不想让它在里头发言」的工作群、大群。同一个群两处都写时
按 `groups` 算（会被自动从 `listen_only` 里剔掉）。

加群不用改文件，群里发命令就行：`#群 加 群号`（会说话）、`#群 听 加 群号`（只听）、
`#群` 看两类清单。

`llm` 三项也可以留空，起来后在私聊发 `#设置 key sk-xxx`（会写回这个文件，权限自动 600）。

### A.4 先解决 napcat 镜像（2026-11 上游删库）

**原来的 `mlikiowa/napcat-docker` 已经不存在了**，`docker pull` 会 404 / 422，
换任何加速源都一样——加速源拉的是 Docker Hub 上同一个已被删除的仓库。

时间线（可复核）：

| 时间 | 发生了什么 |
|---|---|
| 2026-11-12 | GitHub `NapNeko/NapCatQQ` 删掉全部 release 与代码，仓库只剩一行 `Ending`；文档站 `napneko.github.io` 一并 404 |
| 2026-11-16 | Docker Hub 上 `mlikiowa/napcat-docker`、`napcat-framework-docker`、`napcat-appimage`、`napcat-node` 四个仓库接口返回 404，用户还在但仓库列表清空 |

社区留档仓库 `XingYunStar/NapCatQQ` 保留了 v4.15.0 – v4.18.42 的源码、release，
以及**可以直接 `docker load` 的镜像 tar**。当前做法：

```bash
cd /opt/qqbot
# 1. 按架构选文件（x86 服务器用 amd64，ARM 用 arm64）
uname -m     # x86_64 → amd64；aarch64 → arm64

# 2. 下载 tar 和官方给的校验文件
curl -fLO https://github.com/XingYunStar/NapCatQQ/releases/download/v4.18.42/napcat-docker-v4.18.42-amd64.tar
curl -fLO https://github.com/XingYunStar/NapCatQQ/releases/download/v4.18.42/napcat-docker-v4.18.42-amd64.tar.sha256

# 3. 校验（这个仓库谁都能改文件，不校验就别 load）
sha256sum -c napcat-docker-v4.18.42-amd64.tar.sha256

# 4. 导入
docker load -i napcat-docker-v4.18.42-amd64.tar

# 5. 看导入后的实际名字，compose 里的 image 要跟它一字不差
docker images | grep -i napcat
```

第 5 步输出形如（导出时一般保留原仓库名）：

```
mlikiowa/napcat-docker   v4.18.42   xxxxx   2 分钟前   210MB
```

如果显示的是 `<none>`（没有 tag），给它补一个名字再往下走：

```bash
docker tag <IMAGE_ID> napcat-docker:v4.18.42     # 然后 compose 里就填这个名字
```

> 也可以走面板：容器 → 镜像 → 导入，选那个 tar 上传。200MB 的包走网页容易超时，
> 超时了就用上面的命令行 `docker load`。

**compose 里必须同时做两件事**：`image` 填上面这个 `REPOSITORY:TAG`（标签是
`v4.18.42`，不是 `latest`），并加 `pull_policy: never`——不然 compose 还会去
Docker Hub 拉这个已删除的仓库，然后失败，哪怕本地明明有镜像。

> 几个风险，动手前知道一下：
>
> 1. 这是**社区留档**，不归官方管，任何人都能替换文件，所以第 3 步的校验别省。
> 2. 上游已停止维护。
> 3. 替代方案现状（2026-11-25 核实）：
>    - **SnowCat（雪猫）**：Windows 专用。靠 `winmm.dll` 注入官方 Windows QQ 9.9.37 主进程，
>      工具链全是 PowerShell（`snowcat-qq-unpack.ps1`、`snowcat-run.ps1`）+ `QQ_9.9.37_x64.exe`。
>      **没有 Linux 支持、没有 Docker 镜像、没有服务器部署方案**——Ubuntu 上用不了。
>      它的优势（V8 通道不吃二进制偏移、抗 QQ 升级）只对「Windows 本机跑 QQ」有意义。
>    - **Lagrange**：Linux/Docker 可用，但提供 OneBot 11 的那一支 `Lagrange.OneBot`
>      已于 2025-10-10 归档、停止积极维护；主线转成 `Lagrange.Milky`（Milky 协议，
>      不是 OneBot 11）。想用它得改 `qq_chat.py` 的对接层（事件结构、动作名全不一样），
>      还要额外配签名服务（`SignServerUrl`）。
>    - 结论：**留档 NapCat 是当前唯一「Linux Docker + OneBot 11 + 业务代码零改动」的组合**，
>      不是退而求其次。
>
> 4. 一个反直觉的好处：NapCat-Docker 镜像在**构建时**就把 Linux QQ 装进容器（Dockerfile 里
>    下载安装），容器不会自己升级 QQ。所以「QQ 自动升级打穿兼容层」这个风险主要落在
>    **Windows 用官方 QQ** 的方案上；容器方案的 QQ 版本是冻结的，反而更稳。
>    剩下的风险变成「QQ 服务端风控 / 强制新版」，不可控，但不是日常事件。
>
> **什么时候必须换协议端**：扫码或登录反复失败，且换 v4.18.19 / v4.15.0 的镜像也不行。
> 到那时再评估 Lagrange Milky（要改对接层），或者把协议端挪到一台 Windows 机器上跑 SnowCat。
> `qq_chat.py` 只依赖 OneBot v11 的 HTTP 上报和 `send_group_msg`，对接层是唯一要改的地方。

### A.5 在 1Panel 里建容器

> **这一步不需要「构建镜像」。** 两个镜像都是拿来即用的：napcat 用上面 `docker load`
> 进来的那个，`python:3.11-slim-bookworm` 负责跑代码。本项目没有 Dockerfile、
> 没有 pip 依赖、只用标准库——代码是**挂载**进容器的（`/opt/qqbot/app:/app`），
> 所以改完 `.py` 只要重启容器，没有任何构建步骤。
> 面板里的「构建镜像」按钮留着别点，点了只会得到一个空镜像。

**推荐：用「编排」一次建两个。** 打开 容器 → 编排 → 创建编排，
名称填 `qqbot`，把下面这段整体粘进去（这是 `deploy/docker-compose.yml` 去掉注释的精简版）：

```yaml
services:
  napcat:
    image: mlikiowa/napcat-docker:v4.18.42
    pull_policy: never
    container_name: qq-napcat
    restart: unless-stopped
    environment:
      TZ: Asia/Shanghai
      NAPCAT_UID: "0"
      NAPCAT_GID: "0"
    volumes:
      - /opt/qqbot/napcat/qq:/app/.config/QQ
      - /opt/qqbot/napcat/config:/app/napcat/config
      - /opt/qqbot/napcat/cache:/app/napcat/cache
    ports:
      - "127.0.0.1:6099:6099"
    logging:
      driver: json-file
      options: { max-size: "10m", max-file: "3" }
    networks: [qqbot]

  qqchat:
    image: python:3.11-slim-bookworm
    container_name: qq-chat
    restart: unless-stopped
    depends_on: [napcat]
    working_dir: /app
    environment:
      TZ: Asia/Shanghai
      PYTHONUNBUFFERED: "1"
      QQ_TZ_OFFSET: "8"
      MEMKIT_THINKING: "disabled"
    volumes:
      - /opt/qqbot/app:/app
      - /opt/qqbot/data:/data
    command: ["python", "qq_chat.py",
              "--db", "/data/qq_memory.db",
              "--scope", "group:bt",
              "--config", "/data/bot_config.json",
              "--group", "966348161",
              "--host", "0.0.0.0",
              "--napcat-api", "http://napcat:3000"]
    healthcheck:
      test: ["CMD", "python", "-c",
             "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/',timeout=3)"]
      interval: 60s
      timeout: 5s
      retries: 3
      start_period: 20s
    stop_grace_period: 15s
    logging:
      driver: json-file
      options: { max-size: "10m", max-file: "3" }
    networks: [qqbot]

networks:
  qqbot:
    driver: bridge
```

要点：

- 镜像是 `python:3.11-slim-bookworm`，**不要改成 alpine**——那套镜像的 SQLite 常缺
  FTS5，记忆库会直接起不来（代码里有自检，会打印明确原因）。
- `--host 0.0.0.0` 必须，且**不要**给 qqchat 加端口映射：它只需要在 docker 内网
  被 napcat 访问。写了 `0.0.0.0` 又映射端口等于把它挂到公网。
- `--group` 只在「配置文件还不存在」时用来生成初始设置。文件已经有了，它就无效——
  以后改群改 `/data/bot_config.json` 或 QQ 里发命令。
- 如果面板提示 `qq-chat` / `qq-napcat` 已存在：说明之前有一份旧部署，先在容器列表里
  把旧的删掉再启动（**只删容器，不删 `/opt/qqbot/data`**，数据不受影响）。

**备选：逐个「创建容器」。** 面板点得动，但有两个坑必须先处理：

1. **先建网络**：容器 → 网络 → 创建，名称 `qqbot`，驱动 `bridge`。
   两个容器都要加入它。**不能用默认的 bridge 网络**——默认 bridge 不提供容器名解析，
   `http://qqchat:8080` 会解析失败，而 `http://napcat:3000` 也连不上。
2. **qqchat 的启动命令**要整行填（面板里「命令」一栏，空格分隔）：
   ```
   python qq_chat.py --db /data/qq_memory.db --scope group:bt --config /data/bot_config.json --group 966348161 --host 0.0.0.0 --napcat-api http://napcat:3000
   ```

逐个建时各字段对应：

| | napcat | qqchat |
|---|---|---|
| 镜像 | `mlikiowa/napcat-docker:v4.18.42`（`docker load` 进来的那个，**不是** `latest`） | `python:3.11-slim-bookworm` |
| 容器名 | `qq-napcat` | `qq-chat` |
| 网络 | `qqbot` | `qqbot` |
| 工作目录 | — | `/app` |
| 挂载 | `/opt/qqbot/napcat/qq` → `/app/.config/QQ`<br>`/opt/qqbot/napcat/config` → `/app/napcat/config`<br>`/opt/qqbot/napcat/cache` → `/app/napcat/cache` | `/opt/qqbot/app` → `/app`<br>`/opt/qqbot/data` → `/data` |
| 端口 | `127.0.0.1:6099` → `6099` | **不映射** |
| 环境变量 | `TZ=Asia/Shanghai`<br>`NAPCAT_UID=0`<br>`NAPCAT_GID=0` | `TZ=Asia/Shanghai`<br>`PYTHONUNBUFFERED=1`<br>`QQ_TZ_OFFSET=8`<br>`MEMKIT_THINKING=disabled` |
| 重启策略 | unless-stopped | unless-stopped |

起来之后接着做 3.4 扫码、3.5 配 OneBot、3.7 验收。

### A.6 手动方式怎么更新

只需覆盖文件，不用动容器配置：

```bash
# 本地改完 → 1Panel 文件管理把改过的 .py 覆盖到 /opt/qqbot/app/
# 版本号也一起改：/opt/qqbot/app/VERSION
```

然后在面板容器列表里对 `qq-chat` 点**重启**即可。手动覆盖不涉及目录替换，
`restart` 就够了（不需要「重建」）。

几条纪律：

- **改过哪些 `.py` 就传哪些**，别整个目录删了重传——`rsync`/重建容器那套兜底逻辑
  手动做不来，删错一个文件就是起不来。
- 只改 `data/` 里的东西（配置、白饭状态）**不用重启**，2 秒内自动热加载。
- 想确认新代码真的生效：看 `qq-chat` 日志第一行 `[ver] memtk x.y.z` 和
  `/opt/qqbot/app/VERSION` 是否一致。
- 手动方式没有自动回滚。改动前留个后手：
  ```bash
  cp -a /opt/qqbot/app /opt/qqbot/app.$(date +%m%d-%H%M)
  ```

**想改成脚本方式（推荐）：** 不用重装，只需把 `update.sh` / `backup.sh` 放进
`/opt/qqbot/`，之后就按第五节走，换来 sha256 校验、代码快照、语法检查、失败自动
回滚。装法见 5.1 开头那几行（从包里取）。1.0.4 起的脚本会自动适配 1Panel 的
编排路径和项目名，不需要手改。
