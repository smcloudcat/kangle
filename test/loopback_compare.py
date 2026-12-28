#!/usr/bin/env python3
"""Alternate two builds on the same loopback workload, not a capacity test."""
import argparse
import hashlib
import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile

import loopback_benchmark as bench


def identify(binary):
    version = subprocess.check_output([str(binary), '-v'], text=True, timeout=10)
    selector = next((line for line in version.splitlines() if line.startswith('async event: ')), None)
    if not selector:
        raise ValueError('missing selector in -v output: ' + str(binary))
    return dict(sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                selector=selector, version=version.strip())


def validate_builds(before, after):
    if before['sha256'] == after['sha256']:
        raise ValueError('both builds have the same executable')
    if before['selector'] != after['selector']:
        raise ValueError('selector or fiber backend differs between builds')


def measurements(report, sha256, requests, concurrency):
    if not report['success'] or report['environment']['binary_sha256'] != sha256:
        raise ValueError('failed run or executable changed during comparison')
    rows = {}
    for scenario in report['scenarios']:
        key = 'c%d-%s-%s' % (scenario['concurrency'], scenario['encoding'], scenario['cache_mode'])
        samples = scenario['latency_ms_samples']
        if (key in rows or not scenario['valid'] or scenario['errors'] or
                scenario['requests'] != requests or len(samples) != requests):
            raise ValueError('invalid or duplicate scenario: ' + key)
        rows[key] = dict(rps=scenario['successful_requests_per_s'],
                         p99_ms=bench.percentile(samples, .99))
    expected = {'c%d-%s-%s' % (c, encoding, mode) for c in concurrency
                for encoding in ('identity', 'gzip') for mode in ('miss', 'hit')}
    if rows.keys() != expected:
        raise ValueError('incomplete or unexpected scenario set')
    return rows


def summarize(pairs):
    results = {}
    for key in pairs[0]['before']:
        results[key] = {}
        for metric in ('rps', 'p99_ms'):
            before = [p['before'][key][metric] for p in pairs]
            after = [p['after'][key][metric] for p in pairs]
            # Preserve pairing: a ratio of two medians loses run-order information.
            changes = [(b / a - 1) * 100 for a, b in zip(before, after)]
            results[key][metric] = dict(before=statistics.median(before), after=statistics.median(after),
                                        paired_pct=statistics.median(changes),
                                        min_pct=min(changes), max_pct=max(changes))
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    parser.add_argument('--pairs', type=bench.positive, default=6)
    parser.add_argument('--requests', type=bench.positive, default=400)
    parser.add_argument('--warmup', type=bench.positive, default=32)
    parser.add_argument('--concurrency', type=bench.positive, nargs='+', default=[1, 8])
    args = parser.parse_args()
    if args.pairs % 2:
        parser.error('use an even number of pairs for equal AB and BA counts')
    binaries = dict(before=args.before.resolve(strict=True), after=args.after.resolve(strict=True))
    builds = {name: identify(binary) for name, binary in binaries.items()}
    validate_builds(builds['before'], builds['after'])
    root = Path(bench.__file__).resolve().parents[1] / '.workbuddy' / 'benchmarks'
    root.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix='paired-', dir=str(root)))
    print('Comparison:', output, flush=True)
    pairs = []
    for i in range(args.pairs):
        pair = {}
        order = ('before', 'after') if i % 2 == 0 else ('after', 'before')
        for name in order:
            label = '%02d-%s' % (i + 1, name)
            work = output / label
            print('Running', label, flush=True)
            subprocess.run([sys.executable, '-B', bench.__file__, '--kangle', str(binaries[name]),
                            '--work-dir', str(work), '--requests', str(args.requests),
                            '--warmup', str(args.warmup), '--concurrency', *map(str, args.concurrency)],
                           check=True, stdout=subprocess.DEVNULL)
            raw, = work.glob('loopback-*/results.json')
            report = json.loads(raw.read_text(encoding='utf-8'))
            pair[name] = measurements(report, builds[name]['sha256'], args.requests, args.concurrency)
        pairs.append(pair)
    result = dict(builds=builds, pairs=pairs, summary=summarize(pairs),
                  requests=args.requests, warmup=args.warmup, concurrency=args.concurrency,
                  scope='Local loopback; medians of per-run metrics and paired percentage changes.')
    (output / 'comparison.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result['summary'], indent=2))


if __name__ == '__main__':
    main()
