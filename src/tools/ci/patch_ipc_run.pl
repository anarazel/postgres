#!/usr/bin/perl
#
# TESTING: Make the temporary files the installed IPC::Run uses on Windows to
# capture a child's output regular files, rather than files opened with
# FILE_FLAG_WRITE_THROUGH, which makes each write of the child synchronous.
#
# src/tools/ci/patch_ipc_run.pl

use strict;
use warnings FATAL => 'all';
use File::Basename;

require IPC::Run;

my $path = dirname($INC{'IPC/Run.pm'}) . '/Run/Win32IO.pm';

open my $fh, '<', $path or die "could not open \"$path\": $!";
my $src = do { local $/; <$fh> };
close $fh;

$src =~ s/(use constant temp_file_flags\b[^;]*?) \| FILE_FLAG_WRITE_THROUGH\(\)/$1/
  or die "FILE_FLAG_WRITE_THROUGH not found in temp_file_flags in \"$path\"\n";

# installed modules are read-only
chmod(0644, $path) or die "could not make \"$path\" writable: $!";
open $fh, '>', $path or die "could not open \"$path\": $!";
print $fh $src;
close $fh or die "could not write \"$path\": $!";

print "removed FILE_FLAG_WRITE_THROUGH from temp_file_flags in $path\n";
