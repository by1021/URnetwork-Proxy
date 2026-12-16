"""Loop-confined multi-gateway lifecycle management (Python 3.10+).

All public methods except ``events`` are async. Validation/not-found/storage
errors raise ValueError/KeyError/OSError; operational failures return a gateway
snapshot with a sanitized ``last_error``. Local relay credentials are memory-only.
The state file contains configuration and an ownership journal, never upstreams.
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
import ipaddress
import inspect
import json
import math
import os
from pathlib import Path
import random
import re
import tempfile
import time
from typing import Any, Awaitable, Callable
import uuid

from .protocol import upstream_protocols
from .tls_helper import TLSConfigurationError


DRAIN_SECONDS = 30.0
BACKOFF_MIN = 5.0
BACKOFF_MAX = 300.0
HOURLY_CREATES = 120
MAX_ORPHAN_OWNED = 20
CAPABILITY_TTL = 60.0
REPAIR_GRACE_SECONDS = 150.0
PROBE_TIMEOUT = 35.0
EVENT_LIMIT = 1000
_STALE_ACCOUNT = object()
CONFIG_DEFAULTS = {
    "name": "Gateway", "host": "127.0.0.1", "port": 31000, "mode": "best",
    "country_code": "", "location_id": None, "enabled": False,
    "auto_heal": True, "interval": 30, "failures_before_rotate": 3,
    "residential_only": True,
    "pool_size": 3, "location_name": "", "region": "", "city": "", "region_location_id": "",
}


async def probe_control() -> bool:
    """Late binding permits integration with the parent's checker implementation."""
    from core.checker import probe_control as control
    return await control()


async def _default_probe(upstream: dict[str, Any]) -> dict[str, Any]:
    from core.checker import probe_upstream
    return await probe_upstream(upstream)


def _default_relay(*args: Any, **kwargs: Any) -> Any:
    from core.multiplexer import MixedProxyServer
    return MixedProxyServer(*args, **kwargs)


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _delay(attempts: int) -> float:
    ceiling = min(BACKOFF_MAX, BACKOFF_MIN * 2 ** min(attempts, 6))
    return random.uniform(max(BACKOFF_MIN, ceiling / 2), ceiling)


def _http_status(error: Exception) -> int:
    status = getattr(error, "status", None)
    return status if type(status) is int and 100 <= status <= 599 else 0


def _error_code(prefix: str, error: Exception) -> str:
    status = _http_status(error)
    return f"{prefix}_http_{status}" if status else prefix


class GatewayValidationError(ValueError):
    """Public, input-free validation message and field identifier."""
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


def _validate(data: dict[str, Any], base: dict[str, Any] | None = None) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) - (set(CONFIG_DEFAULTS) | {"username", "password"}):
        raise GatewayValidationError("configuration", "网关配置包含不支持的字段")
    cfg = dict(CONFIG_DEFAULTS if base is None else base)
    cfg.update(data)
    cfg.setdefault("username", "")
    cfg.setdefault("password", "")
    for key in ("name", "host", "country_code", "mode", "username", "password",
                "location_name", "region", "city", "region_location_id"):
        if not isinstance(cfg.get(key, ""), str):
            raise GatewayValidationError(key, f"{key} 必须是文本")
    if not cfg["name"].strip() or len(cfg["name"]) > 128:
        raise GatewayValidationError("name", "网关名称须为 1–128 个字符")
    raw_host = cfg["host"].strip()
    clean_host = "127.0.0.1" if raw_host == "localhost" else raw_host
    if clean_host.startswith("[") and clean_host.endswith("]"):
        clean_host = clean_host[1:-1]
    if clean_host in ("::", "0.0.0.0", "", "dual", "all"):
        cfg["host"] = "::"
    else:
        try:
            address = ipaddress.ip_address(clean_host)
        except ValueError:
            raise GatewayValidationError("host", "监听地址须为回环 IP、0.0.0.0 或 ::") from None
        if not address.is_loopback or "%" in clean_host:
            raise GatewayValidationError("host", "监听地址须为回环 IP、0.0.0.0 或 ::")
        cfg["host"] = str(address)
    for key, minimum, maximum in (("port", 1, 65535), ("interval", 5, 3600),
                                  ("failures_before_rotate", 1, 100), ("pool_size", 1, 20)):
        if type(cfg[key]) is not int or not minimum <= cfg[key] <= maximum:
            label = {"port": "端口", "interval": "检测间隔（秒）", "failures_before_rotate": "连续失败阈值",
                     "pool_size": "代理池大小"}[key]
            raise GatewayValidationError(key, f"{label}须为 {minimum}–{maximum} 的整数")
    for key in ("enabled", "auto_heal", "residential_only"):
        if type(cfg[key]) is not bool:
            raise GatewayValidationError(key, f"{key} 必须是布尔值")
    cfg["country_code"] = cfg["country_code"].strip().upper()
    if cfg["mode"] not in ("best", "country", "region", "city"):
        raise GatewayValidationError("mode", "出口模式须为自动选择、国家、地区或城市")
    if cfg["mode"] != "best":
        if not re.fullmatch(r"[A-Z]{2}", cfg["country_code"]):
            raise GatewayValidationError("country_code", "指定国家须提供两位国家代码")
        if not isinstance(cfg["location_id"], str) or not cfg["location_id"].strip():
            raise GatewayValidationError("location_id", "请选择国家 / 地区，位置标识不能为空")
    else:
        cfg["country_code"], cfg["location_id"] = "", None
        for key in ("location_name", "region", "city", "region_location_id"):
            cfg[key] = ""
    for key in ("location_name", "region", "city", "region_location_id"):
        cfg[key] = cfg[key].strip()
        if len(cfg[key]) > 256:
            raise GatewayValidationError(key, "位置信息长度超出限制")
    if cfg["location_id"] is not None and len(cfg["location_id"]) > 256:
        raise GatewayValidationError("location_id", "国家位置标识长度超出限制")
    if bool(cfg.get("username")) != bool(cfg.get("password")):
        field = "username" if cfg.get("username") else "password"
        raise GatewayValidationError(field, "代理用户名与密码须同时填写或同时留空")
    if any(len(cfg.get(key, "").encode("utf-8")) > 255 for key in ("username", "password")):
        raise GatewayValidationError("username", "代理用户名和密码各须不超过 255 字节")
    return cfg


@dataclass
class _Member:
    upstream: dict[str, Any]
    result: dict[str, Any]
    state: str = "ready"
    failures: int = 0
    last_check: str = field(default_factory=_timestamp)
    error: str = ""
    failed_at: float = 0.0
    next_repair: float = 0.0


@dataclass
class _Gateway:
    id: str
    config: dict[str, Any]
    created_at: str = field(default_factory=_timestamp)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    upstream: dict[str, Any] | None = None
    members: dict[str, _Member] = field(default_factory=dict)
    check_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    bind_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    filler: asyncio.Task[Any] | None = None
    pool_error: str = ""
    probe_errors: dict[str, str] = field(default_factory=dict)
    exit_city: str = ""
    exit_region: str = ""
    relay: Any = None
    auth_missing: bool = False
    status: str = "stopped"
    exit_ip: str = ""
    exit_country_code: str = ""
    country_source: str = ""
    latency_ms: float = 0.0
    last_check: str | None = None
    failures: int = 0
    rotations: int = 0
    last_error: str = ""
    isp: str = ""
    is_residential: bool = False
    generation: int = 0
    revision: int = 0
    wanted: bool = False
    deleting: bool = False
    attempts: int = 0
    next_create: float = 0.0
    next_check: float = 0.0
    creates: deque[float] = field(default_factory=deque)
    maintenance: asyncio.Task[Any] | None = None


@dataclass
class _Owned:
    gateway_id: str
    due: float | None = None  # None = active; number = cleanup/drain deadline
    attempts: int = 0


class GatewayManager:
    def __init__(self, client: Any, state_path: str | os.PathLike[str], *,
                 probe: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
                 relay_factory: Callable[..., Any] | None = None,
                 tls_config: dict[str, Any] | None = None) -> None:
        self.client = client
        self.pool_owner_cleanup = None
        self.pool_owner_prune = None
        self.state_path = Path(state_path)
        self._probe = probe or _default_probe
        self._relay_factory = relay_factory or (lambda *a, **kw: _default_relay(
            *a, **kw, tls_config={"state_dir": self.state_path.parent, **(tls_config or {})}))
        self._gateways: dict[str, _Gateway] = {}
        self._owned: dict[str, _Owned] = {}
        self._reservations: dict[tuple[str, int], str] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=EVENT_LIMIT)
        self._event_id = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._initialized = False
        self._restored = False
        self._closing = False
        self._init_lock = asyncio.Lock()
        self._create_lock = asyncio.Lock()
        self._cleanup_lock = asyncio.Lock()
        self._control_lock = asyncio.Lock()
        self._capability_lock = asyncio.Lock()
        self._global_attempts = 0
        self._inflight_creates = 0
        self._global_next_create = 0.0
        self._rejection_version = 0
        self._account_creates: deque[float] = deque()
        self._capabilities: dict[str, Any] = {"active_limit": None, "creates_per_minute": 5, "known": False}
        self._capability_source: tuple[Any, int] | None = None
        self._capability_generation = 0
        self._capability_due = 0.0
        self._external_owned: int | None = None
        self._offline = False
        self._control_due = 0.0
        self._control_attempts = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        self._cleanup_worker: asyncio.Task[Any] | None = None
        self._worker: asyncio.Task[Any] | None = None
        self._close_task: asyncio.Task[Any] | None = None
        self._shutdown = asyncio.Event()

    @property
    def has_owned_clients(self) -> bool:
        """Credential guard: active/draining/pending IDs or an in-flight allocation."""
        return bool(self._owned or self._inflight_creates)

    def reconcile_hosted_inventory(self, inventories):
        """Caller holds the create and cleanup locks; inventories are keyed by owner."""
        self.invalidate_proxy_capabilities()
        missing = {}
        for cid, item in self._owned.items():
            parts = cid.split('.', 2)
            owner, remote_id = (parts[1], parts[2]) if len(parts) == 3 and parts[0] == 'pool' else ('', cid)
            if owner in inventories and remote_id not in inventories[owner]:
                missing[cid] = item
        if missing:
            for cid in missing:
                del self._owned[cid]
            try:
                self._persist()
            except OSError:
                self._owned.update(missing)
                raise
        # Stop may have already reclaimed every ID before the inventory read.
        pending = {item.gateway_id for item in self._owned.values()}
        for g in self._gateways.values():
            if g.last_error == 'owned_cleanup_pending' and g.id not in pending:
                g.last_error = ''

    def replace_pool(self, client):
        """Called on the owning loop under the create lock after config persistence."""
        self.client = client
        self.invalidate_proxy_capabilities()
        self._account_creates.clear()
        self._global_attempts, self._global_next_create = 0, 0.0
        self._rejection_version += 1
        keys = getattr(client, 'clients', {})
        for g in self._gateways.values():
            for cid in list(g.members):
                owner = cid.split('.', 2)[1] if cid.startswith('pool.') and cid.count('.') >= 2 else ''
                if (owner and owner not in keys) or (not owner and getattr(client, 'is_account_pool', False)):
                    self._retire(g, cid, immediate=True)
            if g.wanted and not g.deleting:
                if g.upstream is None and not self._activate_backup(g):
                    self._failure(g, 'creation_backoff', 'degraded')
                g.attempts, g.next_create = 0, 0.0
                if not g.auth_missing:
                    self._ensure_fill(g, g.generation, force=True)

    def _eligible_candidate(self, client_id):
        if not client_id.startswith('pool.') or client_id.count('.') < 2:
            return not getattr(self.client, 'is_account_pool', False)
        return client_id.split('.', 2)[1] in getattr(self.client, 'clients', {})

    @staticmethod
    def _clock() -> float:
        return time.monotonic()

    def _assert_loop(self, *, ready: bool = True) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        if self._loop is not loop:
            raise RuntimeError("GatewayManager must stay on its owning asyncio loop")
        if ready and (not self._initialized or self._closing):
            raise RuntimeError("GatewayManager is not open")

    def _event(self, gateway_id: str, level: str, message: str, *, probe_errors=None) -> None:
        self._event_id += 1
        event = dict(id=self._event_id, time=_timestamp(), gateway_id=gateway_id, level=level, message=message)
        if probe_errors:
            event["probe_errors"] = dict(probe_errors)
        self._events.append(event)

    def events(self, after: int = 0) -> list[dict[str, Any]]:
        """Return copies of the last 1000 events; call on the manager's loop."""
        if type(after) is not int or after < 0:
            raise ValueError("after must be a nonnegative integer")
        return [dict(event, probe_errors=dict(event["probe_errors"])) if "probe_errors" in event else dict(event)
                for event in self._events if event["id"] > after]

    def _snapshot(self, g: _Gateway) -> dict[str, Any]:
        result = {key: g.config[key] for key in CONFIG_DEFAULTS}
        result.update(id=g.id, created_at=g.created_at, status=g.status, exit_ip=g.exit_ip,
                      exit_country_code=g.exit_country_code, country_source=g.country_source,
                      latency_ms=g.latency_ms, last_check=g.last_check, failures=g.failures,
                      rotations=g.rotations, last_error=g.last_error,
                      isp=getattr(g, "isp", ""),
                      is_residential=getattr(g, "is_residential", False),
                      connections=int(g.relay.connections) if g.relay else 0,
                      username=g.config.get("username", ""),
                      password=g.config.get("password", ""))
        ready = sum(member.state == "ready" for member in g.members.values())
        target = self._pool_target(g)
        next_create = max(g.next_create, self._global_next_create) - self._clock()
        retry_at = (datetime.fromtimestamp(round(time.time() + next_create), timezone.utc).isoformat()
                    if g.wanted and ready < target and next_create > 0 else None)
        # Local HTTPS and SOCKS5 can both use a verified upstream HTTP leg.
        offered = {key for upstream in self._ordered_upstreams(g) for key in upstream_protocols(upstream)} if g.relay else set()
        local_protocols = (["http", "https"] if "http" in offered else []) + (["socks5"] if offered & {"socks", "http"} else [])
        active_id = g.upstream.get("client_id", "") if g.upstream else ""
        rows = [dict(client_id=cid, status="active" if cid == active_id and member.state == "ready" else member.state,
                     exit_ip=member.result.get("exit_ip", ""), latency_ms=member.result.get("latency_ms", 0),
                     last_check=member.last_check, last_error=member.error,
                     country_code=member.result.get("country_code", ""),
                     city=member.result.get("city", ""), region=member.result.get("region", ""))
                for cid, member in g.members.items()]
        rows.extend(dict(client_id=cid, status="draining", last_error="owned_cleanup_pending" if item.attempts else "")
                    for cid, item in self._owned.items() if item.gateway_id == g.id and cid not in g.members)
        if getattr(self.client, "is_account_pool", False):
            for row in rows:
                row["account_id"] = self.client.account_id(row["client_id"])
        result.update(pool_ready=ready, pool_target=target,
                      pool_total=sum(item.gateway_id == g.id for item in self._owned.values()),
                      pool_status="stopped" if not g.wanted else "depleted" if not ready else
                                  "depleted" if g.relay is None else
                                  "ready" if ready >= target else "filling",
                      pool_error=g.pool_error, active_client_id=active_id, upstreams=rows,
                      account_proxy_limit=self._quota_limit(), account_proxy_used=self._account_proxy_used(),
                      account_external_proxies=self._external_owned if self._account_proxy_used() is not None else None,
                      next_create_at=retry_at, supported_protocols=local_protocols, probe_errors=dict(g.probe_errors),
                      exit_city=g.exit_city, exit_region=g.exit_region)
        return result

    def _get(self, gateway_id: str) -> _Gateway:
        self._assert_loop()
        g = self._gateways[gateway_id]
        if g.deleting:
            raise KeyError(gateway_id)
        return g

    def _spawn(self, coroutine: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)

        def finished(done: asyncio.Task[Any]) -> None:
            self._tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:
                self._event("", "error", "operation_failed")

        task.add_done_callback(finished)
        return task

    async def _finish(self, coroutine: Awaitable[Any]) -> Any:
        # Cancelling an HTTP request must not orphan an in-flight to_thread create.
        return await asyncio.shield(self._spawn(coroutine))

    def _persist(self) -> None:
        state = dict(version=1, gateways=[dict(
            id=g.id, created_at=g.created_at,
            auth_required=bool(g.auth_missing or g.config.get("username")),
            **{key: g.config[key] for key in CONFIG_DEFAULTS}) for g in self._gateways.values()],
            owned=[dict(client_id=cid, gateway_id=item.gateway_id)
                   for cid, item in self._owned.items()])
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{self.state_path.name}.",
                                         dir=self.state_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(state, output, ensure_ascii=False, allow_nan=False)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.state_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if (not isinstance(state, dict) or state.get("version") != 1
                    or not isinstance(state.get("gateways"), list)
                    or not isinstance(state.get("owned"), list)):
                raise ValueError("invalid state schema")
            gateways, owned, endpoints = {}, {}, set()
            for item in state["gateways"]:
                cfg = _validate({key: item.get(key, CONFIG_DEFAULTS[key]) for key in CONFIG_DEFAULTS})
                gid, created = item["id"], item["created_at"]
                if not isinstance(gid, str) or not gid or not isinstance(created, str):
                    raise ValueError("invalid gateway metadata")
                endpoint = (cfg["host"], cfg["port"])
                if gid in gateways or endpoint in endpoints:
                    raise ValueError("duplicate gateway in state")
                if type(item.get("auth_required", False)) is not bool:
                    raise ValueError("invalid authentication requirement")
                gateways[gid] = _Gateway(gid, cfg, created, wanted=cfg["enabled"],
                                         auth_missing=item.get("auth_required", False))
                endpoints.add(endpoint)
            for item in state["owned"]:
                cid, gid = item["client_id"], item["gateway_id"]
                if not self._valid_client_id(cid) or not isinstance(gid, str) or cid in owned:
                    raise ValueError("invalid ownership journal")
                owned[cid] = _Owned(gid, due=0.0)
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError("invalid gateway state file") from None
        self._gateways, self._owned = gateways, owned

    async def initialize(self) -> dict[str, Any]:
        self._assert_loop(ready=False)
        return await self._finish(self._initialize())

    async def _initialize(self) -> dict[str, Any]:
        async with self._init_lock:
            if self._closing:
                raise RuntimeError("GatewayManager is closed; create a new instance")
            if self._restored:
                return dict(initialized=True, gateways=len(self._gateways))
            if not self._initialized:
                self._load()
                self._initialized = True
            try:
                await self._restore()
                self._restored = True
            finally:
                if self._worker is None and not self._closing:
                    self._worker = asyncio.create_task(self._maintain())
            return dict(initialized=True, gateways=len(self._gateways))

    async def _restore(self) -> None:
        await self._cleanup_due()
        for g in self._gateways.values():
            if g.wanted and not self._closing:
                async with g.lock:
                    await self._start(g, g.generation)

    async def list_gateways(self) -> list[dict[str, Any]]:
        self._assert_loop()
        return [self._snapshot(g) for g in self._gateways.values() if not g.deleting]

    def _reserve(self, config: dict[str, Any], gateway_id: str) -> tuple[str, int]:
        endpoint = (config["host"], config["port"])
        port = config["port"]
        wildcards = ("::", "", "dual", "all")
        is_wildcard = config["host"] in wildcards
        if any(g.id != gateway_id and not g.deleting and (
            (g.config["host"], g.config["port"]) == endpoint
            or (port == g.config["port"] and (is_wildcard or g.config["host"] in wildcards))
        ) for g in self._gateways.values()):
            raise GatewayValidationError("port", "端口已被其他网关占用（包含已停止的网关），请选择其他端口")
        if self._reservations.get(endpoint, gateway_id) != gateway_id:
            raise GatewayValidationError("port", "端口正在被其他网关占用，请选择其他端口")
        if is_wildcard and any(p == port and gid != gateway_id for (h, p), gid in self._reservations.items()):
            raise GatewayValidationError("port", "端口正在被其他网关占用，请选择其他端口")
        self._reservations[endpoint] = gateway_id
        return endpoint

    async def create_gateway(self, data: dict[str, Any]) -> dict[str, Any]:
        self._assert_loop()
        cfg = _validate(data)
        g = _Gateway(uuid.uuid4().hex, cfg, wanted=cfg["enabled"])
        endpoint = self._reserve(cfg, g.id)
        try:
            self._gateways[g.id] = g
            try:
                self._persist()
            except OSError:
                del self._gateways[g.id]
                raise
        finally:
            self._reservations.pop(endpoint, None)
        self._event(g.id, "info", "created")
        if cfg["enabled"]:
            return await self.start_gateway(g.id)
        return self._snapshot(g)

    async def start_gateway(self, gateway_id: str) -> dict[str, Any]:
        g = self._get(gateway_id)
        return await self._finish(self._start_locked(g, g.generation))

    async def _start_locked(self, g: _Gateway, generation: int) -> dict[str, Any]:
        async with g.lock:
            if g.generation != generation or g.deleting or self._closing:
                return self._snapshot(g)
            old_enabled = g.config["enabled"]
            g.config["enabled"] = True
            try:
                self._persist()
            except OSError:
                g.config["enabled"] = old_enabled
                raise
            g.wanted = True
            await self._start(g, generation)
            return self._snapshot(g)

    def _alive(self, g: _Gateway, generation: int) -> bool:
        return (g.wanted and not g.deleting and not self._closing
                and generation == g.generation)

    def _make_relay(self, g: _Gateway, cfg: dict[str, Any]) -> Any:
        # A pre-bound replacement must not publish the old country's upstream.
        try:
            relay = self._relay_factory(cfg["host"], cfg["port"],
                                       lambda: g.upstream if g.relay is relay else None,
                                       username=cfg.get("username", ""),
                                       password=cfg.get("password", ""),
                                       timeout=25,
                                       on_result=lambda ok: self._on_result(g, ok),
                                       get_candidates=lambda: self._ordered_upstreams(g) if g.relay is relay else [],
                                       on_upstream_result=lambda cid, ok, reason, epoch: self._on_upstream_result(g, cid, ok, reason, epoch))
        except TypeError:
            relay = self._relay_factory(cfg["host"], cfg["port"],
                                       lambda: g.upstream if g.relay is relay else None,
                                       username=cfg.get("username", ""),
                                       password=cfg.get("password", ""),
                                       on_result=lambda ok: self._on_result(g, ok))
        return relay

    async def _bind(self, g: _Gateway, cfg: dict[str, Any]) -> Any:
        relay = self._make_relay(g, cfg)
        try:
            await relay.start()
        except Exception:
            await relay.close()
            raise
        return relay

    async def _ensure_listener(self, g: _Gateway, generation: int) -> bool:
        """Serialize local binds only; remote creation never owns this lock."""
        async with g.bind_lock:
            if not self._alive(g, generation):
                return False
            if g.auth_missing:
                self._failure(g, "local_credentials_required", "error")
                return False
            if g.relay is not None:
                return True
            cfg = dict(g.config)
            try:
                relay = await self._bind(g, cfg)
            except TLSConfigurationError:
                if self._alive(g, generation):
                    self._failure(g, "local_tls_failed", "error")
                return False
            except Exception:
                if self._alive(g, generation):
                    self._failure(g, "local_bind_failed", "error")
                return False
            listener_keys = ("host", "port", "username", "password")
            if (not self._alive(g, generation) or g.auth_missing
                    or any(cfg.get(key) != g.config.get(key) for key in listener_keys)):
                await relay.close()
                return False
            g.relay = relay
            return True

    async def _start(self, g: _Gateway, generation: int) -> None:
        if not await self._ensure_listener(g, generation):
            g.next_check = self._clock() + g.config["interval"]
            return
        if self._activate_backup(g):
            return
        g.status = "starting"
        try:
            await self._rotate(g, generation)
        except OSError:
            self._failure(g, "state_write_failed", "error")
            raise
        finally:
            async with g.bind_lock:
                if g.upstream is None and g.relay is not None:
                    relay, g.relay = g.relay, None
                    await relay.close()
            g.next_check = self._clock() + g.config["interval"]

    def _failure(self, g: _Gateway, message: str, status: str = "degraded") -> None:
        unchanged = g.last_error == message and g.status == status
        g.last_error, g.status = message, status
        if not unchanged or message not in ("account_proxy_limit", "account_proxy_inventory_unavailable"):
            self._event(g.id, "warning", message, probe_errors=g.probe_errors if message.endswith("probe_failed") else None)

    def _pool_failure(self, g: _Gateway, message: str) -> None:
        """Replenishment failure is not an outage while a verified primary remains."""
        unchanged = g.pool_error == message
        g.pool_error = message
        if g.upstream is None:
            self._failure(g, message, "backoff")
        elif not unchanged or message not in ("account_proxy_limit", "account_proxy_inventory_unavailable"):
            self._event(g.id, "warning", message, probe_errors=g.probe_errors if message.endswith("probe_failed") else None)

    def _capabilities_current(self) -> bool:
        source = self._capability_source
        return source is not None and source[0] is self.client and source[1] == self._capability_generation

    def _confirmed_free(self) -> bool:
        return self._capabilities_current() and self._capabilities.get("plan") == "free"

    def _pool_target(self, g: _Gateway) -> int:
        return 1 if self._confirmed_free() else g.config["pool_size"]

    def _single_member_mode(self, g: _Gateway) -> bool:
        # A plan reduction does not discard existing healthy backups.
        return not getattr(self.client, "is_account_pool", False) and self._pool_target(g) == 1 and len(g.members) <= 1

    def _quota_limit(self) -> int | None:
        return self._capabilities.get("active_limit") if self._capabilities_current() else None

    def _account_proxy_used(self) -> int | None:
        if getattr(self.client, "is_account_pool", False) or not self._capabilities_current() or self._external_owned is None:
            return None
        return len(self._owned) + self._external_owned

    def _account_full(self) -> bool:
        limit, used = self._quota_limit(), self._account_proxy_used()
        return limit is not None and used is not None and used >= limit

    def invalidate_proxy_capabilities(self) -> None:
        """Fence cached and in-flight account data after an in-place credential change."""
        self._capability_generation += 1
        self._capability_due = 0.0

    async def _refresh_capabilities(self, *, force_inventory: bool = False) -> bool:
        """Return whether this call refreshed the snapshot for the current account."""
        async with self._capability_lock:
            client, generation = self.client, self._capability_generation
            same_client = self._capabilities_current()
            plan_due = not same_client or self._clock() >= self._capability_due
            if not plan_due and not force_inventory:
                return False
            caps = dict(self._capabilities) if same_client else {}
            if plan_due:
                getter = getattr(client, "get_proxy_capabilities", None)
                try:
                    result = await asyncio.to_thread(getter) if getter is not None else {"active_limit": 5}
                except Exception:
                    result = None
                caps["known"] = isinstance(result, dict) and result.get("known", True) is True
                if caps["known"]:
                    limit, rate = result.get("active_limit"), result.get("creates_per_minute")
                    caps.update(plan=result.get("plan"),
                                active_limit=limit if type(limit) is int and limit > 0 else None,
                                creates_per_minute=rate if type(rate) is int and rate > 0 else 5)
                # On a failed balance query keep the last proven pool/health policy,
                # but never use that old plan as authority to spend an account slot.
            external = None
            if caps["known"]:
                try:
                    owned_before = set(self._owned)
                    list_ids = getattr(client, "list_proxy_ids", None)
                    listing = getattr(client, "list_proxies", None)
                    if list_ids is not None:
                        ids = await asyncio.to_thread(list_ids)
                    elif listing is not None:
                        records = await asyncio.to_thread(listing)
                        ids = [row["client_id"] for row in records] if isinstance(records, list) else None
                    else:
                        ids = []  # Injection-only clients own all their fixture resources.
                    if isinstance(ids, list) and all(self._valid_client_id(cid) for cid in ids):
                        # A response might contain an owned ID released during the read.
                        external = len(set(ids) - owned_before - self._owned.keys())
                except Exception:
                    pass  # A failed listing is not an empty account.
            if client is not self.client or generation != self._capability_generation:
                return False
            self._capabilities, self._external_owned = caps, external
            self._capability_source = (client, generation)
            if plan_due:
                self._capability_due = self._clock() + CAPABILITY_TTL
            return True

    def _block_on_quota(self, g: _Gateway, failure: Callable[..., None]) -> bool:
        if getattr(self.client, "is_account_pool", False):
            return False  # The allocator checks official inventory for each account.
        used = self._account_proxy_used()
        limit = self._quota_limit()
        if used is not None and (limit is None or used < limit):
            return False
        failure(g, "account_proxy_inventory_unavailable" if used is None else "account_proxy_limit")
        g.next_create = max(g.next_create, self._capability_due)
        return True

    def _backoff(self, g: _Gateway) -> None:
        g.attempts += 1
        g.next_create = self._clock() + _delay(g.attempts)

    async def _control_available(self) -> bool:
        async with self._control_lock:
            if self._clock() < self._control_due:
                return not self._offline
            try:
                available = await asyncio.wait_for(probe_control(), PROBE_TIMEOUT)
            except Exception:
                available = False
            self._offline = available is not True
            self._control_attempts = self._control_attempts + 1 if self._offline else 0
            self._control_due = self._clock() + (_delay(self._control_attempts)
                                                if self._offline else BACKOFF_MIN)
            return not self._offline

    async def _can_create(self, g: _Gateway, cfg: dict[str, Any] | None = None, *,
                          background: bool = False, generation: int | None = None) -> bool:
        generation = g.generation if generation is None else generation
        fresh_inventory = await self._refresh_capabilities()
        if not self._alive(g, generation):
            return False
        now = self._clock()
        failure = self._pool_failure if background else self._failure
        if self._offline:
            online = await self._control_available()
            if not self._alive(g, generation):
                return False
            if not online:
                failure(g, "network_offline")
                return False
            fresh_inventory = False  # Control recovery may have taken longer than the inventory read.
        if self._block_on_quota(g, failure):
            return False
        if now < max(g.next_create, self._global_next_create):
            # Keep the actual rejection visible while the retry clock is running.
            if not (g.pool_error if background else g.last_error):
                failure(g, "creation_backoff")
            if g.upstream is None and g.status in ("starting", "degraded"):
                g.status = "backoff"
            return False
        # Lingering orphans from deleted gateways should not permanently freeze creation
        orphans = [item for item in self._owned.values()
                   if item.gateway_id not in self._gateways or self._gateways[item.gateway_id].deleting]
        if len(orphans) >= MAX_ORPHAN_OWNED:
            failure(g, "orphan_cleanup_pending")
            return False
        owned = [item for item in self._owned.values() if item.gateway_id == g.id]
        if len(owned) >= max(g.config["pool_size"], (cfg or g.config)["pool_size"]) + 1:
            failure(g, "owned_cleanup_pending")
            return False
        while self._account_creates and self._account_creates[0] <= now - 60:
            self._account_creates.popleft()
        if len(self._account_creates) >= self._capabilities["creates_per_minute"]:
            self._global_next_create = max(self._global_next_create, self._account_creates[0] + 60)
            self._rejection_version += 1
            failure(g, "account_creation_limit")
            return False
        while g.creates and g.creates[0] <= now - 3600:
            g.creates.popleft()
        if len(g.creates) >= HOURLY_CREATES:
            failure(g, "hourly_creation_limit")
            return False
        # A cached full inventory may prevent a request, but a cached empty
        # inventory is not evidence a slot is still free. Re-read before a POST.
        if not fresh_inventory:
            await self._refresh_capabilities(force_inventory=True)
            if not self._alive(g, generation) or self._block_on_quota(g, failure):
                return False
        return True

    @staticmethod
    def _valid_client_id(value: Any) -> bool:
        return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", value) is not None

    async def _candidate_single(self, g: _Gateway, cfg: dict[str, Any], generation: int,
                                *, background: bool = False) -> tuple[dict[str, Any], dict[str, Any]] | None:
        failure = self._pool_failure if background else self._failure
        async with self._create_lock:
            client, account_generation = self.client, self._capability_generation

            def same_account():
                return client is self.client and account_generation == self._capability_generation

            if not self._alive(g, generation) or not await self._can_create(g, cfg, background=background, generation=generation):
                return None
            if not self._alive(g, generation):
                return None
            if not same_account():
                failure(g, "account_proxy_inventory_unavailable")
                return None
            allocation_version = self._rejection_version
            g.creates.append(self._clock())
            self._account_creates.append(self._clock())
            self._inflight_creates += 1
            try:
                def _do_create():
                    # The same lock protects in-place credential changes and live URClient requests.
                    with getattr(client, "_lock", None) or nullcontext():
                        if not same_account():
                            return _STALE_ACCOUNT
                        kwargs = dict(mode=cfg["mode"], target=cfg["country_code"], location_id=cfg["location_id"],
                                      gateway_name=cfg["name"], gateway_id=g.id, residential_only=cfg["residential_only"],
                                      location_name=cfg["location_name"], region=cfg["region"], city=cfg["city"],
                                      region_location_id=cfg["region_location_id"])
                        parameters = inspect.signature(client.create_proxy).parameters
                        if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
                            kwargs = {k: v for k, v in kwargs.items() if k in parameters}
                        # Filter a legacy callable before the request; never replay on a runtime TypeError.
                        return client.create_proxy(**kwargs)
                upstream = await asyncio.to_thread(_do_create)
                if upstream is _STALE_ACCOUNT:
                    g.creates.pop()
                    self._account_creates.pop()
                    if self._alive(g, generation):
                        failure(g, "account_proxy_inventory_unavailable")
                    return None
                if not isinstance(upstream, dict) or not self._valid_client_id(upstream.get("client_id")):
                    if self._alive(g, generation):
                        self._backoff(g)
                        failure(g, "invalid_create_response")
                    return None
                cid = upstream["client_id"]
                if cid in self._owned:
                    self._backoff(g)
                    failure(g, "duplicate_client_id")
                    return None
                self._owned[cid] = _Owned(g.id)  # No idle window between the request and its ownership record.
            except Exception as exc:
                self._global_attempts += 1
                self._rejection_version += 1
                self._global_next_create = max(self._global_next_create, self._clock() + _delay(self._global_attempts))
                code = getattr(exc, "code", "")
                message = code if code in ("no_unique_supply", "client_limit_exceeded", "rate_limited", "upgrade_required") else _error_code("remote_create_failed", exc)
                if getattr(client, "is_account_pool", False) and getattr(exc, "kind", "") == "account-pool-unavailable":
                    message = "account_pool_unavailable"
                retry = getattr(exc, "retry_after", 0)
                if type(retry) not in (int, float) or not math.isfinite(retry):
                    retry = 0
                status = _http_status(exc)
                # HTTP Retry-After is authoritative even without a recognized JSON error code.
                if (code in ("no_unique_supply", "client_limit_exceeded", "rate_limited", "upgrade_required")
                        or status == 429 or (status == 503 and retry > 0)):
                    self._global_next_create = max(self._global_next_create, self._clock() + max(60, min(3600, retry)))
                # A stale gateway still shares the account's server-enforced deadline.
                if not self._alive(g, generation):
                    return None
                self._backoff(g)
                failure(g, message)
                return None
            finally:
                self._inflight_creates -= 1
        try:
            self._persist()  # Register ownership before any cancellable probe.
        except OSError:
            self._owned[cid].due = 0.0
            await self._remove_owned(cid)
            raise
        if not self._alive(g, generation):
            await self._discard(cid)
            return None
        result = await self._probe_result(upstream)
        if not self._alive(g, generation) or not self._eligible_candidate(cid):
            await self._discard(cid)
            return None
        if not result["ok"]:
            if getattr(client, "is_account_pool", False):
                client.note_unusable_proxy(cid)
            await self._discard(cid)
            if not self._alive(g, generation):
                return None
            self._backoff(g)
            online = await self._control_available()
            if not self._alive(g, generation):
                return None
            g.probe_errors = dict(result["probe_errors"])
            failure(g, "candidate_probe_failed" if online else "network_offline")
            return None
        if allocation_version == self._rejection_version:
            self._global_attempts, self._global_next_create = 0, 0.0
        return upstream, result

    async def _candidate(self, g: _Gateway, cfg: dict[str, Any], generation: int,
                         is_rotation: bool = False, *, background: bool = False) -> tuple[dict[str, Any], dict[str, Any]] | None:
        old_ip = g.exit_ip if is_rotation else ""
        req_residential = bool(cfg.get("residential_only", True))
        max_attempts = 4 if (is_rotation or req_residential or cfg["mode"] != "best") else 1
        failure = self._pool_failure if background else self._failure
        residential_failure = False
        country_failure = ""

        for attempt in range(max_attempts):
            candidate = await self._candidate_single(g, cfg, generation, background=background)
            if candidate is None:
                break
            upstream, result = candidate
            new_ip = result.get("exit_ip", "")
            is_res = result.get("is_residential", False)

            # Country is a hard constraint, including the ISP-preference fallback.
            error = self._country_error(cfg, result)
            if error:
                await self._discard(upstream["client_id"])
                country_failure = error
                failure(g, error)
                if error == "exit_country_unverified":
                    break  # A geo lookup outage is not a reason to spend more slots.
                continue

            # Rule 1: IP MUST CHANGE on rotate
            if old_ip and new_ip == old_ip:
                await self._discard(upstream["client_id"])
                continue

            if req_residential and not is_res:
                await self._discard(upstream["client_id"])
                residential_failure = True
                failure(g, "residential_supply_unavailable")
                continue

            if not self._eligible_candidate(upstream["client_id"]):
                await self._discard(upstream["client_id"])
                return None
            return candidate

        if residential_failure:
            self._backoff(g)
            failure(g, "residential_supply_unavailable")
        if country_failure:
            self._backoff(g)
            failure(g, country_failure)
        return None

    @staticmethod
    def _country_error(cfg: dict[str, Any], result: dict[str, Any]) -> str:
        if cfg["mode"] == "best":
            return ""
        codes = [result.get("country_code", ""), *result.get("country_codes", {}).values()]
        if any(code and code != cfg["country_code"] for code in codes):
            return "exit_country_mismatch"
        return "exit_country_unverified" if any(not code for code in codes) else ""

    async def _probe_result(self, upstream: dict[str, Any]) -> dict[str, Any]:
        try:
            result = await asyncio.wait_for(self._probe(upstream), PROBE_TIMEOUT)
            protocols = upstream_protocols(upstream)
            ok = result.get("ok") is True and result.get("http_ok") is True and all(
                result.get(f"{key}_ok") is True for key in protocols)
            ip = str(ipaddress.ip_address(result["exit_ip"])) if result.get("exit_ip") else ""
            latency = float(result.get("latency_ms", 0.0))
            if not math.isfinite(latency) or latency < 0:
                raise ValueError("invalid probe latency")
            is_res = result.get("is_residential", True if (ip.startswith("127.") or ip.startswith("1.2.")) else False)

            def normalize(value):
                code = str(value or "").strip().upper()
                return code if re.fullmatch(r"[A-Z]{2}", code) else ""

            country = normalize(result.get("country_code"))
            countries = result.get("country_codes")
            if countries is None:
                countries = {"exit": country}  # Summary-only custom probes remain supported.
            elif isinstance(countries, dict):
                countries = {key: normalize(value) for key, value in countries.items()}
                for key in protocols:
                    if result.get(f"{key}_ok") is True:
                        countries.setdefault(key, "")
            else:
                raise ValueError("invalid probe countries")
            errors = result.get("probe_errors", {})
            errors = {key: code for key, code in errors.items() if key in ("http", "socks", "https")
                      and isinstance(code, str) and re.fullmatch(r"[a-z_]{1,24}:[A-Za-z][A-Za-z0-9_]{0,47}", code)}
            return dict(ok=ok, exit_ip=ip, latency_ms=latency, probe_errors=errors,
                        isp=result.get("isp", ""),
                        country_code=country, country_codes=countries,
                        country_source=str(result.get("country_source") or ""),
                        city=str(result.get("city") or ""), region=str(result.get("region") or ""),
                        is_residential=bool(is_res))
        except Exception as exc:
            error = "budget:TimeoutError" if isinstance(exc, asyncio.TimeoutError) else "probe:InvalidResult"
            return dict(ok=False, exit_ip="", latency_ms=0.0, isp="", is_residential=False,
                        country_code="", country_codes={}, country_source="", probe_errors={"check": error})

    def _activate(self, g: _Gateway, cid: str) -> None:
        """Loop-local publication: no lock, remote request or tunnel cancellation."""
        member = g.members[cid]
        if g.relay is None or g.auth_missing:
            self._failure(g, "local_credentials_required" if g.auth_missing else "local_bind_failed", "error")
            return
        previous = g.upstream.get("client_id") if g.upstream else None
        g.upstream = member.upstream
        if previous is not None and previous != cid:
            g.rotations += 1
        g.revision += 1
        g.status, g.last_error, g.failures = "running", "", 0
        self._apply_probe(g, member.result)
        self._event(g.id, "info", "upstream_ready")

    def _ordered_upstreams(self, g: _Gateway) -> list[dict[str, Any]]:
        active = g.upstream.get("client_id") if g.upstream else ""
        members = sorted(g.members.items(), key=lambda item: item[0] != active)
        return [dict(member.upstream, _generation=g.generation) for cid, member in members
                if member.state == "ready" and cid in self._owned and self._owned[cid].due is None]

    def _activate_backup(self, g: _Gateway, excluded: str = "") -> bool:
        if g.relay is None or g.auth_missing:
            return False
        candidates = self._ordered_upstreams(g)
        for upstream in candidates:
            if upstream["client_id"] != excluded:
                self._activate(g, upstream["client_id"])
                return True
        return False

    def _drain_client(self, g: _Gateway, cid: str) -> None:
        if g.relay is None or not hasattr(g.relay, "drain_active_connections"):
            return
        method = g.relay.drain_active_connections
        parameters = inspect.signature(method).parameters
        if parameters:
            method(cid)
        elif g.config["pool_size"] == 1:
            method()  # Legacy relay fixtures only expose the old all-streams method.

    def _retire(self, g: _Gateway, cid: str, *, immediate: bool = False) -> None:
        g.members.pop(cid, None)
        if g.upstream is not None and g.upstream["client_id"] == cid:
            g.upstream = None
            g.revision += 1
        if cid in self._owned:
            self._owned[cid].due = self._clock() + (0 if immediate else DRAIN_SECONDS)
        if immediate:
            self._drain_client(g, cid)

    def _switch(self, g: _Gateway, candidate: tuple[dict[str, Any], dict[str, Any]]) -> None:
        upstream, result = candidate
        previous = g.upstream.get("client_id") if g.upstream else None
        cid = upstream["client_id"]
        g.members[cid] = _Member(upstream, result)
        self._activate(g, cid)
        self._trim_pool(g, previous)
        g.attempts, g.next_create = 0, 0.0
        self._ensure_fill(g, g.generation, force=True)

    def _trim_pool(self, g: _Gateway, preferred: str | None = None, *, protected: set[str] | None = None) -> None:
        active = g.upstream.get("client_id") if g.upstream else None
        extras = sorted((cid for cid in g.members if cid != active and cid not in (protected or set())),
                        key=lambda cid: (g.members[cid].state == "ready", cid != preferred))
        for cid in extras:
            if len(g.members) <= g.config["pool_size"]:
                break
            self._retire(g, cid)

    def _ensure_fill(self, g: _Gateway, generation: int, *, force: bool = False) -> None:
        if not self._alive(g, generation) or (not force and not g.config["auto_heal"]):
            return
        target = self._pool_target(g)
        now = self._clock()
        if sum(member.state == "ready" for member in g.members.values()) >= target:
            g.pool_error = ""
            # An already satisfied Free pool still needs to notice a later plan upgrade.
            if not (self._confirmed_free() and g.config["pool_size"] > target and now >= self._capability_due):
                return
        if now < max(g.next_create, self._global_next_create):
            return
        if g.filler is None or g.filler.done():
            g.filler = self._spawn(self._fill_pool(g, generation))

    async def _repair_member(self, g: _Gateway, cid: str, generation: int) -> bool | None:
        """Try the held unique exit before allocating a replacement; never delay failover."""
        member = g.members.get(cid)
        if member is None or not member.upstream.get("unique_exit"):
            return False
        if self._clock() < member.next_repair:
            return None
        member.next_repair = self._clock() + 60
        result = await self._probe_result(member.upstream)
        if not self._alive(g, generation) or g.members.get(cid) is not member:
            return False
        if result["ok"] and not self._exit_error(g.config, result):
            member.state, member.result, member.error, member.failures = "ready", result, "", 0
            member.failed_at = 0
            if g.upstream is None:
                self._activate(g, cid)
            return True
        exit_state = member.upstream.get("exit") or {}
        listing = getattr(self.client, "list_proxies", None)
        if listing is not None:
            try:
                records = await asyncio.to_thread(listing)
                record = next((p for p in records if p.get("client_id") == cid), None)
                if record is not None:
                    exit_state = record.get("exit") or exit_state
            except Exception:
                if self._alive(g, generation) and g.members.get(cid) is member:
                    self._pool_failure(g, "exit_state_failed")
        if not self._alive(g, generation) or g.members.get(cid) is not member:
            return False
        if exit_state.get("replace_mode") == "auto" and self._clock() - member.failed_at < REPAIR_GRACE_SECONDS:
            self._pool_failure(g, "exit_replacing")
            return None
        rotate = getattr(self.client, "rotate_proxy_exit", None)
        if rotate is not None:
            try:
                response = await asyncio.to_thread(rotate, cid)
                if isinstance(response, dict) and response.get("error"):
                    raise RuntimeError("exit rotation rejected")
                if not self._alive(g, generation):
                    return False
                result = await self._probe_result(member.upstream)
                if (self._alive(g, generation) and result["ok"]
                        and not self._exit_error(g.config, result) and g.members.get(cid) is member):
                    member.state, member.result, member.error, member.failures = "ready", result, "", 0
                    member.failed_at = 0
                    if g.upstream is None:
                        self._activate(g, cid)
                    return True
            except Exception:
                if self._alive(g, generation) and g.members.get(cid) is member:
                    self._pool_failure(g, "exit_rotation_failed")
        return False

    async def _reclaim_failed_slot(self, g: _Gateway, generation: int, deferred: set[str]) -> bool:
        """Release only confirmed bad owned resources when quota leaves no replacement slot."""
        await self._refresh_capabilities()
        if not self._alive(g, generation):
            return False
        owned = [item for item in self._owned.values() if item.gateway_id == g.id]
        if getattr(self.client, "is_account_pool", False):
            # A failed Free member must release its slot; failed cleanup on one
            # account must not block an available slot on a different account.
            for cid, member in list(g.members.items()):
                if member.state != "ready" and cid not in deferred:
                    self._retire(g, cid, immediate=True)
                    await self._discard(cid)
                    if not self._alive(g, generation):
                        return False
            return True
        pending = [item for item in owned if item.attempts]
        if pending:
            g.next_create = max(g.next_create, min(item.due for item in pending if item.due is not None))
            self._pool_failure(g, "owned_cleanup_pending")
            return False
        full = self._account_full() or len(owned) >= g.config["pool_size"] + 1
        if not full:
            return True
        bad = next((cid for cid, member in g.members.items()
                    if member.state != "ready" and cid not in deferred), None)
        if bad is None:
            return True  # _can_create reports the precise quota, without deleting a healthy slot.
        self._retire(g, bad, immediate=True)
        await self._discard(bad)
        if not self._alive(g, generation):
            return False
        if bad in self._owned:
            g.next_create = max(g.next_create, self._owned[bad].due or self._clock() + BACKOFF_MIN)
            self._pool_failure(g, "owned_cleanup_pending")
            return False
        if g.pool_error == "account_proxy_limit":
            g.next_create = 0
        return True

    async def _fill_pool(self, g: _Gateway, generation: int) -> None:
        if not await self._ensure_listener(g, generation):
            return
        await self._refresh_capabilities()
        if not self._alive(g, generation):
            return
        deferred = set()
        for cid, member in list(g.members.items()):
            if member.state != "ready" and await self._repair_member(g, cid, generation) is None:
                deferred.add(cid)
        ready = sum(m.state == "ready" for m in g.members.values())
        target = self._pool_target(g) - (len(deferred) if ready else 0)
        while self._alive(g, generation) and sum(m.state == "ready" for m in g.members.values()) < target:
            if not await self._reclaim_failed_slot(g, generation, deferred):
                return
            cfg = dict(g.config)
            candidate = await self._candidate(g, cfg, generation, background=True)
            if candidate is None:
                return
            if (not self._alive(g, generation)
                    or sum(m.state == "ready" for m in g.members.values()) >= self._pool_target(g)
                    or not await self._ensure_listener(g, generation)
                    or not self._eligible_candidate(candidate[0]["client_id"])):
                await self._discard(candidate[0]["client_id"])
                return
            upstream, result = candidate
            g.members[upstream["client_id"]] = _Member(upstream, result)
            if g.upstream is None:
                self._activate(g, upstream["client_id"])
            self._trim_pool(g, protected=deferred)
            self._event(g.id, "info", "pool_member_ready")
        if self._alive(g, generation):
            self._trim_pool(g, protected=deferred)
            if not deferred:
                g.pool_error = ""

    async def rotate_gateway(self, gateway_id: str) -> dict[str, Any]:
        g = self._get(gateway_id)
        return await self._finish(self._rotate_locked(g, g.generation, g.revision))

    async def _rotate_locked(self, g: _Gateway, generation: int, revision: int) -> dict[str, Any]:
        async with g.lock:
            if self._alive(g, generation) and revision == g.revision:
                if g.relay is None:
                    await self._start(g, generation)
                else:
                    await self._rotate(g, generation, manual=True)
            return self._snapshot(g)

    async def _rotate(self, g: _Gateway, generation: int, *, manual: bool = False) -> None:
        if manual and g.upstream is not None:
            upstream = g.upstream
            cid = upstream["client_id"]
            member = g.members.get(cid)
            rotate = getattr(self.client, "rotate_proxy_exit", None)
            if upstream.get("unique_exit") and rotate is not None and member is not None:
                revision, client = g.revision, self.client
                old_ip = g.exit_ip
                error = "exit_rotation_failed"
                try:
                    response = await asyncio.to_thread(rotate, cid)
                    if not isinstance(response, dict) or response.get("error"):
                        raise ValueError("exit rotation rejected")
                    result = await self._probe_result(upstream)
                    if (not self._alive(g, generation) or revision != g.revision
                            or g.members.get(cid) is not member or self.client is not client):
                        return
                    constraint_error = self._exit_error(g.config, result) if result["exit_ip"] else ""
                    error = constraint_error or ("" if result["ok"] else "candidate_probe_failed")
                    if not error and (not result["exit_ip"] or result["exit_ip"] == old_ip):
                        error = "exit_ip_unchanged"
                    if not error:
                        member.result, member.state, member.failures = result, "ready", 0
                        self._activate(g, cid)
                        g.rotations += 1
                        g.pool_error = ""
                        return
                    if constraint_error:
                        # The remote change cannot be rolled back; block an invalid exit.
                        self._retire(g, cid, immediate=True)
                        self._failure(g, error, "error")
                        return
                except Exception:
                    pass
                if (self._alive(g, generation) and revision == g.revision
                        and g.members.get(cid) is member and self.client is client):
                    self._pool_failure(g, error)
                    g.next_check = self._clock()
                return
        if not manual:
            for upstream in self._ordered_upstreams(g):
                if (g.upstream is None or upstream["client_id"] != g.upstream["client_id"]) and g.members[upstream["client_id"]].result.get("exit_ip") != g.exit_ip:
                    self._activate(g, upstream["client_id"])
                    return
        keep_running = g.upstream is not None and g.status == "running"
        candidate = await self._candidate(g, g.config, generation, is_rotation=True, background=keep_running)
        if candidate is not None:
            self._switch(g, candidate)
        elif manual and keep_running and not g.pool_error:
            self._pool_failure(g, "exit_ip_unchanged")

    @staticmethod
    def _exit_error(cfg: dict[str, Any], result: dict[str, Any]) -> str:
        return (GatewayManager._country_error(cfg, result)
                or ("residential_supply_unavailable" if cfg.get("residential_only", True)
                    and result.get("is_residential") is not True else ""))

    def _apply_probe(self, g: _Gateway, result: dict[str, Any]) -> None:
        g.probe_errors = dict(result["probe_errors"])
        g.last_check = _timestamp()
        g.exit_ip, g.latency_ms = result["exit_ip"], result["latency_ms"]
        g.exit_country_code = result.get("country_code", "")
        g.country_source = result.get("country_source", "")
        g.isp = result.get("isp", "")
        g.is_residential = bool(result.get("is_residential", False))
        g.exit_city, g.exit_region = result.get("city", ""), result.get("region", "")

    def _on_result(self, g: _Gateway, ok: bool) -> None:
        # Traffic is only a hint to schedule a full probe, never a rotation vote.
        if not ok and g.wanted and not g.deleting and not self._closing:
            g.next_check = min(g.next_check, self._clock() + BACKOFF_MIN)

    def _on_upstream_result(self, g: _Gateway, cid: str, ok: bool, reason: str, generation: int) -> None:
        if not self._alive(g, generation) or cid not in g.members:
            return
        member = g.members[cid]
        if ok:
            return  # Traffic success does not replace the full geography check.
        g.next_check = min(g.next_check, self._clock() + BACKOFF_MIN)
        if self._single_member_mode(g):
            return  # Preserve the published single-member consecutive-probe threshold.
        if reason not in ("dial", "authentication", "protocol") or member.state != "ready":
            return
        member.state, member.error, member.failed_at = "suspect", "upstream_connect_failed", self._clock()
        if g.upstream and g.upstream["client_id"] == cid:
            if not self._activate_backup(g, cid):
                g.upstream = None
                self._failure(g, member.error)
        self._ensure_fill(g, generation)

    async def _check_member(self, g: _Gateway, cid: str, member: _Member, generation: int) -> None:
        result = await self._probe_result(member.upstream)
        if not self._alive(g, generation) or g.members.get(cid) is not member:
            return
        member.last_check = _timestamp()
        country_error = self._exit_error(g.config, result) if result["ok"] or result["exit_ip"] else ""
        active = g.upstream is not None and g.upstream["client_id"] == cid
        if country_error:
            if active:
                self._apply_probe(g, result)
            self._retire(g, cid, immediate=True)
            if active and not self._activate_backup(g):
                self._failure(g, country_error, "error")
            self._spawn(self._cleanup_due(gateway_id=g.id))
            return
        if result["ok"]:
            member.state, member.result, member.error, member.failures = "ready", result, "", 0
            member.failed_at = 0
            if active:
                self._apply_probe(g, result)
                g.status, g.last_error, g.failures = "running", "", 0
            elif g.upstream is None:
                self._activate(g, cid)
            return
        member.failures += 1
        member.state, member.error = "suspect", "upstream_probe_failed"
        if not member.failed_at:
            member.failed_at = self._clock()
        if not active or self._activate_backup(g, cid):
            return
        g.upstream, g.failures = None, member.failures
        g.probe_errors = dict(result["probe_errors"])
        g.revision += 1
        self._failure(g, member.error)
        self._ensure_fill(g, generation)
        online = await self._control_available()
        if self._alive(g, generation) and g.members.get(cid) is member and g.upstream is None:
            self._failure(g, member.error if online else "network_offline", "degraded" if online else "offline")

    async def _check_pool(self, g: _Gateway, generation: int) -> dict[str, Any]:
        async with g.check_lock:
            if not await self._ensure_listener(g, generation):
                return self._snapshot(g)
            tasks = [self._check_member(g, cid, member, generation) for cid, member in list(g.members.items())]
            await asyncio.gather(*tasks)
            if self._alive(g, generation):
                g.next_check = self._clock() + g.config["interval"]
                if not g.members and g.config["auto_heal"]:
                    await self._start(g, generation)
                else:
                    self._ensure_fill(g, generation)
            return self._snapshot(g)

    async def check_gateway(self, gateway_id: str) -> dict[str, Any]:
        g = self._get(gateway_id)
        return await self._finish(self._check_locked(g, g.generation))

    async def _check_locked(self, g: _Gateway, generation: int) -> dict[str, Any]:
        if not self._single_member_mode(g):
            return await self._check_pool(g, generation)
        async with g.lock:
            if not await self._ensure_listener(g, generation):
                return self._snapshot(g)
            if g.upstream is None:
                if g.config["auto_heal"]:
                    await self._start(g, generation)
                return self._snapshot(g)
            upstream, revision = g.upstream, g.revision
            result = await self._probe_result(upstream)
            if not self._alive(g, generation) or g.revision != revision or g.upstream is not upstream:
                return self._snapshot(g)
            self._apply_probe(g, result)
            if g.upstream["client_id"] in g.members:
                g.members[g.upstream["client_id"]].result = result
            g.next_check = self._clock() + g.config["interval"]
            # Every observed live exit needs a country check, independently of
            # another leg's connectivity failure. Total outages keep retry rules.
            country_error = self._exit_error(g.config, result) if result["ok"] or result["exit_ip"] else ""
            if country_error:
                previous = g.upstream
                self._retire(g, previous["client_id"], immediate=True)
                self._failure(g, country_error, "error")
                await self._discard(previous["client_id"])
                if g.config["auto_heal"] and self._alive(g, generation):
                    await self._rotate(g, generation)
                return self._snapshot(g)
            if result["ok"]:
                g.failures, g.last_error, g.status = 0, "", "running"
                self._ensure_fill(g, generation)
            else:
                g.failures += 1
                online = await self._control_available()
                if not self._alive(g, generation) or g.revision != revision or g.upstream is not upstream:
                    return self._snapshot(g)
                self._failure(g, "upstream_probe_failed" if online else "network_offline",
                              "degraded" if online else "offline")
                if online and g.config["auto_heal"] and g.failures >= g.config["failures_before_rotate"]:
                    if self._confirmed_free():
                        await self._refresh_capabilities()
                        if not self._alive(g, generation) or g.revision != revision or g.upstream is not upstream:
                            return self._snapshot(g)
                        cid = upstream["client_id"]
                        if self._confirmed_free() and self._account_full() and cid in self._owned and cid in g.members:
                            g.members[cid].state = "suspect"
                            if await self._reclaim_failed_slot(g, generation, set()):
                                # This is recovery, not a request for a distinct exit IP.
                                candidate = await self._candidate(g, g.config, generation)
                                if candidate is not None:
                                    self._switch(g, candidate)
                            return self._snapshot(g)
                    await self._rotate(g, generation)
            return self._snapshot(g)

    async def update_gateway(self, gateway_id: str, data: dict[str, Any]) -> dict[str, Any]:
        g = self._get(gateway_id)
        _validate(data, g.config)
        if data.get("enabled") is False:
            g.wanted = False
            g.generation += 1
        return await self._finish(self._update_locked(g, data, g.generation))

    async def _update_locked(self, g: _Gateway, data: dict[str, Any], generation: int) -> dict[str, Any]:
        async with g.lock:
            if g.deleting or self._closing or generation != g.generation:
                return self._snapshot(g)
            cfg = _validate(data, g.config)
            endpoint = self._reserve(cfg, g.id)
            try:
                await self._update(g, cfg, generation)
            except OSError:
                if generation == g.generation and not g.deleting and not self._closing:
                    g.wanted = g.config["enabled"]
                raise
            finally:
                self._reservations.pop(endpoint, None)
            return self._snapshot(g)

    async def _update(self, g: _Gateway, cfg: dict[str, Any], generation: int) -> None:
        previous, new_relay, candidate = g.config, None, None
        endpoint_changed = (cfg["host"], cfg["port"]) != (previous["host"], previous["port"])
        binding_changed = any(cfg[key] != previous[key] for key in
                              ("mode", "country_code", "location_id", "region_location_id", "residential_only"))
        pool_changed = cfg["pool_size"] != previous["pool_size"]
        auth_changed = any(cfg.get(key) != previous.get(key) for key in ("username", "password"))
        if g.relay is not None and cfg["enabled"] and endpoint_changed:
            try:
                new_relay = await self._bind(g, cfg)
            except TLSConfigurationError:
                g.last_error = "local_tls_failed"
                self._event(g.id, "warning", g.last_error)
                return
            except Exception:
                g.last_error = "local_bind_failed"
                self._event(g.id, "warning", g.last_error)
                return
        # Invalidate pending binds too: their endpoint and auth snapshot must not publish late.
        if binding_changed or pool_changed or endpoint_changed or auth_changed:
            g.generation += 1
            generation = g.generation
        try:
            if g.members and cfg["enabled"] and binding_changed:
                candidate = await self._candidate(g, cfg, generation)
                if candidate is None:
                    if g.upstream is not None:
                        g.status = "running"
                    return
            if g.deleting or self._closing or generation != g.generation:
                return
            g.config = cfg
            try:
                self._persist()
            except OSError:
                g.config = previous
                if generation == g.generation and not g.deleting and not self._closing:
                    g.wanted = previous["enabled"]
                raise
            g.wanted = cfg["enabled"]
            if cfg.get("username") and cfg.get("password"):
                g.auth_missing = False
            if candidate is not None:
                for cid in list(g.members):
                    self._retire(g, cid, immediate=True)
                self._spawn(self._cleanup_due(gateway_id=g.id))
                self._switch(g, candidate)
                candidate = None
            self._trim_pool(g)
            if new_relay is not None:
                old_relay, g.relay, new_relay = g.relay, new_relay, None
                await old_relay.close()
            elif g.relay is not None:
                g.relay.username = cfg.get("username", "")
                g.relay.password = cfg.get("password", "")
            if not cfg["enabled"]:
                await self._stop(g)
            elif g.upstream is None:
                await self._start(g, generation)
            else:
                self._ensure_fill(g, generation, force=True)
            g.next_check = self._clock() + cfg["interval"]
            self._event(g.id, "info", "updated")
        finally:
            if new_relay is not None:
                await new_relay.close()
            if candidate is not None:
                await self._discard(candidate[0]["client_id"])

    async def stop_gateway(self, gateway_id: str) -> dict[str, Any]:
        g = self._get(gateway_id)
        g.wanted = False
        g.generation += 1
        return await self._finish(self._stop_locked(g))

    async def _stop_locked(self, g: _Gateway) -> dict[str, Any]:
        async with g.lock:
            previous_enabled = g.config["enabled"]
            g.config["enabled"] = False
            try:
                self._persist()
            except OSError:
                g.config["enabled"] = previous_enabled
                g.wanted = previous_enabled and not g.deleting and not self._closing
                g.last_error = "state_write_failed"
                self._event(g.id, "error", g.last_error)
                raise
            await self._stop(g)
            return self._snapshot(g)

    async def _stop(self, g: _Gateway) -> None:
        g.upstream = None
        g.members.clear()
        g.pool_error, g.exit_city, g.exit_region = "", "", ""
        g.probe_errors.clear()
        if g.relay is not None:
            try:
                await g.relay.close()
            except Exception:
                self._event(g.id, "warning", "local_close_failed")
            g.relay = None
        for cid, item in list(self._owned.items()):
            if item.gateway_id == g.id:
                item.due = 0.0
        self._spawn(self._cleanup_due(gateway_id=g.id))
        g.status, g.exit_ip, g.latency_ms, g.failures = "stopped", "", 0.0, 0
        g.exit_country_code, g.country_source = "", ""
        g.last_error = "owned_cleanup_pending" if any(o.gateway_id == g.id for o in self._owned.values()) else ""
        self._event(g.id, "info", "stopped")

    async def delete_gateway(self, gateway_id: str) -> dict[str, Any]:
        g = self._get(gateway_id)
        g.deleting, g.wanted = True, False
        g.generation += 1
        return await self._finish(self._delete_locked(g))

    async def _delete_locked(self, g: _Gateway) -> dict[str, Any]:
        async with g.lock:
            # The bumped generation prevents publication; let any in-flight POST
            # return so its owned resource can still be recorded and reclaimed.
            try:
                await self._stop(g)
            except Exception:
                pass
            self._gateways.pop(g.id, None)
            try:
                self._persist()
            except OSError:
                self._gateways[g.id] = g
                g.deleting = False
                raise
            g.status = "deleted"
            self._event(g.id, "info", "deleted")
            return self._snapshot(g)

    async def _discard(self, client_id: str) -> None:
        item = self._owned.get(client_id)
        if item is None:
            return
        item.due = 0.0
        async with self._cleanup_lock:
            await self._remove_owned(client_id)

    async def _remove_owned(self, client_id: str) -> None:
        item = self._owned.get(client_id)
        if item is None:
            return
        gateway = self._gateways.get(item.gateway_id)
        if gateway is not None:
            self._drain_client(gateway, client_id)
        try:
            remove = self.client.remove_proxy
            if self.pool_owner_cleanup and client_id.startswith("pool.") and not self._eligible_candidate(client_id):
                remove = self.pool_owner_cleanup
            response = await asyncio.to_thread(remove, client_id)
            if response is False or isinstance(response, dict) and (response.get("error") or response.get("ok") is False):
                raise RuntimeError("remote removal rejected")
        except Exception as exc:
            if _http_status(exc) not in (404, 410):
                item.attempts += 1
                item.due = self._clock() + _delay(item.attempts)
                self._event(item.gateway_id, "warning", _error_code("owned_cleanup_pending", exc))
                return
        del self._owned[client_id]
        try:
            self._persist()
        except OSError:
            # Keep the journal entry until disk catches up; removal is idempotent.
            self._owned[client_id] = item
            item.attempts += 1
            item.due = self._clock() + _delay(item.attempts)
            self._event(item.gateway_id, "error", "state_write_failed")
            raise

        if self.pool_owner_prune:
            self.pool_owner_prune()

    async def _cleanup_due(self, *, gateway_id: str | None = None) -> None:
        async with self._cleanup_lock:
            for cid, item in list(self._owned.items()):
                if (item.due is not None and item.due <= self._clock()
                        and (gateway_id is None or item.gateway_id == gateway_id)):
                    await self._remove_owned(cid)

    async def _maintain(self) -> None:
        while not self._closing:
            try:
                await asyncio.wait_for(self._shutdown.wait(), 1)
            except asyncio.TimeoutError:
                pass
            if self._closing:
                break
            try:
                if self._cleanup_worker is None or self._cleanup_worker.done():
                    self._cleanup_worker = self._spawn(self._cleanup_due())
                for g in list(self._gateways.values()):
                    self._ensure_fill(g, g.generation)
                    if (g.wanted and not g.deleting and self._clock() >= g.next_check
                            and (g.maintenance is None or g.maintenance.done())):
                        g.next_check = self._clock() + g.config["interval"]
                        g.maintenance = self._spawn(self._check_locked(g, g.generation))
            except OSError:
                self._event("", "error", "state_write_failed")

    async def close(self) -> dict[str, Any]:
        """Preserve enabled configuration; wait for pending creates and clean owned IDs."""
        self._assert_loop(ready=False)
        if not self._initialized:
            self._closing = True
            self._shutdown.set()
            if self._tasks:
                await asyncio.gather(*list(self._tasks), return_exceptions=True)
            return dict(closed=True, pending_cleanup=len(self._owned))
        if self._close_task is None:
            self._closing = True
            self._shutdown.set()
            for g in self._gateways.values():
                g.wanted = False
                g.generation += 1
            self._close_task = asyncio.create_task(self._close())
        return await asyncio.shield(self._close_task)

    async def _close(self) -> dict[str, Any]:
        if self._worker is not None:
            # Do not cancel a to_thread cleanup; let it finish and journal the result.
            await self._worker
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        for g in list(self._gateways.values()):
            async with g.lock:
                await self._stop(g)
        # Stop schedules cleanup: do not return with a task that can rewrite old state.
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        self._persist()
        return dict(closed=True, pending_cleanup=len(self._owned))
