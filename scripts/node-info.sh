#!/bin/bash

subscription_tool() {
    python3 "$SCRIPTS_DIR/subscription.py" "$@"
}

# Use the actual listening port and protocol. Never enable an inactive firewall.
allow_service_port() {
    local spec="$1" protocol="$2" result=1 target
    [[ "$spec" =~ ^[0-9]{1,5}(-[0-9]{1,5})?$ ]] || return 1
    [[ "$protocol" == udp || "$protocol" == tcp ]] || return 1

    if command -v firewall-cmd >/dev/null && systemctl is-active --quiet firewalld; then
        if firewall-cmd --add-port="$spec/$protocol" --permanent >/dev/null && firewall-cmd --reload >/dev/null; then
            result=0
        fi
    elif command -v ufw >/dev/null && LC_ALL=C ufw status | grep -q '^Status: active'; then
        ufw allow "${spec//-/:}/$protocol" >/dev/null && result=0
    elif command -v nft >/dev/null && systemctl is-active --quiet nftables; then
        if nft list chain inet filter input 2>/dev/null | grep -Eq "^[[:space:]]*$protocol dport $spec (counter .* )?accept" ||
           { nft list chain inet filter input >/dev/null 2>&1 &&
             nft insert rule inet filter input "$protocol" dport "$spec" accept; }; then
            result=0
        fi
    elif command -v iptables >/dev/null; then
        target="${spec//-/:}"
        if iptables -C INPUT -p "$protocol" --dport "$target" -j ACCEPT 2>/dev/null ||
           iptables -I INPUT -p "$protocol" --dport "$target" -j ACCEPT; then
            result=0
            if command -v ip6tables >/dev/null && ip6tables -S INPUT >/dev/null 2>&1; then
                ip6tables -C INPUT -p "$protocol" --dport "$target" -j ACCEPT 2>/dev/null ||
                    ip6tables -I INPUT -p "$protocol" --dport "$target" -j ACCEPT || result=1
            fi
            if command -v netfilter-persistent >/dev/null; then
                netfilter-persistent save >/dev/null || result=1
            fi
        fi
    fi
    if (( result == 0 )); then
        log_success "本机防火墙已放行 $spec/$protocol"
    else
        log_warn "无法自动放行 $spec/$protocol，请在防火墙管理中检查"
    fi
    echo -e "${BLUE}如启用了云防火墙，也请放行 $spec/$protocol。${NC}"
    return "$result"
}

refresh_subscriptions() {
    if [[ -f /var/lib/s-hy2-sub/web.json ]]; then
        subscription_tool refresh "$CONFIG_PATH"
    fi
}

configure_subscription() {
    local host address_mode scheme_mode scheme web_port cert="" key="" suggested resolved
    if ! declare -F configure_web_server_and_subscription >/dev/null; then
        safe_source_script "$SCRIPT_DIR/install.sh" "安装脚本" || return 1
    fi
    configure_web_server_and_subscription || return 1

    echo -e "${CYAN}=== 配置订阅地址 ===${NC}"
    echo -e "${GREEN}1.${NC} 服务器 IP（默认）"
    echo -e "${GREEN}2.${NC} 自有域名"
    read -r -p "选择地址 [1/2]：" address_mode || return 1
    case ${address_mode:-1} in
        1)
            suggested=$(curl -4fsS --max-time 5 https://api.ipify.org 2>/dev/null || true)
            read -r -p "服务器 IP [${suggested:-请填写}]：" host || return 1
            host=${host:-$suggested}
            ;;
        2) read -r -p "订阅与节点域名：" host || return 1 ;;
        *) log_error "无效选项"; return 1 ;;
    esac
    host=$(subscription_tool host "$host") || return 1
    if [[ "$address_mode" == 2 ]]; then
        echo -e "${BLUE}当前 DNS 解析：${NC}"
        resolved=$(getent ahosts "$host" | awk '!seen[$1]++ {print $1}' || true)
        if [[ -n "$resolved" ]]; then
            printf '%s\n' "$resolved"
            suggested=$(curl -4fsS --max-time 5 https://api.ipify.org 2>/dev/null || true)
            if [[ -n "$suggested" ]] && ! grep -Fxq "$suggested" <<< "$resolved"; then
                log_warn "解析未包含检测到的公网 IPv4 $suggested，请核对 DNS"
            fi
        else
            log_warn "未查到地址，请检查 DNS"
        fi
    fi
    read -r -p "Clash 订阅协议 1. HTTP（默认） 2. HTTPS [1/2]：" scheme_mode || return 1
    case ${scheme_mode:-1} in
        1) scheme=http; suggested=8080 ;;
        2)
            scheme=https; suggested=8443
            echo -e "${YELLOW}已有可信证书可直接使用。自签订阅证书需要客户端信任。${NC}"
            read -r -p "证书路径（输入 self 生成独立的自签证书）：" cert || return 1
            if [[ "$cert" != self ]]; then
                read -r -p "私钥路径：" key || return 1
            fi
            ;;
        *) log_error "无效选项"; return 1 ;;
    esac
    read -r -p "订阅 TCP 端口 [$suggested]：" web_port || return 1
    web_port=${web_port:-$suggested}
    subscription_tool configure "$CONFIG_PATH" "$host" "$scheme" "$web_port" "$cert" "$key" || return 1
    systemctl enable nginx || log_warn "未能启用 Nginx 开机启动"
    allow_service_port "$web_port" tcp || true
}

print_subscription_links() {
    local link
    while IFS= read -r link; do
        case "$link" in
            "HY2 直连  "*|"Hysteria2 直连  "*)
                printf '%bHysteria2 直连%b\n%s\n\n' "$CYAN" "$NC" "${link#*直连  }" ;;
            "Clash 订阅  "*)
                printf '%bClash 订阅%b\n%s\n' "$YELLOW" "$NC" "${link#*订阅  }" ;;
        esac
    done < /var/lib/s-hy2-sub/links.txt
}

display_node_info() {
    echo -e "${CYAN}=== 订阅链接 ===${NC}"
    if [[ ! -f /var/lib/s-hy2-sub/web.json ]]; then
        configure_subscription || { wait_for_user; return 0; }
    else
        refresh_subscriptions || { wait_for_user; return 0; }
    fi
    print_subscription_links
    wait_for_user
}
