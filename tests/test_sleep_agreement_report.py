"""Retained R05 history, independently of current measurements and live telemetry."""

from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, update
from sqlalchemy.exc import IntegrityError

from healthcheck.analytics.sleep_agreement_report import SleepAgreementArchive
from healthcheck.config import Settings
from healthcheck.db.models import (
    AgreementCoverage,
    AgreementMetricResult,
    AgreementRuleSet,
    AgreementRun,
    AgreementRunExclusion,
    AgreementRunPair,
)
from healthcheck.db.repositories import _agreement_hash as digest
from healthcheck.db.repositories import canonical_json as dump
from healthcheck.profile_backup import create_backup, restore_profile
from healthcheck.web.ui_app import create_ui_app
from test_sleep_metrics import projection_database as projection_database


def legacy_run(session, previous=None, *, fault=None):
    """Small self-contained legacy snapshot with no live Garmin/Google records."""
    rules = session.get(AgreementRuleSet, "legacy")
    if not rules:
        rules = AgreementRuleSet(
            id="legacy", rule_name="r05", rule_version="v1",
            rule_hash=digest({}), rule_definition_json="{}",
        )
        session.add(rules)
        session.flush()
    day = date(2099, 1, 2)
    pairs = [
        dict(garmin_record_id=f"g{n}", google_record_id=f"f{n}",
             garmin_source_id="watch", google_source_id="band",
             cohort="device_pair", source_class="fitbit_device", wake_date=f"2099-01-0{n}")
        for n in (2, 3)
    ]
    exclusion = dict(cohort="family_pair", wake_date=day.isoformat(),
                     reason="missing_google_main", garmin_record_ids=["g2"],
                     google_record_ids=[], details={})
    code = "sleep_duration_asleep_seconds"
    provenance = {"status": "complete", "normalization_fingerprint": digest(pairs)}
    side = dict(state="value", unit="seconds", eligible=True,
                evidence={"normalization_provenance": provenance})
    fields = dict(variant="STAGES", status="comparable",
                  difference=-120 if previous else -60, difference_unit="seconds")
    manifests, projections = [], []
    for index, pair in enumerate(pairs):
        seconds = 28800 if index == 0 else 25200
        garmin = dict(**side, record_id=pair["garmin_record_id"], provider="garmin", value=seconds)
        google = dict(**side, record_id=pair["google_record_id"], provider="google",
                      value=seconds + fields["difference"])
        manifest = dict(**fields, metric_definition={"metric_code": code},
                        pair=pairs[1 - index] if fault == "manifest_pair" else pair,
                        garmin=garmin, google=google)
        manifest["manifest_hash"] = digest(manifest)
        manifests.append(manifest)
        projections.append(dict(**fields, metric_code=code, pair=pair, garmin=garmin,
                                google=google, input_manifest_hash=manifest["manifest_hash"]))
    coverage = dict(metric_code=code, variant="STAGES", comparable_count=2,
                    excluded_count=0, unavailable_count=0)
    projection = dict(
        contract_version="v3", rule_version="v3", algorithm="v3", query={},
        pairing={"pairs": pairs, "exclusions": [exclusion]},
        metric_definitions=[manifest["metric_definition"]], excluded_metric_codes=[],
        projections=projections, frozen_inputs=manifests, coverage=[coverage],
    )
    projection["result_hash"] = digest(projection)
    snapshot = dict(
        contract_version="v1", algorithm="v1", scope_key="legacy", cohort="all",
        requested_window={"window_key": "*:*"}, epoch={"id": "unknown", "basis": {}},
        versions=dict(pairing="v1", metric="v3", statistic="v1", rule_name="r05", rule="v1"),
        rule_definition={}, projection=projection,
    )
    run = AgreementRun(
        scope_key="legacy", scope_lineage_key=digest("legacy"), window_key="*:*", cohort="all",
        pairing_version="v1", metric_version="v3", statistic_version="v1", rule_set_id=rules.id,
        rule_name="r05", rule_version="v1", epoch_id="unknown", epoch_basis_json="{}",
        input_snapshot_hash=digest(snapshot), input_snapshot_json=dump(snapshot),
        coverage_json=dump([coverage]), identity_hash=digest(snapshot), supersedes_run_id=previous,
    )
    session.add(run)
    session.flush()
    key = dict(run_id=run.id, ordinal=0)
    session.add_all([
        AgreementRunExclusion(
            **key, wake_date=day, cohort=exclusion["cohort"], reason=exclusion["reason"],
            garmin_record_ids_json='["g2"]', google_record_ids_json="[]", details_json="{}",
            exclusion_json=dump(exclusion),
        ),
        AgreementCoverage(**key, **coverage, variant_key="STAGES", coverage_json=dump(coverage)),
    ])
    for index, pair in enumerate(pairs):
        pair_key = ":".join(pair[k] for k in (
            "wake_date", "cohort", "garmin_record_id", "google_record_id"))
        stored_pair = AgreementRunPair(
            run_id=run.id, ordinal=index, pair_key=pair_key + ("!" if fault == "key" else ""),
            **{**pair, "wake_date": date.fromisoformat(pair["wake_date"])},
            eligibility_json="{}", pair_json=dump(pair),
        )
        session.add(stored_pair)
        session.flush()
        # A storage error can transpose both sides and their valid hashes while
        # the ordinal, pair reference, metric and difference remain untouched.
        manifest = manifests[1 - index] if fault == "swap" else manifests[index]
        session.add(AgreementMetricResult(
            run_id=run.id, ordinal=index, pair_id=stored_pair.id, metric_code=code,
            variant="STAGES", variant_key="STAGES", status="comparable", comparable=True,
            difference_number=fields["difference"], difference_unit="seconds",
            garmin_json=dump(manifest["garmin"]), google_json=dump(manifest["google"]),
            manifest_json=dump(manifest), manifest_hash=manifest["manifest_hash"],
        ))
    session.flush()
    run.status, run.completed_at = "succeeded", datetime.now(UTC)
    run.pair_count = run.metric_count = 2
    run.exclusion_count = run.coverage_count = 1
    session.commit()
    return run.id


def test_restored_archive_keeps_replaced_and_newer_observations(projection_database, tmp_path):
    session, paths = projection_database
    older = legacy_run(session)
    newer = legacy_run(session, older)
    backup = tmp_path / "archive.zip"
    restored = tmp_path / "restored"
    create_backup(paths.root, backup)
    restore_profile(backup, restored, require_new=True)
    app, _ = create_ui_app(Settings(data_dir=restored))
    with TestClient(app, base_url="http://127.0.0.1:8120") as client:
        gone = client.get("/api/agreement/report", params={"run_id": older})
        assert gone.status_code == 410
        archive = gone.json()["archive"]
        runs = {item["run_id"]: item for item in client.get(archive).json()["runs"]}
        assert set(runs) == {older, newer}
        assert runs[newer]["supersedes_run_id"] == older
        for run_id, value in ((older, 28740), (newer, 28680)):
            url = runs[run_id]["drilldown_url"]
            result = client.get(url, params={"wake_date": "2099-01-02"}).json()
            assert result["run"]["metric_version"] == "v3"
            assert result["claims"]["canonical_switch"] == "not_applied"
            assert "statistics" not in result and "source_data_quality" not in result
            assert result["coverage"][0]["comparable_count"] == 2
            assert result["exclusions"][0]["reason"] == "missing_google_main"
            metric = result["nights"][0]["metrics"][0]
            assert metric["google"]["value"] == value
            assert metric["garmin"]["value"] == 28800
            assert metric["difference"] == value - 28800
            assert client.get(url, params={"wake_date": "2099-01-04"}).json()["nights"] == []
            assert client.get(url, params={"metric_code": "absent"}).json()["nights"][0][
                "metrics"] == []
        assert client.get("/api/agreement/report/missing/nights").status_code == 404
        assert client.post(archive).status_code == 403


def test_archive_reads_only_stored_rows_and_keeps_immutability(projection_database):
    session, _ = projection_database
    run_id = legacy_run(session)
    statements = []
    event.listen(session.bind, "before_cursor_execute",
                 lambda _c, _cur, sql, *_a: statements.append(sql.lower()))
    archive = SleepAgreementArchive(session)
    assert archive.index()["runs"][0]["available"]
    assert archive.night_detail(run_id)["run"]["run_id"] == run_id
    assert not any(sql.lstrip().startswith(("insert", "update", "delete")) or
                   "from google_" in sql or "from garmin_" in sql for sql in statements)
    with pytest.raises(IntegrityError):
        session.execute(update(AgreementRun).values(input_snapshot_json="{}"))


def test_unreadable_snapshot_isolated_from_other_runs(projection_database):
    session, paths = projection_database
    bad = legacy_run(session)
    good = legacy_run(session, bad)
    # Simulate a damaged row in a disposable synthetic database.
    with session.bind.begin() as connection:
        triggers = connection.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND tbl_name='agreement_metric_results'"
        ).scalars().all()
        for name in triggers:
            connection.exec_driver_sql(f'DROP TRIGGER "{name}"')
        connection.execute(update(AgreementMetricResult).where(
            AgreementMetricResult.run_id == bad).values(google_json="{}"))
    app, _ = create_ui_app(Settings(data_dir=paths.root))
    with TestClient(app, base_url="http://127.0.0.1:8120") as client:
        runs = client.get("/api/agreement/archive").json()["runs"]
        assert {item["run_id"]: item["available"] for item in runs} == {bad: False, good: True}
        assert client.get(f"/api/agreement/report/{bad}/nights").status_code == 409
        assert client.get(f"/api/agreement/report/{good}/nights").status_code == 200

@pytest.mark.parametrize("fault", ["swap", "manifest_pair", "key"])
def test_rejects_misbound_night_even_when_both_differences_match(projection_database, fault):
    session, _ = projection_database
    run_id = legacy_run(session, fault=fault)
    archive = SleepAgreementArchive(session)
    with pytest.raises(ValueError):
        archive.night_detail(run_id)
    assert archive.index()["runs"] == [
        {"run_id": run_id, "available": False, "reason": "invalid_snapshot"}
    ]
