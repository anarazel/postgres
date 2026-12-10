"""
XXX experiment: measure how stderr writes of Windows programs behave,
depending on the stdio buffering mode, the write pattern and where stderr
goes.  Runs stderr_probe.c builds:

- with stderr redirected into a message-mode named pipe, where each
  WriteFile() arrives as a separate message, to see the exact write calls
  per record
- directly, with stderr going to a plain file and to a write-through temp
  file like IPC::Run's (FILE_FLAG_WRITE_THROUGH etc), on C: and D:
- via IPC::Run::run(), capturing into a scalar (which IPC::Run implements
  with a write-through temp file in TMPDIR) and into a file
- with several write-through writers at once, to see contention

usage: python stderr_probe.py <label> <probe.exe> [<probe.exe> ...]
"""

import _winapi
import json
import msvcrt
import os
import subprocess
import sys
import threading

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
CREATE_ALWAYS = 2
OPEN_EXISTING = 3
FILE_ATTRIBUTE_TEMPORARY = 0x100
FILE_FLAG_DELETE_ON_CLOSE = 0x04000000
FILE_FLAG_WRITE_THROUGH = 0x80000000
PIPE_ACCESS_INBOUND = 0x1
PIPE_TYPE_MESSAGE = 0x4
PIPE_READMODE_MESSAGE = 0x2
ERROR_MORE_DATA = 234
ERROR_PIPE_CONNECTED = 535

MODES = ["default", "nbf", "fbf"]
PATTERNS = {"dots": 2000, "lines": 500, "crtline": 500}
MAX_SECONDS = 3

DISKS = {
    "C": os.path.join(os.environ["LOCALAPPDATA"], "Temp", "stderr-probe"),
    "D": os.path.join(os.environ["RUNNER_TEMP"], "stderr-probe"),
}

PERL_SCRIPT = r'''
use strict;
use warnings;
use IPC::Run;
use Time::HiRes qw(time);

my ($dest, @cmd) = @ARGV;
my ($out, $err);
my $t0 = time;
my $ok = $dest eq 'scalar'
  ? IPC::Run::run(\@cmd, '>', \$out, '2>', \$err)
  : IPC::Run::run(\@cmd, '>', \$out, '2>', $dest);
die "probe failed: $?" unless $ok;
$out =~ s/\s+\z//;
printf "%s perl_ms=%.1f\n", $out, (time() - $t0) * 1000;
'''

results = []


def parse(out):
    return dict(kv.split("=", 1) for kv in out.split() if "=" in kv)


def record(label, exe, target, res):
    res = dict(res, probe=os.path.basename(exe), target=target, label=label)
    results.append(res)
    print(f"  {os.path.basename(exe):26} {target:28} {res.get('mode', ''):8} "
          f"{res.get('pattern', ''):8} records={res.get('records', ''):>5} "
          f"per_record_ms={res.get('per_record_ms', ''):>9} "
          f"filetype={res.get('stderr_filetype', '')} {('perl_ms=' + res['perl_ms']) if 'perl_ms' in res else ''}",
          flush=True)


def probe_args(exe, mode, pattern, count=None):
    return [exe, mode, pattern, str(count or PATTERNS[pattern]), str(MAX_SECONDS)]


def run_with_stderr_fd(args, fd):
    p = subprocess.run(args, stderr=fd, stdout=subprocess.PIPE, check=True)
    return parse(p.stdout.decode())


def writethrough_fd(path):
    h = _winapi.CreateFile(path, GENERIC_READ | GENERIC_WRITE,
                           FILE_SHARE_READ | FILE_SHARE_WRITE, 0, CREATE_ALWAYS,
                           FILE_ATTRIBUTE_TEMPORARY | FILE_FLAG_DELETE_ON_CLOSE |
                           FILE_FLAG_WRITE_THROUGH, 0)
    return msvcrt.open_osfhandle(h, 0)


def count_writes(exe, mode, pattern, records=4):
    """Return the sizes of the WriteFile() calls the probe makes."""
    name = r"\\.\pipe\stderr-probe-%d-%s-%s" % (os.getpid(), mode, pattern)
    server = _winapi.CreateNamedPipe(name, PIPE_ACCESS_INBOUND,
                                     PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE,
                                     1, 65536, 65536, 0, 0)
    client = _winapi.CreateFile(name, GENERIC_WRITE, 0, 0, OPEN_EXISTING, 0, 0)
    try:
        _winapi.ConnectNamedPipe(server, False)
    except OSError as e:
        if e.winerror != ERROR_PIPE_CONNECTED:
            raise
    fd = msvcrt.open_osfhandle(client, 0)
    sizes = []

    def reader():
        cur = 0
        while True:
            try:
                data, err = _winapi.ReadFile(server, 65536)
            except BrokenPipeError:
                break
            cur += len(data)
            if err == ERROR_MORE_DATA:
                continue
            sizes.append(cur)
            cur = 0

    t = threading.Thread(target=reader)
    t.start()
    p = subprocess.Popen(probe_args(exe, mode, pattern, records), stderr=fd,
                         stdout=subprocess.PIPE)
    os.close(fd)
    out = p.communicate()[0].decode()
    t.join()
    _winapi.CloseHandle(server)
    return parse(out), sizes


def main():
    label = sys.argv[1]
    exes = [os.path.abspath(e) for e in sys.argv[2:]]
    for d in DISKS.values():
        os.makedirs(d, exist_ok=True)
    perl_script = os.path.join(DISKS["D"], "ipcrun_probe.pl")
    with open(perl_script, "w") as f:
        f.write(PERL_SCRIPT)
    print("disks:", DISKS)
    print("inherited TMPDIR/TEMP/TMP:", {k: os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")})

    for exe in exes:
        print(f"\n== {os.path.basename(exe)}: WriteFile() calls for 4 records (message-mode pipe)")
        for mode in MODES:
            for pattern in PATTERNS:
                res, sizes = count_writes(exe, mode, pattern)
                res = dict(res, writes=len(sizes), write_sizes=sizes[:24])
                results.append(dict(res, probe=os.path.basename(exe), target="msgpipe", label=label))
                print(f"  {mode:8} {pattern:8} {len(sizes):4} writes, sizes {sizes[:24]}", flush=True)

        print(f"\n== {os.path.basename(exe)}: timing (max {MAX_SECONDS}s per run)")
        for mode in MODES:
            for pattern in PATTERNS:
                args = probe_args(exe, mode, pattern)
                for disk, d in DISKS.items():
                    path = os.path.join(d, "plain.txt")
                    with open(path, "wb") as f:
                        record(label, exe, f"file:{disk}", run_with_stderr_fd(args, f.fileno()))
                    fd = writethrough_fd(os.path.join(d, "writethrough.tmp"))
                    try:
                        record(label, exe, f"writethrough:{disk}", run_with_stderr_fd(args, fd))
                    finally:
                        os.close(fd)

                for tmpname, tmpdir in [("inherited", None), ("C", DISKS["C"]), ("D", DISKS["D"])]:
                    env = dict(os.environ)
                    if tmpdir:
                        env["TMPDIR"] = tmpdir
                    p = subprocess.run(["perl", perl_script, "scalar"] + args, env=env,
                                       stdout=subprocess.PIPE, check=True)
                    record(label, exe, f"ipcrun:scalar,TMPDIR={tmpname}", parse(p.stdout.decode()))
                p = subprocess.run(["perl", perl_script, os.path.join(DISKS["D"], "ipcrun.txt")] + args,
                                   stdout=subprocess.PIPE, check=True)
                record(label, exe, "ipcrun:file:D", parse(p.stdout.decode()))

        print(f"\n== {os.path.basename(exe)}: 4 concurrent write-through writers, lines")
        for mode in ("default", "nbf"):
            for disk, d in DISKS.items():
                fds = [writethrough_fd(os.path.join(d, f"concurrent{i}.tmp")) for i in range(4)]
                procs = [subprocess.Popen(probe_args(exe, mode, "lines"), stderr=fd,
                                          stdout=subprocess.PIPE) for fd in fds]
                for p, fd in zip(procs, fds):
                    record(label, exe, f"writethrough:{disk} x4", parse(p.communicate()[0].decode()))
                    os.close(fd)

    out = os.path.join(os.environ["RUNNER_TEMP"], f"stderr-probe-{label}.jsonl")
    with open(out, "w") as f:
        for r in results:
            f.write(json.dumps(r) + "\n")
    print("\nresults written to", out)


if __name__ == "__main__":
    main()
