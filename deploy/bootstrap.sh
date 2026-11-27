#!/usr/bin/env bash
# memtk 首次部署 —— 建目录、放代码、写编排、拉镜像、起容器
#
#   bash bootstrap.sh memtk-1.0.0.tar.gz --admin 778592609 --group 751244359
#
# 可选参数：
#   --admin  <QQ号>       管理号，逗号分隔可填多个；不给就留占位值，之后在 QQ 里改
#   --group  <群号>       生效的群，逗号分隔可填多个
#   --root   <目录>       安装目录，默认 /opt/qqbot
#   --force               目录里已有代码也继续（默认会拒绝，提示改用 update.sh）
#   --no-start            只放文件，不启动容器
#
# 已经部署过的机器不要跑这个，用 update.sh 更新。两者的区别：
#   bootstrap 会重建目录结构和 compose；update 只换 app/ 里的 .py。
set -euo pipefail

PKG=""
ADMIN=""
GROUP=""
ROOT="${QQBOT_ROOT:-/opt/qqbot}"
FORCE=0
START=1

while [ $# -gt 0 ]; do
    case "$1" in
        --admin) ADMIN="$2"; shift 2 ;;
        --group) GROUP="$2"; shift 2 ;;
        --root)  ROOT="$2";  shift 2 ;;
        --force) FORCE=1; shift ;;
        --no-start) START=0; shift ;;
        -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        -*) printf '[fail] 不认识的参数：%s\n' "$1" >&2; exit 1 ;;
        *)  PKG="$1"; shift ;;
    esac
done

APP="$ROOT/app"
DATA="$ROOT/data"
REL="$ROOT/releases"
COMPOSE="$ROOT/docker-compose.yml"

say()  { printf '\033[36m[boot]\033[0m %s\n' "$*"; }
ok()   { printf '\033[32m[ok]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[warn]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[fail]\033[0m %s\n' "$*" >&2; exit 1; }

# 发行版哪种包管理器事先不知道，按存在的命令挨个试（写死 apt-get 在 RHEL 系上
# 只会得到「apt-get: command not found」）
pkg_install() {
    local pkgs="$*"
    if command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get update -qq
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq $pkgs
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y $pkgs
    elif command -v yum >/dev/null 2>&1; then
        yum install -y $pkgs
    elif command -v microdnf >/dev/null 2>&1; then
        microdnf install -y $pkgs
    elif command -v apk >/dev/null 2>&1; then
        apk add --no-cache $pkgs
    else
        return 1
    fi
}

[ "$(id -u)" = "0" ] || die "要用 root 跑：sudo bash $0 $*"
[ -n "$PKG" ] || die "用法：bash $0 memtk-<版本>.tar.gz [--admin QQ号] [--group 群号]"
[ -f "$PKG" ] || die "找不到更新包：$PKG"

# ── 0. 环境检查（1Panel 上通常已经装好，这里只是别让它神秘失败）──────
say "检查 docker"
docker version >/dev/null 2>&1 || die "docker 不可用。先执行 systemctl status docker，或在 1Panel 应用商店里装 Docker"
if docker compose version >/dev/null 2>&1; then
    DC="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
    DC="docker-compose"
else
    die "缺 compose 插件（docker compose 和 docker-compose 都没有）。
  RHEL 系（Alibaba Cloud Linux / Rocky / CentOS）：dnf install -y docker-compose-plugin
  Ubuntu / Debian：apt install -y docker-compose-v2"
fi
ok "docker $(docker version --format '{{.Server.Version}}') / $DC"

command -v rsync >/dev/null 2>&1 || {
    say "装 rsync"
    pkg_install rsync || die "装不上 rsync，请手动装好后重跑（dnf/yum/apt install -y rsync）"
}

# ── 1. 目录结构 ───────────────────────────────────────────
say "建目录 $ROOT"
mkdir -p "$APP" "$DATA" "$REL" "$ROOT/backups" \
         "$ROOT/napcat/qq" "$ROOT/napcat/config" "$ROOT/napcat/cache"

if [ -n "$(ls -A "$APP" 2>/dev/null | grep -v '^\.updated$' || true)" ] && [ "$FORCE" != "1" ]; then
    die "$APP 里已经有文件了。这是「已经部署过」的样子：
  更新代码请用   bash $ROOT/update.sh $PKG
  真要重铺一遍再加 --force（数据库和配置都在 $DATA，不会被覆盖）"
fi

# ── 2. 解包 → 代码进 app，脚本和编排进 $ROOT ─────────────────
say "解包 $(basename "$PKG")"
STAGE="$REL/stage-boot-$(date +%Y%m%d-%H%M%S)"
rm -rf "$STAGE"; mkdir -p "$STAGE"
tar xzf "$PKG" -C "$STAGE"
[ -f "$STAGE/VERSION" ] || die "包里没有 VERSION，这不像 memtk 的更新包"
VER=$(head -n1 "$STAGE/VERSION")

rsync -a --delete --exclude='deploy/' --exclude='__pycache__/' "$STAGE"/ "$APP"/
ok "代码版本 $VER → $APP"

# update.sh / backup.sh 放安装目录，以后直接 bash /opt/qqbot/update.sh
for s in update.sh backup.sh; do
    if [ -f "$STAGE/deploy/$s" ]; then
        install -m 755 "$STAGE/deploy/$s" "$ROOT/$s"
    fi
done
ok "运维脚本 → $ROOT/{update.sh,backup.sh}"

# 编排文件：已存在就不动（里面可能有你手改过的路径/群号）
if [ -f "$COMPOSE" ]; then
    install -m 644 "$STAGE/deploy/docker-compose.yml" "$ROOT/docker-compose.yml.new"
    warn "$COMPOSE 已存在，保留原样；新版另存为 docker-compose.yml.new，可 diff 对比"
elif [ -f "$STAGE/deploy/docker-compose.yml" ]; then
    install -m 644 "$STAGE/deploy/docker-compose.yml" "$COMPOSE"
    ok "编排 → $COMPOSE"
else
    die "包里没有 deploy/docker-compose.yml，没法起容器"
fi

# ── 3. 配置文件 ───────────────────────────────────────────
if [ -f "$DATA/bot_config.json" ]; then
    ok "配置文件已存在，保留不动：$DATA/bot_config.json"
else
    install -m 600 "$STAGE/deploy/bot_config.example.json" "$DATA/bot_config.json"
    ok "配置模板 → $DATA/bot_config.json"
fi

# 把 --admin / --group 填进去（逗号分隔）。宿主机有 python3 就用它，没有就借容器。
cat > /tmp/_memtk_patch_cfg.py <<'PY'
import json, os, sys
p = sys.argv[1]
admins = [x.strip() for x in os.environ.get("ADMIN", "").split(",") if x.strip()]
groups = [x.strip() for x in os.environ.get("GROUP", "").split(",") if x.strip()]
with open(p, encoding="utf-8") as f:
    d = json.load(f)
if admins:
    d["admins"] = admins
    d.pop("admin_qq", None)          # 老键：留着会被当成有效配置
if groups:
    d["groups"] = groups
with open(p, "w", encoding="utf-8") as f:
    json.dump(d, f, ensure_ascii=False, indent=2)
    f.write("\n")
print("admins = " + ", ".join(d.get("admins") or []))
print("groups = " + ", ".join(d.get("groups") or []))
PY
export ADMIN GROUP
if command -v python3 >/dev/null 2>&1; then
    python3 /tmp/_memtk_patch_cfg.py "$DATA/bot_config.json"
else
    docker run --rm -v "$DATA":/d:rw -v /tmp/_memtk_patch_cfg.py:/p.py:ro \
        -e ADMIN -e GROUP python:3.11-slim-bookworm python /p.py /d/bot_config.json
fi
chmod 600 "$DATA/bot_config.json"
rm -f /tmp/_memtk_patch_cfg.py

if ! grep -q '"10000001"' "$DATA/bot_config.json"; then
    ok "管理号已写入"
else
    warn "管理号还是占位值 10000001。执行前请改 $DATA/bot_config.json 的 admins，"
    warn "否则机器人收到任何设置命令都会静默忽略。"
fi

rm -rf "$STAGE"

# ── 4. 起容器 ─────────────────────────────────────────────
if [ "$START" = "0" ]; then
    warn "--no-start：文件都放好了，起容器请执行 $DC -f $COMPOSE up -d"
    exit 0
fi

say "拉镜像（napcat + python:3.11-slim-bookworm，约 300MB，首次会慢）"
$DC -f "$COMPOSE" pull --quiet || warn "拉取有失败项，继续尝试启动"

say "启动容器"
$DC -f "$COMPOSE" up -d

say "等 qqchat 起来"
for i in $(seq 1 45); do
    if docker exec qq-chat python -c \
        "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/',timeout=3)" \
        >/dev/null 2>&1; then
        ok "qqchat 已就绪"
        break
    fi
    [ "$i" = "45" ] && warn "45 秒还没就绪，看日志：docker logs --tail 50 qq-chat"
    sleep 1
done

echo
docker logs --tail 16 qq-chat 2>&1 | sed 's/^/    /'
echo
cat <<EOF
────────────────────────────────────────────────────────
下一步（缺一不可）：

1. 扫码登录
   1Panel 文件 → $ROOT/napcat/cache/qrcode.png → 下载 → 手机 QQ 扫
   有效期约 2 分钟，过期看日志等它刷新

2. 配 OneBot 通路（这步最容易错）
   SSH 隧道：ssh -L 6099:127.0.0.1:6099 用户@服务器
   浏览器开 http://127.0.0.1:6099/webui，token 在 docker logs qq-napcat 里
   · HTTP 服务器：Host 0.0.0.0，Port 3000，Token 留空
   · HTTP 客户端：URL http://qqchat:8080/ ，消息格式 Array

3. 填 API key（二选一）
   · 私聊机器人：#设置 key sk-xxx
   · 或改 $DATA/bot_config.json 的 llm.api_key

4. 验收：群里 @机器人 问一句话，能回就通了

日常命令：
   更新代码   bash $ROOT/update.sh memtk-<版本>.tar.gz
   回滚       bash $ROOT/update.sh --rollback
   看历史     bash $ROOT/update.sh --list
   备份数据   bash $ROOT/backup.sh
────────────────────────────────────────────────────────
EOF
