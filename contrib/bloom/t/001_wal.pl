
# Copyright (c) 2021-2026, PostgreSQL Global Development Group

# Test generic xlog record work for bloom index replication.
use strict;
use warnings FATAL => 'all';
use PostgreSQL::Test::Cluster;
use PostgreSQL::Test::Utils;
use Test::More;

my $node_primary;
my $node_standby;
my $psql_primary;
my $psql_standby;

# Run few queries on both primary and standby and check their results match.
sub test_index_replay
{
	my ($test_name) = @_;

	local $Test::Builder::Level = $Test::Builder::Level + 1;

	# Wait for standby to catch up
	$node_primary->wait_for_catchup(
		$node_standby, undef, undef,
		session => $psql_primary,
		standby_session => $psql_standby);

	my $queries = qq(SET enable_seqscan=off;
SET enable_bitmapscan=on;
SET enable_indexscan=on;
SELECT * FROM tst WHERE i = 0;
SELECT * FROM tst WHERE i = 3;
SELECT * FROM tst WHERE t = 'b';
SELECT * FROM tst WHERE t = 'f';
SELECT * FROM tst WHERE i = 3 AND t = 'c';
SELECT * FROM tst WHERE i = 7 AND t = 'e';
RESET ALL;
);

	# Run test queries and compare their result.  Don't log the results, which
	# are large.  The settings are reset for the other queries of the sessions.
	my $primary_result = $psql_primary->query($queries, verbose => 0);
	my $standby_result = $psql_standby->query($queries, verbose => 0);

	is($primary_result, $standby_result, "$test_name: query result matches");
	return;
}

# Initialize primary node
$node_primary = PostgreSQL::Test::Cluster->new('primary');
$node_primary->init(allows_streaming => 1);
$node_primary->start;
my $backup_name = 'my_backup';

# Take backup
$node_primary->backup($backup_name);

# Create streaming standby linking to primary
$node_standby = PostgreSQL::Test::Cluster->new('standby');
$node_standby->init_from_backup($node_primary, $backup_name,
	has_streaming => 1);
$node_standby->start;

# Run the queries in a session on each node, rather than connecting for each.
$psql_primary = $node_primary->background_psql('postgres');
$psql_standby = $node_standby->background_psql('postgres');

# Create some bloom index on primary
$psql_primary->query("CREATE EXTENSION bloom;");
$psql_primary->query("CREATE TABLE tst (i int4, t text);");
$psql_primary->query(
	"INSERT INTO tst SELECT i%10, substr(encode(sha256(i::text::bytea), 'hex'), 1, 1) FROM generate_series(1,10000) i;"
);
$psql_primary->query(
	"CREATE INDEX bloomidx ON tst USING bloom (i, t) WITH (col1 = 3);");

# Test that queries give same result
test_index_replay('initial');

# Run 10 cycles of table modification. Run test queries after each modification.
for my $i (1 .. 10)
{
	$psql_primary->query("DELETE FROM tst WHERE i = $i;");
	test_index_replay("delete $i");
	$psql_primary->query("VACUUM tst;");
	test_index_replay("vacuum $i");
	my ($start, $end) = (100001 + ($i - 1) * 10000, 100000 + $i * 10000);
	$psql_primary->query(
		"INSERT INTO tst SELECT i%10, substr(encode(sha256(i::text::bytea), 'hex'), 1, 1) FROM generate_series($start,$end) i;"
	);
	test_index_replay("insert $i");
}

$psql_primary->quit;
$psql_standby->quit;

done_testing();
