import json
import os
import threading
"""Bounded end-to-end probes: authentication, verified TLS, valid IP response."""
import asyncio
import base64
import ipaddress
import socket
import ssl
import time
import urllib.request
from urllib.parse import urlsplit


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError('Probe deadline exceeded')
    return left


def _recv(sock, count, deadline):
    data = b''
    while len(data) < count:
        sock.settimeout(_remaining(deadline))
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise OSError('Unexpected end of stream')
        data += chunk
    return data


def _head(sock, deadline):
    head = bytearray()
    while not head.endswith(b'\r\n\r\n'):
        head.extend(_recv(sock, 1, deadline))
        if len(head) > 16384:
            raise OSError('Response headers too large')
    return bytes(head)


def test_tcp_ping(host, port, timeout=3):
    start = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout):
            return True, round((time.monotonic() - start) * 1000, 2), None
    except OSError as exc:
        return False, None, type(exc).__name__


class _TLSChannel:
    """TLS over a socket (possibly already TLS); do not detach an SSLSocket's FD."""
    def __init__(self, sock, host, deadline):
        self.sock, self.deadline = sock, deadline
        self.incoming, self.outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = ssl.create_default_context().wrap_bio(
            self.incoming, self.outgoing, server_hostname=host)
        while True:
            try:
                self.tls.do_handshake()
                self._flush()
                break
            except ssl.SSLWantReadError:
                self._receive()

    def _flush(self):
        while self.outgoing.pending:
            self.sock.settimeout(_remaining(self.deadline))
            self.sock.sendall(self.outgoing.read())

    def _receive(self):
        self._flush()
        self.sock.settimeout(_remaining(self.deadline))
        data = self.sock.recv(16384)
        if data:
            self.incoming.write(data)
        else:
            self.incoming.write_eof()

    def recv(self, n):
        while True:
            try:
                return self.tls.read(n)
            except ssl.SSLWantReadError:
                self._receive()
            except (ssl.SSLZeroReturnError, ssl.SSLEOFError):
                return b''

    def sendall(self, data):
        view = memoryview(data)
        while view:
            n = self.tls.write(view[:16384])
            view = view[n:]
            self._flush()

    def settimeout(self, value):
        self.sock.settimeout(value)

    def close(self):
        self.sock.close()


def _probe(host, port, token, password, target_host, timeout, protocol,
           target_port=443, use_tls=True):
    start = time.monotonic()
    deadline = start + timeout
    sock = None
    try:
        sock = socket.create_connection((host, port), _remaining(deadline))
        if protocol == 'socks':
            user, pwd = (token or '').encode(), (password or '').encode()
            has_creds = bool(user and user != b'none')
            sock.sendall(b'\x05\x01\x02' if has_creds else b'\x05\x01\x00')
            method_reply = _recv(sock, 2, deadline)
            if has_creds:
                if method_reply != b'\x05\x02':
                    raise OSError('SOCKS authentication method rejected')
                if not 0 < len(user) <= 255 or not 0 < len(pwd) <= 255:
                    raise ValueError('Invalid credential length')
                sock.sendall(b'\x01' + bytes([len(user)]) + user + bytes([len(pwd)]) + pwd)
                if _recv(sock, 2, deadline) != b'\x01\x00':
                    raise OSError('SOCKS authentication rejected')
            else:
                if method_reply != b'\x05\x00':
                    raise OSError('SOCKS authentication method rejected')
            domain = target_host.encode('idna')
            sock.sendall(b'\x05\x01\x00\x03' + bytes([len(domain)]) + domain + target_port.to_bytes(2, 'big'))
            version, rep, reserved, atyp = _recv(sock, 4, deadline)
            if version != 5 or rep or reserved:
                raise OSError('SOCKS CONNECT rejected')
            length = {1: 4, 4: 16}.get(atyp)
            if atyp == 3:
                length = _recv(sock, 1, deadline)[0]
            if length is None:
                raise OSError('Invalid SOCKS reply')
            _recv(sock, length + 2, deadline)
        elif protocol == 'https':
            proxy_ctx = ssl.create_default_context()
            sock.settimeout(_remaining(deadline))
            sock = proxy_ctx.wrap_socket(sock, server_hostname=host)
            auth = base64.b64encode(f'{token}:{password}'.encode()).decode()
            dest = f'{target_host}:{target_port}'
            sock.sendall((f'CONNECT {dest} HTTP/1.1\r\nHost: {dest}\r\n'
                          f'Proxy-Authorization: Basic {auth}\r\n\r\n').encode())
            header = _head(sock, deadline)
            if header.split(b'\r\n', 1)[0].split()[1:2] != [b'200']:
                raise OSError('HTTPS CONNECT rejected')
        else:
            auth = base64.b64encode(f'{token}:{password}'.encode()).decode()
            dest = f'{target_host}:{target_port}'
            sock.sendall((f'CONNECT {dest} HTTP/1.1\r\nHost: {dest}\r\n'
                          f'Proxy-Authorization: Basic {auth}\r\n\r\n').encode())
            header = _head(sock, deadline)
            if header.split(b'\r\n', 1)[0].split()[1:2] != [b'200']:
                raise OSError('HTTP CONNECT rejected')

        if use_tls:
            sock.settimeout(_remaining(deadline))
            sock = _TLSChannel(sock, target_host, deadline)
        sock.settimeout(_remaining(deadline))
        sock.sendall((f'GET / HTTP/1.1\r\nHost: {target_host}\r\n'
                      'Connection: close\r\nAccept: text/plain\r\n\r\n').encode())
        header = _head(sock, deadline)
        if header.split(b'\r\n', 1)[0].split()[1:2] != [b'200']:
            raise OSError('Probe target returned non-200 status')
        body = b''
        while True:
            sock.settimeout(_remaining(deadline))
            chunk = sock.recv(1024)
            if not chunk:
                break
            body += chunk
            if len(body) > 4096:
                raise OSError('Probe response too large')
        if b'transfer-encoding: chunked' in header.lower():
            decoded = b''
            while body:
                line, sep, body = body.partition(b'\r\n')
                size = int(line.split(b';')[0], 16)
                if not sep or size < 0 or len(body) < size + 2:
                    raise ValueError('Invalid chunked response')
                if not size:
                    break
                decoded += body[:size]
                body = body[size + 2:]
            body = decoded
        ip = str(ipaddress.ip_address(body.decode('ascii').strip()))
        return True, round((time.monotonic() - start) * 1000, 2), ip
    except (OSError, ValueError, IndexError) as exc:
        return False, None, type(exc).__name__
    finally:
        if sock is not None:
            sock.close()


def test_http_proxy(host, port, token, password='none', target_host='api.ipify.org', timeout=15, **kwargs):
    return _probe(host, port, token, password, target_host, timeout, 'http', **kwargs)


def test_socks5_proxy(host, port, token, password='none', target_host='api.ipify.org', timeout=15, **kwargs):
    return _probe(host, port, token, password, target_host, timeout, 'socks', **kwargs)


def test_https_proxy(host, port, token, password='none', target_host='api.ipify.org', timeout=15, **kwargs):
    target_port = kwargs.get('target_port', 80)
    use_tls = kwargs.get('use_tls', False)
    return _probe(host, port, token, password, target_host, timeout, 'https', target_port=target_port, use_tls=use_tls)


def test_full_proxy(host, http_port, socks_port, token, password='none', timeout=15, https_port=None):
    http = test_http_proxy(host, http_port, token, password, timeout=timeout)
    socks = test_socks5_proxy(host, socks_port, token, password, timeout=timeout)
    res = dict(http_ok=http[0], http_ms=http[1], http_result=http[2],
               socks_ok=socks[0], socks_ms=socks[1], socks_result=socks[2])
    if https_port:
        https = test_https_proxy(host, https_port, token, password, timeout=timeout)
        res.update(dict(https_ok=https[0], https_ms=https[1], https_result=https[2]))
    return res



_IP_INFO_CACHE = {}
_IP_INFO_LOCK = threading.Lock()
_IP_INFO_TTL = 300.0


def _country_code(value):
    code = str(value or "").strip().upper()
    return code if len(code) == 2 and code.isascii() and code.isalpha() else ""


def _cache_ip_info(ip, info):
    # Unknown/failed lookups must be retried, not cached as permanent geography.
    if info.get("country_code"):
        with _IP_INFO_LOCK:
            if len(_IP_INFO_CACHE) >= 1024:
                _IP_INFO_CACHE.pop(next(iter(_IP_INFO_CACHE)))
            _IP_INFO_CACHE[ip] = (time.monotonic(), info)
    return dict(info)


def _get_ipinfo_token() -> str:
    token = os.environ.get("IPINFO_TOKEN")
    if token:
        return token.strip()
    try:
        from .config import load_config
        return str(load_config().get("ipinfo_token", "")).strip()
    except Exception:
        return ""


def inspect_ip_quality(ip: str, timeout: float = 3.0) -> dict:
    """Inspect ISP quality; only verified HTTPS geography can assert a country."""
    if not ip or not isinstance(ip, str):
        return {"ip": ip, "is_residential": False, "isp": "", "org": "", "city": "", "region": "",
                "country_code": "", "country_source": ""}

    with _IP_INFO_LOCK:
        cached = _IP_INFO_CACHE.get(ip)
        if cached and time.monotonic() - cached[0] < _IP_INFO_TTL:
            return dict(cached[1])

    info = {"ip": ip, "is_residential": False, "isp": "", "org": "", "city": "", "region": "",
            "country_code": "", "country_source": ""}
    quality_from_ip_api = False
    # Keep the existing ISP preference metadata, never its plaintext country.
    try:
        url = f"http://ip-api.com/json/{ip}?fields=status,isp,org,as,hosting,city,regionName"
        req = urllib.request.Request(url, headers={"User-Agent": "curl/7.88.1"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                isp = data.get("isp", "")
                org = data.get("org", "")
                asn = data.get("as", "")
                hosting = bool(data.get("hosting", False))
                dc_kw = (
                    "gocodeit", "ionos", "hetzner", "ovh", "digitalocean", "amazon", "aws",
                    "choopa", "m247", "linode", "vultr", "quadranet", "leaseweb", "cogent",
                    "server", "hosting", "datacenter", "data center", "cloud", "zenlayer",
                    "contabo", "oracle", "microsoft", "azure", "google cloud"
                )
                text = f"{isp} {org} {asn}".lower()
                is_dc = hosting or any(k in text for k in dc_kw)
                res_kw = (
                    "comcast", "charter", "spectrum", "at&t", "verizon", "cox", "sparklight",
                    "centurylink", "lumen", "frontier", "broadband", "cable", "telecom",
                    "fiber", "pppox", "res.", "residential", "hsd1", "lightspeed"
                )
                is_res = (not is_dc) or any(k in text for k in res_kw)
                info = {
                    "ip": ip,
                    "is_residential": is_res and not hosting,
                    "is_datacenter": is_dc,
                    "isp": isp or org,
                    "org": org,
                    "city": data.get("city", ""),
                    "region": data.get("regionName", ""),
                    "country_code": "",
                    "country_source": "",
                }
                quality_from_ip_api = True
    except Exception:
        pass

    # Country is always obtained over certificate-verified HTTPS, including when
    # the optional ISP query succeeded. Reject any downgrade/foreign redirect.
    token = _get_ipinfo_token()
    ipinfo_url = f"https://ipinfo.io/{ip}/json?token={token}" if token else f"https://ipinfo.io/{ip}/json"

    def _parse_ipinfo(data):
        country = _country_code(data.get("country"))
        city = str(data.get("city") or "")
        region = str(data.get("region") or "")
        org = str(data.get("org") or "")
        hostname = str(data.get("hostname") or "")
        return country, city, region, org, hostname

    def _parse_ipwhois(data):
        if data.get("success") is not True:
            return "", "", "", "", ""
        country = _country_code(data.get("country_code"))
        city = str(data.get("city") or "")
        region = str(data.get("region") or "")
        conn = data.get("connection") or {}
        org = str(conn.get("org") or conn.get("isp") or "")
        domain = str(conn.get("domain") or "")
        return country, city, region, org, domain

    def _parse_freeipapi(data):
        country = _country_code(data.get("countryCode"))
        city = str(data.get("cityName") or "")
        region = str(data.get("regionName") or "")
        org = str(data.get("asnOrganization") or "")
        return country, city, region, org, ""

    providers = (
        ("ipinfo.io", ipinfo_url, "ipinfo.io", _parse_ipinfo),
        ("ipwho.is", f"https://ipwho.is/{ip}", "ipwho.is", _parse_ipwhois),
        ("freeipapi.com", f"https://freeipapi.com/api/json/{ip}", "freeipapi.com", _parse_freeipapi),
    )

    for source_name, source_url, expected_host, parse_fn in providers:
        try:
            req = urllib.request.Request(source_url, headers={"User-Agent": "curl/7.88.1"})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout) as resp:
                final_url = urlsplit(resp.geturl())
                if final_url.scheme != "https" or final_url.hostname != expected_host:
                    raise ValueError(f"Untrusted geography response URL from {expected_host}")
                data = json.loads(resp.read().decode())
                country, city, region, org, hostname = parse_fn(data)
                if not country:
                    continue
                if not quality_from_ip_api:
                    text = f"{org} {hostname}".lower()
                    dc_kw = ("gocodeit", "ionos", "hetzner", "ovh", "digitalocean", "amazon", "hosting", "datacenter", "cloud")
                    is_dc = any(k in text for k in dc_kw)
                    res_kw = ("comcast", "charter", "spectrum", "at&t", "verizon", "cox", "sparklight", "cable", "res.")
                    is_res = any(k in text for k in res_kw) or not is_dc
                    info.update(is_residential=is_res, is_datacenter=is_dc, isp=org,
                                org=org, city=city, region=region)
                info.update(country_code=country, country_source=source_name,
                            city=city or info.get("city", ""),
                            region=region or info.get("region", ""))
                return _cache_ip_info(ip, info)
        except Exception:
            continue

    return dict(info)

async def probe_upstream(upstream, timeout=15):
    targets = ('api.ipify.org', 'checkip.amazonaws.com', 'icanhazip.com')
    async def one(fn, port, **kw):
        last = (False, None, 'Probe failed')
        # Try primary and secondary targets, with quick retry on transient timeout
        for target in targets:
            last = await asyncio.to_thread(fn, upstream['host'], port,
                upstream['auth_token'], upstream.get('password', 'none'), target, timeout, **kw)
            if last[0]:
                return last
        # One quick retry on transient failure to avoid false-positive dead node rotation
        for target in targets[:2]:
            last = await asyncio.to_thread(fn, upstream['host'], port,
                upstream['auth_token'], upstream.get('password', 'none'), target, timeout, **kw)
            if last[0]:
                return last
        return last

    async def bounded_one(fn, port, **kw):
        # One slow leg must not consume the manager's whole probe deadline and
        # hide another leg's live exit country. Fast-failure retries remain.
        try:
            return await asyncio.wait_for(one(fn, port, **kw), timeout=timeout)
        except asyncio.TimeoutError:
            return False, None, 'Probe timeout'

    coros = [bounded_one(test_http_proxy, upstream['http_port']),
             bounded_one(test_socks5_proxy, upstream['socks_port'])]
    has_https = bool(upstream.get('https_port'))
    if has_https:
        coros.append(bounded_one(test_https_proxy, upstream['https_port']))

    results = await asyncio.gather(*coros)
    http, socks = results[0], results[1]
    https = results[2] if has_https else (True, None, '')

    ok = http[0] and socks[0] and (https[0] if has_https else True)
    err_parts = ['ok' if http[0] else http[2], 'ok' if socks[0] else socks[2]]
    if has_https:
        err_parts.append('ok' if https[0] else https[2])
    err_str = f"HTTP: {err_parts[0]}; SOCKS5: {err_parts[1]}" + (f"; HTTPS: {err_parts[2]}" if has_https else "")

    exit_ip = socks[2] if socks[0] else (http[2] if http[0] else (https[2] if https[0] else ''))
    ip_info = {}
    country_codes = {}
    if exit_ip:
        try:
            protocol_results = {'http': http, 'socks': socks}
            if has_https:
                protocol_results['https'] = https
            protocol_ips = {protocol: result[2] for protocol, result in protocol_results.items() if result[0]}
            # Hosted proxies can use different exits for different protocol legs.
            ips = list(dict.fromkeys(protocol_ips.values()))
            infos = await asyncio.gather(*(asyncio.to_thread(inspect_ip_quality, ip) for ip in ips),
                                         return_exceptions=True)
            by_ip = {ip: info if isinstance(info, dict) else {} for ip, info in zip(ips, infos)}
            ip_info = by_ip[exit_ip]
            country_codes = {protocol: by_ip[ip].get('country_code', '') for protocol, ip in protocol_ips.items()}
        except Exception:
            pass

    return dict(ok=ok, http_ok=http[0], socks_ok=socks[0],
                https_ok=https[0] if has_https else True,
                exit_ip=exit_ip,
                isp=ip_info.get("isp", ""),
                is_residential=bool(ip_info.get("is_residential", False)),
                city=ip_info.get("city", ""),
                region=ip_info.get("region", ""),
                country_code=ip_info.get("country_code", ""),
                country_source=ip_info.get("country_source", ""),
                country_codes=country_codes,
                latency_ms=max(http[1] or 0, socks[1] or 0, (https[1] or 0) if has_https else 0),
                error='' if ok else err_str)


async def probe_control():
    """Detect local network/probe-service outage before spending new proxy slots."""
    def check():
        for host in ('api.ipify.org', 'checkip.amazonaws.com'):
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(f'https://{host}/', timeout=4) as response:
                    ipaddress.ip_address(response.read(128).decode().strip())
                    return True
            except (OSError, ValueError):
                pass
        return False
    return await asyncio.to_thread(check)
