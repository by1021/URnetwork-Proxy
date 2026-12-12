"""Regression fixtures for the live Free plan and HTTP-only hosted proxy contract."""
import asyncio
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from core import checker
from core.client import ApiError, URClient
from core.gateway import GatewayManager
from core.multiplexer import MixedProxyServer
from core.protocol import ProxyError
from test_gateway_country import FixtureRelay


class FreeAccount(URClient):
    def __init__(self, occupied=False):
        super().__init__()
        self.ids = {'external'} if occupied else set()
        self.fail_inventory = False
        self.creates = 0
        self.removed = []

    def _request(self, path, method='GET', body=None, **kwargs):
        if path == '/subscription/balance':
            return {'plan_label': 'Free', 'active_transfer_balances': []}
        if path == '/network/proxies':
            if self.fail_inventory:
                raise ApiError(503)
            return {'clients': [{'client_id': cid} for cid in sorted(self.ids)]}
        if path == '/network/auth-client' and method == 'POST':
            self.creates += 1
            if self.ids:
                raise ApiError(200, 'rejected', code='client_limit_exceeded')
            cid = f'managed-{self.creates}'
            self.ids.add(cid)
            return {'client_id': cid, 'proxy_config_result': {
                'proxy_host': 'proxy.example.test', 'auth_token': 'fixture-token',
                'http_proxy_port': 18080, 'https_proxy_port': 18443, 'socks_proxy_port': 0,
                'http_proxy_url': 'http://proxy.example.test:18080',
                'https_proxy_url': 'https://proxy.example.test:18443', 'socks_proxy_url': '',
            }}
        if path == '/network/remove-client' and method == 'POST':
            self.removed.append(body['client_id'])
            self.ids.remove(body['client_id'])
            return {'ok': True}
        raise AssertionError(f'unexpected request: {method} {path}')


class OfficialContractTests(unittest.TestCase):
    def test_capability_counts_and_unknown_inventory_do_not_infer_free_slots(self):
        client = FreeAccount()
        caps = client.get_proxy_capabilities()
        self.assertEqual((caps['plan'], caps['active_limit']), ('free', 1))
        self.assertTrue(caps['known'])
        with patch.object(client, '_request', side_effect=ApiError(404)) as request:
            with self.assertRaises(ApiError):
                client.list_proxy_ids()
            request.assert_called_once_with('/network/proxies')

    def test_create_response_with_absent_socks_field_has_no_socks_address(self):
        client = FreeAccount()
        original = client._request

        def request(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[0] == '/network/auth-client':
                del result['proxy_config_result']['socks_proxy_port']
                del result['proxy_config_result']['socks_proxy_url']
            return result

        with patch.object(client, '_request', side_effect=request):
            row = client.create_proxy(residential_only=False)
        self.assertFalse(row['socks_port'])
        self.assertFalse(row.get('standard_socks5'))
        self.assertNotIn('curl_socks5', row['test_commands'])


    def test_account_status_calculation_holds_the_client_session_lock(self):
        client = FreeAccount()
        original = client._capabilities_from_balance
        other_thread_could_enter = []

        def calculate(balance):
            def contender():
                entered = client._lock.acquire(blocking=False)
                other_thread_could_enter.append(entered)
                if entered:
                    client._lock.release()

            thread = threading.Thread(target=contender)
            thread.start()
            thread.join(1)
            return original(balance)

        with patch.object(client, '_capabilities_from_balance', side_effect=calculate):
            client.get_account_status()
        self.assertEqual(other_thread_could_enter, [False])

    def test_cli_lists_available_endpoints_instead_of_port_zero(self):
        from main import proxy_endpoints
        result = proxy_endpoints({'host': 'proxy.example.test', 'http_port': 18080,
                                  'https_port': 18443, 'socks_port': 0})
        self.assertIn('HTTP proxy.example.test:18080', result)
        self.assertIn('HTTPS proxy.example.test:18443', result)
        self.assertNotIn('SOCKS5', result)
        self.assertNotIn(':0', result)


class ProtocolProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_checker_verifies_only_offered_protocols_and_each_exit_country(self):
        with patch.object(checker, 'test_http_proxy', return_value=(True, 2, '203.0.113.1')), \
             patch.object(checker, 'test_https_proxy', return_value=(True, 4, '203.0.113.2')), \
             patch.object(checker, 'test_socks5_proxy', return_value=(False, None, 'dial:OSError')) as socks, \
             patch.object(checker, 'inspect_ip_quality', return_value={'country_code': 'US'}):
            result = await checker.probe_upstream(dict(host='proxy.example.test', auth_token='fixture-token',
                                                       http_port=18080, https_port=18443, socks_port=0))
        socks.assert_not_called()
        self.assertTrue(result['ok'])
        self.assertIsNone(result['socks_ok'])
        self.assertEqual(result['country_codes'], {'http': 'US', 'https': 'US'})

    async def test_real_probe_reports_a_sanitized_dial_failure(self):
        with patch('socket.create_connection', side_effect=TimeoutError('fixture-private-message')):
            result = await checker.probe_upstream(dict(host='proxy.example.test', auth_token='fixture-token',
                                                       http_port=18080, socks_port=0))
        self.assertEqual(result['probe_errors'], {'http': 'dial:TimeoutError'})
        self.assertNotIn('fixture-private-message', repr(result))

    async def test_socks_prefers_native_before_candidate_limit_and_falls_back_to_http(self):
        rows = [{'client_id': str(i), 'http_port': 18080, 'socks_port': 0} for i in range(3)]
        rows.append({'client_id': 'supports-socks', 'http_port': 18080, 'socks_port': 11080})
        relay = MixedProxyServer('127.0.0.1', 0, lambda: rows[0], get_candidates=lambda: rows)
        with patch('core.multiplexer.open_tunnel', new_callable=AsyncMock, return_value=(None, None)) as dial:
            selected, _, _ = await relay._connect_candidates('target.example.test', 443, socks=True)
            self.assertEqual(selected['client_id'], 'supports-socks')
            self.assertEqual(dial.await_count, 1)
            self.assertEqual(dial.await_args.kwargs['protocol'], 'socks')
            rows.pop()
            dial.reset_mock()
            selected, _, _ = await relay._connect_candidates('target.example.test', 443, socks=True)
            self.assertEqual(selected['client_id'], '0')
            self.assertEqual(dial.await_args.kwargs['protocol'], 'http')
            rows[:] = [{'client_id': 'no-ports'}]
            dial.reset_mock()
            with self.assertRaises(ProxyError):
                await relay._connect_candidates('target.example.test', 443, socks=True)
            dial.assert_not_awaited()


class FreeGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.client = FreeAccount()
        self.now = 1000.0
        self.probe_ok = True
        self.country = 'US'

        async def probe(upstream):
            code = self.country
            return {'ok': self.probe_ok, 'http_ok': self.probe_ok, 'https_ok': self.probe_ok, 'socks_ok': None,
                    'exit_ip': '203.0.113.1' if self.probe_ok else '', 'country_code': code,
                    'country_codes': {'http': code, 'https': code} if self.probe_ok else {},
                    'probe_errors': {} if self.probe_ok else {'http': 'connect:TimeoutError'}}

        self.manager = GatewayManager(self.client, Path(self.tmp.name) / 'gateways.json',
                                      probe=probe, relay_factory=FixtureRelay)
        self.manager._clock = lambda: self.now
        self.manager._control_available = AsyncMock(return_value=True)
        await self.manager.initialize()

    async def asyncTearDown(self):
        await self.manager.close()
        self.tmp.cleanup()

    async def create(self):
        return await self.manager.create_gateway({'name': 'Free test', 'enabled': True, 'residential_only': False,
                                                  'country_code': 'US', 'location_id': 'us-country', 'mode': 'country'})

    async def test_free_full_refreshes_without_creating_or_removing_and_can_recover(self):
        self.client.ids.add('external')
        row = await self.create()
        gid = row['id']
        self.assertEqual(self.client.creates, 0)
        self.assertEqual((row['pool_size'], row['pool_target'], row['pool_ready']), (3, 1, 0))
        self.assertEqual((row['account_proxy_used'], row['account_proxy_limit'], row['account_external_proxies']), (1, 1, 1))
        self.assertEqual(row['last_error'], 'account_proxy_limit')
        self.assertIsNotNone(row['next_create_at'])
        for delta in (10, 30, 35):
            self.now += delta
            row = await self.manager.check_gateway(gid)
            self.assertEqual(row['last_error'], 'account_proxy_limit')
        self.assertEqual((self.client.creates, self.client.removed), (0, []))
        self.client.ids.clear()  # Simulate the operator freeing the fixture slot outside this app.
        self.now += 61
        row = await self.manager.check_gateway(gid)
        self.assertEqual(row['pool_ready'], 1)
        self.assertEqual(self.client.creates, 1)

    async def test_uncertain_inventory_does_not_burn_a_create(self):
        self.client.fail_inventory = True
        row = await self.create()
        self.assertEqual(self.client.creates, 0)
        self.assertIsNone(row['account_proxy_used'])
        self.assertEqual(row['last_error'], 'account_proxy_inventory_unavailable')

    async def test_remote_limit_reason_survives_backoff(self):
        original = self.client._request

        def request(path, *args, **kwargs):
            if path == '/network/auth-client':
                self.client.creates += 1
                raise ApiError(200, 'rejected', code='client_limit_exceeded')
            return original(path, *args, **kwargs)

        with patch.object(self.client, '_request', side_effect=request):
            row = await self.create()
            self.assertEqual(row['last_error'], 'client_limit_exceeded')
            self.now += 30
            row = await self.manager.check_gateway(row['id'])
        self.assertEqual(row['last_error'], 'client_limit_exceeded')
        self.assertEqual(row['status'], 'backoff')
        self.assertIsNotNone(row['next_create_at'])
        self.assertEqual(self.client.creates, 1)

    async def test_balance_failure_keeps_the_free_single_node_health_policy(self):
        row = await self.create()
        g = self.manager._gateways[row['id']]
        original = self.client._request

        def request(path, *args, **kwargs):
            if path == '/subscription/balance':
                raise ApiError(503)
            return original(path, *args, **kwargs)

        self.client._capability_cache = None
        self.now += 61
        with patch.object(self.client, '_request', side_effect=request):
            await self.manager._refresh_capabilities()
            self.manager._on_upstream_result(g, g.upstream['client_id'], False, 'dial', g.generation)
        observed = (await self.manager.list_gateways())[0]
        self.assertEqual((observed['pool_ready'], observed['pool_target']), (1, 1))
        self.assertIsNone(observed['account_proxy_used'])
        self.assertEqual(observed['active_client_id'], row['active_client_id'])
        self.assertEqual(self.client.removed, [])

    async def test_retry_refreshes_cached_empty_inventory_before_posting(self):
        original = self.client._request

        def request(path, *args, **kwargs):
            if path == '/network/auth-client' and self.client.creates == 0:
                self.client.creates += 1
                raise ApiError(503)
            return original(path, *args, **kwargs)

        with patch.object(self.client, '_request', side_effect=request):
            row = await self.create()
            self.assertEqual(row['account_proxy_used'], 0)
            self.client.ids.add('external')
            self.now += 20  # Past the create backoff, but inside the plan cache TTL.
            row = await self.manager.check_gateway(row['id'])
        self.assertEqual(self.client.creates, 1)
        self.assertEqual((row['account_proxy_used'], row['last_error']), (1, 'account_proxy_limit'))
        self.assertEqual(self.client.removed, [])

    async def test_inventory_read_racing_own_cleanup_does_not_count_a_foreign_proxy(self):
        row = await self.create()
        gid = row['id']
        original = self.client.list_proxy_ids
        entered, release = threading.Event(), threading.Event()

        def list_ids():
            ids = original()
            entered.set()
            if not release.wait(2):
                raise TimeoutError
            return ids

        self.now += 61
        with patch.object(self.client, 'list_proxy_ids', side_effect=list_ids):
            update = asyncio.create_task(self.manager._refresh_capabilities())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                await self.manager.stop_gateway(gid)
                await self.manager._cleanup_due()
                self.assertEqual(self.client.ids, set())
            finally:
                release.set()
                await update
        row = (await self.manager.list_gateways())[0]
        self.assertEqual((row['account_proxy_used'], row['account_external_proxies']), (0, 0))

    async def test_account_change_fences_an_already_approved_allocation(self):
        check = self.manager._can_create

        async def change_after_check(*args, **kwargs):
            accepted = await check(*args, **kwargs)
            self.manager.invalidate_proxy_capabilities()
            return accepted

        with patch.object(self.manager, '_can_create', side_effect=change_after_check):
            row = await self.create()
        self.assertEqual(self.client.creates, 0)
        self.assertEqual(row['last_error'], 'account_proxy_inventory_unavailable')

    async def test_free_single_validated_upstream_does_not_refill_or_reclaim_on_rotate(self):
        row = await self.create()
        gid = row['id']
        self.assertEqual((row['pool_status'], row['pool_ready'], row['pool_target']), ('ready', 1, 1))
        self.assertEqual(row['supported_protocols'], ['http', 'https', 'socks5'])
        self.assertIsNone(self.manager._gateways[gid].filler)
        unchanged = await self.manager.rotate_gateway(gid)
        self.assertEqual(unchanged['active_client_id'], row['active_client_id'])
        self.assertEqual((unchanged['status'], unchanged['last_error'], unchanged['pool_error']),
                         ('running', '', 'account_proxy_limit'))
        self.assertEqual((self.client.creates, self.client.removed), (1, []))

    async def test_free_reclaims_only_own_failed_node_after_threshold(self):
        row = await self.create()
        gid = row['id']
        self.probe_ok = False
        for _ in range(2):
            row = await self.manager.check_gateway(gid)
            self.assertEqual(self.client.removed, [])
        self.assertEqual(row['probe_errors'], {'http': 'connect:TimeoutError'})
        self.assertTrue(any(event.get('probe_errors') == row['probe_errors'] for event in self.manager.events()))
        row = await self.manager.check_gateway(gid)
        self.assertEqual(self.client.removed[0], 'managed-1')
        self.assertEqual(self.client.creates, 2)
        self.assertEqual(row['pool_ready'], 0)

    async def test_free_country_validation_still_rejects_a_mismatch(self):
        self.country = 'VN'
        row = await self.create()
        self.assertEqual(row['pool_ready'], 0)
        self.assertEqual(row['last_error'], 'exit_country_mismatch')
        self.assertTrue(self.client.removed)


if __name__ == '__main__':
    unittest.main()
