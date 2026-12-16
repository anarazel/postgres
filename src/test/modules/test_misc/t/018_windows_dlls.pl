
# Copyright (c) 2026, PostgreSQL Global Development Group

# TESTING: Show the PATH tests run with, and which DLLs postgres.exe,
# psql.exe and perl.exe load at startup, who imports them, and where the
# loader finds them, to see how much DLL loading costs at process start.

use strict;
use warnings FATAL => 'all';

use File::Basename;
use PostgreSQL::Test::Utils;
use Test::More;

plan skip_all => 'Windows only' unless $windows_os;

my $sysroot = $ENV{SystemRoot};
my @path = grep { $_ ne '' } split /;/, $ENV{PATH};

note 'PATH has ' . scalar(@path) . ' entries:';
for my $i (0 .. $#path)
{
	note sprintf('  PATH[%d] %s%s',
		$i, $path[$i], -d $path[$i] ? '' : ' (missing)');
}

# KnownDLLs are mapped from System32, without searching for them.
my %known;
my ($reg) = run_command(
	[
		'reg', 'query',
		'HKLM\SYSTEM\CurrentControlSet\Control\Session Manager\KnownDLLs'
	]);
for (split /\r?\n/, $reg)
{
	$known{ lc $1 } = 1 if /REG_SZ\s+(\S+\.dll)\s*$/i;
}
note 'KnownDLLs: ' . join(' ', sort keys %known);

# Use dumpbin if Visual Studio is installed, objdump otherwise.  The tests
# don't run with Visual Studio's environment, so find it with vswhere.
my $dumpbin;
my $vswhere =
  "$ENV{'ProgramFiles(x86)'}\\Microsoft Visual Studio\\Installer\\vswhere.exe";
if (-e $vswhere)
{
	my ($out) = run_command(
		[
			$vswhere, '-latest', '-products', '*',
			'-find', 'VC\\Tools\\MSVC\\**\\dumpbin.exe'
		]);
	($dumpbin) = grep { -e $_ } split /\r?\n/, $out;
}
note 'using ' . ($dumpbin // 'objdump');

# The DLLs a binary imports, and the ones it delay-loads
sub dependencies
{
	my ($file) = @_;
	my (@static, @delay);

	if ($dumpbin)
	{
		my ($out) =
		  run_command([ $dumpbin, '/nologo', '/dependents', $file ]);
		my $list;
		for (split /\r?\n/, $out)
		{
			if (/has the following dependencies/) { $list = \@static; next; }
			if (/has the following delay load dependencies/)
			{
				$list = \@delay;
				next;
			}
			if (/^\s*Summary/) { $list = undef; next; }
			push @$list, lc $1 if $list && /^\s+(\S+\.dll)\s*$/i;
		}
	}
	else
	{
		my ($out) = run_command([ 'objdump', '-p', $file ]);
		my $list = \@static;
		for (split /\r?\n/, $out)
		{
			# not the data directory's "Delay Import Directory" entry
			$list = \@static if /^The Import Tables/;
			$list = \@delay if /^The Delay Import Tables/;
			push @$list, lc $1 if /DLL Name:\s*(\S+)/;
		}
	}
	return (\@static, \@delay);
}

# Where the loader finds a DLL imported by a process of the given program:
# the program's directory, System32, System, the Windows directory, the
# current directory, then PATH.  Returns a description of the location, the
# directory, and the number of directories probed in vain before it.
sub locate
{
	my ($dll, $appdir) = @_;

	return ('KnownDLL', "$sysroot\\System32", 0) if $known{$dll};

	my @dirs = (
		[ 'program directory', $appdir ],
		[ 'System32', "$sysroot\\System32" ],
		[ 'System', "$sysroot\\System" ],
		[ 'Windows', $sysroot ],
		[ 'current directory', '.' ],
		map { [ "PATH[$_]", $path[$_] ] } 0 .. $#path);
	for my $i (0 .. $#dirs)
	{
		my ($what, $dir) = @{ $dirs[$i] };
		return ("$what $dir", $dir, $i) if -e "$dir/$dll";
	}
	return ('not found', undef, scalar(@dirs));
}

sub find_in_path
{
	my ($exe) = @_;
	for my $dir (@path)
	{
		return "$dir\\$exe" if -e "$dir/$exe";
	}
	return undef;
}

my $postgres = find_in_path('postgres.exe');
my $psql = find_in_path('psql.exe');
ok(defined $postgres, 'found postgres.exe in PATH');
ok(defined $psql, 'found psql.exe in PATH');

for my $exe ($postgres, $psql, $^X)
{
	next unless defined $exe;

	my $appdir = dirname($exe);
	my %importers;
	my %location;
	my %probes;
	my %delay;
	my @todo = ($exe);
	my %done = (lc basename($exe) => 1);

	# Follow the static imports, like the loader does at startup
	while (my $file = shift @todo)
	{
		my $from = basename($file);
		my ($static, $delay) = dependencies($file);

		$delay{$_} .= " $from" for grep { !/^(api|ext)-ms-/ } @$delay;
		for my $dll (@$static)
		{
			next if $dll =~ /^(api|ext)-ms-/;
			push @{ $importers{$dll} }, $from;
			next if $done{$dll}++;

			my ($where, $dir, $probes) = locate($dll, $appdir);
			$location{$dll} = $where;
			$probes{$dll} = $probes;
			push @todo, "$dir\\$dll" if defined $dir;
		}
	}

	my $total = 0;
	$total += $_ for values %probes;
	note '';
	note
	  sprintf(
		'%s loads %d DLLs at startup, probing %d directories without them:',
		$exe, scalar(keys %location), $total);
	for my $dll (
		sort { $probes{$b} <=> $probes{$a} || $a cmp $b }
		keys %location)
	{
		note sprintf('  %-32s %3d probes, %s, imported by %s',
			$dll, $probes{$dll}, $location{$dll},
			join(' ', @{ $importers{$dll} }));
	}
	for my $dll (sort keys %delay)
	{
		note sprintf('  %-32s delay-loaded by%s', $dll, $delay{$dll});
	}
}

done_testing();
