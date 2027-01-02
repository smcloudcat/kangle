"""Business and management listeners must not spend each other's IP budget."""
import http.client
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
from urllib.parse import urlencode
import xml.etree.ElementTree as ET

from manage_form_csrf_regression import start_server
from management_fixture import Management
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('management rate regression requires Python assertions')


def run(binary, root):
    for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
        (root / name).mkdir()
    executable = copy_server(binary, str(root / 'bin'))
    with socket.socket() as first, socket.socket() as second, socket.socket() as third:
        for reserve in (first, second, third):
            reserve.bind(('127.0.0.1', 0))
        web, manage, alias = (reserve.getsockname()[1] for reserve in (first, second, third))
    admin = Management(root, manage)
    admin_xml = admin.xml.replace('admin_ips="127.0.0.1"',
                                   'admin_ips="127.0.0.1|127.0.0.2|127.0.0.9" manage_host="localhost"')
    config = root / 'etc/config.xml'
    config.write_text(f'''<config><worker_thread>4</worker_thread><auth_delay>0</auth_delay>
{admin_xml}<listen ip="127.0.0.1" port="{alias}" type="manage"/>
<listen ip="127.0.0.1" port="{web}" type="http"/>
<connect req_rate="1" req_burst="4"/>
<cache default="0" memory="0" disk="0"/>
<request action="allow"/><response action="allow"/>
<vhs><mime_type ext="*" type="text/plain"/></vhs>
<vh name="rate" doc_root="www" inherit="on"><host>localhost</host></vh></config>''', encoding='utf-8')
    (root / 'www/index.html').write_bytes(b'business')
    (root / 'www/health.txt').write_bytes(b'healthy')
    connections = {}

    def request(port, ip='127.0.0.1', path=None, *, method='GET', headers=None, fields=None):
        key = port, ip
        if key not in connections:
            connections[key] = http.client.HTTPConnection('127.0.0.1', port, timeout=10,
                                                          source_address=(ip, 0))
        values = dict(Host='localhost:%d' % port)
        if port != web:
            values.update(admin.auth)
        values.update(headers or {})
        body = urlencode(fields).encode() if fields is not None else None
        connection = connections[key]
        connection.request(method, path or ('/index.html' if port == web else '/csrf_token'),
                           body=body, headers=values)
        response = connection.getresponse()
        return response.status, response.read(), dict(response.getheaders())

    def ok(port, **kwargs):
        response = request(port, **kwargs)
        assert response[0] == 200, (port, kwargs, response)
        return response[1]

    def limited(port, **kwargs):
        response = request(port, **kwargs)
        assert response[0] == 429 and response[2].get('Retry-After') == '1', (port, kwargs, response)

    def exhaust(port, maximum=16):
        for _ in range(maximum):
            response = request(port)
            if response[0] == 429:
                assert response[2].get('Retry-After') == '1'
                return
            assert response[0] == 200, response
        raise AssertionError('request budget was bypassed on listener %d' % port)

    def edit_connect(**attributes):
        modified = config.stat().st_mtime
        tree = ET.parse(config)
        connect = tree.find('connect')
        if attributes:
            if connect is None:
                connect = ET.SubElement(tree.getroot(), 'connect')
            connect.attrib.update({key: str(value) for key, value in attributes.items()})
        elif connect is not None:
            tree.getroot().remove(connect)
        tree.write(config, encoding='utf-8')
        # KFileModified compares whole seconds and size. Do not mistake an
        # equal-length rewrite within one second for an exercised reload.
        os.utime(config, (modified + 2, modified + 2))

    def close_connections():
        for connection in connections.values():
            connection.close()
        connections.clear()

    proc = start_server(executable, root)
    try:
        admin.wait_ready(proc)
        for _ in range(4):
            ok(web)
        limited(web)
        # The negative control is the unmodified candidate: this becomes 429.
        token = json.loads(ok(manage))['token']
        limited(web)
        limited(web, path='/csrf_token', headers={
            'Host': 'localhost:%d' % manage, 'X-Forwarded-For': '192.0.2.1', 'X-Real-IP': '192.0.2.2'})
        exhaust(manage)
        limited(alias)
        limited(manage, headers={'X-Forwarded-For': '192.0.2.100'})
        before = config.read_bytes()
        limited(manage, path='/core.whm?whm_call=config_submit&format=json', method='POST',
                fields={'item': 5, 'hostname': 'rejected.example.test'})
        assert config.read_bytes() == before, 'rate-refused write reached configuration dispatch'
        limited(web, path='/health.txt')
        assert ok(web, ip='127.0.0.2') == b'business'
        ok(manage, ip='127.0.0.2')
        print('PASS: same-IP business saturation leaves management available; management and alternate listeners stay bounded')

        # A separate, allowed source controls reloads without consuming the
        # exhausted address's management budget. Reuse one valid CSRF token.
        token = json.loads(ok(manage, ip='127.0.0.9'))['token']

        def reload():
            response = request(manage, '127.0.0.9', '/core.whm?whm_call=reload&format=json',
                               method='POST', fields={}, headers={
                                   'Origin': 'http://localhost:%d' % manage,
                                   'Content-Type': 'application/x-www-form-urlencoded',
                                   'X-CSRF-Token': token})
            assert response[0] == 200 and str(json.loads(response[1])['status']) == '200', response

        edit_connect(max=100)
        reload()
        limited(manage)
        limited(web)
        edit_connect(req_rate=1, req_burst=6)
        reload()
        for _ in range(6):
            ok(web)
            ok(manage)
        limited(web)
        limited(manage)
        print('PASS: unrelated reload retains spent tokens; changed policy resets both independent budgets')

        edit_connect()
        reload()
        for _ in range(12):
            ok(web)
            ok(manage)
        # Isolation must not weaken authentication, Host/IP or CSRF policy.
        assert request(manage, headers={'Authorization': ''})[0] == 401
        assert request(manage, headers={'Host': 'untrusted.example.test'})[0] == 401
        assert request(manage, ip='127.0.0.3')[0] == 401
        response = request(manage, path='/core.whm?whm_call=reload&format=json', method='POST',
                           fields={}, headers={'Origin': 'http://localhost:%d' % manage,
                                               'Content-Type': 'application/x-www-form-urlencoded'})
        assert response[0] == 403 and response[2].get('X-Kangle-CSRF-Rejected') == '1', response
        edit_connect(req_rate=1, req_burst=2)
        reload()
        for _ in range(2):
            ok(manage)
            ok(web)
        limited(manage)
        limited(web)
        time.sleep(1.2)
        ok(manage)
        ok(web)
        print('PASS: disabling/re-enabling, same-connection refill and management security gates')
    finally:
        close_connections()
        stop_server(proc, executable)
        proc._kangle_log.close()

    proc = start_server(executable, root)
    try:
        admin.wait_ready(proc)
        for _ in range(2):
            ok(manage)
            ok(web)
        limited(manage)
        limited(web)
    finally:
        close_connections()
        stop_server(proc, executable)
        proc._kangle_log.close()
    print('PASS: restart loads the configured budget independently for both listener classes')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='kangle-manage-rate-') as tmp:
        run(str(Path(sys.argv[1]).resolve(strict=True)), Path(tmp))
