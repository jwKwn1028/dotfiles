#!/usr/bin/env bash

set -u

command -v feh >/dev/null 2>&1 || exit 0

session_state_dir() {
    if [ -n "${I3_WALLPAPER_STATE_DIR:-}" ]; then
        printf '%s\n' "$I3_WALLPAPER_STATE_DIR"
        return 0
    fi

    local sock key runtime_root
    sock="${I3SOCK:-}"
    if [ -z "$sock" ] && command -v i3 >/dev/null 2>&1; then
        sock="$(i3 --get-socketpath 2>/dev/null || true)"
    fi
    [ -n "$sock" ] || return 1

    key="$(printf '%s\000%s' "${DISPLAY-}" "$sock" | sha256sum)"
    key="${key%% *}"
    runtime_root="${XDG_RUNTIME_DIR:-/tmp/i3-user-$(id -u)}"
    printf '%s/i3-groups-%s\n' "$runtime_root" "${key:0:20}"
}

STATE_DIR="$(session_state_dir 2>/dev/null || true)"
LOCK_DIR="${STATE_DIR:-${XDG_RUNTIME_DIR:-/tmp}}"
(umask 077 && mkdir -p "$LOCK_DIR") 2>/dev/null || true

if [ -d "$LOCK_DIR" ] && [ -w "$LOCK_DIR" ] && command -v flock >/dev/null 2>&1; then
    exec 200>"$LOCK_DIR/wallpaper-apply.lock"
    flock -w 5 200 || exit 0
fi

SWATCH=""
if [ -n "$STATE_DIR" ] && [ -r "$STATE_DIR/wallpaper-current" ]; then
    IFS= read -r SWATCH <"$STATE_DIR/wallpaper-current" || SWATCH=""
fi

if [ -n "$SWATCH" ] && [ -r "$SWATCH" ]; then
    feh --no-fehbg --bg-fill "$SWATCH" 200>&-
    exit $?
fi

FALLBACKS=()
for path in "$HOME/.wallpaper-laptop.png" "$HOME/.wallpaper-external.png"; do
    [ -r "$path" ] && FALLBACKS+=("$path")
done
[ "${#FALLBACKS[@]}" -gt 0 ] || exit 0

feh --no-fehbg --bg-fill "${FALLBACKS[@]}" 200>&-
