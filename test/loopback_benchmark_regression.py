#!/usr/bin/env python3
"""Tiny stdlib negative controls for benchmark correctness (no speed thresholds).

Run: python -B test/loopback_benchmark_regression.py
No service/build/ports required: HTTPConnection returns controlled responses.
"""
import unittest
from unittest import mock

import loopback_benchmark as benchmark


class BenchmarkValidationTests(unittest.TestCase):
    def response(self, body, cache='HIT', encoding=None, client_encoding='identity', expect_hit=True):
        connection = mock.MagicMock()
        response = connection.getresponse.return_value
        response.status = 200
        response.getheaders.return_value = [('X-Cache', cache)]
        if encoding is not None:
            response.getheaders.return_value.append(('Content-Encoding', encoding))
        response.read.return_value = body
        with mock.patch.object(benchmark.http.client, 'HTTPConnection', return_value=connection):
            return benchmark.request(12345, '/controlled', client_encoding, expect_hit)

    def assert_rejected(self, response, mode='hit', origin_requests=0):
        self.assertFalse(response['valid'])
        self.assertIsNotNone(response['error'])
        result = dict(requests=1, errors=int(not response['valid']))
        self.assertFalse(benchmark.validate_scenario(result, mode, 1, origin_requests))
        self.assertFalse(result['valid'])

    def test_correct_identity_and_gzip_controls_pass(self):
        self.assertTrue(self.response(benchmark.PAYLOAD)['valid'])
        self.assertTrue(self.response(benchmark.COMPRESSED, encoding='gzip',
                                     client_encoding='gzip')['valid'])

    def test_wrong_entity_fails(self):
        self.assert_rejected(self.response(b'wrong entity'))

    def test_corrupt_gzip_trailer_fails(self):
        corrupt = benchmark.COMPRESSED[:-1] + bytes([benchmark.COMPRESSED[-1] ^ 1])
        self.assert_rejected(self.response(corrupt, encoding='gzip', client_encoding='gzip'))

    def test_wrong_cache_marker_fails_hit(self):
        self.assert_rejected(self.response(benchmark.PAYLOAD, cache='MISS'))

    def test_wrong_cache_marker_fails_miss(self):
        self.assert_rejected(self.response(benchmark.PAYLOAD, cache='HIT', expect_hit=False),
                             mode='miss', origin_requests=1)

    def test_wrong_origin_counts_fail_even_with_zero_response_errors(self):
        for mode, origin_requests in [('hit', 1), ('miss', 0), ('miss', 2)]:
            with self.subTest(mode=mode, origin_requests=origin_requests):
                result = dict(requests=1, errors=0)
                self.assertFalse(benchmark.validate_scenario(result, mode, 1, origin_requests))
                self.assertFalse(result['origin_count_valid'])
                self.assertFalse(result['valid'])

    def test_correct_origin_counts_pass(self):
        for mode, origin_requests in [('hit', 0), ('miss', 1)]:
            self.assertTrue(benchmark.validate_scenario(dict(requests=1, errors=0),
                                                        mode, 1, origin_requests))

    def test_request_exception_counted_as_error(self):
        with mock.patch.object(benchmark, 'request', side_effect=RuntimeError('injected request failure')):
            result = benchmark.batch(12345, 'identity', 'hit', 'test', 4, 2)
        self.assertEqual(result['requests'], 4)
        self.assertEqual(result['errors'], 4)
        self.assertEqual(result['response_body_bytes'], 0)
        self.assertFalse(benchmark.validate_scenario(result, 'hit', 4, 0))

    def test_future_exception_counted_as_error(self):
        executor = mock.MagicMock()
        executor.__enter__.return_value = executor
        executor.submit.return_value.result.side_effect = RuntimeError('injected future failure')
        with mock.patch.object(benchmark.concurrent.futures, 'ThreadPoolExecutor', return_value=executor), \
                mock.patch.object(benchmark.threading, 'Barrier'):
            result = benchmark.batch(12345, 'identity', 'hit', 'test', 5, 2)
        self.assertEqual(result['requests'], 5)
        self.assertEqual(result['errors'], 5)
        self.assertFalse(benchmark.validate_scenario(result, 'hit', 5, 0))


if __name__ == '__main__':
    unittest.main(verbosity=2)
