"""Generate the two subscriptions from the active Hysteria configuration."""

from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
from urllib.parse import quote, urlencode

import yaml


HOST_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
SAFE_PATH = re.compile(r"/[A-Za-z0-9_./-]+")
STATE = Path("/var/lib/s-hy2-sub")
WEB_CONFIG = Path("/etc/nginx/conf.d/s-hy2-sub.conf")
WEB_SETTINGS = "web.json"
FIXED_SNI = "hy2.internal"


@contextmanager
def locked(name):
    STATE.mkdir(mode=0o755, parents=True, exist_ok=True)
    with (STATE / name).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def require_port(value):
    if not re.fullmatch(r"[0-9]{1,5}", str(value)) or not 1 <= int(value) <= 65535:
        raise ValueError("无效的端口")
    return int(value)


def port_range(value):
    start, separator, end = str(value).partition("-")
    first = require_port(start)
    if not separator:
        return first, ""
    last = require_port(end)
    if first >= last:
        raise ValueError("端口跳跃范围无效")
    return first, f"{first}-{last}"


def host_name(value):
    value = value.strip().rstrip(".")
    try:
        ip = ipaddress.ip_address(value)
        if "%" in value:
            raise ValueError("IP 地址不能包含网卡标识")
        return str(ip)
    except ValueError:
        if 0 < len(value) <= 253 and all(HOST_NAME.fullmatch(label) for label in value.split(".")):
            return value.lower()
        raise ValueError("请输入有效的域名或 IP")


def authority(host, ports):
    return f"[{host}]:{ports}" if ":" in host else f"{host}:{ports}"


def dump(data):
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def save(path, data, mode, *, preserve_mode=False):
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as handle:
        tmp = Path(handle.name)
        try:
            if path.exists():
                old = path.stat()
                os.fchown(handle.fileno(), old.st_uid, old.st_gid)
                if preserve_mode:
                    mode = stat.S_IMODE(old.st_mode)
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def run(*args, capture=False):
    return subprocess.run(args, check=True, text=True, capture_output=capture).stdout


def create_certificate(cert, key, name):
    cert.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    if cert.exists() != key.exists():
        raise ValueError(f"证书和私钥不完整：{cert.parent}")
    if cert.is_file() and key.is_file():
        return
    try:
        ipaddress.ip_address(name)
        san = "IP:" + name
    except ValueError:
        san = "DNS:" + name
    with tempfile.TemporaryDirectory(dir=cert.parent) as tmp:
        crt_tmp, key_tmp = Path(tmp) / "cert.pem", Path(tmp) / "key.pem"
        run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-days", "36500", "-subj", f"/CN={name}", "-addext", f"subjectAltName={san}",
            "-keyout", str(key_tmp), "-out", str(crt_tmp))
        save(key, key_tmp.read_text(), 0o600)
        try:
            save(cert, crt_tmp.read_text(), 0o644)
        except OSError:
            key.unlink(missing_ok=True)
            raise


def account_name(suffix):
    if not re.fullmatch(r"[a-zA-Z0-9]+", suffix):
        raise ValueError("用户名后缀须至少包含一个英文字母或数字，且只能使用英文字母或数字")
    return "hysteria2-" + suffix.lower()


def display_name(user):
    prefix, separator, suffix = user.partition("-")
    if separator and prefix.lower() in ("hy2", "hysteria2"):
        return "Hysteria2-" + suffix
    return "Hysteria2-" + user


def new_stats():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return {"listen": f"127.0.0.1:{listener.getsockname()[1]}",
                "secret": secrets.token_urlsafe(32)}


def build_initial(path, number, suffix):
    user = account_name(suffix)
    folder = path.parent
    cert, key = folder / "server.crt", folder / "server.key"
    if not cert.exists() and not key.exists() and (folder / "certs/server.crt").is_file():
        cert, key = folder / "certs/server.crt", folder / "certs/server.key"
    if not cert.exists() and not key.exists() and (folder / "s-hy2-lite/server.crt").is_file():
        cert, key = folder / "s-hy2-lite/server.crt", folder / "s-hy2-lite/server.key"
    create_certificate(cert, key, FIXED_SNI)
    save(path, dump({
        "listen": f":{require_port(number)}",
        "tls": {"cert": str(cert), "key": str(key)},
        "auth": {"type": "userpass", "userpass": {user: secrets.token_urlsafe(24)}},
        "trafficStats": new_stats(),
        "masquerade": {"type": "proxy", "proxy": {"url": "https://cdn.jsdelivr.net/", "rewriteHost": True}},
    }), 0o600)
    print(cert)
    print(key)


def user_token(settings, user):
    replaced = settings.get("user_tokens", {}).get(user)
    if replaced is not None:
        if not re.fullmatch(r"[a-f0-9]{32}", replaced):
            raise ValueError("无效的账号订阅令牌")
        return replaced
    key = bytes.fromhex(settings["user_secret"])
    return hmac.new(key, user.encode(), hashlib.sha256).hexdigest()[:32]


def user_subscription(config_path, settings, user, *, info=None):
    token = user_token(settings, user)
    if info is None:
        info = node_info(config_path, user)
    uri, payload = render(settings["host"], info)
    url = f"{settings['scheme']}://{authority(settings['host'], settings['port'])}/sub/user-{token}.yaml"
    return token, uri, payload, url


def node_credentials(auth, user=None):
    if auth.get("type") == "password":
        password = auth.get("password", "")
    elif auth.get("type", "").lower() == "userpass" and auth.get("userpass"):
        user = next(iter(auth["userpass"])) if user is None else user
        password = auth["userpass"].get(user)
        if not user or ":" in user or not password:
            raise ValueError("用户名或密码无效")
        password = f"{user}:{password}"
    else:
        raise ValueError("订阅支持共享密码或用户名和密码认证")
    if not password:
        raise ValueError("Hysteria 密码为空")

    return password, display_name(user) if user else "Hysteria2 节点"


def node_info(config_path, user=None, *, config=None):
    if config is None:
        config = yaml.load(config_path.read_text(), Loader=yaml.BaseLoader)
    if not isinstance(config, dict):
        raise ValueError("Hysteria 配置为空")
    password, label = node_credentials(config.get("auth") or {}, user)
    listen = config.get("listen") or ":443"
    first, hopping = port_range(listen.rsplit(":", 1)[-1])
    if not hopping:
        state = config_path.parent / "port-hopping.conf"
        if state.is_file():
            legacy = dict(re.findall(r"^(START_PORT|END_PORT|TARGET_PORT)=([0-9]+)$", state.read_text(), re.M))
            if legacy.keys() >= {"START_PORT", "END_PORT", "TARGET_PORT"} and int(legacy["TARGET_PORT"]) == first:
                _, hopping = port_range(f"{legacy['START_PORT']}-{legacy['END_PORT']}")

    acme = config.get("acme") or {}
    tls = config.get("tls") or {}
    sni = next(iter(acme.get("domains") or []), "")
    fingerprint = ""
    insecure = False
    if tls.get("cert"):
        cert = config_path.parent / tls["cert"]
        fields = run("openssl", "x509", "-in", str(cert), "-noout", "-subject", "-issuer",
                     "-nameopt", "RFC2253", "-fingerprint", "-sha256", capture=True).splitlines()
        subject, issuer, pin = (line.split("=", 1)[1].strip() for line in fields[:3])
        ext = run("openssl", "x509", "-in", str(cert), "-noout", "-ext", "subjectAltName", capture=True)
        san_dns = re.search(r"DNS:([A-Za-z0-9.-]+)", ext)
        common_name = re.search(r"(?:^|,)CN=([A-Za-z0-9.-]+)(?:,|$)", subject)
        sni = (san_dns or common_name).group(1) if san_dns or common_name else ""
        insecure = subject == issuer
        if insecure:
            fingerprint = pin.replace(":", "").lower()
    obfs = config.get("obfs") or {}
    mode = obfs.get("type", "")
    if mode and mode != "salamander":
        raise ValueError(f"无法导出当前混淆类型：{mode}")
    obfs_password = (obfs.get(mode) or {}).get("password", "") if mode else ""
    if mode and not obfs_password:
        raise ValueError("Salamander 配置没有密码")
    return first, hopping, password, sni, insecure, fingerprint, obfs_password, label


def render(host, info):
    first, hopping, password, sni, insecure, fingerprint, obfs_password, label = info
    if label in {"Hysteria2", "DIRECT", "REJECT", "直连"}:
        label = "Hysteria2-" + label
    query = {}
    node = {
        "name": label, "type": "hysteria2", "server": host,
        "port": first, "password": password, "alpn": ["h3"],
    }
    if hopping:
        node["ports"] = hopping
    if sni:
        query["sni"] = node["sni"] = sni
    if insecure:
        query["insecure"] = "1"
        node["skip-cert-verify"] = True
    if fingerprint:
        query["pinSHA256"] = node["fingerprint"] = fingerprint
    if obfs_password:
        obfs = {"obfs": "salamander", "obfs-password": obfs_password}
        query.update(obfs)
        node.update(obfs)
    tail = f"?{urlencode(query, quote_via=quote)}" if query else ""
    uri = f"hysteria2://{quote(password, safe='')}@{authority(host, hopping or first)}/{tail}#{quote(label, safe='')}"
    rules = ["DOMAIN-SUFFIX,local,DIRECT"]
    rules.extend(
        f"IP-CIDR{version},{block},DIRECT,no-resolve"
        for version, blocks in (
            ("", ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "127.0.0.0/8", "100.64.0.0/10")),
            ("6", ("::1/128", "fc00::/7", "fe80::/10")),
        )
        for block in blocks
    )
    rules.extend(
        f"DOMAIN-KEYWORD,{domain},Hysteria2"
        for domain in ("youtube", "google", "twitter", "facebook", "instagram", "telegram", "netflix", "github")
    )
    rules.extend(["DOMAIN-SUFFIX,openai.com,Hysteria2", "DOMAIN-SUFFIX,chatgpt.com,Hysteria2"])
    rules.extend(f"DOMAIN-KEYWORD,{name},REJECT" for name in ("ad", "ads", "analytics", "track"))
    rules.extend(["GEOIP,CN,DIRECT", "GEOSITE,CN,DIRECT", "MATCH,Hysteria2"])
    profile = {
        "mode": "rule", "geodata-mode": True,
        "proxies": [node, {"name": "直连", "type": "direct"}],
        "proxy-groups": [{"name": "Hysteria2", "type": "select", "proxies": [label, "直连"]}],
        "rules": rules,
    }
    return uri, dump(profile)


def web_settings(host, scheme, web_port, cert="", key=""):
    previous = STATE / WEB_SETTINGS
    old = json.loads(previous.read_text()) if previous.is_file() else {}
    token = old.get("token", secrets.token_hex(16))
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise ValueError("无效的订阅令牌")
    if scheme == "https":
        if cert == "self":
            # Separate certificate from the HY2 listener, tied to the URL host.
            folder = STATE / "certs" / host.replace(":", "_")
            cert, key = str(folder / "server.crt"), str(folder / "server.key")
            create_certificate(Path(cert), Path(key), host)
        if not all(SAFE_PATH.fullmatch(p) and Path(p).is_file() for p in (cert, key)):
            raise ValueError("请输入可读取的 HTTPS 证书和私钥绝对路径")
    elif scheme != "http":
        raise ValueError("订阅协议须为 http 或 https")
    settings = dict(host=host, scheme=scheme, port=require_port(web_port), cert=cert, key=key, token=token)
    for key in ("user_secret", "user_tokens", "tokenized_default"):
        if key in old:
            settings[key] = old[key]
    return settings


def default_profile(settings):
    if settings.get("tokenized_default"):
        token = settings["token"]
        if not re.fullmatch(r"[a-f0-9]{32}", token):
            raise ValueError("无效的订阅令牌")
        return STATE / f"clash-{token}.yaml"
    return STATE / "clash.yaml"


def publish(config_path, settings, configure_web=False):
    host, port, scheme, token = (settings[key] for key in ("host", "port", "scheme", "token"))
    config = yaml.load(config_path.read_text(), Loader=yaml.BaseLoader)
    info = node_info(config_path, config=config)
    uri, payload = render(host, info)
    profile_path = default_profile(settings)
    url = f"{scheme}://{authority(host, port)}/sub/clash-{token}.yaml"
    auth = config.get("auth") or {}
    if configure_web and "user_secret" not in settings:
        settings["user_secret"] = secrets.token_hex(32)
    profiles = []
    if auth.get("type", "").lower() == "userpass" and "user_secret" in settings:
        for user in auth.get("userpass") or {}:
            password, label = node_credentials(auth, user)
            profiles.append(user_subscription(
                config_path, settings, user, info=(*info[:2], password, *info[3:-1], label),
            ))
    if configure_web:
        name = f"[{host}]" if ":" in host else host
        listener = f"[::]:{port}" if ":" in host else str(port)
        tls = ""
        if scheme == "https":
            listener += " ssl"
            tls = f"    ssl_certificate {settings['cert']};\n    ssl_certificate_key {settings['key']};\n"
        nginx = rf"""server {{
    listen {listener};
    server_name {name};
{tls}    access_log off;
    location = /sub/clash-{token}.yaml {{
        alias {profile_path};
        default_type application/yaml;
        add_header Cache-Control no-store always;
    }}
    location ~ "^/sub/user-([a-f0-9]{{32}})\.yaml$" {{
        alias {STATE}/users/$1.yaml;
        default_type application/yaml;
        add_header Cache-Control no-store always;
    }}
    location / {{ return 404; }}
}}
"""
        previous = WEB_CONFIG.read_text() if WEB_CONFIG.is_file() else None
        save(WEB_CONFIG, nginx, 0o644)
        try:
            run("nginx", "-t")
            run("systemctl", "reload-or-restart", "nginx")
        except (OSError, subprocess.CalledProcessError):
            if previous is None:
                WEB_CONFIG.unlink(missing_ok=True)
            else:
                save(WEB_CONFIG, previous, 0o644)
            raise
        save(STATE / WEB_SETTINGS, json.dumps(settings), 0o600)
    for user_key, _, user_payload, _ in profiles:
        save(STATE / "users" / f"{user_key}.yaml", user_payload, 0o644)
    save(profile_path, payload, 0o644)
    save(STATE / "links.txt", f"Hysteria2 直连  {uri}\nClash 订阅  {url}\n", 0o600)


def main():
    action, *args = sys.argv[1:]
    if action == "host":
        print(host_name(args[0]))
    elif action == "account":
        print(account_name(args[0]))
    elif action == "initial":
        build_initial(Path(args[0]), args[1], args[2])
    elif action == "port":
        path = Path(args[0])
        first, hopping = port_range(args[1])
        number = hopping or first
        raw = path.read_text()
        pos = re.search(r"(?m)^listen:[ \t]*([^#\n]+)", raw)
        if pos:
            value = pos.group(1).strip().strip("'\"")
            bind = value.rpartition(":")[0]
            value_end = pos.start(1) + len(pos.group(1).rstrip())
            raw = raw[:pos.start(1)] + f'"{bind}:{number}"' + raw[value_end:]
        else:
            raw = f'listen: ":{number}"\n' + raw
        save(path, raw, 0o600, preserve_mode=True)
    elif action in ("listen", "listen-spec"):
        config = yaml.load(Path(args[0]).read_text(), Loader=yaml.BaseLoader) or {}
        first, hopping = port_range((config.get("listen") or ":443").rsplit(":", 1)[-1])
        print(hopping if action == "listen-spec" and hopping else first)
    elif action == "web-port":
        print(json.loads((STATE / WEB_SETTINGS).read_text())["port"])
    elif action == "configure":
        config_path, host, scheme, port, *paths = args
        with locked("users.lock"):
            publish(Path(config_path), web_settings(host_name(host), scheme, port, *paths), True)
    elif action == "refresh":
        with locked("users.lock"):
            publish(Path(args[0]), json.loads((STATE / WEB_SETTINGS).read_text()))
    else:
        raise ValueError("无效的订阅操作")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(f"订阅配置失败：{error.cmd[0]} 退出码 {error.returncode}")
    except (OSError, TypeError, KeyError, ValueError, yaml.YAMLError) as error:
        if isinstance(error, yaml.YAMLError):
            sys.exit("订阅配置失败：Hysteria YAML 无法解析")
        sys.exit(f"订阅配置失败：{error}")
