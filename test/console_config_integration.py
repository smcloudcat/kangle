"""Opt-in browser acceptance against a copy of a Vue-enabled CMake install.

Requires Python Playwright with Chromium. Pass the install prefix, not a live URL.
"""
import argparse
from pathlib import Path
import shutil
import socket
import tempfile
import xml.etree.ElementTree as ET

from playwright.sync_api import expect, sync_playwright

from manage_form_csrf_regression import start_server
from management_fixture import Management
from runtime_fixture import copy_server, exe_name, stop_server


def run(stage, root, screenshots):
    for name in ('etc', 'bin', 'ext', 'var', 'tmp', 'log', 'www'):
        (root / name).mkdir()
    executable = copy_server(str(stage / 'bin' / exe_name('kangle')), str(root / 'bin'))
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    admin = Management(root, port)
    for name in ('index.html', 'core.whm', 'lang.xml', 'logo.gif'):
        assert (stage / 'webadmin' / name).is_file(), name
    shutil.copytree(stage / 'webadmin', root / 'webadmin', dirs_exist_ok=True)
    config = root / 'etc/config.xml'
    config.write_text(f'''<config><worker_thread>2</worker_thread>{admin.xml}
<timeout rw="30" connect="2" queue="5"/>
<connect max="100" max_per_ip="20" max_keep_alive="80" req_rate="50" req_burst="75"/>
<io worker="2" max="5" buffer="64K"/><cache memory="16M" disk="0" default="0"/>
<request action="allow"/><response action="allow"/></config>''', encoding='utf-8')
    proc = start_server(executable, root)
    try:
        admin.wait_ready(proc)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(http_credentials=admin.credentials)
            context.set_default_timeout(8000)
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.on('response', lambda r: errors.append((r.status, r.url))
                    if r.status >= 400 and '/assets/' in r.url else None)
            response = page.goto(f'http://127.0.0.1:{port}/')
            assert response.status == 200, response.status
            page.locator('a[href$="/config/listen"]').click()
            for view, field, initial, changed in (
                    ('listen', 'queue_time_out', '5', '3'),
                    ('resource', 'max', '100', '130'),
                    ('io', 'worker_io', '2', '4')):
                page.locator(f'a[href$="/config/{view}"]').first.click()
                control = page.locator(f'[name="{field}"]')
                expect(control).to_have_value(initial)
                control.fill(changed)
                page.locator('button[type=submit]').click()
                expect(page.locator('p[role=status]')).to_have_text('配置已保存')
                page.reload()
                expect(control).to_have_value(changed)
                for width in (1280, 390):
                    page.set_viewport_size({'width': width, 'height': 850})
                    if screenshots:
                        screenshots.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(screenshots / f'{view}-{width}.png'), full_page=True)
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (view, width)
                assert not errors, errors
            tree = ET.parse(config)
            assert tree.find('timeout').get('queue') == '3'
            assert tree.find('connect').get('req_rate') == '50'
            assert tree.find('connect').get('req_burst') == '75'
            assert tree.find('io').get('buffer') == '64K'
            # Exercise a real write failure through the packaged form and WHM.
            worker = page.locator('[name=worker_io]')
            worker.fill('6')
            blocked = config.with_suffix('.xml.tmp')
            blocked.mkdir()
            try:
                page.locator('button[type=submit]').click()
                expect(page.locator('p[role=status]')).to_contain_text('保存失败')
                expect(worker).to_have_value('6')
                assert int(admin.result('config&item=4')['worker_io']) == 4
                assert ET.parse(config).find('io').get('worker') == '4'
            finally:
                blocked.rmdir()
            page.locator('button[type=submit]').click()
            expect(page.locator('p[role=status]')).to_have_text('配置已保存')
            page.reload()
            expect(worker).to_have_value('6')
            assert ET.parse(config).find('io').get('worker') == '6'
            # Two real tabs load the same revision; the stale form must keep its draft.
            second = context.new_page()
            second.goto(page.url)
            peer_worker = second.locator('[name=worker_io]')
            expect(peer_worker).to_have_value('6')
            worker.fill('8')
            peer_worker.fill('7')
            second.locator('button[type=submit]').click()
            expect(second.locator('p[role=status]')).to_have_text('配置已保存')
            second.close()
            page.locator('button[type=submit]').click()
            expect(page.locator('p[role=status]')).to_contain_text('配置已被修改')
            expect(worker).to_have_value('8')
            assert int(admin.result('config&item=4')['worker_io']) == 7
            assert ET.parse(config).find('io').get('worker') == '7'
            if screenshots:
                page.screenshot(path=str(screenshots / 'io-conflict-390.png'), full_page=True)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.get_by_role('button', name='放弃输入并重新读取').click()
            expect(worker).to_have_value('7')
            expect(page.locator('button[type=submit]')).to_be_enabled()
            print('PASS: stale second editor retained 8, persisted 7, explicitly reloaded 7')
            page.locator('a[href$="/config/cache"]').click()
            memory = page.locator('[name=memory]')
            memory.fill('32M')
            page.route('**/core.whm?whm_call=config_submit&format=json', lambda route:
                       route.fulfill(status=200, content_type='application/json', body='{"status":500}'))
            page.locator('button[type=submit]').click()
            expect(page.locator('p[role=status]')).to_contain_text('保存失败')
            expect(memory).to_have_value('32M')
            assert ET.parse(config).find('cache').get('memory') == '16M'
            assert not errors, errors
            browser.close()
    finally:
        stop_server(proc, executable)
        proc._kangle_log.close()
    print('PASS: packaged Vue settings, save and refresh, desktop/mobile widths and rejected write')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', type=Path)
    parser.add_argument('--screenshots', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='kangle-console-') as tmp:
        run(args.stage.resolve(strict=True), Path(tmp), args.screenshots)
