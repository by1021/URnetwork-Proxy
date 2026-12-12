"""Run with Playwright and Chromium: python3 tests/config_panel_ui_smoke.py."""
import json
from pathlib import Path
import sys
import tempfile
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.sync_api import expect, sync_playwright

from core.config import DEFAULT_CONFIG, KEEP_SECRET
from core.web_server import ManagementApp, ManagementServer
from test_config_hot_reload import FakeClient, FakeManager


def main():
    with tempfile.TemporaryDirectory(prefix='ur-config-ui-') as tmp:
        path = Path(tmp) / 'config.json'
        config = {**DEFAULT_CONFIG, 'web_password': 'fixture-password',
                  'api_key': 'urn_fixture_key', 'ipinfo_token': 'fixture-ipinfo'}
        path.write_text(json.dumps(config), encoding='utf-8')
        client = FakeClient(api_key=config['api_key'])
        client.get_account_status = lambda: {}
        manager = FakeManager(client)

        async def noop():
            pass

        manager.initialize = manager.close = noop
        app = ManagementApp(config, tmp, client=client, manager=manager, config_path=path)
        app.start()
        server = ManagementServer(('127.0.0.1', 0), app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={'width': 390, 'height': 844})
                assert page.request.get(f'{url}/api/config?reveal=1').status == 401
                page.goto(url)
                page.locator('#login-username').fill('admin')
                page.locator('#login-password').fill('fixture-password')
                page.locator('#login-form').get_by_role('button', name='登录', exact=True).click()
                page.locator('[data-view=settings]').click()
                password = page.locator('#config-web_password')
                expect(password).to_have_value('fixture-password')
                expect(password).to_have_attribute('type', 'text')
                key = page.locator('#config-api_key')
                expect(key).to_be_visible()
                expect(key).to_have_value('urn_fixture_key')
                expect(page.locator('#config-visual .toggle-secret-btn')).to_have_count(0)
                assert page.request.get(f'{url}/api/config').json()['config']['api_key'] == KEEP_SECRET
                for width in (390, 1280):
                    page.set_viewport_size({'width': width, 'height': 844})
                    top = page.locator('#config-visual').bounding_box()['y']
                    for selector in ('#settings-save', '#config-discard', '#refresh-settings'):
                        box = page.locator(selector).bounding_box()
                        assert box['y'] + box['height'] <= top
                token = page.locator('#config-ipinfo_token')
                expect(token).to_have_value('fixture-ipinfo')
                token.fill('')
                page.locator('#config-tab-source').click()
                expect(page.locator('#config-code')).to_be_visible()
                source = json.loads(page.locator('#config-source').input_value())
                assert source['web_password'] == 'fixture-password' and source['ipinfo_token'] == ''
                page.locator('#config-tab-form').click()
                expect(token).to_be_visible()
                expect(token).to_have_value('')
                page.locator('#settings-save').click()
                expect(page.locator('#settings-success')).to_contain_text('配置已保存并立即生效')
                expect(password).to_have_value('fixture-password')
                expect(key).to_have_value('urn_fixture_key')
                assert json.loads(path.read_text())['ipinfo_token'] == ''
                token.fill('unsaved')
                page.once('dialog', lambda dialog: dialog.accept())
                page.locator('#config-discard').click()
                expect(token).to_have_value('')
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
            app.close()
    print('PASS: configuration visibility, top actions, mode switching, save and discard')


if __name__ == '__main__':
    main()
