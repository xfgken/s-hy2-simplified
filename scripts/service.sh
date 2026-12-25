#!/bin/bash

# Hysteria2 服务管理脚本 - 简化版本

# 加载公共库
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

# 启动服务
start_service() {
    echo -e "${BLUE}启动 Hysteria2 服务...${NC}"
    
    if systemctl start hysteria-server.service; then
        echo -e "${GREEN}服务启动成功${NC}"
    else
        echo -e "${RED}服务启动失败${NC}"
    fi
}

# 停止服务
stop_service() {
    echo -e "${BLUE}停止 Hysteria2 服务...${NC}"
    
    if systemctl stop hysteria-server.service; then
        echo -e "${GREEN}服务停止成功${NC}"
    else
        echo -e "${RED}服务停止失败${NC}"
    fi
}

# 重启服务
restart_service() {
    echo -e "${BLUE}重启 Hysteria2 服务...${NC}"
    
    if systemctl restart hysteria-server.service; then
        echo -e "${GREEN}服务重启成功${NC}"
    else
        echo -e "${RED}服务重启失败${NC}"
    fi
}

# 启用服务
enable_service() {
    echo -e "${BLUE}启用 Hysteria2 服务 (开机自启)...${NC}"
    
    if systemctl enable hysteria-server.service; then
        echo -e "${GREEN}服务已设置为开机自启${NC}"
    else
        echo -e "${RED}服务启用失败${NC}"
    fi
}

# 禁用服务
disable_service() {
    echo -e "${BLUE}禁用 Hysteria2 服务 (取消开机自启)...${NC}"
    
    if systemctl disable hysteria-server.service; then
        echo -e "${GREEN}服务已取消开机自启${NC}"
    else
        echo -e "${RED}服务禁用失败${NC}"
    fi
}

show_service_summary() {
    if systemctl is-active --quiet hysteria-server.service; then
        kite_field "服务状态" "运行中" "$GREEN"
    else
        kite_field "服务状态" "已停止" "$RED"
    fi
    if systemctl is-enabled --quiet hysteria-server.service; then
        kite_field "开机自启" "已启用" "$GREEN"
    else
        kite_field "开机自启" "已禁用" "$YELLOW"
    fi
}

show_service_details() {
    kite_title "服务详细状态"
    show_service_summary
    printf '\n'
    systemctl status hysteria-server.service --no-pager -l
}

manage_hysteria_service() {
    local choice
    while true; do
        kite_clear
        kite_title "Hysteria 2 服务管理"
        show_service_summary
        printf '\n'
        kite_item 1 "启动服务"
        kite_item 2 "停止服务"
        kite_item 3 "重启服务"
        kite_item 4 "启用开机自启"
        kite_item 5 "禁用开机自启"
        kite_item 6 "查看详细状态"
        kite_item 0 "返回主菜单"
        kite_prompt "请输入选项 [0–6]:"
        read -r choice || return 0

        case $choice in
            1)
                start_service
                echo ""
                ;;
            2)
                stop_service
                echo ""
                ;;
            3)
                restart_service
                echo ""
                ;;
            4)
                enable_service
                echo ""
                ;;
            5)
                disable_service
                echo ""
                ;;
            6)
                show_service_details || true
                echo ""
                ;;
            0)
                break
                ;;
            *)
                echo -e "${RED}无效选项${NC}"
                sleep 1
                ;;
        esac
        
        kite_wait || return 0
    done
}