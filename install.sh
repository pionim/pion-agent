#!/usr/bin/env bash
# pion-agent 一键安装脚本
#   curl -fsSL https://agent.pion.im/install.sh | bash
#
# 环境变量：
#   PION_AGENT_INSTALL_DIR  安装根目录（默认 ~/.pion-agent，src 与 venv 在其下）
#   PION_AGENT_REPO         首次 clone 的仓库地址（只影响首次安装）
#   PION_AGENT_NO_SETUP     非空则安装后不进入 setup 引导
#
# 兼容 macOS 自带的 bash 3.2；不使用 sudo，只配置用户级 PATH。

set -euo pipefail

DEFAULT_REPO="https://github.com/pionim/pion-agent.git"
LOG_FILE=""

install_locale() {
  printf '%s' "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}"
}

detect_lang() {
  case "${PION_AGENT_LANG:-}" in
    en|zh) printf '%s\n' "$PION_AGENT_LANG"; return ;;
  esac
  case "$(install_locale)" in
    [Zz][Hh]*) printf 'zh\n' ;;
    *) printf 'en\n' ;;
  esac
}

INSTALL_LANG="$(detect_lang)"
PROGRESS_TTY=0
PROGRESS_UTF8=0
PROGRESS_INDEX=0
PROGRESS_TOTAL=0
PROGRESS_TITLE=""
PROGRESS_STARTED=0

msg() {
  local key="$1"
  shift
  case "$INSTALL_LANG:$key" in
    zh:warning) printf '提示：%s' "$@" ;;
    en:warning) printf 'Notice: %s' "$@" ;;
    zh:error) printf '错误：%s' "$@" ;;
    en:error) printf 'Error: %s' "$@" ;;
    zh:log_path) printf '安装日志：%s' "$@" ;;
    en:log_path) printf 'Install log: %s' "$@" ;;
    zh:retry) printf '%s' '修好后重新运行同一行命令即可继续。' ;;
    en:retry) printf '%s' 'Fix the issue and rerun the same command to continue.' ;;
    zh:log_step_write) printf '%s：无法写入安装日志' "$@" ;;
    en:log_step_write) printf '%s: Cannot write the install log' "$@" ;;
    zh:log_unwritable) printf '无法写入安装日志：%s' "$@" ;;
    en:log_unwritable) printf 'Cannot write the install log: %s' "$@" ;;
    zh:log_remove) printf '无法删除安装临时日志：%s' "$@" ;;
    en:log_remove) printf 'Cannot remove the temporary install log: %s' "$@" ;;
    zh:log_temp) printf '%s' '无法创建安装临时日志。' ;;
    en:log_temp) printf '%s' 'Cannot create a temporary install log.' ;;
    zh:unsupported) printf '%s' '只支持 macOS 和 Linux' ;;
    en:unsupported) printf '%s' 'Only macOS and Linux are supported' ;;
    zh:git_macos) printf '%s' '没有找到 git。请先运行 xcode-select --install 安装命令行工具，再重新执行本脚本。' ;;
    en:git_macos) printf '%s' 'Git is missing. Run xcode-select --install to install the command line tools, then rerun this script.' ;;
    zh:git_linux) printf '%s' '没有找到 git。请先安装，例如 sudo apt install git 或 sudo dnf install git，再重新执行本脚本。' ;;
    en:git_linux) printf '%s' 'Git is missing. Install it with sudo apt install git or sudo dnf install git, then rerun this script.' ;;
    zh:no_curl) printf '%s' '没有找到 curl，无法安装 uv。请先安装 curl。' ;;
    en:no_curl) printf '%s' 'Curl is missing. Install curl to continue with uv installation.' ;;
    zh:bootstrap_uv) printf '%s' '正在安装 uv（只装到用户目录，不修改 shell 配置）…' ;;
    en:bootstrap_uv) printf '%s' 'Installing uv in the user directory without changing shell configuration...' ;;
    zh:uv_install) printf '%s' '安装 uv' ;;
    en:uv_install) printf '%s' 'Install uv' ;;
    zh:uv_failed) printf '%s' 'uv 安装失败。请检查网络，或参考 https://docs.astral.sh/uv/ 手动安装后重试。' ;;
    en:uv_failed) printf '%s' 'uv installation failed. Check your network, or install uv manually using https://docs.astral.sh/uv/ and retry.' ;;
    zh:uv_missing) printf '%s' 'uv 安装后仍找不到可执行文件。请手动安装 uv 后重试。' ;;
    en:uv_missing) printf '%s' 'The uv executable is still missing. Install uv manually and retry.' ;;
    zh:clone) printf '%s' '克隆仓库' ;;
    en:clone) printf '%s' 'Clone repository' ;;
    zh:clone_failed) printf '%s' '克隆仓库失败。' ;;
    en:clone_failed) printf '%s' 'Could not clone the repository.' ;;
    zh:python_install) printf '%s' '安装 Python 3.11' ;;
    en:python_install) printf '%s' 'Install Python 3.11' ;;
    zh:python_failed) printf '%s' '安装 Python 3.11 失败。' ;;
    en:python_failed) printf '%s' 'Could not install Python 3.11.' ;;
    zh:venv) printf '%s' '创建虚拟环境' ;;
    en:venv) printf '%s' 'Create virtual environment' ;;
    zh:venv_failed) printf '%s' '创建虚拟环境失败。' ;;
    en:venv_failed) printf '%s' 'Could not create the virtual environment.' ;;
    zh:install) printf '%s' '安装 pion-agent' ;;
    en:install) printf '%s' 'Install pion-agent' ;;
    zh:install_failed) printf '%s' '安装 pion-agent 失败。' ;;
    en:install_failed) printf '%s' 'Could not install pion-agent.' ;;
    zh:link_dir) printf '%s' '创建命令目录' ;;
    en:link_dir) printf '%s' 'Create command directory' ;;
    zh:link_dir_failed) printf '%s' '创建命令目录失败。' ;;
    en:link_dir_failed) printf '%s' 'Could not create the command directory.' ;;
    zh:link) printf '%s' '创建命令链接' ;;
    en:link) printf '%s' 'Create command link' ;;
    zh:link_failed) printf '%s' '创建命令链接失败。' ;;
    en:link_failed) printf '%s' 'Could not create the command link.' ;;
    zh:link_existing_target) printf '%s 已存在，指向 %s，没有覆盖。请自行处理，或直接使用 %s' "$@" ;;
    en:link_existing_target) printf '%s already exists and points to %s. It was left in place. Resolve it yourself or use %s' "$@" ;;
    zh:link_existing) printf '%s 已存在，没有覆盖。请自行处理，或直接使用 %s' "$@" ;;
    en:link_existing) printf '%s already exists and was left in place. Resolve it yourself or use %s' "$@" ;;
    zh:path_configured) printf '%s 已为新 shell 会话加入 PATH。' "$@" ;;
    en:path_configured) printf '%s is configured for new shell sessions.' "$@" ;;
    zh:path_failed) printf '无法配置 %s 的 PATH。可直接使用 %s/pion-agent。' "$@" ;;
    en:path_failed) printf 'Could not configure PATH in %s. Use %s/pion-agent directly.' "$@" ;;
    zh:setup_pending) printf '%s' '安装完成，尚未配置。请运行 pion-agent setup' ;;
    en:setup_pending) printf '%s' 'Installation complete. Configuration is still pending. Run pion-agent setup' ;;
    zh:setup_failed) printf '%s' '安装完成，配置未完成。请运行 pion-agent setup 继续。' ;;
    en:setup_failed) printf '%s' 'Installation complete. Configuration is still pending. Run pion-agent setup to continue.' ;;
    zh:root_absolute) printf '%s' 'PION_AGENT_INSTALL_DIR 必须是绝对路径' ;;
    en:root_absolute) printf '%s' 'PION_AGENT_INSTALL_DIR must be an absolute path' ;;
    zh:foreign_checkout) printf '%s 已存在，但不是 Git 检出。请移走或删除它后重试。' "$@" ;;
    en:foreign_checkout) printf '%s already exists but is not a Git checkout. Move or remove it, then retry.' "$@" ;;
    zh:upgrade_detected) printf '%s' '检测到已有安装，正在升级…' ;;
    en:upgrade_detected) printf '%s' 'Existing installation detected. Upgrading...' ;;
    zh:upgrade) printf '%s' '升级 pion-agent' ;;
    en:upgrade) printf '%s' 'Upgrade pion-agent' ;;
    zh:upgrade_failed) printf '%s' '升级 pion-agent 失败。' ;;
    en:upgrade_failed) printf '%s' 'Could not upgrade pion-agent.' ;;
    zh:root_mkdir) printf '%s' '创建安装目录' ;;
    en:root_mkdir) printf '%s' 'Create install directory' ;;
    zh:root_mkdir_failed) printf '无法创建安装目录：%s' "$@" ;;
    en:root_mkdir_failed) printf 'Cannot create the install directory: %s' "$@" ;;
    zh:reuse_checkout) printf '复用已有检出：%s' "$@" ;;
    en:reuse_checkout) printf 'Reusing the existing checkout: %s' "$@" ;;
    zh:selfcheck) printf '%s' '自检' ;;
    en:selfcheck) printf '%s' Self-check ;;
    zh:selfcheck_failed) printf '%s' '自检失败（配置文件有误也会导致自检失败）。' ;;
    en:selfcheck_failed) printf '%s' 'Self-check failed. Check your configuration and the install log.' ;;
    zh:other_install) printf 'PATH 中另有一个 pion-agent（%s），两份安装共用同一套 profile。' "$@" ;;
    en:other_install) printf 'Another pion-agent is in PATH (%s); both installations use the same profiles.' "$@" ;;
    zh:check_step) printf '%s' '检查环境…' ;;
    en:check_step) printf '%s' 'Checking environment...' ;;
    zh:uv_step) printf '%s' '准备 uv…' ;;
    en:uv_step) printf '%s' 'Preparing uv...' ;;
    zh:source_step) printf '%s' '获取代码…' ;;
    en:source_step) printf '%s' 'Getting source code...' ;;
    zh:install_step) printf '%s' '创建虚拟环境并安装…' ;;
    en:install_step) printf '%s' 'Creating the virtual environment and installing...' ;;
    zh:check_link_step) printf '%s' '自检并创建命令链接…' ;;
    en:check_link_step) printf '%s' 'Running self-check and linking the command...' ;;
    zh:setup_step) printf '%s' '配置引导…' ;;
    en:setup_step) printf '%s' 'Configuration wizard...' ;;
    zh:done) printf '%s' '完成' ;;
    en:done) printf '%s' 'done' ;;
    zh:failed) printf '%s' '失败' ;;
    en:failed) printf '%s' failed ;;
    *) return 1 ;;
  esac
}

progress_begin() {
  PROGRESS_INDEX="$1"
  PROGRESS_TOTAL="$2"
  PROGRESS_TITLE="$3"
  PROGRESS_STARTED=$SECONDS
}

progress_bar() {
  local filled hashes='##########' dashes='----------'
  filled=$((10 * PROGRESS_INDEX / PROGRESS_TOTAL))
  printf '[%s%s] %s/%s' "${hashes:0:filled}" "${dashes:filled}" "$PROGRESS_INDEX" "$PROGRESS_TOTAL"
}

progress_frame() {
  local frame="$1" spinner="|/-\\"
  printf '\r\033[K%s [%s/%s] %s %ss\n\r\033[K' "${spinner:frame%4:1}" \
    "$PROGRESS_INDEX" "$PROGRESS_TOTAL" "$PROGRESS_TITLE" "$((SECONDS - PROGRESS_STARTED))" >&2
  progress_bar >&2
  printf '\033[1A' >&2
}

progress_end() {
  local state="$1" fd=1 mark="" color=""
  [ "$PROGRESS_INDEX" -gt 0 ] || return 0
  if [ "$state" = failed ]; then
    fd=2
  fi
  if [ "$PROGRESS_TTY" -eq 1 ]; then
    if [ "$state" = failed ]; then
      mark=FAIL
      color=31
      [ "$PROGRESS_UTF8" -eq 0 ] || mark='✗'
    else
      mark=OK
      color=32
      [ "$PROGRESS_UTF8" -eq 0 ] || mark='✓'
    fi
    if [ -z "${NO_COLOR:-}" ]; then
      printf -v mark '\033[%sm%s\033[0m' "$color" "$mark"
    fi
    mark=" $mark"
  fi
  printf '[%s/%s] %s%s %s\n' "$PROGRESS_INDEX" "$PROGRESS_TOTAL" "$PROGRESS_TITLE" "$mark" "$(msg "$state")" >&"$fd"
  if [ "$PROGRESS_TTY" -eq 1 ]; then
    progress_bar >&"$fd"
    printf '\n' >&"$fd"
  fi
  PROGRESS_INDEX=0
}

warn() {
  msg warning "$*" >&2
  printf '\n' >&2
}

redact_log() {
  # 先过滤再落盘，避免临时日志或正式日志保存疑似凭据。
  local escape=$'\033'
  LC_ALL=C sed -E \
    -e "s|${escape}\\[[0-?]*[ -/]*[@-~]||g" \
    -e 's/[[:cntrl:]]//g' \
    -e '/[Kk][Ee][Yy]|[Tt][Oo][Kk][Ee][Nn]|[Ss][Ee][Cc][Rr][Ee][Tt]|[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd]|[Aa][Uu][Tt][Hh][Oo][Rr][Ii][Zz][Aa][Tt][Ii][Oo][Nn]/s/.*/***/' \
    -e '/[[:alpha:]][[:alnum:]+.-]*:\/\/[^[:space:]\/@]+@/s/.*/***/' \
    -e '/(sk-|gh[pousr]_|github_pat_|glpat-|bcn_bot_)[[:alnum:]_-]{12,}/s/.*/***/'
}

fail_with_log() {
  local description="$1" rc="${2:-1}"
  progress_end failed
  printf '%s\n' "$(msg error "$description")" >&2
  if [ -n "$LOG_FILE" ]; then
    printf '%s\n' "$(msg log_path "$LOG_FILE")" >&2
    tail -n 20 "$LOG_FILE" | redact_log >&2 || true
  fi
  printf '%s\n' "$(msg retry)" >&2
  exit "$rc"
}

capture_logged() {
  local codes
  if "$@" 2>&1 | redact_log; then
    return 0
  else
    codes=("${PIPESTATUS[@]}")
  fi
  if [ "${codes[1]}" -ne 0 ]; then
    return "${codes[1]}"
  fi
  return "${codes[0]}"
}

run_logged() {
  local description="$1" pid frame=0 rc=0
  shift
  [ -w "$LOG_FILE" ] || fail_with_log "$(msg log_step_write "$description")"
  if [ "$PROGRESS_TTY" -eq 0 ] || [ "$PROGRESS_INDEX" -eq 0 ]; then
    capture_logged "$@" >>"$LOG_FILE"
    return
  fi
  capture_logged "$@" >>"$LOG_FILE" &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    progress_frame "$frame"
    frame=$((frame + 1))
    sleep 0.12
  done
  wait "$pid" || rc=$?
  if [ "$frame" -gt 0 ]; then
    printf '\r\033[K\033[1B\r\033[K\033[1A\r' >&2
  fi
  return "$rc"
}

attach_log() {
  local target="$1/install.log" temporary="$LOG_FILE"
  if [ -L "$target" ] || { [ -e "$target" ] && [ ! -f "$target" ]; } \
    || ! (umask 077 && cat "$temporary" >>"$target") 2>/dev/null; then
    fail_with_log "$(msg log_unwritable "$target")"
  fi
  LOG_FILE="$target"
  rm -f "$temporary" || fail_with_log "$(msg log_remove "$temporary")"
}

die() {
  fail_with_log "$*"
}

detect_platform() {
  case "$(uname -s)" in
    Darwin) printf 'darwin\n' ;;
    Linux) printf 'linux\n' ;;
    *) die "$(msg unsupported)" ;;
  esac
}

require_git() {
  if command -v git >/dev/null 2>&1; then
    return 0
  fi
  case "$1" in
    darwin) die "$(msg git_macos)" ;;
    *) die "$(msg git_linux)" ;;
  esac
}

install_uv() {
  curl -LsSf "$1" | env UV_NO_MODIFY_PATH=1 sh
}

# 打印 uv 的绝对路径。刚装好的 uv 不在当前 PATH 里，所以后续一律用绝对路径。
ensure_uv() {
  local found candidate installer
  if found="$(command -v uv 2>/dev/null)" && [ -n "$found" ]; then
    printf '%s\n' "$found"
    return 0
  fi
  command -v curl >/dev/null 2>&1 || die "$(msg no_curl)"
  installer="${PION_AGENT_UV_INSTALLER:-https://astral.sh/uv/install.sh}"
  warn "$(msg bootstrap_uv)"
  run_logged "$(msg uv_install)" install_uv "$installer" </dev/null \
    || die "$(msg uv_failed)"
  for candidate in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv"; do
    if [ -x "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  die "$(msg uv_missing)"
}

# fresh：没有检出；partial：检出在、venv 没有可用的 pion-agent；installed：都在；foreign：src 不是 Git 检出
install_state() {
  local root="$1"
  if [ ! -e "$root/src" ]; then
    printf 'fresh\n'
  elif [ ! -e "$root/src/.git" ]; then
    printf 'foreign\n'
  elif [ -x "$root/venv/bin/pion-agent" ]; then
    printf 'installed\n'
  else
    printf 'partial\n'
  fi
}

clone_repo() {
  run_logged "$(msg clone)" env GIT_TERMINAL_PROMPT=0 git clone --branch main -- "$1" "$2" </dev/null \
    || die "$(msg clone_failed)"
}

create_venv() {
  local uv="$1" venv="$2" src="$3"
  run_logged "$(msg python_install)" env UV_PYTHON_INSTALL_BIN=0 "$uv" python install 3.11 </dev/null \
    || die "$(msg python_failed)"
  run_logged "$(msg venv)" env UV_VENV_CLEAR=1 "$uv" venv --seed --python 3.11 "$venv" </dev/null \
    || die "$(msg venv_failed)"
  run_logged "$(msg install)" "$venv/bin/python" -m pip install -e "$src" </dev/null \
    || die "$(msg install_failed)"
}

link_command() {
  local venv="$1" bindir="$2"
  local target="$venv/bin/pion-agent"
  local link="$bindir/pion-agent"
  run_logged "$(msg link_dir)" mkdir -p "$bindir" || die "$(msg link_dir_failed)"
  if [ -L "$link" ] && [ "$(readlink "$link")" = "$target" ]; then
    return 0
  fi
  if [ -e "$link" ] || [ -L "$link" ]; then
    if [ -L "$link" ]; then
      warn "$(msg link_existing_target "$link" "$(readlink "$link")" "$target")"
    else
      warn "$(msg link_existing "$link" "$target")"
    fi
    return 0
  fi
  run_logged "$(msg link)" ln -s "$target" "$link" || die "$(msg link_failed)"
}

write_path_config() {
  local file="$1" placement="$2" block="$3"
  local marker='# pion-agent installer PATH'
  local tmp
  if [ -e "$file" ]; then
    [ -f "$file" ] && [ -r "$file" ] && [ -w "$file" ] || return 1
    if grep -Fxq "$marker" "$file"; then
      return 0
    fi
  fi
  if [ "$placement" = append ]; then
    printf '\n%s\n%s\n' "$marker" "$block" >>"$file"
    return
  fi
  tmp="$(mktemp)" || return 1
  if ! { printf '%s\n%s\n\n' "$marker" "$block" &&
    { [ ! -e "$file" ] || cat "$file"; }; } >"$tmp"; then
    rm -f "$tmp"
    return 1
  fi
  # Write through existing symlinks and keep the startup file's permissions.
  local rc=0
  cat "$tmp" >"$file" || rc=$?
  rm -f "$tmp"
  return "$rc"
}

configure_path() {
  local bindir="$1" file login placement=append
  # The startup shell expands these variables when it reads the file.
  # shellcheck disable=SC2016
  local block='case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) export PATH="$HOME/.local/bin${PATH:+:$PATH}" ;;
esac'
  case "${SHELL##*/}" in
    fish)
      file="${XDG_CONFIG_HOME:-$HOME/.config}/fish/conf.d/pion-agent-path.fish"
      # shellcheck disable=SC2016
      block='fish_add_path --global --path "$HOME/.local/bin"'
      ;;
    zsh)
      file="${ZDOTDIR:-$HOME}/.zshrc"
      ;;
    bash|'')
      file="$HOME/.bashrc"
      placement=prepend
      # Bash login shells read the first available user profile.
      for login in "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile"; do
        [ ! -r "$login" ] || break
      done
      if ! write_path_config "$login" append "$block"; then
        warn "$(msg path_failed "$login" "$bindir")"
      fi
      ;;
    sh|dash|ksh)
      file="$HOME/.profile"
      ;;
    *)
      warn "$(msg path_failed "${SHELL:-shell}" "$bindir")"
      return 0
      ;;
  esac
  if mkdir -p "${file%/*}" && write_path_config "$file" "$placement" "$block"; then
    printf '%s\n' "$(msg path_configured "$bindir")"
  else
    warn "$(msg path_failed "$file" "$bindir")"
  fi
}

# 引导失败不回滚安装：把 setup 的退出码原样返回。
run_setup() {
  local bin="$1"
  local tty="${PION_AGENT_TTY:-/dev/tty}"
  local rc=0
  if [ -n "${PION_AGENT_NO_SETUP:-}" ] || ! [ -r "$tty" ] || ! [ -w "$tty" ] \
    || ! (: <"$tty") 2>/dev/null; then
    printf '%s\n' "$(msg setup_pending)"
    return 0
  fi
  PION_AGENT_LANG="$INSTALL_LANG" "$bin" setup <"$tty" || rc=$?
  if [ "$rc" -ne 0 ]; then
    printf '%s\n' "$(msg setup_failed)" >&2
  fi
  return "$rc"
}

main() {
  local platform root src venv uv state repo bindir other rc=0
  if [ -t 1 ] && [ -t 2 ] && [ -n "${TERM:-}" ] && [ "$TERM" != dumb ]; then
    PROGRESS_TTY=1
  fi
  case "$(install_locale)" in
    *[Uu][Tt][Ff]-8*|*[Uu][Tt][Ff]8*) PROGRESS_UTF8=1 ;;
  esac
  progress_begin 1 6 "$(msg check_step)"
  LOG_FILE="$(mktemp "${TMPDIR:-/tmp}/pion-agent-install.XXXXXXXX")" || die "$(msg log_temp)"
  printf '=== %s pion-agent install (pid %s) ===\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$$" >"$LOG_FILE" \
    || die "$(msg log_unwritable "$LOG_FILE")"
  root="${PION_AGENT_INSTALL_DIR:-$HOME/.pion-agent}"
  case "$root" in
    /*) ;;
    *) die "$(msg root_absolute)" ;;
  esac
  src="$root/src"
  venv="$root/venv"
  repo="${PION_AGENT_REPO:-$DEFAULT_REPO}"
  bindir="$HOME/.local/bin"
  if [ -d "$root" ]; then
    attach_log "$root"
  fi

  platform="$(detect_platform)"
  require_git "$platform"
  state="$(install_state "$root")"
  if [ "$state" = "foreign" ]; then
    die "$(msg foreign_checkout "$src")"
  fi

  if [ "$state" = "installed" ]; then
    PROGRESS_TOTAL=2
    progress_end 'done'
    progress_begin 2 2 "$(msg upgrade_detected)"
    run_logged "$(msg upgrade)" "$venv/bin/pion-agent" update --yes </dev/null || rc=$?
    # 首次安装若在链接前失败，重跑会走到这里；补链接，幂等且不覆盖
    link_command "$venv" "$bindir"
    if [ "$rc" -ne 0 ]; then
      configure_path "$bindir"
      fail_with_log "$(msg upgrade_failed)" "$rc"
    fi
    progress_end 'done'
    configure_path "$bindir"
    exit 0
  fi

  progress_end 'done'
  progress_begin 2 6 "$(msg uv_step)"
  uv="$(ensure_uv)"

  progress_end 'done'
  progress_begin 3 6 "$(msg source_step)"
  if [ "$state" = "fresh" ]; then
    # 数据主目录由程序按 0700 创建；已存在的目录不改权限
    if [ "$LOG_FILE" != "$root/install.log" ]; then
      (umask 077 && run_logged "$(msg root_mkdir)" mkdir -p "$root") || die "$(msg root_mkdir_failed "$root")"
      attach_log "$root"
    fi
    clone_repo "$repo" "$src"
  else
    printf '%s\n' "$(msg reuse_checkout "$src")"
  fi

  progress_end 'done'
  progress_begin 4 6 "$(msg install_step)"
  create_venv "$uv" "$venv" "$src"

  progress_end 'done'
  progress_begin 5 6 "$(msg check_link_step)"
  run_logged "$(msg selfcheck)" "$venv/bin/python" -m pion_agent selfcheck </dev/null \
    || die "$(msg selfcheck_failed)"
  link_command "$venv" "$bindir"
  other="$(command -v pion-agent 2>/dev/null || true)"
  if [ -n "$other" ] && [ "$other" != "$bindir/pion-agent" ]; then
    warn "$(msg other_install "$other")"
  fi

  progress_end 'done'
  progress_begin 6 6 "$(msg setup_step)"
  printf '[%s/%s] %s\n' "$PROGRESS_INDEX" "$PROGRESS_TOTAL" "$PROGRESS_TITLE"
  if [ "$PROGRESS_TTY" -eq 1 ]; then
    progress_bar
    printf '\n'
  fi
  if run_setup "$venv/bin/pion-agent"; then
    progress_end 'done'
  else
    rc=$?
    progress_end failed
  fi
  # 放在最后，避免 PATH 配置提示被 setup 的长输出冲掉
  configure_path "$bindir"
  exit "$rc"
}

[ -n "${PION_AGENT_INSTALL_SOURCED:-}" ] || main "$@"
