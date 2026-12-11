#!/usr/bin/env python3
#
# TESTING: summarize per-process CPU time and disk I/O recorded by
#   powermetrics --samplers tasks --show-process-io -f plist
# to see how much Spotlight does during a macOS CI job.
#
# Usage: powermetrics_summary.py FILE

import collections
import plistlib
import re
import sys

SPOTLIGHT = {'mds', 'mds_stores', 'mdworker', 'mdworker_shared',
             'mdbulkimport', 'mdsync', 'corespotlightd', 'Spotlight'}


def is_spotlight(name):
    return (name in SPOTLIGHT or name.startswith('mdworker')
            or 'metadata' in name or 'spotlight' in name.lower())


def load_samples(path):
    with open(path, 'rb') as f:
        data = f.read()
    samples = []
    # Each sample is a separate plist document, separated by NUL bytes
    for chunk in re.split(rb'\x00|(?=<\?xml)', data):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            samples.append(plistlib.loads(chunk))
        except Exception as e:
            # stopping powermetrics may truncate the last sample
            print('skipping unparsable sample: {}'.format(e))
    return samples


def aggregate(samples, key):
    """Sum CPU time and disk I/O by name, over all samples"""
    totals = collections.defaultdict(lambda: [0, 0, 0])
    for s in samples:
        for t in s.get(key, []):
            a = totals[t['name']]
            a[0] += t['cputime_ns'] / 1e9
            # absent for processes without disk I/O, it seems
            a[1] += t.get('diskio_bytesread', 0)
            a[2] += t.get('diskio_byteswritten', 0)
    return totals


def report(title, totals, top=15):
    cpu = sum(v[0] for v in totals.values())
    written = sum(v[2] for v in totals.values())
    sp = [v for k, v in totals.items() if is_spotlight(k)]
    print('{}: {} entries, CPU {:.0f}s, read {:.2f} GB, written {:.2f} GB'.format(
        title, len(totals), cpu,
        sum(v[1] for v in totals.values()) / 1e9, written / 1e9))
    print('  Spotlight: CPU {:.0f}s ({:.1f}%), read {:.2f} GB, written {:.2f} GB ({:.1f}%)'.format(
        sum(v[0] for v in sp), 100 * sum(v[0] for v in sp) / cpu if cpu else 0,
        sum(v[1] for v in sp) / 1e9, sum(v[2] for v in sp) / 1e9,
        100 * sum(v[2] for v in sp) / written if written else 0))
    for label, idx in (('CPU s', 0), ('GB written', 2)):
        print('  top by {}:'.format(label))
        for name, v in sorted(totals.items(), key=lambda kv: -kv[1][idx])[:top]:
            print('    {:9.1f} CPU s {:8.2f} GB read {:8.2f} GB written  {}{}'.format(
                v[0], v[1] / 1e9, v[2] / 1e9, name,
                '  (Spotlight)' if is_spotlight(name) else ''))


def main():
    samples = load_samples(sys.argv[1])
    if not samples:
        sys.exit('no samples')
    first = samples[0]
    if not first.get('tasks'):
        sys.exit('no tasks in samples, keys: {}'.format(sorted(first)))
    keys = set()
    for s in samples:
        for t in s['tasks']:
            keys |= set(t)
    print('{} samples, task keys: {}'.format(len(samples), sorted(keys)))
    missing = [k for k in ('name', 'cputime_ns') if k not in keys]
    if missing:
        sys.exit('tasks lack {}'.format(missing))
    report('processes', aggregate(samples, 'tasks'))
    if first.get('coalitions'):
        print()
        report('coalitions', aggregate(samples, 'coalitions'))
    if 'diskio_byteswritten' not in keys:
        sys.exit('no disk I/O reported for any task')


if __name__ == '__main__':
    main()
