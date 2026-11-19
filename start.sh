#!/usr/bin/env bash
# Sakura AI 快速启动脚本
#
# 支持断线续跑：构建/安装步骤在后台 nohup 运行，SSH 断线不中断。
# 重新运行脚本时会自动跳过已完成的阶段。
#
# 用法:
#   ./start.sh                # 交互式菜单（支持更新镜像、切换 stable/development 频道）
#   ./start.sh --rebuild      # 强制重建镜像
#   ./start.sh --prod         # 生产模式：拉取 GHCR 镜像一键部署（跳过本地构建）
#   ./start.sh --prod --channel=development  # 生产模式部署 development 镜像
#   ./start.sh --status       # 查看当前构建/运行状态
#   ./start.sh --attach       # 附加到正在进行的构建日志
#   ./start.sh --stop         # 停止正在进行的构建
#   ./start.sh --ps           # 查看服务容器状态
#   ./start.sh --down         # 停止服务
#   ./start.sh uninstall      # 卸载服务（默认保留 Docker 数据卷）
#   ./start.sh uninstall --purge  # 完全卸载当前部署，保留旧部署数据
#
# 一键部署（无需预下载任何文件，脚本自动安置到 /opt/sakura-ai）:
#   curl -fsSL https://raw.githubusercontent.com/Sakura520222/Sakura-AI/main/start.sh \
#     | sudo bash -s -- --prod
#
# Agent sandboxd 由本脚本独立管理（不属于 Compose services）：
#   - sandboxd 容器独占 Docker API socket；Web/runner 永不挂载该 socket。
#   - /run/sakura-ai-sandbox 使用独立 GID 9473、0660 UDS，并以只读方式挂给 Web。
#   - Agent 网络策略只通过 Backend 传递 none/egress 能力；sandboxd 将 egress
#     映射到这里配置的管理员固定网络，默认 bridge。网络名永不来自 WebUI/请求。
#   - 生产 image 模式必须解析 SAKURA_AGENT_RUNNER_IMAGE_DIGEST；缺失即 fail-closed。
#   ./start.sh updater [action]  # 管理 host updater daemon（含 reinstall/uninstall）
#   ./start.sh sandboxd [action] # 管理独立 Agent sandboxd daemon
#   ./start.sh --help         # 显示帮助

set -euo pipefail

# 管道执行（bash -s 读 stdin）时 BASH_SOURCE[0] 为 unset，取 "." 防止 set -u
# 报错；该错误值仅存活到 main() 的管道自举 exec 为止。
UPDATER_PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" && pwd)"

# ============================================================
# 配置
# ============================================================

COMPOSE_FILE="docker/docker-compose.yml"
PROD_COMPOSE_FILE="docker/docker-compose.prod.yml"
COMPOSE_PROJECT=""
DEFAULT_PROD_COMPOSE_PROJECT="sakura-ai"
DEPLOY_DIR=".deploy"
SOURCE_LOGS_DIR=".deploy/postgres-source-logs"
SOURCE_SKILLS_DIR=".deploy/postgres-source-skills"
POSTGRES_LOGS_VOLUME="postgres_logs_data"
BUILD_LOG="$DEPLOY_DIR/build.log"
PHASE_FILE="$DEPLOY_DIR/phase"         # 当前阶段: preflight / build / pip / pull / start / health / done
PHASE_RESULT="$DEPLOY_DIR/phase_result" # 上一阶段结果: ok / fail
PID_FILE="$DEPLOY_DIR/build.pid"
RUNNER_IDENTITY_FILE="$DEPLOY_DIR/build-runner.identity"
HASH_FILE="$DEPLOY_DIR/requirements.hash"
DOCKERFILE_HASH_FILE="$DEPLOY_DIR/dockerfile.hash"
HEALTH_TIMEOUT=90
# 独立部署自举 / Standalone-deployment bootstrap
# 一键管道安装（curl … | sudo bash -s -- --prod）与任意位置的脚本执行都会
# 安置到规范安装位置；SAKURA_DIST_BASE_URL 供镜像源覆盖。未覆盖时 stable
# 使用 main 分支分发文件，development 使用 develop 分支分发文件。
SAKURA_INSTALL_ROOT="${SAKURA_INSTALL_ROOT:-/opt/sakura-ai}"
SAKURA_STABLE_DIST_BASE_URL="https://raw.githubusercontent.com/Sakura520222/Sakura-AI/main"
SAKURA_DEVELOPMENT_DIST_BASE_URL="https://raw.githubusercontent.com/Sakura520222/Sakura-AI/develop"
if [[ -n "${SAKURA_DIST_BASE_URL:-}" ]]; then
    SAKURA_DIST_BASE_URL_EXPLICIT=true
else
    SAKURA_DIST_BASE_URL_EXPLICIT=false
    SAKURA_DIST_BASE_URL="$SAKURA_STABLE_DIST_BASE_URL"
fi

# ============================================================
# 工具函数
# ============================================================

UI_LANGUAGE=zh-CN
case "${SAKURA_START_LANG:-}" in
    en|en-US) UI_LANGUAGE=en ;;
esac

BOLD="" DIM="" GREEN="" YELLOW="" RED="" CYAN="" MAGENTA="" RESET=""
if [[ -t 1 && -t 2 && "${TERM:-dumb}" != dumb && ! ${NO_COLOR+x} ]]; then
    BOLD=$'\033[1m'
    DIM=$'\033[2m'
    GREEN=$'\033[32m'
    YELLOW=$'\033[33m'
    RED=$'\033[31m'
    CYAN=$'\033[36m'
    MAGENTA=$'\033[35m'
    RESET=$'\033[0m'
fi

ui_text() {
    if [[ "$UI_LANGUAGE" == en && $# -gt 1 ]]; then
        printf '%s' "$2"
    else
        printf '%s' "$1"
    fi
}

ui_print() { printf '%s\n' "$(ui_text "$@")"; }

ui_status() {
    local style="$1" label="$2"
    shift 2
    printf '%s[%s]%s %s\n' "$style" "$label" "$RESET" "$(ui_text "$@")"
}

info() { ui_status "$CYAN" INFO "$@"; }
ok()   { ui_status "$GREEN" OK "$@"; }
warn() { ui_status "$YELLOW" WARN "$@"; }
fail() { ui_status "$RED" FAIL "$@"; }

ui_header() {
    printf '\n%s%s%s\n' "$BOLD$MAGENTA" "$(ui_text "$@")" "$RESET"
    printf '%s%s%s\n' "$DIM" '────────────────────────────────' "$RESET"
}

startup_preference_file() {
    local config_home="${XDG_CONFIG_HOME:-}"
    if [[ "$config_home" != /* ]]; then
        [[ "${HOME:-}" == /* ]] || return 1
        config_home="$HOME/.config"
    fi
    printf '%s/sakura-ai/start.language' "$config_home"
}

save_startup_language() (
    umask 077
    local path="$1" temp_file
    mkdir -p -- "${path%/*}" || return 1
    temp_file=$(mktemp -- "$path.XXXXXX") || return 1
    if ! printf '%s\n' "$UI_LANGUAGE" > "$temp_file" || ! mv -fT -- "$temp_file" "$path"; then
        rm -f -- "$temp_file"
        return 1
    fi
)

configure_startup_language() {
    local preference="" saved="" choice="" input_fd=0
    case "${SAKURA_START_LANG:-}" in
        en|en-US|zh|zh-CN) return 0 ;;
        '') ;;
        *) warn "无法识别 SAKURA_START_LANG，请使用 zh-CN 或 en。" \
                "Unrecognized SAKURA_START_LANG. Use zh-CN or en." >&2 ;;
    esac
    preference=$(startup_preference_file) || preference=""
    if [[ -n "$preference" && -f "$preference" && ! -L "$preference" ]]; then
        IFS= read -r saved < "$preference" || saved=""
        case "$saved" in
            zh-CN|en) UI_LANGUAGE="$saved"; return 0 ;;
        esac
    fi

    if ! [[ -t 1 && -t 2 && -z "${CI:-}" ]] || bootstrap_help_requested "$@"; then
        return 0
    fi
    if [[ ! -t 0 ]]; then
        # The piped installer consumes stdin. Read the choice from its terminal.
        [[ "${_START_SH_PIPED:-0}" == 1 ]] || return 0
        { exec {input_fd}</dev/tty; } 2>/dev/null || return 0
    fi
    ui_header "Sakura AI"
    printf '  %s\n\n' '请选择语言 / Choose your language'
    printf '  %s[1]%s 简体中文\n' "$CYAN" "$RESET"
    printf '  %s[2]%s English\n\n' "$CYAN" "$RESET"
    while IFS= read -r -u "$input_fd" -p '  语言 / Language [1/2] ' choice; do
        case "$choice" in
            1) UI_LANGUAGE=zh-CN; break ;;
            2) UI_LANGUAGE=en; break ;;
            *) printf '  %s\n' '请输入 1 或 2 / Enter 1 or 2.' ;;
        esac
    done
    if (( input_fd != 0 )); then
        exec {input_fd}<&-
    fi
    if [[ "$choice" == 1 || "$choice" == 2 ]]; then
        if [[ -z "$preference" ]] || ! save_startup_language "$preference"; then
            warn "本次可继续使用所选语言，无法保存语言偏好。" \
                 "This session will use the selected language. The preference could not be saved." >&2
        fi
    fi
}

compose_prefers_native_progress() {
    [[ ! ${NO_COLOR+x} && "${SAKURA_START_TTY_PROGRESS:-1}" == 1 ]]
}

set_phase() {
    echo "$1" > "$PHASE_FILE"
    echo "${2:-ok}" > "$PHASE_RESULT"
}

get_phase()  { cat "$PHASE_FILE" 2>/dev/null || echo "none"; }
get_result() { cat "$PHASE_RESULT" 2>/dev/null || echo ""; }

runner_pid_file_path() {
    if [[ "$PID_FILE" == /* ]]; then
        printf '%s\n' "$PID_FILE"
    else
        printf '%s/%s\n' "$UPDATER_PROJECT_ROOT" "$PID_FILE"
    fi
}

runner_identity_file_path() {
    if [[ "$RUNNER_IDENTITY_FILE" == /* ]]; then
        printf '%s\n' "$RUNNER_IDENTITY_FILE"
    else
        printf '%s/%s\n' "$UPDATER_PROJECT_ROOT" "$RUNNER_IDENTITY_FILE"
    fi
}

runner_read_pid() {
    local pid pid_file
    pid_file=$(runner_pid_file_path) || return 1
    [[ -f "$pid_file" ]] || return 1
    pid=$(cat "$pid_file" 2>/dev/null) || return 1
    [[ "$pid" =~ ^[0-9]+$ ]] || return 1
    printf '%s\n' "$pid"
}

runner_pid_is_live() {
    local pid
    pid=$(runner_read_pid) || return 1
    kill -0 "$pid" 2>/dev/null
}

runner_process_starttime() {
    local pid="$1" stat_line fields
    [[ -r "/proc/$pid/stat" ]] || return 1
    IFS= read -r stat_line < "/proc/$pid/stat" || return 1
    [[ "$stat_line" == *") "* ]] || return 1
    fields="${stat_line##*) }"
    # After pid/comm, field 3 is the first token; starttime is field 22.
    set -- $fields
    [[ $# -ge 20 && "${20}" =~ ^[0-9]+$ ]] || return 1
    printf '%s\n' "${20}"
}

runner_process_command_matches() {
    local pid="$1" expected_runner="$2" arg
    local -a argv=()
    [[ -r "/proc/$pid/cmdline" ]] || return 1
    while IFS= read -r -d '' arg; do
        argv+=("$arg")
    done < "/proc/$pid/cmdline"
    [[ ${#argv[@]} -ge 2 ]] || return 1
    [[ "${argv[0]##*/}" == "bash" && "${argv[1]}" == "$expected_runner" ]]
}

runner_identity_matches() {
    local pid expected_starttime expected_runner current_starttime identity_file
    pid=$(runner_read_pid) || return 1
    identity_file=$(runner_identity_file_path) || return 1
    [[ -f "$identity_file" ]] || return 1
    {
        IFS= read -r expected_starttime
        IFS= read -r expected_runner
    } < "$identity_file" || return 1
    [[ "$expected_starttime" =~ ^[0-9]+$ && -n "$expected_runner" ]] || return 1
    current_starttime=$(runner_process_starttime "$pid") || return 1
    [[ "$current_starttime" == "$expected_starttime" ]] || return 1
    runner_process_command_matches "$pid" "$expected_runner"
}

runner_write_identity() {
    local pid="$1" expected_runner="$2" starttime="" identity_file tmp attempts=0
    # setsid/nohup exec into bash asynchronously. Wait only for the exact child
    # identity; a dead or different PID never gets recorded as the runner.
    while [[ "$attempts" -lt 50 ]]; do
        if starttime=$(runner_process_starttime "$pid") \
            && runner_process_command_matches "$pid" "$expected_runner"; then
            break
        fi
        kill -0 "$pid" 2>/dev/null || return 1
        sleep 0.02
        attempts=$((attempts + 1))
    done
    [[ -n "$starttime" && "$attempts" -lt 50 ]] || return 1
    identity_file=$(runner_identity_file_path) || return 1
    tmp="$identity_file.tmp.$$"
    if ! printf '%s\n%s\n' "$starttime" "$expected_runner" > "$tmp"; then
        rm -f -- "$tmp"
        return 1
    fi
    mv -f -- "$tmp" "$identity_file"
    runner_identity_matches
}

clear_runner_identity() {
    rm -f -- "$(runner_pid_file_path)" "$(runner_identity_file_path)"
}

is_running() {
    runner_identity_matches
}

wait_for_pid() {
    local pid=$1 label=${2:-process}
    local elapsed=0
    # Print a live dot while waiting
    while kill -0 "$pid" 2>/dev/null; do
        sleep 2
        elapsed=$((elapsed + 2))
        printf '\r%s %s %ds ' "$label" "$(ui_text "进行中…" "in progress…")" "$elapsed"
    done
    echo ""
    wait "$pid"
    return $?
}

# ============================================================
# 位置无关自举 / Location-independent bootstrap
# ============================================================

# 判断给定目录是否为项目源码仓库布局（本地构建可用）。
# 独立部署目录只有 start.sh + docker/docker-compose.prod.yml，不含源码。
start_sh_repo_layout() {
    local root="${1:-$UPDATER_PROJECT_ROOT}"
    [[ -d "$root/updater" || -f "$root/docker/Dockerfile" || -d "$root/backend" ]]
}

bootstrap_help_requested() {
    local arg
    for arg in "$@"; do
        [[ "$arg" == "--help" || "$arg" == "-h" ]] && return 0
    done
    return 1
}

# 管道执行（curl … | bash -s）没有脚本文件可复制：从分发源下载自身安置后
# exec，参数原样透传。stdin 已被脚本本体占用，重定向到 /dev/null 防误读。
bootstrap_piped_install() {
    local tmp
    mkdir -p "$SAKURA_INSTALL_ROOT" 2>/dev/null || {
        fail "创建 $SAKURA_INSTALL_ROOT 失败，管道安装请使用 sudo" "Could not create $SAKURA_INSTALL_ROOT. Run the piped installer with sudo."
        return 1
    }
    tmp="$SAKURA_INSTALL_ROOT/.start.sh.bootstrap.$$"
    info "管道模式：下载 start.sh 到 $SAKURA_INSTALL_ROOT" "Piped installer. Downloading start.sh to $SAKURA_INSTALL_ROOT."
    if ! curl --fail --location --silent --show-error \
        "$SAKURA_DIST_BASE_URL/start.sh" -o "$tmp"; then
        rm -f "$tmp"
        fail "下载 start.sh 失败（$SAKURA_DIST_BASE_URL）；可用 SAKURA_DIST_BASE_URL 指定镜像源" \
             "Could not download start.sh from $SAKURA_DIST_BASE_URL. Set SAKURA_DIST_BASE_URL to use a mirror."
        return 1
    fi
    chmod 0755 "$tmp"
    mv -f "$tmp" "$SAKURA_INSTALL_ROOT/start.sh"
    # env -u：剥离可能存在的 _START_SH_SOURCED，目标脚本必须以主脚本身份运行。
    exec env -u _START_SH_SOURCED bash "$SAKURA_INSTALL_ROOT/start.sh" "$@" </dev/null
}

# 脚本以文件形式在任意位置执行时，自动安置到规范安装位置再运行。
# 源码仓库内与规范位置本身均不自举，保证开发与已部署环境零行为变化。
bootstrap_canonical_install() {
    local entry="$1"
    shift
    bootstrap_help_requested "$@" && return 0
    local root target_abs target tmp
    root="$(cd "$(dirname "$entry")" && pwd)" || return 1
    start_sh_repo_layout "$root" && return 0
    target_abs="$root/$(basename "$entry")"
    target="$SAKURA_INSTALL_ROOT/start.sh"
    [[ "$target_abs" == "$target" ]] && return 0
    mkdir -p "$SAKURA_INSTALL_ROOT" 2>/dev/null || {
        fail "创建 $SAKURA_INSTALL_ROOT 失败；初始化部署目录请使用 sudo" \
             "Could not create $SAKURA_INSTALL_ROOT. Use sudo to initialize the installation directory."
        return 1
    }
    if start_sh_repo_layout "$SAKURA_INSTALL_ROOT"; then
        # 目标位置是源码仓库：不覆盖源码树，直接运行其现有脚本。
        info "规范位置是项目源码仓库，直接运行现有脚本: $target" "The installation directory contains a source checkout. Running its script at $target."
        exec env -u _START_SH_SOURCED bash "$target" "$@"
    fi
    tmp="$SAKURA_INSTALL_ROOT/.start.sh.bootstrap.$$"
    cp -f "$target_abs" "$tmp" || {
        rm -f "$tmp"
        fail "复制 start.sh 到 $SAKURA_INSTALL_ROOT 失败" "Could not copy start.sh to $SAKURA_INSTALL_ROOT."
        return 1
    }
    chmod 0755 "$tmp"
    mv -f "$tmp" "$target"
    info "已安置 start.sh 到 $target" "Installed start.sh at $target."
    exec env -u _START_SH_SOURCED bash "$target" "$@"
}

compose_pull_with_native_progress() {
    local compose_help=""
    if ! compose_prefers_native_progress; then
        $COMPOSE --ansi never pull
        return $?
    fi
    # The deployment runner is detached, so Compose would normally downgrade to
    # noisy plain layer logs. Force its native TTY renderer; tail/--attach passes
    # the control stream to the administrator's terminal while the pull itself
    # remains owned by the background runner after Ctrl+C or SSH disconnect.
    compose_help=$(docker compose --help 2>/dev/null || true)
    if [[ "$compose_help" == *--progress* ]]; then
        $COMPOSE --ansi always --progress tty pull
    else
        warn "当前 Docker Compose 不支持原生 TTY 进度条，回退到普通拉取输出" "Docker Compose does not support native TTY progress. Showing plain pull output."
        $COMPOSE pull
    fi
}

# docker pull 没有 --progress 开关；直接把它放进 script(1) 会让后台 nohup
# runner 在部分服务器上得到 143（PTY 会话被终止），因此不再使用伪终端。
# 为单个镜像动态创建临时 Compose service，复用 Compose 自己的原生 TTY
# renderer；Compose 不支持 --progress 时才回退到普通 docker pull。
# 引用只允许 Docker image reference 字符，避免写入临时 YAML 时发生注入。
docker_pull_native_progress() {
    local reference="$1" attempt=1 rc=1 compose_help=""
    [[ "$reference" =~ ^[A-Za-z0-9][A-Za-z0-9._/@:-]{0,254}$ ]] || {
        fail "镜像引用包含不允许的字符: $reference" "Image reference contains unsupported characters: $reference" >&2
        return 1
    }

    if compose_prefers_native_progress; then
        compose_help=$(docker compose --help 2>/dev/null || true)
    fi
    while [[ "$attempt" -le 3 ]]; do
        if [[ "$compose_help" == *--progress* ]]; then
            if (
                local compose_file
                compose_file=$(mktemp) || exit 1
                trap 'rm -f -- "$compose_file"' EXIT
                printf 'services:\n  pull_target:\n    image: %s\n' \
                    "$reference" > "$compose_file" || exit 1
                docker compose --ansi always --progress tty \
                    --file "$compose_file" pull pull_target
            ); then
                return 0
            fi
            rc=$?
        elif docker pull "$reference"; then
            return 0
        else
            rc=$?
        fi
        if [[ "$attempt" -lt 3 ]]; then
            warn "镜像拉取失败（第 ${attempt} 次），2 秒后重试" "Image pull attempt ${attempt} failed. Retrying in 2 seconds."
            sleep 2
        fi
        attempt=$((attempt + 1))
    done
    return "$rc"
}

# ============================================================
# 部署状态初始化 / Deployment state bootstrap
# ============================================================

# deployment.env 权威部署状态文件路径（见 auto-update 设计 §9.5）
DEPLOYMENT_ENV_FILE="$DEPLOY_DIR/deployment.env"

# 首次启动时初始化部署状态：写入部署模式（source/image）、实际镜像引用
# 与 PostgreSQL 密码。仅在目标 PostgreSQL 卷不存在时生成新密码；
# 已有 PostgreSQL 数据的部署继续使用原密码。
# - 已存在且包含密码则不覆盖（updater 或之前初始化已写入）。
# - 写实际值（非 ${...} 表达式）：deployment.env 记录"当时实际选择的镜像"。
# - durability：write temp → fsync(sync -d) → atomic mv，满足 spec §9.5。
# - digest 具体化（:latest → :vX.Y.Z@sha256:...）留给 Slice 4 updater activate。
PRODUCTION_AUTH_ENV_FILE=""
PRODUCTION_STAGED_ENV_FILE=""
PRODUCTION_ORIGINAL_ENV_FILE=""
PRODUCTION_TRANSACTION_JOURNAL_FILE=""
PRODUCTION_ENV_COMMITTED=0
PRODUCTION_STABLE_MANIFEST_DIGEST=""

deployment_env_absolute_path() {
    if [[ "$DEPLOYMENT_ENV_FILE" == /* ]]; then
        printf '%s\n' "$DEPLOYMENT_ENV_FILE"
    else
        printf '%s/%s\n' "$UPDATER_PROJECT_ROOT" "$DEPLOYMENT_ENV_FILE"
    fi
}

production_remove_transaction_file() {
    local path="$1"
    if [[ -e "$path" || -L "$path" ]]; then
        rm -f -- "$path" || return 1
    fi
}

production_sync_transaction_file() {
    local path="$1"
    if sync -d "$path" 2>/dev/null; then
        return 0
    fi
    if sync "$path" 2>/dev/null; then
        return 0
    fi
    if sync 2>/dev/null; then
        return 0
    fi
    fail "无法持久化生产部署事务文件: $path" "Could not save the production deployment transaction file: $path" >&2
    return 1
}

production_write_transaction_journal() {
    local state="$1" tmp="$PRODUCTION_TRANSACTION_JOURNAL_FILE.tmp.$$"
    [[ -n "$PRODUCTION_TRANSACTION_JOURNAL_FILE" ]] || {
        fail "production deployment transaction journal path is not initialized" >&2
        return 1
    }
    case "$state" in
        prepared|committing|committed|restored) ;;
        *)
            fail "invalid production deployment transaction state: $state" >&2
            return 1
            ;;
    esac
    {
        printf 'schema_version=1\n'
        printf 'state=%s\n' "$state"
        printf 'authoritative=%s\n' "$PRODUCTION_AUTH_ENV_FILE"
        printf 'staged=%s\n' "$PRODUCTION_STAGED_ENV_FILE"
        printf 'original=%s\n' "$PRODUCTION_ORIGINAL_ENV_FILE"
        if [[ -f "$PRODUCTION_ORIGINAL_ENV_FILE" ]]; then
            printf 'had_original=1\n'
        else
            printf 'had_original=0\n'
        fi
    } > "$tmp" || return 1
    if ! chmod 600 "$tmp"; then
        if ! production_remove_transaction_file "$tmp"; then
            fail "无法清理失败的生产部署事务 journal 临时文件: $tmp" \
                 "Could not remove the temporary journal for the failed production transaction: $tmp" >&2
        fi
        fail "无法将生产部署事务 journal 权限设置为 0600" "Could not set the production transaction journal permissions to 0600." >&2
        return 1
    fi
    if ! production_sync_transaction_file "$tmp"; then
        if ! production_remove_transaction_file "$tmp"; then
            fail "无法清理未持久化的生产部署事务 journal 临时文件: $tmp" \
                 "Could not remove the temporary journal for the unsaved production transaction: $tmp" >&2
        fi
        return 1
    fi
    if ! mv -f -- "$tmp" "$PRODUCTION_TRANSACTION_JOURNAL_FILE"; then
        fail "生产部署事务 journal 原子提交失败；保留临时 journal 以便恢复" \
             "Could not commit the production transaction journal atomically. The temporary journal is available for recovery." >&2
        return 1
    fi
}

production_transaction_journal_field() {
    local journal="$1" field="$2" line value=""
    [[ -f "$journal" ]] || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
        case "$line" in
            "$field="*) value="${line#*=}" ;;
        esac
    done < "$journal" || return 1
    [[ -n "$value" ]] || return 1
    printf '%s\n' "$value"
}

production_cleanup_committed_transaction() {
    # Once the committed marker is durable, the authoritative file has passed
    # every deployment gate.  Cleanup must never roll that file back.  Remove
    # the journal before its rollback copy; if journal removal fails, the
    # complete journal+backup pair remains available for a safe retry.
    production_remove_transaction_file "$PRODUCTION_STAGED_ENV_FILE" || return 1
    if [[ -e "$PRODUCTION_TRANSACTION_JOURNAL_FILE" || -L "$PRODUCTION_TRANSACTION_JOURNAL_FILE" ]]; then
        production_remove_transaction_file "$PRODUCTION_TRANSACTION_JOURNAL_FILE" || return 1
    fi
    # The journal is gone, so a stale rollback copy cannot be interpreted as an
    # active transaction by a later EXIT trap.  A failure here leaves only an
    # unreferenced backup and never touches the committed authority.
    PRODUCTION_ENV_COMMITTED=0
    production_remove_transaction_file "$PRODUCTION_ORIGINAL_ENV_FILE" || return 1
    DEPLOYMENT_ENV_FILE="$PRODUCTION_AUTH_ENV_FILE"
}

production_recover_env_transaction() {
    local authoritative="$1" journal="$2" deploy_root="$3"
    local state="" recorded_auth="" staged="" original="" had_original="" line
    [[ -f "$journal" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        case "$line" in
            state=*) state="${line#state=}" ;;
            authoritative=*) recorded_auth="${line#authoritative=}" ;;
            staged=*) staged="${line#staged=}" ;;
            original=*) original="${line#original=}" ;;
            had_original=*) had_original="${line#had_original=}" ;;
            schema_version=1) ;;
            *)
                fail "生产部署事务 journal 含未知字段，拒绝自动恢复" \
                     "The production transaction journal contains unknown fields. Automatic recovery stopped." >&2
                return 1
                ;;
        esac
    done < "$journal"
    [[ "$recorded_auth" == "$authoritative" ]] || {
        fail "生产部署事务 journal 权威路径不匹配，拒绝恢复" \
             "The production transaction journal points to a different deployment file. Recovery stopped." >&2
        return 1
    }
    [[ "$staged" == "$deploy_root/"* && "$original" == "$deploy_root/"* ]] || {
        fail "生产部署事务 journal 路径越出 .deploy，拒绝恢复" "The production transaction journal points outside .deploy. Recovery stopped." >&2
        return 1
    }
    case "$state" in
        committed)
            # committed is written only after all deployment gates pass.  A
            # crash after that point needs cleanup, not a rollback to an older
            # image.
            production_remove_transaction_file "$staged" || return 1
            # Keep the journal paired with its rollback copy until the journal
            # itself has been removed.  If journal cleanup fails, the next
            # startup can retry without ever treating a committed deployment
            # as a rollback candidate.
            production_remove_transaction_file "$journal" || return 1
            production_remove_transaction_file "$original" || return 1
            ;;
        prepared|committing|restored)
            case "$had_original" in
                1)
                    [[ -f "$original" && ! -L "$original" ]] || {
                        fail "生产部署事务原始备份缺失或不安全，拒绝启动" "The production transaction backup is missing or unsafe. Startup stopped." >&2
                        return 1
                    }
                    local restore_tmp="$authoritative.restore.$$"
                    if ! cp -- "$original" "$restore_tmp"; then
                        fail "无法复制生产部署事务原始备份，拒绝覆盖权威状态" \
                             "Could not copy the production transaction backup. The deployment file was preserved." >&2
                        return 1
                    fi
                    if ! chmod 600 "$restore_tmp" || ! production_sync_transaction_file "$restore_tmp"; then
                        if ! production_remove_transaction_file "$restore_tmp"; then
                            fail "无法清理失败的生产部署事务恢复临时文件: $restore_tmp" \
                                 "Could not remove the temporary file for the failed production recovery: $restore_tmp" >&2
                        fi
                        fail "生产部署事务恢复副本无法持久化，拒绝启动" "Could not save the production recovery copy. Startup stopped." >&2
                        return 1
                    fi
                    if ! mv -f -- "$restore_tmp" "$authoritative"; then
                        fail "生产部署事务恢复原子替换失败；保留备份和 journal" \
                             "Could not replace the deployment file atomically. The backup and journal are available for recovery." >&2
                        return 1
                    fi
                    cmp -s "$authoritative" "$original" || {
                        fail "生产部署事务恢复校验失败；保留备份和 journal" \
                             "Could not verify the restored deployment file. The backup and journal are available for recovery." >&2
                        return 1
                    }
                    ;;
                0)
                    production_remove_transaction_file "$authoritative" || {
                        fail "无法移除无原始部署状态的半完成生产事务" \
                             "Could not remove the incomplete production transaction, which had no previous deployment file." >&2
                        return 1
                    }
                    [[ ! -e "$authoritative" ]] || {
                        fail "无原始部署状态的生产事务恢复后权威文件仍存在" \
                             "The deployment file still exists after recovering a production transaction that had no previous deployment file." >&2
                        return 1
                    }
                    ;;
                *)
                    fail "生产部署事务 journal 的 had_original 无效" "The production transaction journal has an invalid had_original field." >&2
                    return 1
                    ;;
            esac
            production_remove_transaction_file "$staged" || return 1
            # Keep original/journal until the restored authoritative file is
            # verified; remove the journal first so a failed cleanup leaves a
            # complete retryable recovery record instead of a dangling path.
            production_remove_transaction_file "$journal" || return 1
            production_remove_transaction_file "$original" || return 1
            ;;
        *)
            fail "生产部署事务 journal 状态无效: $state" "Invalid production transaction journal status: $state" >&2
            return 1
            ;;
    esac
}

production_prepare_env_stage() {
    local authoritative stage original journal deploy_root saved_env
    authoritative=$(deployment_env_absolute_path)
    if [[ "$DEPLOY_DIR" == /* ]]; then
        deploy_root="$DEPLOY_DIR"
    else
        deploy_root="$UPDATER_PROJECT_ROOT/$DEPLOY_DIR"
    fi
    mkdir -p "$deploy_root" || return 1
    journal="$deploy_root/.deployment.env.transaction"
    if [[ -e "$journal" ]]; then
        production_recover_env_transaction "$authoritative" "$journal" "$deploy_root" || return 1
    fi
    stage="$deploy_root/.deployment.env.pending.$$"
    original="$deploy_root/.deployment.env.original.$$"
    production_remove_transaction_file "$stage" || return 1
    production_remove_transaction_file "$original" || return 1
    if [[ -e "$authoritative" && ! -f "$authoritative" ]]; then
        fail "production deployment state is not a regular file: $authoritative" >&2
        return 1
    fi
    if [[ -f "$authoritative" ]]; then
        cp -- "$authoritative" "$original" || return 1
        cp -- "$authoritative" "$stage" || {
            if ! production_remove_transaction_file "$original"; then
                fail "无法清理生产部署事务原始备份；拒绝继续" "Could not remove the original production transaction backup. Deployment stopped." >&2
            fi
            return 1
        }
    fi
    PRODUCTION_AUTH_ENV_FILE="$authoritative"
    PRODUCTION_STAGED_ENV_FILE="$stage"
    PRODUCTION_ORIGINAL_ENV_FILE="$original"
    PRODUCTION_TRANSACTION_JOURNAL_FILE="$journal"
    PRODUCTION_ENV_COMMITTED=0
    export PRODUCTION_AUTH_ENV_FILE PRODUCTION_STAGED_ENV_FILE PRODUCTION_ORIGINAL_ENV_FILE PRODUCTION_TRANSACTION_JOURNAL_FILE
    if ! production_write_transaction_journal prepared; then
        if ! production_remove_transaction_file "$stage"; then
            fail "无法清理生产部署事务 pending 文件；保留以便人工恢复: $stage" \
                 "Could not remove the pending production transaction file. It is available for manual recovery at $stage." >&2
        fi
        if ! production_remove_transaction_file "$original"; then
            fail "无法清理生产部署事务原始备份；保留以便人工恢复: $original" \
                 "Could not remove the original production transaction backup. It is available for manual recovery at $original." >&2
        fi
        return 1
    fi
    saved_env="$DEPLOYMENT_ENV_FILE"
    DEPLOYMENT_ENV_FILE="$stage"
    if ! init_deployment_env; then
        DEPLOYMENT_ENV_FILE="$saved_env"
        if ! production_restore_env_transaction 1; then
            fail "生产部署状态初始化失败且事务恢复失败；保留 journal/备份，拒绝继续" \
                 "Could not initialize or restore production deployment state. The journal and backup are available for recovery." >&2
        fi
        return 1
    fi
    DEPLOYMENT_ENV_FILE="$saved_env"
    production_write_transaction_journal prepared || return 1
}

production_commit_env_stage() {
    [[ -n "$PRODUCTION_STAGED_ENV_FILE" && -f "$PRODUCTION_STAGED_ENV_FILE" ]] || {
        fail "production deployment stage is missing; refusing to commit partial state" >&2
        return 1
    }
    [[ -n "$PRODUCTION_TRANSACTION_JOURNAL_FILE" && -f "$PRODUCTION_TRANSACTION_JOURNAL_FILE" ]] || {
        fail "production deployment transaction journal is missing; refusing to commit" >&2
        return 1
    }
    production_write_transaction_journal committing || return 1
    chmod 600 "$PRODUCTION_STAGED_ENV_FILE" || return 1
    production_sync_transaction_file "$PRODUCTION_STAGED_ENV_FILE" || return 1
    mv -f -- "$PRODUCTION_STAGED_ENV_FILE" "$PRODUCTION_AUTH_ENV_FILE" || {
        fail "production deployment.env atomic commit failed" >&2
        return 1
    }
    DEPLOYMENT_ENV_FILE="$PRODUCTION_AUTH_ENV_FILE"
    PRODUCTION_ENV_COMMITTED=1
    production_sync_transaction_file "$PRODUCTION_AUTH_ENV_FILE" || return 1
    production_write_transaction_journal committed || return 1
}

production_restore_env_transaction() {
    local status="${1:-1}"
    [[ -n "$PRODUCTION_AUTH_ENV_FILE" ]] || return 0
    if [[ "$status" == "0" ]]; then
        production_cleanup_committed_transaction
        return $?
    fi
    local journal_state=""
    if [[ -f "$PRODUCTION_TRANSACTION_JOURNAL_FILE" ]]; then
        journal_state=$(production_transaction_journal_field "$PRODUCTION_TRANSACTION_JOURNAL_FILE" state) || {
            fail "生产 deployment.env 事务 journal 状态不可读；拒绝破坏权威文件" \
                 "Could not read the production deployment.env transaction journal. The deployment file was preserved." >&2
            return 1
        }
        if [[ "$journal_state" == "committed" ]]; then
            # A committed journal is a successful deployment even when a
            # previous EXIT trap failed during artifact cleanup.  Retrying the
            # cleanup is strictly idempotent and must not roll back authority.
            production_cleanup_committed_transaction
            return $?
        fi
    elif [[ "$PRODUCTION_ENV_COMMITTED" == "1" ]]; then
        # Without a journal there is no durable evidence that the original
        # backup is safe to use.  Never remove or overwrite a committed
        # authority on the strength of an in-memory flag alone.
        fail "生产 deployment.env 已提交但事务 journal 缺失；拒绝回滚权威文件" \
             "The journal for the committed production deployment.env is missing. The deployment file was preserved." >&2
        return 1
    fi
    if [[ "$PRODUCTION_ENV_COMMITTED" == "1" ]]; then
        # A successful commit can still be followed by a caller-side failure
        # (or an interrupted EXIT trap).  Mark the rollback intent before
        # replacing the authoritative file so a crash during restore cannot
        # be mistaken for a successfully committed deployment.
        if ! production_write_transaction_journal restored; then
            fail "无法记录生产 deployment.env 恢复意图；保留新状态、备份和 journal" \
                 "Could not save the request to restore production deployment.env. The current file, backup and journal are available for recovery." >&2
            return 1
        fi
        if [[ -f "$PRODUCTION_ORIGINAL_ENV_FILE" ]]; then
            local restore_tmp="$PRODUCTION_AUTH_ENV_FILE.restore.$$"
            cp -- "$PRODUCTION_ORIGINAL_ENV_FILE" "$restore_tmp" || {
                fail "无法复制生产 deployment.env 原始备份；保留备份和 journal" \
                     "Could not copy the original production deployment.env. The backup and journal are available for recovery." >&2
                return 1
            }
            if ! chmod 600 "$restore_tmp" || ! production_sync_transaction_file "$restore_tmp"; then
                if ! production_remove_transaction_file "$restore_tmp"; then
                    fail "无法清理失败的生产 deployment.env 恢复临时文件: $restore_tmp" \
                         "Could not remove the temporary file for the failed deployment.env recovery: $restore_tmp" >&2
                fi
                fail "生产 deployment.env 恢复副本无法持久化；保留备份和 journal" \
                     "Could not save the production deployment.env recovery copy. The backup and journal are available for recovery." >&2
                return 1
            fi
            mv -f -- "$restore_tmp" "$PRODUCTION_AUTH_ENV_FILE" || {
                fail "生产 deployment.env 恢复原子替换失败；保留备份和 journal" \
                     "Could not replace production deployment.env atomically. The backup and journal are available for recovery." >&2
                return 1
            }
            cmp -s "$PRODUCTION_AUTH_ENV_FILE" "$PRODUCTION_ORIGINAL_ENV_FILE" || {
                fail "生产 deployment.env 恢复校验失败；保留备份和 journal" \
                     "Could not verify the restored production deployment.env. The backup and journal are available for recovery." >&2
                return 1
            }
        else
            local had_original=""
            if [[ -n "$journal_state" ]]; then
                had_original=$(production_transaction_journal_field "$PRODUCTION_TRANSACTION_JOURNAL_FILE" had_original) || {
                    fail "生产 deployment.env 事务缺少 had_original 标记；拒绝删除权威文件" \
                         "The production deployment.env journal is missing had_original. The deployment file was preserved." >&2
                    return 1
                }
            fi
            if [[ "$had_original" != "0" ]]; then
                fail "生产 deployment.env 原始备份缺失；拒绝删除权威文件" \
                     "The original production deployment.env backup is missing. The deployment file was preserved." >&2
                return 1
            fi
            production_remove_transaction_file "$PRODUCTION_AUTH_ENV_FILE" || return 1
            [[ ! -e "$PRODUCTION_AUTH_ENV_FILE" ]] || return 1
        fi
    fi
    production_remove_transaction_file "$PRODUCTION_STAGED_ENV_FILE" || return 1
    production_remove_transaction_file "$PRODUCTION_TRANSACTION_JOURNAL_FILE" || return 1
    production_remove_transaction_file "$PRODUCTION_ORIGINAL_ENV_FILE" || return 1
    DEPLOYMENT_ENV_FILE="$PRODUCTION_AUTH_ENV_FILE"
    PRODUCTION_ENV_COMMITTED=0
}

generate_deployment_db_password() {
    local generated=""
    if command -v openssl >/dev/null 2>&1; then
        generated="$(openssl rand -hex 32 2>/dev/null || true)"
    elif command -v python3 >/dev/null 2>&1; then
        generated="$(python3 -c 'import secrets; print(secrets.token_hex(32))' 2>/dev/null || true)"
    elif command -v python >/dev/null 2>&1; then
        generated="$(python -c 'import secrets; print(secrets.token_hex(32))' 2>/dev/null || true)"
    fi

    if [[ ! "$generated" =~ ^[0-9a-f]{64}$ ]]; then
        fail "无法生成 64 位十六进制 SAKURA_DB_PASSWORD；请安装 openssl 或 Python 3" \
             "Could not generate a 64-character hexadecimal SAKURA_DB_PASSWORD. Install OpenSSL or Python 3." >&2
        return 1
    fi
    printf '%s' "$generated"
}

# Only the PostgreSQL volume for this deployment binds its application password.
# A Docker error is not evidence that the volume is absent.
deployment_postgres_volume_state() {
    local volume_name="$1"
    local volume_names="" name=""
    if ! volume_names="$(docker volume ls --format '{{.Name}}' 2>/dev/null)"; then
        printf 'error\n'
        return 0
    fi
    while IFS= read -r name; do
        if [[ "$name" == "$volume_name" ]]; then
            printf 'exists\n'
            return 0
        fi
    done <<< "$volume_names"
    printf 'missing\n'
}

resolve_deployment_db_password() {
    local mode="$1" volume_name state
    if [[ "${SAKURA_DB_PASSWORD:-}" =~ ^[0-9a-f]{64}$ ]]; then
        printf '%s\n' "$SAKURA_DB_PASSWORD"
        return 0
    fi
    if [[ "$mode" == "image" ]]; then
        volume_name="${DEFAULT_PROD_COMPOSE_PROJECT}_postgres_data"
    else
        volume_name="sakura-ai-source_postgres_data"
    fi
    state="$(deployment_postgres_volume_state "$volume_name")"
    case "$state" in
        missing)
            generate_deployment_db_password
            ;;
        exists)
            fail "PostgreSQL 数据卷 $volume_name 已存在；请恢复 deployment.env 或提供原 SAKURA_DB_PASSWORD" \
                 "PostgreSQL volume $volume_name already exists. Restore deployment.env or provide the original SAKURA_DB_PASSWORD." >&2
            return 1
            ;;
        *)
            fail "无法确认 PostgreSQL 数据卷 $volume_name 的状态；请检查 Docker daemon 和权限" \
                 "Could not check PostgreSQL volume $volume_name. Verify Docker daemon access." >&2
            return 1
            ;;
    esac
}

# 原子补全 deployment.env 的多个键值（KEY=VALUE 参数），保留其余行与 0600
# 权限。与 write_deployment_env_image 相同的 durability 顺序；调用方只传解析
# 后的最终值，未缺失的键写回原值，保证幂等。
write_deployment_env_keys() {
    local tmp="" arg key replaced line
    if [[ ! -f "$DEPLOYMENT_ENV_FILE" ]]; then
        fail "缺少部署状态文件: $DEPLOYMENT_ENV_FILE" "Deployment state file is missing: $DEPLOYMENT_ENV_FILE" >&2
        return 1
    fi
    tmp=$(mktemp "$DEPLOY_DIR/.deployment.env.keys.XXXXXX") || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
        replaced=0
        for arg in "$@"; do
            if [[ "$line" == "${arg%%=*}="* ]]; then
                printf '%s\n' "$arg" >> "$tmp"
                replaced=1
                break
            fi
        done
        if [[ "$replaced" -eq 0 ]]; then
            printf '%s\n' "$line" >> "$tmp"
        fi
    done < "$DEPLOYMENT_ENV_FILE"
    # 追加文件中不存在的键（原文件尾无换行时先补换行；
    # 命令替换会剥离尾部换行符，输出为空即表示以换行结尾）
    if [[ -s "$tmp" ]] && [[ -n "$(tail -c 1 "$tmp")" ]]; then
        printf '\n' >> "$tmp"
    fi
    for arg in "$@"; do
        if ! grep -q "^${arg%%=*}=" "$tmp"; then
            printf '%s\n' "$arg" >> "$tmp"
        fi
    done
    if ! chmod 600 "$tmp"; then
        rm -f "$tmp"
        fail "无法将 deployment.env 权限设置为 0600；拒绝写入数据库凭据" \
             "Could not set deployment.env permissions to 0600. Database credentials were not written." >&2
        return 1
    fi
    sync -d "$tmp" 2>/dev/null || sync 2>/dev/null || true
    if ! mv -f -- "$tmp" "$DEPLOYMENT_ENV_FILE"; then
        rm -f "$tmp"
        fail "deployment.env 原子替换失败" "Could not replace deployment.env atomically." >&2
        return 1
    fi
}

retired_dependency_network_error() {
    fail "SAKURA_SANDBOX_DEPENDENCY_NETWORK 已退役。请初始化新的部署状态，并用 SAKURA_SANDBOX_EGRESS_NETWORK 指定网络。" \
         "SAKURA_SANDBOX_DEPENDENCY_NETWORK has been retired. Initialize fresh deployment state and use SAKURA_SANDBOX_EGRESS_NETWORK to specify a network." >&2
}

init_deployment_env() {
    if [[ ${SAKURA_SANDBOX_DEPENDENCY_NETWORK+x} ]]; then
        retired_dependency_network_error
        return 1
    fi
    local mode="source"
    if ${prod:-false}; then
        mode="image"
    fi
    sandbox_egress_network_is_safe "$SANDBOX_EGRESS_NETWORK" || {
        fail "SAKURA_SANDBOX_EGRESS_NETWORK 不是受支持的管理员网络名" \
             "SAKURA_SANDBOX_EGRESS_NETWORK does not name a supported administrator-configured network." >&2
        return 1
    }

    if [[ -f "$DEPLOYMENT_ENV_FILE" ]]; then
        local persisted_mode=""
        local persisted_password=""
        local persisted_project=""
        local persisted_image=""
        local persisted_sandboxd_image=""
        local persisted_sandboxd_digest=""
        local persisted_runner_image=""
        local persisted_runner_digest=""
        local persisted_egress_network=""
        local egress_network_present=0
        local persisted_instance_id=""
        local sandbox_state_present=0
        local line
        while IFS= read -r line || [[ -n "$line" ]]; do
            case "$line" in
                SAKURA_DEPLOY_MODE=*) persisted_mode="${line#SAKURA_DEPLOY_MODE=}" ;;
                SAKURA_DB_PASSWORD=*) persisted_password="${line#SAKURA_DB_PASSWORD=}" ;;
                COMPOSE_PROJECT_NAME=*) persisted_project="${line#COMPOSE_PROJECT_NAME=}" ;;
                SAKURA_AI_IMAGE=*) persisted_image="${line#SAKURA_AI_IMAGE=}" ;;
                SAKURA_SANDBOXD_IMAGE=*) persisted_sandboxd_image="${line#SAKURA_SANDBOXD_IMAGE=}"; sandbox_state_present=1 ;;
                SAKURA_SANDBOXD_IMAGE_DIGEST=*) persisted_sandboxd_digest="${line#SAKURA_SANDBOXD_IMAGE_DIGEST=}"; sandbox_state_present=1 ;;
                SAKURA_AGENT_RUNNER_IMAGE=*) persisted_runner_image="${line#SAKURA_AGENT_RUNNER_IMAGE=}"; sandbox_state_present=1 ;;
                SAKURA_AGENT_RUNNER_IMAGE_DIGEST=*) persisted_runner_digest="${line#SAKURA_AGENT_RUNNER_IMAGE_DIGEST=}"; sandbox_state_present=1 ;;
                SAKURA_SANDBOX_EGRESS_NETWORK=*) persisted_egress_network="${line#SAKURA_SANDBOX_EGRESS_NETWORK=}"; egress_network_present=1 ;;
                SAKURA_SANDBOX_DEPENDENCY_NETWORK=*) retired_dependency_network_error; return 1 ;;
                SAKURA_SANDBOX_INSTANCE_ID=*) persisted_instance_id="${line#SAKURA_SANDBOX_INSTANCE_ID=}"; sandbox_state_present=1 ;;
            esac
        done < "$DEPLOYMENT_ENV_FILE"

        if [[ "$egress_network_present" -eq 1 ]]; then
            SANDBOX_EGRESS_NETWORK="$persisted_egress_network"
            sandbox_egress_network_is_safe "$SANDBOX_EGRESS_NETWORK" || {
                fail "deployment.env 中的 SAKURA_SANDBOX_EGRESS_NETWORK 不是受支持的管理员网络名" \
                     "SAKURA_SANDBOX_EGRESS_NETWORK in deployment.env does not name a supported administrator-configured network." >&2
                return 1
            }
        fi

        local password_changed=0
        if [[ "$persisted_mode" == "source" || "$persisted_mode" == "image" ]]; then
            if [[ ! "$persisted_password" =~ ^[0-9a-f]{64}$ ]]; then
                persisted_password="$(resolve_deployment_db_password "$persisted_mode")" || return 1
                password_changed=1
            fi
        fi
        case "$persisted_mode" in
            source)
                if [[ "$password_changed" -eq 1 || "$egress_network_present" -eq 0 ]]; then
                    write_deployment_env_keys \
                        "SAKURA_DB_PASSWORD=$persisted_password" \
                        "SAKURA_SANDBOX_EGRESS_NETWORK=$SANDBOX_EGRESS_NETWORK" || return 1
                    info "已补全部署状态: $DEPLOYMENT_ENV_FILE" "Completed the deployment state at $DEPLOYMENT_ENV_FILE."
                fi
                ;;
            image)
                local need_write="$password_changed"
                if [[ "$egress_network_present" -eq 0 ]]; then
                    need_write=1
                fi
                if [[ -z "$persisted_project" ]]; then
                    persisted_project="$DEFAULT_PROD_COMPOSE_PROJECT"
                    need_write=1
                elif [[ "$persisted_project" != "$DEFAULT_PROD_COMPOSE_PROJECT" ]]; then
                    fail "invalid production deployment state: COMPOSE_PROJECT_NAME must be '$DEFAULT_PROD_COMPOSE_PROJECT'" >&2
                    return 1
                fi
                if [[ -z "$persisted_image" ]]; then
                    persisted_image="ghcr.io/sakura520222/sakura-ai:latest"
                    need_write=1
                fi
                # Sandbox image names/digests are durable deployment inputs.
                # Do not invent a digest here: production startup remains
                # fail-closed until CI/release or an administrator supplies
                # both complete NAME@sha256 references.
                if [[ "$sandbox_state_present" -eq 1 \
                    || -n "${SAKURA_SANDBOXD_IMAGE:-}" \
                    || -n "${SAKURA_SANDBOXD_IMAGE_DIGEST:-}" \
                    || -n "${SAKURA_AGENT_RUNNER_IMAGE:-}" \
                    || -n "${SAKURA_AGENT_RUNNER_IMAGE_DIGEST:-}" \
                    || -n "${SAKURA_SANDBOX_INSTANCE_ID:-}" ]]; then
                    if [[ -z "$persisted_sandboxd_image" ]]; then
                        persisted_sandboxd_image="${SAKURA_SANDBOXD_IMAGE:-ghcr.io/sakura520222/sakura-ai-sandboxd:latest}"
                        need_write=1
                    fi
                    if [[ -z "$persisted_runner_image" ]]; then
                        persisted_runner_image="${SAKURA_AGENT_RUNNER_IMAGE:-ghcr.io/sakura520222/sakura-ai-agent-runner:latest}"
                        need_write=1
                    fi
                    if [[ -z "$persisted_sandboxd_digest" && -n "${SAKURA_SANDBOXD_IMAGE_DIGEST:-}" ]]; then
                        persisted_sandboxd_digest="$SAKURA_SANDBOXD_IMAGE_DIGEST"
                        need_write=1
                    fi
                    if [[ -z "$persisted_runner_digest" && -n "${SAKURA_AGENT_RUNNER_IMAGE_DIGEST:-}" ]]; then
                        persisted_runner_digest="$SAKURA_AGENT_RUNNER_IMAGE_DIGEST"
                        need_write=1
                    fi
                    if [[ -z "$persisted_instance_id" && -n "${SAKURA_SANDBOX_INSTANCE_ID:-}" ]]; then
                        persisted_instance_id="$SAKURA_SANDBOX_INSTANCE_ID"
                        need_write=1
                    fi
                fi
                if [[ "$need_write" -eq 1 ]]; then
                    if [[ "$sandbox_state_present" -eq 1 \
                        || -n "${SAKURA_SANDBOXD_IMAGE:-}" \
                        || -n "${SAKURA_SANDBOXD_IMAGE_DIGEST:-}" \
                        || -n "${SAKURA_AGENT_RUNNER_IMAGE:-}" \
                        || -n "${SAKURA_AGENT_RUNNER_IMAGE_DIGEST:-}" \
                        || -n "${SAKURA_SANDBOX_INSTANCE_ID:-}" ]]; then
                        write_deployment_env_keys \
                            "SAKURA_DB_PASSWORD=$persisted_password" \
                            "COMPOSE_PROJECT_NAME=$persisted_project" \
                            "SAKURA_AI_IMAGE=$persisted_image" \
                            "SAKURA_SANDBOX_EGRESS_NETWORK=$SANDBOX_EGRESS_NETWORK" \
                            "SAKURA_SANDBOXD_IMAGE=$persisted_sandboxd_image" \
                            "SAKURA_AGENT_RUNNER_IMAGE=$persisted_runner_image" \
                            "SAKURA_SANDBOXD_IMAGE_DIGEST=$persisted_sandboxd_digest" \
                            "SAKURA_AGENT_RUNNER_IMAGE_DIGEST=$persisted_runner_digest" \
                            "SAKURA_SANDBOX_INSTANCE_ID=$persisted_instance_id" || return 1
                    else
                        write_deployment_env_keys \
                            "SAKURA_DB_PASSWORD=$persisted_password" \
                            "COMPOSE_PROJECT_NAME=$persisted_project" \
                            "SAKURA_AI_IMAGE=$persisted_image" \
                            "SAKURA_SANDBOX_EGRESS_NETWORK=$SANDBOX_EGRESS_NETWORK" || return 1
                    fi
                    info "已补全部署状态: $DEPLOYMENT_ENV_FILE" "Completed the deployment state at $DEPLOYMENT_ENV_FILE."
                fi
                ;;
            *)
                fail "invalid deployment state: SAKURA_DEPLOY_MODE must be 'source' or 'image'" >&2
                return 1
                ;;
        esac
        chmod 600 "$DEPLOYMENT_ENV_FILE" || {
            fail "无法将 deployment.env 权限收紧为 0600；拒绝启动以保护数据库凭据" \
                 "Could not restrict deployment.env permissions to 0600. Startup stopped to protect database credentials." >&2
            return 1
        }
        # Compose must read the persisted secret, even if one was supplied for recovery.
        unset SAKURA_DB_PASSWORD
        return 0
    fi

    mkdir -p "$DEPLOY_DIR" || return 1
    local tmp db_password
    db_password="$(resolve_deployment_db_password "$mode")" || return 1
    tmp=$(mktemp "$DEPLOY_DIR/.deployment.env.XXXXXX") || return 1
    {
        echo "# Sakura AI 部署状态（由 start.sh 初始化；updater 接管后以 atomic write 维护）"
        echo "SAKURA_DEPLOY_MODE=$mode"
        # Persist the URL-safe application secret without printing it.
        echo "SAKURA_DB_PASSWORD=$db_password"
        echo "SAKURA_SANDBOX_EGRESS_NETWORK=$SANDBOX_EGRESS_NETWORK"
        if [[ "$mode" == "image" ]]; then
            # 写实际值：解析当前 SAKURA_AI_IMAGE 环境变量，缺省用默认 latest
            local image="${SAKURA_AI_IMAGE:-ghcr.io/sakura520222/sakura-ai:latest}"
            echo "SAKURA_AI_IMAGE=$image"
            echo "SAKURA_SANDBOXD_IMAGE=${SAKURA_SANDBOXD_IMAGE:-ghcr.io/sakura520222/sakura-ai-sandboxd:latest}"
            echo "SAKURA_AGENT_RUNNER_IMAGE=${SAKURA_AGENT_RUNNER_IMAGE:-ghcr.io/sakura520222/sakura-ai-agent-runner:latest}"
            [[ -n "${SAKURA_SANDBOXD_IMAGE_DIGEST:-}" ]] && echo "SAKURA_SANDBOXD_IMAGE_DIGEST=$SAKURA_SANDBOXD_IMAGE_DIGEST"
            [[ -n "${SAKURA_AGENT_RUNNER_IMAGE_DIGEST:-}" ]] && echo "SAKURA_AGENT_RUNNER_IMAGE_DIGEST=$SAKURA_AGENT_RUNNER_IMAGE_DIGEST"
            [[ -n "${SAKURA_SANDBOX_INSTANCE_ID:-}" ]] && echo "SAKURA_SANDBOX_INSTANCE_ID=$SAKURA_SANDBOX_INSTANCE_ID"
            echo "COMPOSE_PROJECT_NAME=$DEFAULT_PROD_COMPOSE_PROJECT"
        fi
    } > "$tmp"

    chmod 600 "$tmp" || {
        rm -f "$tmp"
        fail "无法将 deployment.env 权限设置为 0600；拒绝写入数据库凭据" \
             "Could not set deployment.env permissions to 0600. Database credentials were not written." >&2
        return 1
    }

    # durability：fsync 文件数据后再 atomic rename。
    # sync -d 是 GNU coreutils 的 file-data sync；不支持 -d 时 fallback 全局 sync；
    # 两者都不可用时静默降级（atomic mv 仍是主保护）。
    sync -d "$tmp" 2>/dev/null || sync 2>/dev/null || true
    if ! mv -f -- "$tmp" "$DEPLOYMENT_ENV_FILE"; then
        rm -f "$tmp"
        fail "deployment.env 原子替换失败" "Could not replace deployment.env atomically." >&2
        return 1
    fi
    unset SAKURA_DB_PASSWORD
    info "已初始化部署状态: $DEPLOYMENT_ENV_FILE (mode=$mode)" "Initialized deployment state at $DEPLOYMENT_ENV_FILE (mode=$mode)."
}

# 原子更新 deployment.env 的 SAKURA_AI_IMAGE：保留其余键值与 0600 权限。
# 与 init_deployment_env 相同的 durability 顺序（tmp -> chmod -> sync -> mv）。
# 用于菜单的手动镜像更新 / stable-development 频道切换；调用方必须先确认
# 没有后台部署 runner 或 updater 活动 job，避免与 daemon 的 atomic write 竞争。
write_deployment_env_image() {
    local new_image="$1" tmp replaced=0 line
    if [[ ! -f "$DEPLOYMENT_ENV_FILE" ]]; then
        fail "缺少部署状态文件: $DEPLOYMENT_ENV_FILE" "Deployment state file is missing: $DEPLOYMENT_ENV_FILE" >&2
        return 1
    fi
    tmp="$DEPLOY_DIR/.deployment.env.image.$$"
    : > "$tmp"
    while IFS= read -r line || [[ -n "$line" ]]; do
        if [[ "$line" == SAKURA_AI_IMAGE=* ]]; then
            printf 'SAKURA_AI_IMAGE=%s\n' "$new_image" >> "$tmp"
            replaced=1
        else
            printf '%s\n' "$line" >> "$tmp"
        fi
    done < "$DEPLOYMENT_ENV_FILE"
    if [[ "$replaced" != "1" ]]; then
        printf 'SAKURA_AI_IMAGE=%s\n' "$new_image" >> "$tmp"
    fi
    if ! chmod 600 "$tmp"; then
        rm -f "$tmp"
        fail "无法将 deployment.env 权限设置为 0600；拒绝写入" "Could not set deployment.env permissions to 0600. Write stopped." >&2
        return 1
    fi
    sync -d "$tmp" 2>/dev/null || sync 2>/dev/null || true
    if ! mv -f -- "$tmp" "$DEPLOYMENT_ENV_FILE"; then
        rm -f "$tmp"
        fail "deployment.env 原子替换失败" "Could not replace deployment.env atomically." >&2
        return 1
    fi
}

# ============================================================
# Independent Agent sandboxd daemon management
# ============================================================
#
# sandboxd is deliberately not a Compose service.  It is a host-controlled
# sidecar container with the sole Docker API mount.  The Web/runner Compose
# services receive only the read-only UDS directory.  These paths, identity
# files, labels and lifecycle functions are separate from the Host Updater
# block below; in particular, the updater group/socket/state are never reused.
SANDBOX_GID="${SANDBOX_GID:-9473}"
SANDBOX_RUNTIME_DIR="${SANDBOX_RUNTIME_DIR:-/run/sakura-ai-sandbox}"
SANDBOX_SOCKET_PATH="$SANDBOX_RUNTIME_DIR/sandboxd.sock"
SANDBOX_STATE_DIR="${SANDBOX_STATE_DIR:-$UPDATER_PROJECT_ROOT/$DEPLOY_DIR/sandbox}"
SANDBOX_CONTAINER_NAME="${SANDBOX_CONTAINER_NAME:-sakura-ai-sandboxd}"
SANDBOX_CONTAINER_ID_FILE="$SANDBOX_STATE_DIR/container.id"
SANDBOX_INSTANCE_ID_FILE="$SANDBOX_STATE_DIR/instance.id"
SANDBOX_IDENTITY_FILE="$SANDBOX_STATE_DIR/container.identity"
SANDBOX_WORKSPACE_ROOT="${SAKURA_SANDBOX_WORKSPACE_ROOT:-$UPDATER_PROJECT_ROOT/.deploy/postgres-workplace}"
export SAKURA_SANDBOX_WORKSPACE_ROOT="$SANDBOX_WORKSPACE_ROOT"
SANDBOX_IMAGE="${SAKURA_SANDBOXD_IMAGE:-ghcr.io/sakura520222/sakura-ai-sandboxd:latest}"
SANDBOX_IMAGE_DIGEST="${SAKURA_SANDBOXD_IMAGE_DIGEST:-}"
SANDBOX_RUNNER_IMAGE="${SAKURA_AGENT_RUNNER_IMAGE:-ghcr.io/sakura520222/sakura-ai-agent-runner:latest}"
SANDBOX_RUNNER_DIGEST="${SAKURA_AGENT_RUNNER_IMAGE_DIGEST:-}"
SANDBOX_CONFIGURED_INSTANCE_ID="${SAKURA_SANDBOX_INSTANCE_ID:-}"
SANDBOX_PROTOCOL_VERSION="2"
SANDBOX_HEALTH_TIMEOUT="${SANDBOX_HEALTH_TIMEOUT:-90}"
SANDBOX_STOP_TIMEOUT="${SANDBOX_STOP_TIMEOUT:-20}"
# Source deployments still use the sandbox by default; this flag only allows
# the source checkout to use a locally tagged runner before CI publishes a
# digest.  Selecting the Backend's ``local`` execution backend remains a
# separate explicit application setting.
SANDBOX_SOURCE_MODE="${SAKURA_SANDBOX_SOURCE_MODE:-1}"
# ``egress`` is a server-owned capability.  The concrete network defaults to
# Docker's built-in bridge so full_access works on a fresh installation without
# an extra ``docker network create`` step.
SANDBOX_EGRESS_NETWORK="${SAKURA_SANDBOX_EGRESS_NETWORK:-bridge}"

sandbox_numeric_gid_is_safe() {
    [[ "$SANDBOX_GID" =~ ^[0-9]+$ ]] || return 1
    [[ "$SANDBOX_GID" != "9472" && "$SANDBOX_GID" -ge 1 && "$SANDBOX_GID" -le 2147483647 ]]
}

sandbox_path_is_absolute() {
    [[ "$1" == /* && "$1" != "/" ]]
}

sandbox_path_has_no_link_components() {
    local path="$1" current="/" part
    sandbox_path_is_absolute "$path" || return 1
    IFS='/' read -ra _sandbox_parts <<< "${path#/}"
    for part in "${_sandbox_parts[@]}"; do
        [[ -n "$part" && "$part" != "." && "$part" != ".." ]] || return 1
        current="$current$part"
        if [[ -L "$current" ]]; then
            return 1
        fi
        [[ "$current" == "/" ]] || current="$current/"
    done
}

sandbox_workspace_root_is_safe() {
    local retired="$UPDATER_PROJECT_ROOT/workplace"
    if [[ "$SANDBOX_WORKSPACE_ROOT" == "$retired" || "$SANDBOX_WORKSPACE_ROOT" == "$retired/"* ]]; then
        fail "此工作区属于旧部署。请为新部署选择独立的空工作区。" +             "This workspace belongs to a retired deployment. Select a separate empty workspace for the new deployment." >&2
        return 1
    fi
    sandbox_path_has_no_link_components "$SANDBOX_WORKSPACE_ROOT" || {
        fail "Agent 工作区必须是无符号链接的绝对宿主路径。" \
             "The Agent workspace must be an absolute host path without symlinks." >&2
        return 1
    }
}

prepare_deployment_storage() {
    local mode="$1" directory
    sandbox_workspace_root_is_safe || return 1
    if [[ ! -d "$SANDBOX_WORKSPACE_ROOT" ]]; then
        install -d -m 0750 -- "$SANDBOX_WORKSPACE_ROOT" || return 1
    fi
    if [[ "$mode" == "source" ]]; then
        for directory in "$UPDATER_PROJECT_ROOT/$SOURCE_LOGS_DIR" "$UPDATER_PROJECT_ROOT/$SOURCE_SKILLS_DIR"; do
            sandbox_path_has_no_link_components "$directory" || {
                fail "拒绝使用含符号链接的源码部署存储路径: $directory" +                     "Refusing a symlinked source deployment storage path: $directory" >&2
                return 1
            }
            if [[ ! -d "$directory" ]]; then
                install -d -m 0750 -- "$directory" || return 1
            fi
        done
    fi
}

sandbox_require_runtime_paths() {
    sandbox_egress_network_is_safe "$SANDBOX_EGRESS_NETWORK" || {
        fail "SAKURA_SANDBOX_EGRESS_NETWORK 不是受支持的管理员网络名" \
             "SAKURA_SANDBOX_EGRESS_NETWORK does not name a supported administrator-configured network." >&2
        return 1
    }
    sandbox_numeric_gid_is_safe || {
        fail "sandboxd GID must be numeric, independent, and not updater GID 9472" >&2
        return 1
    }
    sandbox_path_is_absolute "$SANDBOX_RUNTIME_DIR" || {
        fail "sandboxd runtime directory must be an absolute path" >&2
        return 1
    }
    sandbox_path_has_no_link_components "$SANDBOX_RUNTIME_DIR" || {
        fail "refusing symlinked/reparse sandboxd runtime directory: $SANDBOX_RUNTIME_DIR" >&2
        return 1
    }
    sandbox_path_is_absolute "$SANDBOX_STATE_DIR" || {
        fail "sandboxd state directory must be an absolute path" >&2
        return 1
    }
    sandbox_path_has_no_link_components "$SANDBOX_STATE_DIR" || {
        fail "refusing symlinked/reparse sandboxd state directory: $SANDBOX_STATE_DIR" >&2
        return 1
    }
    sandbox_workspace_root_is_safe
}

sandbox_prepare_directories() {
    sandbox_require_runtime_paths || return 1
    if [[ -e "$SANDBOX_RUNTIME_DIR" && ! -d "$SANDBOX_RUNTIME_DIR" ]]; then
        fail "sandboxd runtime path is not a directory: $SANDBOX_RUNTIME_DIR" >&2
        return 1
    fi
    if [[ -e "$SANDBOX_STATE_DIR" && ! -d "$SANDBOX_STATE_DIR" ]]; then
        fail "sandboxd state path is not a directory: $SANDBOX_STATE_DIR" >&2
        return 1
    fi
    if [[ ! -d "$SANDBOX_RUNTIME_DIR" ]]; then
        install -d -m 0750 "$SANDBOX_RUNTIME_DIR" || return 1
    fi
    if [[ ! -d "$SANDBOX_STATE_DIR" ]]; then
        install -d -m 0700 "$SANDBOX_STATE_DIR" || return 1
    fi
    if [[ ! -d "$SANDBOX_WORKSPACE_ROOT" ]]; then
        install -d -m 0750 "$SANDBOX_WORKSPACE_ROOT" || return 1
    fi
    chmod 0750 "$SANDBOX_RUNTIME_DIR" || return 1
    chmod 0700 "$SANDBOX_STATE_DIR" || return 1
    # Numeric chown works even when the distribution has no name for this
    # dedicated group.  Never fall back to 9472 (Host Updater).
    chown "0:$SANDBOX_GID" "$SANDBOX_RUNTIME_DIR" || return 1
    sandbox_path_has_no_link_components "$SANDBOX_RUNTIME_DIR" || return 1
    sandbox_path_has_no_link_components "$SANDBOX_STATE_DIR" || return 1
    sandbox_path_has_no_link_components "$SANDBOX_WORKSPACE_ROOT" || return 1
}

sandbox_immutable_reference_is_safe() {
    # Registry digest: repository/name@sha256:<64 hex>; source builds may use
    # Docker's local content ID sha256:<64 hex>.  Tags are never accepted.
    [[ "$1" =~ ^([A-Za-z0-9][A-Za-z0-9._/-]{0,254}@)?sha256:[0-9a-f]{64}$ ]]
}

sandbox_registry_digest_is_safe() {
    [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}@sha256:[0-9a-f]{64}$ ]]
}

sandbox_egress_network_is_safe() {
    local network="$1"
    # This is deployment-owned input, not a Docker argv fragment.  ``bridge``
    # is the safe built-in default; named networks are optional administrator
    # choices.  Host networking and namespace/container joins are forbidden.
    if [[ "$network" == "none" || "$network" == "bridge" ]]; then
        return 0
    fi
    [[ "$network" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$ ]] || return 1
    case "${network,,}" in
        host|bridge|container:*|ns:*) return 1 ;;
    esac
}

sandbox_load_deployment_config() {
    if [[ ${SAKURA_SANDBOX_DEPENDENCY_NETWORK+x} ]]; then
        retired_dependency_network_error
        return 1
    fi
    # deployment.env is the durable source of image identity after the first
    # production run.  Explicit environment values seed a new file; once a
    # key exists, loading it here prevents an accidental restart with a
    # different tag/digest pair.
    if [[ ! -f "$DEPLOYMENT_ENV_FILE" ]]; then
        sandbox_egress_network_is_safe "$SANDBOX_EGRESS_NETWORK" || {
            fail "SAKURA_SANDBOX_EGRESS_NETWORK 不是受支持的管理员网络名" \
                 "SAKURA_SANDBOX_EGRESS_NETWORK does not name a supported administrator-configured network." >&2
            return 1
        }
        return 0
    fi
    local line
    while IFS= read -r line || [[ -n "$line" ]]; do
        case "$line" in
            SAKURA_SANDBOXD_IMAGE=*) SANDBOX_IMAGE="${line#SAKURA_SANDBOXD_IMAGE=}" ;;
            SAKURA_SANDBOXD_IMAGE_DIGEST=*) SANDBOX_IMAGE_DIGEST="${line#SAKURA_SANDBOXD_IMAGE_DIGEST=}" ;;
            SAKURA_AGENT_RUNNER_IMAGE=*) SANDBOX_RUNNER_IMAGE="${line#SAKURA_AGENT_RUNNER_IMAGE=}" ;;
            SAKURA_AGENT_RUNNER_IMAGE_DIGEST=*) SANDBOX_RUNNER_DIGEST="${line#SAKURA_AGENT_RUNNER_IMAGE_DIGEST=}" ;;
            SAKURA_SANDBOX_EGRESS_NETWORK=*) SANDBOX_EGRESS_NETWORK="${line#SAKURA_SANDBOX_EGRESS_NETWORK=}" ;;
            SAKURA_SANDBOX_DEPENDENCY_NETWORK=*) retired_dependency_network_error; return 1 ;;
            SAKURA_SANDBOX_WORKSPACE_ROOT=*) SANDBOX_WORKSPACE_ROOT="${line#SAKURA_SANDBOX_WORKSPACE_ROOT=}" ;;
            SAKURA_SANDBOX_INSTANCE_ID=*) SANDBOX_CONFIGURED_INSTANCE_ID="${line#SAKURA_SANDBOX_INSTANCE_ID=}" ;;
        esac
    done < "$DEPLOYMENT_ENV_FILE"
    sandbox_egress_network_is_safe "$SANDBOX_EGRESS_NETWORK" || {
        fail "deployment.env 中的 SAKURA_SANDBOX_EGRESS_NETWORK 不是受支持的管理员网络名" \
             "SAKURA_SANDBOX_EGRESS_NETWORK in deployment.env does not name a supported administrator-configured network." >&2
        return 1
    }
}

sandbox_latest_stable_version() {
    local release_json=""
    command -v curl >/dev/null 2>&1 || {
        fail "curl is required to resolve the latest stable Release" >&2
        return 1
    }
    command -v python3 >/dev/null 2>&1 || {
        fail "python3 is required to validate the latest stable Release" >&2
        return 1
    }
    release_json=$(curl --silent --show-error --fail --location \
        --connect-timeout 5 --max-time 20 \
        -H 'Accept: application/vnd.github+json' \
        -H 'X-GitHub-Api-Version: 2022-11-28' \
        "https://api.github.com/repos/Sakura520222/Sakura-AI/releases/latest") || {
        fail "unable to resolve the latest stable Sakura AI Release" >&2
        return 1
    }
    python3 - "$release_json" <<'PY'
import json
import re
import sys

try:
    release = json.loads(sys.argv[1])
    tag = release.get("tag_name")
    if release.get("draft") or release.get("prerelease"):
        raise ValueError("latest Release is draft or prerelease")
    if not isinstance(tag, str) or not re.fullmatch(
        r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", tag
    ):
        raise ValueError("latest Release tag is not a strict stable version")
except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
    print(str(exc), file=sys.stderr)
    raise SystemExit(1)
print(tag.removeprefix("v"))
PY
}

sandbox_release_version_from_reference() {
    local image="$1"
    # A fresh production deployment starts with the moving Web ``:latest``
    # alias. Resolve it through the official stable Release API before any
    # sandbox image is selected; never pair :latest with an independently
    # resolved sandbox head. A latest reference may carry its digest because
    # it is still an alias that must be resolved to the stable Release.
    if [[ "$image" =~ ^ghcr\.io/sakura520222/sakura-ai:latest(@sha256:[0-9a-f]{64})?$ ]]; then
        sandbox_latest_stable_version
        return $?
    fi
    # Persisted Web identities are accepted only when they identify the
    # official repository, an exact stable ``vX.Y.Z`` tag, and a complete
    # manifest digest. Splitting a Docker reference at the first colon is
    # unsafe (the digest itself contains a colon), so match the full grammar
    # in one expression instead.
    if [[ "$image" =~ ^ghcr\.io/sakura520222/sakura-ai:v((0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))@sha256:[0-9a-f]{64}$ ]]; then
        printf '%s\n' "${BASH_REMATCH[1]}"
        return 0
    fi
    # An explicit release marker is already a version, not a Docker tag.
    if [[ "$image" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
        printf '%s\n' "$image"
        return 0
    fi
    fail "cannot resolve a strict official Web release reference for sandbox manifest: $image" >&2
    return 1
}

sandbox_release_version() {
    local image="${SAKURA_SANDBOX_RELEASE_VERSION:-}" line marker="" web_image=""
    if [[ -z "$image" && -f "$DEPLOYMENT_ENV_FILE" ]]; then
        while IFS= read -r line || [[ -n "$line" ]]; do
            if [[ "$line" == SAKURA_SANDBOX_RELEASE_VERSION=* && -z "$marker" ]]; then
                marker="${line#SAKURA_SANDBOX_RELEASE_VERSION=}"
            elif [[ "$line" == SAKURA_AI_IMAGE=* && -z "$web_image" ]]; then
                web_image="${line#SAKURA_AI_IMAGE=}"
            fi
        done < "$DEPLOYMENT_ENV_FILE"
        # The Web image is the authoritative deployment identity. The release
        # marker is only a compatibility fallback for older state files that
        # have no Web image entry; never let a stale marker hide a changed Web
        # reference.
        image="${web_image:-$marker}"
    fi
    [[ -n "$image" ]] || {
        fail "cannot resolve a strict official Web release reference for sandbox manifest" >&2
        return 1
    }
    sandbox_release_version_from_reference "$image"
}

sandbox_fetch_release_digests() {
    local version release_url release_json asset_url manifest refs
    version=$(sandbox_release_version) || return 1
    command -v curl >/dev/null 2>&1 || {
        fail "curl is required to fetch the signed release sandbox manifest" >&2
        return 1
    }
    command -v python3 >/dev/null 2>&1 || {
        fail "python3 is required to validate the release sandbox manifest" >&2
        return 1
    }
    release_url="https://api.github.com/repos/Sakura520222/Sakura-AI/releases/tags/v$version"
    release_json=$(curl --silent --show-error --fail --location \
        --connect-timeout 5 --max-time 20 \
        -H 'Accept: application/vnd.github+json' \
        -H 'X-GitHub-Api-Version: 2022-11-28' \
        "$release_url") || {
        fail "unable to fetch stable release metadata for sandbox digest" >&2
        return 1
    }
    asset_url=$(python3 - "$release_json" <<'PY'
import json
import sys

try:
    release = json.loads(sys.argv[1])
    if release.get("draft") or release.get("prerelease"):
        raise ValueError("release is draft or prerelease")
    assets = release["assets"]
    matches = [
        item
        for item in assets
        if isinstance(item, dict)
        and item.get("name") == "agent-sandbox-manifest.json"
    ]
    if len(matches) != 1:
        raise ValueError("sandbox manifest asset is missing or ambiguous")
    url = matches[0].get("browser_download_url") or matches[0].get("url")
    if not isinstance(url, str) or not (
        url.startswith("https://github.com/Sakura520222/Sakura-AI/releases/download/")
        or url.startswith(
            "https://api.github.com/repos/Sakura520222/Sakura-AI/releases/assets/"
        )
    ):
        raise ValueError("sandbox manifest asset URL is not HTTPS")
except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
    print(str(exc), file=sys.stderr)
    raise SystemExit(1)
print(url)
PY
    ) || {
        fail "stable release has no safe agent-sandbox-manifest.json asset" >&2
        return 1
    }
    manifest=$(curl --silent --show-error --fail --location \
        --connect-timeout 5 --max-time 20 \
        "$asset_url") || {
        fail "unable to download agent-sandbox-manifest.json" >&2
        return 1
    }
    refs=$(python3 - "$manifest" "$version" <<'PY'
import json
import re
import sys

digest = r"(?:[A-Za-z0-9][A-Za-z0-9._/-]{0,254})@sha256:[0-9a-f]{64}"
try:
    payload = json.loads(sys.argv[1])
    version = sys.argv[2]
    required = {"schema_version", "manifest", "version", "channel", "sandboxd_image", "runner_image"}
    if set(payload) != required:
        raise ValueError("sandbox manifest keys are not exact")
    if payload["schema_version"] != 1 or payload["manifest"] != "agent-sandbox":
        raise ValueError("sandbox manifest schema identity is invalid")
    if payload["version"] != version or payload["channel"] != "stable":
        raise ValueError("sandbox manifest release identity is invalid")
    sandboxd = payload["sandboxd_image"]
    runner = payload["runner_image"]
    if (
        not isinstance(sandboxd, str)
        or not re.fullmatch(digest, sandboxd)
        or not sandboxd.startswith("ghcr.io/sakura520222/sakura-ai-sandboxd@sha256:")
    ):
        raise ValueError("sandboxd image digest is invalid")
    if (
        not isinstance(runner, str)
        or not re.fullmatch(digest, runner)
        or not runner.startswith("ghcr.io/sakura520222/sakura-ai-agent-runner@sha256:")
    ):
        raise ValueError("runner image digest is invalid")
except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
    print(str(exc), file=sys.stderr)
    raise SystemExit(1)
print(sandboxd)
print(runner)
PY
    ) || {
        fail "agent-sandbox-manifest.json failed strict digest validation" >&2
        return 1
    }
    local -a values=()
    mapfile -t values <<< "$refs"
    [[ "${#values[@]}" -eq 2 ]] || {
        fail "agent-sandbox-manifest.json did not contain exactly two digests" >&2
        return 1
    }
    printf '%s\n%s\n' "${values[0]}" "${values[1]}"
}

sandbox_pull_image() {
    local component="$1" reference="$2" actual_digest=""
    info "拉取 ${component} 镜像: $reference" "Pulling ${component} image $reference."
    if ! docker_pull_native_progress "$reference"; then
        fail "无法拉取 ${component} 镜像: $reference" "Could not pull ${component} image $reference." >&2
        fail "恢复：检查 Docker daemon、GHCR 登录状态和网络后重试；未启动 Web 或 sandboxd" \
             "Check the Docker daemon, GHCR authentication and your network connection, then retry. Web and sandboxd have not started." >&2
        return 1
    fi
    if ! docker image inspect "$reference" >/dev/null 2>&1; then
        fail "拉取后的 ${component} 镜像无法通过 docker image inspect 验证: $reference" \
             "Could not verify the pulled ${component} image with docker image inspect: $reference" >&2
        return 1
    fi
    if sandbox_registry_digest_is_safe "$reference"; then
        # RepoDigests 校验必须查完整 digest 引用：裸 repository 会被 Docker 解析为
        # 隐式 :latest tag，按 digest 拉取的镜像在该 tag 下不可见（No such image）。
        actual_digest=$(image_digest_of "$reference" 2>/dev/null || true)
        if [[ "$actual_digest" != "${reference##*@}" ]]; then
            fail "拉取后的 ${component} RepoDigests 与请求的 immutable ref 不一致: $reference" \
                 "The ${component} image's RepoDigests do not match the requested immutable reference: $reference" >&2
            return 1
        fi
    fi
}

sandbox_pin_latest_web_image() {
    local persisted="" version="" web_image="" web_digest=""
    PRODUCTION_WEB_IMAGE=""
    PRODUCTION_WEB_DIGEST=""
    [[ -f "$DEPLOYMENT_ENV_FILE" ]] || return 0
    persisted=$(grep -E '^SAKURA_AI_IMAGE=' "$DEPLOYMENT_ENV_FILE" | tail -n 1 | cut -d= -f2- || true)
    if [[ ! "$persisted" =~ ^ghcr\.io/sakura520222/sakura-ai:latest(@sha256:[0-9a-f]{64})?$ ]]; then
        return 0
    fi
    version=$(sandbox_release_version) || return 1
    web_image="ghcr.io/sakura520222/sakura-ai:v${version}"
    sandbox_pull_image "Web" "$web_image" || return 1
    if ! web_digest=$(image_digest_of "$web_image" 2>/dev/null); then
        fail "无法解析稳定 Web 镜像 digest: $web_image" "Could not resolve the stable Web image digest for $web_image." >&2
        fail "恢复：确认 docker image inspect 能返回 GHCR RepoDigests 后重试" \
             "Check that docker image inspect returns GHCR RepoDigests and retry." >&2
        return 1
    fi
    if [[ ! "$web_digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        fail "稳定 Web 镜像 digest 无效: $web_digest" "Invalid stable Web image digest: $web_digest" >&2
        return 1
    fi
    if [[ -n "${PRODUCTION_STABLE_MANIFEST_DIGEST:-}" && "$web_digest" != "$PRODUCTION_STABLE_MANIFEST_DIGEST" ]]; then
        fail "拉取的稳定 Web 镜像 digest 与已验证的 stable manifest 不一致；拒绝 pin" \
             "The downloaded stable Web digest differs from the verified stable manifest. Pinning stopped." >&2
        return 1
    fi
    PRODUCTION_WEB_IMAGE="${web_image}@${web_digest}"
    PRODUCTION_WEB_DIGEST="$web_digest"
    info "已将 Web :latest 解析为同一稳定 Release: ${web_image}@${web_digest}" \
         "Resolved Web :latest to the stable release ${web_image}@${web_digest}."
}

sandbox_ensure_production_digests() {
    local existing_daemon="$SANDBOX_IMAGE_DIGEST" existing_runner="$SANDBOX_RUNNER_DIGEST"
    # development 部署（显式频道或按持久化 Web 引用推断）：没有 stable Release
    # manifest 可比对，已 pin 的完整镜像对直接沿用，绝不被 stable manifest 覆盖。
    local deploy_channel="${SAKURA_DEPLOY_CHANNEL:-}"
    if [[ -z "$deploy_channel" ]]; then
        deploy_channel=$(image_channel_of \
            "$(read_deployment_value "SAKURA_AI_IMAGE" "$DEPLOYMENT_ENV_FILE" 2>/dev/null || true)")
    fi
    if [[ "$deploy_channel" == "development" && -n "$existing_daemon" && -n "$existing_runner" ]] \
        && sandbox_registry_digest_is_safe "$existing_daemon" \
        && sandbox_registry_digest_is_safe "$existing_runner"; then
        info "development 频道：沿用已 pin 的 sandboxd/runner 镜像对" "Development channel is using the pinned sandboxd and runner images."
        return 0
    fi
    if [[ -n "$existing_daemon" || -n "$existing_runner" ]]; then
        if [[ -n "$existing_daemon" ]] && ! sandbox_registry_digest_is_safe "$existing_daemon"; then
            fail "SAKURA_SANDBOXD_IMAGE_DIGEST is not a complete immutable reference" >&2
            return 1
        fi
        if [[ -n "$existing_runner" ]] && ! sandbox_registry_digest_is_safe "$existing_runner"; then
            fail "SAKURA_AGENT_RUNNER_IMAGE_DIGEST is not a complete immutable reference" >&2
            return 1
        fi
    fi
    if [[ -n "$existing_daemon" && -n "$existing_runner" ]] && \
        ! current_release_probe=$(sandbox_release_version 2>/dev/null); then
        # Explicit complete immutable references are sufficient for a source
        # or isolated sandbox invocation that has no Web release identity.
        # Once a deployment has a Web/release marker, however, an unresolved
        # marker must fail closed instead of silently retaining an old pair.
        local release_identity_present=0 release_line
        [[ -n "${SAKURA_SANDBOX_RELEASE_VERSION:-}" ]] && release_identity_present=1
        if [[ -f "$DEPLOYMENT_ENV_FILE" ]]; then
            while IFS= read -r release_line || [[ -n "$release_line" ]]; do
                case "$release_line" in
                    SAKURA_AI_IMAGE=|SAKURA_SANDBOX_RELEASE_VERSION=) ;;
                    SAKURA_AI_IMAGE=*|SAKURA_SANDBOX_RELEASE_VERSION=*)
                        release_identity_present=1
                        ;;
                esac
            done < "$DEPLOYMENT_ENV_FILE"
        fi
        if [[ "$release_identity_present" -eq 1 ]]; then
            fail "无法解析已配置 Web/release 的稳定版本；拒绝沿用旧 sandbox 镜像对" \
                 "Could not resolve the stable version of the configured Web image or release. Reusing the old sandbox images was refused." >&2
            fail "恢复：确认 GitHub Release 与 deployment.env 后重试；未启动 sandboxd" \
                 "Check the GitHub Release and deployment.env, then retry. sandboxd has not started." >&2
            return 1
        fi
        return 0
    fi
    local refs
    refs=$(sandbox_fetch_release_digests) || return 1
    local fetched_daemon fetched_runner
    fetched_daemon=$(sed -n '1p' <<< "$refs")
    fetched_runner=$(sed -n '2p' <<< "$refs")
    # Always compare against the Web release currently persisted in
    # deployment.env.  This closes the old-digest retention gap after an
    # updater Web upgrade; a direct manual start also converges stale pairs.
    # A mismatch within the same explicitly persisted release is treated as
    # tampering and remains fail-closed.
    local persisted_release=""
    if [[ -f "$DEPLOYMENT_ENV_FILE" ]]; then
        persisted_release="$(grep -E '^SAKURA_SANDBOX_RELEASE_VERSION=' "$DEPLOYMENT_ENV_FILE" | tail -n 1 | cut -d= -f2- || true)"
    fi
    local current_release
    current_release=$(sandbox_release_version) || return 1
    if [[ "$persisted_release" == "$current_release" ]]; then
        [[ -z "$existing_daemon" || "$existing_daemon" == "$fetched_daemon" ]] || {
            fail "configured sandboxd digest disagrees with the same-release manifest" >&2
            return 1
        }
        [[ -z "$existing_runner" || "$existing_runner" == "$fetched_runner" ]] || {
            fail "configured runner digest disagrees with the same-release manifest" >&2
            return 1
        }
    fi
    SANDBOX_IMAGE_DIGEST="$fetched_daemon"
    SANDBOX_RUNNER_DIGEST="$fetched_runner"
    SANDBOX_IMAGE="${SANDBOX_IMAGE_DIGEST%@*}"
    SANDBOX_RUNNER_IMAGE="${SANDBOX_RUNNER_DIGEST%@*}"
    PRODUCTION_SANDBOX_RELEASE_VERSION="$current_release"
}

sandbox_persist_runtime_identity() {
    [[ -f "$DEPLOYMENT_ENV_FILE" ]] || return 0
    [[ -n "$SANDBOX_IMAGE_DIGEST" && -n "$SANDBOX_RUNNER_DIGEST" ]] || return 1
    local -a state_keys=(
        "SAKURA_SANDBOXD_IMAGE=$SANDBOX_IMAGE"
        "SAKURA_SANDBOXD_IMAGE_DIGEST=$SANDBOX_IMAGE_DIGEST"
        "SAKURA_AGENT_RUNNER_IMAGE=$SANDBOX_RUNNER_IMAGE"
        "SAKURA_AGENT_RUNNER_IMAGE_DIGEST=$SANDBOX_RUNNER_DIGEST"
        "SAKURA_SANDBOX_EGRESS_NETWORK=$SANDBOX_EGRESS_NETWORK"
    )
    if [[ "${SAKURA_DEPLOY_CHANNEL:-}" != "development" ]]; then
        # stable 部署记录 Release 版本标记；development 无 Release，写入 stable
        # 值会污染频道语义（同 release 比较与恢复逻辑均按 stable 解释）。
        state_keys+=("SAKURA_SANDBOX_RELEASE_VERSION=$(sandbox_release_version 2>/dev/null || true)")
    fi
    state_keys+=(
        "SAKURA_SANDBOX_WORKSPACE_ROOT=$SANDBOX_WORKSPACE_ROOT"
        "SAKURA_SANDBOX_INSTANCE_ID=$SANDBOX_CONFIGURED_INSTANCE_ID"
    )
    if [[ -n "${PRODUCTION_WEB_IMAGE:-}" ]]; then
        state_keys+=("SAKURA_AI_IMAGE=$PRODUCTION_WEB_IMAGE")
    fi
    write_deployment_env_keys "${state_keys[@]}"
}

sandbox_validate_configured_instance_id() {
    [[ -z "$SANDBOX_CONFIGURED_INSTANCE_ID" || "$SANDBOX_CONFIGURED_INSTANCE_ID" =~ ^sandbox-[a-z0-9-]{8,55}$ ]]
}

sandbox_recover_missing_state_instance() {
    # With state files gone, recover at most one container carrying the exact
    # daemon labels and fixed name.  No substring/map matching is used: the
    # JSON object and every label are compared structurally by Python.
    local ids id payload instance
    ids=$(docker ps -aq --no-trunc --filter "name=^/${SANDBOX_CONTAINER_NAME}$" 2>/dev/null || true)
    [[ -n "$ids" ]] || return 1
    instance=""
    local matched=0 recovered_instance=""
    while IFS= read -r id; do
        [[ "$id" =~ ^[A-Fa-f0-9]{12,128}$ ]] || continue
        payload=$(docker inspect --type container --format '{{json .}}' "$id" 2>/dev/null) || continue
        if instance=$(python3 - "$payload" "$SANDBOX_CONTAINER_NAME" "$SANDBOX_PROTOCOL_VERSION" <<'PY'
import json
import re
import sys

try:
    obj = json.loads(sys.argv[1])
    labels = obj["Config"]["Labels"]
    name = obj["Name"]
    service = labels["ai.sakura.managed-by"]
    instance = labels["ai.sakura.instance-id"]
    protocol = labels["ai.sakura.protocol-version"]
except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
    raise SystemExit(1)
if (
    name != "/" + sys.argv[2]
    # ``sandboxd`` is the legacy controller label.  Accept it only for
    # recovery so the next lifecycle pass can replace the old container with
    # the distinct controller label; runner containers never use this fixed
    # controller name.
    or service not in {"sandboxd-daemon", "sandboxd"}
    or protocol != sys.argv[3]
    or not isinstance(instance, str)
    or not re.fullmatch(r"sandbox-[a-z0-9-]{8,55}", instance)
):
    raise SystemExit(1)
print(instance)
PY
        ); then
            if [[ -n "$SANDBOX_CONFIGURED_INSTANCE_ID" && "$instance" != "$SANDBOX_CONFIGURED_INSTANCE_ID" ]]; then
                continue
            fi
            matched=$((matched + 1))
            recovered_instance="$instance"
        fi
    done <<< "$ids"
    [[ "$matched" -eq 1 && -n "${recovered_instance:-}" ]] || return 1
    printf '%s\n' "$recovered_instance"
}

sandbox_instance_id() {
    local value=""
    if [[ -f "$SANDBOX_INSTANCE_ID_FILE" ]]; then
        IFS= read -r value < "$SANDBOX_INSTANCE_ID_FILE" || value=""
    fi
    if [[ "$value" =~ ^sandbox-[a-z0-9-]{8,55}$ ]]; then
        SANDBOX_CONFIGURED_INSTANCE_ID="$value"
        printf '%s\n' "$value"
        return 0
    fi
    sandbox_validate_configured_instance_id || {
        fail "SAKURA_SANDBOX_INSTANCE_ID is invalid" >&2
        return 1
    }
    if [[ -n "$SANDBOX_CONFIGURED_INSTANCE_ID" ]]; then
        value="$SANDBOX_CONFIGURED_INSTANCE_ID"
    elif value=$(sandbox_recover_missing_state_instance 2>/dev/null); then
        :
    fi
    if [[ -n "$value" ]]; then
        local recovered_tmp="$SANDBOX_INSTANCE_ID_FILE.tmp.$$"
        printf '%s\n' "$value" > "$recovered_tmp" || { rm -f -- "$recovered_tmp"; return 1; }
        chmod 0600 "$recovered_tmp" || { rm -f -- "$recovered_tmp"; return 1; }
        mv -f -- "$recovered_tmp" "$SANDBOX_INSTANCE_ID_FILE" || { rm -f -- "$recovered_tmp"; return 1; }
        SANDBOX_CONFIGURED_INSTANCE_ID="$value"
        printf '%s\n' "$value"
        return 0
    fi
    if command -v openssl >/dev/null 2>&1; then
        if ! value=$(openssl rand -hex 16) || [[ ! "$value" =~ ^[a-f0-9]{32}$ ]]; then
            warn "openssl instance id generation failed; trying python3" >&2
            value=""
        else
            value="sandbox-$value"
        fi
    fi
    if [[ -z "$value" ]] && command -v python3 >/dev/null 2>&1; then
        if value=$(python3 -c 'import secrets; print(secrets.token_hex(16))'); then
            value="sandbox-$value"
        else
            value=""
        fi
    fi
    [[ "$value" =~ ^sandbox-[a-z0-9-]{8,55}$ ]] || {
        fail "cannot create stable sandboxd instance id" >&2
        return 1
    }
    local tmp="$SANDBOX_INSTANCE_ID_FILE.tmp.$$"
    printf '%s\n' "$value" > "$tmp" || { rm -f -- "$tmp"; return 1; }
    chmod 0600 "$tmp" || { rm -f -- "$tmp"; return 1; }
    mv -f -- "$tmp" "$SANDBOX_INSTANCE_ID_FILE" || { rm -f -- "$tmp"; return 1; }
    SANDBOX_CONFIGURED_INSTANCE_ID="$value"
    printf '%s\n' "$value"
}

sandbox_read_container_id() {
    local value=""
    [[ -f "$SANDBOX_CONTAINER_ID_FILE" ]] || return 1
    IFS= read -r value < "$SANDBOX_CONTAINER_ID_FILE" || return 1
    [[ "$value" =~ ^[A-Fa-f0-9]{12,128}$ ]] || return 1
    printf '%s\n' "$value"
}

sandbox_container_inspect() {
    local id="$1"
    docker inspect --type container "$id" 2>/dev/null
}

sandbox_container_owned() {
    local id="$1" instance="$2" payload
    [[ "$id" != *$'\n'* && "$id" != *$'\r'* ]] || return 1
    [[ "$instance" =~ ^sandbox-[a-z0-9-]{8,55}$ ]] || return 1
    payload=$(docker inspect --type container --format '{{json .}}' "$id" 2>/dev/null) || return 1
    python3 - "$payload" "$SANDBOX_CONTAINER_NAME" "$instance" "$SANDBOX_PROTOCOL_VERSION" <<'PY'
import json
import re
import sys

try:
    obj = json.loads(sys.argv[1])
    labels = obj["Config"]["Labels"]
except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
    raise SystemExit(1)
if not isinstance(labels, dict):
    raise SystemExit(1)
if (
    obj.get("Name") != "/" + sys.argv[2]
    # Accept the legacy controller label for one safe migration pass.  The
    # exact fixed container name, instance and protocol checks still prevent
    # an Agent runner from being treated as the controller.
    or labels.get("ai.sakura.managed-by") not in {"sandboxd-daemon", "sandboxd"}
    or labels.get("ai.sakura.instance-id") != sys.argv[3]
    or labels.get("ai.sakura.protocol-version") != sys.argv[4]
    or not re.fullmatch(r"sandbox-[a-z0-9-]{8,55}", str(labels.get("ai.sakura.instance-id", "")))
):
    raise SystemExit(1)
PY
}

# Uninstall recovery is intentionally a little broader than normal lifecycle
# ownership: a canonical-directory migration can preserve a controller whose
# instance id came from the previous install root.  The exact fixed name,
# daemon-only service label, protocol and a syntactically valid instance label
# still prove that this is a Sakura sandboxd controller.  Start/stop/health
# paths continue to require the current instance id via
# ``sandbox_container_owned``.
sandbox_container_has_controller_identity() {
    local id="$1" payload
    [[ "$id" =~ ^[A-Fa-f0-9]{12,128}$ ]] || return 1
    payload=$(docker inspect --type container --format '{{json .}}' "$id" 2>/dev/null) || return 1
    python3 - "$payload" "$SANDBOX_CONTAINER_NAME" "$SANDBOX_PROTOCOL_VERSION" <<'PY'
import json
import re
import sys

try:
    obj = json.loads(sys.argv[1])
    labels = obj["Config"]["Labels"]
except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
    raise SystemExit(1)
if not isinstance(labels, dict):
    raise SystemExit(1)
if (
    obj.get("Name") != "/" + sys.argv[2]
    or labels.get("ai.sakura.managed-by") not in {"sandboxd-daemon", "sandboxd"}
    or labels.get("ai.sakura.protocol-version") != sys.argv[3]
    or not re.fullmatch(r"sandbox-[a-z0-9-]{8,55}", str(labels.get("ai.sakura.instance-id", "")))
):
    raise SystemExit(1)
PY
}

sandbox_container_matches_expected() {
    local id="$1" instance="$2" image_ref="$3" runner_ref="$4" payload
    [[ "$id" =~ ^[A-Fa-f0-9]{12,128}$ ]] || return 1
    payload=$(docker inspect --type container --format '{{json .}}' "$id" 2>/dev/null) || return 1
    python3 - "$payload" "$SANDBOX_CONTAINER_NAME" "$instance" "$SANDBOX_PROTOCOL_VERSION" "$image_ref" "$runner_ref" "$SANDBOX_WORKSPACE_ROOT" "$SANDBOX_EGRESS_NETWORK" <<'PY'
import json
import re
import sys

try:
    obj = json.loads(sys.argv[1])
    labels = obj["Config"]["Labels"]
    image_ref = obj["Config"]["Image"]
    image_id = obj["Image"]
except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
    raise SystemExit(1)
if not isinstance(labels, dict):
    raise SystemExit(1)
expected = {
    # The controller must not share the runner service label
    # ``ai.sakura.managed-by=sandboxd``.  Otherwise sandboxd's orphan recovery
    # discovers itself and rejects its missing request/workspace labels.
    "ai.sakura.managed-by": "sandboxd-daemon",
    "ai.sakura.instance-id": sys.argv[3],
    "ai.sakura.protocol-version": sys.argv[4],
    "ai.sakura.runner-image-digest": sys.argv[6],
    "ai.sakura.workspace-root": sys.argv[7],
    "ai.sakura.egress-network": sys.argv[8],
}
if obj.get("Name") != "/" + sys.argv[2] or any(labels.get(k) != v for k, v in expected.items()):
    raise SystemExit(1)
if not re.fullmatch(r"sandbox-[a-z0-9-]{8,55}", str(labels.get("ai.sakura.instance-id", ""))):
    raise SystemExit(1)
# ``Config.Image`` is the immutable ref supplied to docker run.  The daemon
# also records ``Image``; require it to be a content ID so a mocked/changed
# container cannot pass by tag-only comparison.
if image_ref != sys.argv[5] or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(image_id)):
    raise SystemExit(1)
PY
}

sandbox_container_id_from_name() {
    local instance="$1" id="" found=0 listing
    listing=$(docker ps -aq --no-trunc --filter "name=^/${SANDBOX_CONTAINER_NAME}$" 2>/dev/null) || return 1
    [[ -n "$listing" ]] || return 1
    while IFS= read -r id || [[ -n "$id" ]]; do
        # This listing is used for recovery before a trusted container ID is
        # available.  Any non-empty row must be a full Docker hex ID; do not
        # filter malformed output and accidentally release/reuse state.
        [[ "$id" =~ ^[A-Fa-f0-9]{12,128}$ ]] || return 1
        if sandbox_container_owned "$id" "$instance"; then
            printf '%s\n' "$id"
            found=$((found + 1))
        fi
    done <<< "$listing"
    [[ "$found" -eq 1 ]]
}

sandbox_write_identity() {
    local id="$1" instance="$2" tmp="$SANDBOX_IDENTITY_FILE.tmp.$$"
    printf '%s\n%s\n%s\n' "$id" "$instance" "$SANDBOX_CONTAINER_NAME" > "$tmp" || {
        rm -f -- "$tmp"
        return 1
    }
    chmod 0600 "$tmp" || { rm -f -- "$tmp"; return 1; }
    mv -f -- "$tmp" "$SANDBOX_IDENTITY_FILE" || { rm -f -- "$tmp"; return 1; }
    printf '%s\n' "$id" > "$SANDBOX_CONTAINER_ID_FILE" || return 1
    chmod 0600 "$SANDBOX_CONTAINER_ID_FILE"
}

sandbox_identity_matches() {
    local id instance
    instance=$(sandbox_instance_id) || return 1
    id=$(sandbox_read_container_id) || return 1
    sandbox_container_owned "$id" "$instance" || return 1
    docker inspect --type container --format '{{.State.Running}}' "$id" 2>/dev/null | grep -qx true
}

sandbox_health_payload() {
    [[ -S "$SANDBOX_SOCKET_PATH" ]] || return 1
    curl --silent --show-error --connect-timeout 2 --max-time 5 \
        --unix-socket "$SANDBOX_SOCKET_PATH" \
        -H 'Accept: application/json' \
        http://localhost/v1/health 2>/dev/null
}

sandbox_health_ready() {
    local payload instance expected_digest workspace_root expected_profiles expected_network_capability container_id
    payload=$(sandbox_health_payload) || return 1
    instance=$(sandbox_instance_id) || return 1
    container_id=$(sandbox_read_container_id 2>/dev/null) || return 1
    # Health is necessary but not sufficient: the UDS can be served by an old
    # container after its server-owned egress capability has drifted. Recheck
    # the structured Docker identity on every readiness probe.
    sandbox_container_matches_expected \
        "$container_id" "$instance" "$SANDBOX_IMAGE_DIGEST" "$SANDBOX_RUNNER_DIGEST" || return 1
    expected_digest="$SANDBOX_RUNNER_DIGEST"
    workspace_root="$SANDBOX_WORKSPACE_ROOT"
    expected_profiles="agent,dependency,read_only"
    expected_network_capability="egress"
    [[ "$SANDBOX_EGRESS_NETWORK" == "none" ]] && expected_network_capability="none"
    python3 - "$payload" "$instance" "$expected_digest" "$workspace_root" "$expected_profiles" "$expected_network_capability" <<'PY'
import json
import sys

try:
    payload = json.loads(sys.argv[1])
    data = payload["data"]
    expected_instance = sys.argv[2]
    expected_digest = sys.argv[3]
    expected_workspace = sys.argv[4]
    expected_profiles = set(sys.argv[5].split(","))
    expected_network_capability = sys.argv[6]
except (KeyError, IndexError, TypeError, ValueError):
    raise SystemExit(1)

if set(payload) != {"protocol_version", "sandboxd_version", "data"}:
    raise SystemExit(1)
if payload.get("protocol_version") != 2 or not isinstance(payload.get("sandboxd_version"), str):
    raise SystemExit(1)
required = {
    "ready",
    "runtime",
    "profiles",
    "instance_id",
    "egress_capability",
    "workspace_root",
    "runner_image_digest",
}
if not isinstance(data, dict) or set(data) != required:
    raise SystemExit(1)
if data.get("ready") is not True or data.get("runtime") != "docker":
    raise SystemExit(1)
if set(data.get("profiles", [])) != expected_profiles:
    raise SystemExit(1)
if data.get("instance_id") != expected_instance:
    raise SystemExit(1)
if data.get("workspace_root") != expected_workspace:
    raise SystemExit(1)
if data.get("egress_capability") != expected_network_capability:
    raise SystemExit(1)
if not expected_digest or data.get("runner_image_digest") != expected_digest:
    raise SystemExit(1)
raise SystemExit(0)
PY
}

sandbox_remove_stale_socket() {
    if [[ -S "$SANDBOX_SOCKET_PATH" ]]; then
        if sandbox_health_payload >/dev/null 2>&1; then
            fail "sandboxd UDS listener is live; refusing to replace its socket" >&2
            return 1
        fi
        rm -f -- "$SANDBOX_SOCKET_PATH" || return 1
    elif [[ -e "$SANDBOX_SOCKET_PATH" || -L "$SANDBOX_SOCKET_PATH" ]]; then
        fail "refusing to remove non-socket or symlinked sandboxd path" >&2
        return 1
    fi
}

sandbox_wait_ready() {
    local elapsed=0
    while [[ "$elapsed" -lt "$SANDBOX_HEALTH_TIMEOUT" ]]; do
        if sandbox_identity_matches && sandbox_health_ready; then
            return 0
        fi
        sleep 1
        elapsed=$((elapsed + 1))
    done
    fail "sandboxd did not become healthy within ${SANDBOX_HEALTH_TIMEOUT}s" >&2
    return 1
}

sandbox_runner_reference() {
    [[ -n "$SANDBOX_RUNNER_DIGEST" ]] && sandbox_immutable_reference_is_safe "$SANDBOX_RUNNER_DIGEST" || {
        fail "SAKURA_AGENT_RUNNER_IMAGE_DIGEST must be an immutable sha256 reference (registry digest or local image ID)" >&2
        return 1
    }
    printf '%s\n' "$SANDBOX_RUNNER_DIGEST"
}

sandbox_ensure_egress_network_exists() {
    case "$SANDBOX_EGRESS_NETWORK" in
        none|bridge)
            return 0
            ;;
    esac
    docker network inspect "$SANDBOX_EGRESS_NETWORK" >/dev/null 2>&1 || {
        fail "configured sandbox egress network does not exist: $SANDBOX_EGRESS_NETWORK" >&2
        fail "恢复：由管理员创建该 Docker network 后重试；start.sh 不会自动创建或替换它" \
             "Create this Docker network as an administrator and retry. start.sh does not manage this network." >&2
        return 1
    }
}

sandbox_daemon_reference() {
    [[ -n "$SANDBOX_IMAGE_DIGEST" ]] && sandbox_immutable_reference_is_safe "$SANDBOX_IMAGE_DIGEST" || {
        fail "SAKURA_SANDBOXD_IMAGE_DIGEST must be an immutable sha256 reference (registry digest or local image ID)" >&2
        return 1
    }
    printf '%s\n' "$SANDBOX_IMAGE_DIGEST"
}

sandbox_pull_or_build_images() {
    local prod="$1" runner_ref daemon_ref
    sandbox_load_deployment_config || return 1
    if [[ "$prod" == "true" ]]; then
        if [[ -z "${PRODUCTION_WEB_IMAGE:-}" ]]; then
            sandbox_pin_latest_web_image || return 1
        fi
        sandbox_ensure_production_digests || return 1
        sandbox_registry_digest_is_safe "$SANDBOX_IMAGE_DIGEST" || {
            fail "production sandbox requires SAKURA_SANDBOXD_IMAGE_DIGEST=NAME@sha256:<64>" >&2
            return 1
        }
        sandbox_registry_digest_is_safe "$SANDBOX_RUNNER_DIGEST" || {
            fail "production sandbox requires SAKURA_AGENT_RUNNER_IMAGE_DIGEST=NAME@sha256:<64>" >&2
            return 1
        }
        daemon_ref=$(sandbox_daemon_reference) || return 1
        runner_ref=$(sandbox_runner_reference) || return 1
        # Pull the exact immutable references and pass those same references
        # to docker run; never resolve or start a mutable channel tag.
        sandbox_pull_image "sandboxd" "$daemon_ref" || return 1
        sandbox_pull_image "Agent runner" "$runner_ref" || return 1
    else
        # The daemon image is still built independently from the Web image.
        docker build -f docker/Dockerfile.sandboxd -t "$SANDBOX_IMAGE" . || return 1
        SANDBOX_IMAGE_DIGEST=$(docker image inspect --format '{{.Id}}' "$SANDBOX_IMAGE" 2>/dev/null) || return 1
        sandbox_immutable_reference_is_safe "$SANDBOX_IMAGE_DIGEST" || {
            fail "source sandboxd build did not produce a content-addressed image ID" >&2
            return 1
        }
        if [[ "$SANDBOX_SOURCE_MODE" == "1" ]]; then
            docker build -f docker/Dockerfile.agent-sandbox -t "$SANDBOX_RUNNER_IMAGE" . || return 1
            SANDBOX_RUNNER_DIGEST=$(docker image inspect --format '{{.Id}}' "$SANDBOX_RUNNER_IMAGE" 2>/dev/null) || return 1
            sandbox_immutable_reference_is_safe "$SANDBOX_RUNNER_DIGEST" || {
                fail "source runner build did not produce a content-addressed image ID" >&2
                return 1
            }
        else
            runner_ref=$(sandbox_runner_reference) || return 1
            if ! docker image inspect "$runner_ref" >/dev/null 2>&1; then
                sandbox_pull_image "Agent runner" "$runner_ref" || return 1
            fi
        fi
    fi
}

production_web_reference_is_safe() {
    [[ "$1" =~ ^ghcr\.io/sakura520222/sakura-ai:v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)@sha256:[0-9a-f]{64}$ ]]
}

# development 频道工具 / development-channel helpers
# ------------------------------------------------------------

# development Web 引用：canonical deployment tag（dev-<utc14>-vX.Y.Z-
# <revision40>）+ immutable OCI index digest。
production_dev_web_reference_is_safe() {
    [[ "$1" =~ ^ghcr\.io/sakura520222/sakura-ai:dev-[0-9]{14}-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)-[0-9a-f]{40}@sha256:[0-9a-f]{64}$ ]]
}

# Bootstrap has no installed Python package. Read the same OCI deployment
# contract directly using the host standard library, never the newest tag.
production_resolve_dev_deployment() {
    python3 - "${1:-edge}" <<'PYMANIFEST'
import hashlib
import json
import re
import sys
from urllib.request import Request, urlopen

repository = "ghcr.io/sakura520222/sakura-ai"
reference = sys.argv[1]
if reference != "edge" and not re.fullmatch(r"sha256:[0-9a-f]{64}", reference):
    raise SystemExit("invalid development manifest reference")

def request(url, headers):
    with urlopen(Request(url, headers=headers), timeout=20) as response:
        return response.read(), response.headers

try:
    raw, _ = request("https://ghcr.io/token?service=ghcr.io&scope=repository:sakura520222/sakura-ai:pull", {})
    token = json.loads(raw)["token"]
    headers = {"Authorization": "Bearer " + token,
               "Accept": "application/vnd.oci.image.index.v1+json"}
    base = "https://ghcr.io/v2/sakura520222/sakura-ai/manifests/"
    raw, response_headers = request(base + reference, headers)
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if response_headers.get("Docker-Content-Digest") != digest or (reference != "edge" and reference != digest):
        raise ValueError("deployment manifest digest mismatch")
    payload = json.loads(raw)
    manifest = json.loads(payload["annotations"]["com.sakura-ai.deployment.v1"])
    tag = manifest["tag"]
    match = re.fullmatch(r"dev-[0-9]{14}-v([0-9]+\.[0-9]+\.[0-9]+)-([0-9a-f]{40})", tag)
    if (manifest["schema_version"] != 1 or manifest["channel"] != "development" or not match
        or match.group(1) != manifest["version"] or match.group(2) != manifest["revision"]):
        raise ValueError("deployment identity mismatch")
    if reference == "edge":
        canonical, _ = request(base + tag, headers)
        if "sha256:" + hashlib.sha256(canonical).hexdigest() != digest:
            raise ValueError("development tag/head mismatch")
    refs = []
    for component, name in (("sandboxd", "sakura-ai-sandboxd"), ("runner", "sakura-ai-agent-runner")):
        ref = manifest[component + "_image"]
        if not re.fullmatch("ghcr.io/sakura520222/" + name + r"@sha256:[0-9a-f]{64}", ref):
            raise ValueError("invalid deployment component digest")
        refs.append(ref)
    print(repository + ":" + tag + "@" + digest)
    print("\n".join(refs))
except Exception as exc:
    raise SystemExit("完整 development deployment manifest 不可用；请等待完整发布，或升级 Host Updater 后 reconcile：" + str(exc))
PYMANIFEST
}

# 读取镜像 label；label 缺失/镜像不可查视为失败。
image_label_of() {
    local ref="$1" label="$2" value
    value=$(docker image inspect --format "{{index .Config.Labels \"$label\"}}" "$ref" 2>/dev/null) \
        || return 1
    [[ -n "$value" && "$value" != "<no value>" ]] || return 1
    printf '%s\n' "$value"
}


production_validate_dev_image_set() {
    local web_ref="$1" sandboxd_ref="$2" runner_ref="$3"
    local tag component expected_component reference label value
    local revision="" version="" actual_revision actual_version

    tag="${web_ref%@*}"
    tag="${tag##*:}"
    revision="${tag##*-}"
    version="${tag#*-v}"
    version="${version%-*}"
    for component in web sandboxd agent-runner; do
        case "$component" in
            web) reference="$web_ref" ;;
            sandboxd) reference="$sandboxd_ref" ;;
            agent-runner) reference="$runner_ref" ;;
        esac
        for label in com.sakura-ai.build.channel org.opencontainers.image.revision org.opencontainers.image.version com.sakura-ai.component; do
            case "$label" in
                com.sakura-ai.build.channel) expected_component=development ;;
                org.opencontainers.image.revision) expected_component="$revision" ;;
                org.opencontainers.image.version) expected_component="$version" ;;
                com.sakura-ai.component) expected_component="$component" ;;
            esac
            value=$(image_label_of "$reference" "$label") || return 1
            if [[ "$value" != "$expected_component" ]]; then
                fail "dev 镜像 label 与 deployment 身份不一致: $reference ($label)" \
                     "The development image label does not match the deployment identity: $reference ($label)" >&2
                return 2
            fi
        done
    done
    PRODUCTION_DEV_VALIDATED_REVISION="$revision"
    PRODUCTION_DEV_VALIDATED_VERSION="$version"
}

# Resolve one complete published deployment before pulling any component.
# All validation precedes the existing production transaction's env write.
production_pull_dev_channel_images() {
    local persisted_web persisted_daemon persisted_runner
    local manifest_reference=edge refs web_ref sandboxd_ref runner_ref validation_status

    persisted_web=$(read_deployment_value "SAKURA_AI_IMAGE" "$DEPLOYMENT_ENV_FILE")
    persisted_daemon=$(read_deployment_value "SAKURA_SANDBOXD_IMAGE_DIGEST" "$DEPLOYMENT_ENV_FILE")
    persisted_runner=$(read_deployment_value "SAKURA_AGENT_RUNNER_IMAGE_DIGEST" "$DEPLOYMENT_ENV_FILE")
    if production_dev_web_reference_is_safe "$persisted_web" \
        && sandbox_registry_digest_is_safe "$persisted_daemon" \
        && sandbox_registry_digest_is_safe "$persisted_runner"; then
        sandbox_pull_image "Web" "$persisted_web" || return 1
        sandbox_pull_image "sandboxd" "$persisted_daemon" || return 1
        sandbox_pull_image "Agent runner" "$persisted_runner" || return 1
        validation_status=0
        production_validate_dev_image_set "$persisted_web" "$persisted_daemon" "$persisted_runner" \
            || validation_status=$?
        if [[ "$validation_status" -eq 0 ]]; then
            PRODUCTION_WEB_IMAGE="$persisted_web"
            SANDBOX_IMAGE_DIGEST="$persisted_daemon"
            SANDBOX_RUNNER_DIGEST="$persisted_runner"
            SANDBOX_IMAGE="${persisted_daemon%@*}"
            SANDBOX_RUNNER_IMAGE="${persisted_runner%@*}"
            info "development 频道：按已 pin 且 revision 一致的旧部署拉取三镜像" "Pulling three pinned development images from the same revision."
            return 0
        fi
        if [[ "$validation_status" -ne 2 ]]; then
            return "$validation_status"
        fi
        warn "已 pin 的旧 development 镜像 revision 不一致；改为解析完整 channel head 自愈" \
             "The pinned development images use different revisions. Resolving a complete image set from the development channel." >&2
    fi

    refs=$(production_resolve_dev_deployment "$manifest_reference") || return 1
    web_ref=$(sed -n '1p' <<< "$refs")
    sandboxd_ref=$(sed -n '2p' <<< "$refs")
    runner_ref=$(sed -n '3p' <<< "$refs")
    production_dev_web_reference_is_safe "$web_ref" || return 1
    sandbox_registry_digest_is_safe "$sandboxd_ref" || return 1
    sandbox_registry_digest_is_safe "$runner_ref" || return 1
    sandbox_pull_image "Web" "$web_ref" || return 1
    sandbox_pull_image "sandboxd" "$sandboxd_ref" || return 1
    sandbox_pull_image "Agent runner" "$runner_ref" || return 1
    production_validate_dev_image_set "$web_ref" "$sandboxd_ref" "$runner_ref" || return $?
    PRODUCTION_WEB_IMAGE="$web_ref"
    SANDBOX_IMAGE_DIGEST="$sandboxd_ref"
    SANDBOX_RUNNER_DIGEST="$runner_ref"
    SANDBOX_IMAGE="${sandboxd_ref%@*}"
    SANDBOX_RUNNER_IMAGE="${runner_ref%@*}"
    info "development 频道完整三镜像已验证: $PRODUCTION_DEV_VALIDATED_REVISION" \
         "Verified all three development images at revision $PRODUCTION_DEV_VALIDATED_REVISION."
}

# The stable Web image is a multi-arch OCI index.  ``docker manifest inspect
# --verbose`` surfaces only per-platform manifest digests (a JSON array of
# descriptors), never the index digest Docker records in RepoDigests after a
# pull, so pinning could never match on a multi-arch tag.  Read the registry
# manifest bytes directly -- same bootstrap pattern as the development
# resolver below -- and derive the top-level digest, the identity updater and
# deployment.env pin.
production_manifest_digest() {
    local reference="$1"
    command -v python3 >/dev/null 2>&1 || {
        fail "python3 is required to verify production Web manifest identity" >&2
        return 1
    }
    if ! python3 - "$reference" <<'PYSTABLE'
import hashlib
import json
import re
import sys
from urllib.request import Request, urlopen

repository = "ghcr.io/sakura520222/sakura-ai"
reference = sys.argv[1]
prefix = repository + ":"
if not reference.startswith(prefix):
    raise SystemExit("unsupported production Web reference: " + reference)
tag = reference[len(prefix):]
if not re.fullmatch(r"latest|v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", tag):
    raise SystemExit("invalid stable Web tag: " + tag)

def request(url, headers):
    with urlopen(Request(url, headers=headers), timeout=20) as response:
        return response.read(), response.headers

try:
    raw, _ = request(
        "https://ghcr.io/token?service=ghcr.io&scope=repository:sakura520222/sakura-ai:pull",
        {},
    )
    token = json.loads(raw)["token"]
    headers = {
        "Authorization": "Bearer " + token,
        # Index media types come first so the digest is the top-level manifest,
        # matching what ``docker pull`` records in RepoDigests.
        "Accept": ", ".join([
            "application/vnd.oci.image.index.v1+json",
            "application/vnd.docker.distribution.manifest.list.v2+json",
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        ]),
    }
    raw, response_headers = request(
        "https://ghcr.io/v2/sakura520222/sakura-ai/manifests/" + tag, headers
    )
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    reported = response_headers.get("Docker-Content-Digest")
    if reported is not None and reported != digest:
        raise ValueError("registry-reported digest does not match manifest bytes")
    print(digest)
except Exception as exc:
    raise SystemExit("unable to read production Web manifest: " + str(exc))
PYSTABLE
    then
        fail "无法读取生产 Web manifest: $reference" "Could not read the production Web manifest for $reference." >&2
        return 1
    fi
}

production_verify_stable_web_alias() {
    local version="$1" latest_digest tagged_digest
    [[ "$version" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || {
        fail "无法验证非严格 stable Web 版本: $version" "Could not verify a nonstandard stable Web version: $version" >&2
        return 1
    }
    latest_digest=$(production_manifest_digest "ghcr.io/sakura520222/sakura-ai:latest") || return 1
    tagged_digest=$(production_manifest_digest "ghcr.io/sakura520222/sakura-ai:v${version}") || return 1
    if [[ "$latest_digest" != "$tagged_digest" ]]; then
        fail "生产 Web :latest 与官方 v${version} manifest digest 不一致；拒绝部署" \
             "The production Web :latest digest differs from the official v${version} manifest. Deployment stopped." >&2
        fail "恢复：等待 GHCR stable alias 收敛后重试，不会 pin 不一致的镜像" \
             "Retry after the GHCR stable alias points to the release. Only matching images can be pinned." >&2
        return 1
    fi
    PRODUCTION_STABLE_MANIFEST_DIGEST="$latest_digest"
}

production_prepare_and_pull_images() {
    local persisted_web="" web_ref="" release_version=""
    PRODUCTION_STABLE_MANIFEST_DIGEST=""
    sandbox_load_deployment_config || return 1
    # development 频道分流：无 Release manifest，使用 dev primary tag；已 pin
    # 引用重拉，keys 不含 stable Release 版本标记。
    if [[ "${SAKURA_DEPLOY_CHANNEL:-}" == "development" ]]; then
        production_pull_dev_channel_images || return 1
        write_deployment_env_keys \
            "SAKURA_AI_IMAGE=$PRODUCTION_WEB_IMAGE" \
            "SAKURA_SANDBOXD_IMAGE=$SANDBOX_IMAGE" \
            "SAKURA_SANDBOXD_IMAGE_DIGEST=$SANDBOX_IMAGE_DIGEST" \
            "SAKURA_AGENT_RUNNER_IMAGE=$SANDBOX_RUNNER_IMAGE" \
            "SAKURA_AGENT_RUNNER_IMAGE_DIGEST=$SANDBOX_RUNNER_DIGEST" \
            "SAKURA_SANDBOX_EGRESS_NETWORK=$SANDBOX_EGRESS_NETWORK" \
            "SAKURA_SANDBOX_WORKSPACE_ROOT=$SANDBOX_WORKSPACE_ROOT" || return 1
        compose_pull_with_native_progress || {
            fail "无法拉取生产 Compose 镜像；权威 deployment.env 保持不变" \
                 "Could not pull the production Compose images. The deployment.env file was preserved." >&2
            return 1
        }
        return 0
    fi
    persisted_web=$(read_deployment_value "SAKURA_AI_IMAGE" "$DEPLOYMENT_ENV_FILE")
    [[ -n "$persisted_web" ]] || {
        fail "production deployment state has no Web image reference" >&2
        return 1
    }

    # Resolve the moving stable alias before touching deployment.env.  For an
    # existing state file, only a complete official vX.Y.Z@sha256 reference is
    # accepted; a mutable tag can never be carried into the production pull.
    if [[ "$persisted_web" =~ ^ghcr\.io/sakura520222/sakura-ai:latest(@sha256:[0-9a-f]{64})?$ ]]; then
        release_version=$(sandbox_release_version) || return 1
        production_verify_stable_web_alias "$release_version" || return 1
        sandbox_pin_latest_web_image || return 1
        web_ref="$PRODUCTION_WEB_IMAGE"
    else
        production_web_reference_is_safe "$persisted_web" || {
            fail "production Web image must be an official digest-pinned stable ref" >&2
            return 1
        }
        release_version=$(sandbox_release_version) || return 1
        production_verify_stable_web_alias "$release_version" || return 1
        web_ref="$persisted_web"
        sandbox_pull_image "Web" "$web_ref" || return 1
        PRODUCTION_WEB_IMAGE="$web_ref"
        PRODUCTION_WEB_DIGEST="${web_ref##*@}"
        if [[ "$PRODUCTION_WEB_DIGEST" != "$PRODUCTION_STABLE_MANIFEST_DIGEST" ]]; then
            fail "已 pin 的稳定 Web digest 与官方 stable manifest 不一致；拒绝部署" \
                 "The pinned stable Web digest differs from the official stable manifest. Deployment stopped." >&2
            return 1
        fi
    fi
    [[ -n "$web_ref" ]] || {
        fail "production Web image resolution returned an empty reference" >&2
        return 1
    }

    if sandbox_lifecycle_enabled true; then
        sandbox_pull_or_build_images true || return 1
        [[ -n "$release_version" ]] || release_version=$(sandbox_release_version) || return 1
    fi

    # All writes up to this point target the pending stage file.  Compose's
    # pull is also part of the transaction, so a registry or dependency pull
    # failure leaves the authoritative deployment.env byte-for-byte intact.
    if sandbox_lifecycle_enabled true; then
        write_deployment_env_keys \
            "SAKURA_AI_IMAGE=$web_ref" \
            "SAKURA_SANDBOXD_IMAGE=$SANDBOX_IMAGE" \
            "SAKURA_SANDBOXD_IMAGE_DIGEST=$SANDBOX_IMAGE_DIGEST" \
            "SAKURA_AGENT_RUNNER_IMAGE=$SANDBOX_RUNNER_IMAGE" \
            "SAKURA_AGENT_RUNNER_IMAGE_DIGEST=$SANDBOX_RUNNER_DIGEST" \
            "SAKURA_SANDBOX_EGRESS_NETWORK=$SANDBOX_EGRESS_NETWORK" \
            "SAKURA_SANDBOX_RELEASE_VERSION=$release_version" \
            "SAKURA_SANDBOX_WORKSPACE_ROOT=$SANDBOX_WORKSPACE_ROOT" || return 1
    else
        write_deployment_env_keys \
            "SAKURA_AI_IMAGE=$web_ref" \
            "SAKURA_SANDBOX_EGRESS_NETWORK=$SANDBOX_EGRESS_NETWORK" || return 1
    fi

    compose_pull_with_native_progress || {
        fail "无法拉取生产 Compose 镜像；权威 deployment.env 保持不变" \
             "Could not pull the production Compose images. The deployment.env file was preserved." >&2
        return 1
    }
}

sandbox_stop_known_container() {
    local id="$1" elapsed=0 running=""
    [[ "$id" =~ ^[A-Fa-f0-9]{12,128}$ ]] || return 1
    # Call ``docker stop`` whenever the container still exists, including a
    # crash-loop backoff window where State.Running is temporarily false.
    # This disables ``unless-stopped`` restart handling and guarantees a
    # retained diagnostic container stays stopped after startup failure.
    if docker inspect --type container "$id" >/dev/null 2>&1; then
        docker stop --time "$SANDBOX_STOP_TIMEOUT" "$id" >/dev/null 2>&1 || true
    fi
    while [[ "$elapsed" -lt "$SANDBOX_STOP_TIMEOUT" ]]; do
        running=$(docker inspect --type container --format '{{.State.Running}}' "$id" 2>/dev/null || true)
        [[ "$running" != "true" ]] && break
        sleep 1
        elapsed=$((elapsed + 1))
    done
    running=$(docker inspect --type container --format '{{.State.Running}}' "$id" 2>/dev/null || true)
    if [[ "$running" == "true" ]]; then
        docker kill "$id" >/dev/null 2>&1 || true
        running=$(docker inspect --type container --format '{{.State.Running}}' "$id" 2>/dev/null || true)
    fi
    [[ "$running" != "true" ]] || return 1
}

sandbox_cleanup_known_container() {
    local id="$1"
    sandbox_stop_known_container "$id" || return 1
    docker rm "$id" >/dev/null 2>&1 || return 1
}

sandbox_retain_failed_container() {
    local id="$1"
    sandbox_stop_known_container "$id" || {
        fail "unable to stop failed sandboxd container for diagnostics" >&2
        return 1
    }
    warn "sandboxd 启动失败；已停止并保留容器以供诊断: $SANDBOX_CONTAINER_NAME ($id)" \
         "sandboxd failed to start. The stopped container is available for diagnosis: $SANDBOX_CONTAINER_NAME ($id)"
    warn "查看日志: docker logs $SANDBOX_CONTAINER_NAME" "Inspect the logs with docker logs $SANDBOX_CONTAINER_NAME."
}

sandbox_start_container() {
    local prod="${1:-false}" instance id runner_ref daemon_ref existing
    local -a run_args=()
    sandbox_prepare_directories || return 1
    sandbox_ensure_egress_network_exists || return 1
    instance=$(sandbox_instance_id) || return 1
    # Command substitution runs in a subshell; retain its result before
    # persisting the deployment identity in the parent shell.
    SANDBOX_CONFIGURED_INSTANCE_ID="$instance"
    runner_ref=$(sandbox_runner_reference) || return 1
    daemon_ref=$(sandbox_daemon_reference) || return 1
    sandbox_persist_runtime_identity || return 1
    export SAKURA_SANDBOXD_IMAGE="$SANDBOX_IMAGE"
    export SAKURA_SANDBOXD_IMAGE_DIGEST="$SANDBOX_IMAGE_DIGEST"
    export SAKURA_AGENT_RUNNER_IMAGE="$SANDBOX_RUNNER_IMAGE"
    export SAKURA_AGENT_RUNNER_IMAGE_DIGEST="$SANDBOX_RUNNER_DIGEST"
    export SAKURA_SANDBOX_WORKSPACE_ROOT="$SANDBOX_WORKSPACE_ROOT"
    export SAKURA_SANDBOX_INSTANCE_ID="$instance"
    if id=$(sandbox_read_container_id 2>/dev/null); then
        if sandbox_identity_matches \
            && sandbox_container_matches_expected "$id" "$instance" "$daemon_ref" "$runner_ref" \
            && sandbox_health_ready; then
            return 0
        fi
    fi
    if existing=$(sandbox_container_id_from_name "$instance"); then
        id="$existing"
        if ! sandbox_container_matches_expected "$id" "$instance" "$daemon_ref" "$runner_ref"; then
            # A changed image, runner digest, workspace, protocol or instance
            # is an upgrade, not a restart.  Remove only the exact structured
            # identity just found, then create a fresh container.
            sandbox_cleanup_known_container "$id" || {
                fail "unable to remove stale sandboxd container before rebuild" >&2
                return 1
            }
            rm -f -- "$SANDBOX_CONTAINER_ID_FILE" "$SANDBOX_IDENTITY_FILE"
        else
            sandbox_write_identity "$id" "$instance" || return 1
            if sandbox_identity_matches && sandbox_health_ready; then
                return 0
            fi
            sandbox_stop_known_container "$id" || return 1
            sandbox_remove_stale_socket || return 1
            docker start "$id" >/dev/null || return 1
            sandbox_write_identity "$id" "$instance" || return 1
            if sandbox_wait_ready; then
                return 0
            fi
            sandbox_retain_failed_container "$id" || true
            return 1
        fi
    fi
    if docker ps -aq --filter "name=^/${SANDBOX_CONTAINER_NAME}$" | grep -q .; then
        fail "sandboxd name is occupied but ownership cannot be proven; refusing replacement" >&2
        return 1
    fi
    sandbox_remove_stale_socket || return 1
    # Keep the controller outside the runner orphan-recovery label set.
    run_args=(
        docker run --detach
        --name "$SANDBOX_CONTAINER_NAME" \
        --restart unless-stopped \
        --log-driver json-file \
        --log-opt max-size=50m \
        --log-opt max-file=3 \
        --label ai.sakura.managed-by=sandboxd-daemon \
        --label "ai.sakura.instance-id=$instance" \
        --label "ai.sakura.protocol-version=$SANDBOX_PROTOCOL_VERSION" \
        --label "ai.sakura.runner-image-digest=$runner_ref" \
        --label "ai.sakura.workspace-root=$SANDBOX_WORKSPACE_ROOT" \
        --label "ai.sakura.egress-network=$SANDBOX_EGRESS_NETWORK" \
        --network none \
        --read-only \
        --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m \
        --mount "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock" \
        --mount "type=bind,src=$SANDBOX_RUNTIME_DIR,dst=$SANDBOX_RUNTIME_DIR" \
        --mount "type=bind,src=$SANDBOX_STATE_DIR,dst=/var/lib/sakura-ai-sandbox" \
        --mount "type=bind,src=$SANDBOX_WORKSPACE_ROOT,dst=$SANDBOX_WORKSPACE_ROOT" \
        "$daemon_ref" \
        --socket "$SANDBOX_SOCKET_PATH" \
        --socket-root "$SANDBOX_RUNTIME_DIR" \
        --socket-group "$SANDBOX_GID" \
        --socket-mode 0660 \
        --workspace-root "$SANDBOX_WORKSPACE_ROOT" \
        --state-dir /var/lib/sakura-ai-sandbox \
        --instance-id "$instance" \
        --runtime docker \
        --runner-image "$SANDBOX_RUNNER_IMAGE" \
        --egress-network "$SANDBOX_EGRESS_NETWORK" \
        --docker-binary docker
    )
    run_args+=(--runner-image-digest "$SANDBOX_RUNNER_DIGEST")
    if ! "${run_args[@]}" >/dev/null; then
        # Docker can create a container and still return an error (for
        # example, a post-create attach failure).  Recover its exact ID by
        # structured name/labels.  A container with the complete expected
        # immutable identity is stopped and retained for diagnostics; an
        # identity mismatch is still removed fail-closed.
        if id=$(sandbox_container_id_from_name "$instance"); then
            if sandbox_container_matches_expected "$id" "$instance" "$daemon_ref" "$runner_ref"; then
                sandbox_write_identity "$id" "$instance" || true
                sandbox_retain_failed_container "$id" || true
            else
                sandbox_cleanup_known_container "$id" || true
            fi
        fi
        return 1
    fi
    id=$(docker inspect --type container --format '{{.Id}}' "$SANDBOX_CONTAINER_NAME" 2>/dev/null || true)
    if [[ ! "$id" =~ ^[A-Fa-f0-9]{12,128}$ ]]; then
        if id=$(sandbox_container_id_from_name "$instance"); then
            if sandbox_container_matches_expected "$id" "$instance" "$daemon_ref" "$runner_ref"; then
                sandbox_write_identity "$id" "$instance" || true
                sandbox_retain_failed_container "$id" || true
            else
                sandbox_cleanup_known_container "$id" || true
            fi
        fi
        return 1
    fi
    sandbox_container_owned "$id" "$instance" || {
        fail "new sandboxd container failed ownership verification" >&2
        sandbox_cleanup_known_container "$id" || true
        return 1
    }
    if ! sandbox_container_matches_expected "$id" "$instance" "$daemon_ref" "$runner_ref"; then
        fail "new sandboxd container failed immutable identity verification" >&2
        sandbox_cleanup_known_container "$id" || true
        return 1
    fi
    if ! sandbox_write_identity "$id" "$instance"; then
        sandbox_retain_failed_container "$id" || true
        return 1
    fi
    if sandbox_wait_ready; then
        return 0
    fi
    sandbox_retain_failed_container "$id" || true
    return 1
}

ensure_sandboxd_running() {
    local prod="${1:-false}"
    sandbox_pull_or_build_images "$prod" || return 1
    sandbox_start_container "$prod"
}

sandbox_start_production_transaction() {
    # Explicit sandboxd lifecycle commands share the production startup
    # contract: initialization and image identity resolution may only touch a
    # pending copy.  The authoritative deployment.env is committed after the
    # immutable Web/sandbox image pulls and inspections have succeeded.
    production_prepare_env_stage || return 1
    DEPLOYMENT_ENV_FILE="$PRODUCTION_STAGED_ENV_FILE"
    if ! sandbox_pull_or_build_images true; then
        production_restore_env_transaction 1
        return 1
    fi
    if ! sandbox_start_container true; then
        # A failed container convergence must not leave the staged release
        # identity as the durable state.  The EXIT trap in the main startup
        # path performs the same restoration for its runner.
        production_restore_env_transaction 1
        return 1
    fi
    if ! production_commit_env_stage; then
        production_restore_env_transaction 1
        return 1
    fi
    production_restore_env_transaction 0
}

sandbox_stop() {
    local id instance
    if [[ ! -e "$SANDBOX_RUNTIME_DIR" && ! -e "$SANDBOX_STATE_DIR" \
        && ! -e "$SANDBOX_SOCKET_PATH" ]]; then
        info "sandboxd 未安装/未运行，无需停止" "sandboxd is not installed or running."
        return 0
    fi
    sandbox_load_deployment_config || return 1
    sandbox_prepare_directories || return 1
    instance=$(sandbox_instance_id) || return 1
    id=$(sandbox_read_container_id 2>/dev/null || sandbox_container_id_from_name "$instance" 2>/dev/null || true)
    if [[ -z "$id" ]]; then
        info "sandboxd 未运行，无需停止" "sandboxd is not running."
        return 0
    fi
    sandbox_container_owned "$id" "$instance" || {
        fail "refusing to stop an unowned sandboxd container" >&2
        return 1
    }
    sandbox_write_identity "$id" "$instance" || return 1
    if ! sandbox_stop_known_container "$id"; then
        fail "sandboxd container did not stop within the bounded timeout" >&2
        return 1
    fi
    if [[ -S "$SANDBOX_SOCKET_PATH" ]] && sandbox_health_payload >/dev/null 2>&1; then
        fail "sandboxd UDS listener remains live after stop" >&2
        return 1
    fi
    ok "sandboxd 已停止并保留容器: $SANDBOX_CONTAINER_NAME ($id)" "Stopped sandboxd and retained container $SANDBOX_CONTAINER_NAME ($id)."
}

sandbox_uninstall() {
    local purge="${1:-false}" id="" recorded_id="" instance target expected listing recovered_id=""
    if [[ ! -e "$SANDBOX_RUNTIME_DIR" && ! -e "$SANDBOX_STATE_DIR" \
        && ! -e "$SANDBOX_SOCKET_PATH" ]]; then
        return 0
    fi
    sandbox_load_deployment_config || return 1
    sandbox_prepare_directories || return 1
    instance=$(sandbox_instance_id) || return 1
    recorded_id=$(sandbox_read_container_id 2>/dev/null || true)
    if [[ -n "$recorded_id" ]]; then
        if sandbox_container_inspect "$recorded_id" >/dev/null 2>&1; then
            id="$recorded_id"
        else
            # A retained state file can outlive its container after a manual
            # docker rm, Docker data-root reset, or install-root migration.
            # Missing is not the same as unowned; continue with exact-name
            # recovery before clearing the stale state below.
            warn "sandboxd container.id 已过期（容器不存在），正在按严格标签恢复卸载" \
                 "The container in sandboxd container.id is gone. Resuming uninstall using verified container labels."
        fi
    fi
    if [[ -z "$id" ]]; then
        id=$(sandbox_container_id_from_name "$instance" 2>/dev/null || true)
    fi
    if [[ -z "$id" ]]; then
        listing=$(docker ps -aq --no-trunc --filter "name=^/${SANDBOX_CONTAINER_NAME}$" 2>/dev/null) || {
            fail "unable to inspect sandboxd container name during uninstall" >&2
            return 1
        }
        if [[ -n "$listing" ]]; then
            while IFS= read -r recovered_id || [[ -n "$recovered_id" ]]; do
                [[ "$recovered_id" =~ ^[A-Fa-f0-9]{12,128}$ ]] || {
                    fail "refusing malformed sandboxd container identity during uninstall" >&2
                    return 1
                }
                if [[ -n "$id" ]] || ! sandbox_container_has_controller_identity "$recovered_id"; then
                    fail "refusing to remove an unowned sandboxd container" >&2
                    return 1
                fi
                id="$recovered_id"
            done <<< "$listing"
        fi
    fi
    if [[ -n "$id" ]]; then
        if ! sandbox_container_owned "$id" "$instance"; then
            sandbox_container_has_controller_identity "$id" || {
                fail "refusing to remove an unowned sandboxd container" >&2
                return 1
            }
            warn "sandboxd 容器属于 Sakura controller，但 instance 与当前安装目录不一致；按迁移模式清理" \
                 "The sandboxd container belongs to Sakura, but its instance differs from this installation. Cleaning it up in migration mode."
        fi
        sandbox_write_identity "$id" "$instance" || return 1
        sandbox_stop_known_container "$id" || return 1
        docker rm "$id" >/dev/null || return 1
    fi
    rm -f -- "$SANDBOX_CONTAINER_ID_FILE" "$SANDBOX_IDENTITY_FILE" "$SANDBOX_INSTANCE_ID_FILE" || return 1
    if [[ -S "$SANDBOX_SOCKET_PATH" ]]; then
        rm -f -- "$SANDBOX_SOCKET_PATH" || return 1
    elif [[ -e "$SANDBOX_SOCKET_PATH" ]]; then
        fail "refusing to remove non-socket sandboxd path" >&2
        return 1
    fi
    if [[ "$purge" == "true" ]]; then
        target="$SANDBOX_STATE_DIR"
        expected="$UPDATER_PROJECT_ROOT/$DEPLOY_DIR/sandbox"
        [[ "$target" == "$expected" && "$target" != "/" && "$target" != "$UPDATER_PROJECT_ROOT" ]] || {
            fail "refusing unsafe sandboxd state purge target: $target" >&2
            return 1
        }
        [[ ! -L "$target" && -d "$target" ]] || return 1
        rm -rf -- "$target"
    fi
}

sandbox_status() {
    local instance id
    if [[ ! -f "$SANDBOX_CONTAINER_ID_FILE" ]]; then
        info "sandboxd 未安装/未运行" "sandboxd is not installed or running."
        return 0
    fi
    # The durable deployment file owns the daemon identity, including the
    # dependency network.  Load it before checking health so a named network
    # is not accidentally compared as the default ``none`` during --status.
    if ! sandbox_load_deployment_config; then
        warn "sandboxd 部署配置无效，拒绝健康检查" "The sandboxd deployment configuration is invalid. Health check stopped."
        return 0
    fi
    instance=$(sandbox_instance_id 2>/dev/null || true)
    id=$(sandbox_read_container_id 2>/dev/null || true)
    if [[ -n "$id" ]] && sandbox_container_owned "$id" "$instance"; then
        if sandbox_identity_matches && sandbox_health_ready; then
            ok "sandboxd 运行中 (instance=$instance, gid=$SANDBOX_GID)" "sandboxd is running (instance=$instance, gid=$SANDBOX_GID)."
        else
            warn "sandboxd 容器存在但未通过健康/身份检查" "The sandboxd container failed its health or identity check."
        fi
    else
        warn "sandboxd 状态文件存在但容器身份无法验证" "Found sandboxd state, but its container identity could not be verified."
    fi
}

sandbox_lifecycle_enabled() {
    local prod="${1:-false}"
    # start.sh cannot read the database-backed Agent settings before Web is
    # running.  These optional process/deployment environment overrides are
    # therefore an explicit host-side lifecycle hint: ``local`` skips
    # the root-owned sidecar, while ``sandbox`` always requires a
    # root invocation and fails closed when that privilege is unavailable.
    local backend="${AGENT_TEAM_EXECUTION_BACKEND:-${SAKURA_AGENT_TEAM_EXECUTION_BACKEND:-}}"
    case "${backend,,}" in
        local)
            return 1
            ;;
        sandbox)
            return 0
            ;;
        "")
            ;;
        *)
            fail "unknown Agent execution backend '$backend'; refusing to bypass sandbox" >&2
            return 0
            ;;
    esac
    # Production always prepares the boundary.  For an ordinary source
    # checkout, a non-root developer must opt into the root-owned sandboxd;
    # otherwise the Web can still start and Agent sandbox requests fail closed
    # at admission instead of failing the whole source startup.
    if [[ "$prod" == "true" || "$(id -u)" == "0" ]]; then
        return 0
    fi
    return 1
}

sandbox_require_root() {
    if [[ "$(id -u)" != "0" ]]; then
        fail "sandboxd lifecycle operations require root (socket group/mode are host-owned)" >&2
        return 1
    fi
}

cmd_sandbox() {
    local action="${1:-status}" prod="false"
    shift || true
    case "$action" in
        start)
            sandbox_require_root || return $?
            if should_use_production_mode false; then
                prod="true"
            fi
            if [[ "$prod" == "true" ]]; then
                sandbox_start_production_transaction
            else
                init_deployment_env || return $?
                ensure_sandboxd_running "$prod"
            fi
            ;;
        stop)
            sandbox_require_root || return $?
            sandbox_stop
            ;;
        restart)
            sandbox_require_root || return $?
            sandbox_stop || return $?
            if should_use_production_mode false; then
                prod="true"
            fi
            if [[ "$prod" == "true" ]]; then
                sandbox_start_production_transaction
            else
                ensure_sandboxd_running "$prod"
            fi
            ;;
        reinstall)
            sandbox_require_root || return $?
            sandbox_uninstall false || return $?
            if should_use_production_mode false; then
                prod="true"
            fi
            if [[ "$prod" == "true" ]]; then
                sandbox_start_production_transaction
            else
                ensure_sandboxd_running "$prod"
            fi
            ;;
        uninstall)
            sandbox_require_root || return $?
            sandbox_uninstall false
            ;;
        status)
            sandbox_status
            ;;
        *)
            fail "未知 sandboxd 子命令: $action" "Unknown sandboxd subcommand: $action" >&2
            ui_print "用法: ./start.sh sandboxd [start|stop|restart|reinstall|uninstall|status]" \
                     "Usage: ./start.sh sandboxd [start|stop|restart|reinstall|uninstall|status]" >&2
            return 1
            ;;
    esac
}

# ============================================================
# Host Updater daemon management
# ============================================================

UPDATER_STATE_DIR="${UPDATER_STATE_DIR:-$UPDATER_PROJECT_ROOT/$DEPLOY_DIR/updater}"
UPDATER_BINARY="$UPDATER_STATE_DIR/sakura-ai-updater"
UPDATER_SOCKET_PATH="/run/sakura-ai/updater.sock"
# 与 updater DEFAULT_GID/DEFAULT_GROUP（backends/daemon.py）及两个 compose 的
# bind 挂载保持同步；start.sh 需要在 compose up 前预置受管形态的 run dir。
# / Keep in sync with updater daemon.py DEFAULT_GID/DEFAULT_GROUP and the
# compose bind mounts; start.sh pre-shapes the run dir before compose up.
UPDATER_GID="9472"
UPDATER_GROUP="sakura-ai"
UPDATER_SOURCE_COMPOSE_FILE="$UPDATER_PROJECT_ROOT/docker/docker-compose.yml"
UPDATER_PROD_COMPOSE_FILE="$UPDATER_PROJECT_ROOT/docker/docker-compose.prod.yml"
UPDATER_DEPLOYMENT_ENV_FILE="${UPDATER_DEPLOYMENT_ENV_FILE:-$UPDATER_PROJECT_ROOT/$DEPLOYMENT_ENV_FILE}"
UPDATER_BACKEND_VERSION_FILE="${UPDATER_BACKEND_VERSION_FILE:-$UPDATER_PROJECT_ROOT/backend/__init__.py}"
UPDATER_RELEASE_BASE_URL="https://github.com/Sakura520222/Sakura-AI/releases/download"
UPDATER_RELEASE_API_URL="https://api.github.com/repos/Sakura520222/Sakura-AI/releases/latest"
UPDATER_HEALTH_URL="${UPDATER_HEALTH_URL:-http://localhost:8000/health}"
# Startup can recover an interrupted three-image transaction before opening the
# IPC socket. Pass this explicitly so already-published binaries also get enough time.
UPDATER_STARTUP_TIMEOUT=180
# 与 updater.systemd.UNIT_INSTALL_DIR/UNIT_NAME 对齐；仅用于卸载后的安全确认，
# 不把 unit 路径注入 daemon 参数（unit 仍由 updater 自己写入）。
UPDATER_SYSTEMD_UNIT_PATH="${UPDATER_SYSTEMD_UNIT_PATH:-/etc/systemd/system/sakura-ai-updater.service}"
UPDATER_SYSTEMD_UNIT_NAME="sakura-ai-updater.service"
UPDATER_SYSTEMD_WANTS_PATH="${UPDATER_SYSTEMD_WANTS_PATH:-/etc/systemd/system/multi-user.target.wants/sakura-ai-updater.service}"

# 依据持久化部署模式选择 updater 使用的 Compose 定义。
#
# deployment.env 是 updater 的权威运行时状态。这里仅逐行读取精确的
# SAKURA_DEPLOY_MODE=... 字段，绝不 source/eval runtime 文件，避免把其中的
# 值当作 shell 代码执行。source 使用开发 Compose；image 使用生产 Compose。
# 缺失或未知模式属于无效的 3.0.0 部署状态，不提供兼容回退。
read_deployment_value() {
    local key="$1" state_file="${2:-$DEPLOYMENT_ENV_FILE}" value="" line
    if [[ -r "$state_file" ]]; then
        while IFS= read -r line || [[ -n "$line" ]]; do
            if [[ "${line%%=*}" == "$key" ]]; then
                value="${line#*=}"
            fi
        done < "$state_file"
    fi
    printf '%s\n' "$value"
}

read_deployment_mode() {
    read_deployment_value "SAKURA_DEPLOY_MODE" "${1:-$DEPLOYMENT_ENV_FILE}"
}

compose_project_name_is_valid() {
    [[ "$1" =~ ^[a-z0-9][a-z0-9_-]*$ ]]
}

select_production_compose_project() {
    local state_file="${1:-$DEPLOYMENT_ENV_FILE}" project=""
    project="$(read_deployment_value "COMPOSE_PROJECT_NAME" "$state_file")"

    if [[ -z "$project" ]]; then
        fail "missing COMPOSE_PROJECT_NAME in production deployment state" >&2
        return 1
    fi

    if ! compose_project_name_is_valid "$project"; then
        fail "invalid COMPOSE_PROJECT_NAME in deployment state: '$project'" >&2
        return 1
    fi
    if [[ "$project" != "$DEFAULT_PROD_COMPOSE_PROJECT" ]]; then
        fail "unsupported production COMPOSE_PROJECT_NAME '$project'; expected '$DEFAULT_PROD_COMPOSE_PROJECT'" >&2
        return 1
    fi
    COMPOSE_PROJECT="$project"
}

# Resolve the distribution branch after the deployment channel is known.  A
# caller-provided mirror remains authoritative for both channels.
compose_distribution_base_url() {
    local channel="${SAKURA_DEPLOY_CHANNEL:-}" image=""
    if [[ "$SAKURA_DIST_BASE_URL_EXPLICIT" == "true" ]]; then
        printf '%s\n' "${SAKURA_DIST_BASE_URL%/}"
        return 0
    fi
    if [[ -z "$channel" ]]; then
        image=$(read_deployment_value "SAKURA_AI_IMAGE" "$DEPLOYMENT_ENV_FILE")
        channel=$(image_channel_of "$image")
    fi
    if [[ "$channel" == "development" ]]; then
        printf '%s\n' "$SAKURA_DEVELOPMENT_DIST_BASE_URL"
    else
        printf '%s\n' "$SAKURA_STABLE_DIST_BASE_URL"
    fi
}

compose_declares_current_storage() {
    local mode="$1" path="$2"
    if [[ "$mode" == "image" ]]; then
        grep -Eq '^[[:space:]]+- postgres_logs_data:/app/logs[[:space:]]*$' -- "$path" &&
            grep -Eq '^[[:space:]]+- postgres_skills_data:/app/Skills[[:space:]]*$' -- "$path"
    else
        grep -Eq '^[[:space:]]+- \.\./\.deploy/postgres-source-logs:/app/logs([[:space:]]|$)' -- "$path" &&
            grep -Eq '^[[:space:]]+- \.\./\.deploy/postgres-source-skills:/app/Skills([[:space:]]|$)' -- "$path"
    fi
}

# 独立部署目录没有随仓库分发的 compose 文件：按当前镜像频道下载生产
# compose，并记录来源 URL。频道切换后必须刷新文件，不能复用另一分支版本。
# 源码仓库始终使用当前 checkout 自带的 Compose 文件。
ensure_prod_compose_file() {
    local target="$UPDATER_PROJECT_ROOT/$PROD_COMPOSE_FILE" source_file source_url
    local require_current_storage="${1:-true}" base_url tmp source_tmp recorded_source=""
    if start_sh_repo_layout "$UPDATER_PROJECT_ROOT" && [[ -f "$target" ]]; then
        [[ "$require_current_storage" == "false" ]] || compose_declares_current_storage image "$target" || {
            fail "源码目录中的生产 Compose 未声明新版日志与 Skills 卷。" +                 "The checkout's production Compose file does not declare the current log and Skills volumes." >&2
            return 1
        }
        return 0
    fi
    base_url=$(compose_distribution_base_url) || return 1
    source_url="${base_url%/}/$PROD_COMPOSE_FILE"
    source_file="$target.source"
    if [[ -f "$target" && -f "$source_file" ]]; then
        IFS= read -r recorded_source < "$source_file" || recorded_source=""
        if [[ "$recorded_source" == "$source_url" ]] && {
            [[ "$require_current_storage" == "false" ]] || compose_declares_current_storage image "$target";
        }; then
            return 0
        fi
    fi
    mkdir -p "$(dirname "$target")"
    tmp="$target.bootstrap.$$"
    source_tmp="$source_file.bootstrap.$$"
    info "正在获取当前频道生产 compose: $source_url" "Fetching production Compose for the selected channel: $source_url"
    if ! curl --fail --location --silent --show-error \
        "$source_url" -o "$tmp"; then
        rm -f -- "$tmp" "$source_tmp"
        fail "下载 docker-compose.prod.yml 失败；可用 SAKURA_DIST_BASE_URL 指定镜像源" \
             "Could not download docker-compose.prod.yml. Set SAKURA_DIST_BASE_URL to use a mirror."
        return 1
    fi
    if ! grep -q '^services:' "$tmp"; then
        rm -f -- "$tmp" "$source_tmp"
        fail "下载的 compose 文件内容异常（缺少 services 段）" "The downloaded Compose file has no services section."
        return 1
    fi
    if [[ "$require_current_storage" == "true" ]] && ! compose_declares_current_storage image "$tmp"; then
        rm -f -- "$tmp" "$source_tmp"
        fail "下载的生产 Compose 未声明新版日志与 Skills 卷。" +             "The downloaded production Compose file does not declare the current log and Skills volumes." >&2
        return 1
    fi
    printf '%s\n' "$source_url" > "$source_tmp" || {
        rm -f -- "$tmp" "$source_tmp"
        return 1
    }
    chmod 0644 "$tmp" "$source_tmp" || {
        rm -f -- "$tmp" "$source_tmp"
        return 1
    }
    mv -f -- "$tmp" "$target" || {
        rm -f -- "$tmp" "$source_tmp"
        return 1
    }
    mv -f -- "$source_tmp" "$source_file" || {
        rm -f -- "$source_tmp"
        fail "无法记录生产 compose 来源: $source_file" "Could not record the production Compose source at $source_file." >&2
        return 1
    }
    ok "已获取生产 compose: $target ($source_url)" "Fetched production Compose at $target ($source_url)."
}

configure_compose_service_env_file() {
    local state_file="$1" absolute=""
    [[ -n "$state_file" && "$state_file" != *$'\n'* && "$state_file" != *$'\r'* ]] || {
        fail "invalid Compose service env file path" >&2
        return 1
    }
    if [[ "$state_file" == /* ]]; then
        absolute="$state_file"
    else
        absolute="$UPDATER_PROJECT_ROOT/${state_file#./}"
    fi
    [[ -f "$absolute" ]] || {
        fail "Compose service env file does not exist: $absolute" >&2
        return 1
    }
    export SAKURA_COMPOSE_SERVICE_ENV_FILE="$absolute"
}

select_compose_for_operation() {
    local requested_prod="${1:-false}" require_current_storage="${2:-false}"
    sandbox_load_deployment_config || return 1
    export SAKURA_SANDBOX_WORKSPACE_ROOT="$SANDBOX_WORKSPACE_ROOT"
    if should_use_production_mode "$requested_prod"; then
        ensure_prod_compose_file "$require_current_storage" || return 1
        COMPOSE_FILE="$PROD_COMPOSE_FILE"
        select_production_compose_project "$DEPLOYMENT_ENV_FILE" || return 1
        # Compose's top-level --env-file controls interpolation only; the Web
        # service's env_file is a separate path.  During an atomic first
        # deployment both must point at the pending transaction file because
        # the authoritative deployment.env intentionally does not exist yet.
        configure_compose_service_env_file "$DEPLOYMENT_ENV_FILE"
    else
        COMPOSE_FILE="docker/docker-compose.yml"
        COMPOSE_PROJECT=""
        [[ "$require_current_storage" == "false" ]] || compose_declares_current_storage source "$UPDATER_PROJECT_ROOT/$COMPOSE_FILE" || {
            fail "源码 Compose 未声明新版日志与 Skills 目录。" \
                 "The source Compose file does not declare the current log and Skills directories." >&2
            return 1
        }
        unset SAKURA_COMPOSE_SERVICE_ENV_FILE
    fi
}

should_use_production_mode() {
    local requested_prod="${1:-false}"
    [[ "$requested_prod" == "true" ]] \
        || [[ "$(read_deployment_mode "$DEPLOYMENT_ENV_FILE")" == "image" ]]
}

select_compose_from_deployment_mode() {
    local mode
    mode="$(read_deployment_mode "$UPDATER_DEPLOYMENT_ENV_FILE")"

    case "$mode" in
        image)
            COMPOSE_FILE="$UPDATER_PROD_COMPOSE_FILE"
            select_production_compose_project "$UPDATER_DEPLOYMENT_ENV_FILE"
            ;;
        source)
            COMPOSE_FILE="$UPDATER_SOURCE_COMPOSE_FILE"
            COMPOSE_PROJECT=""
            ;;
        *)
            fail "invalid deployment state: SAKURA_DEPLOY_MODE must be 'source' or 'image'" >&2
            return 1
            ;;
    esac
}

# 只有显式的 SAKURA_UPDATER_DEV=1 使用源码模块手动运行；所有 root-owned
# production binary（无论部署状态来自 image 还是 source）均由 systemd 托管。
updater_uses_systemd() {
    [[ "${SAKURA_UPDATER_DEV:-0}" != "1" ]]
}

# 不能只检查 systemctl 文件是否存在：容器/LXC/NAS 常带有 systemctl，但 PID 1
# 并不是 systemd。允许 degraded/starting 等可调用状态，明确拒绝 offline/unknown。
updater_systemd_available() {
    local init_name="" system_state=""
    command -v systemctl >/dev/null 2>&1 || return 1
    init_name=$(ps -p 1 -o comm= 2>/dev/null | tr -d '[:space:]') || return 1
    [[ "$init_name" == "systemd" ]] || return 1
    system_state=$(systemctl is-system-running 2>/dev/null || true)
    system_state=$(printf '%s' "$system_state" | tr -d '[:space:]')
    [[ -n "$system_state" && "$system_state" != "offline" && "$system_state" != "unknown" ]]
}

updater_require_systemd() {
    if updater_systemd_available; then
        return 0
    fi
    fail "生产 Host Updater 需要正在运行的 systemd（PID 1=systemd 且 systemctl is-system-running 可用）；当前主机不支持 systemd，未配置开机自启" \
         "Production Host Updater requires a host running systemd as PID 1 with a working systemctl. Startup at boot has not been enabled." >&2
    fail "请在支持 systemd 的 Linux 主机上重试；源码/dev 模式可继续使用手动 daemon" \
         "Use a Linux host with systemd or run a manual daemon in source/development mode." >&2
    return 1
}

updater_systemd_unit_exists() {
    [[ -e "$UPDATER_SYSTEMD_UNIT_PATH" || -L "$UPDATER_SYSTEMD_UNIT_PATH" ]]
}

updater_systemd_unit_load_state() {
    local load_state=""
    updater_systemd_available || return 1
    load_state=$(systemctl show --property=LoadState --value \
        "$UPDATER_SYSTEMD_UNIT_NAME" 2>/dev/null || true)
    load_state=$(printf '%s' "$load_state" | tr -d '[:space:]')
    printf '%s\n' "$load_state"
}

updater_systemd_unit_is_loaded() {
    [[ "$(updater_systemd_unit_load_state)" == "loaded" ]]
}

updater_systemd_enable_link_exists() {
    [[ -e "$UPDATER_SYSTEMD_WANTS_PATH" || -L "$UPDATER_SYSTEMD_WANTS_PATH" ]]
}

# systemctl disable normally removes this link.  If an older release stopped
# after deleting the unit, remove only the exact updater-owned symlink left in
# multi-user.target.wants; never follow or unlink an unrelated path.
updater_systemd_remove_residual_enable_link() {
    updater_systemd_enable_link_exists || return 0
    if [[ ! -L "$UPDATER_SYSTEMD_WANTS_PATH" ]]; then
        fail "updater systemd enable path exists but is not a symlink; refusing cleanup" >&2
        return 1
    fi
    local link_target
    link_target=$(readlink "$UPDATER_SYSTEMD_WANTS_PATH" 2>/dev/null) || {
        fail "cannot inspect updater systemd enable link; refusing cleanup" >&2
        return 1
    }
    case "$link_target" in
        "$UPDATER_SYSTEMD_UNIT_PATH"|"$UPDATER_SYSTEMD_UNIT_NAME"|"../$UPDATER_SYSTEMD_UNIT_NAME")
            ;;
        *)
            fail "updater systemd enable link points outside the updater unit; refusing cleanup" >&2
            return 1
            ;;
    esac
    rm -f -- "$UPDATER_SYSTEMD_WANTS_PATH" || {
        fail "cannot remove stale updater systemd enable link; refusing cleanup" >&2
        return 1
    }
    if ! systemctl daemon-reload; then
        fail "systemd daemon-reload failed after removing stale updater enable link" >&2
        return 1
    fi
}

# 只在确有 unit 文件、systemd 已加载该服务或 enable 残留链接时触发
# service-uninstall；这样旧版手动 daemon 和重复卸载（binary 已不存在）仍幂等。
updater_systemd_unit_needs_cleanup() {
    updater_systemd_unit_exists \
        || updater_systemd_enable_link_exists \
        || updater_systemd_unit_is_loaded
}

updater_systemd_stop_for_reinstall() {
    # Unit 文件/enable link 残留但服务未加载时，backend stop 足以清理旧 daemon；
    # 只有 loaded unit 才需要等待 systemd 的 stop job 完成，避免与新安装竞态。
    updater_systemd_unit_is_loaded || return 0
    if systemctl stop "$UPDATER_SYSTEMD_UNIT_NAME"; then
        :
    else
        fail "无法停止 updater systemd service；已通过维护门禁但拒绝继续替换" \
             "Could not stop the updater systemd service. Replacement stopped after the maintenance check." >&2
        return 1
    fi
    if systemctl is-active --quiet "$UPDATER_SYSTEMD_UNIT_NAME"; then
        fail "updater systemd service 停止后仍处于 active；拒绝继续替换" \
             "The updater systemd service is still active after stop. Replacement stopped." >&2
        return 1
    fi
}

# Host metadata helpers are isolated so Linux uses real inode data while Git Bash
# tests can inject owner/mode values without changing permissions on other directories.
# Linux 使用真实 inode 元数据；Git Bash 测试可注入 owner/mode，避免 chmod 他人目录。
updater_current_uid() { id -u; }
updater_binary_owner_uid() { stat -c '%u' "$1"; }
updater_binary_mode() { stat -c '%a' "$1"; }
updater_directory_owner_uid() { stat -c '%u' "$1"; }
updater_directory_owner_gid() { stat -c '%g' "$1"; }
updater_directory_mode() { stat -c '%a' "$1"; }
updater_path_is_symlink() { [[ -L "$1" ]]; }
updater_path_exists() { [[ -e "$1" || -L "$1" ]]; }
updater_chown() { chown "$2:$3" "$1"; }
updater_chmod() { chmod "$@"; }
updater_sync_temp() { sync "$1"; }
updater_sync_state_dir() { sync "$1"; }
updater_flock() { flock -n "$1"; }
updater_mv() { mv -f -- "$1" "$2"; }

# getent/groupadd 隔离层：与 owner/mode helper 同理，Git Bash 测试可注入。
# / getent/groupadd seam so tests can stub NSS results off-Linux.
updater_getent_group() { getent group "$1"; }
updater_groupadd() { groupadd -g "$1" "$2"; }

# 宿主 sakura-ai 组自举，语义镜像 updater DaemonBackend.ensure_group：
# name/GID 双向校验，冲突即拒绝；二者都不存在才 groupadd；getent 非 0/1/2
# 退出码视为 NSS 故障（fail-closed，绝不盲跑 groupadd）。
# / Mirror ensure_group: bidirectional name/GID validation, groupadd only when
# both lookups miss, any other getent exit code is a hard failure.
updater_ensure_host_group() {
    local out rc name gid
    out=$(updater_getent_group "$UPDATER_GID"); rc=$?
    if [[ "$rc" -eq 0 ]]; then
        name="${out%%:*}"
        if [[ "$name" != "$UPDATER_GROUP" ]]; then
            fail "group ID $UPDATER_GID is owned by '$name', expected '$UPDATER_GROUP'" >&2
            return 1
        fi
    elif [[ "$rc" -ne 1 && "$rc" -ne 2 ]]; then
        fail "cannot query group ID $UPDATER_GID: getent exited $rc" >&2
        return 1
    fi
    out=$(updater_getent_group "$UPDATER_GROUP"); rc=$?
    if [[ "$rc" -eq 0 ]]; then
        gid=$(printf '%s\n' "$out" | cut -d: -f3)
        if [[ "$gid" != "$UPDATER_GID" ]]; then
            fail "group '$UPDATER_GROUP' exists with GID $gid, expected $UPDATER_GID" >&2
            return 1
        fi
        return 0
    fi
    if [[ "$rc" -ne 1 && "$rc" -ne 2 ]]; then
        fail "cannot query group '$UPDATER_GROUP': getent exited $rc" >&2
        return 1
    fi
    if ! updater_groupadd "$UPDATER_GID" "$UPDATER_GROUP"; then
        fail "groupadd -g $UPDATER_GID $UPDATER_GROUP failed" >&2
        return 1
    fi
}

# 在任何 ``$COMPOSE up`` 之前把 updater run dir 预置为受管形态（root:<gid> 0770）。
# Compose 对缺失的 bind 源路径默认 ``create_host_path: true``，Docker 会以
# root:root 0755 自动补建 /run/sakura-ai；而 updater install 对已存在目录采用
# fail-closed 接管策略（仅接受 root:9472 0770），全新宿主机首次部署的 bootstrap
# 因此必然被拒。此处提前收敛：缺失→创建；已受管→幂等；空的 root-owned 非受管
# 目录（Docker 自动补建痕迹）→ 收敛；其余（非空/非 root-owned/符号链接）→ 拒绝。
# / Pre-shape the updater run dir before compose can auto-create it as
# root:root 0755: create when missing, accept the managed shape, converge an
# empty root-owned artifact, and refuse anything foreign (fail-closed).
updater_prepare_run_dir() {
    local dir="${1:-$(dirname "$UPDATER_SOCKET_PATH")}"
    local owner_uid owner_gid mode
    # 非 root 只能跳过（dev 工作站）：无法 chown root:<gid>，生产部署要求 root。
    # / Non-root cannot chown to root:<gid>; production deploys run as root.
    [[ "$(updater_current_uid)" == "0" ]] || return 0
    if updater_path_exists "$dir"; then
        if updater_path_is_symlink "$dir" || [[ ! -d "$dir" ]]; then
            fail "refusing non-directory updater run dir: $dir" >&2
            return 1
        fi
        owner_uid=$(updater_directory_owner_uid "$dir")
        owner_gid=$(updater_directory_owner_gid "$dir")
        mode=$(updater_directory_mode "$dir")
        if [[ "$owner_uid" == "0" && "$owner_gid" == "$UPDATER_GID" ]] \
            && [[ "$mode" =~ ^[0-7]+$ ]] \
            && (( (8#$mode & 8#777) == 8#770 )); then
            return 0
        fi
        if [[ "$owner_uid" != "0" ]]; then
            fail "refusing to adopt updater run dir $dir owned by uid $owner_uid (expected root); inspect it, then: chown root:$UPDATER_GID $dir && chmod 0770 $dir" >&2
            return 1
        fi
        if [[ -n "$(ls -A "$dir" 2>/dev/null)" ]]; then
            fail "refusing to adopt non-empty updater run dir $dir (uid=$owner_uid gid=$owner_gid mode=$mode); inspect it, then: chown root:$UPDATER_GID $dir && chmod 0770 $dir" >&2
            return 1
        fi
        # 空、root-owned、非受管形态 → Docker/compose 自动补建的 bind 源目录。
        updater_ensure_host_group || return 1
        if ! updater_chown "$dir" 0 "$UPDATER_GID"; then
            fail "cannot chown updater run dir $dir to root:$UPDATER_GID" >&2
            return 1
        fi
        if ! updater_chmod 0770 "$dir"; then
            fail "cannot chmod updater run dir $dir to 0770" >&2
            return 1
        fi
        return 0
    fi
    updater_ensure_host_group || return 1
    # mkdir + 显式 chmod（而非 ``install -d -m``）：chmod 走 updater_chmod 注入
    # seam 供测试断言，且规避 MSYS/Git Bash 对目录 fchmod 的兼容性问题。
    # / mkdir + explicit chmod keeps the updater_chmod test seam and avoids
    # ``install -m`` quirks on directory permissions under MSYS.
    if ! mkdir -p "$dir"; then
        fail "cannot create updater run dir $dir" >&2
        return 1
    fi
    if ! updater_chmod 0770 "$dir"; then
        fail "cannot chmod updater run dir $dir to 0770" >&2
        return 1
    fi
    if ! updater_chown "$dir" 0 "$UPDATER_GID"; then
        fail "cannot chown updater run dir $dir to root:$UPDATER_GID" >&2
        return 1
    fi
}

# Curl is constrained to the fixed HTTPS release endpoint and bounded time.
# curl 仅允许固定 HTTPS 发布地址，并设置有界超时与重试。
updater_curl() {
    local url="$1" output="$2" headers="${3:-}" http_status curl_rc=0
    local -a args=(
        curl --fail --location
        --proto '=https' --proto-redir '=https'
        --connect-timeout 10 --max-time 120
        --retry 2 --retry-delay 1
        --output "$output"
        --write-out '%{http_code}'
    )
    if [[ -n "$headers" ]]; then
        args+=(--dump-header "$headers")
    fi
    # --fail makes curl return non-zero for HTTP 4xx/5xx, but --write-out still
    # provides the response status. Capture both independently so callers can
    # distinguish an explicit 404 from transport failure (curl reports 000).
    http_status=$("${args[@]}" "$url") || curl_rc=$?
    http_status=${http_status//$'\r'/}
    if [[ ! "$http_status" =~ ^[0-9]{3}$ ]]; then
        http_status=000
    fi
    UPDATER_LAST_HTTP_STATUS="$http_status"
    [[ "$curl_rc" -eq 0 && "$http_status" =~ ^2[0-9][0-9]$ ]]
}

# Read the already-running image version without requiring a source checkout.
# 读取已运行镜像的实际版本，使最小 Curl + Compose 部署无需源码版本文件。
updater_health_payload() {
    # 探测语义：连接失败是预期分支（daemon 未运行），错误静音由返回码表达。
    curl --fail --silent --show-error \
        --connect-timeout 2 --max-time 5 \
        --header 'Accept: application/json' \
        "$UPDATER_HEALTH_URL" 2>/dev/null
}

# Probe the Host Updater itself. This is deliberately separate from the
# application /health check above: a live UDS listener without matching daemon
# metadata indicates a checkout-replacement orphan and must block a duplicate
# start instead of racing to unlink or bind the same socket.
# Lifecycle safety needs a transport probe, not a health check. Any listener
# that completes an HTTP exchange is live even when it returns 404 or 500.
updater_socket_listener_responds() {
    local http_status curl_rc=0
    # 探测语义：socket 不存在时的 curl 连接错误属预期，静音 stderr。
    if http_status=$(curl --silent --show-error \
        --connect-timeout 2 --max-time 5 \
        --output /dev/null --write-out '%{http_code}' \
        --unix-socket "$UPDATER_SOCKET_PATH" \
        --header 'Accept: application/json' \
        http://localhost/v1/health 2>/dev/null); then
        [[ "$http_status" =~ ^[0-9]{3}$ && "$http_status" != "000" ]]
        return $?
    else
        curl_rc=$?
    fi
    # curl 7 is a failed connect (no listener/stale socket). Once a connection
    # was accepted, malformed, reset, empty, or timed-out HTTP is still proof
    # of a live listener and lifecycle operations must fail closed.
    [[ "$curl_rc" -ne 7 ]]
}

updater_require_root() {
    local uid
    uid=$(updater_current_uid) || return 1
    if [[ "$uid" != "0" ]]; then
        fail "updater lifecycle operation requires root" >&2
        return 1
    fi
}

updater_deployment_is_running() {
    runner_identity_matches
}

updater_require_idle_deployment() {
    if updater_deployment_is_running; then
        fail "deployment is still running in the background; updater lifecycle changes are blocked" >&2
        fail "wait for ./start.sh --status to finish, or explicitly stop it with ./start.sh --stop" >&2
        return 1
    fi
    if runner_pid_is_live; then
        fail "build.pid refers to a live process whose runner identity cannot be verified" >&2
        fail "refusing updater lifecycle changes without matching starttime and command metadata" >&2
        return 1
    fi
}

updater_prepare_stop() {
    if ! updater_socket_listener_responds; then
        return 0
    fi
    if curl --fail --silent --show-error \
        --connect-timeout 2 --max-time 5 \
        --request POST \
        --unix-socket "$UPDATER_SOCKET_PATH" \
        --header 'Accept: application/json' \
        http://localhost/v1/lifecycle/prepare-stop >/dev/null; then
        return 0
    fi
    if updater_socket_listener_responds; then
        fail "updater refused the atomic lifecycle gate; an update may be active or the daemon is incompatible" >&2
        fail "wait for active updates to finish; older daemons must be stopped explicitly before replacement" >&2
        return 1
    fi
}

updater_cancel_stop() {
    if updater_socket_listener_responds; then
        curl --fail --silent --show-error \
            --connect-timeout 2 --max-time 5 \
            --request POST \
            --unix-socket "$UPDATER_SOCKET_PATH" \
            --header 'Accept: application/json' \
            http://localhost/v1/lifecycle/cancel-stop >/dev/null 2>&1 || true
    fi
}

resolve_running_image_version() {
    local payload
    if ! payload=$(updater_health_payload); then
        return 1
    fi
    if [[ "$payload" =~ \"version\"[[:space:]]*:[[:space:]]*\"([0-9]+\.[0-9]+\.[0-9]+)\" ]]; then
        printf '%s\n' "${BASH_REMATCH[1]}"
        return 0
    fi
    return 1
}

updater_sha256() {
    sha256sum -- "$1" | awk '{print $1}'
}

updater_mode_has_no_shared_write() {
    local mode="${1:-}"
    [[ "$mode" =~ ^[0-7]+$ ]] || return 1
    (( (8#$mode & 8#022) == 0 ))
}

updater_mode_is_0700() {
    local mode="${1:-}"
    [[ "$mode" =~ ^[0-7]+$ ]] || return 1
    (( 8#$mode == 8#0700 ))
}

updater_binary_is_safe() {
    local binary="$1" owner mode
    if updater_path_is_symlink "$binary"; then
        return 1
    fi
    [[ -f "$binary" && -x "$binary" ]] || return 1
    if ! owner=$(updater_binary_owner_uid "$binary"); then
        return 1
    fi
    if ! mode=$(updater_binary_mode "$binary"); then
        return 1
    fi
    [[ "$owner" == "0" ]] || return 1
    updater_mode_has_no_shared_write "$mode"
}

updater_directory_is_safe() {
    local directory="$1" exact_mode="${2:-0}" owner mode
    if updater_path_is_symlink "$directory"; then
        return 1
    fi
    [[ -d "$directory" ]] || return 1
    if ! owner=$(updater_directory_owner_uid "$directory"); then
        return 1
    fi
    if ! mode=$(updater_directory_mode "$directory"); then
        return 1
    fi
    [[ "$owner" == "0" ]] || return 1
    if [[ "$exact_mode" == "1" ]]; then
        updater_mode_is_0700 "$mode"
    else
        updater_mode_has_no_shared_write "$mode"
    fi
}

updater_prepare_runtime_tmp() {
    local runtime_tmp="$1"
    if updater_path_is_symlink "$runtime_tmp" || [[ -e "$runtime_tmp" && ! -d "$runtime_tmp" ]]; then
        fail "refusing unsafe updater TMPDIR: $runtime_tmp" >&2
        return 1
    fi
    if [[ ! -e "$runtime_tmp" ]]; then
        if ! mkdir -p "$runtime_tmp"; then
            fail "cannot create updater TMPDIR: $runtime_tmp" >&2
            return 1
        fi
        if ! updater_chown "$runtime_tmp" 0 0 || ! updater_chmod 0700 "$runtime_tmp"; then
            fail "cannot secure updater TMPDIR: $runtime_tmp" >&2
            return 1
        fi
    fi
    if ! updater_directory_is_safe "$runtime_tmp" 1; then
        fail "refusing unsafe updater TMPDIR: $runtime_tmp" >&2
        return 1
    fi
}

updater_cleanup_download_temps() {
    local path
    for path in "$@"; do
        if [[ -n "$path" ]]; then
            rm -f -- "$path" 2>/dev/null || true
        fi
    done
}

updater_close_lock() {
    local lock_fd="${1:-}"
    if [[ "$lock_fd" =~ ^[0-9]+$ ]]; then
        eval "exec ${lock_fd}>&-" 2>/dev/null || true
    fi
}

updater_abort_acquisition() {
    local lock_fd="$1"
    shift
    updater_cleanup_download_temps "$@"
    updater_close_lock "$lock_fd"
}

updater_validate_content_length() {
    local payload="$1" headers="$2" expected actual
    [[ -s "$headers" ]] || return 0
    expected=$(awk '
        BEGIN { IGNORECASE = 1 }
        tolower($1) == "content-length:" {
            value = $2
            gsub(/\r/, "", value)
        }
        END { if (value != "") print value }
    ' "$headers") || return 1
    [[ -z "$expected" ]] && return 0
    [[ "$expected" =~ ^[0-9]+$ ]] || return 1
    actual=$(wc -c < "$payload") || return 1
    actual=${actual//[[:space:]]/}
    [[ "$actual" == "$expected" ]]
}

updater_read_expected_checksum() {
    local sums_file="$1" asset="$2" line filename expected="" count=0
    [[ -f "$sums_file" ]] || {
        fail "checksum file is not a regular file" >&2
        return 1
    }
    while IFS= read -r line || [[ -n "$line" ]]; do
        line=${line%$'\r'}
        [[ -n "$line" ]] || {
            fail "malformed SHA256SUMS line" >&2
            return 1
        }
        if [[ "$line" =~ ^([0-9A-Fa-f]{64})[[:space:]]+\*?([^[:space:]]+)$ ]]; then
            filename="${BASH_REMATCH[2]}"
            if [[ "$filename" == "$asset" ]]; then
                expected="${BASH_REMATCH[1]}"
                count=$((count + 1))
            fi
        else
            fail "malformed SHA256SUMS line" >&2
            return 1
        fi
    done < "$sums_file"
    if [[ "$count" -ne 1 ]]; then
        fail "SHA256SUMS must contain exactly one entry for $asset" >&2
        return 1
    fi
    printf '%s\n' "$expected"
}

updater_prepare_state_dir() {
    local state_dir="$UPDATER_STATE_DIR" owner mode
    # symlink / non-directory → fail-closed (never chmod or chown a symlink target)
    if updater_path_is_symlink "$state_dir" || [[ -e "$state_dir" && ! -d "$state_dir" ]]; then
        fail "refusing unsafe updater state directory: $state_dir" >&2
        return 1
    fi
    if [[ ! -e "$state_dir" ]]; then
        if ! mkdir -p "$state_dir"; then
            fail "cannot create updater state directory: $state_dir" >&2
            return 1
        fi
        if ! updater_chown "$state_dir" 0 0 || ! updater_chmod 0700 "$state_dir"; then
            fail "cannot secure updater state directory: $state_dir" >&2
            return 1
        fi
    else
        # existing directory: must be root-owned with no group/other write.
        # Hardening permissions on a non-root-owned directory would mask a real
        # compromise, so owner is verified first and harden only runs on root-owned dirs.
        if ! owner=$(updater_directory_owner_uid "$state_dir"); then
            fail "cannot inspect updater state directory owner: $state_dir" >&2
            return 1
        fi
        [[ "$owner" == "0" ]] || {
            fail "refusing non-root updater state directory (owner=$owner): $state_dir" >&2
            return 1
        }
        if ! updater_directory_is_safe "$state_dir" 0; then
            fail "refusing unsafe updater state directory (group/other writable): $state_dir" >&2
            return 1
        fi
        if ! updater_chmod 0700 "$state_dir"; then
            fail "cannot harden updater state directory to 0700: $state_dir" >&2
            return 1
        fi
    fi
    # final invariant: directory must be root-owned and exactly 0700
    if ! updater_directory_is_safe "$state_dir" 1; then
        fail "refusing unsafe updater state directory after prepare: $state_dir" >&2
        return 1
    fi
    if ! updater_sync_state_dir "$state_dir"; then
        fail "cannot persist updater state directory metadata: $state_dir" >&2
        return 1
    fi
}

# 最近 stable Release 的 updater 版本（GitHub releases/latest API）。
# development 镜像版本可能超前 stable Release（没有对应的 updater 资产），
# install 下载 404 时回退使用最近 stable 版本的 updater binary。
resolve_latest_stable_updater_version() {
    local payload_file="" headers_file="" tag=""
    payload_file=$(mktemp) || return 1
    headers_file=$(mktemp) || { rm -f -- "$payload_file"; return 1; }
    if ! updater_curl "$UPDATER_RELEASE_API_URL" "$payload_file" "$headers_file"; then
        rm -f -- "$payload_file" "$headers_file"
        return 1
    fi
    rm -f -- "$headers_file"
    tag=$(sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"v\([0-9][0-9.]*\)".*$/\1/p' "$payload_file" | head -n 1)
    rm -f -- "$payload_file"
    if [[ ! "$tag" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        return 1
    fi
    printf '%s\n' "$tag"
}

resolve_updater_app_version() {
    local deploy_mode="" image_version="" running_version="" package_version="" line image version

    if [[ -f "$UPDATER_DEPLOYMENT_ENV_FILE" ]]; then
        while IFS= read -r line || [[ -n "$line" ]]; do
            case "$line" in
                SAKURA_DEPLOY_MODE=*) deploy_mode=${line#SAKURA_DEPLOY_MODE=} ;;
                SAKURA_AI_IMAGE=*)
                    image=${line#SAKURA_AI_IMAGE=}
                    image_version=""
                    if [[ "$image" =~ ^ghcr\.io/sakura520222/sakura-ai:v([0-9]+\.[0-9]+\.[0-9]+)(@sha256:[0-9a-f]{64})?$ ]]; then
                        image_version="${BASH_REMATCH[1]}"
                    elif production_dev_web_reference_is_safe "$image"; then
                        # Select the bootstrap binary, not the running identity.
                        # 开发镜像初装没有 /health 或源码，也可选择 updater 版本。
                        image_version="${image#*-v}"
                        image_version="${image_version%%-*}"
                    fi
                    ;;
            esac
        done < "$UPDATER_DEPLOYMENT_ENV_FILE"
    fi

    case "$deploy_mode" in
        image)
            if [[ -n "$image_version" ]]; then
                version="$image_version"
            elif running_version=$(resolve_running_image_version); then
                version="$running_version"
            fi
            ;;
        source) ;;
        *)
            fail "invalid or missing SAKURA_DEPLOY_MODE in deployment state" >&2
            return 1
            ;;
    esac

    if [[ -z "${version:-}" && -f "$UPDATER_BACKEND_VERSION_FILE" ]]; then
        while IFS= read -r line || [[ -n "$line" ]]; do
            if [[ "$line" =~ ^__version__[[:space:]]*=[[:space:]]*\"([0-9]+\.[0-9]+\.[0-9]+)\"[[:space:]]*$ ]]; then
                package_version="${BASH_REMATCH[1]}"
                break
            fi
        done < "$UPDATER_BACKEND_VERSION_FILE"
    fi

    if [[ "$deploy_mode" == "source" || -z "${version:-}" ]]; then
        version="$package_version"
    fi
    if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        fail "cannot determine concrete Sakura AI version for $deploy_mode deployment" >&2
        return 1
    fi
    printf '%s\n' "$version"
}

updater_uname_s() { uname -s; }
updater_uname_m() { uname -m; }

resolve_updater_asset() {
    local system arch
    if ! system=$(updater_uname_s); then
        fail "cannot determine updater operating system" >&2
        return 1
    fi
    [[ "$system" == "Linux" ]] || {
        fail "updater binary install supports Linux only" >&2
        return 1
    }
    if ! arch=$(updater_uname_m); then
        fail "cannot determine updater architecture" >&2
        return 1
    fi
    case "$arch" in
        x86_64|amd64) printf '%s\n' 'sakura-ai-updater-linux-amd64' ;;
        aarch64|arm64) printf '%s\n' 'sakura-ai-updater-linux-arm64' ;;
        *)
            fail "unsupported updater architecture: $arch" >&2
            return 1
            ;;
    esac
}

install_updater_binary() {
    local binary="$UPDATER_BINARY" lock_path lock_fd=""
    local requested_release="${1:-}" version stable_version asset binary_url sums_url
    local binary_tmp="" sums_tmp="" binary_headers_tmp="" sums_headers_tmp=""
    local expected_hash actual_hash binary_http_status candidate_identity

    # Root gate precedes every filesystem or network operation.
    # root gate 必须早于任何文件系统或网络操作。
    if [[ "$(updater_current_uid)" != "0" ]]; then
        fail "updater binary installation requires root" >&2
        return 1
    fi
    if ! updater_prepare_state_dir; then
        return 1
    fi
    if updater_path_exists "$binary" && ! updater_binary_is_safe "$binary"; then
        fail "refusing unsafe updater executable: $binary" >&2
        return 126
    fi

    lock_path="$UPDATER_STATE_DIR/install.lock"
    if updater_path_is_symlink "$lock_path"; then
        fail "refusing symlinked updater install lock: $lock_path" >&2
        return 1
    fi
    if ! exec {lock_fd}>>"$lock_path"; then
        fail "cannot open updater install lock: $lock_path" >&2
        return 1
    fi
    if ! updater_chmod 0600 "$lock_path"; then
        updater_close_lock "$lock_fd"
        fail "cannot secure updater install lock: $lock_path" >&2
        return 1
    fi
    if ! updater_flock "$lock_fd"; then
        updater_close_lock "$lock_fd"
        fail "updater install already in progress" >&2
        return 1
    fi

    version="$requested_release"
    if [[ -z "$version" ]] && ! version=$(resolve_updater_app_version); then
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        fail "invalid updater Release version" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if ! asset=$(resolve_updater_asset); then
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi

    if ! binary_tmp=$(mktemp "$UPDATER_STATE_DIR/.updater-download.XXXXXX"); then
        fail "cannot create updater binary temporary file" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if ! sums_tmp=$(mktemp "$UPDATER_STATE_DIR/.updater-checksums.XXXXXX"); then
        fail "cannot create updater checksum temporary file" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if ! binary_headers_tmp=$(mktemp "$UPDATER_STATE_DIR/.updater-binary-headers.XXXXXX"); then
        fail "cannot create updater binary header temporary file" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if ! sums_headers_tmp=$(mktemp "$UPDATER_STATE_DIR/.updater-checksum-headers.XXXXXX"); then
        fail "cannot create updater checksum header temporary file" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if ! updater_chmod 0600 "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"; then
        fail "cannot secure updater temporary files; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi

    binary_url="$UPDATER_RELEASE_BASE_URL/v${version}/${asset}"
    sums_url="$UPDATER_RELEASE_BASE_URL/v${version}/SHA256SUMS"
    UPDATER_LAST_HTTP_STATUS=000
    if updater_curl "$binary_url" "$binary_tmp" "$binary_headers_tmp"; then
        :
    else
        binary_http_status="${UPDATER_LAST_HTTP_STATUS:-000}"
        # 目标版本无 Release 资产（development 镜像版本超前 stable 发布）；
        # 回退到最近 stable Release 的 updater binary（updater 随 stable 发布）。
        if [[ "$binary_http_status" == "404" ]] \
            && stable_version=$(resolve_latest_stable_updater_version) \
            && [[ "$stable_version" != "$version" ]]; then
            warn "v${version} 无对应 Release 资产（development 构建超前 stable），回退使用最近 stable v${stable_version} 的 updater" \
                 "No updater exists for v${version}. Using the updater from stable v${stable_version}." >&2
            version="$stable_version"
            binary_url="$UPDATER_RELEASE_BASE_URL/v${version}/${asset}"
            sums_url="$UPDATER_RELEASE_BASE_URL/v${version}/SHA256SUMS"
            UPDATER_LAST_HTTP_STATUS=000
            if ! updater_curl "$binary_url" "$binary_tmp" "$binary_headers_tmp"; then
                fail "updater binary download failed (incl. stable fallback); old binary unchanged" >&2
                updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
                return 1
            fi
        else
            fail "updater binary download failed; old binary unchanged" >&2
            updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
            return 1
        fi
    fi
    if ! updater_validate_content_length "$binary_tmp" "$binary_headers_tmp"; then
        fail "updater binary Content-Length mismatch; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if ! updater_curl "$sums_url" "$sums_tmp" "$sums_headers_tmp"; then
        fail "updater checksum download failed; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if ! updater_validate_content_length "$sums_tmp" "$sums_headers_tmp"; then
        fail "updater checksum Content-Length mismatch; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi

    if ! expected_hash=$(updater_read_expected_checksum "$sums_tmp" "$asset"); then
        fail "invalid updater SHA256SUMS; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if ! actual_hash=$(updater_sha256 "$binary_tmp"); then
        fail "cannot checksum updater binary; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    actual_hash=${actual_hash//$'\r'/}
    if [[ ! "$actual_hash" =~ ^[0-9A-Fa-f]{64}$ ]] || [[ "${actual_hash,,}" != "${expected_hash,,}" ]]; then
        fail "updater checksum mismatch; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi

    # Pre-commit: secure and fsync the temp inode before touching final path.
    # 提交前先完成权限、inode 安全检查和临时文件 fsync，绝不触碰 final。
    if ! updater_chmod 0700 "$binary_tmp"; then
        fail "cannot make updater temporary binary executable; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if ! updater_binary_is_safe "$binary_tmp"; then
        fail "updater temporary binary failed safety validation; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    # Verify the checksummed candidate before replacing the installed binary,
    # including a stable fallback for an unreleased development version.
    if ! candidate_identity=$(TMPDIR="$UPDATER_STATE_DIR" "$binary_tmp" --identity) \
        || ! updater_identity_compatible <<< "$candidate_identity"; then
        fail "下载的 Host Updater 不满足当前三镜像部署 contract；旧 binary 保持不变。请使用包含兼容 Updater 的 Release。" \
             "The downloaded Host Updater is incompatible with the current three-image deployment. Install a compatible release." >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if [[ -n "$requested_release" ]] \
        && ! updater_identity_is_current "$requested_release" "$candidate_identity"; then
        fail "下载的 Host Updater 发布构建过旧或身份无效；旧 binary 保持不变" \
             "The downloaded Host Updater is too old or its release identity is invalid. The installed binary was preserved." >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if ! updater_sync_temp "$binary_tmp"; then
        fail "updater temporary binary fsync failed; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if updater_path_exists "$binary" && ! updater_binary_is_safe "$binary"; then
        fail "refusing unsafe updater executable at commit point; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 126
    fi
    if ! updater_mv "$binary_tmp" "$binary"; then
        fail "atomic updater binary install failed; old binary unchanged" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    binary_tmp=""

    # Rename is the commit point; directory metadata durability is a post-commit gate.
    # rename 是提交点；目录 metadata durability 属于提交后的独立门禁。
    if ! updater_sync_state_dir "$UPDATER_STATE_DIR"; then
        fail "updater durability failure: new inode may already be installed; backend install skipped" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi
    if ! updater_binary_is_safe "$binary"; then
        fail "post-commit final safety failure: new inode may already be installed; backend install skipped" >&2
        updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
        return 1
    fi

    updater_abort_acquisition "$lock_fd" "$binary_tmp" "$sums_tmp" "$binary_headers_tmp" "$sums_headers_tmp"
    return 0
}

updater_backend() {
    local action="$1"
    shift
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    local runtime_tmp="$UPDATER_STATE_DIR/tmp"
    if updater_binary_is_safe "$binary"; then
        if ! updater_prepare_runtime_tmp "$runtime_tmp"; then
            return 1
        fi
        TMPDIR="$runtime_tmp" "$binary" backend "$action" \
            --startup-timeout "$UPDATER_STARTUP_TIMEOUT" "$@"
    elif [[ "${SAKURA_UPDATER_DEV:-0}" == "1" ]]; then
        "${SAKURA_UPDATER_PYTHON:-python3}" -m sakura_ai_updater backend "$action" \
            --startup-timeout "$UPDATER_STARTUP_TIMEOUT" "$@"
    elif updater_path_exists "$binary"; then
        fail "refusing unsafe updater executable: $binary" >&2
        return 126
    else
        fail "updater executable not installed: $binary" >&2
        return 127
    fi
}

# 生产 image 部署的唯一启动入口：渲染、安装、enable 并启动 systemd unit。
# service-install 由当前 binary 执行；旧 release 不认识该子命令时必须失败，
# 不能回退到手动 daemon 后宣称宿主机重启可自启。
updater_service_install() {
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    local service_rc

    updater_require_systemd || return $?
    select_compose_from_deployment_mode || return $?
    if updater_backend service-install \
        --state-dir "$UPDATER_STATE_DIR" \
        --socket-path "$UPDATER_SOCKET_PATH" \
        --binary-path "$binary" \
        --compose-file "$COMPOSE_FILE" \
        --deployment-env "$UPDATER_DEPLOYMENT_ENV_FILE" "$@"; then
        ok "updater systemd service 已安装、启用并启动" "Installed, enabled and started the updater systemd service."
        return 0
    else
        service_rc=$?
    fi
    fail "updater systemd service-install 失败；未能确认服务已启用并运行，请检查 systemctl（当前 binary 可能不支持 service-install）" \
         "Could not confirm that the updater systemd service is enabled and running. Check systemctl and the installed binary's service-install support." >&2
    fail "请先升级到包含 systemd service lifecycle 的 updater release，再运行: sudo ./start.sh updater reinstall" \
         "Install an updater release with systemd service support and run sudo ./start.sh updater reinstall." >&2
    return "$service_rc"
}

# 生产卸载必须先让 updater 自己执行 systemctl stop/disable、删除 unit 并
# daemon-reload，再删除 binary；否则 enabled unit 会在下次启动时留下悬空 Exec。
updater_service_uninstall() {
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    local service_rc

    updater_require_systemd || return $?
    if updater_backend service-uninstall \
        --state-dir "$UPDATER_STATE_DIR" \
        --socket-path "$UPDATER_SOCKET_PATH" \
        --binary-path "$binary" "$@"; then
        if updater_systemd_unit_exists; then
            fail "updater service-uninstall returned success but unit still exists; refusing to delete binary" >&2
            return 1
        fi
        if ! updater_systemd_remove_residual_enable_link; then
            return 1
        fi
        ok "updater systemd service 已停止、禁用并清理" "Stopped, disabled and removed the updater systemd service."
        return 0
    else
        service_rc=$?
    fi
    fail "updater systemd service-uninstall 失败；binary 保留以便恢复，unit 清理状态需检查 systemctl" \
         "Could not remove the updater systemd service. The binary is available for recovery. Inspect the unit through systemctl." >&2
    fail "请升级到包含 systemd service lifecycle 的 updater release，再运行: sudo ./start.sh updater uninstall" \
         "Install an updater release with systemd service support and run sudo ./start.sh updater uninstall." >&2
    return "$service_rc"
}

cmd_updater_install() {
    updater_install_release "" "$@"
}

updater_install_release() {
    local release="$1"
    shift
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    local was_running=0
    local uid

    # Production entry is gated before any binary/path filesystem inspection.
    # production 入口先做 root gate，避免非 root 触碰 updater 路径。
    uid=$(updater_current_uid) || return 1
    if [[ "$uid" != "0" ]]; then
        fail "updater install requires root" >&2
        return 1
    fi

    # systemd 是 image 生产部署的自启保证；先检测宿主能力，避免下载/替换
    # binary 后才发现无法安装托管 unit。
    if updater_uses_systemd; then
        updater_require_systemd || return $?
    fi

    if [[ "${SAKURA_UPDATER_DEV:-0}" == "1" ]]; then
        if updater_backend install \
            --state-dir "$UPDATER_STATE_DIR" \
            --socket-path "$UPDATER_SOCKET_PATH" \
            --binary-path "$binary" "$@"; then
            return 0
        else
            local dev_install_rc=$?
            return "$dev_install_rc"
        fi
    fi

    # 手动 install 路径（如最小 curl+compose 部署后补装 updater）同样可能面对
    # Docker 自动补建的 root:root run dir；先收敛为受管形态再交给 backend，
    # 与 build_runner 中 compose up 前的预置保持同一契约。
    # / Manual installs (e.g. after a minimal curl+compose deploy) can face the
    # same Docker auto-created run dir; converge it before the backend install.
    if ! updater_prepare_run_dir; then
        return 1
    fi

    if updater_binary_is_safe "$binary"; then
        if updater_backend is-running \
            --state-dir "$UPDATER_STATE_DIR" \
            --socket-path "$UPDATER_SOCKET_PATH" \
            --binary-path "$binary" >/dev/null 2>&1; then
            was_running=1
        fi
        if install_updater_binary "$release"; then
            :
        else
            local install_rc=$?
            return "$install_rc"
        fi
        if updater_backend install \
            --state-dir "$UPDATER_STATE_DIR" \
            --socket-path "$UPDATER_SOCKET_PATH" \
            --binary-path "$binary" "$@"; then
            :
        else
            local existing_backend_rc=$?
            return "$existing_backend_rc"
        fi
    elif updater_path_exists "$binary"; then
        fail "refusing unsafe updater executable: $binary" >&2
        return 126
    else
        if install_updater_binary "$release"; then
            :
        else
            local install_rc=$?
            return "$install_rc"
        fi
        if updater_backend install \
            --state-dir "$UPDATER_STATE_DIR" \
            --socket-path "$UPDATER_SOCKET_PATH" \
            --binary-path "$binary" "$@"; then
            :
        else
            local acquired_backend_rc=$?
            return "$acquired_backend_rc"
        fi
    fi

    if [[ "$was_running" -eq 1 ]]; then
        # Installing a new inode must retain the historical restart-required
        # contract.  service-install does not request a stop; backend start is
        # identity-gated and fails closed if an unmanaged listener is present.
        if updater_uses_systemd; then
            if updater_service_install "$@"; then
                :
            else
                local service_rc=$?
                return "$service_rc"
            fi
        fi
        warn "updater binary installed while daemon was already running; restart-required (not restarting automatically)" >&2
        return 0
    fi
    # 安装完成后自动拉起 daemon（daemon 未运行时；与 ensure_updater_running
    # 的引导语义一致，避免"已安装但未运行"的中间状态）。用户参数（如
    # --startup-timeout）必须随拉起路径透传到 service-install / 手动 start。
    if updater_start_daemon "$@"; then
        :
    else
        warn "updater 已安装但 daemon 启动失败" "The updater is installed, but the daemon failed to start." >&2
        return 1
    fi
}

updater_existing_state_dir_is_safe() {
    local state_dir="$UPDATER_STATE_DIR" owner
    if ! updater_path_exists "$state_dir"; then
        return 0
    fi
    if updater_path_is_symlink "$state_dir" || [[ ! -d "$state_dir" ]]; then
        fail "refusing unsafe updater state directory: $state_dir" >&2
        return 1
    fi
    if ! owner=$(updater_directory_owner_uid "$state_dir") || [[ "$owner" != "0" ]]; then
        fail "refusing non-root updater state directory: $state_dir" >&2
        return 1
    fi
    if ! updater_directory_is_safe "$state_dir" 0; then
        fail "refusing group/other-writable updater state directory: $state_dir" >&2
        return 1
    fi
}

stop_verified_updater() {
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    if updater_binary_is_safe "$binary"; then
        updater_backend stop \
            --state-dir "$UPDATER_STATE_DIR" \
            --socket-path "$UPDATER_SOCKET_PATH" \
            --binary-path "$binary" || return $?
    elif [[ "${SAKURA_UPDATER_DEV:-0}" == "1" ]] && ! updater_path_exists "$binary"; then
        updater_backend stop \
            --state-dir "$UPDATER_STATE_DIR" \
            --socket-path "$UPDATER_SOCKET_PATH" \
            --binary-path "$binary" || return $?
    elif updater_path_exists "$binary"; then
        fail "refusing to execute unsafe updater binary while stopping: $binary" >&2
        return 126
    fi
    if updater_socket_listener_responds; then
        fail "updater socket is still live after stop; refusing to replace or remove files" >&2
        fail "inspect the verified listener with: sudo ss -xlpn | grep -F '$UPDATER_SOCKET_PATH'" >&2
        return 1
    fi
}

cmd_updater_reinstall() {
    updater_reinstall_release "" "$@"
}

updater_reinstall_release() {
    local release="$1"
    shift
    local was_running=0 install_rc=0 start_rc=0 stop_rc=0 service_required=0
    updater_require_root || return $?
    updater_require_idle_deployment || return $?
    # Do this before the maintenance stop: a production binary must not be
    # taken offline on a host that cannot install/operate its required unit.
    if updater_uses_systemd; then
        updater_require_systemd || return $?
    fi
    if updater_systemd_unit_needs_cleanup; then
        service_required=1
    fi
    if updater_socket_listener_responds; then
        was_running=1
    fi
    updater_prepare_stop || return $?
    if [[ "$service_required" -eq 1 ]]; then
        if updater_systemd_stop_for_reinstall; then
            :
        else
            stop_rc=$?
            updater_cancel_stop
            return "$stop_rc"
        fi
    fi
    if stop_verified_updater; then
        :
    else
        stop_rc=$?
        updater_cancel_stop
        return "$stop_rc"
    fi
    # 用户参数（如 --startup-timeout）必须贯穿 install 与恢复/拉起两阶段，
    # 否则 reinstall 渲染出的 unit 回退默认值。
    if updater_install_release "$release" "$@"; then
        :
    else
        install_rc=$?
        if [[ "$was_running" -eq 1 ]]; then
            warn "updater reinstallation failed; restarting the preserved installed binary" >&2
            if ! ensure_updater_running "$@"; then
                fail "updater reinstallation failed and the preserved daemon could not be restarted" >&2
            fi
        fi
        return "$install_rc"
    fi
    if ensure_updater_running "$@"; then
        :
    else
        start_rc=$?
        return "$start_rc"
    fi
    ok "updater 已重新安装并启动" "Reinstalled and started the updater."
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    updater_backend status \
        --state-dir "$UPDATER_STATE_DIR" \
        --socket-path "$UPDATER_SOCKET_PATH" \
        --binary-path "$binary"
}

cmd_updater_uninstall() {
    local stop_rc=0
    local service_required=0
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    updater_require_root || return $?
    updater_require_idle_deployment || return $?
    updater_existing_state_dir_is_safe || return $?
    if [[ "$binary" != "$UPDATER_STATE_DIR/sakura-ai-updater" ]]; then
        fail "refusing unexpected updater binary path during uninstall: $binary" >&2
        return 1
    fi
    # A unit can outlive deployment-mode metadata (for example after a partial
    # restore), so its exact installed path also triggers service cleanup.
    if updater_systemd_unit_needs_cleanup; then
        service_required=1
        updater_require_systemd || return $?
        if ! updater_path_exists "$binary"; then
            fail "updater systemd unit still exists but updater binary is missing; refusing to claim uninstall succeeded" >&2
            fail "restore a matching updater release, then run: sudo ./start.sh updater uninstall" >&2
            return 1
        fi
    fi
    updater_prepare_stop || return $?
    # Keep the binary until service-uninstall has stopped/disabled the unit and
    # removed its Exec paths.  An old release that lacks this subcommand fails
    # here and leaves both binary and unit recoverable for an upgrade.  The
    # systemd stop must happen before any raw backend stop: a timeout followed
    # by SIGKILL can otherwise trigger Restart=on-failure and reopen the socket.
    if [[ "$service_required" -eq 1 ]]; then
        if updater_service_uninstall; then
            :
        else
            stop_rc=$?
            updater_cancel_stop
            return "$stop_rc"
        fi
        if updater_socket_listener_responds; then
            fail "updater socket is still live after service-uninstall; refusing to remove binary" >&2
            updater_cancel_stop
            return 1
        fi
    elif stop_verified_updater; then
        :
    else
        stop_rc=$?
        updater_cancel_stop
        return "$stop_rc"
    fi

    # Only exact, updater-owned paths under the verified state directory are removed.
    rm -f -- \
        "$binary" \
        "$UPDATER_STATE_DIR/daemon-meta.json" \
        "$UPDATER_STATE_DIR/updater.log" \
        "$UPDATER_STATE_DIR/updater.lock" \
        "$UPDATER_STATE_DIR/update-state.json" \
        "$UPDATER_STATE_DIR/install.lock"
    rm -rf -- "$UPDATER_STATE_DIR/tmp"
    rmdir -- "$UPDATER_STATE_DIR" 2>/dev/null || true
    if [[ -S "$UPDATER_SOCKET_PATH" || -L "$UPDATER_SOCKET_PATH" ]]; then
        rm -f -- "$UPDATER_SOCKET_PATH"
    fi
    ok "updater 已卸载" "Uninstalled the updater."
}

# 拉起 updater daemon（install 与 ensure_updater_running 共用；避免递归）。
updater_start_daemon() {
    if updater_uses_systemd; then
        updater_service_install "$@"
        return $?
    fi
    select_compose_from_deployment_mode
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    if ! updater_backend start \
        --state-dir "$UPDATER_STATE_DIR" \
        --socket-path "$UPDATER_SOCKET_PATH" \
        --binary-path "$binary" \
        --compose-file "$COMPOSE_FILE" \
        --deployment-env "$UPDATER_DEPLOYMENT_ENV_FILE" "$@"; then
        fail "updater 启动失败" "Could not start the updater." >&2
        fail "  若无 binary，设 SAKURA_UPDATER_DEV=1 用源码模式" "  Set SAKURA_UPDATER_DEV=1 for source mode when no binary is installed." >&2
        return 1
    fi
    ok "updater daemon 已运行" "The updater daemon is running."
}

# 生产 + unit 已加载时必须经 systemctl stop：裸 backend stop 在 daemon 超过
# SIGTERM 窗口后自行升格 SIGKILL，Restart=on-failure 会把该信号死亡视为失败并
# 拉回 daemon——stop 报成功但服务数秒后复活。stop job 期间 ExecStop 的完整
# 清理阶梯（SIGTERM→SIGKILL）不会触发重启。dev 模式与未加载 unit（手动
# daemon / 残留清理）保留裸 backend stop。
# LoadState=loaded 不证明 systemd 拥有 daemon：unit loaded 但 inactive 时，
# unit 外手动拉起的 daemon 不受 stop job 影响。stop job 完成后探测 socket，
# 仍有监听即回落裸 backend stop——此时 unit 已 inactive，SIGKILL 升格不可能
# 被 Restart=on-failure 复活。
# / Route production stops through systemd's stop job; the raw backend stop is
# reserved for dev mode and fallback cleanup of daemons outside systemd.  A
# loaded unit is not proof of daemon ownership: probe the socket after the
# stop job and fall back to the raw backend stop while a listener survives,
# safe because the unit is inactive by then and cannot revive the daemon.
updater_stop_daemon() {
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    if updater_uses_systemd && updater_systemd_unit_is_loaded; then
        if systemctl stop "$UPDATER_SYSTEMD_UNIT_NAME"; then
            :
        else
            fail "无法停止 updater systemd service（systemctl stop 失败）" "Could not stop the updater systemd service. systemctl stop failed." >&2
            return 1
        fi
        if updater_socket_listener_responds; then
            warn "updater socket 仍在监听（unit 外手动 daemon）；执行裸 backend stop 兜底" \
                 "The updater socket still has a listener outside the systemd unit. Stopping the manual daemon." >&2
        else
            ok "updater systemd service 已停止" "Stopped the updater systemd service."
            return 0
        fi
    fi
    updater_backend stop \
        --state-dir "$UPDATER_STATE_DIR" \
        --socket-path "$UPDATER_SOCKET_PATH" \
        --binary-path "$binary" "$@"
}

ensure_updater_running() {
    local read_only_status=0
    if [[ "${1:-}" == "--status" ]]; then
        read_only_status=1
        shift
    fi
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"

    if updater_backend is-running \
        --state-dir "$UPDATER_STATE_DIR" \
        --socket-path "$UPDATER_SOCKET_PATH" \
        --binary-path "$binary" >/dev/null 2>&1; then
        # `status` is a snapshot operation.  It must not install/enable a unit
        # as a side effect when the daemon is already alive.
        if [[ "$read_only_status" -eq 1 ]]; then
            return 0
        fi
        if updater_uses_systemd; then
            updater_service_install "$@"
            return $?
        fi
        return 0
    fi
    if [[ "$read_only_status" -eq 1 ]] && updater_uses_systemd; then
        warn "host updater daemon 未运行；status 不会安装或启用 systemd service" \
             "The Host Updater daemon is stopped. The status command only reports its state." >&2
        return 1
    fi
    if updater_socket_listener_responds; then
        fail "updater socket is live but daemon metadata is missing or stale; refusing duplicate start" >&2
        fail "stop the verified listener process, then run: sudo ./start.sh updater install && sudo ./start.sh updater start" >&2
        return 1
    fi
    warn "updater daemon 未运行，正在拉起..." "The updater daemon is stopped. Starting it now."

    local install_rc
    if updater_binary_is_safe "$binary"; then
        if updater_backend install \
            --state-dir "$UPDATER_STATE_DIR" \
            --socket-path "$UPDATER_SOCKET_PATH" \
            --binary-path "$binary" "$@"; then
            :
        else
            install_rc=$?
            fail "updater bootstrap failed; see previous error" >&2
            return "$install_rc"
        fi
    elif [[ "${SAKURA_UPDATER_DEV:-0}" == "1" ]]; then
        if updater_backend install \
            --state-dir "$UPDATER_STATE_DIR" \
            --socket-path "$UPDATER_SOCKET_PATH" \
            --binary-path "$binary" "$@"; then
            :
        else
            install_rc=$?
            fail "updater bootstrap failed; see previous error" >&2
            return "$install_rc"
        fi
    elif updater_path_exists "$binary"; then
        fail "refusing unsafe updater executable: $binary" >&2
        return 126
    else
        # cmd_updater_install 成功即已完成安装并启动 daemon，直接返回。
        # / Fresh-acquisition delegation must carry the caller's flags too.
        if cmd_updater_install "$@"; then
            return 0
        else
            install_rc=$?
            fail "updater bootstrap failed; see previous error" >&2
            return "$install_rc"
        fi
    fi

    updater_start_daemon "$@"
}

cmd_updater() {
    local action="${1:-status}"
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    shift || true
    case "$action" in
        install)
            cmd_updater_install "$@"
            ;;
        reinstall)
            cmd_updater_reinstall "$@"
            ;;
        uninstall)
            cmd_updater_uninstall "$@"
            ;;
        start)
            ensure_updater_running "$@"
            ;;
        stop)
            updater_stop_daemon "$@"
            ;;
        status|is-running)
            updater_backend "$action" \
                --state-dir "$UPDATER_STATE_DIR" \
                --socket-path "$UPDATER_SOCKET_PATH" \
                --binary-path "$binary" "$@"
            ;;
        *)
            fail "未知 updater 子命令: $action" "Unknown updater subcommand: $action"
            ui_print "用法: ./start.sh updater [install|reinstall|uninstall|start|stop|status|is-running]" \
                     "Usage: ./start.sh updater [install|reinstall|uninstall|start|stop|status|is-running]" >&2
            return 1
            ;;
    esac
}

# ============================================================
# 检测 docker compose
# ============================================================

detect_compose() {
    local env_file_opt=""
    local project_opt=""
    if [[ -f "$DEPLOYMENT_ENV_FILE" ]]; then
        env_file_opt="--env-file $DEPLOYMENT_ENV_FILE"
    fi
    if [[ -n "$COMPOSE_PROJECT" ]]; then
        project_opt="--project-name $COMPOSE_PROJECT"
    fi
    if docker compose version &>/dev/null; then
        echo "docker compose $env_file_opt $project_opt -f $COMPOSE_FILE"
    elif command -v docker-compose &>/dev/null; then
        fail "Docker Compose V2 is required; install the 'docker compose' plugin (docker-compose V1 cannot run the Host Updater)" >&2
        echo ""
    else
        echo ""
    fi
}

# ============================================================
# 子命令: --status
# ============================================================

cmd_status() {
    local build_active=0 runner_verified=0
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    if is_running; then
        build_active=1
        runner_verified=1
    elif runner_pid_is_live; then
        build_active=1
        warn "build.pid is live but runner identity is unverified; lifecycle signals are disabled"
    fi

    # updater daemon 状态快照。构建仍在运行或应用尚未健康时只报告状态，不提前
    # acquisition；image :latest 必须等 /health 提供具体版本后才能安全安装。
    if updater_backend is-running \
        --state-dir "$UPDATER_STATE_DIR" \
        --socket-path "$UPDATER_SOCKET_PATH" \
        --binary-path "$binary" >/dev/null 2>&1; then
        ok "host updater daemon 运行中" "The Host Updater daemon is running."
    else
        if [[ "$build_active" -eq 1 ]]; then
            warn "host updater daemon 未运行；部署仍在进行，等待应用健康后再恢复" \
                 "The Host Updater daemon is stopped. Recovery will wait until this deployment is healthy."
        elif updater_binary_is_safe "${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}" \
            || [[ "${SAKURA_UPDATER_DEV:-0}" == "1" ]] \
            || updater_path_exists "${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"; then
            if ensure_updater_running --status; then
                ok "host updater daemon 运行中" "The Host Updater daemon is running."
            else
                warn "host updater daemon 不可用" "The Host Updater daemon is unavailable."
            fi
        elif updater_health_payload >/dev/null 2>&1; then
            if ensure_updater_running --status; then
                ok "host updater daemon 运行中" "The Host Updater daemon is running."
            else
                warn "host updater daemon 不可用" "The Host Updater daemon is unavailable."
            fi
        else
            warn "host updater daemon 未运行；应用尚未健康，暂不尝试安装 updater" \
                 "The Host Updater daemon is stopped. It will be installed after the app is healthy."
        fi
    fi

    # Report sandboxd independently.  Status is read-only: unlike the Web
    # start path it never bootstraps a missing daemon or touches its state.
    sandbox_status

    if [[ "$build_active" -eq 1 ]]; then
        local pid
        pid=$(runner_read_pid)
        local phase
        phase=$(get_phase)
        echo ""
        info "构建进程正在运行 (PID: $pid, 阶段: $phase)" "The build runner is active (PID $pid, phase $phase)."
        echo ""
        ui_print "最近日志 (最后 20 行):" "Recent logs · last 20 lines"
        echo "──────────────────────────"
        tail -20 "$BUILD_LOG" 2>/dev/null || ui_print "(无日志)" "(No logs)"
        echo "──────────────────────────"
        echo ""
        ui_print "使用 ./start.sh --attach 查看完整实时日志" "Run ./start.sh --attach to follow the live logs."
        if [[ "$runner_verified" -ne 1 ]]; then
            warn "该进程缺少匹配的 starttime/command 元数据；请人工检查，脚本不会向其发送信号" \
                 "The runner process identity could not be verified from its start time and command. Inspect it manually."
        fi
    else
        local phase result
        phase=$(get_phase)
        result=$(get_result)
        echo ""
        if [[ "$phase" == "done" ]]; then
            ok "上次启动流程已完成" "The last deployment completed."
        elif [[ "$phase" == "none" ]]; then
            info "尚未运行过启动流程" "No deployment has been run."
        else
            warn "上次流程在阶段 [$phase] 结束 (结果: ${result:-未知})" "The last run ended in phase $phase (result: ${result:-unknown})."
            ui_print "  重新运行 ./start.sh 可从中断处继续" "  Rerun ./start.sh to resume from the last completed step."
        fi
        echo ""
    fi
}

# ============================================================
# 子命令: --attach
# ============================================================

tail_build_log_until_runner_exits() {
    local pid="$1" interrupted=0
    trap 'interrupted=1' INT
    if tail --help 2>&1 | grep -q -- '--pid'; then
        tail --pid="$pid" -f "$BUILD_LOG" || true
    else
        # BSD tail 没有 --pid；保留原有的跟随行为，由 Ctrl+C 返回。
        tail -f "$BUILD_LOG" || true
    fi
    trap - INT
    [[ "$interrupted" -eq 0 ]]
}

show_setup_token_after_completed_deployment() {
    [[ "$(get_phase)" == "done" ]] || return 0
    show_current_setup_token
}

cmd_attach() {
    if ! is_running; then
        if runner_pid_is_live; then
            fail "build.pid refers to a live process whose runner identity cannot be verified"
            exit 1
        fi
        fail "没有正在进行的构建进程" "No build is running."
        exit 1
    fi
    local pid
    pid=$(runner_read_pid)
    info "附加到构建日志 (Ctrl+C 退出查看，不会中断构建)..." "Following build logs. Press Ctrl+C to leave the build running in the background."
    if tail_build_log_until_runner_exits "$pid"; then
        show_setup_token_after_completed_deployment
    fi
}

# ============================================================
# 子命令: --stop
# ============================================================

cmd_stop() {
    if ! is_running; then
        if runner_pid_is_live; then
            fail "build.pid refers to a live process whose runner identity cannot be verified"
            exit 1
        fi
        fail "没有正在进行的构建进程" "No build is running."
        exit 1
    fi
    local pid
    pid=$(runner_read_pid)
    info "正在终止构建进程 (PID: $pid)..." "Stopping the build runner (PID $pid)…"
    runner_identity_matches || {
        fail "refusing to signal an unverified build runner"
        exit 1
    }
    # Signal the process group first while the verified session leader exists;
    # signalling the leader first could let it exit before its children receive TERM.
    kill -TERM -- -"$pid" 2>/dev/null || true
    runner_identity_matches && kill -TERM "$pid" 2>/dev/null || true
    sleep 1
    if runner_identity_matches; then
        kill -KILL -- -"$pid" 2>/dev/null || true
        runner_identity_matches && kill -KILL "$pid" 2>/dev/null || true
    fi
    clear_runner_identity
    ok "已终止" "The build runner stopped."
}

# ============================================================
# 主流程: 后台构建 runner
# ============================================================

build_runner() {
    local rebuild=$1 prod=$2
    local need_build=false
    local need_pip=false
    local current_hash=""
    local dockerfile_hash=""

    if [[ "$prod" == "true" && -n "${PRODUCTION_STAGED_ENV_FILE:-}" ]]; then
        [[ -f "$PRODUCTION_STAGED_ENV_FILE" ]] || {
            fail "production deployment stage disappeared before runner start" >&2
            return 1
        }
        DEPLOYMENT_ENV_FILE="$PRODUCTION_STAGED_ENV_FILE"
    fi

    # runner 会重新 source start.sh，因此必须从持久化状态恢复 Compose 文件和项目。
    select_compose_for_operation "$prod" true || return 1

    COMPOSE=$(detect_compose)
    if [[ -z "$COMPOSE" ]]; then
        fail "Docker Compose 未安装" "Docker Compose is required."
        set_phase "preflight" "fail"
        return 1
    fi

    # --- preflight ---
    set_phase "preflight"
    local storage_mode="source"
    if [[ "$prod" == "true" ]]; then
        storage_mode="image"
    fi
    if ! prepare_deployment_storage "$storage_mode"; then
        set_phase "preflight" "fail"
        return 1
    fi

    # sandboxd must be healthy before any Web container is started when the
    # host has selected the sandbox backend.  An ordinary non-root source
    # checkout, an explicit local backend, or a disabled Agent may start the
    # Web service without the root-owned sidecar; Agent admission then fails
    # closed until an administrator starts sandboxd explicitly.
    if sandbox_lifecycle_enabled "$prod"; then
        sandbox_require_root || {
            set_phase "preflight" "fail"
            return 1
        }
        if [[ "$prod" == "true" ]]; then
            info "生产模式：延迟 sandboxd 启动，待 Web/sandboxd/runner 全部拉取并校验后提交部署状态" \
                 "Production mode will start sandboxd and commit the deployment after all three images are downloaded and verified."
        elif ! ensure_sandboxd_running "$prod"; then
            set_phase "preflight" "fail"
            return 1
        fi
    else
        info "跳过 sandboxd 生命周期（source/local 或 Agent 已禁用）" "Skipping standalone sandboxd for source/local or disabled Agent mode."
    fi

    if $prod; then
        # 生产模式：镜像不可变，跳过本地构建判定（requirements/Dockerfile 哈希），
        # 直接拉取 GHCR 已发布镜像；--rebuild 仅表示重新 up -d 拉取最新镜像
        info "生产模式：跳过本地构建，直接拉取镜像" "Production mode will pull images from the registry."
    else
        if [[ -f "requirements.txt" ]]; then
            current_hash=$(md5sum requirements.txt | awk '{print $1}')
        fi
        if [[ -f "docker/Dockerfile" ]]; then
            dockerfile_hash=$(md5sum docker/Dockerfile | awk '{print $1}')
        fi

        if [[ "$rebuild" == "true" ]]; then
            info "强制重建模式" "Forcing an image rebuild."
            need_build=true
        elif [[ ! -f "$HASH_FILE" ]]; then
            info "首次部署，需要构建镜像" "Building images for the first deployment."
            need_build=true
        elif [[ -f "$DOCKERFILE_HASH_FILE" ]] && [[ "$dockerfile_hash" != "$(cat "$DOCKERFILE_HASH_FILE")" ]]; then
            info "检测到 Dockerfile 变更，需要重建镜像" "The Dockerfile changed. Rebuilding images."
            need_build=true
        elif [[ "$current_hash" != "$(cat "$HASH_FILE")" ]]; then
            info "检测到依赖变更，将使用临时容器安装新依赖" "Dependencies changed. Installing them in a temporary container."
            need_pip=true
        else
            ok "依赖未变更，跳过构建" "Dependencies are up to date."
        fi
    fi

    # 两个 compose 都 bind 挂载 /run/sakura-ai；必须先于任何 ``$COMPOSE up``
    # 预置受管形态，否则 Docker 自动补建的 root:root 0755 目录会让后续
    # updater install 的 fail-closed 接管校验必然失败（全新宿主机必现）。
    # / Both compose files bind-mount /run/sakura-ai; shape it before any
    # ``$COMPOSE up`` or Docker's auto-created root:root 0755 source directory
    # breaks the updater install's fail-closed adoption check.
    if ! updater_prepare_run_dir; then
        set_phase "start" "fail"
        return 1
    fi

    # --- build ---
    if $need_build; then
        set_phase "build"
        info "停止现有容器..." "Stopping existing containers…"
        $COMPOSE down >> "$BUILD_LOG" 2>&1 || true

        info "构建并启动服务..." "Building images and starting services…"
        if $COMPOSE up -d --build >> "$BUILD_LOG" 2>&1; then
            echo "$current_hash" > "$HASH_FILE"
            [[ -n "$dockerfile_hash" ]] && echo "$dockerfile_hash" > "$DOCKERFILE_HASH_FILE"
            ok "镜像构建完成，依赖哈希已更新" "Built images and recorded the dependency hash."
        else
            set_phase "build" "fail"
            return 1
        fi
    # --- pip install ---
    elif $need_pip; then
        set_phase "pip"
        info "停止现有容器..." "Stopping existing containers…"
        $COMPOSE down >> "$BUILD_LOG" 2>&1 || true

        info "在临时容器内安装新依赖..." "Installing dependencies in a temporary container…"
        local temp_container="sakura-ai-pip-${current_hash:0:8}"
        local image_tag="sakura-ai:pip-${current_hash:0:8}"
        docker rm -f "$temp_container" >/dev/null 2>&1 || true

        if docker run --name "$temp_container" \
            -v "$(pwd)/requirements.txt:/app/requirements.txt:ro" \
            sakura-ai:latest \
            sh -c "pip install -r /app/requirements.txt" >> "$BUILD_LOG" 2>&1; then

            info "将依赖写入镜像 $image_tag ..." "Adding dependencies to image $image_tag…"
            docker commit \
                --change 'CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]' \
                "$temp_container" "$image_tag" >> "$BUILD_LOG" 2>&1
            docker tag "$image_tag" sakura-ai:latest >> "$BUILD_LOG" 2>&1
            docker rm -f "$temp_container" >/dev/null 2>&1 || true
            echo "$current_hash" > "$HASH_FILE"
            ok "依赖安装完成，镜像已更新" "Installed dependencies and updated the image."

            set_phase "start"
            info "启动服务（已更新依赖镜像）..." "Starting services with the updated image…"
            $COMPOSE up -d >> "$BUILD_LOG" 2>&1
        else
            warn "临时容器 pip install 失败，自动回退到重建镜像..." "Dependency installation in the temporary container failed. Rebuilding the image."
            docker rm -f "$temp_container" >/dev/null 2>&1 || true
            if $COMPOSE up -d --build >> "$BUILD_LOG" 2>&1; then
                echo "$current_hash" > "$HASH_FILE"
                ok "镜像重建完成，依赖哈希已更新" "Rebuilt the image and recorded the dependency hash."
            else
                set_phase "pip" "fail"
                return 1
            fi
        fi
    # --- prod: 拉取 GHCR 镜像部署 ---
    elif $prod; then
        if [[ "$rebuild" == "true" ]]; then
            info "--rebuild 生产模式：重新拉取最新镜像" "Production --rebuild will pull the latest images again."
        fi
        set_phase "pull"
        info "解析并拉取生产 Web/sandboxd/runner 镜像（成功后才提交 deployment.env）" \
             "Resolving and pulling the production Web, sandboxd and runner images before committing deployment.env."
        if ! production_prepare_and_pull_images; then
            fail "无法完成生产三镜像解析/拉取/inspect；权威 deployment.env 保持旧状态" \
                 "Could not resolve, pull or verify the three production images. The deployment.env file was preserved." >&2
            set_phase "pull" "fail"
            return 1
        fi
        set_phase "start"
        # All image pulls and inspections have succeeded.  Only now may the
        # old containers be stopped and the independently managed sandboxd be
        # converged to the same immutable release pair.
        info "启动服务..." "Starting services…"
        $COMPOSE down >> "$BUILD_LOG" 2>&1 || true
        if sandbox_lifecycle_enabled "$prod" && ! sandbox_start_container "$prod"; then
            fail "sandboxd 启动失败；部署事务将回退到执行前状态（全新安装不保留 deployment.env），Web 不启动" \
                 "sandboxd failed to start. Rolling back the deployment transaction. Web startup stopped." >&2
            set_phase "start" "fail"
            return 1
        fi
        if $COMPOSE up -d >> "$BUILD_LOG" 2>&1; then
            ok "服务已启动" "Services started."
        else
            set_phase "start" "fail"
            return 1
        fi
    else
        # 无需构建
        set_phase "start"
        info "停止现有容器..." "Stopping existing containers…"
        $COMPOSE down >> "$BUILD_LOG" 2>&1 || true
        info "启动服务（无构建）..." "Starting services with existing images…"
        $COMPOSE up -d >> "$BUILD_LOG" 2>&1
    fi

    # --- health check ---
    set_phase "health"
    info "等待服务启动..." "Waiting for services…"
    local elapsed=0
    while [[ $elapsed -lt $HEALTH_TIMEOUT ]]; do
        if curl -sf http://localhost:8000/health >/dev/null 2>&1; then
            ok "服务已就绪 (${elapsed}s)" "Services became ready in ${elapsed}s."
            break
        fi
        sleep 3
        elapsed=$((elapsed + 3))
        # Write progress to log so --attach can see it
        echo "  ... health check ${elapsed}/${HEALTH_TIMEOUT}s" >> "$BUILD_LOG"
    done

    if [[ $elapsed -ge $HEALTH_TIMEOUT ]]; then
        if [[ "$prod" == "true" ]]; then
            fail "服务启动超时 (${HEALTH_TIMEOUT}s)；权威 deployment.env 保持旧状态" \
                 "Services did not become ready in ${HEALTH_TIMEOUT}s. The deployment.env file was preserved." >&2
            $COMPOSE down >> "$BUILD_LOG" 2>&1 || true
            set_phase "health" "fail"
            return 1
        else
            warn "服务启动超时 (${HEALTH_TIMEOUT}s)" "Services did not become ready in ${HEALTH_TIMEOUT}s."
        fi
    fi

    # Re-check the independent daemon after Web startup.  A crash/restart in
    # this window is a fail-closed deployment result rather than a usable Web
    # service with a hidden local subprocess fallback.
    if sandbox_lifecycle_enabled "$prod"; then
        if ! sandbox_health_ready; then
            fail "sandboxd health/protocol/runtime/identity check failed after Web startup" >&2
            $COMPOSE down >> "$BUILD_LOG" 2>&1 || true
            set_phase "health" "fail"
            return 1
        fi
    fi

    # Production keeps the pending deployment state until Web and the
    # independent sandboxd have both passed their health gates.  This is the
    # sole authoritative replacement in the direct --prod path.
    if [[ "$prod" == "true" ]]; then
        if ! production_commit_env_stage; then
            fail "生产 deployment.env 提交失败；恢复旧状态并拒绝完成部署" \
                 "Could not commit production deployment.env. The previous deployment state will be restored." >&2
            set_phase "health" "fail"
            return 1
        fi
        # production_commit_env_stage moves the pending file to the
        # authoritative path.  Repoint both Compose env-file mechanisms so
        # updater recovery and the final ``compose ps`` do not reference the
        # now-consumed pending path.
        configure_compose_service_env_file "$DEPLOYMENT_ENV_FILE" || {
            set_phase "health" "fail"
            return 1
        }
        COMPOSE=$(detect_compose)
    fi

    # 生产 binary 必须由 systemd 接管并在宿主机重启后可恢复；源码/dev 模式
    # 保留原有手动 daemon 生命周期。生产失败时让部署失败，不能宣称已完成。
    if [[ "$prod" == "true" ]] && [[ "${SAKURA_UPDATER_DEV:-0}" != "1" ]]; then
        if ensure_updater_running; then
            :
        else
            fail "生产 Host Updater 未能安装并启用 systemd service；部署未完成" \
                 "Could not install and enable the Host Updater systemd service. Deployment is incomplete." >&2
            set_phase "start" "fail"
            return 1
        fi
    else
        # host updater daemon 恢复（spec §11.4）
        ensure_updater_running || warn "updater daemon 未拉起（更新功能不可用，服务不受影响）" "The updater daemon did not start. Services are available. Updates require the daemon."
    fi

    # --- done ---
    set_phase "done"

    echo "" >> "$BUILD_LOG"
    echo "==============================" >> "$BUILD_LOG"
    ok "启动流程完成" "Deployment completed." | tee -a "$BUILD_LOG"
    echo "" >> "$BUILD_LOG"
    ui_print "服务状态:" "Service status" >> "$BUILD_LOG"
    $COMPOSE ps >> "$BUILD_LOG" 2>&1 || true
    echo "" >> "$BUILD_LOG"

    if [[ "$prod" == "true" ]]; then
        production_restore_env_transaction 0
    fi
    clear_runner_identity
}

# ============================================================
# 主入口
# ============================================================

# ============================================================
# 交互画面渲染 / Interactive screen rendering
# ============================================================

# 画面 = 标题 + 文本行缓冲。ui_line/ui_blank 向缓冲追加文本，ui_render 清屏
# 后整体重绘；新增或删除菜单项、状态行只需增删对应的 ui_* 调用，渲染逻辑
# 本身不用改。
UI_TITLE=""
UI_LINES=()

ui_title() { UI_TITLE=$(ui_text "$@"); }
ui_reset() { UI_LINES=(); }
ui_blank() { UI_LINES+=(""); }
ui_line()  { UI_LINES+=("$(ui_text "$@")"); }
ui_section() {
    ui_blank
    ui_line "$CYAN$(ui_text "$@")$RESET"
}

ui_render() {
    if [[ -n "$BOLD" ]]; then
        clear 2>/dev/null || printf '\033[2J\033[H'
    fi
    ui_header "$UI_TITLE"
    local line
    for line in ${UI_LINES[@]+"${UI_LINES[@]}"}; do
        printf '%s\n' "$line"
    done
    ui_reset
}

# 交互动作结束后暂停，等待回车再重绘画面。
ui_pause() {
    local prompt="${1:-}" _
    if [[ -z "$prompt" ]]; then
        prompt=$(ui_text "按回车键返回菜单…" "Press Enter to return to the menu…")
    fi
    echo ""
    read -rp "$prompt" _ || exit 0
}

# ============================================================
# 镜像频道工具 / Image channel helpers
# ============================================================

# development 频道工具 / development-channel helpers
# ------------------------------------------------------------
# 频道约定与 CI 发布坐标一致：primary tag 为 dev-<timestamp>-vX.Y.Z-<revision40>。
DEFAULT_IMAGE_REPOSITORY="ghcr.io/sakura520222/sakura-ai"

# 取镜像引用的 repository 部分（去掉 :tag 与 @digest）。
image_repo_of() {
    local image="${1%%@*}"
    local tail="${image##*/}"
    if [[ "$tail" == *:* ]]; then
        printf '%s\n' "${image%:*}"
    else
        printf '%s\n' "$image"
    fi
}

# 取镜像引用的 tag 部分；无 tag（仅 repository 或 digest-pinned）时输出空串。
image_tag_of() {
    local image="${1%%@*}"
    local tail="${image##*/}"
    if [[ "$tail" == *:* ]]; then
        printf '%s\n' "${image##*:}"
    fi
}

# 依据 tag 判定频道：latest / vX.Y.Z -> stable；dev-* -> development。
image_channel_of() {
    local tag
    tag=$(image_tag_of "$1")
    case "$tag" in
        latest|v*.*)          printf 'stable\n' ;;
        edge|dev-*)           printf 'development\n' ;;
        *)                    printf 'unknown\n' ;;
    esac
}

# 频道对应的移动别名 tag（仅用于兼容 source 模式的本地流程）。
channel_alias() {
    case "$1" in
        stable)      printf 'latest\n' ;;
        development) printf 'edge\n' ;;
        *)           return 1 ;;
    esac
}

image_digest_of() {
    local image="$1" repo line digest="" count=0
    repo=$(image_repo_of "$image")
    [[ -n "$repo" ]] || return 1
    while IFS= read -r line; do
        case "$line" in
            "$repo"@sha256:*)
                digest=${line#"$repo"@sha256:}
                count=$((count + 1))
                ;;
        esac
    done < <(docker image inspect --format='{{range .RepoDigests}}{{println .}}{{end}}' "$image" 2>/dev/null)
    if [[ "$count" -eq 1 && "$digest" =~ ^[0-9a-f]{64}$ ]]; then
        printf 'sha256:%s\n' "$digest"
        return 0
    fi
    return 1
}

# ============================================================
# Updater IPC / Updater daemon v1 IPC over UDS
# ============================================================
# 与 WebUI（backend/services/updater_client.py）调用的是同一组端点；这里用
# curl --unix-socket 触发完整的 job 流水线（preflight/pull/activate/health）。
UPDATE_JOB_TIMEOUT=900

updater_ipc_get() {
    local path="$1"
    curl --silent --connect-timeout 2 --max-time 10 \
        --unix-socket "$UPDATER_SOCKET_PATH" \
        -H 'Accept: application/json' \
        "http://localhost$path" 2>/dev/null
}

# 从紧凑 JSON 中提取第一个字符串字段值；失败返回非零。
updater_ipc_field() {
    local key="$1" payload="$2" pattern
    pattern="\"$key\"[[:space:]]*:[[:space:]]*\"([^\"]+)\""
    [[ "$payload" =~ $pattern ]] || return 1
    printf '%s\n' "${BASH_REMATCH[1]}"
}

updater_daemon_is_running() {
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    updater_backend is-running \
        --state-dir "$UPDATER_STATE_DIR" \
        --socket-path "$UPDATER_SOCKET_PATH" \
        --binary-path "$binary" >/dev/null 2>&1
}

# Production image updates are a three-image transaction owned by the host
# updater. There is intentionally no Compose-only fallback here: writing
# SAKURA_AI_IMAGE alone would leave sandboxd/runner on an unrelated release.
updater_identity_compatible() {
    python3 -c '
import json, sys
try:
    identity = json.load(sys.stdin)
    capabilities = identity.get("capabilities")
    required = {"three-image-transaction-v1", "deployment-reconcile-v1", "deployment-manifest-v1"}
    valid = isinstance(capabilities, list) and all(isinstance(x, str) for x in capabilities)
    missing = required - set(capabilities if valid else [])
    if identity.get("protocol_version") != 1 or missing:
        print("Host Updater 缺少部署能力: " + ", ".join(sorted(missing))
              + "; 请安装兼容 Release 后执行 sudo ./start.sh updater reinstall", file=sys.stderr)
        sys.exit(1)
except (ValueError, TypeError, AttributeError):
    print("Host Updater 未提供有效的能力身份；请升级 Host Updater。", file=sys.stderr)
    sys.exit(1)
'
}

updater_identity_is_current() {
    local release="$1" identity="$2" installed_identity="${3:-}"
    updater_identity_compatible <<< "$identity" >/dev/null 2>&1 || return 1
    python3 - "$release" "$identity" "$installed_identity" <<'PY'
import json
import re
import sys

try:
    required = tuple(map(int, sys.argv[1].split(".")))
    identity = json.loads(sys.argv[2])
    release = identity.get("build_release")
    revision = identity.get("build_revision")
    if not isinstance(release, str) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", release):
        raise ValueError
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError
    if tuple(map(int, release[1:].split("."))) < required:
        raise ValueError
    if sys.argv[3]:
        installed = json.loads(sys.argv[3])
        if any(identity.get(key) != installed.get(key) for key in ("build_release", "build_revision")):
            raise ValueError
except (ValueError, TypeError, AttributeError):
    raise SystemExit(1)
PY
}

updater_installed_identity() {
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    updater_binary_is_safe "$binary" || return 1
    TMPDIR="$UPDATER_STATE_DIR" "$binary" --identity
}

ensure_image_updater_current() {
    local release installed_identity="" running_identity=""
    local binary="${UPDATER_BINARY:-$UPDATER_STATE_DIR/sakura-ai-updater}"
    updater_require_root || return $?
    updater_require_idle_deployment || return $?
    if [[ "${SAKURA_UPDATER_DEV:-0}" == "1" ]]; then
        ensure_updater_running
        return $?
    fi
    if updater_path_exists "$binary" && ! updater_binary_is_safe "$binary"; then
        fail "refusing unsafe updater executable: $binary" >&2
        return 126
    fi
    info "检查 Host Updater 最新稳定 Release..." "Checking the latest stable Host Updater release…"
    if ! release=$(resolve_latest_stable_updater_version); then
        fail "无法检查 Host Updater Release；未提交应用更新" "Could not check the Host Updater release. The update was not submitted." >&2
        return 1
    fi
    installed_identity=$(updater_installed_identity 2>/dev/null) || installed_identity=""
    running_identity=$(updater_ipc_get /v1/status) || running_identity=""
    if updater_identity_is_current "$release" "$installed_identity"; then
        if ! updater_identity_is_current "$release" "$running_identity" "$installed_identity"; then
            info "同步 Host Updater 运行进程与已安装构建..." "Synchronizing the installed Host Updater with its running process…"
            updater_prepare_stop || return $?
            if updater_stop_daemon; then
                :
            else
                local stop_rc=$?
                updater_cancel_stop
                return "$stop_rc"
            fi
        fi
        ensure_updater_running || return $?
    else
        info "升级 Host Updater 到 v${release}..." "Upgrading Host Updater to v${release}…"
        updater_reinstall_release "$release" || return $?
    fi
    installed_identity=$(updater_installed_identity 2>/dev/null) || return 1
    running_identity=$(updater_ipc_get /v1/status) || return 1
    if ! updater_identity_is_current "$release" "$installed_identity" \
        || ! updater_identity_is_current "$release" "$running_identity" "$installed_identity"; then
        fail "Host Updater 构建身份未同步；未提交应用更新" \
             "The running Host Updater does not match the installed build. The update was not submitted." >&2
        return 1
    fi
    ok "Host Updater 发布构建与运行进程已就绪" "The installed and running Host Updater builds match."
}

require_image_updater_transaction() {
    ensure_image_updater_current || return $?
    if ! updater_daemon_is_running; then
        fail "生产镜像更新需要可用的 host updater daemon；拒绝 Web-only Compose fallback" \
             "Production image updates require a working Host Updater daemon." >&2
        fail "请先执行: sudo ./start.sh updater start" "Start it with sudo ./start.sh updater start." >&2
        return 1
    fi
    updater_ipc_get /v1/status | updater_identity_compatible || return 1
}

# Build the structured development target accepted by updater's registry
# verifier. The target must already be an immutable current development image;
# a missing/ambiguous target fails closed instead of resolving a moving tag in
# this shell process.
updater_development_target_body() {
    local image="$1" repository tag digest version revision
    repository=$(image_repo_of "$image")
    [[ "$repository" == "$DEFAULT_IMAGE_REPOSITORY" ]] || return 1
    tag=$(image_tag_of "$image")
    [[ "$tag" =~ ^dev-[0-9]{14}-v([0-9]+\.[0-9]+\.[0-9]+)-([0-9a-f]{40})$ ]] || return 1
    version="${BASH_REMATCH[1]}"
    revision="${BASH_REMATCH[2]}"
    [[ "$image" == *@* ]] || return 1
    digest="${image##*@}"
    [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    printf '{"target":{"channel":"development","version":"%s","revision":"%s","tag":"%s","digest":"%s"}' \
        "$version" "$revision" "$tag" "$digest"
    printf '}\n'
}

# Keep the complete blocking set: a missing container also leaves its channel
# unknown, so channel_switch_confirmed must not hide the failed identity gate.
# Parse JSON structurally; whitespace/key order must not change the diagnosis.
updater_preflight_summary() {
    python3 -c '
import json, sys
try:
    payload = json.load(sys.stdin)
    checks = payload.get("checks") if isinstance(payload, dict) else None
    if not isinstance(checks, list) or not checks:
        raise ValueError("missing checks")
    failed = []
    for check in checks:
        if (not isinstance(check, dict)
            or not isinstance(check.get("name"), str) or not check["name"]
            or type(check.get("passed")) is not bool
            or type(check.get("blocking", True)) is not bool
            or not isinstance(check.get("detail", ""), str)):
            raise ValueError("invalid check")
        if not check["passed"] and check.get("blocking", True):
            failed.append(check)
    if not failed:
        raise ValueError("preflight failure has no blocking checks")
    names = {check["name"] for check in failed}
    if names <= {"already_current", "target_newer"}:
        print("already_current")
    elif "current_image_identity_valid" in names:
        print("current_identity_invalid")
    elif names == {"channel_switch_confirmed"}:
        print("channel_confirmation_required")
    else:
        print("blocked")
    for check in failed:
        detail = " ".join(check.get("detail", "").splitlines())
        print("  - " + check["name"] + (": " + detail if detail else ""))
except (ValueError, TypeError):
    sys.exit(1)
'
}

# Submit and wait for one updater-owned three-image transaction. Stable
# updates let the updater resolve the signed current release; development
# updates must provide its exact structured target. HTTP/network failures are
# terminal for this command and never fall back to direct Compose mutation.
updater_submit_image_transaction() {
    local channel="$1" image="$2" confirm="${3:-false}"
    local payload job_id body_file http_status pattern body summary diagnosis
    require_image_updater_transaction || return 1

    if [[ "$channel" == "stable" ]]; then
        body='{}'
        if [[ "$confirm" == "true" ]]; then
            body='{"confirm_channel_switch":true}'
        fi
    elif [[ "$channel" == "development" ]]; then
        if ! body=$(updater_development_target_body "$image"); then
            fail "无法从当前 development 镜像构造 updater 结构化 target；请使用 WebUI 选择精确版本" \
                 "Could not build a verified updater target from the development image. Choose an exact version in the WebUI." >&2
            return 1
        fi
        if [[ "$confirm" == "true" ]]; then
            body="${body%?},\"confirm_channel_switch\":true}"
        fi
    else
        fail "无法识别目标频道: $channel" "Unknown target channel: $channel" >&2
        return 1
    fi

    body_file=$(mktemp) || return 1
    if ! http_status=$(curl --silent --show-error \
        --connect-timeout 2 --max-time 300 \
        --unix-socket "$UPDATER_SOCKET_PATH" \
        -H 'Content-Type: application/json' -H 'Accept: application/json' \
        --request POST --data "$body" \
        --output "$body_file" \
        --write-out '%{http_code}' \
        http://localhost/v1/update); then
        rm -f -- "$body_file"
        fail "无法连接 host updater daemon；拒绝 Web-only Compose fallback" \
             "Could not connect to the Host Updater daemon. The update was not submitted." >&2
        return 1
    fi
    payload=$(cat "$body_file" 2>/dev/null) || payload=""
    rm -f -- "$body_file"

    if [[ "$http_status" =~ ^2[0-9][0-9]$ ]]; then
        if ! job_id=$(updater_ipc_field job_id "$payload"); then
            fail "updater 响应缺少 job_id: $payload" "The updater response had no job_id: $payload" >&2
            return 1
        fi
        if updater_ipc_wait_job "$job_id"; then
            ok "镜像更新完成" "Image update completed."
            return 0
        fi
        fail "镜像更新未成功 (job: $job_id)" "Image update failed (job $job_id)." >&2
        updater_ipc_show_job_logs "$job_id"
        return 1
    fi

    pattern='"error"[[:space:]]*:[[:space:]]*"preflight_failed"'
    if [[ "$http_status" == "422" && "$payload" =~ $pattern ]]; then
        if summary=$(updater_preflight_summary <<< "$payload"); then
            diagnosis="${summary%%$'\n'*}"
            case "$diagnosis" in
                already_current)
                    ok "${channel} 频道完整部署已一致，无需更新" "The full ${channel} channel deployment is already up to date."
                    return 0 ;;
                current_identity_invalid)
                    fail "updater 无法验证当前部署，不能安全执行镜像更新" "The updater could not verify the current deployment. The image update stopped." >&2
                    warn "停服更新需要已保存的不可变镜像和匹配的本地镜像身份；请检查下方失败项及 deployment.env，确认频道不能跳过镜像校验" \
                         "An offline update requires saved immutable image references and matching local image identities. Review the checks below and deployment.env." >&2 ;;
                channel_confirmation_required)
                    fail "updater 无法确认当前运行频道与目标 ${channel} 一致" "The updater could not confirm that the current channel is ${channel}." >&2
                    warn "请先检查服务运行状态；确需选择目标频道时，用菜单 [11] 显式确认，镜像标签本身不代表运行频道" \
                         "Check the service status. To select a different channel, use menu item [11] to confirm it explicitly." >&2 ;;
                *) fail "updater 预检未通过 (422):" "Updater preflight rejected the update (422)." >&2 ;;
            esac
            printf '%s\n' "${summary#*$'\n'}" >&2
            return 1
        fi
        fail "updater 预检未通过 (422):" "Updater preflight rejected the update (422)." >&2
        echo "$payload" >&2
        return 1
    fi

    fail "updater 更新提交失败 (HTTP $http_status): $payload" "Could not submit the updater job (HTTP $http_status): $payload" >&2
    return 1
}

updater_has_active_job() {
    local payload
    payload=$(updater_ipc_get /v1/status) || return 1
    [[ -n "$payload" ]] || return 1
    [[ "$payload" =~ \"has_active_job\"[[:space:]]*:[[:space:]]*true ]]
}

# 轮询 job 直至终态（success / failed / rolled_back）。
updater_ipc_wait_job() {
    local job_id="$1" payload state last="" elapsed=0
    info "等待 updater job 完成 ($job_id)..." "Waiting for updater job $job_id…"
    while true; do
        payload=$(updater_ipc_get "/v1/jobs/$job_id") || payload=""
        if state=$(updater_ipc_field state "$payload"); then
            if [[ "$state" != "$last" ]]; then
                info "job 状态: $state" "Job status: $state"
                last="$state"
            fi
            case "$state" in
                success|complete)
                    if ! updater_identity_compatible <<< "$payload"; then return 1; fi
                    python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("data", {}).get("deployment_verified") is True else 1)' <<< "$payload"
                    return $? ;;
                failed|rolled_back)     return 1 ;;
            esac
        fi
        if [[ "$elapsed" -ge "$UPDATE_JOB_TIMEOUT" ]]; then
            warn "等待超时 (${UPDATE_JOB_TIMEOUT}s)；job 可能仍在后台执行" \
                 "Stopped waiting after ${UPDATE_JOB_TIMEOUT}s. The job may still be running in the background."
            return 1
        fi
        sleep 2
        elapsed=$((elapsed + 2))
    done
}

# 失败时输出 job 日志（原始 JSON）辅助诊断。
updater_ipc_show_job_logs() {
    local job_id="$1" payload
    payload=$(updater_ipc_get "/v1/jobs/$job_id/logs") || payload=""
    if [[ -z "$payload" ]]; then
        warn "无法获取 job 日志" "Could not retrieve job logs."
        return 0
    fi
    echo ""
    info "job 日志 (原始 JSON):" "Job logs · raw JSON"
    echo "$payload"
}

# ============================================================
# 镜像更新与频道切换 / Image update and channel switch
# ============================================================

require_image_deployment() {
    local mode
    mode=$(read_deployment_mode)
    if [[ "$mode" != "image" ]]; then
        warn "当前部署模式不是生产镜像 (${mode:-未初始化})；该操作仅适用于 image 部署" \
             "This action requires a production image deployment. Current mode: ${mode:-uninitialized}."
        info "可先执行「生产镜像部署」完成 image 模式初始化" "Use Deploy production images to initialize image mode."
        return 1
    fi
}

require_idle_image_deployment() {
    if is_running; then
        warn "后台部署正在进行；请等待完成或先停止正在进行的构建" "A deployment is in progress. Wait for it to complete or stop the build."
        return 1
    fi
    if runner_pid_is_live; then
        fail "build.pid refers to a live process whose runner identity cannot be verified"
        return 1
    fi
    if updater_daemon_is_running && updater_has_active_job; then
        warn "updater 正在执行更新 job；请等待其完成后再操作" "The updater is running an update job. Wait for it to finish."
        return 1
    fi
}

# 轻量 /health 摘要（短超时），仅用于菜单头展示。
menu_health_summary() {
    local payload version="" channel="" revision="" pattern
    payload=$(curl --silent --connect-timeout 1 --max-time 2 \
        -H 'Accept: application/json' "$UPDATER_HEALTH_URL" 2>/dev/null) || return 1
    [[ -n "$payload" ]] || return 1
    version=$(updater_ipc_field version "$payload") || return 1
    pattern="\"build\".*\"channel\"[[:space:]]*:[[:space:]]*\"([a-z]+)\""
    if [[ "$payload" =~ $pattern ]]; then
        channel="${BASH_REMATCH[1]}"
    fi
    pattern="\"revision\"[[:space:]]*:[[:space:]]*\"([0-9a-f]{7,40})\""
    if [[ "$channel" == "development" && "$payload" =~ $pattern ]]; then
        revision="+${BASH_REMATCH[1]:0:7}"
    fi
    printf 'v%s (%s%s)' "$version" "${channel:-unknown}" "$revision"
    return 0
}

# 轮询 /health 直至就绪；成功后打印运行版本与频道。
menu_wait_healthy() {
    local elapsed=0 payload version channel revision pattern
    info "等待服务启动..." "Waiting for services…"
    while [[ "$elapsed" -lt "$HEALTH_TIMEOUT" ]]; do
        payload=$(curl --silent --connect-timeout 2 --max-time 5 \
            -H 'Accept: application/json' "$UPDATER_HEALTH_URL" 2>/dev/null) || payload=""
        if [[ -n "$payload" ]]; then
            version=$(updater_ipc_field version "$payload") || version="?"
            channel=""
            pattern="\"build\".*\"channel\"[[:space:]]*:[[:space:]]*\"([a-z]+)\""
            if [[ "$payload" =~ $pattern ]]; then
                channel="${BASH_REMATCH[1]}"
            fi
            revision=""
            pattern="\"revision\"[[:space:]]*:[[:space:]]*\"([0-9a-f]{7,40})\""
            if [[ "$channel" == "development" && "$payload" =~ $pattern ]]; then
                revision="+${BASH_REMATCH[1]:0:7}"
            fi
            ok "服务已就绪: v${version} (${channel:-unknown}${revision})" "Services are ready on v${version} (${channel:-unknown}${revision})."
            return 0
        fi
        sleep 3
        elapsed=$((elapsed + 3))
    done
    warn "服务启动超时 (${HEALTH_TIMEOUT}s)" "Services did not become ready in ${HEALTH_TIMEOUT}s."
    return 1
}

# 显式 source/local 调试 helper：拉取频道别名镜像 -> 记录到 deployment.env
# -> up -d。image/production 的菜单更新路径绝不调用此 Web-only helper，而是
# 交给 updater 的三镜像事务；保留本函数仅用于 source 模式的显式本地流程。
apply_channel_image() {
    local channel="$1" repository channel_tag image compose_cmd digest
    sandbox_load_deployment_config || return 1
    if [[ "$(read_deployment_mode)" == "image" ]]; then
        fail "image/production mode channel updates must use the host updater three-image transaction" >&2
        return 1
    fi
    if ! channel_tag=$(channel_alias "$channel"); then
        fail "无法识别目标频道: $channel" "Unknown target channel: $channel"
        return 1
    fi
    repository=$(image_repo_of "$(read_deployment_value "SAKURA_AI_IMAGE")")
    if [[ -z "$repository" ]]; then
        repository="$DEFAULT_IMAGE_REPOSITORY"
    fi
    image="$repository:$channel_tag"

    info "拉取镜像: $image" "Pulling image $image."
    docker_pull_native_progress "$image" || return 1

    if ! digest=$(image_digest_of "$image"); then
        fail "无法解析镜像 digest: $image" "Could not resolve the image digest for $image."
        return 1
    fi
    image="$image@$digest"

    write_deployment_env_image "$image" || return 1
    ok "部署状态已指向: $image" "Deployment state now points to $image."

    select_compose_for_operation true true || return 1
    prepare_deployment_storage image || return 1
    compose_cmd=$(detect_compose)
    if [[ -z "$compose_cmd" ]]; then
        fail "Docker Compose 未安装" "Docker Compose is required."
        return 1
    fi
    COMPOSE="$compose_cmd"
    info "应用新镜像..." "Applying the new image…"
    $COMPOSE up -d || return 1
    menu_wait_healthy
    # 与 do_start 一致：镜像部署完成后自动拉起 host updater daemon（失败不阻断）
    ensure_updater_running || warn "updater daemon 未拉起（更新功能不可用，服务不受影响）" "The updater daemon did not start. Services are available. Updates require the daemon."
}

# 更新当前频道的镜像到最新（菜单 [3]）。image/production 模式所有更新都
# 复用 updater 的三镜像 job；updater 不可用或请求失败时 fail closed。
cmd_update_image() {
    local image channel target_image resolved
    require_image_deployment || return 1
    require_idle_image_deployment || return 1
    # 补全残缺部署状态（缺数据库密码/项目名/镜像时自动补写），确保后续镜像
    # 解析与 updater 安装有完整的权威状态。
    init_deployment_env || return 1

    image=$(read_deployment_value "SAKURA_AI_IMAGE")
    channel=$(image_channel_of "$image")
    info "当前镜像: ${image:-未记录}" "Current image: ${image:-unrecorded}"
    info "目标频道: $channel" "Target channel: $channel"

    if [[ "$channel" != "stable" && "$channel" != "development" ]]; then
        fail "当前镜像无法识别频道；镜像更新仅支持 stable/development 别名" \
             "Could not identify the current channel. Image updates support stable and development aliases."
        return 1
    fi
    target_image="$image"
    if [[ "$channel" == "development" ]]; then
        # The saved pin identifies the baseline, not the newest deployment.
        # Resolve the complete channel manifest without changing local state.
        if ! resolved=$(production_resolve_dev_deployment); then
            fail "无法解析 development 频道最新完整部署；未提交更新" \
                 "Could not resolve the latest complete development deployment. The update was not submitted." >&2
            return 1
        fi
        target_image="${resolved%%$'\n'*}"
        if ! production_dev_web_reference_is_safe "$target_image"; then
            fail "development 频道返回了无效的目标镜像；未提交更新" "The development channel returned an invalid image. The update was not submitted." >&2
            return 1
        fi
        info "目标镜像: $target_image" "Target image: $target_image"
    fi
    info "通过 host updater daemon 执行 ${channel} 三镜像事务..." "Starting a three-image ${channel} update through the Host Updater daemon…"
    updater_submit_image_transaction "$channel" "$target_image" false
}

# 菜单 [7] 生产镜像部署：未初始化时先选择镜像频道（stable 默认 / development
# edge）；已初始化则沿用持久化频道（切换频道用菜单 [11]）。
menu_prod_deploy() {
    local mode choice
    mode=$(read_deployment_mode)
    if [[ "$mode" == "image" ]]; then
        info "已存在镜像部署；沿用当前频道（切换频道请用菜单 [11]）" "Using the existing image deployment's channel. Use menu item [11] to switch channels."
        do_start false true
        return
    fi
    echo ""
    info "选择镜像频道:" "Select an image channel"
    ui_print "  [1] 正式  — 稳定 Release 镜像，经 manifest 校验后部署" "  [1] Stable · verified release images"
    ui_print "  [2] 开发  — 最新 develop 构建镜像（三镜像同一 dev 构建部署）" "  [2] Development · latest matching three-image build from develop"
    read -rp "$(ui_text "  请选择频道 [1]: " "  Choose channel [1] ")" choice || return 0
    case "$choice" in
        2) export SAKURA_DEPLOY_CHANNEL=development ;;
        *) unset SAKURA_DEPLOY_CHANNEL || true ;;
    esac
    do_start false true
}

# 切换 stable/development 频道（菜单 [4]）：
# 目标交给 host updater 完成 preflight/pull/activate/health；不允许只更新 Web。
cmd_switch_channel() {
    local image channel repository choice target confirm
    require_image_deployment || return 1
    require_idle_image_deployment || return 1
    # 与 cmd_update_image 一致：残缺部署状态先自动补全。
    init_deployment_env || return 1

    image=$(read_deployment_value "SAKURA_AI_IMAGE")
    channel=$(image_channel_of "$image")
    repository=$(image_repo_of "$image")
    if [[ -z "$repository" ]]; then
        repository="$DEFAULT_IMAGE_REPOSITORY"
    fi

    echo ""
    info "当前镜像: ${image:-未记录}" "Current image: ${image:-unrecorded}"
    info "当前频道: $channel" "Current channel: $channel"
    echo ""
    ui_print "  ${BOLD}[1]${RESET} stable      正式频道 ($repository:latest)" \
             "  ${BOLD}[1]${RESET} stable · release images ($repository:latest)"
    ui_print "  ${BOLD}[2]${RESET} development 开发频道（首次部署会解析最新 dev 构建）" \
             "  ${BOLD}[2]${RESET} development · latest development build on first deployment"
    ui_print "  ${BOLD}[0]${RESET} 取消" "  ${BOLD}[0]${RESET} Cancel"
    echo ""
    read -rp "$(ui_text "  切换到: " "  Switch to ")" choice
    case "$choice" in
        1) target=stable ;;
        2) target=development ;;
        *) info "已取消" "Cancelled."; return 0 ;;
    esac

    if [[ "$target" == "$channel" ]]; then
        info "已保存的镜像属于 $target 频道；确认后将执行频道内更新" "The saved image belongs to $target. Confirm to update within that channel."
    else
        warn "切换频道会更新三镜像部署并重启服务" "Switching channels updates all three images and restarts the services."
    fi
    # The persisted tag is not runtime identity. Even selecting the same saved
    # channel needs an explicit answer before sending the updater confirmation.
    if ! read -rp "$(ui_text "  确认以 $target 频道执行三镜像更新? (y/N): " "  Update all three images on $target? [y/N] ")" confirm || [[ ! "$confirm" =~ ^[yY]$ ]]; then
        info "已取消" "Cancelled."
        return 0
    fi
    if [[ "$target" == "development" && "$channel" != "development" ]]; then
        fail "从 stable 切换 development 需要 updater 可验证的结构化 development target；请使用 WebUI 选择精确版本" \
             "Switching from stable to development requires an updater-verifiable target. Choose an exact version in the WebUI." >&2
        return 1
    fi
    info "通过 host updater daemon 执行 ${target} 三镜像事务..." "Starting a three-image ${target} update through the Host Updater daemon…"
    updater_submit_image_transaction "$target" "$image" true
}

# ============================================================
# 主菜单 / Main menu
# ============================================================

# 状态头与菜单项都是 UI_LINES 里的普通文本行；调整画面只需增删 ui_* 调用。
render_main_menu() {
    local mode mode_label image channel health phase daemon
    mode=$(read_deployment_mode)
    case "$mode" in
        image)  mode_label=$(ui_text "image (生产镜像)" "image (production images)") ;;
        source) mode_label=$(ui_text "source (源码构建)" "source (local build)") ;;
        *)      mode_label=$(ui_text "未初始化" "Uninitialized") ;;
    esac
    image=$(read_deployment_value "SAKURA_AI_IMAGE")
    channel=$(image_channel_of "$image")
    health=$(menu_health_summary) || health=$(ui_text "不可达" "Unavailable")
    phase=$(get_phase)
    if is_running; then
        phase=$(ui_text "部署进行中 ($phase)" "Deploying ($phase)")
    else
        phase=$(ui_text "空闲 (上次: $phase)" "Idle (last phase: $phase)")
    fi
    if updater_daemon_is_running; then
        daemon=$(ui_text "运行中" "Running")
    else
        daemon=$(ui_text "未运行" "Stopped")
    fi

    ui_title "Sakura AI 管理菜单" "Sakura AI management"
    ui_blank
    ui_line "  ${DIM}部署模式: ${mode_label}${RESET}" "  ${DIM}Deployment mode: ${mode_label}${RESET}"
    if [[ "$mode" == "image" ]]; then
        ui_line "  ${DIM}当前镜像: ${image:-未记录}${RESET}" "  ${DIM}Current image: ${image:-unrecorded}${RESET}"
        ui_line "  ${DIM}镜像频道: ${channel}${RESET}" "  ${DIM}Image channel: ${channel}${RESET}"
    fi
    ui_line "  ${DIM}运行版本: ${health}${RESET}" "  ${DIM}Running version: ${health}${RESET}"
    ui_line "  ${DIM}后台任务: ${phase}${RESET}" "  ${DIM}Background job: ${phase}${RESET}"
    ui_line "  ${DIM}Updater: ${daemon}${RESET}"
    ui_section "服务" "Services"
    ui_line "  ${BOLD}[1]${RESET} 启动服务 (自动检测构建)" "  ${BOLD}[1]${RESET} Start services"
    ui_line "  ${BOLD}[2]${RESET} 停止服务" "  ${BOLD}[2]${RESET} Stop services"
    ui_line "  ${BOLD}[3]${RESET} 查看构建/运行状态" "  ${BOLD}[3]${RESET} View deployment status"
    ui_line "  ${BOLD}[4]${RESET} 查看服务容器状态" "  ${BOLD}[4]${RESET} View service containers"
    ui_line "  ${BOLD}[5]${RESET} Agent sandboxd 状态" "  ${BOLD}[5]${RESET} Check Agent sandboxd"
    ui_section "部署" "Deployment"
    ui_line "  ${BOLD}[6]${RESET} 强制重建镜像并启动" "  ${BOLD}[6]${RESET} Rebuild images and start"
    ui_line "  ${BOLD}[7]${RESET} 生产镜像部署" "  ${BOLD}[7]${RESET} Deploy production images"
    ui_line "  ${BOLD}[8]${RESET} 附加到构建日志" "  ${BOLD}[8]${RESET} Follow build logs"
    ui_line "  ${BOLD}[9]${RESET} 停止正在进行的构建" "  ${BOLD}[9]${RESET} Stop the current build"
    ui_section "镜像" "Images"
    ui_line "  ${BOLD}[10]${RESET} 更新镜像 (当前频道)" "  ${BOLD}[10]${RESET} Update images in the current channel"
    ui_line "  ${BOLD}[11]${RESET} 切换镜像频道 (正式/开发)" "  ${BOLD}[11]${RESET} Switch between stable and development"
    ui_section "管理" "Administration"
    ui_line "  ${BOLD}[12]${RESET} 查看容器当前日志" "  ${BOLD}[12]${RESET} View current container logs"
    ui_line "  ${BOLD}[13]${RESET} 查看往期运行日志" "  ${BOLD}[13]${RESET} View historical logs"
    ui_line "  ${BOLD}[14]${RESET} Updater daemon 管理" "  ${BOLD}[14]${RESET} Manage Host Updater"
    ui_line "  ${BOLD}[15]${RESET} 卸载 Sakura AI" "  ${BOLD}[15]${RESET} Uninstall Sakura AI"
    ui_line "  ${BOLD}[0]${RESET} 退出" "  ${BOLD}[0]${RESET} Exit"
    ui_blank
}

# 在子 shell 中执行菜单动作：动作内部的 exit 与失败都不会终止菜单循环。
menu_run() {
    echo ""
    ( "$@" ) || true
    ui_pause
}

menu_loop() {
    local choice
    while true; do
        render_main_menu
        ui_render
        read -rp "$(ui_text "  请选择操作: " "  Choose an action ")" choice || exit 0
        case "$choice" in
            1)  menu_run do_start false ;;
            2)  menu_run do_down ;;
            3)  menu_run cmd_status ;;
            4)  menu_run do_ps ;;
            5)  menu_run cmd_sandbox status ;;
            6)  menu_run do_start true ;;
            7)  menu_run menu_prod_deploy ;;
            8)  menu_run cmd_attach ;;
            9)  menu_run cmd_stop ;;
            10) menu_run cmd_update_image ;;
            11) menu_run cmd_switch_channel ;;
            12) container_logs_menu_loop ;;
            13) menu_run cmd_historical_logs ;;
            14) updater_menu_loop ;;
            15) uninstall_menu_loop ;;
            0)  exit 0 ;;
            *)  warn "无效选项: $choice" "Invalid selection: $choice" ; sleep 1 ;;
        esac
    done
}

# Updater daemon 管理子菜单（host updater CLI 的交互入口）
# 复用 cmd_updater：包括 install/reinstall/uninstall 与 daemon 生命周期操作。
render_updater_menu() {
    ui_title "Updater daemon 管理" "Host Updater"
    ui_blank
    ui_line "  ${BOLD}[1]${RESET} 安装 updater (需 root)" "  ${BOLD}[1]${RESET} Install updater (requires root)"
    ui_line "  ${BOLD}[2]${RESET} 启动 updater daemon" "  ${BOLD}[2]${RESET} Start the updater daemon"
    ui_line "  ${BOLD}[3]${RESET} 停止 updater daemon" "  ${BOLD}[3]${RESET} Stop the updater daemon"
    ui_line "  ${BOLD}[4]${RESET} 查看 updater daemon 状态" "  ${BOLD}[4]${RESET} View updater status"
    ui_line "  ${BOLD}[5]${RESET} 重新安装并启动 updater" "  ${BOLD}[5]${RESET} Reinstall and start the updater"
    ui_line "  ${BOLD}[6]${RESET} 卸载 updater" "  ${BOLD}[6]${RESET} Uninstall the updater"
    ui_line "  ${BOLD}[0]${RESET} 返回主菜单" "  ${BOLD}[0]${RESET} Back to main menu"
    ui_blank
}

updater_menu_loop() {
    local choice
    while true; do
        render_updater_menu
        ui_render
        read -rp "$(ui_text "  请选择操作: " "  Choose an action ")" choice || exit 0
        case "$choice" in
            1) menu_run cmd_updater install ;;
            2) menu_run cmd_updater start  ;;
            3) menu_run cmd_updater stop   ;;
            4) menu_run cmd_updater status ;;
            5) menu_run cmd_updater reinstall ;;
            6) menu_run cmd_updater uninstall ;;
            0) return 0 ;;
            *) warn "无效选项: $choice" "Invalid selection: $choice" ; sleep 1 ;;
        esac
    done
}

# 卸载子菜单：标准卸载保留数据卷与部署状态，完全卸载追加数据卷/镜像/部署状态清除。
# Uninstall submenu: standard uninstall keeps volumes and deployment state;
# full uninstall additionally removes volumes, images, and deployment state.
render_uninstall_menu() {
    ui_title "卸载 Sakura AI" "Uninstall Sakura AI"
    ui_blank
    ui_line "  ${BOLD}[1]${RESET} 标准卸载 (保留数据卷和部署状态，可重新部署)" "  ${BOLD}[1]${RESET} Standard uninstall (keep data and deployment settings)"
    ui_line "  ${BOLD}[2]${RESET} 完全卸载 (删除当前部署的数据和镜像)" "  ${BOLD}[2]${RESET} Full uninstall (remove current deployment data and images)"
    ui_line "  ${BOLD}[0]${RESET} 返回主菜单" "  ${BOLD}[0]${RESET} Back to main menu"
    ui_blank
}

uninstall_menu_loop() {
    local choice
    while true; do
        render_uninstall_menu
        ui_render
        read -rp "$(ui_text "  请选择操作: " "  Choose an action ")" choice || exit 0
        case "$choice" in
            1) menu_run cmd_uninstall ;;
            2) menu_run cmd_uninstall --purge ;;
            0) return 0 ;;
            *) warn "无效选项: $choice" "Invalid selection: $choice" ; sleep 1 ;;
        esac
    done
}

do_ps() {
    local prod=${1:-false}
    select_compose_for_operation "$prod" || return 1
    # Show container status
    local compose_cmd
    compose_cmd=$(detect_compose)
    if [[ -z "$compose_cmd" ]]; then
        fail "Docker Compose 未安装" "Docker Compose is required."
        return 1
    fi
    echo ""
    $compose_cmd ps
}

compose_service_container_id() {
    local container_name="$1" service="$2" project="${3:-$DEFAULT_PROD_COMPOSE_PROJECT}"
    local listing="" id="" payload=""
    listing=$(docker ps -aq --no-trunc --filter "name=^/${container_name}$" 2>/dev/null) || return 1
    [[ "$listing" =~ ^[A-Fa-f0-9]{12,128}$ ]] || return 1
    id="$listing"
    payload=$(docker inspect --type container --format '{{json .}}' "$id" 2>/dev/null) || return 1
    python3 - "$payload" "$container_name" "$project" "$service" <<'PY'
import json
import sys

try:
    obj = json.loads(sys.argv[1])
    labels = obj["Config"]["Labels"]
except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
    raise SystemExit(1)
if (
    obj.get("Name") != "/" + sys.argv[2]
    or not isinstance(labels, dict)
    or labels.get("com.docker.compose.project") != sys.argv[3]
    or labels.get("com.docker.compose.service") != sys.argv[4]
):
    raise SystemExit(1)
PY
    printf '%s\n' "$id"
}

sandbox_controller_id_for_logs() {
    local listing="" id=""
    listing=$(docker ps -aq --no-trunc --filter "name=^/${SANDBOX_CONTAINER_NAME}$" 2>/dev/null) || return 1
    [[ "$listing" =~ ^[A-Fa-f0-9]{12,128}$ ]] || return 1
    id="$listing"
    sandbox_container_has_controller_identity "$id" || return 1
    printf '%s\n' "$id"
}

current_setup_token() (
    set +x
    local id="" token=""
    id=$(compose_service_container_id "sakura-ai" "web") || return 1
    # Explicit local operator access; docker exec stdout is not a container log.
    token=$(docker exec "$id" cat /app/config/.setup-token 2>/dev/null) || return 1
    [[ "$token" =~ ^[A-Za-z0-9_-]{43}$ ]] || return 1
    printf '%s\n' "$token"
)

show_current_setup_token() (
    # Display the credential only to the local operator's terminal.
    [[ -t 1 && -t 2 && -z "${CI:-}" ]] || return 0
    set +x
    local token=""
    if ! token=$(current_setup_token); then
        info "未找到 Setup Token。若已完成初始化，直接打开 WebUI。" \
             "No Setup Token found. If setup is complete, open the WebUI."
        return 0
    fi
    ui_header "Sakura AI 初始化" "Sakura AI setup"
    warn "Setup Token 是私密凭据，请仅输入到本机的初始化页面。" \
         "Keep the Setup Token private. Enter it only on the local setup page."
    printf '  %sSetup Token: %s%s\n' "$BOLD" "$token" "$RESET"
    ui_print "  初始化页面  http://localhost:8000/setup/verify" \
             "  Setup page  http://localhost:8000/setup/verify"
    printf '\n'
)

follow_container_current_logs() {
    local kind="$1" id="" started_at="" label=""
    case "$kind" in
        web)
            id=$(compose_service_container_id "sakura-ai" "web") || {
                fail "Web 容器不存在或身份校验失败" "The Web container does not exist or failed identity verification." >&2
                return 1
            }
            label="Web"
            ;;
        postgres)
            local name="sakura-ai-postgres" project="$DEFAULT_PROD_COMPOSE_PROJECT"
            if [[ "$(read_deployment_mode "$UPDATER_DEPLOYMENT_ENV_FILE")" == "source" ]]; then
                name="sakura-ai-source-postgres"
                project="${COMPOSE_PROJECT_NAME:-docker}"
            fi
            id=$(compose_service_container_id "$name" "postgres" "$project") || {
                fail "PostgreSQL 容器不存在或身份校验失败" "The PostgreSQL container does not exist or failed identity verification." >&2
                return 1
            }
            label="PostgreSQL"
            ;;
        redis)
            id=$(compose_service_container_id "sakura-ai-redis" "redis") || {
                fail "Redis 容器不存在或身份校验失败" "The Redis container does not exist or failed identity verification." >&2
                return 1
            }
            label="Redis"
            ;;
        sandboxd)
            id=$(sandbox_controller_id_for_logs) || {
                fail "sandboxd 容器不存在或身份校验失败" "The sandboxd container does not exist or failed identity verification." >&2
                return 1
            }
            label="sandboxd"
            ;;
        *)
            fail "未知容器日志类型: $kind" "Unknown container log type: $kind" >&2
            return 1
            ;;
    esac
    started_at=$(docker inspect --type container --format '{{.State.StartedAt}}' "$id" 2>/dev/null) || return 1
    if [[ -z "$started_at" || "$started_at" == "0001-01-01T00:00:00Z" ]]; then
        fail "$label 容器尚未启动，没有当前运行日志" "$label has not started. There are no current logs." >&2
        return 1
    fi
    info "查看 $label 当前启动日志（最近 200 行，Ctrl+C 返回）..." "Following $label logs (last 200 lines). Press Ctrl+C to return."
    trap 'trap - INT; return 0' INT
    docker logs --since "$started_at" --tail 200 --follow "$id" || true
    trap - INT
}

render_container_logs_menu() {
    ui_title "容器当前日志" "Current container logs"
    ui_blank
    ui_line "  ${BOLD}[1]${RESET} Web"
    ui_line "  ${BOLD}[2]${RESET} PostgreSQL"
    ui_line "  ${BOLD}[3]${RESET} Redis"
    ui_line "  ${BOLD}[4]${RESET} Agent sandboxd"
    ui_line "  ${BOLD}[0]${RESET} 返回主菜单" "  ${BOLD}[0]${RESET} Back to main menu"
    ui_blank
}

container_logs_menu_loop() {
    local choice
    while true; do
        render_container_logs_menu
        ui_render
        read -rp "$(ui_text "  请选择容器: " "  Choose a container ")" choice || return 0
        case "$choice" in
            1) menu_run follow_container_current_logs web ;;
            2) menu_run follow_container_current_logs postgres ;;
            3) menu_run follow_container_current_logs redis ;;
            4) menu_run follow_container_current_logs sandboxd ;;
            0) return 0 ;;
            *) warn "无效选项: $choice" "Invalid selection: $choice"; sleep 1 ;;
        esac
    done
}

sakura_logs_volume_owned() {
    local owner="" volume=""
    owner=$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}' \
        "${DEFAULT_PROD_COMPOSE_PROJECT}_$POSTGRES_LOGS_VOLUME" 2>/dev/null) || return 1
    volume=$(docker volume inspect --format '{{index .Labels "com.docker.compose.volume"}}' \
        "${DEFAULT_PROD_COMPOSE_PROJECT}_$POSTGRES_LOGS_VOLUME" 2>/dev/null) || return 1
    [[ "$owner" == "$DEFAULT_PROD_COMPOSE_PROJECT" && "$volume" == "$POSTGRES_LOGS_VOLUME" ]]
}

historical_logs_image_id() {
    local id="" image_id="" image_ref=""
    if id=$(compose_service_container_id "sakura-ai" "web" 2>/dev/null); then
        image_id=$(docker inspect --type container --format '{{.Image}}' "$id" 2>/dev/null) || return 1
    else
        image_ref=$(read_deployment_value "SAKURA_AI_IMAGE")
        [[ -n "$image_ref" ]] || return 1
        image_id=$(docker image inspect --format '{{.Id}}' "$image_ref" 2>/dev/null) || return 1
    fi
    [[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    printf '%s\n' "$image_id"
}

production_historical_log_files() {
    local image_id=""
    sakura_logs_volume_owned || return 1
    image_id=$(historical_logs_image_id) || return 1
    docker run --rm --network none --read-only --user 0:0 \
        --mount "type=volume,src=${DEFAULT_PROD_COMPOSE_PROJECT}_$POSTGRES_LOGS_VOLUME,dst=/logs,readonly" \
        --entrypoint sh "$image_id" -c \
        'for file in $(ls -1t /logs/app_*.log 2>/dev/null); do
            [ -f "$file" ] && [ ! -L "$file" ] && basename "$file"
        done'
}

production_historical_log_tail() {
    local filename="$1" image_id=""
    [[ "$filename" =~ ^app_[A-Za-z0-9_.-]+\.log$ ]] || return 1
    sakura_logs_volume_owned || return 1
    image_id=$(historical_logs_image_id) || return 1
    docker run --rm --network none --read-only --user 0:0 \
        --mount "type=volume,src=${DEFAULT_PROD_COMPOSE_PROJECT}_$POSTGRES_LOGS_VOLUME,dst=/logs,readonly" \
        --entrypoint sh "$image_id" -c \
        'log_file="$1"
        [ -f "$log_file" ] && [ ! -L "$log_file" ] || exit 1
        exec tail -n 1000 "$log_file"' sh "/logs/$filename"
}

source_historical_log_files() {
    local directory="$UPDATER_PROJECT_ROOT/$SOURCE_LOGS_DIR"
    [[ -d "$directory" ]] || return 0
    sandbox_path_has_no_link_components "$directory" || return 1
    find "$directory" -maxdepth 1 -type f -name 'app_*.log' \
        -printf '%T@ %f\n' 2>/dev/null | sort -nr | cut -d' ' -f2-
}

source_historical_log_tail() {
    local filename="$1" directory="$UPDATER_PROJECT_ROOT/$SOURCE_LOGS_DIR"
    [[ "$filename" =~ ^app_[A-Za-z0-9_.-]+\.log$ ]] || return 1
    sandbox_path_has_no_link_components "$directory" || return 1
    [[ -f "$directory/$filename" && ! -L "$directory/$filename" ]] || return 1
    tail -n 1000 "$directory/$filename"
}

cmd_historical_logs() {
    local mode backend choice filename listing="" index=1
    local -a files=()
    mode=$(read_deployment_mode)
    if [[ "$mode" == "image" ]] || { [[ "$mode" != "source" ]] && sakura_logs_volume_owned; }; then
        backend="production"
        if ! listing=$(production_historical_log_files); then
            fail "无法安全读取生产日志卷；请确认部署镜像和 $POSTGRES_LOGS_VOLUME 卷仍存在" \
                 "Could not safely read the production log volume. Check the deployed image and the $POSTGRES_LOGS_VOLUME volume." >&2
            return 1
        fi
    else
        backend="source"
        listing=$(source_historical_log_files) || return 1
    fi
    [[ -z "$listing" ]] || mapfile -t files <<< "$listing"
    if [[ "${#files[@]}" -eq 0 ]]; then
        info "没有可用的历史运行日志" "No historical run logs are available."
        return 0
    fi
    echo ""
    info "历史运行日志（按时间从新到旧，显示所选文件最后 1000 行）:" "Historical run logs · newest first, last 1,000 lines from the selected file"
    for filename in "${files[@]}"; do
        printf '  [%d] %s\n' "$index" "$filename"
        index=$((index + 1))
    done
    ui_print "  [0] 返回" "  [0] Back"
    read -rp "$(ui_text "  请选择日志: " "  Choose a log ")" choice || return 0
    [[ "$choice" =~ ^[0-9]+$ ]] || {
        warn "无效选项: $choice" "Invalid selection: $choice"
        return 1
    }
    [[ "$choice" -ne 0 ]] || return 0
    if [[ "$choice" -lt 1 || "$choice" -gt "${#files[@]}" ]]; then
        warn "无效选项: $choice" "Invalid selection: $choice"
        return 1
    fi
    filename="${files[$((choice - 1))]}"
    echo ""
    info "查看历史日志: $filename" "Historical log: $filename"
    echo "──────────────────────────"
    if [[ "$backend" == "production" ]]; then
        production_historical_log_tail "$filename"
    else
        source_historical_log_tail "$filename"
    fi
    echo "──────────────────────────"
}

confirm_sakura_uninstall() {
    local purge="$1" assume_yes="$2" answer
    if [[ "$assume_yes" == "true" ]]; then
        return 0
    fi
    if [[ ! -t 0 ]]; then
        fail "uninstall confirmation requires an interactive terminal; pass --yes for automation" >&2
        return 1
    fi
    echo ""
    if [[ "$purge" == "true" ]]; then
        warn "完全卸载将永久删除当前部署的容器、网络、数据、镜像和部署文件。" \
             "A full uninstall permanently removes current deployment containers, networks, data, images and deployment files."
        if ! start_sh_repo_layout "$UPDATER_PROJECT_ROOT"; then
            warn "独立安装目录将保留 start.sh 和旧部署数据目录: $UPDATER_PROJECT_ROOT" \
                 "The standalone installation directory will retain start.sh and retired data directories: $UPDATER_PROJECT_ROOT"
        fi
    else
        warn "即将停止并删除 Sakura AI 容器、网络和 Host Updater。" \
             "The uninstall will stop and remove Sakura AI containers, networks and the Host Updater."
        info "Docker 数据卷和 .deploy/deployment.env 将保留，可供以后重新部署。" \
             "Docker volumes and .deploy/deployment.env will be available for redeployment."
    fi
    # 标准与完全卸载共用同一确认词，避免引入额外的确认提示词。
    # Both modes share the single UNINSTALL confirmation word.
    read -r -p "$(ui_text "输入 'UNINSTALL' 继续: " "Type 'UNINSTALL' to continue: ")" answer
    if [[ "$answer" != "UNINSTALL" ]]; then
        fail "确认内容不匹配，已取消卸载" "Uninstall cancelled. The confirmation did not match." >&2
        return 1
    fi
}

stop_deployment_for_uninstall() {
    local pid elapsed=0
    if ! updater_deployment_is_running; then
        if runner_pid_is_live; then
            fail "refusing to signal live PID from build.pid without verified runner identity" >&2
            return 1
        fi
        clear_runner_identity
        return 0
    fi
    pid=$(runner_read_pid) || return 1
    warn "正在停止后台部署进程 (PID: $pid)..." "Stopping the deployment runner (PID $pid)…"
    runner_identity_matches || return 1
    kill -TERM -- -"$pid" 2>/dev/null || true
    runner_identity_matches && kill -TERM "$pid" 2>/dev/null || true
    while runner_identity_matches && [[ "$elapsed" -lt 10 ]]; do
        sleep 1
        elapsed=$((elapsed + 1))
    done
    if runner_identity_matches; then
        kill -KILL -- -"$pid" 2>/dev/null || true
        runner_identity_matches && kill -KILL "$pid" 2>/dev/null || true
    fi
    clear_runner_identity
}

sakura_compose_uninstall() {
    local purge="$1" mode
    local -a compose_cmd=(docker compose)
    command -v docker >/dev/null 2>&1 || {
        fail "Docker 未安装，无法卸载 Compose 服务" "Docker is required to uninstall the Compose services." >&2
        return 1
    }
    docker compose version >/dev/null 2>&1 || {
        fail "Docker Compose V2 未安装" "Docker Compose v2 is required." >&2
        return 1
    }
    if [[ ! -f "$UPDATER_DEPLOYMENT_ENV_FILE" ]]; then
        # 从未成功部署过（权威状态只在部署完全成功后提交）：不存在任何
        # Compose 服务/网络/数据卷；镜像与状态清理由 purge 步骤继续执行。
        info "部署从未成功初始化；无 Compose 服务需要清理" "Deployment was never initialized. There are no Compose services to remove."
        return 0
    fi
    mode="$(read_deployment_mode "$UPDATER_DEPLOYMENT_ENV_FILE" 2>/dev/null || true)"
    if [[ "$mode" != "source" && "$mode" != "image" ]]; then
        warn "部署状态无效（SAKURA_DEPLOY_MODE=${mode:-空}）；跳过 Compose 服务清理" \
             "Invalid deployment state (SAKURA_DEPLOY_MODE=${mode:-empty}). Skipping Compose service cleanup."
        return 0
    fi
    select_compose_from_deployment_mode || return $?
    if [[ -f "$UPDATER_DEPLOYMENT_ENV_FILE" ]]; then
        compose_cmd+=(--env-file "$UPDATER_DEPLOYMENT_ENV_FILE")
    fi
    if [[ -n "$COMPOSE_PROJECT" ]]; then
        compose_cmd+=(--project-name "$COMPOSE_PROJECT")
    fi
    compose_cmd+=(-f "$COMPOSE_FILE" down --remove-orphans)
    if [[ "$purge" == "true" ]]; then
        # A cached manifest can still declare retired volumes. Only the current
        # manifest may delegate removal of its volumes to Compose.
        if compose_declares_current_storage "$mode" "$COMPOSE_FILE"; then
            compose_cmd+=(--volumes)
        fi
        compose_cmd+=(--rmi all)
    fi
    "${compose_cmd[@]}"
}

# A failed first deployment may create Compose containers, networks and named
# volumes before deployment.env is committed.  ``compose down`` cannot be
# reconstructed safely without that authority file, so full uninstall also
# removes resources carrying the exact fixed Compose project label.  Names are
# constrained to the project prefix and every object is rechecked by inspect
# before deletion.
purge_sakura_compose_resources() {
    local project="$DEFAULT_PROD_COMPOSE_PROJECT" listing="" id="" name="" owner="" image_ref="" volume=""
    local -a image_refs=()
    listing=$(docker ps -aq --no-trunc \
        --filter "label=com.docker.compose.project=$project" 2>/dev/null) || {
        fail "无法枚举 Sakura AI Compose 容器" "Could not list Sakura AI Compose containers." >&2
        return 1
    }
    while IFS= read -r id || [[ -n "$id" ]]; do
        [[ -n "$id" ]] || continue
        [[ "$id" =~ ^[A-Fa-f0-9]{12,128}$ ]] || {
            fail "refusing malformed Compose container id during purge" >&2
            return 1
        }
        owner=$(docker inspect --type container \
            --format '{{index .Config.Labels "com.docker.compose.project"}}' "$id" 2>/dev/null) || return 1
        [[ "$owner" == "$project" ]] || {
            fail "refusing Compose container outside project $project: $id" >&2
            return 1
        }
        image_ref=$(docker inspect --type container --format '{{.Config.Image}}' "$id" 2>/dev/null) || return 1
        case "$image_ref" in
            ghcr.io/sakura520222/sakura-ai:* | ghcr.io/sakura520222/sakura-ai@sha256:* | \
            postgres:17-alpine | redis:7-alpine | redis:8-alpine)
                image_refs+=("$image_ref")
                ;;
            *)
                warn "遗留 Compose 容器使用非标准镜像，仅删除容器，保留镜像: $image_ref" \
                     "Removing the legacy container and keeping its nonstandard image: $image_ref"
                ;;
        esac
        info "正在删除遗留 Compose 容器: $id" "Removing legacy Compose container $id."
        docker rm -f "$id" >/dev/null || return 1
    done <<< "$listing"

    for image_ref in "${image_refs[@]}"; do
        info "正在删除遗留 Compose 镜像: $image_ref" "Removing legacy Compose image $image_ref."
        docker image rm "$image_ref" >/dev/null 2>&1 \
            || warn "镜像 $image_ref 删除失败（可能被其他容器使用），已继续" "Could not remove image $image_ref. It may be used by another container."
    done

    listing=$(docker network ls \
        --filter "label=com.docker.compose.project=$project" --format '{{.Name}}' 2>/dev/null) || {
        fail "无法枚举 Sakura AI Compose 网络" "Could not list Sakura AI Compose networks." >&2
        return 1
    }
    while IFS= read -r name || [[ -n "$name" ]]; do
        [[ -n "$name" ]] || continue
        [[ "$name" =~ ^${project}_[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || {
            fail "refusing unexpected Compose network name during purge: $name" >&2
            return 1
        }
        owner=$(docker network inspect \
            --format '{{index .Labels "com.docker.compose.project"}}' "$name" 2>/dev/null) || return 1
        [[ "$owner" == "$project" ]] || return 1
        info "正在删除遗留 Compose 网络: $name" "Removing legacy Compose network $name."
        docker network rm "$name" >/dev/null || return 1
    done <<< "$listing"

    listing=$(docker volume ls \
        --filter "label=com.docker.compose.project=$project" --format '{{.Name}}' 2>/dev/null) || {
        fail "无法枚举 Sakura AI Compose 数据卷" "Could not list Sakura AI Compose volumes." >&2
        return 1
    }
    while IFS= read -r name || [[ -n "$name" ]]; do
        [[ -n "$name" ]] || continue
        [[ "$name" =~ ^${project}_[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || {
            fail "refusing unexpected Compose volume name during purge: $name" >&2
            return 1
        }
        case "$name" in
            "${project}_postgres_data"|"${project}_postgres_config_data"|"${project}_postgres_chroma_data"|\
            "${project}_postgres_redis_data"|"${project}_$POSTGRES_LOGS_VOLUME"|"${project}_postgres_skills_data") ;;
            *) continue ;;
        esac
        owner=$(docker volume inspect \
            --format '{{index .Labels "com.docker.compose.project"}}' "$name" 2>/dev/null) || return 1
        volume=$(docker volume inspect \
            --format '{{index .Labels "com.docker.compose.volume"}}' "$name" 2>/dev/null) || return 1
        [[ "$owner" == "$project" && "$volume" == "${name#"${project}_"}" ]] || return 1
        info "正在删除当前 Compose 数据卷: $name" "Removing current Compose volume $name."
        docker volume rm "$name" >/dev/null || return 1
    done <<< "$listing"
}

# 完全卸载时删除 Sakura 官方仓库的全部本地镜像 (web/sandboxd/Agent runner)。
# Remove every local image from the official Sakura repositories during a
# full uninstall.  ``compose down --rmi all`` and the persisted references
# only cover the current release: digest pulls leave untagged images whose
# identity lives only in RepoDigests, and updater-driven releases keep old
# version tags behind.  Enumerating by repository prefix covers all three;
# a missing or in-use image only warns and never blocks the uninstall.
purge_sakura_images() {
    local id repo tag digests
    while read -r id repo tag; do
        [[ -n "$id" ]] || continue
        if [[ "$repo" == "<none>" ]]; then
            # 无 tag 镜像按 RepoDigests 判定归属，避免误删无关 dangling 层。
            digests=$(docker image inspect --format '{{join .RepoDigests " "}}' "$id" 2>/dev/null) \
                || continue
            [[ "$digests" == *"ghcr.io/sakura520222/sakura-ai"* ]] || continue
        else
            case "$repo" in
                ghcr.io/sakura520222/sakura-ai | ghcr.io/sakura520222/sakura-ai-*) ;;
                *) continue ;;
            esac
        fi
        info "正在删除镜像 ($id) $repo:$tag..." "Removing image $id ($repo:$tag)…"
        docker rmi -f "$id" >/dev/null 2>&1 \
            || warn "镜像 $id 删除失败（可能被占用），已跳过" "Could not remove image $id. It may still be in use."
    done < <(docker image ls --format '{{.ID}} {{.Repository}} {{.Tag}}' | awk '!seen[$1]++')
}

purge_sakura_deployment_state() {
    local target="$UPDATER_PROJECT_ROOT/$DEPLOY_DIR"
    local expected="$UPDATER_PROJECT_ROOT/.deploy"
    if [[ "$target" != "$expected" || "$target" == "/" || "$target" == "$UPDATER_PROJECT_ROOT" ]]; then
        fail "refusing unsafe deployment state target: $target" >&2
        return 1
    fi
    if updater_path_is_symlink "$target"; then
        fail "refusing symlinked deployment state target: $target" >&2
        return 1
    fi
    rm -rf -- "$target"
}

# A standalone install is a generated deployment directory, not a source
# checkout. Keep the bootstrap and retired data directories for the operator.
# Source checkouts are excluded from standalone cleanup.
purge_standalone_install_artifacts() {
    local root="$UPDATER_PROJECT_ROOT" install_root="${SAKURA_INSTALL_ROOT%/}"
    local keep entry
    if start_sh_repo_layout "$root"; then
        info "检测到源码仓库；保留项目源码，仅清理部署状态" "Found a source checkout. Only deployment state will be removed."
        return 0
    fi
    [[ -n "$install_root" ]] || install_root="/"
    if [[ "$root" != "$install_root" || "$root" != /* || "$root" == "/" ]]; then
        fail "refusing unsafe standalone install purge target: $root" >&2
        return 1
    fi
    if [[ ! -d "$root" || -L "$root" ]] || ! sandbox_path_has_no_link_components "$root"; then
        fail "refusing symlinked or missing standalone install root: $root" >&2
        return 1
    fi
    keep="$root/start.sh"
    if [[ ! -f "$keep" || -L "$keep" ]]; then
        fail "refusing standalone purge without a regular start.sh: $keep" >&2
        return 1
    fi
    while IFS= read -r -d '' entry; do
        case "$entry" in
            "$keep"|"$root/logs"|"$root/Skills"|"$root/workplace") continue ;;
            "$root"/*) ;;
            *)
                fail "standalone purge entry escaped install root: $entry" >&2
                return 1
                ;;
        esac
        rm -rf -- "$entry" || return 1
    done < <(find "$root" -mindepth 1 -maxdepth 1 -print0)
    ok "独立安装目录已清理，保留启动脚本和旧部署数据目录。" \
       "Cleaned the standalone installation directory and kept the launcher and any retired data directories."
}

cmd_uninstall() {
    local purge=false assume_yes=false arg
    for arg in "$@"; do
        case "$arg" in
            --purge) purge=true ;;
            --yes) assume_yes=true ;;
            *)
                fail "未知卸载参数: $arg" "Unknown uninstall option: $arg" >&2
                ui_print "用法: ./start.sh uninstall [--purge] [--yes]" "Usage: ./start.sh uninstall [--purge] [--yes]" >&2
                return 1
                ;;
        esac
    done
    updater_require_root || return $?
    confirm_sakura_uninstall "$purge" "$assume_yes" || return $?
    stop_deployment_for_uninstall || return $?

    # Stop the independent Agent sandbox before deleting the Web stack.  Its
    # Docker API mount and UDS are not managed by Compose and therefore need a
    # separate verified lifecycle gate.
    sandbox_uninstall "$purge" || return $?

    info "正在删除 Sakura AI Compose 服务..." "Removing Sakura AI Compose services…"
    sakura_compose_uninstall "$purge" || return $?
    cmd_updater_uninstall || return $?
    if [[ "$purge" == "true" ]]; then
        purge_sakura_compose_resources || return $?
        # 按仓库前缀枚举删除全部本地 Sakura 镜像（含历史版本与 digest-pull
        # 镜像），再清除部署状态。
        purge_sakura_images || return $?
        purge_sakura_deployment_state || return $?
        purge_standalone_install_artifacts || return $?
        ok "Sakura AI 当前部署已完全卸载，旧部署数据已保留。" \
           "The current Sakura AI deployment was removed. Retired deployment data was preserved."
    else
        ok "Sakura AI 已卸载；Docker 数据卷和部署状态已保留" "Sakura AI was uninstalled. Docker volumes and deployment state were preserved."
        info "项目源码/脚本目录未删除，可手动检查后移除: $UPDATER_PROJECT_ROOT" \
             "The project directory remains at $UPDATER_PROJECT_ROOT. Inspect it before removing it manually."
    fi
}

do_down() {
    local prod=${1:-false} effective_prod=false manage_sandbox=false down_failed=false
    if should_use_production_mode "$prod"; then
        effective_prod=true
    fi
    select_compose_for_operation "$prod" || return 1
    # The menu and ``--down`` normally pass prod=false.  Persisted image mode
    # still owns a production sandboxd, so lifecycle selection must use the
    # effective deployment mode rather than only the explicit CLI flag.
    if sandbox_lifecycle_enabled "$effective_prod"; then
        sandbox_require_root || return $?
        manage_sandbox=true
    fi
    local compose_cmd
    compose_cmd=$(detect_compose)
    if [[ -z "$compose_cmd" ]]; then
        fail "Docker Compose 未安装" "Docker Compose is required."
        return 1
    fi
    echo ""
    info "停止服务..." "Stopping services…"
    if [[ "$manage_sandbox" == "true" ]]; then
        info "停止独立 Agent sandboxd..." "Stopping standalone Agent sandboxd…"
        sandbox_stop || down_failed=true
    else
        info "未启动 sandboxd，无需停止独立 Agent 边界" "Standalone Agent sandboxd is already stopped."
    fi
    $compose_cmd down || down_failed=true
    if [[ "$down_failed" == "true" ]]; then
        fail "服务未完全停止；请根据上方错误检查 sandboxd 和 Compose 容器" \
             "Services did not stop cleanly. Review the errors above for sandboxd and Compose." >&2
        return 1
    fi
    ok "服务已停止" "Services stopped."
}

# Actual start logic (called from menu or CLI args)
# 生成后台部署 runner 脚本。heredoc 必须全字面（<<'RUNNER_EOF'）：外层 shell
# 会展开未引用 heredoc 中的 $ 变量（单引号也不保护），脚本体内的 $ 一旦被
# 提前求值就会触发 set -u 报错或写入错误内容。需要注入的当前值一律经启动
# 参数传入（见 do_start 中 setsid nohup 启动行），顺序为：
#   $1 脚本目录  $2 rebuild  $3 prod  $4-7 生产事务相关文件路径
write_production_runner_script() {
    local runner_script="$1"
    cat > "$runner_script" <<'RUNNER_EOF'
#!/usr/bin/env bash
set -euo pipefail
export _START_SH_SOURCED=1
abs_script_dir=$1
rebuild=$2
prod=$3
staged_env=$4
auth_env=$5
original_env=$6
journal_file=$7
cd "$abs_script_dir"
source "$abs_script_dir/start.sh"
# start.sh 顶层配置区在 source 时会重置 DEPLOYMENT_ENV_FILE 与 PRODUCTION_*
# 事务变量，因此依赖注入必须全部位于 source 之后，从已捕获的参数恢复。
export prod
export PRODUCTION_STAGED_ENV_FILE="$staged_env"
export PRODUCTION_AUTH_ENV_FILE="$auth_env"
export PRODUCTION_ORIGINAL_ENV_FILE="$original_env"
export PRODUCTION_TRANSACTION_JOURNAL_FILE="$journal_file"
export PRODUCTION_ENV_COMMITTED=0
if [[ -n "$PRODUCTION_STAGED_ENV_FILE" ]]; then
    DEPLOYMENT_ENV_FILE="$PRODUCTION_STAGED_ENV_FILE"
fi
production_runner_exit() {
    local runner_status="$1"
    if ! production_restore_env_transaction "$runner_status"; then
        fail "生产部署事务清理/恢复失败；保留 journal/备份供下一次启动恢复" \
             "Could not clean up or restore the production transaction. The journal and backup are available for recovery next time." >&2
        runner_status=1
    fi
    if ! clear_runner_identity; then
        runner_status=1
    fi
    return "$runner_status"
}
trap 'runner_status=$?; production_runner_exit "$runner_status"' EXIT
build_runner "$rebuild" "$prod"
RUNNER_EOF
}

do_start() {
    local rebuild=${1:-false}
    local prod=${2:-false}

    ui_header "Sakura AI 部署" "Sakura AI deployment"

    # Check Docker
    if ! command -v docker &>/dev/null; then
        fail "Docker 未安装" "Docker is required."
        exit 1
    fi

    # 显式 --prod 或持久化 image 部署都使用生产 compose。这样最小化镜像部署
    # 后再次运行交互菜单的“启动服务”也不会误入缺少源码文件的开发构建路径。
    if should_use_production_mode "$prod"; then
        if [[ "$prod" != "true" ]]; then
            info "检测到持久化 image 部署，继续使用生产模式" "Found an existing image deployment. Continuing in production mode."
        fi
        prod=true
        info "生产模式：使用生产 compose ($PROD_COMPOSE_FILE)" "Production mode is using $PROD_COMPOSE_FILE."
    elif ! start_sh_repo_layout; then
        # 独立部署目录没有源码树，本地构建路径不可用。
        fail "当前目录不是项目源码仓库，本地构建不可用" "A local build requires the Sakura AI source checkout."
        info "独立部署请使用生产镜像部署（菜单 7 或 --prod）" "Use Deploy production images (menu [7]) or --prod for a standalone installation."
        return 1
    fi

    # The production deployment is only complete when the host supervisor can
    # enable the updater for the next boot.  Check before touching the pending
    # deployment transaction so an unsupported container/NAS is not reported as
    # a successful self-starting production install.
    if [[ "$prod" == "true" ]] && [[ "${SAKURA_UPDATER_DEV:-0}" != "1" ]]; then
        updater_require_systemd || return 1
    fi

    # 生产模式先准备一个 pending 状态副本。初始化/解析期间只写该副本，
    # 权威 deployment.env 由后台 runner 在三镜像 pull+inspect 成功后原子提交。
    mkdir -p "$DEPLOY_DIR"
    if [[ "$prod" == "true" ]]; then
        production_prepare_env_stage || return 1
        DEPLOYMENT_ENV_FILE="$PRODUCTION_STAGED_ENV_FILE"
        # 频道优先级：显式 SAKURA_DEPLOY_CHANNEL（--channel= / 菜单选择 / 环境
        # 变量）> 持久化 Web 引用推断（edge→development / latest、vX.Y.Z→stable）
        # > 默认 stable。runner 经环境继承读取。
        if [[ -z "${SAKURA_DEPLOY_CHANNEL:-}" ]]; then
            local persisted_image
            persisted_image=$(read_deployment_value "SAKURA_AI_IMAGE" "$DEPLOYMENT_ENV_FILE")
            SAKURA_DEPLOY_CHANNEL=$(image_channel_of "$persisted_image")
            [[ "$SAKURA_DEPLOY_CHANNEL" == "stable" || "$SAKURA_DEPLOY_CHANNEL" == "development" ]] \
                || SAKURA_DEPLOY_CHANNEL="stable"
        fi
        export SAKURA_DEPLOY_CHANNEL
        info "镜像频道: $SAKURA_DEPLOY_CHANNEL" "Image channel: $SAKURA_DEPLOY_CHANNEL"
    else
        init_deployment_env
    fi
    select_compose_for_operation "$prod" true \
        || { production_restore_env_transaction 1; return 1; }

    # Detect compose
    COMPOSE=$(detect_compose)
    if [[ -z "$COMPOSE" ]]; then
        fail "Docker Compose 未安装" "Docker Compose is required."
        production_restore_env_transaction 1
        exit 1
    fi

    ok "环境检查完成" "Environment checks passed."

    # If a build is already running, attach to it
    if is_running; then
        local pid
        pid=$(runner_read_pid)
        warn "构建进程已在运行 (PID: $pid)" "A build is already active (PID $pid)."
        echo ""
        info "附加到日志 (Ctrl+C 退出查看，不会中断构建)..." "Following logs. Press Ctrl+C to leave the build running in the background."
        echo ""
        if tail_build_log_until_runner_exits "$pid"; then
            show_setup_token_after_completed_deployment
        fi
        production_restore_env_transaction 1
        exit 0
    fi
    if runner_pid_is_live; then
        fail "build.pid refers to a live process whose runner identity cannot be verified"
        fail "refusing to start a second deployment runner; inspect PID $(runner_read_pid) manually"
        production_restore_env_transaction 1
        exit 1
    fi

    # If previous run completed successfully, do a clean start
    local phase
    phase=$(get_phase)
    if [[ "$phase" == "done" ]]; then
        rm -f "$PHASE_FILE" "$PHASE_RESULT"
    fi

    echo ""
    info "构建将在后台运行，SSH 断线不影响进度" "Deployment will continue in the background if SSH disconnects."
    info "日志文件: $BUILD_LOG" "Deployment log: $BUILD_LOG"
    echo ""

    # Rotate log
    : > "$BUILD_LOG"

    # Write a self-contained runner script.
    # It sources start.sh with _START_SH_SOURCED=1 so functions are loaded
    # but main() is not executed, then calls build_runner directly.
    local runner_script
    runner_script="$DEPLOY_DIR/_runner.sh"
    local abs_script_dir
    abs_script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    write_production_runner_script "$runner_script"
    chmod +x "$runner_script"

    # Launch in a completely detached session:
    #   setsid → new session, detached from controlling terminal
    #   nohup  → ignore SIGHUP when SSH disconnects
    # 参数顺序与 write_production_runner_script 一一对应。
    setsid nohup bash "$runner_script" \
        "$abs_script_dir" "$rebuild" "$prod" \
        "$PRODUCTION_STAGED_ENV_FILE" "$PRODUCTION_AUTH_ENV_FILE" \
        "$PRODUCTION_ORIGINAL_ENV_FILE" "$PRODUCTION_TRANSACTION_JOURNAL_FILE" \
        >> "$BUILD_LOG" 2>&1 &
    local bg_pid=$!
    echo "$bg_pid" > "$(runner_pid_file_path)"
    if ! runner_write_identity "$bg_pid" "$runner_script"; then
        fail "后台构建进程身份记录失败；拒绝留下不可验证的 runner" "Could not verify the background build process identity. Startup stopped."
        kill -TERM -- -"$bg_pid" 2>/dev/null || true
        kill -TERM "$bg_pid" 2>/dev/null || true
        clear_runner_identity
        production_restore_env_transaction 1
        return 1
    fi

    disown "$bg_pid" 2>/dev/null || true

    # Brief pause to let the background process start
    sleep 0.5

    ok "后台构建已启动 (PID: $bg_pid)" "Started the background build (PID $bg_pid)."
    echo ""
    ui_print "  ${DIM}./start.sh --status${RESET}  查看进度" "  ${DIM}./start.sh --status${RESET}  Show deployment progress"
    ui_print "  ${DIM}./start.sh --attach${RESET}  实时日志" "  ${DIM}./start.sh --attach${RESET}  Follow live logs"
    echo ""

    # Auto-attach to log — trap SIGINT so Ctrl+C only stops tail, not the build
    info "自动附加日志 (Ctrl+C 退出查看，不会中断构建)..." "Following live logs. Press Ctrl+C to leave the build running in the background."
    echo ""
    if tail_build_log_until_runner_exits "$bg_pid"; then
        show_setup_token_after_completed_deployment
    fi
}

main() {
    configure_startup_language "$@"
    export SAKURA_START_LANG="$UI_LANGUAGE"
    # Keep Compose's progress output consistent in the detached runner.
    export SAKURA_START_TTY_PROGRESS=0
    if [[ -n "$BOLD" ]]; then
        SAKURA_START_TTY_PROGRESS=1
    fi

    # 位置无关自举：管道执行下载自身；任意位置的文件执行先安置到规范位置。
    # 源码仓库内与规范位置本身不受影响；自举成功后 exec 重新进入这里。
    # 管道判定必须在顶层完成（stdin 模式下函数内 BASH_SOURCE[0] 为 "bash"
    # 而非空值），守卫处已置 _START_SH_PIPED。
    if [[ "${_START_SH_PIPED:-}" == "1" ]]; then
        bootstrap_piped_install "$@" || exit 1
    else
        bootstrap_canonical_install "${BASH_SOURCE[0]}" "$@" || exit 1
    fi
    # 相对路径（.deploy/、docker/、logs/ 等）统一锚定到脚本所在目录，
    # 使脚本可以从任意工作目录调用。
    cd "$UPDATER_PROJECT_ROOT"

    if [[ "${1:-}" == "uninstall" ]]; then
        shift
        cmd_uninstall "$@"
        exit $?
    fi

    # updater 子命令（位置参数，优先于 flag 解析）
    if [[ "${1:-}" == "updater" ]]; then
        shift
        cmd_updater "$@"
        exit $?
    fi

    if [[ "${1:-}" == "sandboxd" ]]; then
        shift
        cmd_sandbox "$@"
        exit $?
    fi

    # Parse args
    local rebuild=false
    local prod=false
    local cmd=""
    for arg in "$@"; do
        case "$arg" in
            --rebuild)   rebuild=true ;;
            --prod)      prod=true ;;
            --channel=stable|--channel=development)
                         export SAKURA_DEPLOY_CHANNEL="${arg#--channel=}" ;;
            --channel=*)
                         ui_print "未知镜像频道: $arg（支持 --channel=stable 或 --channel=development）" \
                                  "Unknown image channel $arg. Use --channel=stable or --channel=development."
                         exit 1
                         ;;
            --status)    cmd=status ;;
            --attach)    cmd=attach ;;
            --stop)      cmd=stop ;;
            --ps)        cmd=ps ;;
            --down)      cmd=down ;;
            --help|-h)
                ui_print "用法: ./start.sh [选项]" "Usage: ./start.sh [options]"
                echo ""
                ui_print "选项:" "Options"
                ui_print "  (无参数)    交互式菜单（支持更新镜像、切换 stable/development 频道）" "  (no arguments)    Open the interactive management menu"
                ui_print "  --rebuild   强制重建镜像并启动" "  --rebuild   Rebuild and start"
                ui_print "  --prod      生产模式：拉取 GHCR 镜像一键部署（跳过本地构建）" "  --prod      Pull verified production images from GHCR and deploy"
                ui_print "  --channel=stable|development  指定镜像频道（配合 --prod；默认 stable，首次也可在菜单 7 选择）" \
                         "  --channel=stable|development  Choose the production image channel (default: stable)"
                ui_print "  --status    查看当前构建/运行状态" "  --status    Show deployment and runtime status"
                ui_print "  --attach    附加到正在进行的构建日志" "  --attach    Follow the build in progress"
                ui_print "  --stop      停止正在进行的构建" "  --stop      Stop the build in progress"
                ui_print "  --ps        查看服务容器状态" "  --ps        List service containers"
                ui_print "  --down      停止服务" "  --down      Stop services"
                ui_print "  --help      显示帮助" "  --help      Show this help"
                ui_print "  uninstall [--purge] [--yes]  卸载服务；--purge 删除当前部署的数据和镜像" \
                         "  uninstall [--purge] [--yes]  Uninstall. --purge removes current deployment data and images"
                ui_print "  生产 Agent 沙箱由独立 sandboxd 管理；生产必须配置 runner immutable digest" \
                         "  Production Agent execution uses standalone sandboxd with an immutable runner digest."
                ui_print "  updater [action]  管理 host updater daemon（含 reinstall/uninstall；生产操作需 root）" \
                         "  updater [action]  Manage the Host Updater (reinstall/uninstall supported, root required in production)"
                ui_print "  sandboxd [action] 管理 Agent sandboxd（start/stop/restart/reinstall/uninstall/status）" \
                         "  sandboxd [action] Manage Agent sandboxd (start/stop/restart/reinstall/uninstall/status)"
                echo ""
                ui_print "位置无关:" "Installing from any directory"
                ui_print "  支持从任意位置/管道运行（curl -fsSL <url> | sudo bash -s -- --prod），" \
                         "  Run from a file or pipe (curl -fsSL <url> | sudo bash -s -- --prod)."
                ui_print "  自动安置到规范位置（SAKURA_INSTALL_ROOT，默认 $SAKURA_INSTALL_ROOT）" \
                         "  The script is placed in SAKURA_INSTALL_ROOT (currently $SAKURA_INSTALL_ROOT)."
                ui_print "  并按需下载生产 compose（SAKURA_DIST_BASE_URL 可指定镜像源）。" \
                         "  SAKURA_DIST_BASE_URL can point to a production Compose mirror."
                echo ""
                ui_print "断线续跑:" "Resuming after a disconnect"
                ui_print "  构建过程在后台运行，SSH 断开不会中断。" "  Builds continue in the background when SSH disconnects."
                ui_print "  重连后使用 --status 查看进度，--attach 查看日志。" \
                         "  After reconnecting, use --status to check progress or --attach to follow logs."
                printf '\n'
                ui_print "语言与颜色" "Language and color"
                ui_print "  SAKURA_START_LANG=zh-CN 或 en 可覆盖当前语言。" "  Set SAKURA_START_LANG=zh-CN or en to override the display language."
                ui_print "  设置 NO_COLOR 可关闭终端颜色。" "  Set NO_COLOR to disable terminal colors."
                exit 0
                ;;
            *)
                ui_print "未知参数: $arg" "Unknown option: $arg"
                ui_print "使用 --help 查看帮助" "Run ./start.sh --help for options."
                exit 1
                ;;
        esac
    done

    # Handle subcommands
    case "$cmd" in
        status) cmd_status; exit 0 ;;
        attach) cmd_attach; exit $? ;;
        stop)   cmd_stop; exit 0 ;;
        ps)     do_ps "$prod"; exit 0 ;;
        down)   do_down "$prod"; exit $? ;;
    esac

    # No subcommand args -> interactive menu
    if [[ -z "$cmd" && "$rebuild" == "false" && "$prod" == "false" ]]; then
        menu_loop
    else
        do_start "$rebuild" "$prod"
    fi
}

if [[ "${_START_SH_SOURCED:-}" != "1" ]]; then
    # stdin（管道）执行时顶层 BASH_SOURCE[0] 为 unset，函数内则为 "bash"，
    # 因此管道判定只能在此处完成并经 _START_SH_PIPED 传入 main。
    # 非 export：仅本进程可见，exec 出的新进程不得继承（否则新进程会再次
    # 误判为管道模式并无限重新下载自身）。
    [[ -z "${BASH_SOURCE[0]:-}" ]] && _START_SH_PIPED=1
    main "$@"
fi
