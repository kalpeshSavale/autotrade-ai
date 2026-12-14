#!/usr/bin/env bash
# AutoTrade AI - safe update on the server (PAPER TRADING ONLY).
#
#   sudo bash /opt/autotrade/deploy/update.sh                 # newest commit of the branch
#   sudo bash /opt/autotrade/deploy/update.sh --to <commit>   # a specific (e.g. older) commit = rollback
#   add --restart-bot to also restart a RUNNING bot during market hours
#
# Order of work, so a bad version can never replace a good one:
#   1. git fetch (download only; the live folder is not changed yet)
#   2. copy the new version to a staging folder, install requirements there in a
#      separate staging venv, and run ALL tests (pytest) there
#   3. tests FAIL  -> stop. The live folder, its venv and the running services are
#                     untouched: the old version keeps running. The reason is shown.
#   4. tests PASS  -> move the live folder to the new commit (git pull = fast-forward),
#                     install requirements, check the trader starts its imports, reinstall
#                     the systemd units + sudoers rule, restart the panel.
#                     The bot: if it is not running, the 08:55 timer starts the new version.
#                     If it is running OUTSIDE market hours it is restarted (graceful stop);
#                     DURING trading hours (08:50-15:30 IST, Mon-Fri) only with --restart-bot.
#   If a step in 4 fails, the live folder goes back to the old commit.
set -euo pipefail

APP_USER="autotrade"
APP_DIR="/opt/autotrade"
STAGE_ROOT="/opt/autotrade-update"
STAGE_SRC="$STAGE_ROOT/src"
STAGE_VENV="$STAGE_ROOT/venv"
SYSTEMCTL="/usr/bin/systemctl"
BOT="autotrade-bot.service"
PANEL="autotrade-panel.service"

TARGET=""
RESTART_BOT=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --to) TARGET="${2:?--to needs a commit}"; shift 2 ;;
        --restart-bot) RESTART_BOT=1; shift ;;
        *) echo "unknown option: $1"; exit 2 ;;
    esac
done

say()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33mWARNING: %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mNOT UPDATED: %s\033[0m\n' "$*" >&2; exit 1; }
as_app() { sudo -u "$APP_USER" -H "$@"; }

[[ $EUID -eq 0 ]] || die "run as root: sudo bash $0"
cd "$APP_DIR"
git_app() { as_app git -C "$APP_DIR" "$@"; }

if [[ -n "$(git_app status --porcelain --untracked-files=no)" ]]; then
    die "files in $APP_DIR were changed by hand (git status). Undo that first; nothing was changed."
fi
OLD="$(git_app rev-parse HEAD)"
BRANCH="$(git_app config --get autotrade.branch || true)"
if [[ -z "$BRANCH" ]]; then
    BRANCH="$(git_app symbolic-ref --short -q HEAD || echo master)"
    git_app config autotrade.branch "$BRANCH"
fi

# ------------------------------------------------------------------ 1. fetch
say "Fetching (branch $BRANCH)"
git_app fetch --prune origin || die "git fetch failed (internet / deploy key?). The old version keeps running."
if [[ -z "$TARGET" ]]; then
    NEW="$(git_app rev-parse "origin/$BRANCH")"
else
    NEW="$(git_app rev-parse --verify "$TARGET^{commit}")" || die "unknown commit '$TARGET'"
fi
echo "Running now: $(git_app log -1 --format='%h %ad %s' --date=short "$OLD")"
echo "Target:      $(git_app log -1 --format='%h %ad %s' --date=short "$NEW")"
if [[ "$NEW" == "$OLD" ]]; then
    echo "Already on this version. Nothing to do."
    exit 0
fi

# ------------------------------------------------------------------ 2. test in staging
say "Testing the new version in $STAGE_SRC (live folder untouched)"
install -d -m 750 -o "$APP_USER" -g "$APP_USER" "$STAGE_ROOT"
git_app worktree remove --force "$STAGE_SRC" >/dev/null 2>&1 || rm -rf "$STAGE_SRC"
git_app worktree prune
git_app worktree add --force --detach "$STAGE_SRC" "$NEW" >/dev/null
cleanup() { git_app worktree remove --force "$STAGE_SRC" >/dev/null 2>&1 || true; }
trap cleanup EXIT

PYTHON="$(readlink -f "$APP_DIR/.venv/bin/python")"
[[ -x "$STAGE_VENV/bin/python" ]] || as_app "$PYTHON" -m venv "$STAGE_VENV"
as_app "$STAGE_VENV/bin/python" -m pip install --quiet --upgrade pip
as_app "$STAGE_VENV/bin/python" -m pip install --quiet -r "$STAGE_SRC/requirements.txt" \
    || die "installing the requirements of the new version failed. The old version keeps running."

TEST_LOG="$STAGE_ROOT/pytest_$(date +%Y%m%d_%H%M%S).log"
# Lowest CPU / disk priority: on a small server (t3.small) the tests must never slow down a running bot.
if ! (cd "$STAGE_SRC" && as_app nice -n 19 ionice -c 3 "$STAGE_VENV/bin/python" -m pytest -q -p no:cacheprovider) >"$TEST_LOG" 2>&1; then
    tail -n 30 "$TEST_LOG"
    die "tests FAILED for $(git_app log -1 --format=%h "$NEW") (full output: $TEST_LOG). The old version keeps running."
fi
tail -n 1 "$TEST_LOG"
echo "All tests passed."

# ------------------------------------------------------------------ 3. switch the live folder
say "Switching $APP_DIR to the new version"
rollback() {
    warn "$1 - going back to $(git_app log -1 --format=%h "$OLD")"
    git_app checkout --quiet --detach "$OLD" || true
    [[ -n "$ORIG_REF" ]] && git_app checkout --quiet -B "$ORIG_REF" "$OLD" || true
    as_app .venv/bin/python -m pip install --quiet -r requirements.txt || true
    die "$1. The old version is back in place (services were not restarted)."
}
ORIG_REF="$(git_app symbolic-ref --short -q HEAD || true)"
if [[ -z "$TARGET" ]]; then
    git_app checkout --quiet "$BRANCH" || rollback "git checkout $BRANCH failed"
    git_app merge --quiet --ff-only "$NEW" || rollback "git pull (fast-forward) failed"
else
    git_app checkout --quiet --detach "$NEW" || rollback "git checkout failed"
fi
as_app .venv/bin/python -m pip install --quiet -r requirements.txt || rollback "pip install failed"
set +e
as_app .venv/bin/python scripts/run_paper_trader.py --is-running >/dev/null
code=$?
set -e
[[ $code -eq 0 || $code -eq 3 ]] || rollback "the trader program does not start (exit $code)"

install -m 644 deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
if visudo -cf deploy/sudoers-autotrade >/dev/null; then
    install -m 440 -o root -g root deploy/sudoers-autotrade /etc/sudoers.d/autotrade
else
    warn "deploy/sudoers-autotrade has a syntax error; the installed rule was kept"
fi
$SYSTEMCTL daemon-reload
$SYSTEMCTL enable --quiet autotrade-bot.timer autotrade-healthcheck.timer autotrade-panel.service

# ------------------------------------------------------------------ 4. restart
say "Restarting services"
$SYSTEMCTL restart "$PANEL" && echo "Panel restarted."
if $SYSTEMCTL is-active --quiet "$BOT"; then
    DOW="$(TZ=Asia/Kolkata date +%u)"; HM="$(TZ=Asia/Kolkata date +%H%M)"
    if [[ $RESTART_BOT -eq 0 && $DOW -le 5 && 10#$HM -ge 850 && 10#$HM -lt 1530 ]]; then
        warn "the bot is running during trading hours; NOT restarted. It uses the new version from its"
        warn "next start (next weekday 08:55). To restart it now (graceful; positions reload): add --restart-bot"
    else
        # SIGTERM from systemd = graceful stop (final report); no stop flag here, because
        # a fresh stop flag would also stop the NEW trader right after it starts.
        $SYSTEMCTL restart "$BOT" && echo "Bot restarted (graceful stop, then start)."
    fi
else
    echo "Bot is not running; the 08:55 timer starts the new version."
fi
say "Updated: $(git_app log -1 --format='%h %s')"
echo "Previous version was $(git_app log -1 --format=%h "$OLD"). To go back:  sudo bash $APP_DIR/deploy/update.sh --to $(git_app log -1 --format=%h "$OLD")"
