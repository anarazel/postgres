#!/usr/bin/env python3
#
# Record system-wide resource usage over time, e.g. while CI builds and tests
# postgres, to see how well the machine is utilized and what limits it.
#
#   resmon.py record --output PREFIX --stop-file FILE [--interval SECONDS]
#                    [--process-io SECONDS]
#       Sample until FILE exists, then write PREFIX.csv and print, and write
#       to PREFIX-summary.txt, the totals.  With --process-io, also record
#       the CPU time and I/O of each process, to PREFIX-process-io.csv and
#       PREFIX-process-totals.csv.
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
import re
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


# Activity of a process between two samples of the per-process usage below
# which it is not recorded as an interval, see ProcessSampler.
PROCESS_IO_THRESHOLD = 1024 * 1024
PROCESS_CPU_THRESHOLD = 0.2

PROCESS_COUNTERS = ('cpu_user', 'cpu_system', 'read_bytes', 'write_bytes',
                    'read_count', 'write_count')


class ProcessSampler:
    """Records the CPU time and I/O of each process: the activity between
    two samples, if it exceeds the thresholds above, and the totals of each
    process over the whole recording.  The totals of a process that exits
    lack its activity since the last sample, and processes running only
    between two samples are missed."""

    def __init__(self, psutil):
        self.psutil = psutil
        # by (pid, create time): name, command line, the counters at the
        # first and the last sample, and when it was first and last seen
        self.procs = {}
        self.intervals = []
        self.sample(time.time(), initial=True)

    def counters(self, p):
        cpu = p.cpu_times()
        io = p.io_counters()
        return {'cpu_user': cpu.user, 'cpu_system': cpu.system,
                'read_bytes': io.read_bytes, 'write_bytes': io.write_bytes,
                'read_count': io.read_count, 'write_count': io.write_count}

    def sample(self, now, initial=False):
        psutil = self.psutil
        for p in psutil.process_iter(['name', 'create_time']):
            key = (p.pid, p.info['create_time'])
            try:
                cur = self.counters(p)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            proc = self.procs.get(key)
            if proc is None:
                try:
                    cmdline = ' '.join(p.cmdline())[:300]
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    cmdline = ''
                # processes started since the previous sample did all their
                # work since then
                proc = self.procs[key] = {
                    'pid': p.pid, 'name': p.info['name'], 'cmdline': cmdline,
                    'first': cur if initial else dict.fromkeys(cur, 0),
                    'last': cur if initial else dict.fromkeys(cur, 0),
                    'first_seen': now}
            # The counters of some processes, e.g. protected ones, can go
            # backwards, presumably when psutil reads them differently.
            # Ignore such readings, rather than count the activity since
            # twice when the counters are back to the previous value.
            cur = {k: max(cur[k], proc['last'][k]) for k in PROCESS_COUNTERS}
            delta = {k: cur[k] - proc['last'][k] for k in PROCESS_COUNTERS}
            proc['last'] = cur
            proc['last_seen'] = now
            if delta['read_bytes'] >= PROCESS_IO_THRESHOLD or \
                    delta['write_bytes'] >= PROCESS_IO_THRESHOLD or \
                    delta['cpu_user'] + delta['cpu_system'] >= PROCESS_CPU_THRESHOLD:
                self.intervals.append(dict(time=round(now, 3), pid=p.pid,
                                           name=p.info['name'], **delta,
                                           cmdline=proc['cmdline']))

    def totals(self):
        """The activity of each process over the recording, excluding what
        processes running at its start did before"""
        out = []
        for proc in self.procs.values():
            t = {k: proc['last'][k] - proc['first'][k] for k in PROCESS_COUNTERS}
            if t['cpu_user'] + t['cpu_system'] < 0.01 and \
                    t['read_bytes'] + t['write_bytes'] == 0:
                continue
            out.append(dict(pid=proc['pid'], name=proc['name'],
                            first_seen=round(proc['first_seen'], 3),
                            last_seen=round(proc['last_seen'], 3),
                            **{k: round(v, 3) for k, v in t.items()},
                            cmdline=proc['cmdline']))
        return out


def record(args):
    import psutil

    if os.path.exists(args.stop_file):
        os.unlink(args.stop_file)
    if os.path.dirname(args.output):
        os.makedirs(os.path.dirname(args.output), exist_ok=True)

    # Per-process CPU and I/O, if requested and supported, e.g. not on macOS
    procs = None
    if args.process_io and hasattr(psutil.Process, 'io_counters'):
        procs = ProcessSampler(psutil)
        proc_next = time.monotonic() + args.process_io

    start = time.monotonic()
    rows = [sample(psutil, start)]
    while not os.path.exists(args.stop_file):
        time.sleep(args.interval)
        rows.append(sample(psutil, start))
        if procs and time.monotonic() >= proc_next:
            procs.sample(time.time())
            proc_next += args.process_io
    os.unlink(args.stop_file)

    with open(args.output + '.csv', 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    if procs:
        procs.sample(time.time())
        totals = procs.totals()
        with open(args.output + '-process-io.csv', 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=['time', 'pid', 'name', *PROCESS_COUNTERS,
                                              'cmdline'])
            w.writeheader()
            w.writerows(procs.intervals)
        with open(args.output + '-process-totals.csv', 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=['pid', 'name', 'first_seen', 'last_seen',
                                              *PROCESS_COUNTERS, 'cmdline'])
            w.writeheader()
            w.writerows(totals)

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
    if procs:
        # Per-process I/O counts all reads and writes, including those
        # served by the page cache, not just disk I/O
        for title, key in (('using the most CPU', lambda t: t['cpu_user'] + t['cpu_system']),
                           ('reading or writing the most', lambda t: max(t['read_bytes'], t['write_bytes']))):
            lines.append('processes ' + title + ':')
            for t in sorted(totals, key=key, reverse=True)[:20]:
                lines.append('  CPU {:.1f}s, read {:.0f} MB, written {:.0f} MB: {} (pid {}) {}'.format(
                    t['cpu_user'] + t['cpu_system'], t['read_bytes'] / 1e6,
                    t['write_bytes'] / 1e6, t['name'], t['pid'], t['cmdline'][:120]))

    with open(args.output + '-summary.txt', 'w', encoding='utf-8') as f:
        for l in lines:
            print(l)
            f.write(l + '\n')


def stop(args):
    open(args.stop_file, 'w').close()


def test_lanes(tests):
    """Assign each test, a dict with 'start' and 'duration', to the first lane
    that is free when it starts, as (lane, test) pairs, and return them with
    the number of lanes.  meson doesn't record which of its concurrently
    running tests' slots ran a test, this reconstructs them."""
    ends = []
    lanes = []
    for t in sorted(tests, key=lambda t: t['start']):
        end = t['start'] + (t['duration'] or 0)
        for lane, e in enumerate(ends):
            # timestamps are rounded, allow for a little overlap
            if e <= t['start'] + 0.01:
                ends[lane] = end
                break
        else:
            lane = len(ends)
            ends.append(end)
        lanes.append((lane, t))
    return lanes, len(ends)


def plot(args):
    import html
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
    # Optional phases of the job, (name, start, end) as epoch times, shown as
    # a bar below the other plots.
    phases = getattr(args, 'phases', None)

    # Optional tests run during the recording, dicts with 'test', 'start'
    # (epoch time), 'duration', 'result' and 'failed', shown below the CPU
    # usage, one lane per concurrently running test.
    tests = [t for t in getattr(args, 'tests', None) or []
             if t.get('start') is not None]
    lanes, nlanes = test_lanes(tests)

    # name and height of each plot, 5 corresponding to 3 inches
    layout = [('cpu', 5)]
    if nlanes:
        layout.append(('tests', max(2, 0.5 * nlanes)))
    layout += [('mem', 5), ('procs', 5)]
    if have_disk:
        layout.append(('disk', 5))
    if phases:
        layout.append(('phases', 1))
    fig, axlist = plt.subplots(
        len(layout), 1, sharex=True,
        figsize=(12, 0.6 * sum(h for name, h in layout)),
        gridspec_kw={'height_ratios': [h for name, h in layout]})
    ax = dict(zip((name for name, h in layout), axlist))

    for k in cpu:
        if k == 'cpu_idle':
            continue
        r = rate(k)
        if max(r) > 0.01 * max(total):
            ax['cpu'].plot(t, [100 * v / tot for v, tot in zip(r, total)],
                         label=k[4:])
    # Plot idle time on top, to show how much CPU is unused, without having
    # to add up the other lines.
    ax['cpu'].plot(t, [100 * v / tot for v, tot in zip(rate('cpu_idle'), total)],
                 color='black', ls='--', lw=0.8, label='idle')
    ax['cpu'].set_ylim(0, 100)
    ax['cpu'].set_ylabel('% of all CPUs')
    ax['cpu'].legend(loc='upper left')

    ax['mem'].plot([r['t'] for r in rows], [r['mem_used'] / 1e9 for r in rows],
                 label='used')
    ax['mem'].plot([r['t'] for r in rows],
                   [r['mem_available'] / 1e9 for r in rows], label='available')
    ax['mem'].set_ylabel('memory GB')
    ax['mem'].legend(loc='upper left')
    if 'mem_dirty' in rows[0]:
        dax = ax['mem'].twinx()
        dax.plot([r['t'] for r in rows], [r['mem_dirty'] / 1e6 for r in rows],
                 color='tab:red', ls='--', label='dirty')
        dax.set_ylabel('dirty MB', color='tab:red')

    ax['procs'].plot([r['t'] for r in rows], [r['processes'] for r in rows])
    ax['procs'].set_ylabel('processes')

    # The SVG version shows the name and details of each test when hovering
    # over its bar, with these titles.
    titles = {}
    test_labels = []
    if nlanes:
        tax = ax['tests']
        t0 = rows[0]['time'] - rows[0]['t']
        end = rows[-1]['t']
        for n, (lane, test) in enumerate(lanes):
            s = test['start'] - t0
            d = test['duration'] or 0
            # alternate shades, to tell adjacent tests apart
            color = 'tab:red' if test['failed'] else \
                ('#4878cf' if n % 2 else '#98b3e0')
            bar = tax.barh(lane, d, left=s, height=0.8, lw=0, color=color)[0]
            gid = 'test-{}'.format(n)
            bar.set_gid(gid)
            titles[gid] = '{}: {:.1f}s, {}, {:.0f}s to {:.0f}s'.format(
                test['test'], d, test['result'], s, s + d)
            if d >= 0.003 * end:
                test_labels.append((tax.text(s + d / 2, lane, test['test'].split('/')[-1],
                                        ha='center', va='center', fontsize=6), bar))
        tax.set_ylim(nlanes - 0.5, -0.5)
        tax.set_yticks([])
        tax.set_ylabel('tests')

    if phases:
        # seconds since the start of the recording
        t0 = rows[0]['time'] - rows[0]['t']
        end = rows[-1]['t']
        pax = ax['phases']
        seen = {}
        for name, s0, s1 in phases:
            s0, s1 = max(s0 - t0, 0), min(s1 - t0, end)
            if s1 <= s0:
                continue
            color = args.phase_colors.get(name, 'gray')
            seen[name] = color
            pax.broken_barh([(s0, s1 - s0)], (0, 1), lw=0, color=color)
            if s1 - s0 >= 0.04 * end:
                pax.text((s0 + s1) / 2, 0.5, '{} {}:{:02d}'.format(
                    name, int(s1 - s0) // 60, int(s1 - s0) % 60),
                    ha='center', va='center', fontsize=8)
        pax.set_ylim(0, 1)
        pax.set_yticks([])
        # Short phases are not labeled, so also show a legend
        from matplotlib.patches import Patch
        fig.legend(handles=[Patch(color=c, label=n) for n, c in seen.items()],
                   loc='lower center', ncol=len(seen), frameon=False)

    if have_disk:
        gbax = ax['disk'].twinx()
        tt = [r['t'] for r in rows]
        # The counters count from boot, so the totals include the I/O before
        # the recording started, e.g. while the machine waited for the job.
        for k, color, label in (('disk_read_bytes', 'tab:blue', 'read'),
                                ('disk_write_bytes', 'tab:orange', 'write')):
            ax['disk'].plot(t, rate(k, 1e6), color=color, label=label + ' MB/s')
            gbax.plot(tt, [r[k] / 1e9 for r in rows],
                      color=color, ls='--', label=label + ' GB since boot')
        ax['disk'].set_ylabel('disk MB/s')
        gbax.set_ylabel('GB since boot (dashed)')
        gbax.set_ylim(bottom=0)
        handles, labels = ax['disk'].get_legend_handles_labels()
        h2, l2 = gbax.get_legend_handles_labels()
        ax['disk'].legend(handles + h2, labels + l2, loc='upper left', ncol=2)

    axlist[-1].set_xlabel('seconds')
    fig.tight_layout(rect=(0, 0.03 if phases else 0, 1, 1))
    # Only keep the names of tests that fit into their bar, or else their
    # number, e.g. "058" for "058_shutdown_crash_restart"
    renderer = fig.canvas.get_renderer()
    for label, bar in test_labels:
        width = bar.get_window_extent(renderer).width - 4
        if label.get_window_extent(renderer).width <= width:
            continue
        label.set_text(label.get_text().split('_')[0])
        if label.get_window_extent(renderer).width > width:
            label.remove()
    fig.savefig(args.png, dpi=100)
    if getattr(args, 'svg', None):
        # store text as text, which is considerably smaller
        with matplotlib.rc_context({'svg.fonttype': 'none'}):
            fig.savefig(args.svg)
        if titles:
            with open(args.svg, encoding='utf-8') as f:
                svg = f.read()
            # replace the ids, which would not be unique in a page showing
            # several plots
            svg = re.sub(r'<g id="(test-\d+)">',
                         lambda m: '<g><title>{}</title>'.format(
                             html.escape(titles[m.group(1)])), svg)
            with open(args.svg, 'w', encoding='utf-8') as f:
                f.write(svg)


def main():
    parser = argparse.ArgumentParser(
        description='record system-wide resource usage over time')
    sub = parser.add_subparsers(dest='command', required=True)

    p = sub.add_parser('record', help='record until the stop file exists')
    p.add_argument('--output', required=True, help='output file prefix')
    p.add_argument('--stop-file', required=True)
    p.add_argument('--interval', type=float, default=1.0,
                   help='sample interval in seconds')
    p.add_argument('--process-io', type=float, default=0, metavar='SECONDS',
                   help='also record the CPU time and I/O of each process at '
                   'this interval, to PREFIX-process-io.csv and '
                   'PREFIX-process-totals.csv')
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
