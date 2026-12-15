import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from core.client import ApiError, URClient
from core.gateway import _Owned
from core.web_server import ApiProblem, ManagementApp
from test_gateway_country import FixtureRelay, sample


class FixtureClient(URClient):
    def __init__(self, config):
        super().__init__(api_base='https://fixture.invalid')
        self.ids = set()
        self.failed = set()
        self.disappeared = set()
        self.list_error = False
        self.calls = []

    def get_proxy_capabilities(self):
        return dict(known=True, active_limit=1, creates_per_minute=5, is_pro=False)

    def create_proxy(self, **kwargs):
        self.ids.add('managed')
        return dict(client_id='managed', host='127.0.0.1', http_port=80)

    def _request(self, path, method='GET', body=None, **kwargs):
        self.calls.append((path, method, body))
        if (path, method) == ('/network/proxies', 'GET'):
            if self.list_error:
                raise ApiError(401, 'private fixture value')
            return {'clients': [{'client_id': cid} for cid in sorted(self.ids)]}
        if (path, method) == ('/network/remove-client', 'POST'):
            cid = body['client_id']
            if cid in self.failed:
                return {'ok': False}
            self.ids.remove(cid)
            if cid in self.disappeared:
                raise ApiError(404)
            return {}
        raise AssertionError(f'unexpected request: {path}')


class ProxyCleanupTests(unittest.TestCase):
    def app(self, **config):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with patch('core.web_server.build_client', FixtureClient):
            app = ManagementApp(config, root / 'state', config_path=root / 'config.json')
        app.start()
        self.addCleanup(app.close)
        return app

    @staticmethod
    def clean(app):
        return app.dispatch('POST', '/api/proxies/clean', '', {})

    def test_pool_cleans_all_current_accounts_and_verifies_empty(self):
        app = self.app(account_seedphrases='test words one\ntest words two', api_key='legacy')
        clients = [client for _, client in app.client.clients.values()] + [app.legacy_client]
        for client in clients:
            client.ids = {'hosted-proxy'}
        clients[0].disappeared.add('hosted-proxy')
        result = self.clean(app)
        self.assertTrue(result['ok'])
        self.assertEqual(result['proxies_removed'], 2)
        self.assertEqual([row['remaining'] for row in result['accounts']], [0, 0, 0])
        for client in clients:
            self.assertEqual(client.ids, set())
            self.assertEqual([call[0] for call in client.calls],
                             ['/network/proxies', '/network/remove-client', '/network/proxies'])
        self.assertTrue(self.clean(app)['ok'])

    def test_partial_failures_do_not_stop_other_accounts_or_leak_errors(self):
        app = self.app(account_seedphrases='test words one\ntest words two\ntest words three')
        first, second, third = [client for _, client in app.client.clients.values()]
        first.list_error = True
        second.ids = {'retained'}
        second.failed.add('retained')
        third.ids = {'deleted'}
        result = self.clean(app)
        self.assertFalse(result['ok'])
        self.assertEqual(result['proxies_removed'], 1)
        self.assertEqual([row['remaining'] for row in result['accounts']], [None, 1, 0])
        self.assertNotIn('private fixture value', repr(result))

    def test_legacy_and_mutation_guards(self):
        app = self.app(api_key='legacy')
        app.legacy_client.ids = {'legacy-proxy'}
        app.gateway_operations = 1
        with self.assertRaises(ApiProblem) as busy:
            self.clean(app)
        self.assertEqual(busy.exception.code, 409)
        app.gateway_operations = 0
        with patch.object(app.manager, 'list_gateways', return_value=[{'enabled': True, 'id': 'g'}]):
            with self.assertRaises(ApiProblem) as enabled:
                self.clean(app)
        self.assertIn('停用', enabled.exception.message)
        self.assertFalse(app.legacy_client.calls)
        self.assertEqual(self.clean(app)['proxies_removed'], 1)

    def test_confirmed_cleanup_stops_gateway_and_preserves_config(self):
        app = self.app(account_seedphrases='test words')
        app.manager._relay_factory = FixtureRelay
        app.manager._probe = AsyncMock(return_value=sample('US'))
        gateway = app.call(app.manager.create_gateway(dict(enabled=True, name='Keep', pool_size=1)))
        self.assertEqual(gateway['pool_ready'], 1)
        client = next(iter(app.client.clients.values()))[1]
        client.ids.add('external')
        result = app.dispatch('POST', '/api/proxies/clean', '', {'stop_gateways': True})
        self.assertTrue(result['ok'])
        self.assertEqual(result['gateways_stopped'], 1)
        self.assertFalse(client.ids)
        state = json.loads(app.manager.state_path.read_text())
        self.assertFalse(state['owned'])
        stored, = state['gateways']
        self.assertEqual(stored['name'], 'Keep')
        self.assertFalse(stored['enabled'])
        row, = app.call(app.manager.list_gateways())
        self.assertEqual(row['last_error'], '')

    def test_only_verified_missing_ids_leave_the_journal(self):
        app = self.app(account_seedphrases='fixture one\nfixture two')
        (first, (_, a)), (second, (_, b)) = app.client.clients.items()
        a.ids = {'removed', 'retained'}
        a.failed.add('retained')
        b.list_error = True
        orphan = 'pool.retired.untouched'
        retained = {f'pool.{first}.retained', f'pool.{second}.unknown', orphan}

        async def seed():
            for cid in retained | {f'pool.{first}.removed'}:
                app.manager._owned[cid] = _Owned('old', due=float('inf'))
            app.manager._persist()

        app.call(seed())
        self.assertFalse(self.clean(app)['ok'])
        state = json.loads(app.manager.state_path.read_text())
        self.assertEqual({row['client_id'] for row in state['owned']}, retained)
