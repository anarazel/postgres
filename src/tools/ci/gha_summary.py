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
import subprocess
import sys
import urllib.error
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

def cpu_model():
    """The CPU model, as shown by the sysinfo steps"""
    if sys.platform == 'win32':
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r'HARDWARE\DESCRIPTION\System\CentralProcessor\0') as key:
            return winreg.QueryValueEx(key, 'ProcessorNameString')[0].strip()
    if sys.platform == 'darwin':
        return subprocess.run(['sysctl', '-n', 'machdep.cpu.brand_string'],
                              capture_output=True, text=True,
                              check=True).stdout.strip()
    with open('/proc/cpuinfo') as f:
        for line in f:
            if line.startswith('model name'):
                return line.split(':', 1)[1].strip()
    return None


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
        'cpu_model': cpu_model(),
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def job_host(job):
    """Cloud provider and region of a GitHub hosted runner, e.g. "Azure
    centralus", from the start of the job's log.  Empty for self-hosted
    runners."""
    url = '{}/repos/{}/actions/jobs/{}/logs'.format(
        os.environ['GITHUB_API_URL'], os.environ['GITHUB_REPOSITORY'], job['id'])
    req = urllib.request.Request(
        url, headers={'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'],
                      'Accept': 'application/vnd.github+json'})
    # The API redirects to the log's location, which must not get our token
    try:
        urllib.request.build_opener(_NoRedirect).open(req)
        raise RuntimeError('no redirect for log of job {}'.format(job['id']))
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise
        location = e.headers['Location']
    with urllib.request.urlopen(location) as resp:
        head = resp.read(65536).decode('utf-8', errors='replace')
    fields = dict(re.findall(r'Z (Cloud|Region): (\S+)', head))
    return ' '.join(fields[k] for k in ('Cloud', 'Region') if k in fields)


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
    created = parse_time(job['created_at'])
    start, end = parse_time(job['started_at']), parse_time(job['completed_at'])
    times = {'queued': start - created, 'total': end - start, 'spans': []}
    spans = {'build': [], 'test': []}
    configure = []
    for s in job.get('steps', []):
        kind = step_kind(s['name'])
        if kind is None or not s.get('started_at') or not s.get('completed_at') \
                or s.get('conclusion') == 'skipped':
            continue
        span = (parse_time(s['started_at']), parse_time(s['completed_at']))
        spans[kind].append(span)
        if s['name'].lower() == 'configure':
            configure.append(span)
    for kind in ('build', 'test'):
        merged = merge_spans(spans[kind])
        times[kind] = sum(s1 - s0 for s0, s1 in merged)
        times['spans'] += [(kind, s0, s1) for s0, s1 in merged]
    both = merge_spans(spans['build'] + spans['test'])
    first = both[0][0] if both else end
    times['setup'] = first - start
    times['other'] = times['total'] - times['setup'] - \
        sum(s1 - s0 for s0, s1 in both)

    # Phases for plotting.  Configure is shown separately from the rest of
    # the build, as it is mostly single-threaded.
    phases = [('queued', created, start), ('setup', start, first)]
    for s0, s1 in merge_spans(spans['build']):
        cuts = [(c0, c1) for c0, c1 in configure if s0 <= c0 and c1 <= s1]
        t = s0
        for c0, c1 in cuts:
            if c0 > t:
                phases.append(('build', t, c0))
            phases.append(('configure', c0, c1))
            t = c1
        if t < s1:
            phases.append(('build', t, s1))
    phases += [('test', s0, s1) for s0, s1 in merge_spans(spans['test'])]
    t = first
    for s0, s1 in both + [(end, end)]:
        if s0 > t:
            phases.append(('other', t, s0))
        t = max(t, s1)
    times['phases'] = phases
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


def short_cpu_model(model):
    """E.g. "AMD EPYC 7763" for "AMD EPYC 7763 64-Core Processor" """
    if not model:
        return ''
    model = re.sub(r'\((R|TM)\)|\bCPU\b|\bProcessor\b|\d+-Core|@.*', '', model)
    return ' '.join(model.split())


def fmt_dur(secs):
    if secs is None:
        return ''
    secs = int(round(secs))
    return '{}:{:02d}'.format(secs // 60, secs % 60)


def summarize_run(args):
    os.makedirs(args.output, exist_ok=True)

    artifacts = {}
    # Normally each job's artifact is in its own directory, but if there's
    # only one, it gets extracted directly into the download directory.
    for path in glob.glob(os.path.join(args.artifacts, '**', 'job.json'),
                          recursive=True):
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
        if job['name'] in IGNORED_JOBS or \
                (own_runner and job.get('runner_name') == own_runner):
            continue
        if job['conclusion'] == 'skipped' or not job.get('started_at'):
            # Names of skipped matrix jobs contain unexpanded expressions,
            # like "Slice ${{ matrix.slice }}"
            skipped.append(re.sub(r'(\s*-)?[^-]*\$\{\{.*', '', job['name']))
            continue
        if not job.get('completed_at'):
            continue
        job['times'] = job_times(job)
        job['host'] = job_host(job)
        job['artifact'] = artifacts.get(job.get('runner_name'))
        jobs.append(job)
    jobs.sort(key=lambda j: j['name'])
    if not jobs:
        print('no jobs to summarize')
        return
    run_start = min(parse_time(j['created_at']) for j in jobs)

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

    md.append('| Job | Result | Host | CPUs | Queued | Total | Setup | Build '
              '| Test | Other | CPU% in tests | Disk GB read/written '
              '| Tests ok/failed/skipped | Test CPU s |')
    md.append('|---|---|---|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|')
    for job in jobs:
        t = job['times']
        busy = ''
        io = ''
        counts = ''
        test_cpu = ''
        cpus = ''
        a = job['artifact']
        if a:
            model = short_cpu_model(a.get('cpu_model'))
            cpus = '{} × {}'.format(a['cpus'], model) if model else str(a['cpus'])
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
        md.append('| [{}]({}) | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |'.format(
            job['name'], job['html_url'], job['conclusion'], job['host'], cpus,
            fmt_dur(t['queued']), fmt_dur(t['total']), fmt_dur(t['setup']),
            fmt_dur(t['build']), fmt_dur(t['test']), fmt_dur(t['other']),
            busy, io, counts, test_cpu))
    md.append('')
    if skipped:
        md.append('Skipped: ' + ', '.join(sorted(skipped)))
        md.append('')

    write_tests_by_runtime(jobs, os.path.join(args.output, 'tests-by-runtime.txt'))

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


def write_tests_by_runtime(jobs, path):
    """All tests of all jobs, longest running first"""
    rows = []
    for job in jobs:
        if not job['artifact']:
            continue
        for t in job['artifact']['tests']:
            u = t.get('usage')
            cpu = u['user_s'] + u['system_s'] if u else None
            rows.append((t['duration'] or 0, job['name'], t['test'], t['result'],
                         cpu, 100 * u['system_s'] / cpu if u and cpu else None,
                         u.get('processes') if u else None))
    rows.sort(key=lambda r: r[0], reverse=True)
    fmt = '{:>8} {:>8} {:>8} {:>6}  {:<10} {:<36} {}\n'
    with open(path, 'w') as f:
        f.write(fmt.format('wall s', 'CPU s', 'system%', 'procs', 'result',
                           'job', 'test'))
        for wall, job, test, result, cpu, system, procs in rows:
            f.write(fmt.format(
                '{:.1f}'.format(wall),
                '' if cpu is None else '{:.1f}'.format(cpu),
                '' if system is None else '{:.0f}'.format(system),
                '' if procs is None else procs, result, job, test))


PHASE_COLORS = {
    'queued': '#c7c7c7',
    'setup': 'tab:brown',
    'configure': '#c5b0d5',
    'build': 'tab:purple',
    'test': 'tab:green',
    'other': '#7f7f7f',
}


def plot_timeline(jobs, run_start, path):
    """CPU utilization of all jobs on a common time axis, with their phases"""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.patches import Patch

    # Each job gets a resource usage plot with a bar showing its phases
    # directly below.
    height = 2.1 * len(jobs) + 1.2
    fig = plt.figure(figsize=(14, height))
    outer = fig.add_gridspec(len(jobs), 1, hspace=0.5, left=0.05, right=0.94,
                             top=1 - 0.75 / height, bottom=0.5 / height)
    minutes = lambda t: (t - run_start) / 60
    first = None
    handles = {}
    for i, job in enumerate(jobs):
        inner = outer[i].subgridspec(2, 1, height_ratios=[5, 1], hspace=0.08)
        ax = fig.add_subplot(inner[0], sharex=first)
        first = first or ax
        pax = fig.add_subplot(inner[1], sharex=first)
        ax.tick_params(axis='x', labelbottom=False)
        t = job['times']

        # The phases of the job, as a bar below its resource usage
        for kind, s0, s1 in t['phases']:
            if s1 <= s0:
                continue
            pax.broken_barh([(minutes(s0), (s1 - s0) / 60)], (0, 1),
                            color=PHASE_COLORS[kind], lw=0)
            if s1 - s0 >= 90:
                pax.text(minutes((s0 + s1) / 2), 0.5, fmt_dur(s1 - s0),
                         ha='center', va='center', fontsize=7,
                         color='white' if kind in ('build', 'test', 'setup', 'other')
                         else 'black')
        pax.set_ylim(0, 1)
        pax.set_yticks([])
        pax.tick_params(axis='x', labelbottom=(i == len(jobs) - 1))

        rows = job['artifact']['resmon'] if job['artifact'] else None
        if rows:
            fields = [k for k in rows[0] if k.startswith('cpu_') and
                      not k.startswith('cpu_guest')]
            x, user, system = [], [], []
            for prev, cur in zip(rows, rows[1:]):
                tot = sum(cur[k] - prev[k] for k in fields)
                if tot <= 0:
                    continue
                x.append(minutes(cur['time']))
                user.append(100 * sum(cur[k] - prev[k] for k in ('cpu_user', 'cpu_nice') if k in cur) / tot)
                system.append(100 * sum(cur[k] - prev[k] for k in fields
                                        if k not in ('cpu_user', 'cpu_nice', 'cpu_idle', 'cpu_iowait')) / tot)
            ax.stackplot(x, user, system, labels=['CPU user', 'CPU system'],
                         lw=0, colors=['tab:blue', 'tab:orange'])
            if 'disk_read_bytes' in rows[0]:
                ax2 = ax.twinx()
                for k, color, label in (('disk_read_bytes', 'tab:red', 'disk read'),
                                        ('disk_write_bytes', 'black', 'disk write')):
                    y = [(cur[k] - prev[k]) / 1e6 / (cur['time'] - prev['time'])
                         for prev, cur in zip(rows, rows[1:])
                         if cur['time'] > prev['time']]
                    xx = [minutes(cur['time'])
                          for prev, cur in zip(rows, rows[1:])
                          if cur['time'] > prev['time']]
                    ax2.plot(xx, y, color=color, lw=0.6, label=label)
                ax2.set_ylim(bottom=0)
                ax2.set_ylabel('disk MB/s', fontsize=8)
            for a in (ax, ax2) if 'disk_read_bytes' in rows[0] else (ax,):
                for h, l in zip(*a.get_legend_handles_labels()):
                    handles.setdefault(l, h)
        ax.set_ylim(0, 100)
        ax.set_ylabel('CPU %')
        ax.set_title('{} ({})'.format(job['name'], job['conclusion']),
                     fontsize=9, loc='left')

    for k, c in PHASE_COLORS.items():
        handles[k] = Patch(color=c)
    fig.legend(handles.values(), handles.keys(), loc='upper center',
               ncol=len(handles), fontsize=8, frameon=False,
               bbox_to_anchor=(0.5, 1 - 0.1 / height))
    pax.set_xlabel('minutes since the first job was queued')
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
            png=os.path.join(outdir, 'resources-{}.png'.format(name)),
            phases=job['times']['phases'], phase_colors=PHASE_COLORS))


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
