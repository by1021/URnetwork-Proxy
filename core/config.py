#!/usr/bin/env python3
import ipaddress
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit
from .storage import atomic_json

BASE_DIR = Path(__file__).resolve().parent.parent
# Mount the parent directory: atomic saves replace the config file's inode.
CONFIG_FILE = Path(os.environ.get("URNETWORK_CONFIG_FILE") or BASE_DIR / "config.json").expanduser()
EXAMPLE_CONFIG_FILE = BASE_DIR / "config.example.json"

DEFAULT_CONFIG = {
    "api_key": "",          # 官方长期 API Key (urn_...)，推荐首选
    "jwt_token": "",        # 浏览器端提取的 byJwt 或临时 JWT
    "seedphrase": "",       # 24 位助记词
    "auth_code": "",
    "email": "",            # 独立注册的邮箱账号 (若支持密码登录)
    "password": "",         # 账户独立密码
    "api_base_url": "https://api.bringyour.com",
    "ur_base_url": "https://ur.io",
    "default_mode": "best",
    "default_country": "US",
    "timeout_seconds": 15,
    "web_host": "127.0.0.1",
    "web_port": 8777,
    "web_username": "admin",
    "web_password": "admin",
    "allowed_hosts": [],
    "tls_cert_file": "",
    "tls_key_file": "",
    "ipinfo_token": "",
    "account_seedphrases": "",
    "account_passwords": "",
}

CREDENTIAL_FIELDS = ("api_key", "jwt_token", "seedphrase", "auth_code", "email", "password")
SECRET_FIELDS = (*CREDENTIAL_FIELDS, "web_password", "ipinfo_token")
KEEP_SECRET = "__KEEP_EXISTING__"
MAX_CONFIG_BYTES = 65536


class ConfigError(ValueError):
    """Only controlled messages; never echo config contents or parser excerpts."""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError("配置中存在重复字段，请删除重复键")
        result[key] = value
    return result


def parse_config(text, *, max_bytes=MAX_CONFIG_BYTES, allow_comments=True):
    if not isinstance(text, str):
        raise ConfigError("配置源码须为文本，且不超过 64 KiB")
    try:
        if len(text.encode("utf-8")) > max_bytes:
            raise ConfigError("配置源码超过大小限制")
        cfg = json.loads(_strip_json_comments(text) if allow_comments else text, object_pairs_hook=_unique_object,
                         parse_constant=lambda value: (_ for _ in ()).throw(ConfigError("配置包含非有限数值")))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"JSONC 格式错误：第 {exc.lineno} 行，第 {exc.colno} 列") from None
    except (RecursionError, UnicodeError):
        raise ConfigError("配置嵌套过深或文本编码无效") from None
    if not isinstance(cfg, dict):
        raise ConfigError("配置最外层须为 JSON 对象")
    return cfg


POOL_FIELDS = ('account_seedphrases', 'account_passwords')


def pool_credentials(config):
    """Return normalized credentials; errors contain row numbers, never input values."""
    rows = []
    seen = set()
    for field in POOL_FIELDS:
        text = config.get(field, '')
        if not isinstance(text, str) or len(text) > MAX_CONFIG_BYTES:
            raise ConfigError(f'{field} 须为多行文本')
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            if field == 'account_seedphrases':
                value = ' '.join(line.split())
                row = {'seedphrase': value}
            else:
                email, sep, password = line.partition('&')
                email = email.strip()
                if not sep or not email or not password.strip():
                    raise ConfigError(f'账号密码第 {number} 行须为 账号&密码')
                value = email.casefold()
                row = {'email': email, 'password': password}
            if any(len(v) > 8192 or v.strip() == KEEP_SECRET or any(ord(ch) < 32 or ord(ch) == 127 for ch in v)
                   for v in row.values()):
                raise ConfigError(f'{field} 第 {number} 行凭据格式无效或过长')
            if (field, value) in seen:
                raise ConfigError(f'{field} 第 {number} 行账号重复')
            seen.add((field, value))
            rows.append(row)
    if len(rows) > 20:
        raise ConfigError('账号池最多配置 20 个账号')
    return rows


def pool_view(config):
    """Project legacy array configs into the multiline editor without exposing obsolete secrets."""
    result = dict(config)
    old = result.pop('accounts', [])
    old = [r for r in old if isinstance(r, dict)] if isinstance(old, list) else []
    for key in POOL_FIELDS:
        result.setdefault(key, '')
    if not any(result.get(key) for key in POOL_FIELDS):
        result['account_seedphrases'] = '\n'.join(r['seedphrase'] for r in old if isinstance(r.get('seedphrase'), str) and r['seedphrase'])
        result['account_passwords'] = '\n'.join(f"{r['email']}&{r['password']}" for r in old if isinstance(r.get('email'), str) and r['email'] and isinstance(r.get('password'), str))
    return result


def validate_config(cfg):
    if not isinstance(cfg, dict):
        raise ConfigError("配置最外层须为 JSON 对象")
    result = {**DEFAULT_CONFIG, **cfg}
    for key in CREDENTIAL_FIELDS:
        if not isinstance(result[key], str) or len(result[key]) > 8192:
            raise ConfigError(f"{key} 须为不超过 8192 字符的文本")
    rows = result.get('accounts', [])
    if not isinstance(rows, list) or len(rows) > 20:
        raise ConfigError('accounts 须为最多 20 项的数组')
    accounts, ids, credentials = [], set(), set()
    for row in rows:
        if not isinstance(row, dict) or set(row) - {'id', 'name', *CREDENTIAL_FIELDS}:
            raise ConfigError('账号只接受 id、name 和认证字段')
        key = row.get('id')
        if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', key) or key in ids:
            raise ConfigError('账号 id 须唯一且为 1–40 位字母、数字、下划线或连字符')
        name = row.get('name', key)
        if not isinstance(name, str) or not name.strip() or len(name) > 64 or any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise ConfigError('账号名称须为 1–64 字符的非空文本，不含控制字符')
        values = {k: row.get(k, '') for k in CREDENTIAL_FIELDS}
        if any(not isinstance(v, str) or len(v) > 8192 or v.strip() == KEEP_SECRET for v in values.values()):
            raise ConfigError('账号凭据格式无效或过长')
        values = {k: v.strip() for k, v in values.items() if v.strip()}
        if ('email' in values) != ('password' in values) or len(set(values) - {'password'}) != 1:
            raise ConfigError('每个账号须填写一种认证方式，邮箱和密码须同时填写')
        identity = tuple(values.items())
        if identity in credentials:
            raise ConfigError('账号凭据重复')
        ids.add(key)
        credentials.add(identity)
        accounts.append(dict(id=key, name=name.strip(), **values))
    if 'accounts' in cfg:
        result['accounts'] = accounts  # Only read the old shape for migration.
    for field in POOL_FIELDS:
        text = result[field]
        if not isinstance(text, str):
            raise ConfigError(f'{field} 须为多行文本')
        result[field] = text.replace('\r\n', '\n').replace('\r', '\n')
    pool_credentials(pool_view(result))
    for key in SECRET_FIELDS:
        if result.get(key) == KEEP_SECRET:
            raise ConfigError(f"配置字段 {key} 包含占位符 {KEEP_SECRET}，请在 config.json 中填入真实凭据或留空，不要保留占位符文本")
    for key, maximum in (("web_username", 128), ("web_password", 1024)):
        value = result[key]
        if (not isinstance(value, str) or not value.strip() or len(value) > maximum
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ConfigError(f"{key} 须为 1–{maximum} 字符的非空文本，不含控制字符")
    for key in ("api_base_url", "ur_base_url"):
        value = result[key]
        try:
            if not isinstance(value, str) or len(value) > 2048 or re.search(r"[\s\x00-\x1f\x7f]", value):
                raise ValueError
            url = urlsplit(value)
            if (url.scheme not in ("http", "https") or not url.hostname or
                    url.username is not None or url.password is not None or url.query or url.fragment or
                    (url.port is not None and not 1 <= url.port <= 65535)):
                raise ValueError
        except ValueError:
            raise ConfigError(f"{key} 须为完整 HTTP(S) 地址，不含凭据、查询参数或片段") from None
    web_host = result.get("web_host", "127.0.0.1")
    if not isinstance(web_host, str) or not web_host.strip():
        raise ConfigError("web_host 须为 IP 地址文本（如 127.0.0.1、0.0.0.0 或 ::）")
    web_host = web_host.strip()
    clean_host = web_host.strip("[]")
    if clean_host not in ("localhost", "dual", "all"):
        try:
            ipaddress.ip_address(clean_host)
        except ValueError:
            raise ConfigError("web_host 须为有效 IP 地址（如 127.0.0.1、0.0.0.0、::）或 localhost")
    result["web_host"] = web_host

    allowed_hosts = result.get("allowed_hosts", [])
    if allowed_hosts is not None:
        if not isinstance(allowed_hosts, list) or not all(isinstance(h, str) for h in allowed_hosts):
            raise ConfigError("allowed_hosts 须为字符串数组")
    result["allowed_hosts"] = allowed_hosts

    for key in ("tls_cert_file", "tls_key_file"):
        val = result.get(key, "")
        if not isinstance(val, str) or len(val) > 1024:
            raise ConfigError(f"{key} 须为不超过 1024 字符的路径文本")
        result[key] = val
    if bool(result["tls_cert_file"]) != bool(result["tls_key_file"]):
        raise ConfigError("tls_cert_file 与 tls_key_file 须同时填写或同时留空")

    for key, minimum, maximum in (("timeout_seconds", 1, 300), ("web_port", 1, 65535)):
        if type(result[key]) is not int or not minimum <= result[key] <= maximum:
            raise ConfigError(f"{key} 须为 {minimum}–{maximum} 之间的整数")
    if result["default_mode"] not in ("best", "country", "region", "city"):
        raise ConfigError("default_mode 须为 best、country、region 或 city")
    ipinfo_token = result.get("ipinfo_token", "")
    if not isinstance(ipinfo_token, str) or len(ipinfo_token) > 256:
        raise ConfigError("ipinfo_token 须为不超过 256 字符的文本")
    result["ipinfo_token"] = ipinfo_token.strip()

    country = result["default_country"]
    if not isinstance(country, str) or not re.fullmatch(r"[A-Za-z]{2}", country):
        raise ConfigError("default_country 须为两个英文字母的国家代码")
    result["default_country"] = country.upper()
    try:
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise ConfigError("配置须为有效、有限嵌套的 JSON 数据") from None
    if len(encoded) > MAX_CONFIG_BYTES:
        raise ConfigError("配置不超过 64 KiB")
    return result

def _strip_json_comments(text: str) -> str:
    """String-aware JSONC cleanup; keep line/column offsets and literal ',}' intact."""
    chars = list(text.lstrip("\ufeff"))
    quoted, escaped, index = False, False, 0
    while index < len(chars):
        char = chars[index]
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char == "/" and index + 1 < len(chars) and chars[index + 1] in ("/", "*"):
            block = chars[index + 1] == "*"
            end = index + 2
            if block:
                while end + 1 < len(chars) and chars[end:end + 2] != ["*", "/"]:
                    end += 1
                if end + 1 >= len(chars):
                    raise ConfigError("JSONC 块注释未闭合")
                end += 2
            else:
                while end < len(chars) and chars[end] not in "\r\n":
                    end += 1
            for pos in range(index, end):
                if chars[pos] not in "\r\n":
                    chars[pos] = " "
            index = end - 1
        index += 1
    quoted, escaped = False, False
    for index, char in enumerate(chars):
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char == ",":
            end = index + 1
            while end < len(chars) and chars[end].isspace():
                end += 1
            if end < len(chars) and chars[end] in "}]":
                chars[index] = " "
    return "".join(chars)

def load_config(*, strict=False):
    """加载配置文件，若 config.json 不存在则自动从 config.example.json 拷贝生成，支持 JSONC 注释"""
    target = CONFIG_FILE
    if not target.exists():
        if EXAMPLE_CONFIG_FILE.exists():
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                import shutil
                shutil.copyfile(EXAMPLE_CONFIG_FILE, target)
                if os.name == "posix":
                    try:
                        os.chmod(target, 0o600)
                    except OSError:
                        pass
            except Exception:
                target = EXAMPLE_CONFIG_FILE
        else:
            save_config(DEFAULT_CONFIG)
            return DEFAULT_CONFIG.copy()
    try:
        with open(target, "r", encoding="utf-8") as f:
            raw_text = f.read()
            cfg = parse_config(raw_text)
            merged = DEFAULT_CONFIG.copy()
            merged.update(cfg)
            return validate_config(merged) if strict else merged
    except Exception as e:
        if strict:
            raise ConfigError("管理配置读取或校验失败，请修复 config.json 后重新启动；未启用默认账号") from None
        print(f"[!] 读取配置文件失败: {e}，使用默认配置。")
        return DEFAULT_CONFIG.copy()

def save_config(cfg):
    """保存配置到 config.json"""
    atomic_json(CONFIG_FILE, cfg)
