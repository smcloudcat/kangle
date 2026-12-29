#!/usr/bin/env python3
"""Linux regression: idle keep-alive connections make room for new clients.

1. File descriptors run out (RLIMIT_NOFILE 128) while every connection
   only waits for its next request: a new client is still served.
2. <connect max='20'> is reached the same way: a new client is served
   instead of refused.
In both cases some of the idle connections are closed by the server.

3. Four selectors with <connect max='20'>: all 20 slots are live before
   probing, the limit is logged, an idle connection closes, and a retry is
   served within 5 seconds. max=0 is the matching negative control.

The four-selector case checks externally visible saturation and recovery,
not deterministic remote-selector dispatch or concurrent admission races.

Usage: python3 test/idle_reclaim_regression.py /path/to/build/kangle
"""
import errno
import pathlib
import resource
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time

if sys.flags.optimize:
    raise SystemExit('idle reclaim regression requires Python assertions')

REQUEST = b"GET /kangle.status HTTP/1.1\r\nHost: localhost\r\n\r\n"


def read_response(conn):
    """Read one keep-alive response; None if nothing arrives in time."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        data += chunk
    head, body = data.split(b"\r\n\r\n", 1)
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    while len(body) < length:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        body += chunk
    return head.split(b"\r\n", 1)[0]


def keepalive_client(port, timeout):
    conn = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        conn.sendall(REQUEST)
        status = read_response(conn)
    except OSError:
        status = None
    if status is None or b" 200 " not in status:
        conn.close()
        return None
    return conn


def count_closed(connections):
    # One observation window for the whole set. Serial per-socket timeouts
    # can reach the normal 30s idle timeout and miscount it as reclamation.
    poller = select.poll()
    sockets = {conn.fileno(): conn for conn in connections}
    for fd in sockets:
        poller.register(fd, select.POLLIN)
    closed = 0
    for fd, events in poller.poll(1000):
        assert not events & select.POLLNVAL, 'invalid idle descriptor'
        conn = sockets[fd]
        conn.setblocking(False)
        try:
            data = conn.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            continue
        except ConnectionError:
            data = b''
        assert not data, 'unexpected data on an idle connection'
        closed += 1
    return closed


def run_case(executable, name, config, fill, preexec=None, exact_fill=False,
             expect_reclaim=True, limit_log=None, selectors=1):
    with tempfile.TemporaryDirectory(prefix="kangle-idle-reclaim-") as temp:
        base = pathlib.Path(temp)
        for d in ("bin", "etc", "ext", "var", "www"):
            (base / d).mkdir()
        shutil.copy2(str(executable), str(base / "bin/kangle"))
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        (base / "etc/config.xml").write_text(config % port)
        idle = []
        with (base / "console.log").open("wb") as console:
            process = subprocess.Popen([str(base / "bin/kangle"), "-n", "-g"],
                                       stdout=console, stderr=console, preexec_fn=preexec)
            try:
                for _ in range(50):
                    try:
                        conn = keepalive_client(port, 1)
                        if conn:
                            conn.close()
                            break
                    except OSError:
                        pass
                    time.sleep(0.1)
                else:
                    raise AssertionError(name + ": server did not start")
                time.sleep(0.3)
                # fill the server with keep-alive connections that wait for a next request
                for _ in range(fill):
                    try:
                        conn = keepalive_client(port, 0.5)
                    except OSError:
                        conn = None
                    if conn is None:
                        break
                    idle.append(conn)
                assert len(idle) >= 10, "%s: only %d keep-alive connections" % (name, len(idle))
                if exact_fill:
                    assert len(idle) == fill, "%s: did not fill all %d slots" % (name, fill)
                    # A successful fill alone is not saturation evidence if earlier
                    # sockets were already reclaimed. Check without consuming data.
                    for c in idle:
                        c.setblocking(False)
                        try:
                            data = c.recv(1, socket.MSG_PEEK)
                        except BlockingIOError:
                            data = None
                        except OSError as exc:
                            raise AssertionError(name + ": idle closed before probe") from exc
                        finally:
                            c.settimeout(0.5)
                        assert data is None, name + ": idle not waiting before probe"
                # timeout rw is 30s, so only reclaiming lets this through quickly
                start = time.monotonic()
                served = None
                attempts = 0
                while served is None and time.monotonic() - start < 5:
                    attempts += 1
                    try:
                        served = keepalive_client(port, 2)
                    except OSError:
                        served = None
                    if served is None:
                        time.sleep(0.2)
                elapsed = time.monotonic() - start
                assert served is not None, "%s: new client not served after %.1fs (%d idle)" % (name, elapsed, len(idle))
                assert elapsed < 5, name + ": recovery exceeded 5 seconds"
                served.close()
                reclaimed = count_closed(idle)
                if expect_reclaim:
                    assert reclaimed > 0, name + ": no idle connection was closed"
                else:
                    assert reclaimed == 0, name + ": unlimited control reclaimed idle connections"
                    assert attempts == 1, name + ": unlimited control needed a retry"
                # The actual saturation branch must have run; a 200 alone does
                # not prove the requested limit was reached. Logs can be in var/ as well
                # as the captured console depending on the build configuration.
                logs = (base / "console.log").read_bytes()
                for log in (base / "var").rglob("*"):
                    if log.is_file():
                        logs += log.read_bytes()
                if selectors > 1:
                    grown = ("worker thread grow to [%d] success." % selectors).encode()
                    assert grown in logs, name + ": multiple selectors not confirmed"
                if limit_log:
                    assert limit_log in logs, "%s: missing saturation log %r" % (name, limit_log)
                elif not expect_reclaim:
                    assert b"connect max [" not in logs, name + ": unlimited control hit a cap"
                assert process.poll() is None, name + ": server exited"
                print("PASS: %s: %d established%s; served in %.2fs (%d attempts); %d idle closed%s"
                      % (name, len(idle), " and live before probe" if exact_fill else "",
                         elapsed, attempts, reclaimed,
                         "; saturation logged" if limit_log else ""))
            finally:
                for c in idle:
                    c.close()
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


def main():
    executable = pathlib.Path(sys.argv[1]).resolve()
    base_config = ('<config><worker_thread>1</worker_thread><listen ip="127.0.0.1" port="%d" type="http"/>'
                   '<timeout rw="30" connect="5"/><request action="allow"/>{}</config>')
    run_case(executable, "out of file descriptors", base_config.format(""), 200,
             lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128)),
             limit_log=b"accept failed errno=%d " % errno.EMFILE)
    run_case(executable, "connect max", base_config.format('<connect max="20" max_per_ip="0"/>'), 20,
             exact_fill=True, limit_log=b"connect max [20] reached")
    multi_config = base_config.replace("<worker_thread>1</worker_thread>",
                                      "<worker_thread>4</worker_thread>")
    run_case(executable, "connect max (4 selectors)",
             multi_config.format('<connect max="20" max_per_ip="0"/>'), 20,
             exact_fill=True, limit_log=b"connect max [20] reached", selectors=4)
    run_case(executable, "unlimited control (4 selectors)",
             multi_config.format('<connect max="0" max_per_ip="0"/>'), 20,
             exact_fill=True, expect_reclaim=False, selectors=4)


if __name__ == "__main__":
    main()
