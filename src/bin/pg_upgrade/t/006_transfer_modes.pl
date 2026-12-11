# Copyright (c) 2025-2026, PostgreSQL Global Development Group

# Tests for file transfer modes

use strict;
use warnings FATAL => 'all';

use PostgreSQL::Test::Cluster;
use PostgreSQL::Test::Utils;
use Test::More;

# Set up the old cluster once.  Each transfer mode upgrades a copy of it, as
# some modes leave the old cluster unusable.
my $old_template = PostgreSQL::Test::Cluster->new('old_template',
	install_path => $ENV{oldinstall});

if (defined($ENV{oldinstall}))
{
	# Checksums are now enabled by default, but weren't before 18, so pass
	# '-k' to initdb on older versions so that upgrades work.
	$old_template->init(extra => ['-k']);
}
else
{
	$old_template->init();
}
$old_template->append_conf('postgresql.conf',
	"allow_in_place_tablespaces = true");
$old_template->start;

# We can only test security labels if both the old and new installations
# have dummy_seclabel.
my $test_seclabel = $old_template->check_extension('dummy_seclabel');
if ($test_seclabel && defined($ENV{oldinstall}))
{
	my $new = PostgreSQL::Test::Cluster->new('new');
	$new->init();
	$new->start;
	$test_seclabel = $new->check_extension('dummy_seclabel');
	$new->stop;
	$new->clean_node();
}

# Create a small variety of simple test objects in the old cluster.  We'll
# check that these reach the new version after upgrading.
$old_template->safe_psql('postgres',
	"CREATE TABLE test1 AS SELECT generate_series(1, 100)");
$old_template->safe_psql('postgres', "CREATE DATABASE testdb1");
$old_template->safe_psql('testdb1',
	"CREATE TABLE test2 AS SELECT generate_series(200, 300)");
$old_template->safe_psql('testdb1', "VACUUM FULL test2");
$old_template->safe_psql('testdb1', "CREATE SEQUENCE testseq START 5432");

$old_template->safe_psql('postgres',
	"CREATE TABLESPACE inplc_tblspc LOCATION ''");
$old_template->safe_psql('postgres',
	"CREATE DATABASE testdb3 TABLESPACE inplc_tblspc");
$old_template->safe_psql('postgres',
	"CREATE TABLE test5 TABLESPACE inplc_tblspc AS SELECT generate_series(503, 606)"
);
$old_template->safe_psql('testdb3',
	"CREATE TABLE test6 AS SELECT generate_series(607, 711)");

# While we are here, test handling of large objects.
$old_template->safe_psql(
	'postgres', q|
	CREATE ROLE regress_lo_1;
	CREATE ROLE regress_lo_2;

	SELECT lo_from_bytea(4532, '\xffffff00');
	COMMENT ON LARGE OBJECT 4532 IS 'test';

	SELECT lo_from_bytea(4533, '\x0f0f0f0f');
	ALTER LARGE OBJECT 4533 OWNER TO regress_lo_1;
	GRANT SELECT ON LARGE OBJECT 4533 TO regress_lo_2;
|);

if ($test_seclabel)
{
	$old_template->safe_psql(
		'postgres', q|
		CREATE EXTENSION dummy_seclabel;

		SELECT lo_from_bytea(4534, '\x00ffffff');
		SECURITY LABEL ON LARGE OBJECT 4534 IS 'classified';
	|);
}
$old_template->stop;
$old_template->backup_fs_cold('old');

sub test_mode
{
	my ($mode) = @_;

	my $old =
	  PostgreSQL::Test::Cluster->new('old', install_path => $ENV{oldinstall});
	my $new = PostgreSQL::Test::Cluster->new('new');

	$old->init_from_backup($old_template, 'old');
	$new->init();

	$new->append_conf('postgresql.conf', "allow_in_place_tablespaces = true");

	# If an old installation is provided, we can test non-in-place
	# tablespaces.  They live outside the data directory, so create them in
	# each copy.
	if (defined($ENV{oldinstall}))
	{
		my $tblspc = PostgreSQL::Test::Utils::tempdir_short();
		$old->start;
		$old->safe_psql('postgres',
			"CREATE TABLESPACE test_tblspc LOCATION '$tblspc'");
		$old->safe_psql('postgres',
			"CREATE DATABASE testdb2 TABLESPACE test_tblspc");
		$old->safe_psql('postgres',
			"CREATE TABLE test3 TABLESPACE test_tblspc AS SELECT generate_series(300, 401)"
		);
		$old->safe_psql('testdb2',
			"CREATE TABLE test4 AS SELECT generate_series(400, 502)");
		$old->stop;
	}

	my $result = command_ok_or_fails_like(
		[
			'pg_upgrade', '--no-sync',
			'--old-datadir' => $old->data_dir,
			'--new-datadir' => $new->data_dir,
			'--old-bindir' => $old->config_data('--bindir'),
			'--new-bindir' => $new->config_data('--bindir'),
			'--socketdir' => $new->host,
			'--old-port' => $old->port,
			'--new-port' => $new->port,
			'--transfer-mode' => $mode
		],
		qr/.* not supported on this platform|could not .* between old and new data directories: .*/,
		qr/^$/,
		"pg_upgrade with transfer mode $mode");

	# If pg_upgrade was successful, check that all of our test objects reached
	# the new version.
	if ($result)
	{
		$new->start;
		my $session = $new->background_psql('postgres');
		$result = $session->query("SELECT COUNT(*) FROM test1");
		is($result, '100', "test1 data after pg_upgrade $mode");
		$result = $new->safe_psql('testdb1', "SELECT COUNT(*) FROM test2");
		is($result, '101', "test2 data after pg_upgrade $mode");
		$result = $new->safe_psql('testdb1', "SELECT nextval('testseq')");
		is($result, '5432', "sequence data after pg_upgrade $mode");

		# Tests for non-in-place tablespaces.
		if (defined($ENV{oldinstall}))
		{
			$result = $session->query("SELECT COUNT(*) FROM test3");
			is($result, '102', "test3 data after pg_upgrade $mode");
			$result =
			  $new->safe_psql('testdb2', "SELECT COUNT(*) FROM test4");
			is($result, '103', "test4 data after pg_upgrade $mode");
		}

		# Tests for in-place tablespaces.
		$result = $session->query("SELECT COUNT(*) FROM test5");
		is($result, '104', "test5 data after pg_upgrade $mode");
		$result = $new->safe_psql('testdb3', "SELECT COUNT(*) FROM test6");
		is($result, '105', "test6 data after pg_upgrade $mode");

		# Tests for large objects
		$result = $session->query("SELECT lo_get(4532)");
		is($result, '\xffffff00', "LO contents after upgrade");
		$result =
		  $session->query("SELECT obj_description(4532, 'pg_largeobject')");
		is($result, 'test', "comment on LO after pg_upgrade");

		$result = $session->query("SELECT lo_get(4533)");
		is($result, '\x0f0f0f0f', "LO contents after upgrade");
		$result = $session->query(
			"SELECT lomowner::regrole FROM pg_largeobject_metadata WHERE oid = 4533"
		);
		is($result, 'regress_lo_1', "LO owner after upgrade");
		$result = $session->query(
			"SELECT lomacl FROM pg_largeobject_metadata WHERE oid = 4533");
		is( $result,
			'{regress_lo_1=rw/regress_lo_1,regress_lo_2=r/regress_lo_1}',
			"LO ACL after upgrade");

		if ($test_seclabel)
		{
			$result = $session->query("SELECT lo_get(4534)");
			is($result, '\x00ffffff', "LO contents after upgrade");
			$result = $session->query(
				q|
				SELECT label FROM pg_seclabel WHERE objoid = 4534
				AND classoid = 'pg_largeobject'::regclass
			|);
			is($result, 'classified', "seclabel on LO after pg_upgrade");
		}
		$session->quit;
		$new->stop;
	}

	$old->clean_node();
	$new->clean_node();
}

# Run pg_upgrade in tmp_check to avoid leaving files like
# delete_old_cluster.{sh,bat} in the source directory for VPATH and meson
# builds.
chdir ${PostgreSQL::Test::Utils::tmp_check};

test_mode('clone');
test_mode('copy');
test_mode('copy-file-range');
test_mode('link');
test_mode('swap');

done_testing();
