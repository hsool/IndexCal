from __future__ import annotations

import copy
import hashlib
from types import SimpleNamespace

import numpy as np
import pytest
from werkzeug.exceptions import Forbidden
from werkzeug.security import generate_password_hash

from indexcal import create_app
from indexcal.auth import (
    create_company,
    lock_operator,
    unlock,
    unlock_operator,
)
from indexcal.calc.experimental import METHOD_VERSION
from indexcal.calc.indices import analyze
from indexcal.db import db_session, write_session
from indexcal.models import (
    AnalysisRun,
    Batch,
    BatchReview,
    ComparisonRecord,
    ExperimentalIndex,
    NotebookRevision,
    OperatorCredential,
    SharedCopy,
    SourceLog,
    utc_now,
)
from indexcal.notebook import serialize_revision
from indexcal.validation import (
    METRICS,
    build_comparison,
    confirm_setting,
    current_settings,
    default_setting,
    evaluate_member,
    list_comparisons,
    load_comparison,
    load_members,
    member_identity,
    save_comparison,
    settings_history,
)


@pytest.fixture
def app(tmp_path):
    return create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "validation-core-secret",
            "DATA_DIR": tmp_path,
            "DATABASE_PATH": tmp_path / "indexcal.sqlite3",
            "SESSION_COOKIE_SECURE": False,
        }
    )


def _result(test_midpoint: float, ref_midpoint: float) -> dict[str, object]:
    elapsed = np.arange(0.0, 405.0)
    test = 1800.0 + 51000.0 / (
        1.0 + np.exp(-0.032 * (elapsed - test_midpoint))
    )
    ref = 2100.0 + 48500.0 / (
        1.0 + np.exp(-0.029 * (elapsed - ref_midpoint))
    )
    return analyze(SimpleNamespace(t=elapsed, test=test, ref=ref))


def _notebook_record(sample: str) -> dict[str, object]:
    return {
        "sample": sample,
        "detector": "synthetic detector",
        "detector_concentration": None,
        "detector_unit": "µg/mL",
        "notes": "frozen validation fixture",
        "program": "synthetic program",
        "wells": [],
        "steps": [],
    }


def _insert_private_members(company_id: int, analyte: str = "cTnI"):
    with write_session() as db:
        batch = Batch(company_id=company_id, visibility="public", memo="validation")
        db.add(batch)
        db.flush()
        notebook = NotebookRevision(
            batch_id=batch.id,
            analyte=analyte,
            profile_id=None,
            record=_notebook_record("synthetic serum"),
        )
        db.add(notebook)
        rows = []
        for index, (test_midpoint, ref_midpoint) in enumerate(
            ((165.0, 190.0), (174.0, 198.0)), start=1
        ):
            raw = f"synthetic-{index}".encode()
            source = SourceLog(
                company_id=company_id,
                batch_id=batch.id,
                filename=f"LOG_0000000{index}_CH{index}_20261208.csv",
                serial=f"0000000{index}",
                channel=f"CH{index}",
                raw_bytes=raw,
                sha256=hashlib.sha256(raw).hexdigest(),
                concentration=float(index),
            )
            db.add(source)
            db.flush()
            run = AnalysisRun(
                source_id=source.id,
                company_id=company_id,
                parent_id=None,
                profile_id=None,
                profile_name=None,
                alpha=1.0,
                alpha_mode="off",
                revision_id=None,
                concentration=float(index),
                version="report-v6",
                repairs=[],
                result=_result(test_midpoint, ref_midpoint),
                status="succeeded",
                error=None,
            )
            db.add(run)
            db.flush()
            experimental = ExperimentalIndex(
                run_id=run.id,
                method_version=METHOD_VERSION,
                gamma=0.86,
                soft_lambda=1.0,
                index_k_adjusted=None,
                index_soft_k=None,
                soft_k_test=None,
                soft_k_ref=None,
                soft_min_r2=None,
                error=None,
            )
            db.add(experimental)
            rows.append((source, run))
        db.flush()
        return batch.id, notebook.id, [run.id for _source, run in rows]


def _insert_shared_copy(
    company_id: int, batch_id: int, notebook_id: int, run_id: int, analyte: str
) -> int:
    with write_session() as db:
        source_run = db.get(AnalysisRun, run_id)
        source = db.get(SourceLog, source_run.source_id)
        notebook = db.get(NotebookRevision, notebook_id)
        review = BatchReview(
            batch_id=batch_id,
            notebook_revision_id=notebook_id,
            manifest={"fixture": True},
        )
        db.add(review)
        db.flush()
        registered_at = utc_now()
        snapshot = {
            "company_name": "validation owner",
            "batch_id": batch_id,
            "source_id": source.id,
            "run_id": source_run.id,
            "filename": source.filename,
            "serial": source.serial,
            "channel": source.channel,
            "concentration": source_run.concentration,
            "unit": "pg/mL",
            "result": copy.deepcopy(source_run.result),
            "repairs": [],
            "alpha": source_run.alpha,
            "alpha_mode": source_run.alpha_mode,
            "revision_id": source_run.revision_id,
            "version": source_run.version,
            "experimental": {},
            "notebook": serialize_revision(notebook),
            "batch_memo": "validation",
            "registered_at": registered_at,
        }
        shared = SharedCopy(
            company_id=company_id,
            batch_id=batch_id,
            source_id=source.id,
            run_id=source_run.id,
            review_id=review.id,
            analyte=analyte,
            raw_bytes=bytes(source.raw_bytes),
            sha256=source.sha256,
            snapshot=snapshot,
            active=True,
            created_at=registered_at,
        )
        db.add(shared)
        db.flush()
        return shared.id


def test_load_members_and_existing_calculations_are_scoped_and_frozen(app):
    with app.test_request_context("/"):
        company_id = create_company("validation owner", "validation-password")
        other_id = create_company("validation other", "other-password")
        assert unlock(company_id, "validation-password")
        batch_id, notebook_id, run_ids = _insert_private_members(company_id)

        with db_session() as db:
            members = load_members(db, company_id, "cTnI", run_ids)
            assert [member["id"] for member in members] == run_ids
            assert set(members[0]) == {
                "id",
                "company_id",
                "company_name",
                "batch_id",
                "source_id",
                "run_id",
                "copy_id",
                "analyte",
                "filename",
                "serial",
                "channel",
                "concentration",
                "unit",
                "sha256",
                "version",
                "alpha",
                "alpha_mode",
                "revision_id",
                "registered_at",
                "notebook",
                "result",
                "experimental",
            }
            identity = member_identity(members[0])
            assert "result" not in identity and "experimental" not in identity
            assert identity["notebook"]["id"] == notebook_id
            assert members[0]["experimental"]["method_version"] == METHOD_VERSION

            original = evaluate_member(
                members[0], "index_original", {"mode": "stored"}
            )
            assert original["value"] == pytest.approx(
                members[0]["result"]["index_original"]
            )
            assert original["error"] is None
            assert evaluate_member(
                members[0], "index_t50", {"mode": "off"}
            )["error"] is None
            assert evaluate_member(
                members[0], "index_t50", {"mode": "manual", "alpha": 1.02}
            )["error"] is None
            t50_only = copy.deepcopy(members[0])
            t50_only["result"].pop("raw_delta_auc")
            t50_only["result"].pop("curves")
            assert evaluate_member(
                t50_only, "index_t50", {"mode": "off"}
            )["error"] is None
            adjusted = evaluate_member(
                members[0], "index_k_adjusted", {"gamma": 0.5}
            )
            assert adjusted["error"] is None
            assert adjusted["details"]["method_version"] == METHOD_VERSION
            soft = evaluate_member(
                members[0], "index_soft_k", {"soft_lambda": 1.0}
            )
            assert soft["error"] is None
            assert soft["details"]["soft_min_r2"] is not None

            with pytest.raises(ValueError, match="current notebook analyte"):
                load_members(db, company_id, "other analyte", run_ids)
            with pytest.raises(ValueError, match="does not belong"):
                load_members(db, other_id, "cTnI", run_ids)
            with pytest.raises(ValueError, match="duplicates"):
                load_members(db, company_id, "cTnI", [run_ids[0], run_ids[0]])

        copy_id = _insert_shared_copy(
            company_id, batch_id, notebook_id, run_ids[0], "cTnI"
        )
        with db_session() as db:
            frozen = load_members(db, None, "cTnI", [copy_id])[0]
            frozen_result = copy.deepcopy(frozen["result"])
            frozen_filename = frozen["filename"]
        with write_session() as db:
            run = db.get(AnalysisRun, run_ids[0])
            run.result = {"index_original": -999.0}
            db.get(SourceLog, run.source_id).filename = "changed-private.csv"
        with db_session() as db:
            shared = load_members(db, None, "cTnI", [copy_id])[0]
            assert shared["result"] == frozen_result
            assert shared["filename"] == frozen_filename
            assert shared["copy_id"] == copy_id

        assert set(METRICS) == {
            "index_original",
            "index_k_adjusted",
            "index_soft_k",
            "index_t50",
        }
        assert default_setting("index_original") == {"mode": "stored"}
        assert default_setting("index_t50") == {"mode": "off"}
        assert default_setting("index_k_adjusted") == {"gamma": 0.86}
        assert default_setting("index_soft_k") == {"soft_lambda": 1.0}


def test_candidate_validity_sets_intersect_by_member_not_count(app, monkeypatch):
    from indexcal import validation
    with app.test_request_context('/'):
        company_id = create_company('intersection owner', 'intersection-password')
        assert unlock(company_id, 'intersection-password')
        _, _, run_ids = _insert_private_members(company_id)

        def evaluate(member, metric, value):
            invalid = (value['gamma'] == 0.1 and member['id'] == run_ids[0]) or (
                value['gamma'] == 0.2 and member['id'] == run_ids[1])
            return {'value': None if invalid else 1.0, 'error': 'missing' if invalid else None, 'details': {}}

        monkeypatch.setattr(validation, 'evaluate_member', evaluate)
        payload = {'metric': 'index_k_adjusted', 'member_ids': run_ids, 'candidates': [{'gamma': 0.1}, {'gamma': 0.2}]}
        with db_session() as db:
            result = build_comparison(db, company_id, 'cTnI', payload)
            assert result['common_ids'] == []
            assert all(sum(row['error'] is None for row in candidate['results']) == 1 for candidate in result['candidates'])
            with pytest.raises(ValueError):
                build_comparison(db, company_id, 'cTnI', dict(payload, candidates=[{'gamma': float('nan')}]))


def test_baseline_only_snapshot_and_preview_token(app):
    from indexcal.notebook import get_batch_notebook, save_batch_notebook
    with app.test_request_context('/'):
        company_id = create_company('preview owner', 'preview-password')
        assert unlock(company_id, 'preview-password')
        batch_id, _, run_ids = _insert_private_members(company_id)
        payload = {'metric': 'index_original', 'member_ids': run_ids, 'candidates': [], 'name': 'archive comparison'}
        with db_session() as db:
            preview = build_comparison(db, company_id, 'cTnI', payload)
        assert preview['common_ids'] == run_ids and preview['candidates'] == []
        assert all(member['company_name'] == 'preview owner' for member in preview['members'])
        saved = save_comparison(company_id, 'cTnI', dict(payload, preview_token=preview['preview_token']))
        assert saved['payload']['preview_token'] == preview['preview_token']
        scoped_payload = dict(payload, concentration_range={'minimum': 2.0, 'maximum': None})
        with db_session() as db:
            scoped = build_comparison(db, company_id, 'cTnI', scoped_payload)
        assert scoped['range_ids'] == scoped['range_common_ids'] == [run_ids[1]]
        assert scoped['common_ids'] == run_ids
        archived = save_comparison(company_id, 'cTnI', dict(scoped_payload, preview_token=scoped['preview_token']))
        assert archived['payload']['concentration_range'] == {'minimum': 2.0, 'maximum': None}
        assert archived['payload']['range_ids'] == [run_ids[1]]
        with pytest.raises(ValueError, match='preview changed'):
            save_comparison(company_id, 'cTnI', dict(payload, preview_token=scoped['preview_token']))
        with db_session() as db:
            notebook_baseline = get_batch_notebook(db, batch_id)
        save_batch_notebook(batch_id, {
            'analyte': 'cTnI',
            'profile_id': None,
            'record': {'sample': 'changed record'},
            'notebook_version': notebook_baseline['notebook_version'],
            'memo_version': notebook_baseline['memo_version'],
        })
        with pytest.raises(ValueError, match='preview changed'):
            save_comparison(company_id, 'cTnI', dict(payload, preview_token=preview['preview_token']))


def test_comparison_snapshot_common_ids_confirmation_and_conflict(app):
    with app.test_request_context("/"):
        company_id = create_company("comparison owner", "comparison-password")
        assert unlock(company_id, "comparison-password")
        batch_id, notebook_id, run_ids = _insert_private_members(company_id)
        with write_session() as db:
            failing = db.get(AnalysisRun, run_ids[1])
            failing.result = {**failing.result, "fit_test": {}}

        payload = {
            "name": "explicit gamma comparison",
            "metric": "index_k_adjusted",
            "member_ids": run_ids,
            "candidates": [{"gamma": 0.0}, {"gamma": 0.4}],
        }
        with db_session() as db:
            preview = build_comparison(db, company_id, "cTnI", payload)
        assert preview["baseline"]["setting_id"] is None
        assert preview["baseline"]["version"] is None
        assert preview["baseline"]["value"] == {"gamma": 0.86}
        assert preview["common_ids"] == [run_ids[0]]
        assert [row["member_id"] for row in preview["candidates"][0]["results"]] == run_ids
        assert preview["candidates"][0]["results"][1]["value"] is None
        assert preview["candidates"][0]["results"][1]["error"]

        saved = save_comparison(company_id, "cTnI", payload)
        assert saved["actor"] == f"company:{company_id}"
        assert saved["payload"]["common_ids"] == [run_ids[0]]
        with write_session() as db:
            first = db.get(AnalysisRun, run_ids[0])
            first.result = {"changed": True}
        with db_session() as db:
            loaded = load_comparison(
                db, company_id, "cTnI", saved["id"]
            )
            assert loaded == saved
            assert [row["id"] for row in list_comparisons(db, company_id, "cTnI")] == [
                saved["id"]
            ]

        confirmed = confirm_setting(
            company_id,
            "cTnI",
            {
                "comparison_id": saved["id"],
                "candidate_index": 0,
                "expected_setting_id": None,
                "confirm": True,
            },
        )
        assert confirmed["version"] == 1
        assert confirmed["metric"] == "index_k_adjusted"
        assert confirmed["value"] == {"gamma": 0.0}
        with db_session() as db:
            assert current_settings(db, company_id, "cTnI")[
                "index_k_adjusted"
            ].id == confirmed["id"]
            assert settings_history(db, company_id, "cTnI") == [confirmed]

        with pytest.raises(ValueError, match="current setting changed"):
            confirm_setting(
                company_id,
                "cTnI",
                {
                    "comparison_id": saved["id"],
                    "candidate_index": 1,
                    "expected_setting_id": None,
                    "confirm": True,
                },
            )
        with pytest.raises(ValueError, match="at most 100 cells"):
            with db_session() as db:
                build_comparison(
                    db,
                    company_id,
                    "cTnI",
                    {
                        "metric": "index_k_adjusted",
                        "member_ids": run_ids,
                        "candidates": [{"gamma": 0.5}] * 51,
                    },
                )

        with write_session() as db:
            db.add(
                NotebookRevision(
                    batch_id=batch_id,
                    analyte="recategorized analyte",
                    profile_id=None,
                    record=_notebook_record("recategorized sample"),
                )
            )
        with db_session() as db:
            assert db.get(NotebookRevision, notebook_id) is not None
            assert load_comparison(db, company_id, "cTnI", saved["id"]) == saved

        with write_session() as db:
            db.get(Batch, batch_id).visibility = "deleted"
        with db_session() as db:
            assert load_comparison(db, company_id, "cTnI", saved["id"]) is None
            assert list_comparisons(db, company_id, "cTnI") == []
            assert db.get(ComparisonRecord, saved["id"]) is not None


def test_shared_snapshot_save_and_operator_only_confirmation(app):
    with app.test_request_context("/"):
        company_id = create_company("shared validation", "shared-password")
        assert unlock(company_id, "shared-password")
        batch_id, notebook_id, run_ids = _insert_private_members(company_id)
        copy_id = _insert_shared_copy(
            company_id, batch_id, notebook_id, run_ids[0], "cTnI"
        )
        payload = {
            "metric": "index_k_adjusted",
            "member_ids": [copy_id],
            "candidates": [{"gamma": 0.2}],
        }
        saved = save_comparison(None, "cTnI", payload)
        stored_t50 = save_comparison(
            None,
            "cTnI",
            {
                "metric": "index_t50",
                "member_ids": [copy_id],
                "candidates": [{"mode": "stored"}],
            },
        )
        assert saved["actor"] == f"company:{company_id}"
        with pytest.raises(Forbidden):
            confirm_setting(
                None,
                "cTnI",
                {
                    "comparison_id": saved["id"],
                    "candidate_index": 0,
                    "expected_setting_id": None,
                    "confirm": True,
                },
            )

        with write_session() as db:
            db.add(
                OperatorCredential(
                    id=1,
                    password_hash=generate_password_hash("operator-password"),
                )
            )
        assert unlock_operator("operator-password")
        confirmed = confirm_setting(
            None,
            "cTnI",
            {
                "comparison_id": saved["id"],
                "candidate_index": 0,
                "expected_setting_id": None,
                "confirm": True,
            },
        )
        assert confirmed["actor"] == "operator"
        assert confirmed["value"] == {"gamma": 0.2}
        with pytest.raises(ValueError, match="must use off or manual"):
            confirm_setting(
                None,
                "cTnI",
                {
                    "comparison_id": stored_t50["id"],
                    "candidate_index": 0,
                    "expected_setting_id": None,
                    "confirm": True,
                },
            )
        lock_operator()

        with write_session() as db:
            db.get(SharedCopy, copy_id).active = False
        with db_session() as db:
            assert load_comparison(db, None, "cTnI", saved["id"]) is None
            assert list_comparisons(db, None, "cTnI") == []
            assert db.get(ComparisonRecord, saved["id"]) is not None
