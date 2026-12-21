#!/usr/bin/env bash
# pion-agent 一键安装脚本
#   curl -fsSL https://agent.pion.im/install.sh | bash
#
# 环境变量：
#   PION_AGENT_INSTALL_DIR  安装根目录（默认 ~/.pion-agent，src 与 venv 在其下）
#   PION_AGENT_REPO         首次 clone 的仓库地址（只影响首次安装）
#   PION_AGENT_NO_SETUP     非空则安装后不进入 setup 引导
#
# 兼容 macOS 自带的 bash 3.2；不使用 sudo，不修改 shell 配置文件。

set -euo pipefail

DEFAULT_REPO="https://github.com/pionim/pion-agent.git"

step() {
  printf '[%s/6] %s\n' "$1" "$2"
}

warn() {
  printf '提示：%s\n' "$*" >&2
}

die() {
  printf '错误：%s\n' "$*" >&2
  exit 1
}

detect_platform() {
  case "$(uname -s)" in
    Darwin) printf 'darwin\n' ;;
    Linux) printf 'linux\n' ;;
    *) die "只支持 macOS 和 Linux" ;;
  esac
}

require_git() {
  if command -v git >/dev/null 2>&1; then
    return 0
  fi
  case "$1" in
    darwin) die "没有找到 git。请先运行 xcode-select --install 安装命令行工具，再重新执行本脚本。" ;;
    *) die "没有找到 git。请先安装，例如 sudo apt install git 或 sudo dnf install git，再重新执行本脚本。" ;;
  esac
}

# 打印 uv 的绝对路径。刚装好的 uv 不在当前 PATH 里，所以后续一律用绝对路径。
ensure_uv() {
  local found candidate installer
  if found="$(command -v uv 2>/dev/null)" && [ -n "$found" ]; then
    printf '%s\n' "$found"
    return 0
  fi
  command -v curl >/dev/null 2>&1 || die "没有找到 curl，无法安装 uv。请先安装 curl。"
  installer="${PION_AGENT_UV_INSTALLER:-https://astral.sh/uv/install.sh}"
  warn "正在安装 uv（只装到用户目录，不修改 shell 配置）…"
  { curl -LsSf "$installer" | env UV_NO_MODIFY_PATH=1 sh; } >&2 \
    || die "uv 安装失败。请检查网络，或参考 https://docs.astral.sh/uv/ 手动安装后重试。"
  for candidate in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv"; do
    if [ -x "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  die "uv 安装后仍找不到可执行文件。请手动安装 uv 后重试。"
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
  GIT_TERMINAL_PROMPT=0 git clone --branch main -- "$1" "$2" </dev/null || die "克隆仓库失败：$1"
}

create_venv() {
  local uv="$1" venv="$2" src="$3"
  UV_PYTHON_INSTALL_BIN=0 "$uv" python install 3.11 </dev/null || die "安装 Python 3.11 失败。"
  UV_VENV_CLEAR=1 "$uv" venv --seed --python 3.11 "$venv" </dev/null || die "创建虚拟环境失败。"
  "$venv/bin/python" -m pip install -e "$src" </dev/null || die "安装 pion-agent 失败。"
}

link_command() {
  local venv="$1" bindir="$2"
  local target="$venv/bin/pion-agent"
  local link="$bindir/pion-agent"
  mkdir -p "$bindir"
  if [ -L "$link" ] && [ "$(readlink "$link")" = "$target" ]; then
    return 0
  fi
  if [ -e "$link" ] || [ -L "$link" ]; then
    if [ -L "$link" ]; then
      warn "$link 已存在，指向 $(readlink "$link")，没有覆盖。请自行处理，或直接使用 $target"
    else
      warn "$link 已存在，没有覆盖。请自行处理，或直接使用 $target"
    fi
    return 0
  fi
  ln -s "$target" "$link"
}

path_hint() {
  local bindir="$1"
  case ":$PATH:" in
    *":$bindir:"*) return 0 ;;
  esac
  printf '%s 不在 PATH 中。请把下面这行加入你的 shell 配置后重新打开终端：\n' "$bindir"
  case "${SHELL:-}" in
    */fish|fish)
      printf '  fish_add_path ~/.local/bin\n'
      ;;
    */zsh|zsh)
      # shellcheck disable=SC2016
      printf '  export PATH="$HOME/.local/bin:$PATH"    # 写入 ~/.zshrc\n'
      ;;
    *)
      # shellcheck disable=SC2016
      printf '  export PATH="$HOME/.local/bin:$PATH"    # 写入 ~/.bashrc\n'
      ;;
  esac
}

# 引导失败不回滚安装：把 setup 的退出码原样返回。
run_setup() {
  local bin="$1"
  local tty="${PION_AGENT_TTY:-/dev/tty}"
  local rc=0
  if [ -n "${PION_AGENT_NO_SETUP:-}" ] || ! [ -r "$tty" ] || ! [ -w "$tty" ] \
    || ! (: <"$tty") 2>/dev/null; then
    printf '安装完成，尚未配置。请运行 pion-agent setup\n'
    return 0
  fi
  "$bin" setup <"$tty" || rc=$?
  if [ "$rc" -ne 0 ]; then
    printf '安装完成，配置未完成。请运行 pion-agent setup 继续。\n' >&2
  fi
  return "$rc"
}

main() {
  local platform root src venv uv state repo bindir other rc=0
  root="${PION_AGENT_INSTALL_DIR:-$HOME/.pion-agent}"
  case "$root" in
    /*) ;;
    *) die "PION_AGENT_INSTALL_DIR 必须是绝对路径" ;;
  esac
  src="$root/src"
  venv="$root/venv"
  repo="${PION_AGENT_REPO:-$DEFAULT_REPO}"
  bindir="$HOME/.local/bin"

  step 1 "检查环境…"
  platform="$(detect_platform)"
  require_git "$platform"
  state="$(install_state "$root")"
  if [ "$state" = "foreign" ]; then
    die "$src 已存在，但不是 Git 检出。请移走或删除它后重试。"
  fi

  if [ "$state" = "installed" ]; then
    printf '检测到已有安装，正在升级…\n'
    "$venv/bin/pion-agent" update --yes </dev/null || rc=$?
    # 首次安装若在链接前失败，重跑会走到这里；补链接，幂等且不覆盖
    link_command "$venv" "$bindir"
    path_hint "$bindir"
    exit "$rc"
  fi

  step 2 "准备 uv…"
  uv="$(ensure_uv)"

  step 3 "获取代码…"
  if [ "$state" = "fresh" ]; then
    # 数据主目录由程序按 0700 创建；已存在的目录不改权限
    [ -d "$root" ] || (umask 077 && mkdir -p "$root")
    clone_repo "$repo" "$src"
  else
    printf '复用已有检出：%s\n' "$src"
  fi

  step 4 "创建虚拟环境并安装…"
  create_venv "$uv" "$venv" "$src"

  step 5 "自检并创建命令链接…"
  "$venv/bin/python" -m pion_agent selfcheck </dev/null || die "自检失败，请查看上面的报错（配置文件有误也会导致自检失败）。"
  link_command "$venv" "$bindir"
  other="$(command -v pion-agent 2>/dev/null || true)"
  if [ -n "$other" ] && [ "$other" != "$bindir/pion-agent" ]; then
    warn "PATH 中另有一个 pion-agent（$other），两份安装共用同一套 profile。"
  fi

  step 6 "配置引导…"
  run_setup "$venv/bin/pion-agent" || rc=$?
  # 放在最后，避免提示被 setup 的长输出冲掉
  path_hint "$bindir"
  exit "$rc"
}

[ -n "${PION_AGENT_INSTALL_SOURCED:-}" ] || main "$@"
