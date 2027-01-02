"""Negative controls for the short and long header timeout observers."""
from contextlib import redirect_stdout
import errno
import io
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock
import unittest

import header_read_deadline_regression as deadline
import header_read_timeout_regression as idle
import header_clock_regression as clock


class HeaderTimeoutObserver(unittest.TestCase):
    def test_closure_requires_long_continuous_activity(self):
        deadline.validate_observation(60, .5, 120)
        for age, gap, sent in ((5, .5, 120), (12, .5, 120), (48, .5, 120),
                               (54.9, .5, 120), (75.1, .5, 120),
                               (60, 5, 120), (60, 2.5, 120), (60, .5, 59)):
            with self.subTest(age=age, gap=gap, sent=sent), self.assertRaises(AssertionError):
                deadline.validate_observation(age, gap, sent)

    def test_eof_and_reset_are_not_arbitrary_errors(self):
        sock = mock.Mock()
        with mock.patch.object(idle.select, 'select', return_value=([sock], [], [])):
            for result in (b'', OSError(errno.ECONNRESET, 'reset')):
                sock.recv.side_effect = result if isinstance(result, OSError) else None
                sock.recv.return_value = result
                self.assertTrue(idle.wait_closed(sock, .1))
            sock.recv.side_effect = OSError(errno.EBADF, 'local descriptor error')
            with self.assertRaises(OSError):
                idle.wait_closed(sock, .1)
            sock.recv.side_effect = None
            sock.recv.return_value = b'HTTP/1.1 200 OK\r\n\r\n'
            with self.assertRaises(AssertionError):
                idle.wait_closed(sock, .1)
        with mock.patch.object(idle.select, 'select', return_value=([], [], [])):
            self.assertFalse(idle.wait_closed(sock, 0))

    def probe(self, transition=None, phase=1):
        probe = object.__new__(deadline.Probe)
        probe.name = 'observer fixture'
        probe.transition = transition
        probe.phase = phase
        probe.sock = mock.Mock()
        probe.done = False
        probe.started = 0
        probe.last_send = 59.5
        probe.max_gap = .5
        probe.sent = 120
        return probe

    def test_close_validates_phase_and_last_activity(self):
        with mock.patch.object(deadline.time, 'monotonic', return_value=60), redirect_stdout(io.StringIO()):
            probe = self.probe()
            probe.closed()
            self.assertTrue(probe.done)
            for transition, phase, last_send in (('complete', 2, 59.5), ('expire', 1, 59.5),
                                                 (None, 1, 54)):
                probe = self.probe(transition, phase)
                probe.last_send = last_send
                with self.subTest(transition=transition, phase=phase), self.assertRaises(AssertionError):
                    probe.closed()
                self.assertFalse(probe.done)

    def test_keepalive_starts_a_fresh_observation(self):
        probe = self.probe('expire')
        probe.last_send = 11.5
        probe.complete = mock.Mock()
        with mock.patch.object(deadline.time, 'monotonic', return_value=12), redirect_stdout(io.StringIO()):
            probe.step()
        probe.complete.assert_called_once_with()
        probe.sock.sendall.assert_called_once_with(deadline.PREFIX)
        self.assertEqual((probe.phase, probe.started, probe.last_send, probe.sent), (2, 12, 12, 0))

    def test_long_probe_rejects_response_before_completion(self):
        probe = self.probe()
        probe.sock.recv.return_value = b'HTTP/1.1 200 OK\r\n\r\n'
        with self.assertRaises(AssertionError):
            probe.readable()
        self.assertFalse(probe.done)

    def test_slow_observer_or_missing_deadline_cannot_pass(self):
        for current, last_send in ((76, 75.5), (60, 57)):
            probe = self.probe()
            probe.last_send = last_send
            with mock.patch.object(deadline.time, 'monotonic', return_value=current), self.assertRaises(AssertionError):
                probe.step()
            probe.sock.sendall.assert_not_called()

    def test_optimized_python_is_rejected_before_starting_servers(self):
        for name in ('header_read_timeout_regression.py', 'header_read_deadline_regression.py',
                     'header_timeout_observer_regression.py', 'header_clock_regression.py'):
            for flag, optimize in (('-O', None), ('-OO', None), (None, '1'), (None, '2')):
                with self.subTest(script=name, flag=flag, optimize=optimize):
                    env = os.environ.copy()
                    env.pop('PYTHONOPTIMIZE', None)
                    if optimize:
                        env['PYTHONOPTIMIZE'] = optimize
                    command = [sys.executable, '-B']
                    if flag:
                        command.append(flag)
                    result = subprocess.run(command + [str(Path(__file__).with_name(name))], env=env,
                                            capture_output=True, text=True, timeout=5)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('header timeout regressions require assertions', result.stderr)
                    self.assertNotIn('Ran ', result.stderr)

    def test_clock_injection_requires_exact_child_evidence(self):
        clock.require_hook(b'APPLIED offset_us=120000000\n', 120000000)
        clock.require_hook(b'APPLIED offset_us=-120000000\n', -120000000)
        for log in (b'', b'HOOK_CALLS=0\n', b'APPLIED offset_us=0\n',
                    b'APPLIED offset_us=-120000000\n', b'APPLIED offset_us=1200000000\n'):
            with self.subTest(log=log), self.assertRaises(AssertionError):
                clock.require_hook(log, 120000000)


if __name__ == '__main__':
    unittest.main(verbosity=2)
