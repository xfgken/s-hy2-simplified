"""Manage native Hysteria accounts and checkpoint the core's traffic counters."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import subprocess
import sys
import termios
import tty
import unicodedata
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

import yaml

import subscription as sub


UNITS = Path("/etc/systemd/system")
TIMER = "s-hy2-traffic.timer"
COLLECTOR = "s-hy2-traffic.service"
LEGACY_USER = "hy2-legacy"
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


def api(settings, endpoint, timeout=0.4):
    address = settings.get("listen", "")
    bind, _, port = address.rpartition(":")
    ip = {"127.0.0.1": bind, "[::1]": bind, "": "127.0.0.1",
          "0.0.0.0": "127.0.0.1", "[::]": "[::1]"}.get(bind)
    if not ip or not settings.get("secret"):
        raise ValueError("统计接口必须可从本机访问并设置密钥")
    req = Request(f"http://{ip}:{sub.require_port(port)}/{endpoint}",
                  headers={"Authorization": settings["secret"]})
    with OPENER.open(req, timeout=timeout) as result:
        data = json.load(result)
    if not isinstance(data, dict):
        raise ValueError("统计接口返回的数据无效")
    return data


def sample(settings, service, *, persist=True):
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
        if persist:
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


def add_user(path, service, suffix, accept_migration):
    user = sub.account_name(suffix)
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
            stats = sub.new_stats()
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
        sub.save(path, updated_config, 0o600, preserve_mode=True)
        restarted = False
        try:
            check_access(path, service)
            restarted = True
            sub.run("systemctl", "restart", service)
            wait_for_stats(stats, service)
            enable_timer(path, service)
            if web:
                sub.publish(path, web, True)
        except (OSError, ValueError, subprocess.CalledProcessError, yaml.YAMLError):
            sub.save(path, raw, 0o600, preserve_mode=True)
            if not restarted:
                raise
            sub.run("systemctl", "restart", service)
            if not timer_was_enabled and (UNITS / TIMER).is_file():
                sub.run("systemctl", "disable", "--now", TIMER)
            if web:
                if "user_secret" in web:
                    marker = sub.user_token(web, user)
                    (sub.STATE / "users" / f"{marker}.yaml").unlink(missing_ok=True)
                sub.publish(path, web, True)
            raise


def check_access(path, service):
    _, config = read_config(path)
    tls = config.get("tls") or {}
    username = sub.run("systemctl", "show", "-p", "User", "--value", service,
                       capture=True).strip() or "root"
    group = sub.run("systemctl", "show", "-p", "Group", "--value", service,
                    capture=True).strip()
    command = ["runuser", "-u", username]
    if group:
        command.extend(("-g", group))
    for filename in (path, *(path.parent / tls[key] for key in ("cert", "key") if tls.get(key))):
        if subprocess.run([*command, "--", "test", "-r", str(filename)]).returncode:
            raise ValueError(f"服务账号 {username} 无法读取 {filename}")


def print_links(uri, url):
    columns = shutil.get_terminal_size().columns
    rule = "-" * min(42, max(1, columns - 1))
    for label, link, color in (("Hysteria2 直连", uri, 36), ("Clash 订阅", url, 33)):
        print(rule)
        print(f"\033[{color}m{label}\033[0m")
        print(rule)
        print(link)
        print()
    print(rule)


def print_default_links(path):
    links = {}
    for line in path.read_text().splitlines():
        label, _, link = line.partition("  ")
        if label in ("HY2 直连", "Hysteria2 直连"):
            links["hy2"] = link
        elif label == "Clash 订阅":
            links["clash"] = link
    print_links(links["hy2"], links["clash"])


def show_links(path, user):
    _, config = read_config(path)
    if user not in ((config.get("auth") or {}).get("userpass") or {}):
        raise ValueError("找不到该账号")
    settings = load_json(sub.STATE / sub.WEB_SETTINGS, None)
    if settings is None or "user_secret" not in settings:
        print("请先在「系统维护」里配置订阅地址，再查看账号链接。")
        return
    token, uri, payload, url = sub.user_subscription(path, settings, user)
    sub.save(sub.STATE / "users" / f"{token}.yaml", payload, 0o644)
    print_links(uri, url)


def cell_width(text):
    return sum(0 if unicodedata.combining(char) else
               2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
               for char in text)


def account_rows(path, service, auth, keys, columns=80):
    _, config = read_config(path)
    stats = config.get("trafficStats") or {}
    online = None
    total = load_json(sub.STATE / "traffic.json", {}).get("total", {})
    rows = []
    if stats:
        try:
            observed = api(stats, "online")
            online = {user.lower(): count for user, count in observed.items()}
        except (OSError, ValueError):
            rows.append("在线状态暂不可用")
        try:
            total = sample(stats, service, persist=False)
        except (OSError, ValueError, subprocess.CalledProcessError):
            rows.append("流量暂不可刷新，显示上次保存值")

    if auth.get("type") == "password":
        if not stats:
            rows.append("共享密码模式尚未开启在线统计。新增首个账号后启用。")
        elif online is not None:
            rows.append(f"共享密码模式，当前有 {sum(online.values())} 个客户端连接。")
    elif keys and not stats:
        rows.append("尚未启用流量统计，在线状态未知。")
    if online and set(online).difference(user.lower() for user in keys) and keys:
        rows.append("检测到未匹配当前账号的连接，请重新导入此页对应账号的链接。")
    entries = []
    for index, user in enumerate(keys, 1):
        connections = online.get(user.lower(), 0) if online is not None else None
        status = "未知" if connections is None else (f"在线（{connections} 台）" if connections else "离线")
        counts = total.get(user.lower(), total.get(user, {}))
        values = (str(index), sub.display_name(user), status,
                  display_size(counts.get("tx", 0)), display_size(counts.get("rx", 0)))
        entries.append((values, bool(connections)))
    rows.extend(format_account_table(entries, columns))
    return rows


def format_account_table(entries, columns):
    if not entries:
        return []
    headings = ("编号", "账号", "状态", "上传", "下载")
    gap = " | "
    widths = [max(cell_width(title), *(cell_width(row[i]) for row, _ in entries))
              for i, title in enumerate(headings)]
    table_width = sum(widths) + len(gap) * (len(widths) - 1)

    def colored(line, online):
        return f"\033[32m{line}\033[0m" if online else line

    if table_width < columns:
        def cells(values):
            padded = [value + " " * (width - cell_width(value)) for value, width in zip(values, widths)]
            return gap.join(padded).rstrip()

        rule = "-+-".join("-" * width for width in widths)
        return [cells(headings), rule, *(colored(cells(row), online) for row, online in entries), rule]

    lines = []
    rule = "-" * min(36, max(1, columns - 1))
    for (number, user, status, upload, download), online in entries:
        lines.append(rule)
        for label, value in zip(headings, (number, user, status, upload, download)):
            line = f"{label}{gap}{value}"
            if cell_width(line) >= columns:
                lines.extend((colored(label, online), colored(value, online)))
            else:
                lines.append(colored(line, online))
    return [*lines, rule]


def choose_account(path, service, auth, keys):
    title = "\033[36m=== 用户管理（每秒刷新） ===\033[0m"
    options = "\033[32mA. 新增账号\033[0m    0. 返回    输入编号查看订阅"
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("\n".join([title, *account_rows(path, service, auth, keys), options]))
        return input("请选择：").strip().lower()

    fd = sys.stdin.fileno()
    terminal = termios.tcgetattr(fd)
    selection = ""
    try:
        tty.setcbreak(fd)
        while True:
            columns = shutil.get_terminal_size().columns
            rows = account_rows(path, service, auth, keys, columns)
            screen_title = title if columns >= 33 else "\033[36m用户管理 · 每秒刷新\033[0m"
            screen_options = options if columns >= 50 else "\033[32mA. 新增账号\033[0m  0. 返回\n输入编号查看订阅"
            sys.stdout.write("\033[H\033[2J" + "\n".join([screen_title, *rows, "", screen_options, f"请选择：{selection}"]))
            sys.stdout.flush()
            deadline = time.monotonic() + 1
            while select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                key = os.read(fd, 1)
                if key in (b"a", b"A"):
                    return "a"
                if key in (b"\r", b"\n"):
                    return selection
                if not key or key == b"\x04":
                    return "0"
                if key in (b"\x08", b"\x7f") and selection:
                    selection = selection[:-1]
                    sys.stdout.write("\b \b")
                if key.isdigit() and len(selection) < len(str(max(1, len(keys)))):
                    selection += key.decode()
                    sys.stdout.write(selection[-1])
                sys.stdout.flush()
                if time.monotonic() >= deadline:
                    break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, terminal)
        print()


def menu(path, service):
    while True:
        _, config = read_config(path)
        auth = config.get("auth") or {}
        keys = list(auth.get("userpass") or {})
        choice = choose_account(path, service, auth, keys)
        if choice in ("0", ""):
            return
        try:
            if choice == "a":
                suffix = input("新账号 HY2-（输入字母或数字）：").strip()
                user = sub.account_name(suffix)
                migrate = auth.get("type") == "password"
                if migrate:
                    print(f"确认后会重启 HY2。当前密码迁到 {sub.display_name(LEGACY_USER)}，"
                          "原 Clash 地址可刷新，旧 HY2 直链需重新导入。")
                    if input("继续？[y/N]：").strip().lower() != "y":
                        continue
                add_user(path, service, suffix, migrate)
                print("账号已新增。")
            elif choice.isascii() and choice.isdecimal() and 1 <= int(choice) <= len(keys):
                user = keys[int(choice) - 1]
            else:
                continue
            show_links(path, user)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f"操作失败：{error}")
        input("按回车返回用户列表…")


if __name__ == "__main__":
    try:
        action, config_file, name = sys.argv[1:]
        path = Path(config_file)
        if action == "links":
            print_default_links(path)
        elif action == "menu":
            menu(path, name)
        elif action == "check":
            check_access(path, name)
        elif action in ("collect", "enable"):
            _, config = read_config(path)
            if action == "enable":
                wait_for_stats(config["trafficStats"], name)
                enable_timer(path, name)
            else:
                sample(config["trafficStats"], name)
    except (EOFError, KeyboardInterrupt):
        pass
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, yaml.YAMLError) as error:
        sys.exit(f"用户管理失败：{error}")
