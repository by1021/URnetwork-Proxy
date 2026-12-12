import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from core.account_pool import AccountPool
from core.client import ApiError
from core.config import KEEP_SECRET, validate_config
from core.config_editor import ConfigEditor
from core.gateway import GatewayManager
from test_gateway_country import FixtureRelay, sample


class Account:
    api_base = 'https://fixture.invalid'

    def __init__(self, key, limit=1, pro=False):
        self.network_info = {'network_id': key}
        self.limit, self.pro = limit, pro
        self.ids, self.removed = set(), []
        self.count = 0
        self.down = False

    def get_proxy_capabilities(self):
        if self.down:
            raise ApiError(401)
        return dict(known=True, active_limit=self.limit, creates_per_minute=5, is_pro=self.pro,
                    plan='pro' if self.pro else 'free')

    def list_proxy_ids(self):
        return sorted(self.ids)

    def create_proxy(self, **kwargs):
        self.count += 1
        cid = f'node-{self.count}'
        self.ids.add(cid)
        return dict(client_id=cid, host='127.0.0.1', http_port=1)

    def remove_proxy(self, cid):
        if self.down:
            raise ApiError(401)
        self.ids.discard(cid)
        self.removed.append(cid)
        return {'ok': True}

    def get_account_status(self):
        if self.down:
            raise ApiError(401)
        return {'remaining_gib': 3}


def pool_for(accounts):
    return AccountPool([dict(id=key, name=key, api_key=key) for key in accounts],
                       lambda cfg: accounts[cfg['api_key']], {}, Account('legacy'))


class AccountPoolTests(unittest.TestCase):
    def test_pro_first_then_free_respecting_external_usage(self):
        accounts = dict(a=Account('a'), b=Account('b'), p=Account('p', 2, True))
        accounts['a'].ids.add('external')
        pool = pool_for(accounts)
        rows = [pool.create_proxy() for _ in range(3)]
        self.assertEqual([r['account_id'] for r in rows], ['p', 'p', 'b'])
        with self.assertRaises(ApiError):
            pool.create_proxy()
        pool_for(accounts).remove_proxy(rows[-1]['client_id'])
        self.assertEqual(accounts['b'].removed, ['node-1'])
        self.assertIn('node-1', accounts['p'].ids)
        self.assertEqual(accounts['a'].ids, {'external'})
        accounts['a'].down = True
        statuses = {r['id']: r for r in pool.get_account_status()['accounts']}
        self.assertTrue(statuses['a']['unavailable'])
        self.assertEqual(statuses['b']['remaining_gib'], 3)

    def test_nested_credentials_round_trip_by_id(self):
        cfg = validate_config({'accounts': [{'id': 'a', 'api_key': 'one'}, {'id': 'b', 'jwt_token': 'two'}]})
        with tempfile.TemporaryDirectory() as root:
            editor = ConfigEditor(Path(root) / 'config.json', Path(root) / 'legacy.json', cfg)
            redacted = editor.redacted(cfg)
            self.assertEqual(redacted['accounts'][0]['api_key'], KEEP_SECRET)
            redacted['accounts'].reverse()
            self.assertEqual(editor.prepare({'config': redacted}, cfg)['accounts'], cfg['accounts'][::-1])


class PoolRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_three_free_failover_and_recovery(self):
        accounts = {key: Account(key) for key in 'abc'}
        pool = pool_for(accounts)

        async def probe(upstream):
            key = upstream['account_id']
            return {'ok': False} if accounts[key].down else sample('US', f'203.0.113.{ord(key)}')

        with tempfile.TemporaryDirectory() as root:
            manager = GatewayManager(pool, Path(root) / 'gateways.json', probe=probe, relay_factory=FixtureRelay)
            await manager.initialize()
            try:
                async def ready(count):
                    for _ in range(200):
                        row, = await manager.list_gateways()
                        if row['pool_ready'] == count:
                            return row
                        await asyncio.sleep(.01)
                    self.fail(f'expected {count} ready, got {row}')

                await manager.create_gateway(dict(name='Pool', enabled=True, residential_only=False, pool_size=3))
                row = await ready(3)
                self.assertEqual({m['account_id'] for m in row['upstreams']}, set('abc'))
                gid, old = row['id'], row['active_client_id']
                owner = pool.account_id(old)
                accounts[owner].down = True
                with patch.object(manager, '_control_available', new=AsyncMock(return_value=True)):
                    await manager.check_gateway(gid)
                row = await ready(2)
                self.assertNotEqual(row['active_client_id'], old)
                self.assertEqual(row['pool_target'], 3)
                active = row['active_client_id']
                runtime = manager._gateways[gid]
                if runtime.filler is not None:
                    await runtime.filler
                accounts[owner].down = False
                manager._owned[old].due = 0
                await manager._cleanup_due()
                runtime.next_create = manager._global_next_create = 0
                await manager._fill_pool(runtime, runtime.generation)
                row = await ready(3)
                self.assertEqual(row['active_client_id'], active)
                self.assertIn('node-1', accounts[owner].removed)
            finally:
                await manager.close()
