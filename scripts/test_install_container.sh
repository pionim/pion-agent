#!/usr/bin/env bash
# 在干净的 Ubuntu 容器里验收 install.sh。需要 docker 和网络。
#   bash scripts/test_install_container.sh
#
# 当前检出可能是 git worktree，且 main 可能不是被测代码，所以先用 HEAD 生成一个
# 临时裸仓库（main = HEAD），只读挂进容器作为 PION_AGENT_REPO。

set -euo pipefail

IMAGE="ubuntu:24.04"
SHELLCHECK_IMAGE="koalaman/shellcheck:stable"

fail() {
  printf '错误：%s\n' "$*" >&2
  exit 1
}

command -v docker >/dev/null 2>&1 || fail "没有找到 docker，无法运行容器验收。"
docker info >/dev/null 2>&1 || fail "docker 不可用（守护进程未运行或无权限）。"

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

printf '== 生成临时裸仓库（main = 当前 HEAD）==\n'
git -C "$repo" rev-parse --verify HEAD >/dev/null 2>&1 || fail "当前目录不是有提交的 git 仓库。"
git init --bare -q "$tmp/repo.git"
git -C "$tmp/repo.git" fetch -q "$repo" HEAD:refs/heads/main
git -C "$tmp/repo.git" symbolic-ref HEAD refs/heads/main
cp "$repo/install.sh" "$tmp/install.sh"

printf '== shellcheck install.sh ==\n'
docker run --rm -e LANG=C.UTF-8 -v "$tmp/install.sh:/mnt/install.sh:ro" \
  "$SHELLCHECK_IMAGE" /mnt/install.sh \
  || fail "shellcheck 未通过。"
printf 'shellcheck 通过\n'

printf '== 容器内安装 ==\n'
docker run --rm \
  -v "$tmp/repo.git:/src.git:ro" \
  -v "$tmp/install.sh:/src/install.sh:ro" \
  "$IMAGE" bash -c '
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq curl git ca-certificates >/dev/null
useradd -m tester
# 只读挂载的仓库属于别的 uid，git 会拒绝；复制一份给 tester 再克隆。
cp -r /src.git /home/tester/repo.git
chown -R tester:tester /home/tester/repo.git
su tester -c "bash -s" <<"INNER"
set -euo pipefail
export PION_AGENT_REPO=/home/tester/repo.git PION_AGENT_NO_SETUP=1 LC_ALL=C
cd "$HOME"

echo "---- 第一次运行 ----"
bash /src/install.sh
test -L "$HOME/.local/bin/pion-agent"
"$HOME/.local/bin/pion-agent" --help >/dev/null
"$HOME/.pion-agent/venv/bin/python" -m pip --version
echo "第一次运行断言通过"

echo "---- 第二次运行（走升级路径）----"
rc=0
bash /src/install.sh >"$HOME/second.log" 2>&1 || rc=$?
cat "$HOME/second.log"
grep -Fq "[2/2] Existing installation detected. Upgrading..." "$HOME/second.log" \
  || { echo "错误：第二次运行没有走升级路径" >&2; exit 1; }
install_log="$HOME/.pion-agent/install.log"
[ "$(grep -c "^=== .* pion-agent install" "$install_log")" -eq 2 ] \
  || { echo "错误：安装日志缺少两次运行的时间戳" >&2; exit 1; }
# update 只从程序内置的正式仓库地址拉取，结果取决于该仓库 main 与被测提交的关系：
# 一致或可快进时成功；仓库为空、不可达或被测提交不在其历史中时失败。
# 两种结果都接受，但必须如实传回：成功要有结果行，失败要有 update 的报错。
if [ "$rc" -eq 0 ]; then
  grep -Eq "Already up to date|Updated to" "$install_log" \
    || { echo "错误：第二次运行成功但没有看到 update 的结果" >&2; exit 1; }
else
  grep -Fq "Install log: $install_log" "$HOME/second.log" \
    && grep -Eq "fatal:|cannot fast-forward|[Ff]ailed|Could not" "$HOME/second.log" \
    || { echo "错误：第二次运行失败但没有看到 update 的报错" >&2; exit 1; }
fi
echo "第二次运行断言通过（退出码 $rc）"
INNER
'
printf '容器验收通过\n'
