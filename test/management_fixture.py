"""Local-only management listener and form submissions for service fixtures."""
import base64
import json
from pathlib import Path
import secrets
import shutil
from urllib.parse import urlencode

from manage_form_csrf_regression import request
from runtime_fixture import wait_for_start


class Management:
    def __init__(self, root, port, *, log_level=3):
        (root / 'webadmin').mkdir()
        shutil.copy2(Path(__file__).resolve().parents[1] / 'webadmin/core.whm', root / 'webadmin')
        self.port = port
        self.server_log = root / 'var/server.log'
        self.host = 'localhost:%d' % port
        password = secrets.token_hex(24)
        self.credentials = {'username': 'fixture', 'password': password}
        self.auth = {'Authorization': 'Basic ' + base64.b64encode(('fixture:' + password).encode()).decode()}
        self.xml = f'''<log level="{log_level}"/><listen ip="127.0.0.1" port="{port}" type="manage"/>
<admin user="fixture" password="{password}" auth_type="basic" crypt="plain" admin_ips="127.0.0.1"/>
<api name="whm" file="buildin:whm" type="mt"/>'''

    def wait_ready(self, proc):
        wait_for_start(proc, self.server_log)

    def get(self, path):
        status, body, _ = request(self.port, 'GET', path, self.host, self.auth)
        assert status == 200, (path, status)
        return body

    def result(self, query):
        data = json.loads(self.get('/core.whm?format=json&whm_call=' + query))
        assert str(data['status']) == '200', query
        return data['result']

    def post(self, path, fields):
        headers = dict(self.auth, Origin='http://' + self.host)
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
        headers['X-CSRF-Token'] = json.loads(self.get('/csrf_token'))['token']
        return request(self.port, 'POST', path, self.host, headers, urlencode(fields).encode())[:2]

    def submit(self, path, fields, success=True):
        status, body = self.post(path, fields)
        if path.startswith('/core.whm'):
            result = str(json.loads(body)['status'])
            assert status == 200 and (result == '200') == success, (path, status, result)
            return result
        assert status == (302 if success else 200), (path, status)
        return body
