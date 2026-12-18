from __future__ import annotations

import copy
import hashlib
import sqlite3
from datetime import datetime, timedelta

import numpy as np
import pytest
from sqlalchemy import func, select

from indexcal import basis_worker, create_app
from indexcal.auth import create_company, lock, unlock
from indexcal.batch_manifest import accept_batch_manifest
from indexcal.calc.indices import analyze
from indexcal.calc.logio import parse_log
from indexcal.db import db_session, write_session
from indexcal.models import (
    AnalysisRun,
    Batch,
    BatchItem,
    BatchSettingPin,
    DerivedResult,
    Scenario,
    SettingRevision,
    SourceLog,
)
from indexcal.notebook import get_batch_notebook, save_batch_notebook
from indexcal.scenarios import (
    build_scenario,
    list_scenarios,
    load_scenario,
    save_scenario,
    uncorrected_indices,
)
from indexcal.services import (
    create_analysis_batch as create_legacy_analysis_batch,
    fill_batch_slot,
    publish_manual,
    reanalyze as reanalyze_legacy,
    set_batch_visibility,
    set_concentration as set_legacy_concentration,
    upload_analysis as upload_legacy_analysis,
)


@pytest.fixture
def app(tmp_path):
    return create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "scenario-test-secret",
            "DATA_DIR": tmp_path,
            "SESSION_COOKIE_SECURE": False,
            "WTF_CSRF_ENABLED": False,
        }
    )


def _cardiac_log(test_midpoint: float = 165.0, ref_midpoint: float = 190.0) -> bytes:
    elapsed = np.arange(0.0, 405.0)
    test = 1800.0 + 51000.0 / (1.0 + np.exp(-0.032 * (elapsed - test_midpoint)))
    ref = 2100.0 + 48500.0 / (1.0 + np.exp(-0.029 * (elapsed - ref_midpoint)))
    start = datetime(2026, 12, 8, 17, 0, 0)
    rows = ["DATE,TIME,SEQ_NUM,TEST,RET"]
    for offset, (test_value, ref_value) in enumerate(zip(test, ref, strict=True)):
        observed = start + timedelta(seconds=offset)
        rows.append(
            f"{observed:%Y-%m-%d},{observed:%H:%M:%S},1,"
            f"{test_value:.8f},{ref_value:.8f}"
        )
    return ("\n".join(rows) + "\n").encode()


def _filename(serial: str, channel: str, second: int) -> str:
    return f"LOG_{serial}_{channel}_20261208_1700{second:02d}.csv"


def _create_company(name: str) -> int:
    password = f"scenario-password-{name}"
    company_id = create_company(name, password)
    assert unlock(company_id, password)
    return company_id


def _confirm_candidate_basis(app, company_id: int) -> None:
    for _ in range(100):
        cycle = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner=f"scenario-test-{company_id}",
            company_id=company_id,
        )
        if cycle.cutovers == 1:
            return
    raise AssertionError("candidate basis did not become confirmed")


def _upload_runs(
    company_id: int,
    entries: list[dict[str, object]],
) -> tuple[int, list[int]]:
    prepared = [
        {
            **entry,
            "raw": bytes(entry["raw"]),
            "filename": str(entry["filename"]),
        }
        for entry in entries
    ]
    request_key = hashlib.sha256(
        "\0".join(
            f"{entry['filename']}:{hashlib.sha256(entry['raw']).hexdigest()}"
            for entry in prepared
        ).encode()
    ).hexdigest()
    manifest = accept_batch_manifest(
        company_id,
        f"scenario-{request_key}",
        analyte="scenario test",
        memo="",
        notebook={
            "analyte": "scenario test",
            "profile_id": None,
            "record": {},
        },
        slots=[
            {
                "slot_key": f"scenario-{index}",
                "filename": entry["filename"],
                "size": len(entry["raw"]),
                "sha256": hashlib.sha256(entry["raw"]).hexdigest(),
                "concentration": entry.get("concentration", 0),
                "unit": "pg/mL",
            }
            for index, entry in enumerate(prepared)
        ],
    )
    run_ids = []
    for entry, slot in zip(prepared, manifest.slots, strict=True):
        filled = fill_batch_slot(
            company_id,
            manifest.batch_id,
            slot.slot_key,
            slot.current_attempt_id,
            filename=entry["filename"],
            sha256=slot.expected_sha256,
            raw=entry["raw"],
        )
        assert filled.status == "succeeded"
        assert filled.run_id is not None
        run_ids.append(filled.run_id)
    return manifest.batch_id, run_ids


def _upload_legacy_runs(
    company_id: int,
    entries: list[dict[str, object]],
) -> tuple[int, list[int]]:
    batch_id = upload_legacy_analysis(company_id, None, entries)
    with db_session() as db:
        run_ids = db.scalars(
            select(BatchItem.run_id)
            .where(BatchItem.batch_id == batch_id)
            .order_by(BatchItem.id)
        ).all()
    assert all(run_id is not None for run_id in run_ids)
    return batch_id, [int(run_id) for run_id in run_ids]


def test_batch_settings_are_pinned_across_chunks_and_reanalysis_is_current(app, monkeypatch):
    with app.test_request_context("/"):
        company_id = _create_company("pinned-settings")
        with write_session() as db:
            first = SettingRevision(
                company_id=company_id,
                analyte="troponin",
                metric="index_k_adjusted",
                value={"gamma": 0.4},
                version=1,
                actor=f"company:{company_id}",
            )
            db.add(first)
            db.flush()
            first_setting_id = first.id

        batch_id = create_legacy_analysis_batch(
            company_id,
            notebook={
                "analyte": "troponin",
                "profile_id": None,
                "record": {},
            },
        )
        with write_session() as db:
            second = SettingRevision(
                company_id=company_id,
                analyte="troponin",
                metric="index_k_adjusted",
                value={"gamma": 0.2},
                version=2,
                actor=f"company:{company_id}",
            )
            db.add(second)
            db.flush()
            second_setting_id = second.id

        upload_legacy_analysis(
            company_id,
            None,
            [
                {
                    "filename": _filename("23003560002", "CH1", 0),
                    "raw": _cardiac_log(),
                }
            ],
            batch_id=batch_id,
        )
        upload_legacy_analysis(
            company_id,
            None,
            [
                {
                    "filename": _filename("23003560002", "CH1", 1),
                    "raw": _cardiac_log(170.0, 194.0),
                }
            ],
            batch_id=batch_id,
        )

        with db_session() as db:
            pin = db.get(BatchSettingPin, batch_id)
            assert pin.analyte == "troponin"
            assert pin.setting_ids == [first_setting_id]
            run_ids = db.scalars(
                select(BatchItem.run_id)
                .where(BatchItem.batch_id == batch_id)
                .order_by(BatchItem.id)
            ).all()
            derived = db.scalars(
                select(DerivedResult)
                .where(DerivedResult.run_id.in_(run_ids))
                .order_by(DerivedResult.run_id)
            ).all()
            assert [row.setting_id for row in derived] == [
                first_setting_id,
                first_setting_id,
            ]
            assert all(row.error is None for row in derived)
            assert all(
                row.details["setting_value"] == {"gamma": 0.4}
                for row in derived
            )
            assert all(row.details["actual_value"] == row.value for row in derived)

        child_id = reanalyze_legacy(int(run_ids[0]), None)
        with db_session() as db:
            assert db.get(BatchSettingPin, batch_id).setting_ids == [first_setting_id]
            child_derived = db.scalar(
                select(DerivedResult).where(DerivedResult.run_id == child_id)
            )
            assert child_derived.setting_id == second_setting_id
            assert child_derived.details["setting_value"] == {"gamma": 0.2}

        with write_session() as db:
            other = SettingRevision(company_id=company_id, analyte='other category', metric='index_k_adjusted',
                                    value={'gamma': 0.7}, version=1, actor=f'company:{company_id}')
            db.add(other)
            db.flush()
            other_setting_id = other.id
        with db_session() as db:
            notebook_baseline = get_batch_notebook(db, batch_id)
        classified = save_batch_notebook(batch_id, {
            'analyte': 'other category',
            'profile_id': None,
            'record': {},
            'notebook_version': notebook_baseline['notebook_version'],
            'memo_version': notebook_baseline['memo_version'],
        })
        _, failed_ids = upload_legacy_analysis(
            company_id,
            None,
            [{
                'filename': _filename('23003560002', 'CH1', 2),
                'raw': b'invalid',
            }],
            batch_id=batch_id,
            return_items=True,
        )
        upload_legacy_analysis(
            company_id,
            None,
            [{
                'filename': _filename('23003560002', 'CH1', 2),
                'raw': _cardiac_log(),
                'retry_item_id': failed_ids[0],
            }],
            batch_id=batch_id,
        )
        with db_session() as db:
            retry_run = db.get(BatchItem, failed_ids[0]).run_id
            retry_derived = db.scalar(select(DerivedResult).where(DerivedResult.run_id == retry_run))
            assert retry_derived.setting_id == first_setting_id
            assert retry_derived.details['provenance']['analyte'] == 'troponin'
            assert retry_derived.details['provenance']['notebook_analyte'] == 'other category'
            assert retry_derived.details['provenance']['notebook_revision_id'] == classified['id']

        recategorized_child = reanalyze_legacy(int(run_ids[0]), None)
        with db_session() as db:
            derived = db.scalar(select(DerivedResult).where(DerivedResult.run_id == recategorized_child))
            assert derived.setting_id == other_setting_id
            assert derived.details['provenance']['analyte'] == 'other category'
        from indexcal import validation
        monkeypatch.setattr(validation, 'evaluate_member', lambda *_args: {'value': None, 'error': 'synthetic display failure', 'details': {}})
        failed_child = reanalyze_legacy(int(run_ids[0]), None)
        with db_session() as db:
            assert db.get(AnalysisRun, failed_child).status == 'succeeded'
            assert db.get(AnalysisRun, failed_child).result is not None
            derived = db.scalar(select(DerivedResult).where(DerivedResult.run_id == failed_child))
            assert derived.value is None and derived.error == 'synthetic display failure'


def test_scenario_matches_production_analysis_and_save_is_immutable(app):
    raw_one = _cardiac_log()
    raw_two = _cardiac_log(175.0, 198.0)
    filename_one = _filename("23003560002", "CH1", 0)
    filename_two = _filename("23003560002", "CH2", 1)

    with app.test_request_context("/"):
        company_id = _create_company("numerical-parity")
        _batch_id, run_ids = _upload_legacy_runs(
            company_id,
            [
                {
                    "filename": filename_one,
                    "raw": raw_one,
                    "concentration": 2.5,
                },
                {
                    "filename": filename_two,
                    "raw": raw_two,
                    "concentration": 0,
                },
            ],
        )
        alpha = 1.137
        payload = {
            "name": "manual parity",
            "mode": "manual",
            "run_ids": run_ids,
            "alpha": alpha,
        }
        with db_session() as db:
            preview = build_scenario(db, company_id, payload)
            base_run = db.get(AnalysisRun, run_ids[0])
            base_result = copy.deepcopy(base_run.result)
            source_id = base_run.source_id

        expected = analyze(
            parse_log(filename_one, raw_one), alpha=alpha, calibrated=True
        )
        first = preview["results"][0]
        assert set(first) == {
            "run_id",
            "source_id",
            "batch_id",
            "filename",
            "serial",
            "channel",
            "concentration",
            "alpha",
            "revision_id",
            "index_original",
            "index_t50",
            "index_auc",
            "alpha_mode",
            "version",
        }
        assert first["index_original"] == pytest.approx(expected["index_original"])
        assert first["index_t50"] == pytest.approx(expected["index_t50"])
        assert first["index_auc"] == pytest.approx(expected["index_auc"])
        assert first["concentration"] == 2.5
        assert first["alpha_mode"] == "manual"
        assert first["revision_id"] is None

        expected_uncorrected = analyze(
            parse_log(filename_one, raw_one), alpha=1.0, calibrated=False
        )
        recreated = uncorrected_indices(base_result)
        assert recreated["index_t50"] == pytest.approx(
            expected_uncorrected["index_t50"]
        )
        assert recreated["index_auc"] == pytest.approx(
            expected_uncorrected["index_auc"]
        )

        saved = save_scenario(company_id, payload)
        assert saved["id"] is not None
        assert saved["results"] == preview["results"]
        set_legacy_concentration(source_id, 99)
        publish_manual(company_id, None, "23003560002", "CH1", 1.25)

        with db_session() as db:
            loaded = load_scenario(db, company_id, saved["id"])
            assert loaded == saved
            assert loaded["results"][0]["concentration"] == 2.5
            assert db.get(AnalysisRun, run_ids[0]).result == base_result
            assert db.scalar(select(func.count(Scenario.id))) == 1


def test_modes_resolve_exact_channel_calibrations_and_reject_bad_mappings(app):
    with app.test_request_context("/"):
        company_id = _create_company("mode-resolution")
        _batch_id, run_ids = _upload_runs(
            company_id,
            [
                {
                    "filename": _filename("11111111", "CH1", 0),
                    "raw": _cardiac_log(),
                },
                {
                    "filename": _filename("11111111", "CH2", 1),
                    "raw": _cardiac_log(172.0, 194.0),
                },
            ],
        )
        ch1_old = publish_manual(company_id, None, "11111111", "CH1", 1.05)
        with db_session() as db:
            before_first_cutover = build_scenario(
                db,
                company_id,
                {"mode": "latest", "run_ids": run_ids},
            )
        assert all(
            row["alpha_mode"] == "unregistered"
            for row in before_first_cutover["results"]
        )
        with pytest.raises(ValueError, match="already has a candidate basis"):
            publish_manual(company_id, None, "11111111", "CH1", 1.15)
        _confirm_candidate_basis(app, company_id)

        ch1_latest = publish_manual(company_id, None, "11111111", "CH1", 1.15)
        with db_session() as db:
            before_latest_cutover = build_scenario(
                db,
                company_id,
                {"mode": "latest", "run_ids": run_ids},
            )
        by_channel = {
            row["channel"]: row for row in before_latest_cutover["results"]
        }
        assert by_channel["CH1"]["alpha"] == 1.05
        assert by_channel["CH1"]["revision_id"] == ch1_old
        assert by_channel["CH2"]["alpha_mode"] == "unregistered"
        _confirm_candidate_basis(app, company_id)

        with db_session() as db:
            latest = build_scenario(
                db,
                company_id,
                {"mode": "latest", "run_ids": run_ids},
            )
        assert latest["name"] == "latest scenario"
        by_channel = {row["channel"]: row for row in latest["results"]}
        assert by_channel["CH1"]["alpha"] == 1.15
        assert by_channel["CH1"]["revision_id"] == ch1_latest
        assert by_channel["CH1"]["alpha_mode"] == "latest"
        assert by_channel["CH2"]["alpha"] == 1.0
        assert by_channel["CH2"]["revision_id"] is None
        assert by_channel["CH2"]["alpha_mode"] == "unregistered"

        ch2_revision = publish_manual(company_id, None, "11111111", "CH2", 0.95)
        history_payload = {
            "name": "historical",
            "mode": "history",
            "run_ids": run_ids,
            "channels": [
                {"serial": "11111111", "channel": "CH1", "revision_id": ch1_old},
                {
                    "serial": "11111111",
                    "channel": "CH2",
                    "revision_id": ch2_revision,
                },
            ],
        }
        per_channel_payload = {
            "name": "per channel",
            "mode": "per_channel",
            "run_ids": run_ids,
            "channels": [
                {"serial": "11111111", "channel": "CH1", "alpha": 1.02},
                {"serial": "11111111", "channel": "CH2", "alpha": 0.98},
            ],
        }
        with db_session() as db:
            history = build_scenario(db, company_id, history_payload)
            per_channel = build_scenario(db, company_id, per_channel_payload)
            unregistered = build_scenario(
                db,
                company_id,
                {"name": "raw", "mode": "unregistered", "run_ids": run_ids},
            )
        assert [row["alpha"] for row in history["results"]] == [1.05, 0.95]
        assert [row["revision_id"] for row in history["results"]] == [
            ch1_old,
            ch2_revision,
        ]
        assert [row["alpha"] for row in per_channel["results"]] == [1.02, 0.98]
        assert all(row["alpha_mode"] == "per_channel" for row in per_channel["results"])
        assert all(row["alpha"] == 1.0 for row in unregistered["results"])

        invalid_payloads = [
            {**history_payload, "channels": history_payload["channels"][:1]},
            {
                **history_payload,
                "channels": [
                    history_payload["channels"][0],
                    history_payload["channels"][0],
                ],
            },
            {
                **history_payload,
                "channels": [
                    history_payload["channels"][0],
                    {
                        "serial": "11111111",
                        "channel": "CH9",
                        "revision_id": ch2_revision,
                    },
                ],
            },
            {
                **history_payload,
                "channels": [
                    {
                        "serial": "11111111",
                        "channel": "CH1",
                        "revision_id": ch2_revision,
                    },
                    history_payload["channels"][1],
                ],
            },
            {
                **per_channel_payload,
                "channels": [
                    per_channel_payload["channels"][0],
                    {**per_channel_payload["channels"][1], "alpha": float("inf")},
                ],
            },
        ]
        for invalid in invalid_payloads:
            with db_session() as db, pytest.raises(ValueError):
                build_scenario(db, company_id, invalid)
        for alpha, message in ((1e308, "corrected T50"), (8e305, "corrected test time")):
            with db_session() as db, pytest.raises(ValueError, match=message):
                build_scenario(
                    db,
                    company_id,
                    {
                        "name": "overflow",
                        "mode": "manual",
                        "run_ids": run_ids,
                        "alpha": alpha,
                    },
                )


def test_invalid_runs_and_batch_visibility_do_not_leak_saved_results(app):
    with app.test_request_context("/"):
        company_id = _create_company("visibility-owner")
        batch_id, run_ids = _upload_legacy_runs(
            company_id,
            [
                {
                    "filename": _filename("22222222", "CH1", 0),
                    "raw": _cardiac_log(),
                }
            ],
        )
        payload = {
            "name": "protected",
            "mode": "unregistered",
            "run_ids": run_ids,
        }
        saved = save_scenario(company_id, payload)
        child_id = reanalyze_legacy(
            run_ids[0],
            None,
            alpha_mode="manual",
            alpha=1.03,
        )
        with db_session() as db, pytest.raises(ValueError, match="same source"):
            build_scenario(
                db,
                company_id,
                {**payload, "run_ids": [run_ids[0], child_id]},
            )

        other_company = _create_company("visibility-other")
        _other_batch, other_runs = _upload_runs(
            other_company,
            [
                {
                    "filename": _filename("33333333", "CH1", 2),
                    "raw": _cardiac_log(),
                }
            ],
        )
        assert unlock(company_id, "scenario-password-visibility-owner")
        with db_session() as db, pytest.raises(ValueError, match="does not belong"):
            build_scenario(db, company_id, {**payload, "run_ids": other_runs})
        with db_session() as db, pytest.raises(ValueError, match="duplicates"):
            build_scenario(db, company_id, {**payload, "run_ids": run_ids * 2})
        with db_session() as db, pytest.raises(ValueError, match="at most 500"):
            build_scenario(db, company_id, {**payload, "run_ids": list(range(1, 502))})

        set_batch_visibility(batch_id, "hidden")
        lock()
        with db_session() as db:
            with pytest.raises(ValueError, match="not visible"):
                build_scenario(db, company_id, payload)
            assert list_scenarios(db, company_id) == []
            assert load_scenario(db, company_id, saved["id"]) is None

        assert unlock(company_id, "scenario-password-visibility-owner")
        with db_session() as db:
            assert build_scenario(db, company_id, payload)["results"]
            assert [row["id"] for row in list_scenarios(db, company_id)] == [
                saved["id"]
            ]
            assert load_scenario(db, company_id, saved["id"]) == saved
        set_batch_visibility(batch_id, "deleted")
        with db_session() as db:
            with pytest.raises(ValueError, match="not visible"):
                build_scenario(db, company_id, payload)
            assert list_scenarios(db, company_id) == []
            assert load_scenario(db, company_id, saved["id"]) is None


def test_failed_and_missing_runs_are_rejected(app):
    with app.test_request_context("/"):
        company_id = _create_company("invalid-runs")
        _batch_id, run_ids = _upload_runs(
            company_id,
            [
                {
                    "filename": _filename("44444444", "CH1", 0),
                    "raw": _cardiac_log(),
                }
            ],
        )
        payload = {"name": "invalid", "mode": "latest", "run_ids": run_ids}
        with db_session() as db, pytest.raises(ValueError, match="not found"):
            build_scenario(db, company_id, {**payload, "run_ids": [2**62]})
        with db_session() as db, pytest.raises(ValueError, match="positive integer"):
            build_scenario(db, company_id, {**payload, "run_ids": [float("inf")]})
        with write_session() as db:
            db.get(AnalysisRun, run_ids[0]).status = "failed"
        with db_session() as db, pytest.raises(ValueError, match="must have succeeded"):
            build_scenario(db, company_id, payload)


def test_list_filters_visibility_before_applying_newest_fifty_cap(app):
    with app.test_request_context("/"):
        company_id = _create_company("scenario-cap")
        public_batch, public_runs = _upload_runs(
            company_id,
            [
                {
                    "filename": _filename("55555555", "CH1", 0),
                    "raw": _cardiac_log(),
                }
            ],
        )
        hidden_batch, hidden_runs = _upload_runs(
            company_id,
            [
                {
                    "filename": _filename("66666666", "CH1", 1),
                    "raw": _cardiac_log(),
                }
            ],
        )
        with db_session() as db:
            public_result = build_scenario(
                db,
                company_id,
                {"name": "public", "mode": "unregistered", "run_ids": public_runs},
            )["results"]
            hidden_result = build_scenario(
                db,
                company_id,
                {"name": "hidden", "mode": "unregistered", "run_ids": hidden_runs},
            )["results"]
        with write_session() as db:
            for number in range(2):
                db.add(
                    Scenario(
                        company_id=company_id,
                        name=f"public {number}",
                        mode="unregistered",
                        results=public_result,
                    )
                )
            for number in range(50):
                db.add(
                    Scenario(
                        company_id=company_id,
                        name=f"hidden {number}",
                        mode="unregistered",
                        results=hidden_result,
                    )
                )
        set_batch_visibility(hidden_batch, "hidden")
        lock()
        with db_session() as db:
            visible = list_scenarios(db, company_id)
        assert [scenario["name"] for scenario in visible] == [
            "public 1",
            "public 0",
        ]
        assert all(
            result["batch_id"] == public_batch
            for scenario in visible
            for result in scenario["results"]
        )


def test_v3_migrates_scenario_and_experimental_tables_and_corrupt_current_schema_is_not_repaired(app):
    database_path = app.config["DATA_DIR"] / "indexcal.sqlite3"
    app.extensions["indexcal_engine"].dispose()
    with sqlite3.connect(database_path) as connection:
        for table in (
            "batch_reflections",
            "basis_work_results",
            "basis_work_items",
            "basis_rollouts",
            "batch_slot_attempts",
            "batch_manifest_slots",
            "batch_manifests",
            "company_basis_states",
            "basis_revisions",
            "batch_setting_pins",
            "recalculation_jobs",
            "derived_results",
            "comparison_records",
            "setting_revisions",
            "shared_events",
            "shared_copies",
            "batch_reviews",
            "notebook_revisions",
            "notebook_profiles",
            "operator_credentials",
        ):
            connection.execute(f"DROP TABLE {table}")
        connection.execute("DROP TABLE calibration_scenarios")
        connection.execute("DROP TABLE experimental_indices")
        connection.execute("DROP INDEX ux_batch_items_batch_id_id")
        connection.execute("DROP INDEX ux_batches_company_id_id")
        connection.execute("UPDATE indexcal_schema_version SET version = 3")

    upgraded = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "scenario-test-secret",
            "DATA_DIR": app.config["DATA_DIR"],
            "SESSION_COOKIE_SECURE": False,
        }
    )
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT version FROM indexcal_schema_version"
        ).fetchone() == (12,)
        assert connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'calibration_scenarios'"
        ).fetchone() == ("calibration_scenarios",)

    upgraded.extensions["indexcal_engine"].dispose()
    with sqlite3.connect(database_path) as connection:
        connection.execute("DROP TABLE recalculation_jobs")
    with pytest.raises(RuntimeError, match="schema is incomplete"):
        create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "scenario-test-secret",
                "DATA_DIR": app.config["DATA_DIR"],
                "SESSION_COOKIE_SECURE": False,
            }
        )
