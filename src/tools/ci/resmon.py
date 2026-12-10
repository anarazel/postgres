#!/usr/bin/env python3
#
# Record system-wide resource usage over time, e.g. while CI builds and tests
# postgres, to see how well the machine is utilized and what limits it.
#
#   resmon.py record --output PREFIX --stop-file FILE [--interval SECONDS]
#       Sample until FILE exists, then write PREFIX.csv and print, and write
#       to PREFIX-summary.txt, the totals.
#   resmon.py stop FILE
#       Make a running "record" stop.
#   resmon.py plot CSV PNG
#       Plot a recording (requires matplotlib).
#
# The CSV contains cumulative counters, as returned by psutil, so that no
# activity between samples is lost, with the seconds since the start of the
# recording ("t") and since the epoch ("time").  Requires psutil.
#
# src/tools/ci/resmon.py

import argparse
import csv
import os
import sys
import time


def dirty_bytes():
    """Linux: dirty page cache, i.e. data not yet written back to disk"""
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                if line.startswith('Dirty:'):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


def sample(psutil, start):
    row = {'t': round(time.monotonic() - start, 3), 'time': round(time.time(), 3)}
    for k, v in psutil.cpu_times()._asdict().items():
        row['cpu_' + k] = v
    vm = psutil.virtual_memory()
    row['mem_total'] = vm.total
    row['mem_used'] = vm.used
    row['mem_available'] = vm.available
    dirty = dirty_bytes()
    if dirty is not None:
        row['mem_dirty'] = dirty
    d = psutil.disk_io_counters()
    if d is not None:
        # *_time and busy_time are in milliseconds
        for k in ('read_count', 'write_count', 'read_bytes', 'write_bytes',
                  'read_time', 'write_time', 'busy_time'):
            if hasattr(d, k):
                row['disk_' + k] = getattr(d, k)
    row['processes'] = len(psutil.pids())
    return row


def record(args):
    import psutil

    if os.path.exists(args.stop_file):
        os.unlink(args.stop_file)
    if os.path.dirname(args.output):
        os.makedirs(os.path.dirname(args.output), exist_ok=True)

    start = time.monotonic()
    rows = [sample(psutil, start)]
    while not os.path.exists(args.stop_file):
        time.sleep(args.interval)
        rows.append(sample(psutil, start))
    os.unlink(args.stop_file)

    with open(args.output + '.csv', 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    first, last = rows[0], rows[-1]
    wall = last['t'] - first['t']
    ncpu = psutil.cpu_count()
    lines = ['wall: {:.0f}s, {} CPUs'.format(wall, ncpu)]
    for k in first:
        if k.startswith('cpu_'):
            secs = last[k] - first[k]
            lines.append('{}: {:.0f}s, {:.1f}% of all CPUs'.format(
                k, secs, 100 * secs / (wall * ncpu) if wall else 0))
    lines.append('memory: total {:.1f} GB, max used {:.1f} GB, min available {:.1f} GB'.format(
        first['mem_total'] / 1e9, max(r['mem_used'] for r in rows) / 1e9,
        min(r['mem_available'] for r in rows) / 1e9))
    if 'mem_dirty' in first:
        lines.append('dirty: max {:.0f} MB'.format(
            max(r['mem_dirty'] for r in rows) / 1e6))
    if 'disk_read_bytes' in first:
        lines.append('disk: read {:.0f} MB in {} ops, written {:.0f} MB in {} ops'.format(
            (last['disk_read_bytes'] - first['disk_read_bytes']) / 1e6,
            last['disk_read_count'] - first['disk_read_count'],
            (last['disk_write_bytes'] - first['disk_write_bytes']) / 1e6,
            last['disk_write_count'] - first['disk_write_count']))
    if 'disk_busy_time' in first:
        lines.append('disk: busy {:.0f}% of the time'.format(
            100 * (last['disk_busy_time'] - first['disk_busy_time']) / 1000 / wall
            if wall else 0))
    lines.append('processes: max {}'.format(max(r['processes'] for r in rows)))

    with open(args.output + '-summary.txt', 'w') as f:
        for l in lines:
            print(l)
            f.write(l + '\n')


def stop(args):
    open(args.stop_file, 'w').close()


def plot(args):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    with open(args.csv) as f:
        rows = [{k: float(v) for k, v in r.items()} for r in csv.DictReader(f)]

    def rate(k, scale=1.0):
        return [(cur[k] - prev[k]) / (cur['t'] - prev['t']) / scale
                for prev, cur in zip(rows, rows[1:])]

    t = [r['t'] for r in rows[1:]]
    # guest time is already included in user time
    cpu = [k for k in rows[0]
           if k.startswith('cpu_') and not k.startswith('cpu_guest')]
    total = [sum(v) for v in zip(*(rate(k) for k in cpu))]
    have_disk = 'disk_read_bytes' in rows[0]

    fig, axes = plt.subplots(4 if have_disk else 3, 1, sharex=True,
                             figsize=(12, 12 if have_disk else 9))

    for k in cpu:
        if k == 'cpu_idle':
            continue
        r = rate(k)
        if max(r) > 0.01 * max(total):
            axes[0].plot(t, [100 * v / tot for v, tot in zip(r, total)],
                         label=k[4:])
    axes[0].set_ylabel('% of all CPUs')
    axes[0].legend(loc='upper left')

    axes[1].plot([r['t'] for r in rows], [r['mem_used'] / 1e9 for r in rows],
                 label='used')
    axes[1].plot([r['t'] for r in rows],
                 [r['mem_available'] / 1e9 for r in rows], label='available')
    axes[1].set_ylabel('memory GB')
    axes[1].legend(loc='upper left')
    if 'mem_dirty' in rows[0]:
        ax = axes[1].twinx()
        ax.plot([r['t'] for r in rows], [r['mem_dirty'] / 1e6 for r in rows],
                color='tab:red', ls='--', label='dirty')
        ax.set_ylabel('dirty MB', color='tab:red')

    axes[2].plot([r['t'] for r in rows], [r['processes'] for r in rows])
    axes[2].set_ylabel('processes')

    if have_disk:
        axes[3].plot(t, rate('disk_read_bytes', 1e6), label='read')
        axes[3].plot(t, rate('disk_write_bytes', 1e6), label='write')
        axes[3].set_ylabel('disk MB/s')
        axes[3].legend(loc='upper left')
        ax = axes[3].twinx()
        tt = [r['t'] for r in rows]
        for k, color in (('disk_read_bytes', 'tab:green'),
                         ('disk_write_bytes', 'tab:purple')):
            ax.plot(tt, [(r[k] - rows[0][k]) / 1e9 for r in rows],
                    color=color, ls='--')
        ax.set_ylabel('total GB (dashed)')

    axes[-1].set_xlabel('seconds')
    fig.tight_layout()
    fig.savefig(args.png, dpi=100)


def main():
    parser = argparse.ArgumentParser(
        description='record system-wide resource usage over time')
    sub = parser.add_subparsers(dest='command', required=True)

    p = sub.add_parser('record', help='record until the stop file exists')
    p.add_argument('--output', required=True, help='output file prefix')
    p.add_argument('--stop-file', required=True)
    p.add_argument('--interval', type=float, default=1.0,
                   help='sample interval in seconds')
    p.set_defaults(func=record)

    p = sub.add_parser('stop', help='stop a recording')
    p.add_argument('stop_file')
    p.set_defaults(func=stop)

    p = sub.add_parser('plot', help='plot a recording')
    p.add_argument('csv')
    p.add_argument('png')
    p.set_defaults(func=plot)

    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
