# Copyright (c) 2021-2026, PostgreSQL Global Development Group

# Tests that standbys:
# - drop stats for objects when the those records are replayed
# - persist stats across graceful restarts
# - discard stats after immediate / crash restarts

use strict;
use warnings FATAL => 'all';
use PostgreSQL::Test::Cluster;
use PostgreSQL::Test::Utils;
use Test::More;

my $node_primary = PostgreSQL::Test::Cluster->new('primary');
$node_primary->init(allows_streaming => 1);
$node_primary->append_conf('postgresql.conf', "track_functions = 'all'");
$node_primary->start;

my $backup_name = 'my_backup';
$node_primary->backup($backup_name);

my $node_standby = PostgreSQL::Test::Cluster->new('standby');
$node_standby->init_from_backup($node_primary, $backup_name,
	has_streaming => 1);
$node_standby->start;

# Sessions on the standby, see standby_query(), and on the primary, which
# isn't restarted.
my %standby_psql;
my $use_standby_sessions = 1;
my $primary_psql = $node_primary->background_psql('postgres');


## Test that stats are cleaned up on standby after dropping table or function

my $sect = 'initial';

my ($dboid, $tableoid, $funcoid) =
  populate_standby_stats('postgres', 'public');
test_standby_func_tab_stats_status('postgres',
	$dboid, $tableoid, $funcoid, 't');

drop_table_by_oid('postgres', $tableoid);
drop_function_by_oid('postgres', $funcoid);

$sect = 'post drop';
wait_for_standby();
test_standby_func_tab_stats_status('postgres',
	$dboid, $tableoid, $funcoid, 'f');


## Test that stats are cleaned up on standby after dropping indirectly

$sect = "schema creation";

$primary_psql->query("CREATE SCHEMA drop_schema_test1");
wait_for_standby();

($dboid, $tableoid, $funcoid) =
  populate_standby_stats('postgres', 'drop_schema_test1');

test_standby_func_tab_stats_status('postgres',
	$dboid, $tableoid, $funcoid, 't');
$primary_psql->query("DROP SCHEMA drop_schema_test1 CASCADE");

$sect = "post schema drop";

wait_for_standby();

# verify table and function stats removed from standby
test_standby_func_tab_stats_status('postgres',
	$dboid, $tableoid, $funcoid, 'f');


## Test that stats are cleaned up on standby after dropping database

$sect = "createdb";

$primary_psql->query("CREATE DATABASE test");
wait_for_standby();

($dboid, $tableoid, $funcoid) = populate_standby_stats('test', 'public');

# verify stats are present
test_standby_func_tab_stats_status('test', $dboid, $tableoid, $funcoid, 't');
test_standby_db_stats_status('test', $dboid, 't');

close_standby_sessions();
$primary_psql->query("DROP DATABASE test");
$sect = "post dropdb";
wait_for_standby();

# Test that the stats were cleaned up on standby
# Note that this connects to 'postgres' but provides the dboid of dropped db
# 'test' which we acquired previously
test_standby_func_tab_stats_status('postgres',
	$dboid, $tableoid, $funcoid, 'f');

test_standby_db_stats_status('postgres', $dboid, 'f');


## verify that stats persist across graceful restarts on a replica

# NB: Can't test database stats, they're immediately repopulated when
# reconnecting...
$sect = "pre restart";
($dboid, $tableoid, $funcoid) = populate_standby_stats('postgres', 'public');
test_standby_func_tab_stats_status('postgres',
	$dboid, $tableoid, $funcoid, 't');

# Only a few queries remain, so stop using sessions.
close_standby_sessions();
$use_standby_sessions = 0;
$node_standby->restart();

$sect = "post non-immediate";

test_standby_func_tab_stats_status('postgres',
	$dboid, $tableoid, $funcoid, 't');

# but gone after an immediate restart
$node_standby->stop('immediate');
$node_standby->start();

$sect = "post immediate restart";

test_standby_func_tab_stats_status('postgres',
	$dboid, $tableoid, $funcoid, 'f');

$primary_psql->quit;

done_testing();


# Return the session on the standby in $connect_db, opening it if needed.
sub standby_psql
{
	my ($connect_db) = @_;

	$standby_psql{$connect_db} //=
	  $node_standby->background_psql($connect_db);
	return $standby_psql{$connect_db};
}

# Run $sql on the standby in $connect_db, in a session kept open until
# close_standby_sessions(), rather than connecting for each query, unless
# $use_standby_sessions is off.
sub standby_query
{
	my ($connect_db, $sql) = @_;

	return $node_standby->safe_psql($connect_db, $sql)
	  if !$use_standby_sessions;

	return standby_psql($connect_db)->query($sql);
}

# Wait for the standby to catch up, using sessions on both nodes.
sub wait_for_standby
{
	$node_primary->wait_for_replay_catchup(
		$node_standby, undef,
		session => $primary_psql,
		standby_session => standby_psql('postgres'));
}

# Close the sessions of standby_query(), before the standby is restarted or a
# database is dropped.
sub close_standby_sessions
{
	$_->quit foreach values %standby_psql;
	%standby_psql = ();
}

sub populate_standby_stats
{
	my ($connect_db, $schema) = @_;

	# create objects on primary
	$node_primary->safe_psql(
		$connect_db, qq[
		CREATE TABLE $schema.drop_tab_test1 AS SELECT generate_series(1,100) AS a;
		CREATE FUNCTION $schema.drop_func_test1() RETURNS VOID AS 'select 2;' LANGUAGE SQL IMMUTABLE;
	]);
	wait_for_standby();

	# collect object oids
	my $dboid = standby_query($connect_db,
		"SELECT oid FROM pg_database WHERE datname = '$connect_db'");
	my $tableoid = standby_query($connect_db,
		"SELECT '$schema.drop_tab_test1'::regclass::oid");
	my $funcoid = standby_query($connect_db,
		"SELECT '$schema.drop_func_test1()'::regprocedure::oid");

	# generate stats on standby, in a connection of their own
	$node_standby->safe_psql(
		$connect_db, qq[
		SELECT * FROM $schema.drop_tab_test1;
		SELECT $schema.drop_func_test1();
	]);

	return ($dboid, $tableoid, $funcoid);
}

sub drop_function_by_oid
{
	my ($connect_db, $funcoid) = @_;

	# Drop the function, getting its name from the oid
	$node_primary->safe_psql($connect_db,
		"SELECT 'DROP FUNCTION ' || '$funcoid'::regprocedure \\gexec");
}

sub drop_table_by_oid
{
	my ($connect_db, $tableoid) = @_;

	# Drop the table, getting its name from the oid
	$node_primary->safe_psql($connect_db,
		"SELECT 'DROP TABLE ' || '$tableoid'::regclass \\gexec");
}

sub test_standby_func_tab_stats_status
{
	local $Test::Builder::Level = $Test::Builder::Level + 1;
	my ($connect_db, $dboid, $tableoid, $funcoid, $present) = @_;

	my %expected = (rel => $present, func => $present);
	my %stats;

	$stats{rel} = standby_query($connect_db,
		"SELECT pg_stat_have_stats('relation', $dboid, $tableoid)");
	$stats{func} = standby_query($connect_db,
		"SELECT pg_stat_have_stats('function', $dboid, $funcoid)");

	is_deeply(\%stats, \%expected, "$sect: standby stats as expected");

	return;
}

sub test_standby_db_stats_status
{
	local $Test::Builder::Level = $Test::Builder::Level + 1;
	my ($connect_db, $dboid, $present) = @_;

	is( standby_query(
			$connect_db, "SELECT pg_stat_have_stats('database', $dboid, 0)"),
		$present,
		"$sect: standby db stats as expected");
}
