#!/usr/bin/env bash
# memtk 更新 / 回滚 —— 在服务器上跑，只管代码，不碰数据库和配置
#
#   bash /opt/qqbot/update.sh                             更新到 /tmp/memtk 里最新的包（每次都一样）
#   bash /opt/qqbot/update.sh /tmp/memtk/memtk-1.0.1.tar.gz   更新到这个版本
#   bash /opt/qqbot/update.sh --list                    看有哪些历史版本
#   bash /opt/qqbot/update.sh --rollback                退回上一个版本
#   bash /opt/qqbot/update.sh --rollback 20261125-1430  退回指定版本
#
# 不带包参数时，从 $PKG_DIR（默认 /tmp/memtk）里挑版本号最高的 memtk-*.tar.gz：
#   sort -V 按版本号排，不会把 1.9 当成比 1.18 新；只认 tar.gz，.sha256 靠同名匹配。
#   选中的包会先打印出来，想更新到指定旧版本就显式带包名。
#
# 它做的事，按顺序：
#   1. 把当前代码整份快照到 releases/code-<时间>.tar.gz（回滚就靠它）
#   2. 解开新包到 releases/stage-<时间>，先做语法检查（不通过就直接退出，一个字节都没动）
#   3. rsync 同步进 app/（--delete 保证旧文件不会残留，deploy/ 和数据库除外）
#   4. 强制重建 qqchat 容器，轮询健康检查
#   5. 起不来就自动退回第 1 步的快照并重建，然后把日志尾巴打给你
#
# 为什么不用「git pull」或者「删掉目录重新解压」：
# 前者要把项目推到公开仓库，这个仓库里有配置和记忆库；后者会破坏 bind mount
# （容器挂的是目录 inode，删了重建容器看到的还是旧目录），必须连带重建容器，
# 出问题时的失败面比 rsync 大得多。
set -euo pipefail

ROOT="${QQBOT_ROOT:-/opt/qqbot}"
APP="$ROOT/app"
DATA="$ROOT/data"
REL="$ROOT/releases"
SVC="qqchat"
CT="qq-chat"
PORT="${QQBOT_PORT:-8080}"
KEEP_RELEASES=5
PKG_DIR="${QQBOT_PKG_DIR:-/tmp/memtk}"

ct_label() {
    docker inspect -f "{{index .Config.Labels \"$1\"}}" "$CT" 2>/dev/null || true
}

# 容器里某个挂载点的宿主机路径。$1 是容器内路径，例如 /app、/data。
ct_mount() {
    docker inspect -f \
        "{{range .Mounts}}{{if eq .Destination \"$1\"}}{{.Source}}{{end}}{{end}}" \
        "$CT" 2>/dev/null || true
}

# 编排文件在哪儿：优先 $ROOT/docker-compose.yml，没有就问运行中的容器实际
# 用的是哪份。1Panel「容器 → 编排」建的容器，compose 在
# /opt/1panel/docker/compose/<项目>/ 下，写死 $ROOT 会让脚本一上来就报
# 「没找到 /opt/qqbot/docker-compose.yml」——而机器上明明跑得好好的。
COMPOSE="${QQBOT_COMPOSE:-$ROOT/docker-compose.yml}"
# 显式指定了就完全尊重，不再去探测：否则「我明明指了路径」却被静默换成
# 另一份，报错信息会指向一个他没写过的文件，最难查的就是这种。
if [ -z "${QQBOT_COMPOSE:-}" ] && [ ! -f "$COMPOSE" ]; then
    _c=$(ct_label 'com.docker.compose.project.config_files')
    # 写成 if 而不是 a && b && c：后者在 _c 为空时返回 1，会被 set -e 判成失败
    if [ -n "$_c" ] && [ -f "$_c" ]; then
        COMPOSE="$_c"
    fi
fi
# 项目名必须锁死：换了 compose 文件后 compose 会用目录名重新推项目名，项目名
# 一变网络名就跟着变（<项目>_qqbot），napcat 立刻解析不到 qqchat，表现为
# 「容器都活着但消息进不来」。
PROJ="${QQBOT_PROJECT:-$(ct_label 'com.docker.compose.project')}"

# docker compose 和 docker-compose 都认，1Panel 装的一般是前者
if docker compose version >/dev/null 2>&1; then
    DC="docker compose"
else
    DC="docker-compose"
fi

say()  { printf '\033[36m[update]\033[0m %s\n' "$*"; }
ok()   { printf '\033[32m[ok]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[warn]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[fail]\033[0m %s\n' "$*" >&2; exit 1; }

need_root() {
    [ "$(id -u)" = "0" ] || die "要用 root 跑：sudo bash $0 $*"
}

# 代码目录以「容器实际挂载的 /app」为准，而不是脚本假设的 $ROOT/app。
#
# 1Panel「编排」页生成的 compose 常用相对路径（./app:/app），它解析成
# /opt/1panel/docker/compose/<项目>/app，而脚本默认写 /opt/qqbot/app。两者不同时
# rsync 会「成功」写进一个容器根本不读的目录：语法检查通过、容器重建成功、
# 日志正常，只有版本号不动，收尾还打一句「更新完成 1.0.5 → 1.0.5」——
# 这种错要查很久。所以这里先问 docker 要真相，容器没在跑才退回默认值。
_mount_app=$(ct_mount /app)
if [ -n "${QQBOT_APP:-}" ]; then
    # 显式给了 QQBOT_APP 就完全按它来，出了问题一眼能看到自己写的那行
    APP="$QQBOT_APP"
elif [ -n "$_mount_app" ] && [ -d "$_mount_app" ]; then
    # 配了 QQBOT_ROOT 也照样以挂载为准：把代码写进一个没人读的目录，
    # 比「没按我给的路径放」严重得多。不一致时说清楚，别静默替换。
    if [ "$_mount_app" != "$ROOT/app" ]; then
        warn "代码目录按容器实际挂载取：$_mount_app"
        warn "（$ROOT/app 不是容器读的那份，写进去等于没更新）"
        warn "想强制指定：QQBOT_APP=<路径> bash $0 $*"
    fi
    APP="$_mount_app"
fi

# 数据目录同理：手改 bot_config.json、backup.sh 备份，都要落到容器真正读的那份。
# 这里只提示，不影响更新流程（更新只管代码）。
_mount_data=$(ct_mount /data)
if [ -n "$_mount_data" ] && [ "$_mount_data" != "$ROOT/data" ]; then
    warn "数据目录实际挂载：$_mount_data（改配置、备份都该去这里，不是 $ROOT/data）"
fi

# 装包：发行版是哪一系事先不知道（手册按 Ubuntu 写的，实际跑的很可能是
# Alibaba Cloud Linux / CentOS 这类 RHEL 系），所以按存在的命令挨个试，
# 绝不写死 apt-get。apt-get 在 RHEL 系上根本不存在，报错是
# 「apt-get: command not found」，看着像脚本坏了。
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

ensure_rsync() {
    command -v rsync >/dev/null 2>&1 && return
    say "装 rsync（同步工具，缺它没法安全替换文件）"
    pkg_install rsync || die "装不上 rsync：apt-get / dnf / yum / apk 都没有。
  手动装一下再重跑本脚本即可：
    dnf install -y rsync     # Alibaba Cloud Linux / Rocky / CentOS 8+
    yum install -y rsync     # CentOS 7
    apt install -y rsync     # Debian / Ubuntu
  实在不想装，手动更新三步（等价于本脚本，但没有快照和自动回滚）：
    cp -a $APP $APP.\$(date +%m%d-%H%M)
    cp -a /tmp/u104/*.py $APP/
    docker restart $CT"
    command -v rsync >/dev/null 2>&1 || die "包装上了但 rsync 仍不可用，检查 PATH"
}

app_version() {
    # 读的是 app 目录里的 VERSION，也就是「容器下次启动会加载的版本」
    if [ -f "$APP/VERSION" ]; then head -n1 "$APP/VERSION"; else echo "unknown"; fi
}

running_version() {
    # 读的是容器日志里最近一条启动横幅，代表「进程真正在跑的版本」
    docker logs --tail 400 "$CT" 2>/dev/null \
        | grep -o '\[ver\] memtk .*' | tail -n1 | sed 's/\[ver\] memtk //' || true
}

healthy() {
    docker exec "$CT" python -c \
        "import urllib.request;urllib.request.urlopen('http://127.0.0.1:$PORT/',timeout=3)" \
        >/dev/null 2>&1
}

wait_healthy() {
    # 40 秒够启动 + 打开 40 万条记忆库；不够说明是真有问题，不是慢
    local i
    for i in $(seq 1 40); do
        healthy && return 0
        sleep 1
    done
    return 1
}

preflight() {
    # 在临时容器里做 ast 语法检查。只读挂载，不产生 __pycache__。
    # 这一步的意义：语法错误在换文件之前就拦住，比「换完发现起不来再回滚」省事。
    #
    # 用运行中容器自己的镜像，而不是 python:3.11-slim-bookworm：这台机器拉公共
    # 镜像经常超时（napcat 当初就是拉不到才改用 tar 的），一个「提前拦住手滑」
    # 的小检查不值得为它赌一次网络。
    say "语法检查"
    local img
    img=$(docker inspect -f '{{.Config.Image}}' "$CT" 2>/dev/null || true)
    if [ -z "$img" ]; then
        warn "取不到 $CT 的镜像名，跳过语法检查（起不来会自动回滚）"
        return 0
    fi
    docker run --rm -i -v "$1":/s:ro "$img" python - <<'PY'
import ast, pathlib, sys
bad = []
for p in sorted(pathlib.Path("/s").glob("*.py")):
    try:
        ast.parse(p.read_text(encoding="utf-8"), filename=p.name)
    except SyntaxError as e:
        bad.append(f"  {p.name}:{e.lineno}  {e.msg}")
if bad:
    print("\n".join(bad))
    sys.exit(1)
print(f"  {len(list(pathlib.Path('/s').glob('*.py')))} 个 .py 文件全部通过")
PY
}

snapshot() {
    local ts="$1"
    mkdir -p "$REL"
    tar czf "$REL/code-$ts.tar.gz" -C "$APP" --exclude='__pycache__' . 2>/dev/null
    ok "当前代码快照 → releases/code-$ts.tar.gz（版本 $(app_version)）"
}

sync_stage_in() {
    local stage="$1"
    mkdir -p "$APP"
    # deploy/ 不进 app：compose 和脚本放在 ROOT 下，app 里只留能跑的代码。
    # 数据库和配置都在 /data，这里仍然排除一遍，防止有人手滑把库拷进 app。
    #
    # --checksum 不能省。rsync 默认的快速检查只看「大小 + mtime」：包里所有文件
    # 的 mtime 由 pack.py 统一写（现在是构建时刻，早期版本是 0），一旦两个版本
    # 的文件字节数相同，就会被判成「没改」而跳过传输。VERSION 从 1.0.5 改到
    # 1.0.8 都是 5 字节，正是这种情况——代码同步成功、版本号原封不动，
    # 收尾还会打「更新完成 1.0.5 → 1.0.5」。加上它以后按内容比，不再看时间。
    rsync -a --checksum --delete \
        --exclude='deploy/' --exclude='__pycache__/' \
        --exclude='.env' --exclude='bot_config.json' \
        --exclude='persona_state.json' --exclude='*.db' --exclude='*.db-*' \
        --exclude='*.log' \
        "$stage"/ "$APP"/

    # 旧字节码必须自己清：上面排除了 __pycache__，--delete 也就不会碰它。
    # 而 pyc 的失效判断是「源文件 mtime + 大小」，两者都没变时会继续用旧字节码，
    # 于是「文件是新的、跑的是旧的」，比版本号不对更难查。
    rm -rf "$APP/__pycache__"
}

recreate() {
    # 先确认这个容器归我们这份 compose 管。1Panel「编排」页面创建的容器属于
    # 它自己的 compose 项目，两份文件同时存在时 up 会撞 container_name，
    # 原始报错是「Conflict. The container name /qq-chat is already in use」，
    # 看不出根因是「两份编排打架」。这里提前说清楚。
    local proj
    proj=$(docker inspect -f \
        '{{index .Config.Labels "com.docker.compose.project.config_files"}}' \
        "$CT" 2>/dev/null || true)
    if [ -n "$proj" ] && [ "$proj" != "$COMPOSE" ] \
       && [ "${QQBOT_SKIP_PROJECT_CHECK:-0}" != "1" ]; then
        die "qq-chat 容器是另一份编排文件创建的：
    $proj
  本脚本操作的是：
    $COMPOSE
  两份编排同时存在会互相抢容器名（container_name: qq-chat）。
  想保留面板那份：改脚本顶部的 COMPOSE 指向它，或删掉 /opt/qqbot/docker-compose.yml。
  想保留这份：先在 1Panel 里停掉那个编排（docker compose -p <项目名> down），再重跑。"
    fi
    # --force-recreate 是必须的：代码目录是 bind mount，普通 restart 不会重新
    # 解析挂载源；只有重建容器才保证「看到的是新目录里的新文件」。
    # --no-deps 避免顺手把 napcat 也重启了（那会掉线重连）。
    # -p 显式指定项目名（从容器标签读出来的原值），否则 compose 会按目录名重推，
    # 网络名一变两个容器就互相找不到了。
    if [ -n "$PROJ" ]; then
        $DC -p "$PROJ" -f "$COMPOSE" up -d --no-deps --force-recreate "$SVC"
    else
        $DC -f "$COMPOSE" up -d --no-deps --force-recreate "$SVC"
    fi
}

rollback_to() {
    local snap="$1"
    [ -f "$snap" ] || die "找不到快照 $snap"
    warn "回滚到 $(basename "$snap")"
    local stage="$REL/rollback-stage"
    rm -rf "$stage"; mkdir -p "$stage"
    tar xzf "$snap" -C "$stage"
    sync_stage_in "$stage"
    rm -rf "$stage"
    recreate >/dev/null
    if wait_healthy; then
        ok "已回滚并恢复正常，当前版本 $(running_version)"
    else
        die "回滚后仍然起不来，手动看日志：docker logs --tail 100 $CT"
    fi
}

prune() {
    # 只保留最近 KEEP_RELEASES 份代码快照，免得 releases 越攒越大
    ls -1t "$REL"/code-*.tar.gz 2>/dev/null | tail -n +$((KEEP_RELEASES + 1)) \
        | while read -r f; do rm -f "$f"; done || true
}

list_releases() {
    [ -d "$REL" ] || { warn "还没有任何快照"; return; }
    printf '%-22s %-10s %s\n' "时间戳" "版本" "大小"
    ls -1t "$REL"/code-*.tar.gz 2>/dev/null | while read -r f; do
        local ts ver size
        ts=$(basename "$f" .tar.gz | sed 's/^code-//')
        ver=$(tar -xzOf "$f" ./VERSION 2>/dev/null | head -n1 || true)
        size=$(du -h "$f" | cut -f1)
        printf '%-22s %-10s %s\n' "$ts" "${ver:-?}" "$size"
    done
}

do_update() {
    local pkg="$1"
    [ -f "$pkg" ] || die "找不到更新包：$pkg"

    # 包旁边有 .sha256 就校验，防止传输中断造成的半个包
    if [ -f "$pkg.sha256" ]; then
        say "校验 sha256"
        # 只比哈希值，不用 sha256sum -c：后者按文件里记的文件名去打开文件，
        # Windows 打出来的 CRLF 会让它带着 \r 找文件，报
        # 「'memtk-x.tar.gz'$'\r': No such file or directory」——看着像包坏了，
        # 其实只是行尾；包改过名也会误报。
        local line want got
        line=$(head -n1 "$pkg.sha256" | tr -d '\r')
        want=${line%% *}
        got=$(sha256sum "$pkg" | awk '{print $1}')
        if [ "$want" != "$got" ]; then
            die "sha256 对不上，包可能没传完
    记录值 $want
    实际值 $got
  重传一遍；确认包本身没问题也可以删掉 $pkg.sha256 跳过校验"
        fi
        ok "sha256 $got"
    else
        warn "没有 .sha256 文件，跳过校验"
    fi

    local ts old_ver new_ver stage
    ts=$(date +%Y%m%d-%H%M%S)
    old_ver=$(app_version)
    stage="$REL/stage-$ts"

    snapshot "$ts"

    rm -rf "$stage"; mkdir -p "$stage"
    tar xzf "$pkg" -C "$stage"
    [ -f "$stage/VERSION" ] || die "包里没有 VERSION，这不是 memtk 的更新包"
    new_ver=$(head -n1 "$stage/VERSION")

    if ! preflight "$stage"; then
        rm -rf "$stage"
        die "语法检查没过，服务器上什么都没改（版本仍是 $old_ver）"
    fi

    say "同步代码 $old_ver → $new_ver"
    sync_stage_in "$stage"

    # 表情包全量屏蔽名单随包下发，写进数据卷的 memes/blocked.txt。机器人启动时
    # 一次性读它进内存，所以必须在重建容器之前落好盘。名单放在数据卷而不是代码
    # 目录：rsync --delete 会把代码目录里多出来的文件当垃圾清掉。
    # 数据目录以容器实际挂载为准（见顶部 _mount_data），跟配置/数据库同一份。
    if [ -f "$stage/meme_blocklist.txt" ]; then
        _meme_data="${_mount_data:-$DATA}"
        mkdir -p "$_meme_data/memes"
        cp "$stage/meme_blocklist.txt" "$_meme_data/memes/blocked.txt.part"
        mv -f "$_meme_data/memes/blocked.txt.part" "$_meme_data/memes/blocked.txt"
        ok "屏蔽名单已写入 $_meme_data/memes/blocked.txt（$(wc -l < "$_meme_data/memes/blocked.txt" | tr -d ' ') 项）"
    fi

    rm -rf "$stage"
    touch "$APP/.updated"   # 给「到底什么时候换的」留个时间戳，不参与运行

    # rsync 不报错不代表文件变了（只读挂载、目录被符号链接到只读层都可能）。
    # 在重建容器之前先把这条确认掉：容器日志里的版本号是最后一道证据，
    # 但那要等 40 秒才看得到，早一点发现能省一次不必要的重建。
    _got_ver=$(app_version)
    if [ "$_got_ver" != "$new_ver" ]; then
        die "同步后 $APP/VERSION 仍是 $_got_ver（应该是 $new_ver）。
  rsync 没报错，但文件没变成新的。检查：
    1) $APP 是不是只读挂载：mount | grep \"$APP\"
    2) 容器实际读的是不是这个目录：docker inspect -f '{{range .Mounts}}{{.Source}} => {{.Destination}}{{\"\\n\"}}{{end}}' $CT
  服务器上的代码没被动过，服务仍在 $old_ver 上跑。"
    fi

    say "重建容器"
    recreate >/dev/null || die "docker compose 报错了，先跑一遍手看输出：$DC -f $COMPOSE up -d"

    if wait_healthy; then
        local now_ver
        now_ver=$(running_version)
        ok "更新完成：$old_ver → ${now_ver:-$new_ver}"
        [ -n "$now_ver" ] && [ "$now_ver" != "$new_ver" ] \
            && warn "日志里的版本($now_ver)和包里($new_ver)不一致，检查挂载是否指到了别处"
        echo
        docker logs --tail 14 "$CT" 2>&1 | sed 's/^/    /'
        prune
        echo
        say "回滚命令：bash $0 --rollback"
        return 0
    fi

    warn "启动自检失败，自动回滚"
    docker logs --tail 40 "$CT" 2>&1 | sed 's/^/    /'
    rollback_to "$REL/code-$ts.tar.gz"
    die "本次更新已撤销，服务在 $old_ver 上继续跑。修好代码重新打包再来。"
}

latest_pkg() {
    # 挑版本号最高的包，不按文件时间：目录里旧包可能后传（补传、scp 覆盖），
    # mtime 会骗人，版本号才是「哪个更新」。sort -V 能把 1.9 排在 1.18 前面。
    # 没找到就明确报错，并告诉用户怎么显式指定，别静默拿个空路径去更新。
    local found
    found=$(find "$PKG_DIR" -maxdepth 1 -type f -name 'memtk-*.tar.gz' 2>/dev/null \
            | sort -V | tail -n1)
    [ -n "$found" ] || die "没找到更新包：$PKG_DIR/memtk-*.tar.gz
  打包会自动传包和 .sha256 到 $PKG_DIR；也可以显式指定：
    bash $0 $PKG_DIR/memtk-x.y.z.tar.gz"
    printf '%s\n' "$found"
}

main() {
    need_root "$@"
    [ -f "$COMPOSE" ] || die "找不到编排文件：$ROOT/docker-compose.yml 不存在，
  也没能从 $CT 容器的标签读到它用的路径（容器没在跑就探测不到）。
  用已有的那份显式指定，例如：
    QQBOT_COMPOSE=/opt/1panel/docker/compose/qqbot/docker-compose.yml bash $0 $*"
    [ -d "$APP" ] || die "没找到代码目录 $APP"
    ensure_rsync

    case "${1:-}" in
        -h|--help)
            sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'
            ;;
        "")
            local pkg
            pkg=$(latest_pkg)
            say "没带包名，自动选：$pkg"
            [ -f "$pkg.sha256" ] && say "校验文件也在：$pkg.sha256"
            do_update "$pkg"
            ;;
        --list)
            list_releases
            ;;
        --rollback)
            local target="${2:-}"
            if [ -z "$target" ]; then
                target=$(ls -1t "$REL"/code-*.tar.gz 2>/dev/null | head -n1 || true)
                [ -n "$target" ] || die "没有可回滚的快照"
            elif [ -f "$REL/code-$target.tar.gz" ]; then
                target="$REL/code-$target.tar.gz"
            else
                [ -f "$target" ] || die "找不到快照：$target"
            fi
            rollback_to "$target"
            ;;
        -*)
            die "不认识的参数：$1"
            ;;
        *)
            do_update "$1"
            ;;
    esac
}

main "$@"
