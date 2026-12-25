# Kite

基于 [Xiaofei-Z/s-hy2](https://github.com/Xiaofei-Z/s-hy2) 的 `e6ee7b3`。Kite 提供统一的终端管理界面，由官方 Hysteria 2 核心转发。

## 安装

### 新服务器一键安装

SSH 登录 VPS 后，复制整行执行：

```bash
(d=$(mktemp -d) && trap 'rm -rf -- "$d"' EXIT && curl -fsSL https://codeload.github.com/xfgken/s-hy2-simplified/tar.gz/refs/heads/main -o "$d/kite.tar.gz" && tar -xzf "$d/kite.tar.gz" --strip-components=1 -C "$d" && sudo bash "$d/quick-install.sh")
```

### 已安装服务器一键更新

退出 Kite 后，在 VPS 复制整行执行：

```bash
(d=$(mktemp -d) && trap 'rm -rf -- "$d"' EXIT && curl -fsSL https://codeload.github.com/xfgken/s-hy2-simplified/tar.gz/refs/heads/main -o "$d/kite.tar.gz" && tar -xzf "$d/kite.tar.gz" --strip-components=1 -C "$d" && sudo bash "$d/quick-install.sh" --update && sudo kite)
```

脚本会补齐依赖，把管理器安装到 `/opt/s-hy2`，并在有交互终端时进入安装向导。之后运行 `sudo kite`。已有 VPS 若在使用原版脚本或不同的订阅分发器，请先核对正在占用的 TCP 端口。

首次向导先设置首个账号（`Hysteria2-` 后填写字母或数字），再设置 HY2 UDP 端口、服务器公网 IP 或域名及 HTTP／HTTPS 订阅。默认 HY2 UDP 443，HTTP TCP 8080，HTTPS TCP 8443。已有 HY2 服务沿用当前配置和证书。首次新建 HY2 配置时，会复用已有自签证书，或创建有效期 36,500 天的证书。

HTTPS 订阅可以填写自己的证书链和私钥，或输入 `self` 生成一张独立的自签证书。客户端必须信任订阅网站的证书。两套证书互相独立。HTTP 订阅响应含节点密码，线上日常使用建议使用可信 HTTPS。

## 管理

- **查看订阅链接**：输出官方格式的 HY2 直连，以及 Clash Meta / Mihomo URL。按账号分组展示，每次打开会为账号标题随机分配颜色。
- **端口管理**：支持单 UDP 监听端口，也支持 Hysteria 2 原生跳跃范围。端口范围的首端口为实际监听端口。启用跳跃端口后，支持该格式的客户端需要更新节点。Clash 使用同一个订阅地址刷新即可。
- **服务管理、防火墙管理、系统维护**：保留常用启停、日志、防火墙、证书、卸载及 BBR 入口。核心更新入口可更新 Hysteria 2。此定制版可在更新源码后运行 `sudo bash quick-install.sh --update`。
- 配置和更改端口时，按实际协议尝试写入系统防火墙，并显示成功或失败。启用了云防火墙时，需要在提供商面板同步放行。旧规则和现有 SSH 防火墙设置由管理员管理。直接使用 nftables 运行时规则或没有持久化工具的 iptables 时，按系统配置保存规则后才能跨重启保留。

Clash 订阅默认是规则模式，策略组 **Hysteria2** 只提供 **对应账号的节点**和 **直连**。局域网和中国大陆按原项目规则直连，原有拦截规则仍直接生效。生成配置与订阅 URL 保存在 `/var/lib/s-hy2-sub`。


## 用户管理

主菜单选 **7. 用户管理**。列表每秒更新在线状态和累计上传、下载，状态栏只把「在线」标绿、「离线」标红。输入行首编号并回车查看对应的两条链接，按 **A** 新增账号，按 **D** 删除账号。新账号以 `Hysteria2-` 为显示前缀，后缀为字母或数字，长度不限。已有账号统一按新前缀展示，原认证凭据及订阅地址继续有效。

首次从共享密码切换时，脚本会把原密码迁入 `Hysteria2-legacy`，并提示确认重启 HY2。原 Clash 地址可刷新以更新凭据，旧 HY2 直连需要重新导入。每次新增账号需短暂重启 Hysteria 2。若客户端采用按需建立连接，生成需要走代理的流量后才会显示在线。

新增统计接口只绑定 VPS 本机，系统每 30 秒将累计数据保存到 `/var/lib/s-hy2-sub/traffic.json`。突然关机或核心意外退出时，最后一次采样之后的流量可能漏计。
