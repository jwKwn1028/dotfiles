#!/bin/sh

set -u

config=${I3_RESTART_CONFIG:-$HOME/.config/i3/config}

report_failure() {
    title=$1
    detail=$2

    printf '%s: %s\n' "$title" "$detail" >&2
    if command -v notify-send >/dev/null 2>&1 &&
        notify-send -u critical "$title" "$detail"; then
        return
    fi
    if command -v i3-nagbar >/dev/null 2>&1; then
        i3-nagbar -t error -m "$title: $detail" >/dev/null 2>&1 &
    fi
}

if check_output=$(i3 -C -c "$config" 2>&1); then
    :
else
    [ -z "$check_output" ] || printf '%s\n' "$check_output" >&2
    report_failure "i3 restart blocked" \
        "Config validation failed; run i3 -C -c ~/.config/i3/config for details."
    exit 1
fi

scratch_cmd=""
if command -v jq >/dev/null 2>&1; then
    scratch_cmd=$(i3-msg -t get_tree 2>/dev/null | jq -r '
        def walk_ws($ws):
            (if .type? == "workspace" then .name else $ws end) as $ws |
            {node: ., ws: $ws},
            ((.nodes[]?, .floating_nodes[]?) | walk_ws($ws));
        [walk_ws("")] as $all |
        (first($all[] | select(.node.focused? == true)) // null) as $active |
        (first($all[] | select(.node.window? != null and
            .node.window_properties.class? == "com.mitchellh.ghostty.scratchpad" and
            .ws != "__i3_scratch" and .ws != "")) // null) as $s |
        if $s == null then empty else
            "[class=\"^com[.]mitchellh[.]ghostty[.]scratchpad$\"] move container to workspace \($s.ws | tojson), floating enable" +
            (if ($s.node.rect.width? // 0) > 0 then
                ", move position \($s.node.rect.x) px \($s.node.rect.y) px"
            else "" end) +
            (if $s.node.focused? == true then ", focus"
            elif $active != null and $active.ws == $s.ws and $active.node.id? != null then
                "; [con_id=\($active.node.id)] focus"
            else "" end)
        end' 2>/dev/null) || scratch_cmd=""
fi

if restart_output=$(i3-msg restart 2>&1); then
    if [ -n "$scratch_cmd" ]; then
        i3-msg "$scratch_cmd" >/dev/null 2>&1 || true
    fi
    exit 0
fi

[ -z "$restart_output" ] || printf '%s\n' "$restart_output" >&2
report_failure "i3 restart failed" "The validated config was not activated."
exit 1
