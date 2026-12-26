#!/bin/bash

# Kite 一键安装脚本
# 从仓库完整解包后运行。安装或更新命令见 README.md。

# 检查是否启用调试模式
if [[ "$1" == "--debug" ]]; then
    set -x  # 启用调试输出
    DEBUG_MODE=true
else
    DEBUG_MODE=false
fi

# 颜色定义
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

# 日志函数
log_debug() {
    if [[ "$DEBUG_MODE" == "true" ]]; then
        echo -e "${CYAN}[DEBUG]${NC} $1"
    fi
}

log_info() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# 脚本信息
SCRIPT_NAME="s-hy2"
INSTALL_DIR="/opt/$SCRIPT_NAME"
BIN_DIR="/usr/local/bin"
LOCAL_SOURCE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
KITE_ARCHIVE="https://codeload.github.com/xfgken/s-hy2-simplified/tar.gz/refs/heads/main"

if [[ -r "$LOCAL_SOURCE/scripts/ui.sh" ]]; then
    source "$LOCAL_SOURCE/scripts/ui.sh"
fi

installer_title() {
    if declare -F kite_title >/dev/null; then
        kite_title "$1"
    else
        printf '%b\033[1m%s%b\n' "$CYAN" "$1" "$NC"
    fi
}

print_header() {
    if declare -F kite_clear >/dev/null; then
        kite_clear
    fi
    installer_title "Kite · 安装"
}

# 检查是否为 root 用户
check_root() {
    if [[ $EUID -ne 0 ]]; then
        echo -e "${RED}错误: 此脚本需要 root 权限运行${NC}"
        echo "请使用 sudo 运行此脚本"
        return 1
    fi
    return 0
}

# 检测系统类型
detect_system() {
    if [[ -f /etc/os-release ]]; then
        source /etc/os-release
        OS=$ID
        VER=$VERSION_ID
        echo -e "${BLUE}检测到系统: $PRETTY_NAME${NC}"
        return 0
    else
        echo -e "${RED}无法检测系统类型${NC}"
        return 1
    fi
}

# 安装依赖
install_dependencies() {
    echo -e "${BLUE}安装必要依赖...${NC}"

    case $OS in
        ubuntu|debian)
            echo "更新软件包列表..."
            if ! apt update; then
                echo -e "${YELLOW}警告: 软件包列表更新失败，继续安装...${NC}"
            fi
            echo "安装依赖包..."
            if ! apt install -y curl wget git openssl net-tools iptables python3-yaml; then
                echo -e "${YELLOW}警告: 部分依赖安装失败，继续执行...${NC}"
            fi
            ;;
        centos|rhel|fedora)
            if command -v dnf &> /dev/null; then
                echo "使用 dnf 安装依赖..."
                if ! dnf install -y curl wget git openssl net-tools iptables python3-pyyaml; then
                    echo -e "${YELLOW}警告: 部分依赖安装失败，继续执行...${NC}"
                fi
            else
                echo "使用 yum 安装依赖..."
                if ! yum install -y curl wget git openssl net-tools iptables python3-pyyaml; then
                    echo -e "${YELLOW}警告: 部分依赖安装失败，继续执行...${NC}"
                fi
            fi
            ;;
        *)
            echo -e "${YELLOW}未知系统，跳过依赖安装...${NC}"
            ;;
    esac

    echo -e "${GREEN}依赖安装完成${NC}"
}

# Install from one consistent repository snapshot.
download_scripts() {
    local source="$1"
    [[ -f "$source/hy2-manager.sh" && -f "$source/install.sh" &&
       -f "$source/scripts/subscription.py" && -f "$source/scripts/users.py" &&
       -f "$source/scripts/ui.sh" ]] || return 1
    mkdir -p "$INSTALL_DIR" || return 1
    if [[ "$source" != "$INSTALL_DIR" ]]; then
        cp -R "$source"/{hy2-manager.sh,install.sh,scripts,templates,config} "$INSTALL_DIR/" || return 1
    fi
    chmod +x "$INSTALL_DIR/hy2-manager.sh"
}

run_from_archive() (
    local work
    work=$(mktemp -d) || return 1
    trap 'rm -rf -- "$work"' EXIT
    curl -fsSL --max-time 120 "$KITE_ARCHIVE" -o "$work/kite.tar.gz" &&
        tar -xzf "$work/kite.tar.gz" --strip-components=1 -C "$work" &&
        [[ -f "$work/scripts/subscription.py" ]] &&
        bash "$work/quick-install.sh" "$@"
)

# 创建符号链接
create_symlink() {
    echo -e "${BLUE}创建命令行快捷方式...${NC}"

    # 创建符号链接到 /usr/local/bin
    if ln -sf "$INSTALL_DIR/hy2-manager.sh" "$BIN_DIR/hy2-manager" && \
       ln -sf "$INSTALL_DIR/hy2-manager.sh" "$BIN_DIR/s-hy2" &&
       ln -sf "$INSTALL_DIR/hy2-manager.sh" "$BIN_DIR/kite"; then
        echo -e "${GREEN}已创建命令行快捷方式:${NC}"
        echo "  hy2-manager"
        echo "  kite"
        return 0
    else
        echo -e "${RED}创建快捷方式失败${NC}"
        return 1
    fi
}

# 创建桌面快捷方式 (可选)
create_desktop_shortcut() {
    if [[ -d "/home" ]] && [[ -n "$SUDO_USER" ]]; then
        local user_home="/home/$SUDO_USER"
        local desktop_dir="$user_home/Desktop"
        
        if [[ -d "$desktop_dir" ]]; then
            echo -e "${BLUE}创建桌面快捷方式...${NC}"
            
            cat > "$desktop_dir/S-Hy2-Manager.desktop" << EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=Kite
Comment=Hysteria2 配置管理工具
Exec=sudo $INSTALL_DIR/hy2-manager.sh
Icon=network-server
Terminal=true
Categories=Network;System;
EOF
            
            chmod +x "$desktop_dir/S-Hy2-Manager.desktop"
            chown "$SUDO_USER:$SUDO_USER" "$desktop_dir/S-Hy2-Manager.desktop"
            
            echo -e "${GREEN}桌面快捷方式已创建${NC}"
        fi
    fi
}

# 显示已安装的管理脚本。
show_completion() {
    printf '\n'
    installer_title "Kite 管理脚本已就绪"
    printf '安装目录: %s\n打开菜单: sudo kite\n' "$INSTALL_DIR"
}

# 检查网络连接
check_network() {
    echo -e "${BLUE}检查网络连接...${NC}"

    # 尝试多个网站测试网络连接
    local test_urls=(
        "https://www.google.com"
        "https://github.com"
        "https://raw.githubusercontent.com"
        "https://www.baidu.com"
    )

    for url in "${test_urls[@]}"; do
        if curl -s --connect-timeout 5 "$url" > /dev/null 2>&1; then
            echo -e "${GREEN}网络连接正常${NC}"
            return 0
        fi
    done

    echo -e "${YELLOW}警告: 网络连接可能有问题，但继续尝试安装...${NC}"
    return 0
}

# 卸载脚本
uninstall() {
    echo -e "${YELLOW}卸载 Hysteria2 配置管理脚本...${NC}"
    
    # 删除符号链接
    rm -f "$BIN_DIR/hy2-manager"
    rm -f "$BIN_DIR/s-hy2" "$BIN_DIR/kite"
    
    # 删除安装目录
    rm -rf "$INSTALL_DIR"
    
    # 删除桌面快捷方式
    if [[ -n "$SUDO_USER" ]]; then
        rm -f "/home/$SUDO_USER/Desktop/S-Hy2-Manager.desktop"
    fi
    
    echo -e "${GREEN}卸载完成${NC}"
}

# 简化的确认函数 - 直接安装或交互确认
confirm_installation() {
    # 检查是否通过管道运行
    if [[ -t 0 ]]; then
        # 标准输入可用，可以进行交互
        echo -n -e "${YELLOW}是否继续安装? [Y/n]: ${NC}"
        read -r confirm
        if [[ $confirm =~ ^[Nn]$ ]]; then
            echo -e "${BLUE}取消安装${NC}"
            exit 0
        fi
    else
        # 通过管道运行，检查是否有强制参数
        if [[ "$1" != "--force" && "$1" != "-f" ]]; then
            echo -e "${YELLOW}检测到通过管道运行脚本，开始安装...${NC}"
        else
            echo -e "${BLUE}强制模式，跳过确认${NC}"
        fi
    fi
}

# 主函数
main() {
    # 检查参数
    if [[ "$1" == "--uninstall" ]]; then
        uninstall
        exit 0
    fi

    if [[ ! -f "$LOCAL_SOURCE/scripts/subscription.py" ]]; then
        check_root || return 1
        run_from_archive "$@"
        return
    fi

    if [[ "${1:-}" == --update ]]; then
        check_root || return 1
        if [[ ! -f "$LOCAL_SOURCE/scripts/users.py" || ! -f "$INSTALL_DIR/hy2-manager.sh" ]]; then
            echo "请在 Kite 源码目录执行更新，VPS 上需有现有安装。"
            return 1
        fi
        download_scripts "$LOCAL_SOURCE" && create_symlink || return 1
        if [[ -f /var/lib/s-hy2-sub/web.json && -f /etc/hysteria/config.yaml ]]; then
            python3 "$INSTALL_DIR/scripts/subscription.py" refresh /etc/hysteria/config.yaml ||
                echo "脚本已更新，订阅刷新失败，请在 Kite 中重试。"
        fi
        installer_title "Kite 更新完成"
        echo "打开菜单: sudo kite"
        return 0
    fi

    print_header

    echo "安装依赖、管理脚本和 kite 命令。"

    # 使用改进的确认函数
    confirm_installation "$1"

    echo ""
    echo -e "${BLUE}开始安装...${NC}"

    # 逐步执行，增加错误处理
    if ! check_root; then
        echo -e "${RED}安装失败: 需要 root 权限${NC}"
        exit 1
    fi

    check_network  # 网络检查不强制退出

    if ! detect_system; then
        echo -e "${RED}安装失败: 无法检测系统类型${NC}"
        exit 1
    fi

    install_dependencies  # 依赖安装失败不强制退出

    if ! download_scripts "$LOCAL_SOURCE"; then
        echo -e "${RED}安装失败: 脚本下载失败${NC}"
        exit 1
    fi

    if ! create_symlink; then
        echo -e "${YELLOW}警告: 创建快捷方式失败，但安装继续...${NC}"
    fi

    create_desktop_shortcut  # 桌面快捷方式失败不影响安装

    show_completion
    if [[ -t 0 && -f "$INSTALL_DIR/scripts/subscription.py" ]]; then
        bash "$INSTALL_DIR/hy2-manager.sh" --setup
    fi
}

# 运行主函数
main "$@"
