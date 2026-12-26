"""Manage native Hysteria accounts and checkpoint the core's traffic counters."""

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
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

import yaml

import subscription as sub


UNITS = Path("/etc/systemd/system")
TIMER = "s-hy2-traffic.timer"
COLLECTOR = "s-hy2-traffic.service"
LEGACY_USER = "hysteria2-legacy"
OPENER = build_opener(ProxyHandler({}))


def read_config(path):
    # Preserve scalar values such as a legacy password of "yes" or "000123".
    raw = path.read_text()
    config = yaml.load(raw, Loader=yaml.BaseLoader)
    if not isinstance(config, dict):
        raise ValueError("Hysteria 配置无效")
    return raw, config


def load_json(path, default):
    return json.loads(path.read_text()) if path.is_file() else default


def stats_address(settings):
    if not isinstance(settings, dict):
        raise ValueError("trafficStats 必须为 YAML 映射")
    bind, _, port = settings.get("listen", "").rpartition(":")
    ip = {"127.0.0.1": bind, "[::1]": bind, "": "127.0.0.1",
          "0.0.0.0": "127.0.0.1", "[::]": "[::1]"}.get(bind)
    if not ip or not settings.get("listen") or not settings.get("secret"):
        raise ValueError("统计接口必须可从本机访问并设置密钥")
    return f"{ip}:{sub.require_port(port)}"


def api(settings, endpoint, timeout=0.4):
    address = stats_address(settings)
    request = Request(f"http://{address}/{endpoint}",
                      headers={"Authorization": settings["secret"]})
    try:
        with OPENER.open(request, timeout=timeout) as result:
            data = json.load(result)
    except HTTPError as error:
        if error.code in (401, 403):
            raise ValueError("统计接口拒绝认证，请核对运行中的配置与统计密钥") from error
        raise ValueError(f"统计接口返回 HTTP {error.code}") from error
    except (URLError, TimeoutError) as error:
        raise ValueError(f"无法读取本机统计接口 {address}：连接失败或超时") from error
    if not isinstance(data, dict):
        raise ValueError("统计接口返回的数据无效")
    if endpoint == "online":
        valid = all(type(count) is int and count >= 0 for count in data.values())
    else:
        valid = all(isinstance(counter, dict) and
                    all(type(counter.get(key)) is int and counter[key] >= 0 for key in ("tx", "rx"))
                    for counter in data.values())
    if not valid:
        raise ValueError("统计接口返回的计数无效")
    return data


def sample(settings, service, *, persist=True):
    history_path = sub.STATE / "traffic.json"
    with sub.locked("traffic.lock"):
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
            api(stats, "online")
            sample(stats, service)
            return
        except (OSError, ValueError):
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


def setup_stats(path, service):
    with sub.locked("users.lock"):
        raw, config = read_config(path)
        stats = config.get("trafficStats")
        auth = config.get("auth") or {}
        if not stats and auth.get("type") != "userpass":
            return

        changed = False
        if not stats:
            stats = sub.new_stats()
            changed = True
        elif isinstance(stats, dict) and not stats.get("secret"):
            if not stats.get("listen", "").startswith(("127.0.0.1:", "[::1]:")):
                raise ValueError("缺少统计密钥，请先在配置中设置本机统计地址和密钥")
            stats = {**stats, "secret": secrets.token_urlsafe(32)}
            changed = True

        stats_address(stats)
        if changed:
            sub.save(path, write_config(raw, {"trafficStats": stats}), 0o600, preserve_mode=True)
        else:
            try:
                api(stats, "online")
                sample(stats, service)
            except (OSError, ValueError) as error:
                print(f"{error}，重启 Hysteria 2 并验证统计接口。", flush=True)
            else:
                enable_timer(path, service)
                print("在线状态和流量统计已就绪。")
                return

        restarted = False
        try:
            check_access(path, service)
            restarted = True
            sub.run("systemctl", "restart", service)
            wait_for_stats(stats, service)
            enable_timer(path, service)
        except (OSError, ValueError, subprocess.CalledProcessError):
            if changed:
                sub.save(path, raw, 0o600, preserve_mode=True)
                if restarted:
                    sub.run("systemctl", "restart", service)
            raise
        print("在线状态和流量统计已就绪。")


def configure_bandwidth(path, service, up, down):
    with sub.locked("users.lock"):
        raw, config = read_config(path)
        if not all(re.fullmatch(r"[0-9]{1,9}", speed) for speed in (up, down)):
            raise ValueError("带宽必须为非负整数")
        updated = write_config(raw, {"bandwidth": {
            "up": f"{int(up)} mbps", "down": f"{int(down)} mbps",
        }})
        if updated == raw:
            return
        stats = config.get("trafficStats") or {}
        active = subprocess.run(["systemctl", "is-active", "--quiet", service]).returncode == 0
        if stats and active:
            try:
                sample(stats, service)
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                print(f"重启前未能保存最新流量：{error}")
        sub.save(path, updated, 0o600, preserve_mode=True)
        try:
            check_access(path, service)
            if active:
                sub.run("systemctl", "restart", service)
                if stats:
                    wait_for_stats(stats, service)
                else:
                    sub.run("systemctl", "is-active", "--quiet", service)
        except (OSError, ValueError, subprocess.CalledProcessError):
            sub.save(path, raw, 0o600, preserve_mode=True)
            if active:
                sub.run("systemctl", "restart", service)
            raise


def add_user(path, service, suffix, accept_migration):
    user = sub.account_name(suffix)
    with sub.locked("users.lock"):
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
        name = sub.display_name(user).casefold()
        if any(sub.display_name(existing).casefold() == name for existing in users):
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


def delete_user(path, service, user):
    with sub.locked("users.lock"):
        raw, config = read_config(path)
        auth = config.get("auth") or {}
        users = dict(auth.get("userpass") or {})
        if auth.get("type") != "userpass" or user not in users:
            raise ValueError("找不到该账号")
        if len(users) == 1:
            raise ValueError("这是最后一个账号，请先新增一个账号再删除")
        was_default = user == next(iter(users))
        del users[user]

        current_web = load_json(sub.STATE / sub.WEB_SETTINGS, None)
        updated_web = None
        retired_profiles = []
        if current_web:
            updated_web = dict(current_web)
            if "user_secret" in current_web:
                old_token = sub.user_token(current_web, user)
                retired_profiles.append(sub.STATE / "users" / f"{old_token}.yaml")
                overrides = dict(current_web.get("user_tokens", {}))
                overrides[user] = secrets.token_hex(16)
                updated_web["user_tokens"] = overrides
            if was_default:
                retired_profiles.append(sub.default_profile(current_web))
                updated_web.update(token=secrets.token_hex(16), tokenized_default=True)

        stats = config.get("trafficStats")
        if stats:
            try:
                sample(stats, service)
            except (OSError, ValueError, subprocess.CalledProcessError):
                print("重启前无法保存最新流量。")
        updated = write_config(raw, {"auth": {"type": "userpass", "userpass": users}})
        sub.save(path, updated, 0o600, preserve_mode=True)
        restarted = False
        try:
            check_access(path, service)
            restarted = True
            sub.run("systemctl", "restart", service)
            if stats:
                wait_for_stats(stats, service)
            else:
                sub.run("systemctl", "is-active", "--quiet", service)
            if updated_web:
                sub.publish(path, updated_web, True)
            for profile in retired_profiles:
                profile.unlink(missing_ok=True)
        except (OSError, ValueError, subprocess.CalledProcessError, yaml.YAMLError):
            sub.save(path, raw, 0o600, preserve_mode=True)
            if restarted:
                sub.run("systemctl", "restart", service)
                if current_web:
                    sub.publish(path, current_web, True)
                    if was_default:
                        sub.default_profile(updated_web).unlink(missing_ok=True)
            raise

        history_path = sub.STATE / "traffic.json"
        try:
            with sub.locked("traffic.lock"):
                if history_path.is_file():
                    history = load_json(history_path, {})
                    for field in ("total", "last"):
                        records = history.get(field, {})
                        records.pop(user.lower(), None)
                        records.pop(user, None)
                    sub.save(history_path, json.dumps(history), 0o600)
        except (OSError, ValueError):
            print("账号已删除，但历史流量未能清理。")
        return was_default and current_web is not None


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


ACCOUNT_COLORS = (34, 35, 36, 93, 94, 95, 96)


def print_links(uri, url, account=None, index=None, color=None):
    columns = shutil.get_terminal_size().columns
    rule = "-" * min(42, max(1, columns - 1))
    print(rule)
    if account:
        prefix = f"{index} | " if index is not None else ""
        color = color if color is not None else secrets.choice(ACCOUNT_COLORS)
        print(f"{prefix}\033[1;{color}m{account}\033[0m")
        print(rule)
    print(f"\033[36mHysteria2 直连\033[0m\n{uri}")
    print(f"\033[33mClash 订阅\033[0m\n{url}")
    print(rule)


def read_default_links(path):
    links = {}
    for line in path.read_text().splitlines():
        label, _, link = line.partition("  ")
        if label in ("HY2 直连", "Hysteria2 直连"):
            links["hy2"] = link
        elif label == "Clash 订阅":
            links["clash"] = link
    return links["hy2"], links["clash"]


def show_all_links(path):
    with sub.locked("users.lock"):
        _, config = read_config(path)
        auth = config.get("auth") or {}
        accounts = list(auth.get("userpass") or {}) if auth.get("type", "").lower() == "userpass" else []
        settings = load_json(sub.STATE / sub.WEB_SETTINGS, None)
        if settings is None:
            raise ValueError("请先配置订阅地址")
        if len(accounts) > 1 and "user_secret" not in settings:
            sub.publish(path, settings, True)

        uri, url = read_default_links(sub.STATE / "links.txt")
        if not accounts:
            print_links(uri, url, "共享密码")
            return

        colors = secrets.SystemRandom().sample(ACCOUNT_COLORS, len(ACCOUNT_COLORS))
        for index, user in enumerate(accounts, 1):
            if index > 1:
                _, uri, _, url = sub.user_subscription(path, settings, user)
                print()
            label = sub.display_name(user)
            if index == 1:
                label += "（默认）"
            print_links(uri, url, label, index, colors[(index - 1) % len(colors)])


def show_links(path, user):
    with sub.locked("users.lock"):
        _, config = read_config(path)
        if user not in ((config.get("auth") or {}).get("userpass") or {}):
            raise ValueError("找不到该账号")
        settings = load_json(sub.STATE / sub.WEB_SETTINGS, None)
        if settings is None or "user_secret" not in settings:
            print("请先在「系统维护」里配置订阅地址，再查看账号链接。")
            return
        token, uri, payload, url = sub.user_subscription(path, settings, user)
        sub.save(sub.STATE / "users" / f"{token}.yaml", payload, 0o644)
        print_links(uri, url, sub.display_name(user))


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
        except (OSError, ValueError) as error:
            rows.append(f"在线统计：{error}")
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
        entries.append(values)
    rows.extend(format_account_table(entries, columns))
    return rows


def color_account_status(status):
    label = status[:2]
    colors = {"在线": 32, "离线": 31}
    if label in colors:
        return f"\033[{colors[label]}m{label}\033[0m{status[2:]}"
    return status


def format_account_table(entries, columns):
    if not entries:
        return []
    headings = ("编号", "账号", "状态", "上传", "下载")
    gap = " | "
    widths = [max(cell_width(title), *(cell_width(row[i]) for row in entries))
              for i, title in enumerate(headings)]
    table_width = sum(widths) + len(gap) * (len(widths) - 1)

    if table_width < columns:
        def cells(values, *, account=False):
            padded = []
            for label, value, width in zip(headings, values, widths):
                display = color_account_status(value) if account and label == "状态" else value
                padded.append(display + " " * (width - cell_width(value)))
            return gap.join(padded).rstrip()

        rule = "-+-".join("-" * width for width in widths)
        return [cells(headings), rule, *(cells(row, account=True) for row in entries), rule]

    lines = []
    rule = "-" * min(36, max(1, columns - 1))
    for row in entries:
        lines.append(rule)
        for label, value in zip(headings, row):
            display = color_account_status(value) if label == "状态" else value
            if cell_width(f"{label}{gap}{value}") >= columns:
                lines.extend((label, display))
            else:
                lines.append(f"{label}{gap}{display}")
    return [*lines, rule]


def choose_account(path, service, auth, keys):
    title = "\033[1;36m用户管理\033[0m"
    actions = "\033[32mA. 新增账号\033[0m  \033[31mD. 删除账号\033[0m"
    back = "0. 返回"
    hint = "输入编号查看详情"
    prompt = "请输入: "
    options = f"{actions}  {back}\n{hint}"
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("\n".join([title, *account_rows(path, service, auth, keys), options]))
        return input(prompt).strip().lower()

    fd = sys.stdin.fileno()
    terminal = termios.tcgetattr(fd)
    selection = ""
    last_screen = None
    try:
        tty.setcbreak(fd)
        while True:
            columns = shutil.get_terminal_size().columns
            rows = account_rows(path, service, auth, keys, columns)
            screen_options = options if columns >= 38 else f"{actions}\n{back}  {hint}"
            screen = (columns, rows, screen_options)
            if screen != last_screen:
                separator = "-" * max(1, min(36, columns - 1))
                sys.stdout.write("\033[H\033[2J" + "\n".join(
                    [title, separator, *rows, "", screen_options, prompt + selection]
                ))
                sys.stdout.flush()
                last_screen = screen
            deadline = time.monotonic() + 1
            while select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                key = os.read(fd, 1)
                if key.lower() in (b"a", b"d"):
                    return key.decode().lower()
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
                suffix = input("新账号 Hysteria2-（输入字母或数字）：").strip()
                user = sub.account_name(suffix)
                migrate = auth.get("type") == "password"
                if migrate:
                    print(f"确认后会重启 HY2。当前密码迁到 {sub.display_name(LEGACY_USER)}，"
                          "原 Clash 地址可刷新，旧 HY2 直链需重新导入。")
                    if input("继续？[y/N]：").strip().lower() != "y":
                        continue
                add_user(path, service, suffix, migrate)
                print("账号已新增。")
            elif choice == "d":
                number = input("输入账号编号（0 返回）：").strip()
                if number in ("", "0"):
                    continue
                if not re.fullmatch(r"[0-9]+", number) or len(number) > len(str(len(keys))) or not 1 <= int(number) <= len(keys):
                    raise ValueError("无效的账号编号")
                user = keys[int(number) - 1]
                print(f"即将删除 {sub.display_name(user)}。确认后 HY2 短暂重启，旧链接失效。")
                if input("确认删除？[y/N]：").strip().lower() != "y":
                    continue
                if delete_user(path, service, user):
                    print("默认 Clash 订阅地址已换新，请从主菜单查看。")
                print(f"已删除 {sub.display_name(user)}。")
                input("按回车返回用户列表…")
                continue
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
        action, config_file, name, *options = sys.argv[1:]
        path = Path(config_file)
        if action == "links-all":
            show_all_links(path)
        elif action == "links":
            print_links(*read_default_links(path))
        elif action == "menu":
            menu(path, name)
        elif action == "check":
            check_access(path, name)
        elif action in ("setup-stats", "enable"):
            setup_stats(path, name)
        elif action == "bandwidth":
            configure_bandwidth(path, name, *options)
        elif action == "collect":
            _, config = read_config(path)
            sample(config["trafficStats"], name)
    except (EOFError, KeyboardInterrupt):
        pass
    except yaml.YAMLError:
        sys.exit("用户管理失败：Hysteria YAML 无法解析")
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"用户管理失败：{error}")
