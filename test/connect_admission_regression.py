#!/usr/bin/env python3
"""Admission must not exceed <connect max> while idle closes are still pending.

Run: python test/connect_admission_regression.py /path/to/kangle[.exe]

kgl_on_new_connection used to release the lock, ask the selector to close idle
keep-alive connections, and then admit the new connection as long as at least
one close had been queued.  Closing is asynchronous: kselector_close_idle only
shuts the idle sockets down, and total_connect keeps its value until those
connections really finish, so every accept in that window joined and the total
drifted past connect.max.

The window is reproducible instead of racy.  With a single worker thread the
accept is handled on the same thread that closes, so the count cannot change
between "close scheduled" and the admission decision: a server that honours the
cap refuses this client, and a server that trusts the scheduled close serves it
while the idle connection is still counted.  Both cases are driven here:

  cap: one idle keep-alive connection, max=1 -> the next client is refused with
       no HTTP response (the request was never parsed), the idle connection is
       the one that was closed, and a later retry is served once its slot is
       actually free.
  no cap: the same sequence with max=0 (unlimited) is served immediately.  This
       is the control: the refusal above comes from the cap, not from the
       fixture.

Uses a private temporary installation and a dynamic loopback port; it never
touches an installed configuration.  It does not claim per-IP limits, TLS, HTTP/2
or multi-threaded admission coverage.
"""
import os
import socket
import subprocess
import sys
import tempfile
import time

from runtime_fixture import copy_server, stop_server

REQUEST = b'GET /kangle.status HTTP/1.1\r\nHost: localhost\r\n\r\n'
SERVED = 'served'
REFUSED = 'refused'


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def read_response(conn):
    """Read one complete response; None when the peer closes or stalls."""
    data = b''
    try:
        while b'\r\n\r\n' not in data:
            chunk = conn.recv(4096)
            if not chunk:
                return None
            data += chunk
    except OSError:
        return None
    head, body = data.split(b'\r\n\r\n', 1)
    length = 0
    for line in head.split(b'\r\n')[1:]:
        name, _, value = line.partition(b':')
        if name.strip().lower() == b'content-length':
            try:
                length = int(value.strip())
            except ValueError:
                length = 0
    try:
        while len(body) < length:
            chunk = conn.recv(4096)
            if not chunk:
                return None
            body += chunk
    except OSError:
        return None
    return head


def open_idle(port, timeout):
    """Open a connection and leave it waiting for a next request."""
    conn = socket.create_connection(('127.0.0.1', port), timeout=timeout)
    try:
        conn.sendall(REQUEST)
        head = read_response(conn)
    except OSError:
        head = None
    if head is None or b' 200 ' not in head:
        conn.close()
        return None
    return conn


def attempt(port, timeout=2.0):
    """Classify one client as served or refused without retrying."""
    try:
        conn = socket.create_connection(('127.0.0.1', port), timeout=timeout)
    except OSError:
        return REFUSED
    conn.settimeout(timeout)
    try:
        try:
            conn.sendall(REQUEST)
        except OSError:
            return REFUSED
        data = b''
        while b'HTTP/' not in data:
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                return REFUSED
            except OSError:
                return REFUSED
            if not chunk:
                return REFUSED if b'HTTP/' not in data else SERVED
            data += chunk
        return SERVED
    finally:
        conn.close()


def closed_by_server(conn):
    conn.settimeout(2.0)
    try:
        return conn.recv(1) == b''
    except socket.timeout:
        return False
    except OSError:
        return True


def wait_for_start(port, deadline):
    while time.time() < deadline:
        try:
            conn = open_idle(port, 1.0)
        except OSError:
            conn = None
        if conn is not None:
            conn.close()
            return
        time.sleep(0.05)
    raise AssertionError('isolated kangle did not start listening on %d' % port)


def run_case(binary, name, connect_element, expect_first):
    """expect_first is the classification of the client admitted over the cap."""
    root = tempfile.mkdtemp(prefix='kangle-connect-admission-')
    proc = None
    idle = None
    checks = [0]

    def check(condition, message):
        if not condition:
            raise AssertionError('%s: %s' % (name, message))
        checks[0] += 1
        print('PASS: %s: %s' % (name, message), flush=True)

    try:
        for directory in ('bin', 'etc', 'ext', 'var', 'www'):
            os.makedirs(os.path.join(root, directory))
        server = copy_server(binary, os.path.join(root, 'bin'))
        port = free_port()
        config = ('<config><worker_thread>1</worker_thread>'
                  '<listen ip="127.0.0.1" port="%d" type="http"/>'
                  '<timeout rw="30" connect="5"/><request action="allow"/>%s</config>'
                  % (port, connect_element))
        with open(os.path.join(root, 'etc', 'config.xml'), 'w') as handle:
            handle.write(config)
        log = open(os.path.join(root, 'console.log'), 'wb')
        proc = subprocess.Popen([server, '-n', '-g'], stdout=log, stderr=log)
        wait_for_start(port, time.time() + 15)

        # One keep-alive connection waiting for its next request holds the only
        # slot and is exactly what close_idle is allowed to reclaim.
        idle = open_idle(port, 2.0)
        check(idle is not None, 'idle keep-alive connection established')
        time.sleep(0.3)
        check(not closed_by_server(idle), 'idle connection is still counted')

        first = attempt(port)
        check(first == expect_first,
              'client admitted over the cap is %s (expected %s)' % (first, expect_first))

        if expect_first == REFUSED:
            check(closed_by_server(idle),
                  'the refused accept closed the idle connection instead of the client')
            deadline = time.time() + 5
            retry = None
            while retry != SERVED and time.time() < deadline:
                retry = attempt(port, 1.0)
                if retry != SERVED:
                    time.sleep(0.05)
            check(retry == SERVED, 'a retry is served once the reclaimed slot is free')
        else:
            check(not closed_by_server(idle),
                  'unlimited server kept the idle connection open')
        check(proc.poll() is None, 'server stayed up')
        return checks[0]
    finally:
        if idle is not None:
            idle.close()
        if proc is not None:
            # The copied binary owns the installation prefix, so '-q' must run
            # from it; the build-tree path would wait for the full timeout.
            stop_server(proc, server)


def main():
    if len(sys.argv) != 2:
        print(__doc__.strip().splitlines()[2])
        return 2
    binary = os.path.abspath(sys.argv[1])
    if not os.path.isfile(binary):
        print('not a file: ' + binary)
        return 2
    total = 0
    total += run_case(binary, 'connect max', '<connect max="1" max_per_ip="0"/>', REFUSED)
    total += run_case(binary, 'no connect max', '<connect max="0" max_per_ip="0"/>', SERVED)
    print('connect admission regression: %d checks passed' % total)
    return 0


if __name__ == '__main__':
    sys.exit(main())
