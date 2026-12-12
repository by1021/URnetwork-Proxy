"""Hosted proxy allocation across independent URnetwork accounts."""
import random
import re
import threading
import time
from collections import deque

from .client import ApiError
from .config import CREDENTIAL_FIELDS


class AccountPool:
    is_account_pool = True

    @staticmethod
    def account_id(key):
        return key.split(".", 2)[1] if key.startswith("pool.") and key.count(".") >= 2 else ""

    def __init__(self, rows, build_client, base_config, legacy_client, previous=None):
        self._lock = threading.RLock()
        self.clients = {}
        self.legacy_client = legacy_client
        self.api_base = base_config.get('api_base_url', legacy_client.api_base).rstrip('/')
        self._attempts, self._retry_at = {}, {}
        for row in rows:
            key = row['id']
            if previous is not None and key in previous.clients and previous.api_base == self.api_base:
                client = previous.clients[key][1]
                self._attempts[key] = previous._attempts[key]
                if key in previous._retry_at:
                    self._retry_at[key] = previous._retry_at[key]
            else:
                client = build_client({**base_config, **dict.fromkeys(CREDENTIAL_FIELDS, ''), **row})
                self._attempts[key] = deque()
            self.clients[key] = (row['name'], client)

    def _request(self, *args, **kwargs):
        """Location catalog reads may use any working account."""
        for _, client in self.clients.values():
            try:
                return client._request(*args, **kwargs)
            except (RuntimeError, ValueError):
                continue
        raise ApiError(0, 'account-pool-unavailable')

    @staticmethod
    def _key(account_id, client_id):
        return f'pool.{account_id}.{client_id}'

    def _owner(self, key):
        if not key.startswith('pool.') or key.count('.') < 2:
            return self.legacy_client, key
        _, account_id, client_id = key.split('.', 2)
        if account_id not in self.clients:
            raise ApiError(0, 'proxy-owner-unavailable')
        return self.clients[account_id][1], client_id

    def get_proxy_capabilities(self):
        # The allocator, not the gateway's single-account logic, enforces each limit.
        return dict(known=True, plan='pool', active_limit=None, creates_per_minute=400)

    def list_proxy_ids(self):
        # The gateway checks internal ownership separately; exact upstream inventories
        # are checked per account immediately before each creation, not aggregated here.
        return []

    def list_proxies(self):
        records = []
        for key, (_, client) in self.clients.items():
            try:
                records.extend(dict(row, client_id=self._key(key, row['client_id']))
                               for row in client.list_proxies() if row.get('client_id'))
            except (RuntimeError, ValueError):
                continue
        return records

    def get_account_status(self):
        rows = []
        for key, (name, client) in self.clients.items():
            try:
                row = client.get_account_status()
                row['plan'] = client.get_proxy_capabilities().get('plan', '')
            except (RuntimeError, ValueError):
                row = {'unavailable': True}
            rows.append(dict(row, id=key, name=name))
        return {'accounts': rows}

    def create_proxy(self, **kwargs):
        with self._lock:
            candidates, identities = [], set()
            now = time.monotonic()
            keys = list(self.clients)
            random.shuffle(keys)
            for key in keys:
                if self._retry_at.get(key, 0) > now:
                    continue
                _, client = self.clients[key]
                try:
                    caps = client.get_proxy_capabilities()
                    if not caps.get('known'):
                        continue
                    identity = client.network_info.get('network_id')
                    if identity and identity in identities:
                        continue
                    ids = client.list_proxy_ids()
                    used = len(set(ids))
                except (RuntimeError, ValueError):
                    continue
                attempts = self._attempts[key]
                while attempts and attempts[0] <= now - 60:
                    attempts.popleft()
                limit = caps.get('active_limit')
                if (limit is not None and used >= limit) or len(attempts) >= caps['creates_per_minute']:
                    continue
                if identity:
                    identities.add(identity)
                candidates.append((not caps['is_pro'], used, key, client))
            candidates.sort(key=lambda row: row[:2])
            for _, _, key, client in candidates:
                self._attempts[key].append(time.monotonic())
                try:
                    upstream = client.create_proxy(**kwargs)
                except ApiError as exc:
                    self._retry_at[key] = time.monotonic() + max(5, min(3600, exc.retry_after),
                                                               60 if exc.status == 429 else 0)
                    # A transport/server failure may have created a proxy. Do not replay.
                    if exc.status == 0 or (exc.status >= 500 and not exc.code):
                        raise
                    continue
                cid = upstream.get('client_id') if isinstance(upstream, dict) else None
                if not isinstance(cid, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,210}', cid):
                    raise ApiError(0, 'invalid-proxy-id')
                return dict(upstream, client_id=self._key(key, cid), account_id=key)
            raise ApiError(0, 'account-pool-unavailable')

    def note_unusable_proxy(self, client_id):
        """Give other eligible accounts a turn after a failed creation probe."""
        key = self.account_id(client_id)
        if key:
            with self._lock:
                self._retry_at[key] = max(self._retry_at.get(key, 0), time.monotonic() + 10)

    def remove_proxy(self, client_id):
        client, remote_id = self._owner(client_id)
        return client.remove_proxy(remote_id)

    def rotate_proxy_exit(self, client_id):
        client, remote_id = self._owner(client_id)
        return client.rotate_proxy_exit(remote_id)
