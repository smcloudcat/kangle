#!/usr/bin/env python3
"""`max_connect_info` caps the manage connection list at exactly that many rows.

Run: python3 test/connection_list_limit_regression.py /path/to/kangle

The iterator used by /connection stopped after `total_count > max_connect_info`
and only incremented `total_count` for rows it was about to print, so a limit
of 2 produced 3 rows and the header said "total:3".  The comparison is now
`>=`, and this test pins the visible result: with four connections open (three
idle sockets plus the manage request itself) and max_connect_info=2 the page
must contain two rqs.push() rows and report total:2.

The check is on the rendered page because that is the only consumer of this
knob: it never rejects a connection or a request.
"""
import base64
import http.client
import os
import shutil
import socket
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from runtime_fixture import copy_server, stop_server, wait_for_start

USER = 'admin'
PASSWORD = 'hunter2'


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class Instance:
    def __init__(self, binary, limit):
        self.root = tempfile.mkdtemp(prefix='kangle-connlist-')
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            os.makedirs(os.path.join(self.root, name))
        self.port = free_port()
        config = ('<config><worker_thread>2</worker_thread><log level="3"/>\n'
                  '<listen ip="127.0.0.1" port="%d" type="manage"/>\n'
                  '<admin user="%s" password="%s" auth_type="basic" crypt="plain"/>\n'
                  '<max_connect_info>%d</max_connect_info>\n'
                  '<cache default="0" memory="0" disk="0"/>\n'
                  '<request action="allow"/><response action="allow"/>\n'
                  '</config>' % (self.port, USER, PASSWORD, limit))
        with open(os.path.join(self.root, 'etc', 'config.xml'), 'w') as f:
            f.write(config)
        self.executable = copy_server(binary, os.path.join(self.root, 'bin'))
        self.log = open(os.path.join(self.root, 'console.log'), 'wb')
        self.proc = subprocess.Popen([self.executable, '-n', '-g'],
                                     stdout=self.log, stderr=self.log)

    def wait_ready(self):
        wait_for_start(self.proc, os.path.join(self.root, 'var', 'server.log'))

    def credential(self):
        return 'Basic ' + base64.b64encode(
            ('%s:%s' % (USER, PASSWORD)).encode('ascii')).decode('ascii')

    def connection_page(self, conn):
        conn.request('GET', '/connection', headers={
            'Host': 'localhost:%d' % self.port,
            'Authorization': self.credential()})
        response = conn.getresponse()
        assert response.status == 200, 'the manage page must be served, got %d' % response.status
        return response.read()

    def close(self):
        stop_server(self.proc, self.executable)
        try:
            self.log.close()
        except OSError:
            pass
        shutil.rmtree(self.root, ignore_errors=True)


def rows(body):
    return body.count(b'rqs.push(')


def run(binary, limit, expected, checks):
    instance = Instance(binary, limit)
    connections = []
    try:
        instance.wait_ready()
        # A TCP handshake can complete before accept. Read a response on each
        # socket and leave it idle on keep-alive while opening the next one.
        for count in range(1, 5):
            conn = http.client.HTTPConnection('127.0.0.1', instance.port, timeout=5)
            connections.append(conn)
            body = instance.connection_page(conn)
            assert b'<!-- total_connect=%d -->' % count in body, \
                'expected %d accepted connections: %r' % (count, body[:200])
            if count < 4:
                assert conn.sock is not None, 'management connection did not stay open'
        shown = rows(body)
        checks.append('max_connect_info=%d -> %d rows shown' % (limit, shown))
        assert shown == expected, \
            ('max_connect_info=%d listed %d rows, expected %d'
             % (limit, shown, expected))
        assert b'(total:%d)' % shown in body, \
            'the header must agree with the row count (%d): %r' % (shown, body[:400])
        assert instance.proc.poll() is None, 'the process is still running'
    finally:
        for conn in connections:
            conn.close()
        instance.close()


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    binary = os.path.abspath(sys.argv[1])
    checks = []
    run(binary, 2, 2, checks)
    # 0 means "no limit": all four connections are listed.
    run(binary, 0, 4, checks)
    print('connection list limit regression: PASS (%d checks)' % len(checks))
    for line in checks:
        print('  ' + line)
    return 0


if __name__ == '__main__':
    sys.exit(main())
