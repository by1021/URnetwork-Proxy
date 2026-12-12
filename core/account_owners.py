"""Stable owner IDs and private recovery credentials for hosted proxy cleanup."""
import json
from pathlib import Path
from uuid import uuid4

from .account_pool import AccountPool
from .client import ApiError
from .config import CREDENTIAL_FIELDS, POOL_FIELDS, pool_credentials, pool_view
from .storage import atomic_json


class AccountOwners:
    def __init__(self, path, build_client):
        self.path = Path(path)
        self.build_client = build_client
        self.records = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}

    @staticmethod
    def _record(config, row):
        return dict(api_base_url=config['api_base_url'], **{k: row[k] for k in CREDENTIAL_FIELDS if k in row})

    def plan(self, config):
        """Register old and new owners before committing a runtime configuration."""
        records = dict(self.records)
        for old in config.get('accounts', []):
            record = self._record(config, old)
            if old['id'] in records and records[old['id']] != record:
                raise ValueError('旧账号 ID 与已登记归属冲突')
            records[old['id']] = record
        if config.get("accounts") and not any(config.get(k) for k in POOL_FIELDS):
            self._store(records)
            return config["accounts"]
        rows = []
        for i, creds in enumerate(pool_credentials(pool_view(config)), 1):
            record = self._record(config, creds)
            key = next((key for key, saved in records.items() if saved == record), None)
            if key is None:
                key = uuid4().hex
                records[key] = record
            rows.append(dict(id=key, name=creds.get('email') or f'助记词账号 {i}', **creds))
        self._store(records)
        return rows

    def _store(self, records):
        if records != self.records:
            atomic_json(self.path, records)
            self.records = records

    def remove(self, key):
        owner = AccountPool.account_id(key)
        record = self.records.get(owner)
        if record is None:
            raise ApiError(0, 'proxy-owner-unavailable')
        return self.build_client(record).remove_proxy(key.split('.', 2)[2])

    def retain(self, active_ids, owned_ids):
        retained = set(active_ids) | {AccountPool.account_id(cid) for cid in owned_ids}
        self._store({key: row for key, row in self.records.items() if key in retained})
