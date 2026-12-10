#!/usr/bin/env python3
#
# Summarize a CI run on GitHub Actions.
#
#   gha_summary.py job --output DIR [--build DIR] [--job-index N]
#       Run at the end of each job: collect the job's test results and the
#       per-test resource usage recorded by testwrap into DIR, which is
#       uploaded as an artifact, and print the most expensive tests.
#
#   gha_summary.py run --artifacts DIR --output DIR
#       Run in the summary job: combine the artifacts of all jobs with the job
#       and step timings from the GitHub API into a summary of the whole run,
#       appended to $GITHUB_STEP_SUMMARY and also written to DIR, together
#       with plots of the resource usage recorded by resmon.py.
#
# src/tools/ci/gha_summary.py

import argparse
import csv
import glob
import json
import os
import re
import sys
import urllib.request
from datetime import datetime

FAILED_RESULTS = ('FAIL', 'ERROR', 'TIMEOUT', 'UNEXPECTEDPASS', 'INTERRUPT')

# jobs that don't build or test anything
IGNORED_JOBS = ('Report if not opted into CI', 'Determine enabled jobs',
                'Summary')


def test_name(meson_name):
    """'postgresql:recovery / recovery/001_x' or 'recovery - postgresql:recovery/001_x'"""
    m = re.search(r'([^\s:/]+/\S+)\s*$', meson_name)
    return m.group(1) if m else meson_name


#
# job subcommand
#

def collect_job(args):
    os.makedirs(args.output, exist_ok=True)

    tests = {}
    for path in sorted(glob.glob(os.path.join(args.build, 'meson-logs', '*.json'))):
        logbase = os.path.basename(path)[:-len('.json')]
        with open(path, encoding='utf-8', errors='replace') as f:
            for line in f:
                try:
                    t = json.loads(line)
                    name = test_name(t['name'])
                    entry = {'test': name, 'logbase': logbase,
                             'result': t['result'],
                             'start': t['starttime'], 'duration': t['duration']}
                except (ValueError, KeyError, TypeError):
                    continue
                tests[(logbase, name)] = entry

    usage = {}
    for path in glob.glob(os.path.join(args.build, 'testrun', '*', '*',
                                       'resource_usage.json')):
        with open(path) as f:
            usage['/'.join(path.split(os.sep)[-3:-1])] = json.load(f)

    by_name = {}
    for entry in tests.values():
        by_name.setdefault(entry['test'], entry)
    for name, u in usage.items():
        entry = by_name.get(name)
        if entry is None:
            entry = tests[('', name)] = {'test': name, 'logbase': '',
                                         'result': '', 'start': None,
                                         'duration': u['wall_s']}
        entry['usage'] = u

    job = {
        'job': os.environ.get('GITHUB_JOB'),
        'job_index': args.job_index,
        'runner_name': os.environ.get('RUNNER_NAME'),
        'runner_os': os.environ.get('RUNNER_OS'),
        'cpus': os.cpu_count(),
    }
    with open(os.path.join(args.output, 'job.json'), 'w') as f:
        json.dump(job, f)
    with open(os.path.join(args.output, 'tests.json'), 'w') as f:
        json.dump(list(tests.values()), f)

    # Print the most CPU intensive tests, to see them without the summary job
    used = [e for e in tests.values() if 'usage' in e]
    if not used:
        return
    for e in used:
        e['cpu_s'] = e['usage']['user_s'] + e['usage']['system_s']
    used.sort(key=lambda e: e['cpu_s'], reverse=True)
    cpu = sum(e['cpu_s'] for e in used)
    system = sum(e['usage']['system_s'] for e in used)
    incomplete = sum(1 for e in used if not e['usage']['complete'])
    print('{} tests: CPU {:.0f}s ({:.0f}% system){}'.format(
        len(used), cpu, 100 * system / cpu if cpu else 0,
        ', {} incomplete'.format(incomplete) if incomplete else ''))
    print('{:<50} {:>8} {:>8} {:>8}'.format('test', 'CPU s', 'system%', 'wall s'))
    for e in used[:args.top]:
        print('{:<50} {:>8.1f} {:>8.0f} {:>8.1f}'.format(
            e['test'], e['cpu_s'],
            100 * e['usage']['system_s'] / e['cpu_s'] if e['cpu_s'] else 0,
            e['usage']['wall_s']))


#
# run subcommand
#

def parse_time(s):
    return datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp() if s else None


def github_jobs():
    url = '{}/repos/{}/actions/runs/{}/attempts/{}/jobs?per_page=100'.format(
        os.environ['GITHUB_API_URL'], os.environ['GITHUB_REPOSITORY'],
        os.environ['GITHUB_RUN_ID'], os.environ['GITHUB_RUN_ATTEMPT'])
    jobs = []
    page = 1
    while True:
        req = urllib.request.Request(
            '{}&page={}'.format(url, page),
            headers={'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'],
                     'Accept': 'application/vnd.github+json'})
        with urllib.request.urlopen(req) as resp:
            batch = json.load(resp)['jobs']
        jobs += batch
        if len(batch) < 100:
            return jobs
        page += 1


def step_kind(name):
    n = name.lower()
    if n.startswith('test'):
        return 'test'
    if n in ('configure', 'build') or 'warnings' in n or \
            n.startswith('build ') or n.startswith('headerscheck'):
        return 'build'
    return None


def merge_spans(spans):
    """Merge overlapping (start, end) spans, e.g. of steps run in parallel"""
    merged = []
    for s0, s1 in sorted(spans):
        if merged and s0 <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], s1)
        else:
            merged.append([s0, s1])
    return merged


def job_times(job):
    start, end = parse_time(job['started_at']), parse_time(job['completed_at'])
    times = {'queued': start - parse_time(job['created_at']),
             'total': end - start, 'spans': []}
    spans = {'build': [], 'test': []}
    for s in job.get('steps', []):
        kind = step_kind(s['name'])
        if kind is None or not s.get('started_at') or not s.get('completed_at') \
                or s.get('conclusion') == 'skipped':
            continue
        spans[kind].append((parse_time(s['started_at']),
                            parse_time(s['completed_at'])))
    for kind in ('build', 'test'):
        merged = merge_spans(spans[kind])
        times[kind] = sum(s1 - s0 for s0, s1 in merged)
        times['spans'] += [(kind, s0, s1) for s0, s1 in merged]
    both = merge_spans(spans['build'] + spans['test'])
    times['setup'] = (both[0][0] if both else end) - start
    times['other'] = times['total'] - times['setup'] - \
        sum(s1 - s0 for s0, s1 in both)
    return times


def load_resmon(path):
    if not os.path.exists(path):
        return None
    with open(path) as f:
        rows = [{k: float(v) for k, v in r.items()} for r in csv.DictReader(f)]
    return rows if len(rows) > 1 and 'time' in rows[0] else None


def cpu_busy(rows, t0=None, t1=None):
    """CPU utilization in % between t0 and t1, from cumulative counters"""
    sel = [r for r in rows if (t0 is None or r['time'] >= t0) and
           (t1 is None or r['time'] <= t1)]
    if len(sel) < 2:
        return None
    first, last = sel[0], sel[-1]
    fields = [k for k in first if k.startswith('cpu_') and
              not k.startswith('cpu_guest')]
    total = sum(last[k] - first[k] for k in fields)
    idle = sum(last[k] - first[k] for k in ('cpu_idle', 'cpu_iowait') if k in first)
    return 100 * (total - idle) / total if total else None


def disk_io(rows):
    """GB read and written over the whole recording"""
    if 'disk_read_bytes' not in rows[0]:
        return None
    first, last = rows[0], rows[-1]
    return ((last['disk_read_bytes'] - first['disk_read_bytes']) / 1e9,
            (last['disk_write_bytes'] - first['disk_write_bytes']) / 1e9)


def fmt_dur(secs):
    if secs is None:
        return ''
    secs = int(round(secs))
    return '{}:{:02d}'.format(secs // 60, secs % 60)


def summarize_run(args):
    os.makedirs(args.output, exist_ok=True)

    artifacts = {}
    for path in glob.glob(os.path.join(args.artifacts, '*', 'job.json')):
        with open(path) as f:
            info = json.load(f)
        d = os.path.dirname(path)
        with open(os.path.join(d, 'tests.json')) as f:
            info['tests'] = json.load(f)
        info['resmon'] = load_resmon(os.path.join(d, 'resource-usage.csv'))
        info['dir'] = d
        artifacts[info['runner_name']] = info

    own_runner = os.environ.get('RUNNER_NAME')
    jobs = []
    skipped = []
    for job in github_jobs():
        if job['name'] in IGNORED_JOBS or job.get('runner_name') == own_runner:
            continue
        if job['conclusion'] == 'skipped' or not job.get('started_at'):
            skipped.append(job['name'])
            continue
        if not job.get('completed_at'):
            continue
        job['times'] = job_times(job)
        job['artifact'] = artifacts.get(job.get('runner_name'))
        jobs.append(job)
    jobs.sort(key=lambda j: j['name'])
    if not jobs:
        print('no jobs to summarize')
        return
    run_start = min(parse_time(j['started_at']) for j in jobs)

    # Find the first failure of each failed job: its first failed test, by
    # the time the test finished, or otherwise its first failed step.
    failures = []
    for job in jobs:
        tests = job['artifact']['tests'] if job['artifact'] else []
        failed = [t for t in tests
                  if t['result'] in FAILED_RESULTS and t['start'] is not None]
        if failed:
            first = min(failed, key=lambda t: t['start'] + t['duration'])
            what = '{} ({})'.format(first['test'], first['result'])
            if len(failed) > 1:
                what += ', first of {} failed tests'.format(len(failed))
            failures.append((first['start'] + first['duration'], job, what))
        elif job['conclusion'] == 'failure':
            steps = [s for s in job.get('steps', [])
                     if s.get('conclusion') == 'failure' and s.get('completed_at')]
            if steps:
                s = min(steps, key=lambda s: parse_time(s['completed_at']))
                failures.append((parse_time(s['completed_at']), job,
                                 'step "{}"'.format(s['name'])))
            else:
                failures.append((parse_time(job['completed_at']), job,
                                 'job failed'))
    failures.sort(key=lambda f: f[0])

    md = ['## CI summary', '']
    if failures:
        when, job, what = failures[0]
        md.append('**First failure:** [{}]({}): {}, {} after the start of the run'.format(
            job['name'], job['html_url'], what, fmt_dur(when - run_start)))
        md.append('')
        if len(failures) > 1:
            md.append('Other failures, in order:')
            md.append('')
            for when, job, what in failures[1:]:
                md.append('- [{}]({}): {}, after {}'.format(
                    job['name'], job['html_url'], what, fmt_dur(when - run_start)))
            md.append('')

    md.append('| Job | Result | Queued | Total | Setup | Build | Test | Other '
              '| CPU% in tests | Disk GB read/written | Tests ok/failed/skipped '
              '| Test CPU s |')
    md.append('|---|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|')
    for job in jobs:
        t = job['times']
        busy = ''
        io = ''
        counts = ''
        test_cpu = ''
        a = job['artifact']
        if a:
            if a['resmon'] and t['test']:
                b = [cpu_busy(a['resmon'], s0, s1)
                     for kind, s0, s1 in t['spans'] if kind == 'test']
                b = [v for v in b if v is not None]
                busy = '{:.0f}'.format(sum(b) / len(b)) if b else ''
            if a['resmon']:
                rw = disk_io(a['resmon'])
                io = '{:.1f}/{:.1f}'.format(*rw) if rw else ''
            results = [x['result'] for x in a['tests'] if x['logbase'] != 'setup']
            if results:
                counts = '{}/{}/{}'.format(
                    results.count('OK'),
                    sum(results.count(r) for r in FAILED_RESULTS),
                    results.count('SKIP'))
            cpu = [x['usage']['user_s'] + x['usage']['system_s']
                   for x in a['tests'] if 'usage' in x]
            if cpu:
                test_cpu = '{:.0f}'.format(sum(cpu))
        md.append('| [{}]({}) | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |'.format(
            job['name'], job['html_url'], job['conclusion'],
            fmt_dur(t['queued']), fmt_dur(t['total']), fmt_dur(t['setup']),
            fmt_dur(t['build']), fmt_dur(t['test']), fmt_dur(t['other']),
            busy, io, counts, test_cpu))
    md.append('')
    if skipped:
        md.append('Skipped: ' + ', '.join(sorted(skipped)))
        md.append('')

    try:
        plot_timeline(jobs, run_start, os.path.join(args.output, 'timeline.png'))
        plot_jobs(jobs, args.output)
    except ImportError:
        md.append('(no plots, matplotlib is not installed)')
        md.append('')

    text = '\n'.join(md) + '\n'
    with open(os.path.join(args.output, 'summary.md'), 'w') as f:
        f.write(text)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as f:
            f.write(text)
    print(text)


def plot_timeline(jobs, run_start, path):
    """CPU utilization of all jobs on a common time axis"""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(len(jobs), 1, sharex=True, squeeze=False,
                             figsize=(14, 1.6 * len(jobs) + 1))
    legend = False
    for ax, job in zip(axes[:, 0], jobs):
        t = job['times']
        for kind, s0, s1 in t['spans']:
            ax.axvspan((s0 - run_start) / 60, (s1 - run_start) / 60,
                       color='tab:purple' if kind == 'build' else 'tab:green',
                       alpha=0.12, lw=0)
        rows = job['artifact']['resmon'] if job['artifact'] else None
        if rows:
            fields = [k for k in rows[0] if k.startswith('cpu_') and
                      not k.startswith('cpu_guest')]
            x, user, system = [], [], []
            for prev, cur in zip(rows, rows[1:]):
                tot = sum(cur[k] - prev[k] for k in fields)
                if tot <= 0:
                    continue
                x.append((cur['time'] - run_start) / 60)
                user.append(100 * sum(cur[k] - prev[k] for k in ('cpu_user', 'cpu_nice') if k in cur) / tot)
                system.append(100 * sum(cur[k] - prev[k] for k in fields
                                        if k not in ('cpu_user', 'cpu_nice', 'cpu_idle', 'cpu_iowait')) / tot)
            ax.stackplot(x, user, system, labels=['user', 'system'], lw=0,
                         colors=['tab:blue', 'tab:orange'])
            if 'disk_read_bytes' in rows[0]:
                ax2 = ax.twinx()
                for k, color, label in (('disk_read_bytes', 'tab:green', 'disk read'),
                                        ('disk_write_bytes', 'black', 'disk write')):
                    y = [(cur[k] - prev[k]) / 1e6 / (cur['time'] - prev['time'])
                         for prev, cur in zip(rows, rows[1:])
                         if cur['time'] > prev['time']]
                    xx = [(cur['time'] - run_start) / 60
                          for prev, cur in zip(rows, rows[1:])
                          if cur['time'] > prev['time']]
                    ax2.plot(xx, y, color=color, lw=0.6, label=label)
                ax2.set_ylim(bottom=0)
                ax2.set_ylabel('disk MB/s', fontsize=8)
            if not legend:
                handles, labels = ax.get_legend_handles_labels()
                if 'disk_read_bytes' in rows[0]:
                    h2, l2 = ax2.get_legend_handles_labels()
                    handles, labels = handles + h2, labels + l2
                ax.legend(handles, labels, loc='upper right', fontsize=8)
                legend = True
        ax.set_ylim(0, 100)
        ax.set_ylabel('CPU %')
        ax.set_title('{} ({})'.format(job['name'], job['conclusion']),
                     fontsize=9, loc='left')
    axes[-1, 0].set_xlabel('minutes since the start of the first job '
                           '(shaded: build steps purple, test steps green)')
    fig.tight_layout()
    fig.savefig(path, dpi=90)
    plt.close(fig)


def plot_jobs(jobs, outdir):
    """Detailed resource usage plot of each job"""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import resmon

    for job in jobs:
        a = job['artifact']
        if not a or not a['resmon']:
            continue
        name = re.sub(r'[^A-Za-z0-9]+', '-', job['name']).strip('-')
        resmon.plot(argparse.Namespace(
            csv=os.path.join(a['dir'], 'resource-usage.csv'),
            png=os.path.join(outdir, 'resources-{}.png'.format(name))))


def main():
    parser = argparse.ArgumentParser(description='summarize a CI run')
    sub = parser.add_subparsers(dest='command', required=True)

    p = sub.add_parser('job', help='collect the results of a job')
    p.add_argument('--output', required=True)
    p.add_argument('--build', default='build')
    p.add_argument('--job-index', type=int, default=0)
    p.add_argument('--top', type=int, default=20,
                   help='number of most CPU intensive tests to print')
    p.set_defaults(func=collect_job)

    p = sub.add_parser('run', help='summarize the whole run')
    p.add_argument('--artifacts', required=True)
    p.add_argument('--output', required=True)
    p.set_defaults(func=summarize_run)

    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
