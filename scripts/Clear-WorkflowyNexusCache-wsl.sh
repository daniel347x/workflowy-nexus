#!/usr/bin/env bash
#
# Clear-WorkflowyNexusCache-wsl.sh
# WSL-side analogue of Clear-WorkflowyNexusCache.ps1 (Windows).
#
# Surgical, FAIL-CLOSED uv-cache reset for workflowy-nexus-mcp-tools, for the
# WSL side of the split environment (OpenCode server + its workflowy-mcp child).
#
# ═══════════════════════════════════════════════════════════════════════════
# WHY THIS IS NOT A PORT OF THE POWERSHELL SCRIPT
# ═══════════════════════════════════════════════════════════════════════════
# The Windows script's core safety device is the quarantine RENAME, which works
# because Windows refuses to rename a directory containing a locked python.exe.
# On Linux THAT PROTECTION DOES NOT EXIST: you can rename and delete a directory
# whose files are open, and it succeeds SILENTLY while corrupting the running
# process. So on Linux the process preflight is the ONLY safety net. This script
# therefore treats the preflight as inviolable: if anything is using a candidate
# cache entry, it REFUSES and exits non-zero. There is no warn-and-continue mode.
#
# It also covers a cache area the PowerShell script does not: environments-v2,
# where `uv tool uvx` keeps symlinked tool environments pointing into archive-v0.
# Stale symlinks there survive an archive-only cleanup and are exactly the
# "older cache entries interfering" class of bug. (environments-v2 exists on the
# Windows side too -- consider back-porting this to the .ps1.)
#
# The rename-before-delete discipline is kept anyway: it is still the atomic
# eligibility gate (if rename fails, the original cache key is untouched), and a
# quarantined entry cannot be reused by uv even if rm -rf later fails.
#
# ═══════════════════════════════════════════════════════════════════════════
# WHAT IT CANNOT SEE
# ═══════════════════════════════════════════════════════════════════════════
# A broker spawned on the WINDOWS side is a Windows process. WSL cannot enumerate
# or kill it. This script DETECTS it by TCP probe (default: the WSL default
# gateway, port 8765) and reports it, but does not treat it as a blocker: the
# Windows broker runs out of the WINDOWS uv cache, which this script never
# touches. Use --kill-windows-broker (opt-in, via WSL interop) if you want it
# stopped too -- that drops every tab connection for every MCP client.
#
# Usage:
#   bash Clear-WorkflowyNexusCache-wsl.sh [--dry-run] [--yes]
#        [--stop-opencode] [--kill-mcp] [--kill-windows-broker]
#        [--keep-git-checkouts] [--cache-root PATH]
#
# FLAG SEMANTICS -- what each kill flag owns:
#   --stop-opencode        stops `opencode serve` (its `attach` TUI clients drop).
#   --kill-mcp             stops EVERY WSL-side process that executes from this
#                          cache: the workflowy-mcp server, its `uv tool uvx`
#                          wrapper, AND a WSL-side glimpse broker. Killing the
#                          broker is not local -- it is the ONE shared hub, so
#                          the Windows MCP and every Chrome tab lose it too until
#                          some MCP server respawns it. That is intended here:
#                          after a cache clear the respawning side picks up the
#                          NEW code, which is the whole point of activating.
#   --kill-windows-broker  opt-in, crosses into Windows via WSL interop.
#
# Deliberately NOT killed by any flag: detached CARTOGRAPHER background jobs.
# They are detected as blockers and the run REFUSES (exit 3). Let them finish.
#
# Typical sequence before activating new commits:
#   1. Confirm in OpenCode that no conductor/worker is running.
#   2. bash Clear-WorkflowyNexusCache-wsl.sh --stop-opencode --yes
#   3. Kill the Windows broker (its PowerShell window) + run the .ps1 if the
#      Windows side also needs updating.
#   4. Restart OpenCode DETACHED via the sanctioned script:
#        wsl bash -lc "setsid bash /mnt/e/__daniel347x/__Dan_Root/__repos/opencode-companion/scripts/restart_oc_server.sh > /tmp/restart_oc.log 2>&1 < /dev/null &"
#      uvx re-fetches/rebuilds from git+https on next launch.
#
# Exit codes: 0 clean (or nothing to do) · 2 usage/env error ·
#             3 REFUSED, live process using the cache · 4 partial (quarantined)

set -uo pipefail

# ─────────────────────────────────────────────────────────────────────────────
# Options
# ─────────────────────────────────────────────────────────────────────────────
DRY_RUN=0
ASSUME_YES=0
STOP_OPENCODE=0
KILL_MCP=0
KILL_WINDOWS_BROKER=0
KEEP_GIT_CHECKOUTS=0
CACHE_ROOT="${UV_CACHE_DIR:-$HOME/.cache/uv}"

usage() { sed -n '2,60p' "$0" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)               DRY_RUN=1 ;;
    --yes|-y)                ASSUME_YES=1 ;;
    --stop-opencode)         STOP_OPENCODE=1 ;;
    --kill-mcp)              KILL_MCP=1 ;;
    --kill-windows-broker)   KILL_WINDOWS_BROKER=1 ;;
    --keep-git-checkouts)   KEEP_GIT_CHECKOUTS=1 ;;
    --cache-root)            shift; CACHE_ROOT="${1:?--cache-root needs a path}" ;;
    -h|--help)               usage; exit 0 ;;
    *) echo "UNKNOWN OPTION: $1" >&2; usage; exit 2 ;;
  esac
  shift
done

ARCHIVE_ROOT="$CACHE_ROOT/archive-v0"
ENV_ROOT="$CACHE_ROOT/environments-v2"
GIT_CHECKOUTS_ROOT="$CACHE_ROOT/git-v0/checkouts"
QUARANTINE_PREFIX=".workflowy-nexus-quarantine-"
PYPROJECT_NAME="workflowy-nexus-mcp-tools"
BROKER_PORT="${WORKFLOWY_BROKER_PORT:-8765}"
WIN_HOST="${WORKFLOWY_BROKER_DIAL_HOST:-$(ip route show default 2>/dev/null | awk '{print $3; exit}')}"
# Overridable: OPENCODE_RESTART_SCRIPT=/some/path bash Clear-WorkflowyNexusCache-wsl.sh
RESTART_SCRIPT="${OPENCODE_RESTART_SCRIPT:-/mnt/e/__daniel347x/__Dan_Root/__repos/opencode-companion/scripts/restart_oc_server.sh}"

SELF_PID=$$
SELF_PPID=$PPID

c_red=$'\033[31m'; c_yel=$'\033[33m'; c_grn=$'\033[32m'; c_cyn=$'\033[36m'; c_dim=$'\033[2m'; c_off=$'\033[0m'
say()  { printf '%s\n' "$*"; }
head_(){ printf '\n%s=== %s ===%s\n' "$c_cyn" "$*" "$c_off"; }
warn() { printf '%s\n' "${c_yel}WARN:${c_off} $*"; }
bad()  { printf '%s\n' "${c_red}$*${c_off}"; }
good() { printf '%s\n' "${c_grn}$*${c_off}"; }

# ─────────────────────────────────────────────────────────────────────────────
# Helpers defined EARLY because the "nothing to do" exits in Phases 0 and 1 use
# them. The whole point: when there is nothing left to clear is precisely when
# the human wants to (re)start the server, so those paths must still print the
# live status and the restart command instead of going terse and exiting.
# ─────────────────────────────────────────────────────────────────────────────
probe_tcp() { timeout 2 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null; }

print_quick_status() {
  local n_oc=0 n_mcp=0 n_br=0 pid cmd win="not reachable"
  for pid in $(ls -1 /proc 2>/dev/null | grep -E '^[0-9]+$'); do
    (( pid == SELF_PID || pid == SELF_PPID )) && continue
    cmd=$({ tr '\0' ' ' < "/proc/$pid/cmdline" || true; } 2>/dev/null)
    [[ $cmd == *"opencode serve"* ]] && n_oc=$((n_oc+1))
    [[ $cmd == *"workflowy-mcp"* && $cmd != *"opencode serve"* ]] && n_mcp=$((n_mcp+1))
    [[ $cmd == *"workflowy-glimpse-broker"* ]] && n_br=$((n_br+1))
  done
  if [[ -n $WIN_HOST ]] && probe_tcp "$WIN_HOST" "$BROKER_PORT"; then
    win="REACHABLE at ${WIN_HOST}:${BROKER_PORT}"
  fi
  say ""
  say "  ── live status (nothing needed clearing) ──"
  say "  opencode serve        : $n_oc running"
  say "  workflowy-mcp matches : $n_mcp running"
  say "  broker, WSL side      : $n_br process(es)"
  say "  broker, Windows side  : $win"
  if (( n_oc == 0 )); then
    say "  ${c_yel}note: no OpenCode server is running -- the restart command below starts one.${c_off}"
  fi
}

print_restart_hint() {
  say ""
  say "  ── RESTART OpenCode ────────────────────────────────────────────"
  say "  HUMAN at a PowerShell prompt (PREFERRED -- you see the health check live):"
  say '  ```'
  say "  wsl bash -lc \"bash $RESTART_SCRIPT\""
  say '  ```'
  say "    Takes ~40s (launch + health-check loop) then returns. The server is"
  say "    nohup'd INSIDE the script, so it survives closing that window."
  say "    🔴 NEVER pipe this (… | tail): the backgrounded child holds the pipe"
  say "       open and the call hangs long after the restart already succeeded."
  say ""
  say "  UNATTENDED / agent form (detached). The trailing 'sleep 45' is REQUIRED:"
  say '  ```'
  say "  wsl bash -lc \"setsid bash $RESTART_SCRIPT > /tmp/restart_oc.log 2>&1 < /dev/null & sleep 45\""
  say '  ```'
  say "    Without the sleep, wsl.exe returns at once and the detached child may"
  say "    never execute. Observed 2026-09-14: a '&'-only invocation from PowerShell"
  say "    left a 0-byte log, never synced AGENTS.md, and started no server."
  say "    To stop it later, kill by PID. NEVER pkill -f 'opencode serve', and"
  say "    NEVER verify with a bare 'grep 4096' -- ss prints 4096 in its BACKLOG"
  say "    column for every listener, so that grep matches even with no server up"
  say "    (this exact false positive was shipped once already). Always grep ':4096'."
  say '      wsl bash -lc "ss -tlnp | grep '"'"':4096'"'"'"     # find the PID'
  say '      wsl bash -lc "kill <PID>"'
  say "    Then re-attach your own TUI:  opencode attach http://127.0.0.1:4096"
  say "    Verify it came up (allow ~20s for lazy bootstrap; output went to the log):"
  say '      wsl bash -lc "ss -tln | grep '"'"':4096'"'"'; tail -20 /tmp/restart_oc.log"'
  say "    If that shows nothing, the detached launch did not survive. Run it in the"
  say "    FOREGROUND instead and watch the health check (takes up to ~40s):"
  say '      wsl bash -lc "bash '"$RESTART_SCRIPT"'"'
}

# ─────────────────────────────────────────────────────────────────────────────
# DRY-RUN HARD GUARD — must run BEFORE anything that can stop or kill a process.
# Without this, `--dry-run --kill-mcp` (or --stop-opencode) would take the
# production OpenCode server down while claiming to be a read-only preview.
# Phase 2 already lists every live PID with its command line, so a dry run still
# shows exactly what a real run would stop.
# ─────────────────────────────────────────────────────────────────────────────
if (( DRY_RUN )); then
  if (( STOP_OPENCODE || KILL_MCP || KILL_WINDOWS_BROKER )); then
    warn "--dry-run: IGNORING --stop-opencode / --kill-mcp / --kill-windows-broker."
    warn "           Nothing will be stopped or killed. See PHASE 2 for what a real run would stop."
  fi
  STOP_OPENCODE=0
  KILL_MCP=0
  KILL_WINDOWS_BROKER=0
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 0 — environment sanity
# ─────────────────────────────────────────────────────────────────────────────
head_ "PHASE 0 — environment"
if grep -qiE 'microsoft|wsl' /proc/version 2>/dev/null; then
  say "  WSL detected: $(uname -r)"
else
  warn "This does not look like WSL (/proc/version has no microsoft|WSL marker)."
  warn "Continuing, but the Windows-side broker probe will be meaningless."
fi
say "  uv cache root : $CACHE_ROOT"
if [[ ! -d $CACHE_ROOT ]]; then
  warn "cache root does not exist -- nothing to do."
  print_quick_status
  print_restart_hint
  exit 0
fi
say "  Windows host  : ${WIN_HOST:-<unknown>}   broker port: $BROKER_PORT"
say "  dry-run=$DRY_RUN  stop-opencode=$STOP_OPENCODE  kill-mcp=$KILL_MCP  kill-windows-broker=$KILL_WINDOWS_BROKER"

# ─────────────────────────────────────────────────────────────────────────────
# Discovery helpers
# ─────────────────────────────────────────────────────────────────────────────
# A candidate archive is one that contains the workflowy package OR either
# launcher. Checking the launchers too is what catches MALFORMED archives
# (launcher present, package gone) -- the same state a partial delete leaves.
archive_kind() {
  local d="$1" p
  for p in "$d"/lib/python*/site-packages/workflowy_mcp; do
    [[ -d $p ]] && { echo "healthy/package-present"; return 0; }
  done
  for p in "$d"/lib/python*/site-packages/workflowy_nexus_mcp_tools-*.dist-info; do
    [[ -d $p ]] && { echo "healthy/dist-info-only"; return 0; }
  done
  [[ -e $d/bin/workflowy-mcp ]]           && { echo "MALFORMED/launcher-only"; return 0; }
  [[ -e $d/bin/workflowy-glimpse-broker ]] && { echo "MALFORMED/broker-launcher-only"; return 0; }
  echo ""; return 1
}

# Installed commit, if uv recorded it (direct_url.json from a VCS install).
archive_commit() {
  local d="$1" f c
  for f in "$d"/lib/python*/site-packages/workflowy_nexus_mcp_tools-*.dist-info/direct_url.json; do
    [[ -f $f ]] || continue
    c=$(sed -n 's/.*"commit_id"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$f" | head -1)
    [[ -n $c ]] && { echo "${c:0:7}"; return 0; }
  done
  echo "?"
}

git_checkout_is_ours() {
  local hashdir="$1" sub pj
  for sub in "$hashdir"/*/; do
    [[ -d $sub ]] || continue
    pj="$sub/pyproject.toml"
    [[ -f $pj ]] || continue
    if grep -qE "name[[:space:]]*=[[:space:]]*[\"']${PYPROJECT_NAME}[\"']" "$pj"; then
      return 0
    fi
  done
  return 1
}

# ─────────────────────────────────────────────────────────────────────────────
# Phase 1 — DISCOVERY (before any mutation)
# ─────────────────────────────────────────────────────────────────────────────
head_ "PHASE 1 — discovery"

ARCHIVE_CANDIDATES=()
if [[ -d $ARCHIVE_ROOT ]]; then
  for d in "$ARCHIVE_ROOT"/*/; do
    [[ -d $d ]] || continue
    d="${d%/}"
    [[ $(basename "$d") == "$QUARANTINE_PREFIX"* ]] && continue
    kind=$(archive_kind "$d") || continue
    [[ -n $kind ]] && ARCHIVE_CANDIDATES+=("$d")
  done
fi
say "  archive-v0 candidates: ${#ARCHIVE_CANDIDATES[@]}"
for d in "${ARCHIVE_CANDIDATES[@]:-}"; do
  [[ -n $d ]] || continue
  say "    ${c_yel}$(basename "$d")${c_off}  [$(archive_kind "$d")]  commit $(archive_commit "$d")  mtime $(stat -c %y "$d" 2>/dev/null | cut -d. -f1)"
done

# environments-v2: symlinked tool environments pointing into archive-v0.
ENV_LINKS=()
ENV_DANGLING=()
if [[ -d $ENV_ROOT ]]; then
  while IFS= read -r link; do
    [[ -L $link ]] || continue
    target=$(readlink -f "$link" 2>/dev/null)
    if [[ -z $target || ! -e $target ]]; then
      # Dangling. Claim it ONLY if its target string names one of OUR archives --
      # an unrelated package's broken link is not ours to remove. (This mirrors
      # the .ps1 rule; the two scripts must not disagree on reach.)
      raw=$(readlink "$link" 2>/dev/null | tr 'A-Z' 'a-z')
      for d in "${ARCHIVE_CANDIDATES[@]:-}"; do
        [[ -n $d ]] || continue
        leaf=$(basename "$d" | tr 'A-Z' 'a-z')
        case "$raw" in *"$leaf"*) ENV_DANGLING+=("$link"); break ;; esac
      done
    else
      for d in "${ARCHIVE_CANDIDATES[@]:-}"; do
        [[ -n $d ]] || continue
        if [[ $target == "$d" || $target == "$d"/* ]]; then ENV_LINKS+=("$link"); break; fi
      done
    fi
  done < <(find "$ENV_ROOT" -mindepth 1 -maxdepth 2 -type l 2>/dev/null)
fi
say "  environments-v2 links into candidates: ${#ENV_LINKS[@]}   dangling links: ${#ENV_DANGLING[@]}"
for l in "${ENV_LINKS[@]:-}" "${ENV_DANGLING[@]:-}"; do [[ -n $l ]] && say "    ${c_dim}$l -> $(readlink "$l" 2>/dev/null)${c_off}"; done

GIT_CANDIDATES=()
if (( ! KEEP_GIT_CHECKOUTS )) && [[ -d $GIT_CHECKOUTS_ROOT ]]; then
  for h in "$GIT_CHECKOUTS_ROOT"/*/; do
    [[ -d $h ]] || continue
    h="${h%/}"
    [[ $(basename "$h") == "$QUARANTINE_PREFIX"* ]] && continue
    git_checkout_is_ours "$h" && GIT_CANDIDATES+=("$h")
  done
fi
say "  git-v0 checkout candidates: ${#GIT_CANDIDATES[@]}"
for h in "${GIT_CANDIDATES[@]:-}"; do
  [[ -n $h ]] || continue
  say "    ${c_yel}$(basename "$h")${c_off}  commits: $(ls -1 "$h" 2>/dev/null | tr '\n' ' ')"
done

TOTAL=$(( ${#ARCHIVE_CANDIDATES[@]} + ${#ENV_LINKS[@]} + ${#ENV_DANGLING[@]} + ${#GIT_CANDIDATES[@]} ))
if (( TOTAL == 0 )); then
  warn "no workflowy-nexus-mcp-tools cache entries found -- the cache is already clean."
  warn "Nothing to clear. Since the usual reason to be here is activating a fresh"
  warn "install, the live status and the restart command follow anyway."
  print_quick_status
  print_restart_hint
  exit 0
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 2 — process inventory
# ─────────────────────────────────────────────────────────────────────────────
# Enumerate /proc directly. NEVER use pkill -f here: the documented landmine is
# a shell killing itself because its own command line contains the pattern.
PROC_PIDS=()
while IFS= read -r p; do PROC_PIDS+=("$p"); done < <(ls -1 /proc 2>/dev/null | grep -E '^[0-9]+$')

# The { ...; } 2>/dev/null wrapper matters: a PID can vanish between listing and
# reading, and a failed input redirect is reported by the SHELL, not by tr -- so a
# trailing 2>/dev/null on tr alone does not suppress it.
proc_cmd() { { tr '\0' ' ' < "/proc/$1/cmdline" || true; } 2>/dev/null | sed 's/ *$//'; }
proc_exe() { { readlink -f "/proc/$1/exe" || true; } 2>/dev/null; }
proc_meta(){ awk '{print $4}' "/proc/$1/stat" 2>/dev/null; }   # ppid
proc_etime(){ ps -o etime= -p "$1" 2>/dev/null | tr -d ' '; }

OC_PIDS=(); MCP_PIDS=(); BROKER_PIDS=(); UVX_PIDS=(); USER_PIDS=()
for pid in "${PROC_PIDS[@]}"; do
  (( pid == SELF_PID || pid == SELF_PPID )) && continue
  cmd=$(proc_cmd "$pid"); exe=$(proc_exe "$pid")
  hay="$cmd"$'\n'"$exe"
  # exact-path users of a candidate archive (this is what the .ps1 matches on)
  for d in "${ARCHIVE_CANDIDATES[@]:-}"; do
    [[ -n $d ]] || continue
    if [[ $hay == *"$d"* ]]; then USER_PIDS+=("$pid"); break; fi
  done
  [[ $cmd == *"opencode serve"* ]]                  && OC_PIDS+=("$pid")
  [[ $cmd == *"workflowy-mcp"* && $cmd != *"opencode serve"* ]] && MCP_PIDS+=("$pid")
  [[ $cmd == *"workflowy-glimpse-broker"* ]]        && BROKER_PIDS+=("$pid")
  [[ $cmd == *"uvx"* && $cmd == *"workflowy-nexus-mcp-tools"* ]] && UVX_PIDS+=("$pid")
done

head_ "PHASE 2 — live processes (WSL side)"
report_pids() { local label="$1"; shift; local arr=() x
  for x in "$@"; do [[ -n $x ]] && arr+=("$x"); done
  if (( ${#arr[@]} == 0 )); then say "  ${c_grn}none${c_off}  $label"; return; fi
  say "  ${c_yel}${#arr[@]} found${c_off}  $label"
  local pid
  for pid in "${arr[@]}"; do
    say "      pid $pid  ppid $(proc_meta "$pid")  up $(proc_etime "$pid")"
    say "        ${c_dim}$(proc_cmd "$pid" | cut -c1-160)${c_off}"
  done
}
report_pids "opencode serve"        "${OC_PIDS[@]:-}"
report_pids "workflowy-mcp"         "${MCP_PIDS[@]:-}"
report_pids "uvx (workflowy git)"   "${UVX_PIDS[@]:-}"
report_pids "glimpse broker (WSL)"  "${BROKER_PIDS[@]:-}"
report_pids "exact-path cache users" "${USER_PIDS[@]:-}"

# Snapshot the BEFORE counts here, while the arrays are still pure Phase-2 results.
# (Phase 3 can append a placeholder to BROKER_PIDS, which would skew the count.)
PRE_OC=${#OC_PIDS[@]}
PRE_MCP=${#MCP_PIDS[@]}
PRE_UVX=${#UVX_PIDS[@]}
PRE_BROKER=${#BROKER_PIDS[@]}

# ─────────────────────────────────────────────────────────────────────────────
# Phase 3 — broker reachability (WSL-side AND Windows-side)
# ─────────────────────────────────────────────────────────────────────────────
head_ "PHASE 3 — broker"

if (( ${#BROKER_PIDS[@]} > 0 )); then
  bad "  A WSL-side broker is RUNNING. It executes from this cache -- it MUST be stopped."
  say "    --kill-mcp will stop it (and with it every client's tab connections,"
  say "    including the Windows side, until an MCP server respawns it)."
elif ss -tln 2>/dev/null | grep -q ":${BROKER_PORT}\b"; then
  bad "  Something is listening on :$BROKER_PORT inside WSL (broker-shaped). Treat as live."
  BROKER_PIDS+=(unknown)
else
  good "  no WSL-side broker process or listener on :$BROKER_PORT"
fi

if [[ -n $WIN_HOST ]] && probe_tcp "$WIN_HOST" "$BROKER_PORT"; then
  say "  ${c_yel}Windows-side broker IS REACHABLE at ${WIN_HOST}:${BROKER_PORT}${c_off}"
  say "    This is EXPECTED and is NOT a blocker: that broker runs from the"
  say "    WINDOWS uv cache, which this script does not touch. WSL cannot see or"
  say "    kill a Windows process; close its PowerShell window yourself, or use"
  say "    --kill-windows-broker (opt-in, drops every tab connection)."
  WIN_BROKER_UP=1
else
  say "  ${c_grn}no broker reachable at ${WIN_HOST:-?}:${BROKER_PORT}${c_off} (Windows side appears down)"
  WIN_BROKER_UP=0
fi

if (( KILL_WINDOWS_BROKER && WIN_BROKER_UP )); then
  if command -v powershell.exe >/dev/null 2>&1; then
    warn "--kill-windows-broker: asking Windows to stop workflowy-glimpse-broker..."
    powershell.exe -NoProfile -NonInteractive -Command \
      "Get-CimInstance Win32_Process | Where-Object { \$_.Name -like 'workflowy-glimpse-broker*' } | ForEach-Object { Write-Output ('killing ' + \$_.ProcessId); Stop-Process -Id \$_.ProcessId -Force }" \
      2>&1 | sed 's/^/      /'
  else
    warn "WSL interop unavailable (no powershell.exe on PATH) -- cannot stop the Windows broker."
  fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 4 — optional shutdowns (explicit, PID-based, verified)
# ─────────────────────────────────────────────────────────────────────────────
kill_pids() { local label="$1"; shift; local pid
  for pid in "$@"; do
    [[ $pid =~ ^[0-9]+$ ]] || continue
    say "    SIGTERM $pid ($label)"; kill -TERM "$pid" 2>/dev/null
  done
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    local alive=0
    for pid in "$@"; do [[ $pid =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null && alive=1; done
    (( alive )) || return 0
    sleep 1
  done
  for pid in "$@"; do
    [[ $pid =~ ^[0-9]+$ ]] || continue
    if kill -0 "$pid" 2>/dev/null; then say "    SIGKILL $pid ($label)"; kill -KILL "$pid" 2>/dev/null; fi
  done
  sleep 1
}

if (( STOP_OPENCODE )); then
  head_ "PHASE 4 — stopping OpenCode (requested)"
  if (( ${#OC_PIDS[@]} > 0 )); then
    say "  NOTE: 'opencode attach' TUI clients will drop. Re-attach after restart."
    kill_pids "opencode serve" "${OC_PIDS[@]}"
  else
    say "  no 'opencode serve' process found"
  fi
fi

# Re-scan ONLY when we actually attempted a shutdown. Otherwise the live MCP
# server is simply OpenCode's normal child, not a "leftover", and calling it one
# is misleading.
#
# Why this check exists at all: the MCP server is a GRANDCHILD
# (opencode serve -> uv tool uvx -> python workflowy-mcp). A graceful OpenCode
# shutdown normally reaps it; a SIGKILL or a crash ORPHANS it and it SURVIVES
# (the known zombie-MCP class). So never assume -- verify.
if (( STOP_OPENCODE || KILL_MCP )); then
  MCP_LEFT=(); UVX_LEFT=(); BROKER_LEFT=()
  for pid in $(ls -1 /proc 2>/dev/null | grep -E '^[0-9]+$'); do
    (( pid == SELF_PID || pid == SELF_PPID )) && continue
    cmd=$(proc_cmd "$pid")
    [[ $cmd == *"workflowy-mcp"* ]] && MCP_LEFT+=("$pid")
    [[ $cmd == *"uvx"* && $cmd == *"workflowy-nexus-mcp-tools"* ]] && UVX_LEFT+=("$pid")
    [[ $cmd == *"workflowy-glimpse-broker"* ]] && BROKER_LEFT+=("$pid")
  done

  # A broker may not carry its name in cmdline (e.g. launched via python -m), so
  # also claim whatever PID owns the listening socket on the broker port.
  while IFS= read -r p; do
    [[ $p =~ ^[0-9]+$ ]] || continue
    case " ${BROKER_LEFT[*]:-} " in *" $p "*) ;; *) BROKER_LEFT+=("$p") ;; esac
  done < <(ss -tlnp 2>/dev/null | grep ":${BROKER_PORT}\b" | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u)

  if (( ${#MCP_LEFT[@]} || ${#UVX_LEFT[@]} || ${#BROKER_LEFT[@]} )); then
    head_ "PHASE 4b — post-shutdown survivor check (zombies + broker)"
    report_pids "workflowy-mcp still alive"   "${MCP_LEFT[@]}"
    report_pids "uvx wrapper still alive"     "${UVX_LEFT[@]}"
    report_pids "WSL-side broker still alive" "${BROKER_LEFT[@]}"
    if (( KILL_MCP )); then
      if (( ${#BROKER_LEFT[@]} )); then
        warn "--kill-mcp: stopping the WSL-side broker. This is the SHARED hub --"
        warn "  the Windows MCP and every Chrome tab lose it until an MCP server"
        warn "  respawns it. After a cache clear that respawn runs the NEW code."
      fi
      warn "--kill-mcp: stopping survivors by PID"
      kill_pids "workflowy-mcp"      "${MCP_LEFT[@]:-}"
      kill_pids "uvx wrapper"        "${UVX_LEFT[@]:-}"
      kill_pids "glimpse broker"     "${BROKER_LEFT[@]:-}"
    else
      bad "Survivors of the shutdown. Re-run with --kill-mcp (or stop them yourself)."
    fi
  else
    good "  shutdown reaped everything; no zombie MCP server and no WSL-side broker."
  fi
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 5 — FAIL-CLOSED preflight
# ─────────────────────────────────────────────────────────────────────────────
head_ "PHASE 5 — fail-closed preflight"
BLOCKERS=()
for pid in $(ls -1 /proc 2>/dev/null | grep -E '^[0-9]+$'); do
  (( pid == SELF_PID || pid == SELF_PPID )) && continue
  hay="$(proc_cmd "$pid")"$'\n'"$(proc_exe "$pid")"
  for d in "${ARCHIVE_CANDIDATES[@]:-}"; do
    [[ -n $d ]] || continue
    if [[ $hay == *"$d"* ]]; then BLOCKERS+=("$pid"); break; fi
  done
done
if (( ${#BLOCKERS[@]} > 0 )); then
  if (( DRY_RUN )); then
    warn "DRY RUN: ${#BLOCKERS[@]} process(es) would block a real run. Nothing was touched."
    for pid in "${BLOCKERS[@]}"; do
      say "    pid $pid  ppid $(proc_meta "$pid")  up $(proc_etime "$pid")"
      say "      ${c_dim}$(proc_cmd "$pid" | cut -c1-180)${c_off}"
    done
    say ""
    say "  Would remove: ${#ARCHIVE_CANDIDATES[@]} archive(s), ${#ENV_LINKS[@]} env link(s), ${#ENV_DANGLING[@]} dangling, ${#GIT_CANDIDATES[@]} git checkout(s)."
    say "  A real run needs those stopped first: --stop-opencode --kill-mcp"
    exit 0
  fi
  bad "REFUSING TO CLEAR: ${#BLOCKERS[@]} process(es) are still using a candidate cache entry."
  bad "No cache entry was touched. On Linux a live archive deletes SILENTLY and"
  bad "corrupts the running process, so this gate is the only protection there is."
  for pid in "${BLOCKERS[@]}"; do
    say "    pid $pid  ppid $(proc_meta "$pid")  up $(proc_etime "$pid")"
    say "      ${c_dim}$(proc_cmd "$pid" | cut -c1-180)${c_off}"
  done
  say ""
  say "  Stop them and re-run. Likely a detached CARTO worker or a zombie MCP server."
  exit 3
fi
good "  no process is using any candidate cache entry."

if (( DRY_RUN )); then
  head_ "DRY RUN — nothing was modified"
  say "  Would remove: ${#ARCHIVE_CANDIDATES[@]} archive(s), ${#ENV_LINKS[@]} env link(s), ${#ENV_DANGLING[@]} dangling link(s), ${#GIT_CANDIDATES[@]} git checkout(s)."
  exit 0
fi

if (( ! ASSUME_YES )); then
  printf '\nAbout to clear %s archive(s), %s env link(s), %s dangling, %s git checkout(s). Proceed? [y/N] ' \
    "${#ARCHIVE_CANDIDATES[@]}" "${#ENV_LINKS[@]}" "${#ENV_DANGLING[@]}" "${#GIT_CANDIDATES[@]}"
  read -r ans
  [[ $ans == [yY]* ]] || { warn "aborted by user; nothing touched."; exit 0; }
fi

# ─────────────────────────────────────────────────────────────────────────────
# Phase 6 — quarantine (atomic rename) then delete
# ─────────────────────────────────────────────────────────────────────────────
head_ "PHASE 6 — clear"
A_DEL=0; A_QUAR=0; A_FAIL=0; E_DEL=0; G_DEL=0; G_QUAR=0; G_FAIL=0

quarantine_and_delete() {  # $1=path  -> 0 deleted, 1 quarantined, 2 rename failed
  local path="$1" parent leaf qname qpath
  parent=$(dirname "$path"); leaf=$(basename "$path")
  qname="${QUARANTINE_PREFIX}${leaf}-$(date +%s)-$$-$RANDOM"
  qpath="$parent/$qname"
  if ! mv -- "$path" "$qpath" 2>/dev/null; then
    say "    ${c_red}RENAME FAILED${c_off} -- original cache key untouched: $path"
    return 2
  fi
  if rm -rf -- "$qpath" 2>/dev/null; then
    return 0
  else
    say "    ${c_yel}QUARANTINED, could not fully delete:${c_off} $qpath"
    say "      uv cannot reuse the original key; remove this quarantine later."
    return 1
  fi
}

for l in "${ENV_LINKS[@]:-}" "${ENV_DANGLING[@]:-}"; do
  [[ -n $l ]] || continue
  if rm -f -- "$l" 2>/dev/null; then E_DEL=$((E_DEL+1)); say "  removed env link $(basename "$(dirname "$l")")/$(basename "$l")"; fi
done

for d in "${ARCHIVE_CANDIDATES[@]:-}"; do
  [[ -n $d ]] || continue
  say "  archive $(basename "$d")  [$(archive_kind "$d")] commit $(archive_commit "$d")"
  quarantine_and_delete "$d"
  case $? in 0) A_DEL=$((A_DEL+1));; 1) A_QUAR=$((A_QUAR+1));; 2) A_FAIL=$((A_FAIL+1));; esac
done

for h in "${GIT_CANDIDATES[@]:-}"; do
  [[ -n $h ]] || continue
  say "  git checkout $(basename "$h")"
  quarantine_and_delete "$h"
  case $? in 0) G_DEL=$((G_DEL+1));; 1) G_QUAR=$((G_QUAR+1));; 2) G_FAIL=$((G_FAIL+1));; esac
done

# ─────────────────────────────────────────────────────────────────────────────
# Phase 7 — verify + report
# ─────────────────────────────────────────────────────────────────────────────
head_ "PHASE 7 — verify"
LEFT=0
if [[ -d $ARCHIVE_ROOT ]]; then
  for d in "$ARCHIVE_ROOT"/*/; do
    [[ -d $d ]] || continue; d="${d%/}"
    [[ $(basename "$d") == "$QUARANTINE_PREFIX"* ]] && continue
    archive_kind "$d" >/dev/null 2>&1 && { LEFT=$((LEFT+1)); bad "  STILL PRESENT: $d"; }
  done
fi
(( LEFT == 0 )) && good "  re-scan clean: no workflowy archive entries remain."

# Re-scan processes and re-probe the broker so the summary reports what ACTUALLY
# happened, not what we intended. "Assume the kill worked" is how a zombie MCP
# server survives to respawn a stale broker.
POST_OC=0; POST_MCP=0; POST_UVX=0; POST_BROKER=0
for pid in $(ls -1 /proc 2>/dev/null | grep -E '^[0-9]+$'); do
  (( pid == SELF_PID || pid == SELF_PPID )) && continue
  cmd=$(proc_cmd "$pid")
  [[ $cmd == *"opencode serve"* ]] && POST_OC=$((POST_OC+1))
  [[ $cmd == *"workflowy-mcp"* && $cmd != *"opencode serve"* ]] && POST_MCP=$((POST_MCP+1))
  [[ $cmd == *"uvx"* && $cmd == *"workflowy-nexus-mcp-tools"* ]] && POST_UVX=$((POST_UVX+1))
  [[ $cmd == *"workflowy-glimpse-broker"* ]] && POST_BROKER=$((POST_BROKER+1))
done
POST_LISTEN=0; ss -tln 2>/dev/null | grep -q ":${BROKER_PORT}\b" && POST_LISTEN=1
POST_WIN=0; [[ -n $WIN_HOST ]] && probe_tcp "$WIN_HOST" "$BROKER_PORT" && POST_WIN=1

was_win="not reachable"; (( WIN_BROKER_UP )) && was_win="REACHABLE at ${WIN_HOST}:${BROKER_PORT}"
now_win="not reachable"; (( POST_WIN ))     && now_win="REACHABLE at ${WIN_HOST}:${BROKER_PORT}"
listen_now="no";         (( POST_LISTEN ))  && listen_now="YES"

head_ "SUMMARY"
say "  archives deleted / quarantined / rename-failed : $A_DEL / $A_QUAR / $A_FAIL"
say "  environments-v2 links removed                  : $E_DEL"
say "  git checkouts deleted / quarantined / failed   : $G_DEL / $G_QUAR / $G_FAIL"
say "  cache root size now                            : $(du -sh "$CACHE_ROOT" 2>/dev/null | cut -f1)"
say ""
say "  ── processes & broker, before → after (verified, not assumed) ──"
say "  opencode serve         : $PRE_OC → $POST_OC"
say "  workflowy-mcp matches  : $PRE_MCP → $POST_MCP   (uvx wrappers among them: $PRE_UVX → $POST_UVX)"
if (( PRE_MCP + PRE_UVX > 0 && POST_MCP + POST_UVX == 0 )); then
  good "                           all WSL-side MCP processes stopped — verified gone."
elif (( PRE_MCP + PRE_UVX > 0 )); then
  bad  "                           ⚠ SURVIVORS: MCP processes are still alive."
else
  say "                           (none were running)"
fi
say "  broker, WSL side       : $PRE_BROKER → $POST_BROKER process(es); listener on :$BROKER_PORT now $listen_now"
if (( PRE_BROKER > 0 && POST_BROKER == 0 && ! POST_LISTEN )); then
  good "                           WSL-side broker stopped — verified gone."
elif (( PRE_BROKER > 0 )); then
  bad  "                           ⚠ a WSL-side broker is STILL alive."
else
  say "                           (no WSL-side broker was running)"
fi
say "  broker, Windows side   : was $was_win → now $now_win"
if (( POST_WIN && ! KILL_WINDOWS_BROKER )); then
  say "                           untouched BY DESIGN — it runs from the WINDOWS uv cache,"
  say "                           which this script never modifies. Close its PowerShell"
  say "                           window yourself, or re-run with --kill-windows-broker."
elif (( POST_WIN && KILL_WINDOWS_BROKER )); then
  bad "                           ⚠ still reachable after --kill-windows-broker."
else
  say "                           (no Windows-side broker reachable)"
fi

print_restart_hint
say ""
if (( A_FAIL + A_QUAR + G_FAIL + G_QUAR > 0 )); then
  warn "Some entries are quarantined but not gone. uv still cannot reuse them."
  exit 4
fi
good "Cache keys cleared safely. The next uvx invocation will re-fetch and rebuild."
say  "  Confirm the commit moved afterwards: direct_url.json in the new archive-v0 entry."
exit 0
