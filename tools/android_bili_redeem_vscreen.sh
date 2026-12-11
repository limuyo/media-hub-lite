#!/usr/bin/env bash
set -euo pipefail

# Lightweight, zero-risk companion script for official Bilibili App scheduled taps
# via Agent-VScreen (`vscreen`) or Android `input` on a background virtual display.

TARGET_TIME="${TARGET_TIME:-12:00:00.050}"
TAP_X="${TAP_X:-540}"
TAP_Y="${TAP_Y:-1820}"
TAPS="${TAPS:-2}"
INTERVAL_MS="${INTERVAL_MS:-120}"
DISPLAY_ID="${DISPLAY_ID:-}"
VSCREEN_BIN="${VSCREEN_BIN:-vscreen}"
DRY_RUN="${DRY_RUN:-0}"

usage() {
  cat <<'EOF'
Usage: android_bili_redeem_vscreen.sh [OPTIONS]

Schedule 1-2 bounded taps on the official Bilibili App via Agent-VScreen
(`vscreen`) or Android `input` without disturbing your main screen.

Options:
  --target-time <HH:MM:SS[.mmm]|now>  Target local time (default: 12:00:00.050)
  --tap-x <int>                       Confirm/redeem button X coord (default: 540)
  --tap-y <int>                       Confirm/redeem button Y coord (default: 1820)
  --taps <1..5>                       Number of bounded taps (default: 2)
  --interval-ms <int>                 Interval between taps in ms (default: 120)
  --display-id <id>                   Optional virtual display ID
  --vscreen-bin <path>                vscreen binary name/path (default: vscreen)
  --dry-run                           Print computed wait and command without tapping
  -h, --help                          Show this help message

Environment variables:
  TARGET_TIME, TAP_X, TAP_Y, TAPS, INTERVAL_MS, DISPLAY_ID, VSCREEN_BIN, DRY_RUN
EOF
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

is_uint() {
  [[ "$1" =~ ^[0-9]+$ ]]
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target-time)
      [[ $# -ge 2 ]] || die "--target-time requires a value"
      TARGET_TIME="$2"
      shift 2
      ;;
    --tap-x)
      [[ $# -ge 2 ]] || die "--tap-x requires a value"
      TAP_X="$2"
      shift 2
      ;;
    --tap-y)
      [[ $# -ge 2 ]] || die "--tap-y requires a value"
      TAP_Y="$2"
      shift 2
      ;;
    --taps)
      [[ $# -ge 2 ]] || die "--taps requires a value"
      TAPS="$2"
      shift 2
      ;;
    --interval-ms)
      [[ $# -ge 2 ]] || die "--interval-ms requires a value"
      INTERVAL_MS="$2"
      shift 2
      ;;
    --display-id)
      [[ $# -ge 2 ]] || die "--display-id requires a value"
      DISPLAY_ID="$2"
      shift 2
      ;;
    --vscreen-bin)
      [[ $# -ge 2 ]] || die "--vscreen-bin requires a value"
      VSCREEN_BIN="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1 (use --help for usage)"
      ;;
  esac
done

is_uint "$TAP_X" || die "--tap-x must be a non-negative integer"
is_uint "$TAP_Y" || die "--tap-y must be a non-negative integer"
is_uint "$TAPS" || die "--taps must be an integer"
(( TAPS >= 1 && TAPS <= 5 )) || die "--taps must be between 1 and 5"
is_uint "$INTERVAL_MS" || die "--interval-ms must be a non-negative integer"
if [[ -n "$DISPLAY_ID" ]]; then
  is_uint "$DISPLAY_ID" || die "--display-id must be a non-negative integer"
fi

now_epoch_ms() {
  local raw
  raw="$(date +%s%3N 2>/dev/null || true)"
  if [[ "$raw" =~ ^[0-9]{13,}$ ]]; then
    printf '%s\n' "$raw"
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import time; print(int(time.time() * 1000))'
    return 0
  fi
  printf '%s000\n' "$(date +%s)"
}

compute_target_epoch_ms() {
  local spec="$1"
  local now_ms="$2"

  if [[ "$spec" == "now" ]]; then
    printf '%s\n' "$now_ms"
    return 0
  fi

  if [[ ! "$spec" =~ ^([0-1][0-9]|2[0-3]):([0-5][0-9]):([0-5][0-9])(\.([0-9]{1,3}))?$ ]]; then
    die "Invalid --target-time '$spec' (expected HH:MM:SS[.mmm] or now)"
  fi

  local hh="${BASH_REMATCH[1]}"
  local mm="${BASH_REMATCH[2]}"
  local ss="${BASH_REMATCH[3]}"
  local frac="${BASH_REMATCH[5]:-0}"
  while [[ ${#frac} -lt 3 ]]; do
    frac="${frac}0"
  done
  local frac_num=$((10#$frac))

  local base_sec=""
  local today
  today="$(date +%Y-%m-%d)"
  base_sec="$(date -d "${today} ${hh}:${mm}:${ss}" +%s 2>/dev/null || true)"

  if [[ ! "$base_sec" =~ ^[0-9]+$ ]]; then
    if command -v python3 >/dev/null 2>&1; then
      base_sec="$(python3 -c "import datetime, time; t=datetime.datetime.now().replace(hour=int('${hh}'), minute=int('${mm}'), second=int('${ss}'), microsecond=0); print(int(time.mktime(t.timetuple())))")"
    else
      die "Cannot parse target time with system date and python3 is unavailable"
    fi
  fi

  local target_ms=$(( base_sec * 1000 + frac_num ))
  if (( target_ms <= now_ms )); then
    target_ms=$(( target_ms + 86400000 ))
  fi
  printf '%s\n' "$target_ms"
}

sleep_ms() {
  local ms="$1"
  (( ms <= 0 )) && return 0
  local sec_part=$(( ms / 1000 ))
  local rem_ms=$(( ms % 1000 ))
  local frac
  printf -v frac '%d.%03d' "$sec_part" "$rem_ms"
  if sleep "$frac" 2>/dev/null; then
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c "import time; time.sleep(${ms} / 1000.0)"
    return 0
  fi
  (( sec_part > 0 )) && sleep "$sec_part"
}

resolve_tap_cmd() {
  TAP_CMD=()
  TAP_BACKEND=""
  if [[ -n "$VSCREEN_BIN" ]] && command -v "$VSCREEN_BIN" >/dev/null 2>&1; then
    TAP_BACKEND="vscreen"
    TAP_CMD=("$VSCREEN_BIN" tap)
    if [[ -n "$DISPLAY_ID" ]]; then
      TAP_CMD+=(--display-id "$DISPLAY_ID")
    fi
    TAP_CMD+=("$TAP_X" "$TAP_Y")
  elif command -v input >/dev/null 2>&1; then
    TAP_BACKEND="input"
    if [[ -n "$DISPLAY_ID" ]]; then
      TAP_CMD=(input -d "$DISPLAY_ID" tap "$TAP_X" "$TAP_Y")
    else
      TAP_CMD=(input tap "$TAP_X" "$TAP_Y")
    fi
  elif [[ "$DRY_RUN" -eq 1 ]]; then
    if [[ -n "$VSCREEN_BIN" ]]; then
      TAP_BACKEND="vscreen (dry-run preview; binary not in PATH)"
      TAP_CMD=("$VSCREEN_BIN" tap)
      if [[ -n "$DISPLAY_ID" ]]; then
        TAP_CMD+=(--display-id "$DISPLAY_ID")
      fi
      TAP_CMD+=("$TAP_X" "$TAP_Y")
    else
      TAP_BACKEND="input (dry-run preview; binary not in PATH)"
      if [[ -n "$DISPLAY_ID" ]]; then
        TAP_CMD=(input -d "$DISPLAY_ID" tap "$TAP_X" "$TAP_Y")
      else
        TAP_CMD=(input tap "$TAP_X" "$TAP_Y")
      fi
    fi
  else
    die "Neither '${VSCREEN_BIN}' nor Android 'input' command was found in PATH"
  fi
}

NOW_MS="$(now_epoch_ms)"
TARGET_MS="$(compute_target_epoch_ms "$TARGET_TIME" "$NOW_MS")"
WAIT_MS=$(( TARGET_MS - NOW_MS ))
(( WAIT_MS < 0 )) && WAIT_MS=0

resolve_tap_cmd

printf '=== Bilibili Official App Virtual-Screen Tap Helper ===\n'
printf 'Pre-flight checklist:\n'
printf '  1. Verify Android automatic NTP time sync is enabled.\n'
printf '  2. At 11:59:50, open the target Big-Point SKU page in the official Bilibili App.\n'
printf '  3. Confirm redeem/confirm button coords match (%s, %s).\n' "$TAP_X" "$TAP_Y"
printf '  4. Keep the virtual screen session active (main screen stays undisturbed).\n'
printf 'Schedule:\n'
printf '  Target time : %s (wait %d ms)\n' "$TARGET_TIME" "$WAIT_MS"
printf '  Backend     : %s\n' "$TAP_BACKEND"
printf '  Taps        : %d (interval %d ms)\n' "$TAPS" "$INTERVAL_MS"
printf '  Command     :'
printf ' %q' "${TAP_CMD[@]}"
printf '\n'

if [[ "$DRY_RUN" -eq 1 ]]; then
  printf '[dry-run] No taps executed.\n'
  exit 0
fi

if (( WAIT_MS > 2000 )); then
  coarse_ms=$(( WAIT_MS - 500 ))
  sleep_ms "$coarse_ms"
fi

while true; do
  cur_ms="$(now_epoch_ms)"
  rem_ms=$(( TARGET_MS - cur_ms ))
  if (( rem_ms <= 0 )); then
    break
  fi
  if (( rem_ms > 50 )); then
    sleep_ms $(( rem_ms - 20 ))
  else
    sleep_ms "$rem_ms"
  fi
done

for (( i = 1; i <= TAPS; i++ )); do
  "${TAP_CMD[@]}"
  printf '[tap %d/%d] fired at %s ms\n' "$i" "$TAPS" "$(now_epoch_ms)"
  if (( i < TAPS && INTERVAL_MS > 0 )); then
    sleep_ms "$INTERVAL_MS"
  fi
done
