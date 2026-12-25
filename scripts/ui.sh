#!/bin/bash

# Shared terminal formatting.
kite_columns() {
    local columns
    columns=$(tput cols 2>/dev/null) || columns=${COLUMNS:-80}
    [[ "$columns" =~ ^[1-9][0-9]{0,3}$ ]] || columns=80
    printf '%s\n' "$columns"
}

kite_rule() {
    local columns rule
    columns=$(kite_columns)
    (( columns > 37 )) && columns=37
    printf -v rule '%*s' "$((columns - 1))" ''
    printf '\033[2m%s\033[0m\n' "${rule// /-}"
}

kite_title() {
    printf '%b\033[1m%s%b\n' "${CYAN:-\033[36m}" "$1" "${NC:-\033[0m}"
    kite_rule
}

kite_clear() {
    if [[ -t 1 && -n "${TERM:-}" ]]; then
        clear 2>/dev/null || true
    fi
}

kite_item() {
    local color=${3:-${CYAN:-\033[36m}}
    printf '%b%2s%b  %s\n' "$color" "$1" "${NC:-\033[0m}" "$2"
}

kite_field() {
    printf '%s: %b%s%b\n' "$1" "${3:-}" "$2" "${NC:-\033[0m}"
}

kite_prompt() {
    printf '%b%s%b ' "${BLUE:-\033[34m}" "${1:-请输入选项:}" "${NC:-\033[0m}"
}

kite_wait() {
    printf '\n'
    kite_prompt "按回车继续"
    read -r
}
