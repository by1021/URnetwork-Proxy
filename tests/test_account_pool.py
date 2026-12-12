import asyncio
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from core.account_pool import AccountPool
from core.account_owners import AccountOwners
from core.client import ApiError
from core.config import ConfigError, KEEP_SECRET, pool_credentials, validate_config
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

    def test_multiline_credentials_round_trip_and_legacy_projection(self):
        cfg = validate_config({'accounts': [{'id': 'a', 'seedphrase': 'example words'},
                                            {'id': 'b', 'api_key': 'retired-secret'}], 'web_password': 'hidden'})
        with tempfile.TemporaryDirectory() as root:
            editor = ConfigEditor(Path(root) / 'config.json', Path(root) / 'legacy.json', cfg)
            view = editor.redacted(cfg)
            self.assertEqual(view['account_seedphrases'], 'example words')
            self.assertNotIn('accounts', view)
            self.assertEqual(view['web_password'], KEEP_SECRET)
            view['account_passwords'] = 'one@example.test&secret&part\n\ntwo@example.test&other'
            updated = editor.prepare({'config': view}, cfg)
            self.assertNotIn('accounts', updated)
            self.assertEqual(pool_credentials(updated)[1]['password'], 'secret&part')
            view['account_passwords'] += '\nONE@example.test&different'
            with self.assertRaisesRegex(ConfigError, '第 4 行账号重复'):
                editor.prepare({'config': view}, cfg)

    def test_removed_owner_cleanup_survives_reload(self):
        account = Account('owner')
        with tempfile.TemporaryDirectory() as root:
            journal = Path(root) / 'account_owners.json'
            owners = AccountOwners(journal, lambda config: account)
            cfg = validate_config({'account_passwords': 'email@example.test&password&suffix'})
            owner, = owners.plan(cfg)
            handle = f"pool.{owner['id']}.node-7"
            account.ids.add('node-7')
            owners.retain([], [handle])
            restored = AccountOwners(journal, lambda config: account)
            self.assertEqual(restored.records[owner['id']]['password'], 'password&suffix')
            restored.remove(handle)
            self.assertEqual(account.removed, ['node-7'])
            restored.retain([], [])
            self.assertEqual(restored.records, {})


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

    async def test_panel_hot_reload_keeps_healthy_lines_and_reaps_removed_owner(self):
        from core.config import DEFAULT_CONFIG
        from core.web_server import ManagementApp

        accounts = {key: Account(key) for key in 'abc'}
        legacy = Account('legacy')
        legacy._lock = threading.RLock()
        legacy.timeout = 15

        def build(cfg):
            return accounts.get(cfg.get('seedphrase'), legacy)

        async def probe(upstream):
            return sample('US', '203.0.113.42')

        class FixtureManager(GatewayManager):
            @property
            def _relay_factory(self):
                return FixtureRelay

            @_relay_factory.setter
            def _relay_factory(self, value):
                pass

        with tempfile.TemporaryDirectory() as root, patch('core.web_server.build_client', side_effect=build):
            path = Path(root)
            manager = FixtureManager(legacy, path / 'gateways.json', probe=probe)
            app = ManagementApp({**DEFAULT_CONFIG, 'account_seedphrases': 'a\nb'}, path,
                                config_path=path / 'config.json', manager=manager, client=legacy)
            manager.client = app.client
            await manager.initialize()
            try:
                gateway = await manager.create_gateway(dict(enabled=True, residential_only=False, pool_size=2, port=31182))
                gid = gateway['id']
                async def state_ready():
                    for _ in range(100):
                        row, = await manager.list_gateways()
                        if row['pool_ready'] == 2:
                            return row
                        await asyncio.sleep(.02)
                    self.fail('expected 2 ready lines')

                async def save(text):
                    view = app.configuration()
                    return await app.update_configuration({'revision': view['revision'], 'config': {
                        **view['config'], 'account_seedphrases': text}})

                before = await state_ready()
                relay = manager._gateways[gid].relay
                original = {row['client_id'] for row in before['upstreams']}
                prev_ids = {id(client): key for key, (_, client) in app.client.clients.items()}
                await save('b\na\nc')
                self.assertEqual({row['client_id'] for row in (await state_ready())['upstreams']}, original)
                self.assertEqual(manager._gateways[gid].relay, relay)
                with patch.object(app.config_editor, 'save', side_effect=OSError('fixture')):
                    with self.assertRaises(OSError):
                        await save('b\nc')
                self.assertEqual(len(app.client.clients), 3)
                result = await save('b\nc')
                self.assertEqual(result['config']['account_seedphrases'], 'b\nc')
                self.assertEqual(manager._gateways[gid].relay, relay)
                self.assertTrue(any(row['client_id'].startswith(f'pool.{prev_ids[id(accounts["b"])]}.')
                                    for row in (await state_ready())['upstreams']))
                await manager._cleanup_due()
                self.assertEqual(accounts['a'].removed, ['node-1'])
                self.assertEqual(accounts['b'].removed, [])
                self.assertNotIn(prev_ids[id(accounts['a'])], app.owners.records)
                self.assertEqual(accounts['c'].count, 1)
            finally:
                await manager.close()
                app.close()
