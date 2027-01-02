#!/usr/bin/env python3
"""Exercise HTTP/1's existing ~60 s incomplete-header check on real sockets.

This characterizes the current continuation branch, not a strict deadline on
all parser branches or protocols. Both the product age check and observer use
monotonic time; the observer never changes the system clock.
"""
import argparse
from contextlib import ExitStack
import errno
import pathlib
import select
import time

from header_read_timeout_regression import Server, connection_reset, read_response

DRIP = .5
EARLIEST_CLOSE = 55.0
LATEST_CLOSE = 75.0
MAX_SEND_GAP = 2.5
PREFIX = b'GET /index.html HTTP/1.1\r\nHost: localhost\r\nX-Pad: '


def validate_observation(age, max_gap, sent):
    assert EARLIEST_CLOSE <= age <= LATEST_CLOSE, 'header closure outside [55, 75] s: %.2f' % age
    assert max_gap < MAX_SEND_GAP, 'observer stalled for %.2f s; cannot distinguish read-idle' % max_gap
    assert sent >= 60, 'insufficient header activity: %d bytes' % sent


class Probe:
    def __init__(self, server, name, transition=None):
        self.sock = server.connect()
        self.name = name
        self.transition = transition
        self.phase = 1
        self.done = False
        try:
            self.start()
        except BaseException:
            self.sock.close()
            raise

    def start(self):
        self.sock.sendall(PREFIX)
        self.started = self.last_send = self.next_send = time.monotonic()
        self.max_gap = 0
        self.sent = 0

    def complete(self):
        self.sock.sendall(b'\r\n\r\n')
        read_response(self.sock)

    def closed(self):
        current = time.monotonic()
        age = current - self.started
        assert self.transition != 'complete', self.name + ': timely completion control closed'
        assert self.phase == 2 or self.transition is None, self.name + ': closed before first completion'
        validate_observation(age, max(self.max_gap, current - self.last_send), self.sent)
        self.done = True
        print('PASS: %s closes after %.2f s, %d drip bytes, max send gap %.3f s' % (
            self.name, age, self.sent, self.max_gap), flush=True)

    def step(self):
        current = time.monotonic()
        age = current - self.started
        assert age <= LATEST_CLOSE, self.name + ': incomplete header survived 75 seconds of activity'
        assert current - self.last_send < MAX_SEND_GAP, self.name + ': observer stalled before a send'
        if self.transition and self.phase == 1 and age >= 12:
            self.complete()
            print('PASS: %s first active header completes at %.2f s' % (self.name, age), flush=True)
            self.phase = 2
            self.start()
            return
        if self.transition == 'complete' and self.phase == 2 and age >= 50:
            # Connection age exceeds one minute, but this header is only 50 s
            # old. A connection-lifetime deadline would incorrectly reject it.
            self.complete()
            self.sock.sendall(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n')
            read_response(self.sock)
            self.done = True
            print('PASS: %s second header completes at %.2f s and a third request succeeds' % (
                self.name, age), flush=True)
            return
        if current >= self.next_send:
            self.max_gap = max(self.max_gap, current - self.last_send)
            try:
                self.sock.sendall(b'a')
            except OSError as error:
                if not connection_reset(error) and error.errno != errno.EPIPE:
                    raise
                # A failed write alone is not closure evidence; observe EOF or
                # reset on the read side, then validate the measured interval.
                readable, _, _ = select.select([self.sock], [], [], .2)
                assert readable, self.name + ': send failed without observable peer closure'
                self.readable()
                return
            self.last_send = current
            self.next_send = current + DRIP
            self.sent += 1

    def readable(self):
        try:
            data = self.sock.recv(4096)
        except BlockingIOError:
            return
        except OSError as error:
            if not connection_reset(error):
                raise
            data = b''
        assert not data, self.name + ': response arrived before header completion: %r' % data[:80]
        self.closed()

    def close(self):
        self.sock.close()


def checks(binary):
    with ExitStack() as cleanup:
        fast = Server(binary, 1)
        cleanup.callback(fast.close)
        fast.wait_ready()
        slow = Server(binary, 90)
        cleanup.callback(slow.close)
        slow.wait_ready()
        probes = []
        for server, name, transition in (
                (fast, 'rw=1 (effective 5), first request', None),
                (slow, 'rw=90, first request', None),
                (fast, 'keep-alive renewed header age', 'expire'),
                (fast, 'keep-alive timely completion', 'complete')):
            probe = Probe(server, name, transition)
            cleanup.callback(probe.close)
            probes.append(probe)
        while True:
            active = {probe.sock: probe for probe in probes if not probe.done}
            if not active:
                break
            readable, _, _ = select.select(list(active), [], [], .1)
            for sock in readable:
                active[sock].readable()
            for probe in active.values():
                if not probe.done:
                    probe.step()
            assert fast.proc.poll() is None and slow.proc.poll() is None, 'server exited during slow headers'
        fast.wait_ready()
        slow.wait_ready()
    print('PASS: 4 long header scenarios and both services remain available', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', type=pathlib.Path)
    args = parser.parse_args()
    checks(str(args.binary.resolve(strict=True)))


if __name__ == '__main__':
    main()
