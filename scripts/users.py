"""Manage native Hysteria accounts and checkpoint the core's traffic counters."""

from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

import yaml

import subscription as sub


UNITS = Path("/etc/systemd/system")
TIMER = "s-hy2-traffic.timer"
COLLECTOR = "s-hy2-traffic.service"
LEGACY_USER = "default"
ACCOUNT = re.compile(r"[a-z0-9_-]{1,32}")
OPENER = build_opener(ProxyHandler({}))


@contextmanager
def locked(name):
    sub.STATE.mkdir(mode=0o755, parents=True, exist_ok=True)
    with (sub.STATE / name).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def read_config(path):
    # Preserve scalar values such as a legacy password of "yes" or "000123".
    raw = path.read_text()
    config = yaml.load(raw, Loader=yaml.BaseLoader)
    if not isinstance(config, dict):
        raise ValueError("Hysteria 配置无效")
    return raw, config


def load_json(path, default):
    return json.loads(path.read_text()) if path.is_file() else default


def api(settings, endpoint):
    address = settings.get("listen", "")
    bind, _, port = address.rpartition(":")
    ip = {"127.0.0.1": bind, "[::1]": bind, "": "127.0.0.1",
          "0.0.0.0": "127.0.0.1", "[::]": "[::1]"}.get(bind)
    if not ip or not settings.get("secret"):
        raise ValueError("统计接口必须可从本机访问并设置密钥")
    req = Request(f"http://{ip}:{sub.require_port(port)}/{endpoint}",
                  headers={"Authorization": settings["secret"]})
    with OPENER.open(req, timeout=3) as result:
        data = json.load(result)
    if not isinstance(data, dict):
        raise ValueError("统计接口返回的数据无效")
    return data


def sample(settings, service):
    history_path = sub.STATE / "traffic.json"
    with locked("traffic.lock"):
        history = load_json(history_path, {})
        total = history.get("total", {})
        invocation = sub.run("systemctl", "show", "-p", "InvocationID", "--value", service,
                             capture=True).strip()
        if not invocation or invocation == "0" * 32:
            raise ValueError("Hysteria 服务未运行")
        current = api(settings, "traffic")
        if invocation != sub.run("systemctl", "show", "-p", "InvocationID", "--value", service,
                                 capture=True).strip():
            raise ValueError("Hysteria 正在重启，稍后刷新")
        previous = history.get("last", {}) if history.get("invocation") == invocation else {}
        for user, counters in current.items():
            totals = total.setdefault(user, {"tx": 0, "rx": 0})
            for key in ("tx", "rx"):
                now = counters[key]
                before = previous.get(user, {}).get(key, 0)
                totals[key] += now - before if now >= before else now
        # Missing entries can reappear during the same invocation. Keep their snapshots.
        previous.update(current)
        sub.save(history_path, json.dumps({"invocation": invocation, "last": previous, "total": total}), 0o600)
        return total


def display_size(count):
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024


def write_config(raw, changes):
    # Replace only the selected top-level blocks; retain comments and scalar
    # representations in unrelated YAML sections.
    document = yaml.compose(raw)
    if not isinstance(document, yaml.MappingNode):
        raise ValueError("Hysteria 配置无效")
    for key, value in reversed(document.value):
        if key.value in changes:
            if key.start_mark.column or document.flow_style:
                raise ValueError("请先将 Hysteria 配置改为常规的分行 YAML")
            first = key.start_mark.index
            last = value.end_mark.index
            if last < len(raw) and last > first and raw[last - 1] != "\n":
                newline = raw.find("\n", last)
                last = len(raw) if newline < 0 else newline + 1
            raw = raw[:first] + sub.dump({key.value: changes.pop(key.value)}) + raw[last:]
    return raw.rstrip() + "\n" + (sub.dump(changes) if changes else "")


def wait_for_stats(stats, service):
    for attempt in range(10):
        try:
            sample(stats, service)
            return
        except (URLError, ValueError):
            if attempt == 9:
                raise
            time.sleep(0.3)


def enable_timer(path, service):
    script = Path(__file__).resolve()
    for value in (str(path), str(script), service):
        if not re.fullmatch(r"[-a-zA-Z0-9_./@]+", value):
            raise ValueError("统计采集器路径或服务名称无效")
    sub.save(UNITS / COLLECTOR, f"""[Unit]
Description=Save Hysteria 2 account traffic totals
[Service]
Type=oneshot
ExecCondition=/usr/bin/systemctl is-active --quiet {service}
ExecStart=/usr/bin/python3 {script} collect {path} {service}
""", 0o644)
    sub.save(UNITS / TIMER, f"""[Unit]
Description=Sample Hysteria 2 account traffic every 30 seconds
[Timer]
OnBootSec=30s
OnUnitActiveSec=30s
AccuracySec=1s
Unit={COLLECTOR}
[Install]
WantedBy=timers.target
""", 0o644)
    sub.run("systemctl", "daemon-reload")
    sub.run("systemctl", "enable", "--now", TIMER)


def add_user(path, service, user, accept_migration):
    if not ACCOUNT.fullmatch(user):
        raise ValueError("账号需为 1–32 位小写英文字母、数字、下划线或短横线")
    with locked("users.lock"):
        raw, config = read_config(path)
        auth = config.get("auth") or {}
        kind = auth.get("type", "").lower()
        users = dict(auth.get("userpass") or {})
        if kind == "password" and auth.get("password"):
            if not accept_migration:
                raise ValueError("当前使用共享密码，请确认切换后再新增账号")
            users = {LEGACY_USER: auth["password"]}
        elif kind != "userpass":
            raise ValueError("当前认证由外部系统管理，请在原认证系统添加账号")
        if user in users:
            raise ValueError("账号已存在")
        users[user] = secrets.token_urlsafe(24)

        stats = config.get("trafficStats") or {}
        if not stats.get("listen"):
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                stats = {"listen": f"127.0.0.1:{listener.getsockname()[1]}",
                         "secret": secrets.token_urlsafe(32)}
        if not stats.get("secret"):
            raise ValueError("已有流量统计接口，请先为它设置密钥")

        web = load_json(sub.STATE / sub.WEB_SETTINGS, None)
        timer_was_enabled = (UNITS / "timers.target.wants" / TIMER).is_symlink()
        updated_config = write_config(raw, {
            "auth": {"type": "userpass", "userpass": users},
            "trafficStats": stats,
        })
        # Checkpoint before restarting when this instance is already monitored.
        if config.get("trafficStats"):
            sample(config["trafficStats"], service)
        sub.save(path, updated_config, 0o600)
        try:
            sub.run("systemctl", "restart", service)
            wait_for_stats(stats, service)
            enable_timer(path, service)
            if web:
                sub.publish(path, web, True)
        except (OSError, ValueError, subprocess.CalledProcessError, yaml.YAMLError):
            sub.save(path, raw, 0o600)
            sub.run("systemctl", "restart", service)
            if not timer_was_enabled and (UNITS / TIMER).is_file():
                sub.run("systemctl", "disable", "--now", TIMER)
            if web:
                if "user_secret" in web:
                    marker = sub.user_token(web, user)
                    (sub.STATE / "users" / f"{marker}.yaml").unlink(missing_ok=True)
                sub.publish(path, web, True)
            raise


def show_links(path, user):
    _, config = read_config(path)
    if user not in ((config.get("auth") or {}).get("userpass") or {}):
        raise ValueError("找不到该账号")
    settings = load_json(sub.STATE / sub.WEB_SETTINGS, None)
    if settings is None or "user_secret" not in settings:
        print("请先在「系统维护」里配置订阅地址，再查看账号链接。")
        return
    _, uri, _, url = sub.user_subscription(path, settings, user)
    print(f"HY2 直连    {uri}\nClash 订阅  {url}")


def show_users(path, service):
    _, config = read_config(path)
    auth = config.get("auth") or {}
    users = auth.get("userpass") or {}
    stats = config.get("trafficStats") or {}
    online = None
    total = load_json(sub.STATE / "traffic.json", {}).get("total", {})
    if stats:
        try:
            online = api(stats, "online")
            total = sample(stats, service)
        except (OSError, ValueError, subprocess.CalledProcessError):
            print("统计接口暂不可用，累计流量显示上次保存值。")
    if not users and auth.get("type") == "password":
        print("当前使用共享密码。新增首个账号时可切换到多用户认证。")
    for user in users:
        connections = online.get(user, 0) if online is not None else None
        status = "未知" if connections is None else (f"在线（{connections} 台）" if connections else "离线")
        counts = total.get(user, {})
        print(f"{user}  {status}  ↑ {display_size(counts.get('tx', 0))}  ↓ {display_size(counts.get('rx', 0))}")
    return auth


def menu(path, service):
    while True:
        print("\033[36m=== 用户管理 ===\033[0m")
        auth = show_users(path, service)
        print("\033[32m1.\033[0m 新增账号    \033[32m2.\033[0m 查看账号订阅    \033[32m3.\033[0m 刷新    \033[31m0.\033[0m 返回")
        choice = input("请选择：").strip()
        if choice in ("0", ""):
            return
        if choice == "3":
            continue
        if choice not in ("1", "2"):
            continue
        user = input("账号名称：").strip()
        try:
            if choice == "1":
                migrate = auth.get("type") == "password"
                if migrate:
                    print("首次切换会重启 HY2。当前密码迁到 default 账号，Clash 原订阅地址可刷新，旧 HY2 直链需重新导入。")
                    if input("继续？[y/N]：").strip().lower() != "y":
                        continue
                add_user(path, service, user, migrate)
                print("账号已新增。")
            show_links(path, user)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f"操作失败：{error}")


if __name__ == "__main__":
    try:
        action, config_file, name = sys.argv[1:]
        path = Path(config_file)
        if action == "menu":
            menu(path, name)
        elif action == "collect":
            _, config = read_config(path)
            sample(config["trafficStats"], name)
    except EOFError:
        pass
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, yaml.YAMLError) as error:
        sys.exit(f"用户管理失败：{error}")
