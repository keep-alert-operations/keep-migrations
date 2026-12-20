"""Migration adoption and failure safety on a disposable PostgreSQL cluster."""

from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

from keep.migrate import migrate, migration_directory

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def migration_db():
    admin = os.environ.get("KEEP_MIGRATION_TEST_ADMIN_URL")
    if not admin:
        pytest.skip("Set KEEP_MIGRATION_TEST_ADMIN_URL to a disposable PostgreSQL cluster")
    name = "keep_migration_test_" + uuid4().hex
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield make_conninfo(admin, dbname=name)
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def legacy_install(dsn, through):
    """Reproduce the old runner, including its original ledger timestamps."""
    with psycopg.connect(dsn) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(418003210)")
        conn.execute(
            "CREATE TABLE schema_migrations (name text PRIMARY KEY, checksum text NOT NULL, "
            "applied_at timestamptz NOT NULL DEFAULT clock_timestamp())"
        )
        for path in sorted(migration_directory().glob("*.sql")):
            if path.name[:4] > through:
                break
            raw = path.read_bytes()
            conn.execute(raw.decode(), prepare=False)
            conn.execute(
                "INSERT INTO schema_migrations(name, checksum) VALUES (%s,%s)",
                (path.name, hashlib.sha256(raw).hexdigest()),
            )


def ledger(dsn):
    with psycopg.connect(dsn) as conn:
        return conn.execute("SELECT * FROM schema_migrations ORDER BY name").fetchall()


def cli(dsn, *args):
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env={**os.environ, "KEEP_MIGRATION_URL": dsn},
        capture_output=True,
        text=True,
        timeout=60,
    )


def assert_head_and_privileges(dsn):
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [("0076",)]
        for role in ("keep_api", "keep_worker"):
            for table in ("schema_migrations", "alembic_version"):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    assert not conn.execute(
                        "SELECT has_table_privilege(%s,%s,%s)", (role, table, privilege)
                    ).fetchone()[0]
        conn.execute("SET LOCAL ROLE keep_api")
        assert conn.execute("SELECT count(*) FROM alerts").fetchone() == (0,)


def test_fresh_install_and_repeat(migration_db):
    migrate(migration_db)
    before = ledger(migration_db)
    assert len(before) == 73
    migrate(migration_db)
    assert ledger(migration_db) == before
    assert_head_and_privileges(migration_db)


@pytest.mark.parametrize("through", ["0001", "0039", "0046", "0047", "0048", "0049", "0050", "0051", "0052", "0053", "0054", "0055", "0056", "0057", "0058", "0059", "0060", "0061", "0062", "0063", "0064"])
def test_adopt_legacy_without_replaying_sql(migration_db, through):
    legacy_install(migration_db, through)
    before = ledger(migration_db)
    with psycopg.connect(migration_db) as conn:
        conn.execute(
            "INSERT INTO tenants(kind,name,name_key) VALUES('specific','Preserved','preserved')"
        )
    migrate(migration_db)
    assert ledger(migration_db)[: len(before)] == before
    with psycopg.connect(migration_db) as conn:
        assert conn.execute("SELECT name FROM tenants WHERE name_key='preserved'").fetchone() == (
            "Preserved",
        )
    assert_head_and_privileges(migration_db)


@pytest.mark.parametrize("defect", ["checksum", "gap", "unknown"])
def test_invalid_legacy_history_is_not_stamped(migration_db, defect):
    legacy_install(migration_db, "0002")
    with psycopg.connect(migration_db) as conn:
        if defect == "checksum":
            conn.execute("UPDATE schema_migrations SET checksum='tampered'")
        elif defect == "gap":
            conn.execute("DELETE FROM schema_migrations WHERE name='0001_foundation.sql'")
        else:
            conn.execute(
                "INSERT INTO schema_migrations(name,checksum) VALUES('9999_unknown.sql','unknown')"
            )
    with pytest.raises(RuntimeError):
        migrate(migration_db)
    with psycopg.connect(migration_db) as conn:
        assert conn.execute("SELECT to_regclass('alembic_version')").fetchone() == (None,)


@pytest.mark.parametrize("version", ["0046", "9999", None])
def test_alembic_and_checksum_history_must_agree(migration_db, version):
    migrate(migration_db)
    with psycopg.connect(migration_db) as conn:
        if version is None:
            conn.execute("DELETE FROM alembic_version")
        else:
            conn.execute("UPDATE alembic_version SET version_num=%s", (version,))
    with pytest.raises(RuntimeError, match="disagree"):
        migrate(migration_db)


def test_changed_and_missing_sql_rejected(migration_db, tmp_path):
    migrate(migration_db)
    copied = tmp_path / "sql"
    shutil.copytree(migration_directory(), copied)
    target = copied / "0047_api_live_hints.sql"
    target.write_bytes(target.read_bytes() + b"\n-- changed\n")
    with pytest.raises(RuntimeError, match="checksum"):
        migrate(migration_db, copied)
    target.unlink()
    with pytest.raises(RuntimeError, match="absent"):
        migrate(migration_db, copied)


def test_upgrade_failure_rolls_back_adoption_and_pending_sql(migration_db):
    legacy_install(migration_db, "0045")
    before = ledger(migration_db)
    with psycopg.connect(migration_db) as conn:
        conn.execute("ALTER TABLE live_hint_outbox RENAME TO live_hint_outbox_saved")
    with pytest.raises(psycopg.errors.UndefinedTable):
        migrate(migration_db)
    assert ledger(migration_db) == before
    with psycopg.connect(migration_db) as conn:
        assert conn.execute(
            "SELECT to_regclass('alembic_version'),to_regclass('application_scope')"
        ).fetchone() == (None, None)
        conn.execute("ALTER TABLE live_hint_outbox_saved RENAME TO live_hint_outbox")
    migrate(migration_db)
    assert_head_and_privileges(migration_db)


def test_cli_upgrade_current_and_unsupported_mutations(migration_db):
    current = cli(migration_db, "current")
    assert current.returncode == 0, current.stderr
    with psycopg.connect(migration_db) as conn:
        assert conn.execute(
            "SELECT to_regclass('schema_migrations'),to_regclass('alembic_version')"
        ).fetchone() == (None, None)
    upgraded = cli(migration_db, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr
    assert "0076" in cli(migration_db, "current").stdout
    for args in (("downgrade", "base"), ("stamp", "base"), ("upgrade", "head", "--sql")):
        assert cli(migration_db, *args).returncode != 0
    assert_head_and_privileges(migration_db)


def test_cli_current_does_not_adopt_legacy_history(migration_db):
    legacy_install(migration_db, "0046")
    before = ledger(migration_db)
    result = cli(migration_db, "current")
    assert result.returncode == 0, result.stderr
    assert "Verified legacy revision 0046" in result.stdout
    assert ledger(migration_db) == before
    with psycopg.connect(migration_db) as conn:
        assert conn.execute("SELECT to_regclass('alembic_version')").fetchone() == (None,)
    result = cli(migration_db, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    assert ledger(migration_db)[: len(before)] == before
    assert_head_and_privileges(migration_db)


def test_two_processes_serialize_on_the_existing_lock(migration_db):
    env = {**os.environ, "KEEP_MIGRATION_URL": migration_db}
    with psycopg.connect(migration_db) as blocker:
        blocker.execute("SELECT pg_advisory_xact_lock(418003210)")
        processes = [
            subprocess.Popen(
                [sys.executable, "-m", "keep.migrate"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(2)
        ]
        try:
            # A bounded server-side wait proves the processes reached the database lock.
            with psycopg.connect(migration_db, autocommit=True) as observer:
                for _ in range(100):
                    waiting = observer.execute(
                        "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted "
                        "AND objid=418003210"
                    ).fetchone()[0]
                    if waiting == 2:
                        break
                    observer.execute("SELECT pg_sleep(0.1)")
                assert waiting == 2
            blocker.commit()
            for process in processes:
                _, stderr = process.communicate(timeout=60)
                assert process.returncode == 0, stderr
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=10)
    assert len(ledger(migration_db)) == 73
    assert_head_and_privileges(migration_db)


def test_scalability_upgrade_preserves_scan_progress_and_adds_safe_nullable_state(migration_db):
    legacy_install(migration_db, "0047")
    tenant = uuid4()
    with psycopg.connect(migration_db) as conn:
        conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific','Scale','scale')", (tenant,))
        conn.execute("INSERT INTO search_reconciliation(index_epoch,tenant_id,boundary_seq) VALUES('scale',%s,99)", (tenant,))
    migrate(migration_db)
    with psycopg.connect(migration_db) as conn:
        assert conn.execute("SELECT boundary_seq,lease_owner,lease_until,retry_after,last_error FROM search_reconciliation WHERE tenant_id=%s", (tenant,)).fetchone() == (99, None, None, None, None)
        assert conn.execute("SELECT floor_seq,full_audit_at,audit_cursor,audit_boundary_seq,audit_started_at,audit_page_at,audit_turns FROM search_reconciliation WHERE tenant_id=%s", (tenant,)).fetchone() == (0, None, None, None, None, None, 0)
        assert conn.execute("SELECT audit_retry_after,audit_last_error FROM search_reconciliation WHERE tenant_id=%s", (tenant,)).fetchone() == (None, None)
        # The actual streaming predicate can use a live-note index even when
        # this small upgrade fixture has no notes. Avoid a full-table fallback.
        conn.execute("SET LOCAL enable_seqscan=off")
        plan = conn.execute("EXPLAIN (FORMAT JSON) SELECT text FROM alert_notes WHERE tenant_id=%s AND alert_id=%s AND NOT deleted ORDER BY id", (tenant, uuid4())).fetchone()[0]
        assert "alert_notes_projection_lookup" in json.dumps(plan)
        assert conn.execute("SELECT is_nullable,data_type FROM information_schema.columns WHERE table_name='maintenance_alert_checkpoints' AND column_name='continuation'").fetchone() == ("YES", "jsonb")
        conn.execute("SET LOCAL ROLE keep_worker")
        conn.execute("UPDATE search_reconciliation SET lease_owner=%s,lease_until=clock_timestamp()+interval '30 seconds' WHERE tenant_id=%s", (uuid4(), tenant))
    with psycopg.connect(migration_db) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE search_reconciliation SET lease_owner=NULL WHERE tenant_id=%s", (tenant,))
    with psycopg.connect(migration_db) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE search_reconciliation SET audit_boundary_seq=99 WHERE tenant_id=%s", (tenant,))
    with psycopg.connect(migration_db) as conn:
        conn.execute("SET LOCAL ROLE keep_worker")
        conn.execute("UPDATE search_reconciliation SET audit_boundary_seq=99,audit_started_at=clock_timestamp(),audit_turns=4 WHERE tenant_id=%s", (tenant,))


def test_source_assignment_catch_up_reads_only_unconfirmed_results(migration_db):
    legacy_install(migration_db, "0050")
    tenant, topic = uuid4(), "keep.test.alerts.received"
    with psycopg.connect(migration_db) as conn:
        conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific','Source','source')", (tenant,))
        # Before 0066 the legacy schema still grants the original appchi_worker role.
        conn.execute("SET LOCAL ROLE appchi_worker")
        # Retained history from before the upgrade; the last ten inputs lost confirmation.
        conn.execute(
            "INSERT INTO kafka_source_results(delivery_id,tenant_id,topic,partition,input_offset,input_digest,received_at,outcome,kafka_confirmed) "
            "SELECT gen_random_uuid(),%s,%s,0,n,decode('00','hex'),clock_timestamp(),'applied',n<20000 FROM generate_series(0,20009) n",
            (tenant, topic),
        )
    migrate(migration_db)
    # The processor's assignment statement, below a committed offset of 20005.
    catch_up = "UPDATE kafka_source_results SET kafka_confirmed=true WHERE topic=%s AND partition=%s AND input_offset<%s AND NOT kafka_confirmed"
    with psycopg.connect(migration_db) as conn:
        conn.execute("ANALYZE kafka_source_results")
        conn.execute("SET LOCAL ROLE keep_worker")
        plan = conn.execute("EXPLAIN (FORMAT JSON) " + catch_up, (topic, 0, 20005)).fetchone()[0]
        assert "kafka_source_results_unconfirmed" in json.dumps(plan)
        assert conn.execute(catch_up, (topic, 0, 20005)).rowcount == 5
        assert conn.execute("SELECT array_agg(input_offset ORDER BY input_offset) FROM kafka_source_results WHERE NOT kafka_confirmed").fetchone() == ([20005, 20006, 20007, 20008, 20009],)


def plan_nodes(node):
    yield node
    for child in node.get("Plans", ()):
        yield from plan_nodes(child)


def test_search_retention_probe_reads_only_pending_retirements(migration_db):
    legacy_install(migration_db, "0051")
    tenant, other = uuid4(), uuid4()
    with psycopg.connect(migration_db) as conn:
        for name, key in ((tenant, "probe"), (other, "other")):
            conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific',%s,%s)", (name, key, key))
            conn.execute("INSERT INTO tenant_view_state(tenant_id) VALUES(%s) ON CONFLICT DO NOTHING", (name,))
            conn.execute("UPDATE tenant_view_state SET searchable_seq=20000 WHERE tenant_id=%s", (name,))
        # Before 0066 the legacy schema still grants the original appchi_worker role.
        conn.execute("SET LOCAL ROLE appchi_worker")
        # Kafka-first projection history: no row ever becomes visible. Every 40th
        # row is an already-searchable retirement; the rest are live.
        conn.execute(
            "INSERT INTO projection_work(tenant_id,seq,alert_id,version,snapshot) "
            "SELECT t,n,gen_random_uuid(),1,jsonb_build_object('live',n%%40<>0,'deleted',false) "
            "FROM unnest(%s::uuid[]) t, generate_series(1,20000) n",
            ([tenant, other],),
        )
    migrate(migration_db)
    # The feed's probe from keep-api search_routes.py.
    probe = (
        "SELECT clock_timestamp() AS now,EXISTS(SELECT 1 FROM projection_work WHERE tenant_id=%(tenant)s"
        " AND seq>(SELECT searchable_seq FROM tenant_view_state WHERE tenant_id=%(tenant)s)"
        " AND NOT visible AND (snapshot->>'live'='false' OR snapshot->>'deleted'='true')) AS pending"
    )
    with psycopg.connect(migration_db) as conn:
        conn.execute("ANALYZE projection_work")
        conn.execute("ANALYZE tenant_view_state")
        conn.execute("SET LOCAL ROLE keep_api")
        conn.execute("SELECT set_config('keep.tenant_id',%s,true)", (str(tenant),))
        # Planner choice between index paths is what is asserted, not scan costs.
        conn.execute("SET LOCAL enable_seqscan = off")
        conn.execute("SET LOCAL enable_bitmapscan = off")
        plan = conn.execute("EXPLAIN (FORMAT JSON) " + probe, {"tenant": tenant}).fetchone()[0]
        scans = [
            node
            for node in plan_nodes(plan[0]["Plan"])
            if node.get("Index Name") == "projection_work_retirement_pending"
            and "seq >" in node.get("Index Cond", "")  # starts past searchable_seq
        ]
        assert scans, json.dumps(plan)
        assert conn.execute(probe, {"tenant": tenant}).fetchone()[1] is False
        conn.execute(
            "INSERT INTO projection_work(tenant_id,seq,alert_id,version,snapshot) "
            "VALUES(%s,20001,gen_random_uuid(),2,'{\"live\":false,\"deleted\":false}')",
            (tenant,),
        )
        assert conn.execute(probe, {"tenant": tenant}).fetchone()[1] is True


def test_always_on_upgrade_removes_gates_and_restarts_blocked_rules(migration_db):
    """Requirements: REV-39; correlation rules 6."""
    legacy_install(migration_db, "0052")
    tenant, actor = uuid4(), uuid4()
    blocked, healthy, deleted = uuid4(), uuid4(), uuid4()
    with psycopg.connect(migration_db) as conn:
        conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific','Rules','rules')", (tenant,))
        conn.execute("INSERT INTO tenant_work_state(tenant_id,admission_order) VALUES(%s,7)", (tenant,))
        for rule, health, reason, gone in (
            (blocked, "blocked", "consumer_not_integrated", None),
            (healthy, "healthy", None, None),
            (deleted, "blocked", "consumer_not_integrated", "2026-10-01T00:00:00Z"),
        ):
            conn.execute("INSERT INTO correlation_rule_identities(id,tenant_id) VALUES(%s,%s)", (rule, tenant))
            conn.execute(
                """INSERT INTO correlation_rules(id,tenant_id,revision,epoch,grouping_generation,name,name_key,name_profile,
                description,severity,window_minutes,group_by,enabled,health,blocked_reason,last_reset_reason,profile,
                evaluation_cost,epoch_boundary_at,epoch_boundary_order,created_at,updated_at,created_by,updated_by,deleted_at)
                VALUES(%s,%s,1,1,1,%s,%s,'nfc','','medium',10,'[]',true,%s,%s,'created','cel',1,
                '2026-10-01T00:00:00Z',3,'2026-10-01T00:00:00Z','2026-10-01T00:00:00Z',%s,%s,%s)""",
                (rule, tenant, str(rule), str(rule), health, reason, actor, actor, gone),
            )
    migrate(migration_db)
    with psycopg.connect(migration_db) as conn:
        assert conn.execute(
            "SELECT capability FROM capability_gates WHERE capability IN ('correlation','maintenance')"
        ).fetchall() == []
        assert conn.execute("SELECT admission_order FROM tenant_work_state WHERE tenant_id=%s", (tenant,)).fetchone() == (8,)
        rows = {
            row[0]: row[1:]
            for row in conn.execute(
                "SELECT id,epoch,health,blocked_reason,last_reset_reason,epoch_boundary_order,epoch_boundary_at>created_at FROM correlation_rules"
            )
        }
        assert rows[blocked] == (2, "healthy", None, "always_on", 8, True)
        assert rows[healthy] == (1, "healthy", None, "created", 3, False)
        assert rows[deleted] == (1, "blocked", "consumer_not_integrated", "created", 3, False)


def test_topic_identity_upgrade_leaves_an_existing_cutover_unrecorded(migration_db):
    """Requirements: REV-41; Kafka alert pipeline 8."""
    legacy_install(migration_db, "0053")
    with psycopg.connect(migration_db) as conn:
        conn.execute("UPDATE kafka_pipeline_control SET enabled=true,received_partitions=1,changed_partitions=1")
    migrate(migration_db)
    with psycopg.connect(migration_db) as conn:
        assert conn.execute(
            "SELECT enabled,received_topic_id,changed_topic_id FROM kafka_pipeline_control"
        ).fetchone() == (True, None, None)
        # Kafka's topic ID text: 22 characters of unpadded URL-safe base64.
        conn.execute(
            "UPDATE kafka_pipeline_control SET received_topic_id='YnmTZeuHT_iG2FXpjd3lUQ',changed_topic_id='XvLjZHK5QdW5sr9DukPJTg'"
        )
        for invalid in ("/////+uHT/j/////jd3lUQ", "YnmTZeuHT_iG2FXpjd3lUQ==", ""):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute("UPDATE kafka_pipeline_control SET received_topic_id=%s", (invalid,))


def test_incident_report_reads_use_period_and_assignment_indexes(migration_db):
    """Requirements: REV-53; incident operations 20; N3; reliability operations 5."""
    legacy_install(migration_db, "0057")
    tenant = uuid4()
    seed = (
        "SELECT n,timestamptz '2026-01-01 00:00:00+00' + n * interval '3 hours' AS t FROM generate_series(1,2000) n"
    )
    with psycopg.connect(migration_db) as conn:
        conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific','Reports','reports')", (tenant,))
        conn.execute(
            "INSERT INTO incident_identities(id,tenant_id) SELECT md5('i'||n)::uuid,%s FROM generate_series(1,2000) n",
            (tenant,),
        )
        conn.execute(
            "INSERT INTO incidents(id,tenant_id,title,description,severity,status,origin,cycle_id,created_at,updated_at,last_activity,resolved_at) "
            "SELECT md5('i'||n)::uuid,%s,'Incident '||n,'',(ARRAY['critical','high','medium','low'])[1+n%%4],'resolved','manual',"
            f"md5('c'||n)::uuid,t,t,t+interval '1 hour',t+interval '1 hour' FROM ({seed}) s",
            (tenant,),
        )
        conn.execute(
            "INSERT INTO incident_cycles(tenant_id,incident_id,id,opened_at,resolved_at,cause) "
            f"SELECT %s,md5('i'||n)::uuid,md5('c'||n)::uuid,t,t+interval '1 hour','manual' FROM ({seed}) s",
            (tenant,),
        )
        # Each incident has twenty link entries and one assignment in its activity.
        conn.execute(
            "INSERT INTO incident_activity(tenant_id,incident_id,id,kind,recorded_at,evidence) "
            "SELECT %s,md5('i'||n)::uuid,gen_random_uuid(),CASE WHEN k=1 THEN 'assignment' ELSE 'link' END,"
            f"t+k*interval '1 minute','{{}}'::jsonb FROM ({seed}) s,generate_series(1,20) k",
            (tenant,),
        )
    migrate(migration_db)
    reads = {
        "incident_cycles_tenant_opened": "SELECT count(*) FROM incident_cycles WHERE tenant_id=%(tenant)s AND opened_at>=%(start)s AND opened_at<%(end)s",
        "incident_cycles_tenant_resolved": "SELECT count(*) FROM incident_cycles WHERE tenant_id=%(tenant)s AND resolved_at>=%(start)s AND resolved_at<%(end)s",
        "incident_activity_assignee": (
            "SELECT recorded_at FROM incident_activity WHERE incident_id=%(incident)s AND kind IN ('assignment','eligibility_lost') "
            "AND recorded_at<=%(end)s ORDER BY recorded_at DESC LIMIT 1"
        ),
    }
    params = {"tenant": tenant, "start": "2026-03-01T00:00:00Z", "end": "2026-04-01T00:00:00Z", "incident": None}
    with psycopg.connect(migration_db) as conn:
        params["incident"] = conn.execute("SELECT md5('i'||500)::uuid").fetchone()[0]
        leaves = {
            name: {row[0] for row in conn.execute("SELECT relid::regclass::text FROM pg_partition_tree(%s) WHERE isleaf", (name,))}
            for name in reads
        }
        assert all(len(found) == 32 for found in leaves.values()), leaves
        conn.execute("ANALYZE incident_cycles")
        conn.execute("ANALYZE incident_activity")
        conn.execute("SET LOCAL ROLE keep_api")
        conn.execute("SELECT set_config('keep.tenant_id',%s,true)", (str(tenant),))
        # The planner's choice of index path is asserted, not scan costs.
        conn.execute("SET LOCAL enable_seqscan = off")
        conn.execute("SET LOCAL enable_bitmapscan = off")
        for name, read in reads.items():
            plan = conn.execute("EXPLAIN (FORMAT JSON) " + read, params).fetchone()[0]
            used = {node.get("Index Name") for node in plan_nodes(plan[0]["Plan"])} - {None}
            assert used and used <= leaves[name], json.dumps(plan)
            assert not any("Seq Scan" == node.get("Node Type") for node in plan_nodes(plan[0]["Plan"])), json.dumps(plan)
        assert conn.execute(reads["incident_cycles_tenant_opened"], params).fetchone() == (248,)
        assert conn.execute(reads["incident_activity_assignee"], params).fetchone() is not None


def test_panel_types_keep_existing_panels_as_counts(migration_db):
    """Requirements: REV-57; dashboard operations 2, 5 and 13."""
    legacy_install(migration_db, "0061")
    tenant, actor, preset, board, old = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(migration_db) as conn:
        conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific','Panels','panels')", (tenant,))
        conn.execute(
            "INSERT INTO presets(id,tenant_id,name,name_key,cel,profile,sort,columns,created_at,updated_at,created_by,updated_by) "
            "VALUES(%s,%s,'All','all','true','v1','[]','[]',now(),now(),%s,%s)",
            (preset, tenant, actor, actor),
        )
        conn.execute(
            "INSERT INTO dashboards(id,tenant_id,name,name_key,created_at,updated_at,created_by,updated_by) "
            "VALUES(%s,%s,'Board','board',now(),now(),%s,%s)",
            (board, tenant, actor, actor),
        )
        conn.execute(
            "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds) "
            "VALUES(%s,%s,%s,%s,0,0,3,2,'[]')",
            (old, tenant, board, preset),
        )
    migrate(migration_db)
    insert = (
        "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds,type,content) "
        "VALUES(%s,%s,%s,%s,3,0,3,2,%s,%s,%s)"
    )
    with psycopg.connect(migration_db) as conn:
        assert conn.execute(
            "SELECT type,content FROM dashboard_panels WHERE id=%s", (old,)
        ).fetchone() == ("count", {})
        # An older API names neither new column and still writes a count panel.
        conn.execute(
            "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds) "
            "VALUES(%s,%s,%s,%s,6,0,3,2,'[]')",
            (uuid4(), tenant, board, preset),
        )
        conn.execute(insert, (uuid4(), tenant, board, None, "[]", "html", json.dumps({"html": "<p>Hi</p>"})))
        for preset_id, thresholds, kind, content in (
            (None, "[]", "count", "{}"),
            (preset, "[]", "html", json.dumps({"html": "<p>Hi</p>"})),
            (None, '[{"lower_bound":"1","color":"red"}]', "html", json.dumps({"html": ""})),
            (None, "[]", "html", "{}"),
            (None, "[]", "html", json.dumps({"html": 3})),
            (None, "[]", "chart", "{}"),
            (preset, "[]", "count", "[]"),
        ):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(insert, (uuid4(), tenant, board, preset_id, thresholds, kind, content))


def test_image_panels_reference_tenant_images(migration_db):
    """Requirements: REV-62; dashboard operations 2 and 13."""
    legacy_install(migration_db, "0062")
    tenant, other, actor, board = uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(migration_db) as conn:
        for key, name in ((tenant, "images"), (other, "other")):
            conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific',%s,%s)", (key, name, name))
        conn.execute(
            "INSERT INTO dashboards(id,tenant_id,name,name_key,created_at,updated_at,created_by,updated_by) "
            "VALUES(%s,%s,'Board','board',now(),now(),%s,%s)",
            (board, tenant, actor, actor),
        )
    migrate(migration_db)
    image, foreign = uuid4(), uuid4()
    upload = (
        "INSERT INTO dashboard_images(id,tenant_id,sha256,media_type,width,height,byte_size,bytes,created_at,created_by) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,now(),%s)"
    )
    insert = (
        "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds,type,content,image_id) "
        "VALUES(%s,%s,%s,NULL,%s,0,3,2,'[]',%s,%s,%s)"
    )
    with psycopg.connect(migration_db) as conn:
        conn.execute(upload, (image, tenant, bytes(32), "image/png", 10, 10, 4, b"PNG!", actor))
        conn.execute(upload, (foreign, other, bytes(32), "image/png", 10, 10, 4, b"PNG!", actor))
        conn.execute(insert, (uuid4(), tenant, board, 0, "image", json.dumps({"fit": "contain"}), image))
        conn.execute(
            insert, (uuid4(), tenant, board, 3, "image", json.dumps({"url": "https://example.com/a.png"}), None)
        )
        for media, width, size, data in (
            ("image/svg+xml", 10, 4, b"<svg"),
            ("image/png", 8001, 4, b"PNG!"),
            ("image/png", 10, 5, b"PNG!"),
            ("image/png", 10, 5242881, b"x" * 5242881),
        ):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(upload, (uuid4(), tenant, bytes(31) + b"x", media, width, 10, size, data, actor))
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute(upload, (uuid4(), tenant, bytes(32), "image/png", 10, 10, 4, b"PNG!", actor))
        for kind, content, image_id in (
            ("image", "{}", None),
            ("image", json.dumps({"url": "https://example.com/a.png"}), image),
            ("image", json.dumps({"url": 3}), None),
            ("html", json.dumps({"html": ""}), image),
            ("chart", "{}", None),
        ):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(insert, (uuid4(), tenant, board, 6, kind, content, image_id))
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute(insert, (uuid4(), tenant, board, 6, "image", "{}", foreign))
        assert conn.execute(
            "SELECT count(*) FROM pg_policies WHERE tablename='dashboard_images'"
        ).fetchone() == (2,)


def test_table_panels_reference_presets_and_bound_rows(migration_db):
    """Requirements: REV-63; dashboard operations 2, 13 and 14."""
    legacy_install(migration_db, "0063")
    tenant, actor, preset, board, old, html = uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(migration_db) as conn:
        conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific','Tables','tables')", (tenant,))
        conn.execute(
            "INSERT INTO presets(id,tenant_id,name,name_key,cel,profile,sort,columns,created_at,updated_at,created_by,updated_by) "
            "VALUES(%s,%s,'All','all','true','v1','[]','[]',now(),now(),%s,%s)",
            (preset, tenant, actor, actor),
        )
        conn.execute(
            "INSERT INTO dashboards(id,tenant_id,name,name_key,created_at,updated_at,created_by,updated_by) "
            "VALUES(%s,%s,'Board','board',now(),now(),%s,%s)",
            (board, tenant, actor, actor),
        )
        conn.execute(
            "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds) "
            "VALUES(%s,%s,%s,%s,0,0,3,2,'[]')",
            (old, tenant, board, preset),
        )
        conn.execute(
            "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds,type,content) "
            "VALUES(%s,%s,%s,NULL,3,0,3,2,'[]','html',%s)",
            (html, tenant, board, json.dumps({"html": "<p>Hi</p>"})),
        )
    migrate(migration_db)
    insert = (
        "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds,type,content) "
        "VALUES(%s,%s,%s,%s,%s,2,3,2,%s,%s,%s)"
    )
    with psycopg.connect(migration_db) as conn:
        # Existing count and HTML panels are unchanged and still valid.
        assert conn.execute(
            "SELECT id,type FROM dashboard_panels WHERE dashboard_id=%s ORDER BY x", (board,)
        ).fetchall() == [(old, "count"), (html, "html")]
        for x, rows in ((0, 1), (3, 10), (6, 50)):
            conn.execute(insert, (uuid4(), tenant, board, preset, x, "[]", "table", json.dumps({"rows": rows})))
        for preset_id, thresholds, content in (
            (None, "[]", json.dumps({"rows": 10})),
            (preset, '[{"lower_bound":"1","color":"red"}]', json.dumps({"rows": 10})),
            (preset, "[]", "{}"),
            (preset, "[]", json.dumps({"rows": 0})),
            (preset, "[]", json.dumps({"rows": 51})),
            (preset, "[]", json.dumps({"rows": 2.5})),
            (preset, "[]", json.dumps({"rows": "10"})),
        ):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(insert, (uuid4(), tenant, board, preset_id, 9, thresholds, "table", content))
        # A table panel's preset reference is enforced like a count panel's.
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute(insert, (uuid4(), tenant, board, uuid4(), 9, "[]", "table", json.dumps({"rows": 5})))
        # Image panels (REV-62) still reference no preset.
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute(
                insert,
                (uuid4(), tenant, board, preset, 9, "[]", "image", json.dumps({"url": "https://example.com/a.png"})),
            )


def test_servicenow_panels_keep_thresholds_and_valid_settings(migration_db):
    """Requirements: REV-65; dashboard operations 2, 3 and 14."""
    legacy_install(migration_db, "0064")
    tenant, actor, preset, board = uuid4(), uuid4(), uuid4(), uuid4()
    count, html, table = uuid4(), uuid4(), uuid4()
    with psycopg.connect(migration_db) as conn:
        conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific','Tickets','tickets')", (tenant,))
        conn.execute(
            "INSERT INTO presets(id,tenant_id,name,name_key,cel,profile,sort,columns,created_at,updated_at,created_by,updated_by) "
            "VALUES(%s,%s,'All','all','true','v1','[]','[]',now(),now(),%s,%s)",
            (preset, tenant, actor, actor),
        )
        conn.execute(
            "INSERT INTO dashboards(id,tenant_id,name,name_key,created_at,updated_at,created_by,updated_by) "
            "VALUES(%s,%s,'Board','board',now(),now(),%s,%s)",
            (board, tenant, actor, actor),
        )
        existing = (
            "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds,type,content) "
            "VALUES(%s,%s,%s,%s,%s,0,3,2,%s,%s,%s)"
        )
        conn.execute(existing, (count, tenant, board, preset, 0, '[{"lower_bound":"1","color":"red"}]', "count", "{}"))
        conn.execute(existing, (html, tenant, board, None, 3, "[]", "html", json.dumps({"html": "<p>Hi</p>"})))
        conn.execute(existing, (table, tenant, board, preset, 6, "[]", "table", json.dumps({"rows": 10})))
    migrate(migration_db)
    insert = (
        "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds,type,content) "
        "VALUES(%s,%s,%s,%s,%s,2,3,2,%s,%s,%s)"
    )
    valid = {"team": "Network Ops", "ticket_state": "open", "detection": "hamal"}
    with psycopg.connect(migration_db) as conn:
        # Existing count, HTML and table panels are unchanged and satisfy the widened checks.
        assert conn.execute(
            "SELECT id,type,thresholds FROM dashboard_panels WHERE dashboard_id=%s ORDER BY x", (board,)
        ).fetchall() == [
            (count, "count", [{"lower_bound": "1", "color": "red"}]),
            (html, "html", []),
            (table, "table", []),
        ]
        assert conn.execute(
            "SELECT count(*) FROM pg_constraint WHERE conname='dashboard_panels_html_plain'"
        ).fetchone() == (0,)
        x = 0
        for state in ("open", "in_progress", "both"):
            for detection in ("hamal", "direct", "all"):
                content = {"team": "Network Ops", "ticket_state": state, "detection": detection}
                conn.execute(insert, (uuid4(), tenant, board, None, x, "[]", "servicenow", json.dumps(content)))
                x += 1
        conn.execute(
            insert,
            (uuid4(), tenant, board, None, x, '[{"lower_bound":"5","color":"orange"}]', "servicenow", json.dumps(valid)),
        )
        # Team names match the domain rule: trimmed NFC text of 1-200 characters.
        for team in ("x" * 200, "Café Ops", "Ops Team"):
            with conn.transaction(force_rollback=True):
                conn.execute(
                    insert,
                    (uuid4(), tenant, board, None, 9, "[]", "servicenow", json.dumps({**valid, "team": team})),
                )
        for preset_id, content in (
            (preset, valid),
            (None, {}),
            (None, {**valid, "team": ""}),
            (None, {**valid, "team": "   "}),
            (None, {**valid, "team": 7}),
            (None, {**valid, "team": "x" * 201}),
            (None, {**valid, "team": " Ops"}),
            (None, {**valid, "team": "Ops "}),
            (None, {**valid, "team": "Net\nOps"}),
            (None, {**valid, "team": "Net\tOps"}),
            (None, {**valid, "team": "Net\u007fOps"}),
            (None, {**valid, "team": "Café Ops"}),
            (None, {"ticket_state": "open", "detection": "hamal"}),
            (None, {**valid, "ticket_state": "closed"}),
            (None, {**valid, "ticket_state": None}),
            (None, {"team": "Ops", "detection": "hamal"}),
            (None, {**valid, "detection": "grafana"}),
            (None, {**valid, "detection": True}),
            (None, {"team": "Ops", "ticket_state": "open"}),
        ):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(insert, (uuid4(), tenant, board, preset_id, 20, "[]", "servicenow", json.dumps(content)))
        # Thresholds stay limited to count and servicenow panels.
        for kind, preset_id, content in (
            ("html", None, {"html": "<p>Hi</p>"}),
            ("table", preset, {"rows": 5}),
            ("image", None, {"url": "https://example.com/a.png"}),
        ):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(
                    insert,
                    (uuid4(), tenant, board, preset_id, 20, '[{"lower_bound":"1","color":"red"}]', kind, json.dumps(content)),
                )
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute(insert, (uuid4(), tenant, board, None, 20, "[]", "pager", "{}"))


def test_grafana_panels_hold_one_address_and_reference_nothing(migration_db):
    """Requirements: REV-68; dashboard operations 2, 3 and 14."""
    legacy_install(migration_db, "0064")
    tenant, actor, preset, board, html = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(migration_db) as conn:
        conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific','Graphs','graphs')", (tenant,))
        conn.execute(
            "INSERT INTO presets(id,tenant_id,name,name_key,cel,profile,sort,columns,created_at,updated_at,created_by,updated_by) "
            "VALUES(%s,%s,'All','all','true','v1','[]','[]',now(),now(),%s,%s)",
            (preset, tenant, actor, actor),
        )
        conn.execute(
            "INSERT INTO dashboards(id,tenant_id,name,name_key,created_at,updated_at,created_by,updated_by) "
            "VALUES(%s,%s,'Board','board',now(),now(),%s,%s)",
            (board, tenant, actor, actor),
        )
        conn.execute(
            "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,x,y,w,h,thresholds,type,content) "
            "VALUES(%s,%s,%s,0,0,3,2,'[]','html',%s)",
            (html, tenant, board, json.dumps({"html": "<p>Hi</p>"})),
        )
    migrate(migration_db)
    insert = (
        "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds,type,content) "
        "VALUES(%s,%s,%s,%s,%s,2,3,2,%s,'grafana',%s)"
    )
    panel = "https://grafana.example.com/d-solo/ck81x/checkout?orgId=1&panelId=4"
    with psycopg.connect(migration_db) as conn:
        # The existing HTML panel is unchanged and satisfies the widened checks.
        assert conn.execute("SELECT type FROM dashboard_panels WHERE id=%s", (html,)).fetchone() == ("html",)
        conn.execute(insert, (uuid4(), tenant, board, None, 0, "[]", json.dumps({"url": panel})))
        linked = {"url": "http://127.0.0.1:3000/d-solo/a/b?panelId=1", "link": {"url": "https://grafana.example.com/d/ck81x", "label": None}}
        conn.execute(insert, (uuid4(), tenant, board, None, 3, "[]", json.dumps(linked)))
        conn.execute(insert, (uuid4(), tenant, board, None, 6, "[]", json.dumps({"url": "https://g.example/" + "x" * 2030})))
        for preset_id, thresholds, content in (
            (None, "[]", {}),
            (None, "[]", {"url": ""}),
            (None, "[]", {"url": 7}),
            (None, "[]", {"url": None}),
            (None, "[]", {"url": "ftp://grafana.example.com/d-solo/a"}),
            (None, "[]", {"url": "https:grafana.example.com/d-solo/a"}),
            (None, "[]", {"url": "javascript:alert(1)//https://x"}),
            (None, "[]", {"url": "https://g.example/" + "x" * 2031}),
            (preset, "[]", {"url": panel}),
            (None, '[{"lower_bound":"1","color":"red"}]', {"url": panel}),
        ):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(insert, (uuid4(), tenant, board, preset_id, 9, thresholds, json.dumps(content)))


def test_incident_count_panels_reference_presets_and_keep_thresholds(migration_db):
    """Requirements: REV-69; dashboard operations 2, 3 and 14."""
    legacy_install(migration_db, "0067")
    tenant, actor, preset, board = uuid4(), uuid4(), uuid4(), uuid4()
    count, html, table, ticket = uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(migration_db) as conn:
        conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific','Incidents','incidents')", (tenant,))
        conn.execute(
            "INSERT INTO presets(id,tenant_id,name,name_key,cel,profile,sort,columns,created_at,updated_at,created_by,updated_by) "
            "VALUES(%s,%s,'All','all','true','v1','[]','[]',now(),now(),%s,%s)",
            (preset, tenant, actor, actor),
        )
        conn.execute(
            "INSERT INTO dashboards(id,tenant_id,name,name_key,created_at,updated_at,created_by,updated_by) "
            "VALUES(%s,%s,'Board','board',now(),now(),%s,%s)",
            (board, tenant, actor, actor),
        )
        existing = (
            "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds,type,content) "
            "VALUES(%s,%s,%s,%s,%s,0,3,2,%s,%s,%s)"
        )
        conn.execute(existing, (count, tenant, board, preset, 0, '[{"lower_bound":"1","color":"red"}]', "count", "{}"))
        conn.execute(existing, (html, tenant, board, None, 3, "[]", "html", json.dumps({"html": "<p>Hi</p>"})))
        conn.execute(existing, (table, tenant, board, preset, 6, "[]", "table", json.dumps({"rows": 10})))
        conn.execute(
            existing,
            (ticket, tenant, board, None, 9, '[{"lower_bound":"5","color":"amber"}]', "servicenow",
             json.dumps({"team": "Ops", "ticket_state": "open", "detection": "hamal"})),
        )
    migrate(migration_db)
    insert = (
        "INSERT INTO dashboard_panels(id,tenant_id,dashboard_id,preset_id,x,y,w,h,thresholds,type,content) "
        "VALUES(%s,%s,%s,%s,%s,2,3,2,%s,%s,%s)"
    )
    with psycopg.connect(migration_db) as conn:
        # Existing panels are unchanged and satisfy the widened checks.
        assert conn.execute(
            "SELECT id,type FROM dashboard_panels WHERE dashboard_id=%s ORDER BY x", (board,)
        ).fetchall() == [(count, "count"), (html, "html"), (table, "table"), (ticket, "servicenow")]
        for x, status in ((0, "open"), (3, "investigating"), (6, "both")):
            conn.execute(
                insert,
                (uuid4(), tenant, board, preset, x, '[{"lower_bound":"1","color":"red"}]', "incident_count",
                 json.dumps({"incident_status": status})),
            )
        # A link (REV-66) may sit beside the status.
        conn.execute(
            insert,
            (uuid4(), tenant, board, preset, 9, "[]", "incident_count",
             json.dumps({"incident_status": "both", "link": {"url": "https://example.com", "label": None}})),
        )
        for preset_id, content in (
            (None, {"incident_status": "both"}),
            (preset, {}),
            (preset, {"incident_status": "resolved"}),
            (preset, {"incident_status": "Open"}),
            (preset, {"incident_status": None}),
            (preset, {"incident_status": ["open"]}),
        ):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(insert, (uuid4(), tenant, board, preset_id, 9, "[]", "incident_count", json.dumps(content)))
        # The preset reference is enforced like a count panel's.
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute(
                insert,
                (uuid4(), tenant, board, uuid4(), 9, "[]", "incident_count", json.dumps({"incident_status": "open"})),
            )
        # Thresholds stay limited to count, servicenow and incident count panels; Grafana
        # panels (REV-68) still hold none.
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute(
                insert,
                (uuid4(), tenant, board, preset, 9, '[{"lower_bound":"1","color":"red"}]', "table", json.dumps({"rows": 5})),
            )

ACL_SNAPSHOT = """
SELECT 'table', c.oid::regclass::text, a.grantee::regrole::text, a.privilege_type
FROM pg_class c, aclexplode(c.relacl) a WHERE c.relacl IS NOT NULL
UNION ALL
SELECT 'function', p.oid::regprocedure::text, a.grantee::regrole::text, a.privilege_type
FROM pg_proc p, aclexplode(p.proacl) a
WHERE p.proacl IS NOT NULL AND p.pronamespace = 'public'::regnamespace
UNION ALL
SELECT 'policy', tablename || '.' || policyname, roles::text, coalesce(qual, '')
FROM pg_policies
"""


def test_keep_rename_moves_roles_privileges_and_tenant_setting(migration_db):
    """Requirements: REV-67; repository layout, Ownership (renamed database identities).

    A second database in the same cluster re-creates the appchi_* roles through
    the unchanged 0001; 0066 must move that database to keep_* as well.
    """
    second = migration_db.replace("keep_migration_test_", "keep_migration_peer_")
    admin = os.environ["KEEP_MIGRATION_TEST_ADMIN_URL"]
    peer = conninfo_to_dict(second)["dbname"]
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(peer)))
    try:
        snapshots = []
        for dsn in (migration_db, second):
            migrate(dsn)
            with psycopg.connect(dsn) as conn:
                assert conn.execute(
                    "SELECT rolname FROM pg_roles WHERE rolname LIKE 'appchi%'"
                ).fetchall() == []
                assert {
                    row[0]
                    for row in conn.execute(
                        "SELECT rolname FROM pg_roles WHERE rolname IN "
                        "('keep_api','keep_worker','keep_recovery')"
                    )
                } == {"keep_api", "keep_worker", "keep_recovery"}
                assert conn.execute(
                    "SELECT count(*) FROM pg_policies WHERE roles::text LIKE '%appchi%' "
                    "OR coalesce(qual,'') || coalesce(with_check,'') LIKE '%appchi%'"
                ).fetchone() == (0,)
                assert conn.execute(
                    "SELECT count(*) FROM pg_policies WHERE qual LIKE '%keep.tenant_id%'"
                ).fetchone()[0] > 0
                assert conn.execute(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conname = 'visibility_inputs_sampling_algorithm_check'"
                ).fetchone()[0] == (
                    "CHECK ((sampling_algorithm = 'keep-visibility-sample-v1'::text))"
                )
                snapshots.append(sorted(conn.execute(ACL_SNAPSHOT).fetchall()))
        assert snapshots[0] == snapshots[1]
        assert not any("appchi" in " ".join(row) for row in snapshots[0])
        assert_head_and_privileges(second)
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(peer)))


def test_incident_ticket_columns_keep_incidents_and_check_links(migration_db):
    """Requirements: REV-70; incident operations 15 and 18; system completion 15."""
    legacy_install(migration_db, "0068")
    tenant, incident, cycle, person = uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(migration_db) as conn:
        conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific','Tickets','tickets')", (tenant,))
        conn.execute(
            "INSERT INTO principals(id,directory_source,object_id,kind,display_name,eligible) "
            "VALUES(%s,'test','dana','user','Dana Levi',true)",
            (person,),
        )
        conn.execute("INSERT INTO incident_identities(id,tenant_id) VALUES(%s,%s)", (incident, tenant))
        conn.execute(
            "INSERT INTO incidents(id,tenant_id,title,description,severity,status,origin,cycle_id,created_at,updated_at,last_activity) "
            "VALUES(%s,%s,'Checkout slow','','critical','open','manual',%s,now(),now(),now())",
            (incident, tenant, cycle),
        )
    migrate(migration_db)
    url = "https://acme.service-now.com/nav_to.do?uri=incident.do%3Fsysparm_query%3Dnumber%3DINC0041235"
    update = (
        "UPDATE incidents SET ticket_url=%s,ticket_number=%s,ticket_linked_at=%s,ticket_linked_by=%s "
        "WHERE id=%s"
    )
    with psycopg.connect(migration_db) as conn:
        # An existing incident has no ticket and keeps its revision.
        assert conn.execute(
            "SELECT ticket_url,ticket_number,ticket_linked_at,ticket_linked_by,revision FROM incidents WHERE id=%s",
            (incident,),
        ).fetchone() == (None, None, None, None, 1)
        for number in ("INC0041235", None, "RITM0001234", "AB1234", "ABCDEFGH123456789012"):
            with conn.transaction(force_rollback=True):
                conn.execute(update, (url, number, "2026-11-10T14:22:00Z", person, incident))
        with conn.transaction(force_rollback=True):
            conn.execute(update, ("h" * 2048, None, "2026-11-10T14:22:00Z", person, incident))
        for values in (
            ("", None, "2026-11-10T14:22:00Z", person),
            ("h" * 2049, None, "2026-11-10T14:22:00Z", person),
            (url, "inc0041235", "2026-11-10T14:22:00Z", person),
            (url, "INC 0041235", "2026-11-10T14:22:00Z", person),
            (url, "0041235", "2026-11-10T14:22:00Z", person),
            (url, "INC123", "2026-11-10T14:22:00Z", person),
            (None, "INC0041235", None, None),
            (url, None, None, person),
            (url, None, "2026-11-10T14:22:00Z", None),
            (None, None, "2026-11-10T14:22:00Z", None),
            (None, None, None, person),
        ):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(update, (*values, incident))
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute(update, (url, None, "2026-11-10T14:22:00Z", uuid4(), incident))
        # The API role reads and writes the new columns under the tenant's policy.
        conn.execute("SET LOCAL ROLE keep_api")
        conn.execute("SELECT set_config('keep.tenant_id',%s,true)", (str(tenant),))
        conn.execute(update, (url, "INC0041235", "2026-11-10T14:22:00Z", person, incident))
        assert conn.execute(
            "SELECT ticket_number FROM incidents WHERE id=%s", (incident,)
        ).fetchone() == ("INC0041235",)
    assert_head_and_privileges(migration_db)


def test_password_login_drops_oidc_state_and_lets_the_api_save_picks(migration_db):
    """Requirements: REV-73; plan A15."""
    legacy_install(migration_db, "0069")
    person, team = uuid4(), uuid4()
    with psycopg.connect(migration_db) as conn:
        for principal, object_id, kind in ((person, "dana", "user"), (team, "keep-developers", "team")):
            conn.execute(
                "INSERT INTO principals(id,directory_source,object_id,kind,display_name,eligible) "
                "VALUES(%s,'adapi',%s,%s,%s,true)",
                (principal, object_id, kind, object_id),
            )
        conn.execute("INSERT INTO oidc_bindings VALUES('https://idp','sub-1',%s)", (person,))
        conn.execute(
            "INSERT INTO auth_sessions(handle_hash,principal_id,issuer,subject,provider_sid,tokens,"
            "csrf_hash,csrf_cipher,auth_time,activity_at,absolute_at,deployment_epoch) "
            "VALUES('\\x01',%s,'https://idp','sub-1','sid-1','\\x02','\\x03','\\x04',now(),now(),"
            "now()+interval '8 hours','epoch-1')",
            (person,),
        )
        conn.execute(
            "INSERT INTO directory_verification_requests(source,object_id) VALUES('keycloak-local','old')"
        )
    migrate(migration_db)
    with psycopg.connect(migration_db) as conn:
        # The OpenID Connect tables, columns and provider index are gone; sessions survive.
        assert conn.execute(
            "SELECT to_regclass('oidc_bindings'),to_regclass('login_transactions'),"
            "to_regclass('logout_fences'),to_regclass('auth_session_sid')"
        ).fetchone() == (None, None, None, None)
        assert [
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name='auth_sessions' ORDER BY column_name"
            ).fetchall()
        ] == [
            "absolute_at", "auth_time", "csrf_cipher", "csrf_hash", "deployment_epoch",
            "handle_hash", "last_tenant_id", "principal_id", "revoked_at",
        ]
        assert conn.execute(
            "SELECT principal_id,deployment_epoch FROM auth_sessions WHERE handle_hash='\\x01'"
        ).fetchone() == (person, "epoch-1")
        # Old pending rows have no kind and are removed; one row per source and object.
        assert conn.execute("SELECT count(*) FROM directory_verification_requests").fetchone() == (0,)
        columns = dict(
            (name, (nullable, data_type))
            for name, nullable, data_type in conn.execute(
                "SELECT column_name,is_nullable,data_type FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name='directory_verification_requests'"
            ).fetchall()
        )
        assert columns == {
            "source": ("NO", "text"),
            "object_id": ("NO", "text"),
            "requested_at": ("NO", "timestamp with time zone"),
            "kind": ("NO", "text"),
            "lease_owner": ("YES", "uuid"),
            "lease_until": ("YES", "timestamp with time zone"),
            "last_failure": ("YES", "text"),
            "updated_at": ("NO", "timestamp with time zone"),
        }
        insert = (
            "INSERT INTO directory_verification_requests(source,object_id,kind,last_failure) "
            "VALUES('adapi',%s,%s,%s)"
        )
        failures = (
            None, "directory_unavailable", "directory_group_too_large",
            "directory_verification_deadline", "directory_busy",
        )
        for number, failure in enumerate(failures):
            with conn.transaction(force_rollback=True):
                conn.execute(insert, (f"team-{number}", "team", failure))
        for values in (("x", "group", None), ("x", "user", "directory_verification_incomplete")):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(insert, values)
        with pytest.raises(psycopg.errors.NotNullViolation), conn.transaction():
            conn.execute(insert, ("x", None, None))
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute(insert, ("dana", "user", None))
            conn.execute(insert, ("dana", "user", None))
        for table, privileges in (
            ("directory_verification_requests", ("SELECT", "INSERT", "UPDATE", "DELETE")),
            ("directory_edges", ("SELECT", "INSERT", "UPDATE", "DELETE")),
            ("directory_root_checkpoints", ("SELECT", "INSERT", "UPDATE", "DELETE")),
        ):
            for privilege in privileges:
                assert conn.execute(
                    "SELECT has_table_privilege('keep_api',%s,%s)", (table, privilege)
                ).fetchone() == (True,), (table, privilege)
            assert conn.execute(
                "SELECT has_table_privilege('keep_api',%s,'TRUNCATE')", (table,)
            ).fetchone() == (False,)
        assert conn.execute(
            "SELECT has_sequence_privilege('keep_api','directory_generation_seq','USAGE')"
        ).fetchone() == (True,)
        assert conn.execute(
            "SELECT has_table_privilege('keep_recovery','auth_sessions','SELECT,UPDATE')"
        ).fetchone() == (True,)
        # The API role claims a pending save and publishes edges, a checkpoint and a generation.
        conn.execute("SET LOCAL ROLE keep_api")
        conn.execute(insert, ("keep-developers", "team", None))
        assert conn.execute(
            "UPDATE directory_verification_requests SET lease_owner=%s,"
            "lease_until=clock_timestamp()+interval '120 seconds',updated_at=clock_timestamp() "
            "WHERE source='adapi' AND object_id='keep-developers' "
            "AND (lease_until IS NULL OR lease_until<clock_timestamp()) RETURNING kind",
            (uuid4(),),
        ).fetchall() == [("team",)]
        generation = conn.execute("SELECT nextval('directory_generation_seq')").fetchone()[0]
        conn.execute("INSERT INTO directory_edges VALUES(%s,%s)", (team, person))
        conn.execute(
            "INSERT INTO directory_root_checkpoints VALUES(%s,%s,clock_timestamp(),'digest') "
            "ON CONFLICT(root_id) DO UPDATE SET generation=EXCLUDED.generation",
            (team, generation),
        )
        conn.execute("DELETE FROM directory_edges WHERE parent_id=%s", (team,))
        conn.execute("DELETE FROM directory_verification_requests WHERE object_id='keep-developers'")
    assert_head_and_privileges(migration_db)


def test_v1_native_fields_add_object_and_widen_severity(migration_db):
    """Requirements: REV-77; alert operations 3 and 4 (v1 stored as sent)."""
    legacy_install(migration_db, "0070")
    migrate(migration_db)
    with psycopg.connect(migration_db) as conn:
        columns = dict(
            (name, (nullable, data_type))
            for name, nullable, data_type in conn.execute(
                "SELECT column_name,is_nullable,data_type FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name='alerts' "
                "AND column_name IN ('object','component')"
            ).fetchall()
        )
        assert columns == {"object": ("YES", "text"), "component": ("YES", "text")}
        (check,) = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid='alerts'::regclass AND conname='alerts_severity_check'"
        ).fetchone()
        for value in ("critical", "high", "error", "major", "warning", "clear"):
            assert f"'{value}'" in check
        assert "medium" not in check
        # The only severity CHECK on alerts is the widened one.
        assert conn.execute(
            "SELECT count(*) FROM pg_constraint WHERE conrelid='alerts'::regclass "
            "AND contype='c' AND pg_get_constraintdef(oid) LIKE '%severity%'"
        ).fetchone() == (1,)
        # Table-level grants cover the new column for both service roles.
        for role in ("keep_api", "keep_worker"):
            for privilege in ("SELECT", "INSERT", "UPDATE"):
                assert conn.execute(
                    "SELECT has_column_privilege(%s,'alerts','object',%s)", (role, privilege)
                ).fetchone() == (True,), (role, privilege)
    assert_head_and_privileges(migration_db)


def test_alert_environment_is_nullable_and_holds_only_non_production_values(migration_db):
    """Requirements: REV-85; alert operations 1 and 5 (production is stored as NULL)."""
    legacy_install(migration_db, "0074")
    migrate(migration_db)
    with psycopg.connect(migration_db) as conn:
        assert conn.execute(
            "SELECT is_nullable,data_type,column_default FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='alerts' AND column_name='environment'"
        ).fetchone() == ("YES", "text", None)
        (check,) = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid='alerts'::regclass AND conname='alerts_environment_check'"
        ).fetchone()
        for value in ("integration", "stage", "development", "test"):
            assert f"'{value}'" in check
        assert "production" not in check
        # No index: the field is filtered through Elasticsearch, not PostgreSQL.
        assert conn.execute(
            "SELECT count(*) FROM pg_indexes WHERE tablename='alerts' "
            "AND indexdef LIKE '%environment%'"
        ).fetchone() == (0,)
        for role in ("keep_api", "keep_worker"):
            for privilege in ("SELECT", "INSERT", "UPDATE"):
                assert conn.execute(
                    "SELECT has_column_privilege(%s,'alerts','environment',%s)", (role, privilege)
                ).fetchone() == (True,), (role, privilege)
    assert_head_and_privileges(migration_db)


def test_configuration_delete_committed_state_has_no_evidence(migration_db):
    """Requirements: REV-87; presets 13; dashboards 13 (delete without recovery evidence)."""
    legacy_install(migration_db, "0075")
    columns = (
        "INSERT INTO configuration_delete_jobs(id,tenant_id,resource_kind,resource_id,scope,"
        "command_id,fingerprint,expected_revision,actor_id,actor_label,intent_id,final_id,"
        "cancel_id,digest,state) VALUES(%s,%s,'preset',%s,%s,%s,'\\x00',1,%s,'Editor',%s,%s,%s,%s,%s)"
    )

    def job(conn, tenant, state, evidence=True):
        ids = (uuid4(), uuid4(), uuid4(), "0" * 64) if evidence else (None, None, None, None)
        conn.execute(
            columns,
            (uuid4(), tenant, uuid4(), "scope", uuid4(), uuid4(), *ids, state),
        )

    with psycopg.connect(migration_db) as conn:
        (tenant,) = conn.execute("SELECT id FROM tenants WHERE kind='global'").fetchone()
        job(conn, tenant, "final_protected")
    migrate(migration_db)
    with psycopg.connect(migration_db) as conn:
        # The protected row from before stays valid; a committed one needs no evidence.
        job(conn, tenant, "committed", evidence=False)
        assert conn.execute(
            "SELECT state FROM configuration_delete_jobs ORDER BY state"
        ).fetchall() == [("committed",), ("final_protected",)]
    refused = (
        ("committed", True),  # a committed row never carries evidence
        ("prepared", False),  # a protected row always does
        ("unknown", True),
    )
    for state, evidence in refused:
        with psycopg.connect(migration_db) as conn, pytest.raises(psycopg.errors.CheckViolation):
            job(conn, tenant, state, evidence)
    assert_head_and_privileges(migration_db)


ASSISTANT_TABLES = ("assistant_chats", "assistant_messages", "assistant_proposals")
VIA_TABLES = ("configuration_activity", "maintenance_revisions", "correlation_rule_revisions")


def assistant_chat(conn, tenant, person, at):
    """One chat last active at ``at``: a question, a reply and the reply's proposal."""
    chat, question, reply = uuid4(), uuid4(), uuid4()
    conn.execute(
        "INSERT INTO assistant_chats(id,tenant_id,principal_id,title,created_at,updated_at) "
        "VALUES(%s,%s,%s,'Firing checkout alerts',%s,%s)",
        (chat, tenant, person, at - timedelta(minutes=5), at),
    )
    conn.execute(
        "INSERT INTO assistant_messages(id,tenant_id,chat_id,seq,role,body,command_id,created_at) "
        "VALUES(%s,%s,%s,0,'user',%s,%s,%s),(%s,%s,%s,1,'assistant',%s,NULL,%s)",
        (
            question, tenant, chat, json.dumps({"text": "Assign the firing alerts to me"}), uuid4(), at,
            reply, tenant, chat, json.dumps({"blocks": []}), at,
        ),
    )
    conn.execute(
        "INSERT INTO assistant_proposals(id,tenant_id,chat_id,message_id,principal_id,state,title,"
        "items,created_at,expires_at) VALUES(%s,%s,%s,%s,%s,'pending','Assign 4 alerts to you',%s,%s,%s)",
        (uuid4(), tenant, chat, reply, person, json.dumps([]), at, at + timedelta(hours=1)),
    )
    return chat, reply


def test_keep_assistant_chats_are_private_to_the_api_and_retained_by_the_team(migration_db):
    """Requirements: REV-79; assistant 8 and 9; system completion 19 and 21; plan A2 and A16."""
    legacy_install(migration_db, "0071")
    tenant, other, person, window, rule = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(migration_db) as conn:
        for key, name in ((tenant, "assistant"), (other, "other")):
            conn.execute(
                "INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific',%s,%s)", (key, name, name)
            )
        conn.execute(
            "INSERT INTO principals(id,directory_source,object_id,kind,display_name,eligible) "
            "VALUES(%s,'adapi','dana','user','Dana Levi',true)",
            (person,),
        )
        # History written before 0072; it keeps a NULL via.
        conn.execute(
            "INSERT INTO configuration_activity(id,tenant_id,resource_kind,resource_id,revision,kind,"
            "command_id,actor_id,actor_label,after_revision,recorded_at) "
            "VALUES(%s,%s,'preset',%s,1,'created',%s,%s,'Dana Levi',1,now())",
            (uuid4(), tenant, uuid4(), uuid4(), person),
        )
        conn.execute("INSERT INTO maintenance_identities(id,tenant_id) VALUES(%s,%s)", (window, tenant))
        conn.execute(
            "INSERT INTO maintenance_revisions(tenant_id,window_id,revision,snapshot,action,recorded_at,"
            "actor_id,actor_label) VALUES(%s,%s,1,'{}','created',now(),%s,'Dana Levi')",
            (tenant, window, person),
        )
        conn.execute("INSERT INTO correlation_rule_identities(id,tenant_id) VALUES(%s,%s)", (rule, tenant))
        conn.execute(
            "INSERT INTO correlation_rule_revisions(tenant_id,rule_id,revision,snapshot,action,"
            "changed_fields,command_id,recorded_at,actor_id,actor_label) "
            "VALUES(%s,%s,1,'{}','created','[]',%s,now(),%s,'Dana Levi')",
            (tenant, rule, uuid4(), person),
        )
    migrate(migration_db)
    with psycopg.connect(migration_db) as conn:
        assert conn.execute(
            "SELECT rolcanlogin FROM pg_roles WHERE rolname='keep_assistant_retention'"
        ).fetchone() == (False,)
        for table in ASSISTANT_TABLES:
            assert conn.execute(
                "SELECT relrowsecurity,relforcerowsecurity FROM pg_class WHERE oid=%s::regclass",
                (table,),
            ).fetchone() == (True, True), table
            policies = {
                row[0]: row[1:]
                for row in conn.execute(
                    "SELECT policyname,cmd,array_to_string(roles,','),qual,with_check FROM pg_policies "
                    "WHERE schemaname='public' AND tablename=%s",
                    (table,),
                )
            }
            assert set(policies) == {
                "tenant_scope", "retention_scope_select", "retention_scope_delete",
                "review_scope_select",
            }, table
            command, roles, qual, check = policies["tenant_scope"]
            assert (command, roles) == ("ALL", "keep_api"), table
            assert "current_setting('keep.tenant_id'" in qual, table
            assert "current_setting('keep.tenant_id'" in check, table
            assert policies["retention_scope_select"] == (
                "SELECT", "keep_assistant_retention", "true", None,
            ), table
            assert policies["retention_scope_delete"] == (
                "DELETE", "keep_assistant_retention", "true", None,
            ), table
            # Since 0073 the review service reads every tenant's chats (REV-82).
            assert policies["review_scope_select"] == (
                "SELECT", "keep_assistant_review", "true", None,
            ), table
            # Exactly these grants; nothing for the workers, recovery or PUBLIC.
            assert {
                tuple(row)
                for row in conn.execute(
                    "SELECT a.grantee::regrole::text,a.privilege_type "
                    "FROM pg_class c, aclexplode(c.relacl) a "
                    "WHERE c.oid=%s::regclass AND a.grantee<>c.relowner",
                    (table,),
                )
            } == {
                ("keep_api", "SELECT"),
                ("keep_api", "INSERT"),
                ("keep_api", "UPDATE"),
                ("keep_api", "DELETE"),
                ("keep_assistant_retention", "SELECT"),
                ("keep_assistant_retention", "DELETE"),
                ("keep_assistant_review", "SELECT"),
            }, table
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                assert conn.execute(
                    "SELECT has_table_privilege('keep_worker',%s,%s)", (table, privilege)
                ).fetchone() == (False,), (table, privilege)
        # The marker columns: nullable, existing rows NULL, only 'assistant' accepted.
        for table in VIA_TABLES:
            name = sql.Identifier(table)
            assert conn.execute(
                "SELECT is_nullable,data_type FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name=%s AND column_name='via'",
                (table,),
            ).fetchone() == ("YES", "text"), table
            assert conn.execute(sql.SQL("SELECT array_agg(via) FROM {}").format(name)).fetchone() == (
                [None],
            ), table
            with conn.transaction(force_rollback=True):
                conn.execute(sql.SQL("UPDATE {} SET via='assistant'").format(name))
            for value in ("Assistant", "", "api"):
                with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                    conn.execute(sql.SQL("UPDATE {} SET via=%s").format(name), (value,))
            for privilege in ("SELECT", "INSERT", "UPDATE"):
                assert conn.execute(
                    "SELECT has_column_privilege('keep_api',%s,'via',%s)", (table, privilege)
                ).fetchone() == (True,), (table, privilege)
    with psycopg.connect(migration_db) as conn:
        conn.execute("SET LOCAL ROLE keep_worker")
        for table in ASSISTANT_TABLES:
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
    now = datetime.now(UTC)
    with psycopg.connect(migration_db) as conn:
        old, old_reply = assistant_chat(conn, tenant, person, now - timedelta(days=31))
        recent, recent_reply = assistant_chat(conn, tenant, person, now - timedelta(days=1))
        assistant_chat(conn, other, person, now - timedelta(days=45))
        foreign_recent, _ = assistant_chat(conn, other, person, now - timedelta(hours=1))
        insert_chat = (
            "INSERT INTO assistant_chats(id,tenant_id,principal_id,title,created_at,updated_at) "
            "VALUES(%s,%s,%s,'New chat',%s,%s)"
        )
        insert_message = (
            "INSERT INTO assistant_messages(id,tenant_id,chat_id,seq,role,body,created_at) "
            "VALUES(%s,%s,%s,%s,%s,%s,now())"
        )
        insert_proposal = (
            "INSERT INTO assistant_proposals(id,tenant_id,chat_id,message_id,principal_id,state,title,"
            "items,created_at,expires_at) VALUES(%s,%s,%s,%s,%s,%s,'Assign',%s,%s,%s)"
        )
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute(insert_chat, (uuid4(), tenant, uuid4(), now, now))
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute(insert_chat, (uuid4(), tenant, person, now, now - timedelta(seconds=1)))
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute(insert_message, (uuid4(), tenant, recent, 0, "user", "{}"))
        for seq, role, body in ((5, "system", "{}"), (5, "user", "[]"), (-1, "user", "{}")):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(insert_message, (uuid4(), tenant, recent, seq, role, body))
        # A message belongs to a chat of its own tenant.
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute(insert_message, (uuid4(), other, recent, 5, "user", "{}"))
        # A proposal's message is in the proposal's own chat.
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute(
                insert_proposal,
                (uuid4(), tenant, recent, old_reply, person, "pending", "[]", now, now + timedelta(hours=1)),
            )
        for state, expires in (("approved", now + timedelta(hours=1)), ("pending", now)):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(
                    insert_proposal, (uuid4(), tenant, recent, recent_reply, person, state, "[]", now, expires)
                )
        for state in ("pending", "approving", "applied", "partial", "not_applied", "cancelled", "expired"):
            with conn.transaction(force_rollback=True):
                conn.execute(
                    insert_proposal,
                    (uuid4(), tenant, recent, recent_reply, person, state, "[]", now, now + timedelta(hours=1)),
                )
    with psycopg.connect(migration_db) as conn:
        # The Product API sees only the tenant its transaction names.
        conn.execute("SET LOCAL ROLE keep_api")
        for table in ASSISTANT_TABLES:
            assert conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone() == (0,), table
        conn.execute("SELECT set_config('keep.tenant_id',%s,true)", (str(tenant),))
        assert {row[0] for row in conn.execute("SELECT id FROM assistant_chats")} == {old, recent}
        for table in ("assistant_messages", "assistant_proposals"):
            assert {
                row[0]
                for row in conn.execute(
                    sql.SQL("SELECT DISTINCT chat_id FROM {}").format(sql.Identifier(table))
                )
            } == {old, recent}, table
        assert conn.execute(
            "UPDATE assistant_chats SET title='Taken' WHERE id=%s", (foreign_recent,)
        ).rowcount == 0
        assert conn.execute("DELETE FROM assistant_chats WHERE id=%s", (foreign_recent,)).rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute(insert_chat, (uuid4(), other, person, now, now))
        with conn.transaction(force_rollback=True):
            assistant_chat(conn, tenant, person, now)
    with psycopg.connect(migration_db) as conn:
        # The team's retention login reads and deletes chats, nothing else.
        conn.execute("SET LOCAL ROLE keep_assistant_retention")
        for statement, params in (
            ("UPDATE assistant_chats SET title='Kept'", ()),
            (insert_chat, (uuid4(), tenant, person, now, now)),
            ("TRUNCATE assistant_chats", ()),
            ("SELECT count(*) FROM alerts", ()),
            ("SELECT count(*) FROM incident_activity", ()),
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(statement, params)
        # The runbook statement, across every tenant; messages and proposals follow.
        assert conn.execute(
            "DELETE FROM assistant_chats WHERE updated_at < now() - interval '30 days'"
        ).rowcount == 2
    with psycopg.connect(migration_db) as conn:
        assert {row[0] for row in conn.execute("SELECT id FROM assistant_chats")} == {
            recent, foreign_recent,
        }
        for table in ("assistant_messages", "assistant_proposals"):
            assert {
                row[0]
                for row in conn.execute(
                    sql.SQL("SELECT DISTINCT chat_id FROM {}").format(sql.Identifier(table))
                )
            } == {recent, foreign_recent}, table
        # Retention never touches the history approved changes wrote.
        for table in VIA_TABLES:
            assert conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone() == (1,), table
    assert_head_and_privileges(migration_db)


def table_access(conn, table):
    """Every grant on a table, column grants as ``PRIVILEGE(column)``, without its owner's."""
    return {
        tuple(row)
        for row in conn.execute(
            "SELECT a.grantee::regrole::text,a.privilege_type FROM pg_class c, aclexplode(c.relacl) a "
            "WHERE c.oid=%(table)s::regclass AND a.grantee<>c.relowner "
            "UNION ALL SELECT a.grantee::regrole::text,a.privilege_type||'('||t.attname||')' "
            "FROM pg_attribute t, aclexplode(t.attacl) a WHERE t.attrelid=%(table)s::regclass",
            {"table": table},
        )
    }


def every(role, *privileges):
    return {(role, privilege) for privilege in privileges}


def test_assistant_review_reads_every_chat_and_writes_only_what_it_found(migration_db):
    """Requirements: REV-82; assistant 13 to 15; system completion 19 and 21; plan A1."""
    legacy_install(migration_db, "0072")
    api, review = "keep_api", "keep_assistant_review"
    tenant, other, person, colleague = uuid4(), uuid4(), uuid4(), uuid4()
    now = datetime.now(UTC)
    with psycopg.connect(migration_db) as conn:
        for key, name in ((tenant, "assistant"), (other, "other")):
            conn.execute(
                "INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific',%s,%s)", (key, name, name)
            )
        for key, name in ((person, "Dana Levi"), (colleague, "Roni Katz")):
            conn.execute(
                "INSERT INTO principals(id,directory_source,object_id,kind,display_name,eligible) "
                "VALUES(%s,'adapi',%s,'user',%s,true)",
                (key, name, name),
            )
        first, _ = assistant_chat(conn, tenant, person, now)
        second, _ = assistant_chat(conn, other, colleague, now)
    before = legacy_rows(migration_db)
    migrate(migration_db)
    assert legacy_rows(migration_db) == before
    scoped = {
        "assistant_memory": {"tenant_scope", "review_scope_select", "review_scope_insert",
                             "review_scope_update", "review_scope_delete"},
        "assistant_memory_resets": {"tenant_scope", "review_scope_select"},
        "assistant_chat_reviews": {"review_scope"},
    }
    with psycopg.connect(migration_db) as conn:
        assert conn.execute(
            "SELECT rolcanlogin,rolsuper,rolbypassrls FROM pg_roles WHERE rolname=%s", (review,)
        ).fetchone() == (False, False, False)
        for table, names in scoped.items():
            assert conn.execute(
                "SELECT relrowsecurity,relforcerowsecurity FROM pg_class WHERE oid=%s::regclass", (table,)
            ).fetchone() == (True, True), table
            assert {
                row[0] for row in conn.execute("SELECT policyname FROM pg_policies WHERE tablename=%s", (table,))
            } == names, table
        # Exactly these grants; nothing for the workers, recovery, retention or PUBLIC.
        everything = ("SELECT", "INSERT", "UPDATE", "DELETE")
        for table, grants in {
            "assistant_memory": every(api, *everything) | every(review, *everything),
            "assistant_memory_resets": every(api, "SELECT", "INSERT", "UPDATE") | every(review, "SELECT"),
            "assistant_chat_reviews": every(review, "SELECT", "INSERT", "UPDATE"),
            "assistant_review_control": every(api, "SELECT") | every(review, "SELECT", "UPDATE"),
            "assistant_problems": every(
                api, "SELECT", "UPDATE(state)", "UPDATE(came_back)", "UPDATE(fixed_at)", "UPDATE(revision)"
            ) | every(review, "SELECT", "INSERT", "UPDATE(state)", "UPDATE(came_back)", "UPDATE(revision)"),
            "assistant_problem_sightings": every(api, "SELECT") | every(review, "SELECT", "INSERT"),
            "assistant_problem_changes": every(api, "SELECT", "INSERT") | every(review, "SELECT", "INSERT"),
        }.items():
            assert table_access(conn, table) == grants, table
        # Outside its own tables the role reads the chats, the names and the restore guard.
        assert {
            tuple(row)
            for row in conn.execute(
                "SELECT c.relname,a.privilege_type FROM pg_class c, aclexplode(c.relacl) a "
                "WHERE a.grantee=%(role)s::regrole AND c.relname NOT LIKE 'assistant%%' "
                "UNION ALL SELECT c.relname,a.privilege_type||'('||t.attname||')' FROM pg_attribute t "
                "JOIN pg_class c ON c.oid=t.attrelid, aclexplode(t.attacl) a "
                "WHERE a.grantee=%(role)s::regrole AND c.relname NOT LIKE 'assistant%%'",
                {"role": review},
            )
        } == {
            ("restore_control", "SELECT"),
            ("tenants", "SELECT(id)"), ("tenants", "SELECT(name)"),
            ("principals", "SELECT(id)"), ("principals", "SELECT(display_name)"),
        }
    memory = (
        "INSERT INTO assistant_memory(id,tenant_id,principal_id,area,key,value,source,state,"
        "last_used_at,created_at,updated_at) VALUES(%s,%s,%s,'words',%s,%s,%s,%s,now(),now(),now())"
    )
    value = json.dumps({"term": "prod", "meaning": "the payments namespaces"})
    with psycopg.connect(migration_db) as conn:
        # The Product API: its own tenant's memory, and no way to another tenant's.
        conn.execute("SET LOCAL ROLE keep_api")
        conn.execute("SELECT set_config('keep.tenant_id',%s,true)", (str(tenant),))
        conn.execute(memory, (uuid4(), tenant, person, "prod", value, "told", "active"))
        conn.execute(memory, (uuid4(), tenant, person, "mine", None, "learned", "forgotten"))
        conn.execute("INSERT INTO assistant_memory_resets VALUES(%s,%s,now())", (tenant, person))
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute(memory, (uuid4(), other, person, "prod", value, "told", "active"))
        # A forgotten item keeps no value, and a known one always has it.
        for empty in ((None, "active"), (value, "forgotten")):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(memory, (uuid4(), tenant, person, "apps", empty[0], "told", empty[1]))
        assert {row[0] for row in conn.execute("SELECT id FROM assistant_chats")} == {first}
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute("SELECT count(*) FROM assistant_chat_reviews")
    with psycopg.connect(migration_db) as conn:
        conn.execute("SET LOCAL ROLE keep_api")
        conn.execute("SELECT set_config('keep.tenant_id',%s,true)", (str(other),))
        for table in ("assistant_memory", "assistant_memory_resets"):
            assert conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone() == (0,), table
    with psycopg.connect(migration_db) as conn:
        conn.execute("SET LOCAL ROLE keep_assistant_review")
        # Every tenant's chats, without naming a tenant, and no way to change them.
        assert {row[0] for row in conn.execute("SELECT id FROM assistant_chats")} == {first, second}
        assert conn.execute("SELECT count(*) FROM assistant_messages").fetchone() == (4,)
        assert conn.execute("SELECT count(*) FROM assistant_proposals").fetchone() == (2,)
        for statement in (
            "UPDATE assistant_chats SET title='Seen'",
            "DELETE FROM assistant_chats",
            "UPDATE assistant_messages SET body='{}'",
            "DELETE FROM assistant_messages",
            "UPDATE assistant_proposals SET state='cancelled'",
            "DELETE FROM assistant_proposals",
            "UPDATE assistant_memory_resets SET cleared_at=now()",
            "UPDATE assistant_problems SET wrong='x'",
            "DELETE FROM assistant_problems",
            "DELETE FROM assistant_problem_sightings",
            "SELECT count(*) FROM alerts",
            "SELECT object_id FROM principals",
            "SELECT count(*) FROM auth_sessions",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(statement)
        # It writes what it learned; told and forgotten items are out of its reach.
        conn.execute(memory, (uuid4(), other, colleague, "prod", value, "learned", "active"))
        for source, state, content in (("told", "active", value), ("learned", "forgotten", None)):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(memory, (uuid4(), other, colleague, "apps", content, source, state))
        assert conn.execute("UPDATE assistant_memory SET revision=revision+1").rowcount == 1
        assert conn.execute("DELETE FROM assistant_memory").rowcount == 1
        assert conn.execute("SELECT count(*) FROM assistant_memory").fetchone() == (2,)
        conn.execute(
            "INSERT INTO assistant_chat_reviews(chat_id,tenant_id,reviewed_seq) VALUES(%s,%s,1)", (first, tenant)
        )
        conn.execute("UPDATE assistant_review_control SET heartbeat_at=now()")
        number = conn.execute(
            "INSERT INTO assistant_problems(type,wrong,needs_fixing,example,created_at) "
            "VALUES('wrong_answer','Wrong count','Count once','Alex asked',now()) RETURNING number"
        ).fetchone()[0]
        sighting = "INSERT INTO assistant_problem_sightings VALUES(%s,%s,%s,now())"
        message = uuid4()
        conn.execute(sighting, (number, message, person))
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute(sighting, (number, message, person))
    with psycopg.connect(migration_db) as conn:
        # The Product API changes a problem's state, never its text.
        conn.execute("SET LOCAL ROLE keep_api")
        conn.execute("UPDATE assistant_problems SET state='fixed',fixed_at=now(),revision=revision+1")
        conn.execute(
            "INSERT INTO assistant_problem_changes(problem_number,state,principal_id,changed_at) "
            "VALUES(%s,'fixed',%s,now())",
            (number, person),
        )
        assert conn.execute("SELECT heartbeat_at IS NOT NULL FROM assistant_review_control").fetchone() == (True,)
        for statement in (
            "UPDATE assistant_problems SET wrong='x'",
            "UPDATE assistant_review_control SET heartbeat_at=now()",
            "DELETE FROM assistant_problems",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(statement)
    with psycopg.connect(migration_db) as conn:
        # Retention deletes the chat's review mark with it and nothing else of REV-82.
        conn.execute("SET LOCAL ROLE keep_assistant_retention")
        conn.execute("DELETE FROM assistant_chats WHERE id=%s", (first,))
    with psycopg.connect(migration_db) as conn:
        assert conn.execute(
            "SELECT (SELECT count(*) FROM assistant_chat_reviews),(SELECT count(*) FROM assistant_memory),"
            "(SELECT count(*) FROM assistant_problem_sightings)"
        ).fetchone() == (0, 2, 1)
        conn.execute("SET LOCAL ROLE keep_worker")
        for table in (*scoped, "assistant_review_control", "assistant_problems",
                      "assistant_problem_sightings", "assistant_problem_changes"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
    assert_head_and_privileges(migration_db)


def test_assistant_notes_are_told_never_learned(migration_db):
    """Requirements: REV-83; assistant 13; plan A9 and A11."""
    legacy_install(migration_db, "0073")
    tenant, person = uuid4(), uuid4()
    memory = (
        "INSERT INTO assistant_memory(id,tenant_id,principal_id,area,key,value,source,"
        "last_used_at,created_at,updated_at) VALUES(%s,%s,%s,%s,%s,%s,%s,now(),now(),now())"
    )
    note = json.dumps({"note": "call me lassie from now on"})
    with psycopg.connect(migration_db) as conn:
        conn.execute("INSERT INTO tenants(id,kind,name,name_key) VALUES(%s,'specific','notes','notes')", (tenant,))
        conn.execute(
            "INSERT INTO principals(id,directory_source,object_id,kind,display_name,eligible) "
            "VALUES(%s,'adapi','dana','user','Dana Levi',true)",
            (person,),
        )
        for area, source in (("words", "told"), ("usual", "learned"), ("style", "told")):
            conn.execute(memory, (uuid4(), tenant, person, area, area, "{}", source))
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute(memory, (uuid4(), tenant, person, "notes", "n1", note, "told"))
    rows = "SELECT to_jsonb(m) FROM assistant_memory m WHERE area<>'notes' ORDER BY id"
    with psycopg.connect(migration_db) as conn:
        before = conn.execute(rows).fetchall()
    migrate(migration_db)
    with psycopg.connect(migration_db) as conn:
        assert conn.execute(rows).fetchall() == before and len(before) == 3
        conn.execute("SET LOCAL ROLE keep_api")
        conn.execute("SELECT set_config('keep.tenant_id',%s,true)", (str(tenant),))
        conn.execute(memory, (uuid4(), tenant, person, "notes", "n1", note, "told"))
        for area, source in (("notes", "learned"), ("secrets", "told")):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(memory, (uuid4(), tenant, person, area, "n2", note, source))
    with psycopg.connect(migration_db) as conn:
        # The review service: a learned note breaks the check, a told one its policy.
        conn.execute("SET LOCAL ROLE keep_assistant_review")
        for source, refusal in (
            ("learned", psycopg.errors.CheckViolation),
            ("told", psycopg.errors.InsufficientPrivilege),
        ):
            with pytest.raises(refusal), conn.transaction():
                conn.execute(memory, (uuid4(), tenant, person, "notes", "n3", note, source))


def legacy_rows(dsn):
    with psycopg.connect(dsn) as conn:
        return [
            conn.execute(
                sql.SQL("SELECT to_jsonb(t) FROM {} t ORDER BY id").format(sql.Identifier(table))
            ).fetchall()
            for table in ("tenants", "principals", *ASSISTANT_TABLES)
        ]
