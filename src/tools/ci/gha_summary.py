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
import base64
import collections
import csv
import glob
import gzip
import html
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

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

    # The build's ninja log, which has the duration of each build step.  It's
    # a hidden file, which upload-artifact skips by default.
    ninja_log = os.path.join(args.build, '.ninja_log')
    if os.path.exists(ninja_log):
        shutil.copyfile(ninja_log, os.path.join(args.output, 'ninja-log.txt'))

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
    centralus", and its image and version, e.g. "windows-2022
    20261207.389.1", from the start of the job's log.  Empty for self-hosted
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
    image = re.search(r'Z Image: (\S+)\r?\n\S+ Version: (\S+)', head)
    return (' '.join(fields[k] for k in ('Cloud', 'Region') if k in fields),
            ' '.join(image.groups()) if image else '')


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


def load_csv(path):
    if not os.path.exists(path):
        return None
    with open(path, newline='', encoding='utf-8') as f:
        return list(csv.DictReader(f))


def load_json(path):
    if not os.path.exists(path):
        return None
    # PowerShell may write a byte order mark
    with open(path, encoding='utf-8-sig') as f:
        return json.load(f)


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


def cpus_desc(artifact):
    """E.g. "4 × AMD EPYC 7763", from the job's artifact"""
    if not artifact:
        return ''
    model = short_cpu_model(artifact.get('cpu_model'))
    return '{} × {}'.format(artifact['cpus'], model) if model else str(artifact['cpus'])


def fmt_dur(secs):
    if secs is None:
        return ''
    secs = int(round(secs))
    return '{}:{:02d}'.format(secs // 60, secs % 60)


JOB_COLUMNS = ['Job', 'Result', 'Host', 'CPUs', 'Queued', 'Total', 'Setup',
               'Build', 'Test', 'Other', 'CPU% in tests',
               'Disk GB read/written', 'Tests ok/failed/skipped', 'Test CPU s']
NUMERIC_JOB_COLUMNS_START = 4


def job_cells(job):
    """Cells of the jobs table for a job, as (text, numeric sort value) pairs"""
    t = job['times']
    a = job['artifact']
    cells = [(job['name'], None), (job['conclusion'], None),
             (job['host'], None), (cpus_desc(a), None)]
    for k in ('queued', 'total', 'setup', 'build', 'test', 'other'):
        cells.append((fmt_dur(t[k]), t[k]))
    busy = io = counts = test_cpu = None
    if a:
        if a['resmon'] and t['test']:
            b = [cpu_busy(a['resmon'], s0, s1)
                 for kind, s0, s1 in t['spans'] if kind == 'test']
            b = [v for v in b if v is not None]
            busy = sum(b) / len(b) if b else None
        if a['resmon']:
            io = disk_io(a['resmon'])
        results = [x['result'] for x in a['tests'] if x['logbase'] != 'setup']
        if results:
            counts = (results.count('OK'),
                      sum(results.count(r) for r in FAILED_RESULTS),
                      results.count('SKIP'))
        cpu = [x['usage']['user_s'] + x['usage']['system_s']
               for x in a['tests'] if 'usage' in x]
        if cpu:
            test_cpu = sum(cpu)
    cells.append(('{:.0f}'.format(busy) if busy is not None else '', busy))
    cells.append(('{:.1f}/{:.1f}'.format(*io) if io else '', io[1] if io else None))
    cells.append(('{}/{}/{}'.format(*counts) if counts else '',
                  counts[1] if counts else None))
    cells.append(('{:.0f}'.format(test_cpu) if test_cpu is not None else '', test_cpu))
    return cells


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
        info['process_totals'] = load_csv(os.path.join(d, 'resource-usage-process-totals.csv'))
        info['process_io'] = load_csv(os.path.join(d, 'resource-usage-process-io.csv'))
        info['update_start'] = load_json(os.path.join(d, 'windows-update-start.json'))
        info['update_events'] = load_json(os.path.join(d, 'windows-update-events.json'))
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
        job['host'], job['image'] = job_host(job)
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

    md.append('| ' + ' | '.join(JOB_COLUMNS) + ' |')
    md.append('|' + '---|' * NUMERIC_JOB_COLUMNS_START +
              '--:|' * (len(JOB_COLUMNS) - NUMERIC_JOB_COLUMNS_START))
    for job in jobs:
        texts = [text for text, value in job_cells(job)]
        texts[0] = '[{}]({})'.format(job['name'], job['html_url'])
        md.append('| ' + ' | '.join(texts) + ' |')
    md.append('')
    if skipped:
        md.append('Skipped: ' + ', '.join(sorted(skipped)))
        md.append('')

    reports = [(job, update_report(job)) for job in jobs]
    reports = [(job, r) for job, r in reports if r]
    if reports:
        md.append('### Windows Update and Defender')
        md.append('')
        for job, r in reports:
            md.append('<details><summary>{}</summary>'.format(job['name']))
            md.append('')
            md.append('```')
            md += r
            md.append('```')
            md.append('</details>')
            md.append('')
        with open(os.path.join(args.output, 'windows-update-report.txt'), 'w') as f:
            for job, r in reports:
                f.write('\n'.join(r) + '\n\n')

    write_tests_by_runtime(jobs, os.path.join(args.output, 'tests-by-runtime.txt'))

    try:
        plot_timeline(jobs, run_start, os.path.join(args.output, 'timeline.png'))
        plot_jobs(jobs, args.output)
    except ImportError:
        md.append('(no plots, matplotlib is not installed)')
        md.append('')

    write_html(os.path.join(args.output, 'summary.html'), jobs, failures,
               run_start, skipped, args.output)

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
        # The machine a job ran on explains many differences in its timing
        machine = ', '.join(x for x in (job.get('host'), cpus_desc(job['artifact'])) if x)
        ax.set_title('{} ({}){}'.format(job['name'], job['conclusion'],
                                        ' - ' + machine if machine else ''),
                     fontsize=9, loc='left')

    for k, c in PHASE_COLORS.items():
        handles[k] = Patch(color=c)
    fig.legend(handles.values(), handles.keys(), loc='upper center',
               ncol=len(handles), fontsize=8, frameon=False,
               bbox_to_anchor=(0.5, 1 - 0.1 / height))
    pax.set_xlabel('minutes since the first job was queued')
    fig.savefig(path, dpi=90)
    # The HTML summary embeds an SVG version, which is smaller than a base64
    # encoded PNG, with text stored as text.
    with matplotlib.rc_context({'svg.fonttype': 'none'}):
        fig.savefig(os.path.splitext(path)[0] + '.svg')
    plt.close(fig)


HTML_JS = r"""
document.querySelectorAll('table.sortable').forEach(function (table) {
  var tbody = table.tBodies[0];
  var ths = table.tHead.rows[table.tHead.rows.length - 1].cells;
  var cur = -1, asc = false;
  function key(row, i, num) {
    var c = row.cells[i];
    if (num) {
      var v = c.getAttribute('data-v');
      return v === null || v === '' ? null : parseFloat(v);
    }
    return c.textContent;
  }
  function sortBy(i, dir) {
    var num = ths[i].getAttribute('data-type') !== 'str';
    var rows = Array.prototype.slice.call(tbody.rows);
    rows.sort(function (a, b) {
      var x = key(a, i, num), y = key(b, i, num);
      if (x === null && y === null) return 0;
      if (x === null) return 1;   /* empty cells always last */
      if (y === null) return -1;
      var r = num ? x - y : x.localeCompare(y);
      return dir ? r : -r;
    });
    rows.forEach(function (r) { tbody.appendChild(r); });
    for (var j = 0; j < ths.length; j++) ths[j].classList.remove('asc', 'desc');
    ths[i].classList.add(dir ? 'asc' : 'desc');
    cur = i; asc = dir;
  }
  for (var i = 0; i < ths.length; i++) {
    (function (i) {
      ths[i].addEventListener('click', function () {
        /* numbers descending first, text and ranks ascending */
        sortBy(i, cur === i ? !asc : ths[i].getAttribute('data-type') !== 'num');
      });
    })(i);
  }
  var def = table.getAttribute('data-default-sort');
  if (def !== null) sortBy(parseInt(def, 10), false);
});

/* See https://perfetto.dev/docs/visualization/deep-linking-to-perfetto-ui */
(function () {
  var button = document.getElementById('open-perfetto');
  if (!button) return;
  var origin = 'https://ui.perfetto.dev';
  function trace() {
    var data = atob(document.getElementById('trace').textContent);
    var bytes = Uint8Array.from(data, function (c) { return c.charCodeAt(0); });
    return new Response(new Blob([bytes]).stream()
      .pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
  }
  button.addEventListener('click', function () {
    /* only allowed while handling the click */
    var win = window.open(origin);
    if (!win) {
      alert('Could not open ' + origin + ', are popups blocked?');
      return;
    }
    trace().then(function (buffer) {
      /* Perfetto can only receive the trace once it is loaded, it answers a
         PING with PONG then */
      var timer = setInterval(function () { win.postMessage('PING', origin); }, 50);
      window.addEventListener('message', function onMessage(e) {
        if (e.origin !== origin || e.data !== 'PONG') return;
        clearInterval(timer);
        window.removeEventListener('message', onMessage);
        win.postMessage({perfetto: {buffer: buffer,
                                    title: button.getAttribute('data-title'),
                                    fileName: 'ci-trace.json'}}, origin);
      });
    });
  });
  document.getElementById('save-trace').addEventListener('click', function (e) {
    e.preventDefault();
    trace().then(function (buffer) {
      var a = document.createElement('a');
      a.href = URL.createObjectURL(new Blob([buffer], {type: 'application/json'}));
      a.download = 'ci-trace.json';
      a.click();
    });
  });
})();
"""

HTML_CSS = """
body { font-family: sans-serif; font-size: 13px; margin: 1em; }
table { border-collapse: collapse; margin-bottom: 1em; }
th, td { border: 1px solid #ccc; padding: 2px 5px; }
thead th { position: sticky; top: 0; background: #eee; cursor: pointer; }
thead tr.grp th { cursor: default; height: 1.2em; }
thead tr.grp + tr th { top: 1.6em; }
th.grp, td.grp { border-left: 2px solid #888; }
th.asc::after { content: " \\25B2"; }
th.desc::after { content: " \\25BC"; }
td.num { text-align: right; font-variant-numeric: tabular-nums; }
td.test { font-family: monospace; white-space: nowrap; }
td.fail { background: #f6c0b0; }
tbody tr:hover td { background-color: #ffffd0; }
img, svg { max-width: 100%; height: auto; }
"""


def embed_plot(path):
    """HTML for the plot at path, without extension.  Prefers the SVG version,
    which can be included directly, over the PNG version."""
    if os.path.exists(path + '.svg'):
        with open(path + '.svg', encoding='utf-8') as f:
            svg = f.read()
        # drop the XML declaration and doctype, they're not valid in HTML
        return svg[svg.index('<svg'):]
    with open(path + '.png', 'rb') as f:
        data = base64.b64encode(f.read()).decode('ascii')
    return '<img src="data:image/png;base64,{}">'.format(data)


def write_html(path, jobs, failures, run_start, skipped, outdir):
    """Self-contained HTML version of the summary, including the plots and
    the runtime of each test in each job"""
    e = html.escape
    out = ['<!DOCTYPE html><html><head><meta charset="utf-8">',
           '<title>CI summary</title><style>{}</style></head><body>'.format(HTML_CSS)]
    run_url = '{}/{}/actions/runs/{}'.format(
        os.environ.get('GITHUB_SERVER_URL', 'https://github.com'),
        os.environ.get('GITHUB_REPOSITORY', ''), os.environ.get('GITHUB_RUN_ID', ''))
    out.append('<h2>CI summary of <a href="{}">run {}</a></h2>'.format(
        e(run_url), e(os.environ.get('GITHUB_RUN_ID', ''))))
    # links to the sections, filled in once it's known which exist
    nav_pos = len(out)
    nav = [('jobs', 'Jobs')]
    out.append('')

    for i, (when, job, what) in enumerate(failures):
        out.append('<p>{} <a href="{}">{}</a>: {}, {} after the start of the run</p>'.format(
            '<b>First failure:</b>' if i == 0 else 'Then',
            e(job['html_url']), e(job['name']), e(what), fmt_dur(when - run_start)))

    out.append('<table class="sortable" id="jobs"><thead><tr>')
    for i, col in enumerate(JOB_COLUMNS):
        out.append('<th data-type="{}">{}</th>'.format(
            'num' if i >= NUMERIC_JOB_COLUMNS_START else 'str', e(col)))
    out.append('</tr></thead><tbody>')
    for job in jobs:
        out.append('<tr>')
        for i, (text, value) in enumerate(job_cells(job)):
            if i == 0:
                text = '<a href="{}">{}</a>'.format(e(job['html_url']), e(text))
            else:
                text = e(text)
            if i >= NUMERIC_JOB_COLUMNS_START:
                out.append('<td class="num" data-v="{}">{}</td>'.format(
                    '' if value is None else value, text))
            else:
                out.append('<td>{}</td>'.format(text))
        out.append('</tr>')
    out.append('</tbody></table>')
    if skipped:
        out.append('<p>Skipped: {}</p>'.format(e(', '.join(sorted(skipped)))))

    timeline = os.path.join(outdir, 'timeline')
    if os.path.exists(timeline + '.png'):
        nav.append(('timeline', 'Timeline'))
        out.append('<h3 id="timeline">Resource usage of all jobs</h3>')
        out.append(embed_plot(timeline))

    # The trace for Perfetto is embedded gzip compressed, and sent to it by
    # the page's JavaScript
    nav.append(('perfetto', 'Perfetto'))
    trace = base64.b64encode(gzip.compress(
        trace_json(jobs, run_start).encode('utf-8'))).decode('ascii')
    out.append('<h3 id="perfetto">Zoomable timeline</h3>')
    out.append('<p><button id="open-perfetto" data-title="CI run {}">Open in '
               'Perfetto</button> shows the phases, steps, tests and resource '
               'usage of all jobs on a common time axis in '
               '<a href="https://ui.perfetto.dev">ui.perfetto.dev</a>, which '
               'processes them in the browser.  That doesn\'t work for a copy of '
               'this page opened from disk; <a id="save-trace" href="#">save the '
               'trace</a> and open it there instead.</p>'.format(
                   e(os.environ.get('GITHUB_RUN_ID', ''))))
    out.append('<script type="text/plain" id="trace">{}</script>'.format(trace))

    # What Windows Update and Defender did in the Windows jobs
    reports = [(job, update_report(job)) for job in jobs]
    reports = [(job, r) for job, r in reports if r]
    if reports:
        nav.append(('updates', 'Windows Update and Defender'))
        out.append('<h3 id="updates">Windows Update and Defender</h3>')
        for job, r in reports:
            out.append('<h4>{}</h4><pre>{}</pre>'.format(e(job['name']), e('\n'.join(r))))

    # Runtime of each test in each job, longest first
    with_tests = [j for j in jobs if j['artifact'] and j['artifact']['tests']]
    if with_tests:
        nav.append(('tests', 'Test runtimes'))
        out.append('<h3 id="tests">Test runtimes in seconds</h3>')
        out.append('<p>Click a column header to sort.  Failed tests are '
                   'highlighted, hover over a time for details.  The rank '
                   'is that of the test\'s runtime within the job.</p>')
        per_test = {}
        ranks = []
        for col, job in enumerate(with_tests):
            # 1 for the longest test, tests with the same runtime share a rank
            first = {}
            durations = sorted((t['duration'] or 0 for t in job['artifact']['tests']),
                               reverse=True)
            for i, d in enumerate(durations, 1):
                first.setdefault(d, i)
            ranks.append(first)
            for t in job['artifact']['tests']:
                per_test.setdefault(t['test'], {})[col] = t
        out.append('<table class="sortable" data-default-sort="1"><thead>'
                   '<tr class="grp"><th colspan="2"></th>')
        for job in with_tests:
            out.append('<th colspan="2" class="grp">{}</th>'.format(e(job['name'])))
        out.append('</tr><tr><th data-type="str">Test</th><th data-type="num">Longest</th>')
        for job in with_tests:
            out.append('<th data-type="num" class="grp">s</th><th data-type="rank">rank</th>')
        out.append('</tr></thead><tbody>')
        for name, cols in per_test.items():
            longest = max(t['duration'] or 0 for t in cols.values())
            out.append('<tr><td class="test">{}</td><td class="num" data-v="{:.2f}">{:.1f}</td>'.format(
                e(name), longest, longest))
            for col in range(len(with_tests)):
                t = cols.get(col)
                if t is None:
                    out.append('<td class="grp"></td><td></td>')
                    continue
                tip = t['result']
                if 'usage' in t:
                    tip += ', CPU {:.1f}s'.format(t['usage']['user_s'] + t['usage']['system_s'])
                out.append('<td class="num grp{}" data-v="{:.2f}" title="{}">{:.1f}</td>'.format(
                    ' fail' if t['result'] in FAILED_RESULTS else '',
                    t['duration'] or 0, e(tip), t['duration'] or 0))
                r = ranks[col][t['duration'] or 0]
                out.append('<td class="num" data-v="{}">{}</td>'.format(r, r))
            out.append('</tr>')
        out.append('</tbody></table>')

    for job in jobs:
        plot = os.path.join(outdir, 'resources-{}'.format(plot_name(job)))
        if os.path.exists(plot + '.png'):
            nav.append(('plot-' + plot_name(job), job['name']))
            out.append('<h3 id="plot-{}">Resource usage of <a href="{}">{}</a></h3>'.format(
                plot_name(job), e(job['html_url']), e(job['name'])))
            out.append(embed_plot(plot))

    sections = [(id, label) for id, label in nav if not id.startswith('plot-')]
    plots = [(id, label) for id, label in nav if id.startswith('plot-')]
    links = ' | '.join('<a href="#{}">{}</a>'.format(id, e(label)) for id, label in sections)
    if plots:
        links += ' | Resource usage of: ' + ', '.join(
            '<a href="#{}">{}</a>'.format(id, e(label)) for id, label in plots)
    out[nav_pos] = '<p>{}</p>'.format(links)

    out.append('<script>{}</script></body></html>'.format(HTML_JS))
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(out))


def core_files(job):
    """The core files written during a job, from the cores.txt the macOS job
    creates, as dicts with the file, its size, the program it is from, and
    the start and end of writing it"""
    path = os.path.join(job['artifact']['dir'], 'cores.txt')
    if not os.path.exists(path):
        return []
    # cores.txt only has the time of day
    start = parse_time(job['started_at'])
    day = datetime.fromtimestamp(start, timezone.utc).strftime('%Y-%m-%d ')
    cores = []
    with open(path) as f:
        for line in f:
            m = re.match(r'(\S+): (\d+) bytes, written (\S+) - (\S+) UTC', line)
            if m:
                times = []
                for hms in (m.group(3), m.group(4)):
                    t = datetime.strptime(day + hms, '%Y-%m-%d %H:%M:%S').replace(
                        tzinfo=timezone.utc).timestamp()
                    if t < start:
                        t += 24 * 3600
                    times.append(t)
                cores.append({'file': m.group(1), 'bytes': int(m.group(2)),
                              'start': times[0], 'end': times[1],
                              'program': None})
                continue
            m = re.search(r'target #0: (\S+)', line)
            if m and cores:
                cores[-1]['program'] = m.group(1)
    return cores


def trace_json(jobs, run_start):
    """The run in the Chrome JSON trace event format, as e.g. Perfetto can
    show it: each job's phases, steps, tests and core files, and its resource
    usage as counters"""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import resmon

    def us(t):
        return round((t - run_start) * 1e6)

    events = []
    for pid, job in enumerate(jobs, 1):
        machine = ', '.join(x for x in (job.get('host'), cpus_desc(job['artifact'])) if x)
        events.append({'ph': 'M', 'pid': pid, 'name': 'process_name',
                       'args': {'name': job['name'] + (' - ' + machine if machine else '')}})
        events.append({'ph': 'M', 'pid': pid, 'name': 'process_sort_index',
                       'args': {'sort_index': pid}})

        def span(tid, name, s0, s1, args=None):
            e = {'ph': 'X', 'pid': pid, 'tid': tid, 'name': name, 'ts': us(s0),
                 'dur': max(us(s1) - us(s0), 0)}
            if args:
                e['args'] = args
            events.append(e)

        threads = {1: 'phases', 2: 'steps'}
        for kind, s0, s1 in job['times']['phases']:
            span(1, kind, s0, s1)
        for s in job.get('steps', []):
            if s.get('started_at') and s.get('completed_at') and \
                    s.get('conclusion') != 'skipped':
                span(2, s['name'], parse_time(s['started_at']),
                     parse_time(s['completed_at']), {'conclusion': s.get('conclusion')})

        a = job['artifact']
        if a:
            cores = core_files(job)
            if cores:
                threads[3] = 'core files'
            for c in cores:
                span(3, os.path.basename(c['program'] or c['file']),
                     c['start'], c['end'],
                     {'file': c['file'], 'MB': round(c['bytes'] / 1e6),
                      'program': c['program']})

            lanes, nlanes = resmon.test_lanes(
                [t for t in a['tests'] if t['start'] is not None])
            for lane in range(nlanes):
                threads[10 + lane] = 'tests {}'.format(lane + 1)
            # test_lanes() allows tests in a lane to overlap a little, which
            # would make slices in a track overlap without being nested
            ends = []
            next_start = {}
            for lane, t in reversed(lanes):
                end = t['start'] + (t['duration'] or 0)
                ends.append(min(end, next_start.get(lane, end)))
                next_start[lane] = t['start']
            for (lane, t), end in zip(lanes, reversed(ends)):
                args = {'result': t['result']}
                u = t.get('usage')
                if u:
                    args['CPU s'] = round(u['user_s'] + u['system_s'], 2)
                    args['system CPU s'] = round(u['system_s'], 2)
                    if 'processes' in u:
                        args['processes'] = u['processes']
                    if 'write_bytes' in u:
                        args['MB written'] = round(u['write_bytes'] / 1e6, 1)
                span(10 + lane, t['test'], t['start'], end, args)

            rows = a['resmon']
            if rows:
                fields = [k for k in rows[0] if k.startswith('cpu_') and
                          not k.startswith('cpu_guest')]
                user = [k for k in ('cpu_user', 'cpu_nice') if k in rows[0]]
                idle = [k for k in ('cpu_idle', 'cpu_iowait') if k in rows[0]]
                system = [k for k in fields if k not in user + idle]
                # the series of each counter, to end them below
                series = {}

                def counter(name, ts, args):
                    events.append({'ph': 'C', 'pid': pid, 'name': name,
                                   'ts': ts, 'args': args})
                    series[name] = list(args)

                for prev, cur in zip(rows, rows[1:]):
                    dt = cur['time'] - prev['time']
                    total = sum(cur[k] - prev[k] for k in fields)
                    if dt <= 0 or total <= 0:
                        continue

                    def pct(keys):
                        return round(100 * sum(cur[k] - prev[k] for k in keys) / total, 1)

                    # a counter's value holds from its timestamp on, and
                    # these are averages since the previous sample
                    ts = us(prev['time'])
                    cpu = {'user': pct(user), 'system': pct(system),
                           'idle': pct(['cpu_idle'])}
                    if 'cpu_iowait' in cur:
                        cpu['iowait'] = pct(['cpu_iowait'])
                    counter('CPU %', ts, cpu)
                    if 'disk_read_bytes' in cur:
                        counter('disk MB/s', ts, {
                            k: round((cur['disk_{}_bytes'.format(k)] -
                                      prev['disk_{}_bytes'.format(k)]) / dt / 1e6, 1)
                            for k in ('read', 'write')})
                    counter('memory GB', ts, {
                        'used': round(cur['mem_used'] / 1e9, 2),
                        'available': round(cur['mem_available'] / 1e9, 2)})
                    counter('processes', ts, {'processes': cur['processes']})

                # Perfetto shows the last value of a counter until the end of
                # the trace, so end each counter at the job's last sample
                for name, keys in list(series.items()):
                    counter(name, us(rows[-1]['time']), {k: 0 for k in keys})

        for tid, name in threads.items():
            events.append({'ph': 'M', 'pid': pid, 'tid': tid, 'name': 'thread_name',
                           'args': {'name': name}})
            events.append({'ph': 'M', 'pid': pid, 'tid': tid,
                           'name': 'thread_sort_index', 'args': {'sort_index': tid}})
    return json.dumps({'traceEvents': events}, separators=(',', ':'))


# The processes of Windows Update and Defender: by executable, and svchost
# by the service it hosts
UPDATE_CATEGORIES = (
    ('Windows Update',
     re.compile(r'(TiWorker|TrustedInstaller|MoUsoCoreWorker|usoclient|WaaSMedicAgent|'
                r'wuauclt|SIHClient)\.exe$', re.I),
     re.compile(r'svchost\.exe.* -s (wuauserv|UsoSvc|WaaSMedicSvc|BITS|DoSvc)\b', re.I)),
    ('Defender',
     re.compile(r'(MsMpEng|MpDefenderCoreService|NisSrv|MpCmdRun|MpSigStub|'
                r'UpdatePlatform\S*|SecurityHealthService|SecurityHealthHost)\.exe$', re.I),
     re.compile(r'svchost\.exe.* -s (WinDefend|WdNisSvc)\b', re.I)),
)

# The events shown in the report: all of the Windows Update client, the
# service control manager's for the services above, and Defender's about
# starting and updating
DEFENDER_EVENTS = (1152, 2000, 2001, 2002, 2003, 2004, 2010, 2014)


# The Defender settings shown in the report, from Get-MpComputerStatus and
# Get-MpPreference
DEFENDER_STATUS = ('AMRunningMode', 'RealTimeProtectionEnabled', 'IsTamperProtected',
                   'AntivirusSignatureAge', 'AntivirusSignatureLastUpdated')
DEFENDER_PREFERENCES = ('DisableRealtimeMonitoring', 'ExclusionPath', 'ScanScheduleDay',
                        'SignatureUpdateInterval', 'SignatureScheduleDay',
                        'SignatureScheduleTime', 'SignatureUpdateCatchupInterval',
                        'SignatureFallbackOrder', 'SignatureDisableUpdateOnStartupWithoutEngine',
                        'EngineUpdatesChannel', 'PlatformUpdatesChannel',
                        'DefinitionUpdatesChannel')


def defender_setting_text(v):
    if isinstance(v, list):
        return ' '.join(map(str, v))
    # ConvertTo-Json writes a TimeSpan as an object with its components
    if isinstance(v, dict) and 'Ticks' in v:
        return '{}{:02}:{:02}'.format('{} days '.format(v['Days']) if v['Days'] else '',
                                      v['Hours'], v['Minutes'])
    return str(v)


def defender_settings(state):
    """The settings above, as (name, value as text) pairs"""
    out = []
    for key, names in (('defender', DEFENDER_STATUS),
                       ('defender_preferences', DEFENDER_PREFERENCES)):
        d = state.get(key) or {}
        for n in names:
            if n in d:
                out.append((n, defender_setting_text(d[n])))
    return out


def update_category(proc):
    for name, names, svchost in UPDATE_CATEGORIES:
        if names.match(proc['name']) or svchost.search(proc['cmdline']):
            return name
    return None


def parse_iso(s):
    # PowerShell writes 7 fractional digits, Python accepts at most 6
    return parse_time(re.sub(r'(\.\d{6})\d+', r'\1', s))


def event_text(e):
    """The first line of an event's message, with the versions for Defender
    updates"""
    lines = [l.strip() for l in e['message'].splitlines() if l.strip()]
    text = lines[0] if lines else ''
    # e.g. "Current security intelligence Version: 1.467.11.0", the
    # messages about signature updates also contain the engine versions
    kind = {2000: 'security intelligence', 2001: 'security intelligence',
            2002: 'Engine', 2003: 'Engine'}.get(e['id'])
    versions = {when: v for when, what, v in re.findall(
        r'^\s*(Current|Previous) (.*?) Version: (\S+)', e['message'], re.M)
        if kind and what == kind}
    if 'Current' in versions:
        text += ' {} (was {})'.format(versions['Current'], versions.get('Previous', '?'))
    m = re.search(r'^\s*Platform Version: (\S+)', e['message'], re.M)
    if m:
        text += ' platform ' + m.group(1)
    return text


def update_report(job):
    """Text lines describing what Windows Update and Defender did during a
    job: their CPU time and I/O, the related events, and the disk reads of
    the whole machine after Defender updated itself.  None for jobs without
    the needed data."""
    a = job['artifact']
    if not a or not a.get('process_totals'):
        return None
    rows = a['resmon']
    ev = a.get('update_events') or {}
    boot = parse_iso(ev['boot']) if ev.get('boot') else None
    utc = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime('%H:%M:%S')

    def when(t):
        return utc(t) + (' (boot+{})'.format(fmt_dur(t - boot)) if boot else '')

    lines = ['{}: {}'.format(job['name'], ', '.join(
        x for x in (job.get('image'), job.get('host'), cpus_desc(a)) if x))]
    if boot:
        lines.append('booted at {} UTC'.format(utc(boot)))
    if rows:
        lines.append('resource monitor ran {} to {} UTC'.format(
            utc(rows[0]['time']), utc(rows[-1]['time'])))
    start = a.get('update_start') or {}
    for label, state in (('at the start of the job', start), ('at the end of the job', ev)):
        d = state.get('defender') or {}
        services = ', '.join('{} {}/{}'.format(x['name'], x['status'], x['start_type'])
                             for x in state.get('services') or [])
        if d or services:
            lines.append('{}: Defender platform {}, engine {}, signatures {}; {}'.format(
                label, d.get('AMProductVersion'), d.get('AMEngineVersion'),
                d.get('AntivirusSignatureVersion'), services))

    settings = defender_settings(start)
    if settings:
        lines.append('Defender settings at the start of the job: ' +
                     ', '.join('{} {}'.format(n, v) for n, v in settings))
        end = dict(defender_settings(ev))
        changed = [(n, v, end[n]) for n, v in settings if n in end and end[n] != v]
        if changed:
            lines.append('changed by the end of the job: ' +
                         ', '.join('{} {} -> {}'.format(n, v, w) for n, v, w in changed))

    groups = collections.defaultdict(list)
    for t in a['process_totals']:
        c = update_category(t)
        if c:
            groups[c].append(t)
    intervals = collections.defaultdict(list)
    for r in a.get('process_io') or []:
        c = update_category(r)
        if c:
            intervals[c].append(float(r['time']))
    f = lambda t, k: float(t[k])
    lines.append('')
    lines.append('CPU time and I/O while the resource monitor ran (I/O includes reads served from')
    lines.append('the cache, but not paging I/O, e.g. of memory mapped files):')
    lines.append('  {:<15} {:>8} {:>9} {:>9} {:>11}  {}'.format(
        '', 'CPU s', 'system s', 'read MB', 'written MB', 'active (UTC)'))
    for c, _, _ in UPDATE_CATEGORIES:
        ps = groups.get(c, [])
        lines.append('  {:<15} {:>8.1f} {:>9.1f} {:>9.0f} {:>11.0f}  {}'.format(
            c, sum(f(t, 'cpu_user') + f(t, 'cpu_system') for t in ps),
            sum(f(t, 'cpu_system') for t in ps),
            sum(f(t, 'read_bytes') for t in ps) / 1e6,
            sum(f(t, 'write_bytes') for t in ps) / 1e6,
            '{} to {}'.format(utc(min(intervals[c])), utc(max(intervals[c])))
            if intervals[c] else ''))
    if rows:
        fields = [k for k in rows[0] if k.startswith('cpu_') and not k.startswith('cpu_guest')]
        busy = sum(rows[-1][k] - rows[0][k] for k in fields
                   if k not in ('cpu_idle', 'cpu_iowait'))
        lines.append('  {:<15} {:>8.1f}  (busy CPU time of the whole machine)'.format('all', busy))
    for c, _, _ in UPDATE_CATEGORIES:
        for t in sorted(groups.get(c, []), key=lambda t: -(f(t, 'cpu_user') + f(t, 'cpu_system'))):
            lines.append('  {}: CPU {:.1f}s (system {:.1f}s), read {:.0f} MB, written {:.0f} MB, '
                         'pid {} seen {} to {}: {}'.format(
                             c, f(t, 'cpu_user') + f(t, 'cpu_system'), f(t, 'cpu_system'),
                             f(t, 'read_bytes') / 1e6, f(t, 'write_bytes') / 1e6, t['pid'],
                             utc(f(t, 'first_seen')), utc(f(t, 'last_seen')), t['cmdline'][:150]))

    events = [e for e in ev.get('events') or []
              if 'WindowsUpdateClient' in e['log'] or e['log'] == 'System' or
              ('Defender' in e['log'] and e['id'] in DEFENDER_EVENTS)]
    timeline = [(parse_iso(e['time']), '{:<13} {:>5} {}'.format(
                     'WindowsUpdate' if 'WindowsUpdateClient' in e['log'] else
                     'Defender' if 'Defender' in e['log'] else e['log'],
                     e['id'], event_text(e)))
                for e in events]
    timeline += [(parse_iso(t['last_run']), 'scheduled task {} ran, result {}'.format(
                      t['task'], t['result']))
                 for t in ev.get('tasks') or []]
    if timeline and job.get('started_at'):
        timeline.append((parse_time(job['started_at']), '-- job started'))
    if timeline:
        lines.append('')
        lines.append('events and scheduled tasks since boot (UTC):')
        for t, text in sorted(timeline, key=lambda x: x[0]):
            lines.append('  {:<21} {}'.format(when(t), text))

    if rows and 'disk_read_bytes' in rows[0]:
        def reads(t0, t1):
            sel = [r for r in rows if t0 <= r['time'] <= t1]
            return (sel[-1]['disk_read_bytes'] - sel[0]['disk_read_bytes']) / 1e9 if len(sel) > 1 else 0
        lines.append('')
        # the counters count from boot
        lines.append('disk reads of the whole machine: {:.2f} GB before the resource monitor started '
                     'at {}, {:.2f} GB while it ran'.format(
                         rows[0]['disk_read_bytes'] / 1e9, when(rows[0]['time']),
                         reads(rows[0]['time'], rows[-1]['time'])))
        peak = max(((reads(r['time'], r['time'] + 30), r['time']) for r in rows), default=None)
        if peak:
            lines.append('  most in 30 s: {:.2f} GB from {}'.format(peak[0], when(peak[1])))
        # The reads of a platform update start before its event, which is
        # logged once it has succeeded.
        for e in events:
            if e['id'] == 2014:
                t = parse_iso(e['time'])
                if not rows[0]['time'] <= t <= rows[-1]['time']:
                    continue
                t0 = max(t - 120, rows[0]['time'])
                t1 = min(t + 120, rows[-1]['time'])
                lines.append('  around the Defender platform update at {}, from {} to {}: {:.2f} GB'.format(
                    utc(t), utc(t0), utc(t1), reads(t0, t1)))
    return lines


def plot_name(job):
    return re.sub(r'[^A-Za-z0-9]+', '-', job['name']).strip('-')


def plot_jobs(jobs, outdir):
    """Detailed resource usage plot of each job"""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import resmon

    for job in jobs:
        a = job['artifact']
        if not a or not a['resmon']:
            continue
        resmon.plot(argparse.Namespace(
            csv=os.path.join(a['dir'], 'resource-usage.csv'),
            png=os.path.join(outdir, 'resources-{}.png'.format(plot_name(job))),
            svg=os.path.join(outdir, 'resources-{}.svg'.format(plot_name(job))),
            phases=job['times']['phases'], phase_colors=PHASE_COLORS,
            tests=[dict(t, failed=t['result'] in FAILED_RESULTS)
                   for t in a['tests']]))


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
