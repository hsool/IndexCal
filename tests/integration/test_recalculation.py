from __future__ import annotations

from collections.abc import Callable

import pytest
from sqlalchemy import func, select
from werkzeug.exceptions import Forbidden
from werkzeug.security import generate_password_hash

from indexcal import create_app
from indexcal import recalculation
from indexcal.auth import can_write, lock, unlock, unlock_operator
from indexcal.db import db_session, write_session
from indexcal.models import (
    AnalysisRun,
    Batch,
    Company,
    DerivedResult,
    OperatorCredential,
    RecalculationJob,
    SettingRevision,
    SourceLog,
)


@pytest.fixture
def app(tmp_path):
    return create_app(
        {
            "DATA_DIR": tmp_path,
            "SECRET_KEY": "recalculation-test",
            "SESSION_COOKIE_SECURE": False,
            "TESTING": True,
        }
    )


def _seed(app, values=(2.5, 4.0)) -> tuple[int, int, list[int]]:
    with app.app_context(), write_session() as db:
        company = Company(
            name="Synthetic owner",
            password_hash=generate_password_hash("test-password"),
        )
        db.add(company)
        db.flush()
        batch = Batch(company_id=company.id, visibility="public")
        db.add(batch)
        db.flush()
        run_ids = []
        for index, value in enumerate(values, 1):
            source = SourceLog(
                company_id=company.id,
                batch_id=batch.id,
                filename=f"synthetic-{index}.json",
                serial="stored-numeric",
                channel=str(index),
                raw_bytes=str(value).encode(),
                sha256=f"{index:064x}",
                concentration=None,
            )
            db.add(source)
            db.flush()
            run = AnalysisRun(
                source_id=source.id,
                company_id=company.id,
                profile_id=None,
                profile_name=None,
                alpha=1.0,
                alpha_mode="manual",
                revision_id=None,
                concentration=None,
                version="synthetic-1",
                repairs=[],
                result={"stored_value": value},
                status="succeeded",
                error=None,
            )
            db.add(run)
            db.flush()
            run_ids.append(run.id)
        setting = SettingRevision(
            company_id=company.id,
            analyte="Synthetic",
            metric="stored_numeric",
            value={"factor": 2.0},
            version=1,
            actor=company.name,
        )
        db.add(setting)
        db.flush()
        return company.id, setting.id, run_ids


def _install_contract(monkeypatch, failed: set[int] | None = None) -> Callable:
    failed = failed if failed is not None else set()

    def current_settings(db, company_id, analyte):
        rows = db.scalars(
            select(SettingRevision)
            .where(
                SettingRevision.company_id == company_id,
                SettingRevision.analyte == analyte,
            )
            .order_by(SettingRevision.version.desc())
        ).all()
        latest = {}
        for row in rows:
            latest.setdefault(row.metric, row)
        return latest

    def load_members(db, company_id, analyte, member_ids):
        if len(member_ids) != len(set(member_ids)):
            raise ValueError("duplicate members")
        members = []
        for member_id in member_ids:
            run = db.get(AnalysisRun, member_id)
            source = db.get(SourceLog, run.source_id) if run is not None else None
            batch = db.get(Batch, source.batch_id) if source is not None else None
            writable = company_id is not None and can_write(db, company_id)
            if (
                run is None
                or source is None
                or batch is None
                or run.company_id != company_id
                or source.company_id != company_id
                or batch.company_id != company_id
                or batch.visibility == "deleted"
                or (batch.visibility == "hidden" and not writable)
                or analyte != "Synthetic"
            ):
                raise ValueError("member is not visible")
            members.append(
                {
                    "id": run.id,
                    "company_id": company_id,
                    "batch_id": batch.id,
                    "source_id": source.id,
                    "run_id": run.id,
                    "copy_id": None,
                    "analyte": analyte,
                    "filename": source.filename,
                    "sha256": source.sha256,
                    "version": run.version,
                    "result": dict(run.result),
                }
            )
        return members

    def member_identity(member):
        return {
            key: member[key]
            for key in (
                "company_id",
                "batch_id",
                "source_id",
                "run_id",
                "copy_id",
                "analyte",
                "filename",
                "sha256",
                "version",
            )
        }

    def evaluate_member(member, metric, value):
        assert metric == "stored_numeric"
        if member["id"] in failed:
            return {"value": None, "error": "synthetic failure", "details": {}}
        return {
            "value": member["result"]["stored_value"] * value["factor"],
            "error": None,
            "details": {"factor": value["factor"]},
        }

    monkeypatch.setattr(recalculation, "current_settings", current_settings)
    monkeypatch.setattr(recalculation, "load_members", load_members)
    monkeypatch.setattr(recalculation, "member_identity", member_identity)
    monkeypatch.setattr(recalculation, "evaluate_member", evaluate_member)
    return evaluate_member


def _unlock(app, company_id):
    assert unlock(company_id, "test-password")


def test_start_requires_authorization_and_current_scoped_setting(app, monkeypatch):
    company_id, setting_id, run_ids = _seed(app)
    _install_contract(monkeypatch)

    with app.test_request_context("/"):
        with pytest.raises(Forbidden):
            recalculation.start_recalculation(
                company_id,
                "Synthetic",
                {"setting_id": setting_id, "member_ids": run_ids},
            )

    with app.test_request_context("/"):
        _unlock(app, company_id)
        job = recalculation.start_recalculation(
            company_id,
            "Synthetic",
            {"setting_id": setting_id, "member_ids": run_ids},
        )
        assert job["actor"] == f"company:{company_id}"
        assert job["status"] == "succeeded"
        assert [item["member_id"] for item in job["items"]] == run_ids
        assert all(item["derived_id"] is not None for item in job["items"])
        with db_session() as db:
            values = list(
                db.scalars(
                    select(DerivedResult.value).order_by(DerivedResult.run_id)
                )
            )
        assert values == [5.0, 8.0]

    with app.app_context(), write_session() as db:
        db.add(
            SettingRevision(
                company_id=company_id,
                analyte="Synthetic",
                metric="stored_numeric",
                value={"factor": 3.0},
                version=2,
                actor="Synthetic owner",
            )
        )
    with app.test_request_context("/"):
        _unlock(app, company_id)
        with pytest.raises(ValueError, match="not current"):
            recalculation.start_recalculation(
                company_id,
                "Synthetic",
                {"setting_id": setting_id, "member_ids": [run_ids[0]]},
            )
        with pytest.raises(ValueError, match="at most 100"):
            recalculation.start_recalculation(
                company_id,
                "Synthetic",
                {"setting_id": setting_id, "member_ids": list(range(1, 102))},
            )
        with pytest.raises(Forbidden):
            recalculation.start_recalculation(
                company_id + 1,
                "Synthetic",
                {"setting_id": setting_id, "member_ids": [run_ids[0]]},
            )


def test_failed_item_retries_without_duplicating_success(app, monkeypatch):
    company_id, setting_id, run_ids = _seed(app)
    failed = {run_ids[1]}
    _install_contract(monkeypatch, failed)

    with app.test_request_context("/"):
        _unlock(app, company_id)
        job = recalculation.start_recalculation(
            company_id,
            "Synthetic",
            {"setting_id": setting_id, "member_ids": run_ids},
        )
        assert job["status"] == "failed"
        assert [item["status"] for item in job["items"]] == ["succeeded", "failed"]
        successful_id = job["items"][0]["derived_id"]
        with db_session() as db:
            assert db.scalar(select(func.count()).select_from(DerivedResult)) == 1

        failed.clear()
        retried = recalculation.retry_recalculation(
            company_id, "Synthetic", job["id"]
        )
        assert retried["status"] == "succeeded"
        assert retried["items"][0]["derived_id"] == successful_id
        with db_session() as db:
            assert db.scalar(select(func.count()).select_from(DerivedResult)) == 2
            derived = db.get(DerivedResult, successful_id)
            assert derived.details['setting_id'] == setting_id
            assert derived.details['actual_value'] == derived.value
            assert derived.details['provenance']['run_id'] == run_ids[0]
            assert derived.details['provenance']['version'] == 'synthetic-1'
            assert derived.details['producer_version'] == recalculation.PRODUCER_VERSION


def test_malformed_evaluation_is_failed_not_stranded(app, monkeypatch):
    company_id, setting_id, run_ids = _seed(app, values=(3.0,))
    _install_contract(monkeypatch)
    monkeypatch.setattr(recalculation, 'evaluate_member', lambda *_args: {'value': 3.0})
    with app.test_request_context('/'):
        _unlock(app, company_id)
        result = recalculation.start_recalculation(company_id, 'Synthetic', {'setting_id': setting_id, 'member_ids': run_ids})
        assert result['status'] == 'failed'
        assert result['items'][0]['status'] == 'failed'
        assert result['items'][0]['derived_id'] is None


def test_auth_loss_interrupts_job_and_new_grant_can_retry(app, monkeypatch):
    company_id, setting_id, run_ids = _seed(app)
    evaluate = _install_contract(monkeypatch)
    with app.app_context(), write_session() as db:
        db.add(OperatorCredential(id=1, password_hash=generate_password_hash('operator-password')))
    with app.test_request_context('/'):
        assert unlock_operator('operator-password')
        with pytest.raises(Forbidden):
            recalculation.start_recalculation(company_id, 'Synthetic', {'setting_id': setting_id, 'member_ids': run_ids})
        _unlock(app, company_id)

        def lose_grant(member, metric, value):
            with db_session() as db:
                job_id = db.scalar(select(RecalculationJob.id))
            with pytest.raises(ValueError, match='already in progress'):
                recalculation.retry_recalculation(company_id, 'Synthetic', job_id)
            lock()
            return evaluate(member, metric, value)

        monkeypatch.setattr(recalculation, 'evaluate_member', lose_grant)
        with pytest.raises(Forbidden):
            recalculation.start_recalculation(company_id, 'Synthetic', {'setting_id': setting_id, 'member_ids': run_ids})
        with db_session() as db:
            job = db.scalar(select(RecalculationJob))
            job_id = job.id
            assert job.status == 'interrupted'
            assert {item['status'] for item in job.items} == {'interrupted'}
            assert db.scalar(select(func.count()).select_from(DerivedResult)) == 0
        _unlock(app, company_id)
        monkeypatch.setattr(recalculation, 'evaluate_member', evaluate)
        assert recalculation.retry_recalculation(company_id, 'Synthetic', job_id)['status'] == 'succeeded'


def test_setting_change_during_compute_is_not_published(app, monkeypatch):
    company_id, setting_id, run_ids = _seed(app, values=(3.0,))
    base_evaluate = _install_contract(monkeypatch)
    changed = False

    def change_setting(member, metric, value):
        nonlocal changed
        if not changed:
            changed = True
            with write_session() as db:
                db.add(
                    SettingRevision(
                        company_id=company_id,
                        analyte="Synthetic",
                        metric="stored_numeric",
                        value={"factor": 4.0},
                        version=2,
                        actor="Synthetic owner",
                    )
                )
        return base_evaluate(member, metric, value)

    monkeypatch.setattr(recalculation, "evaluate_member", change_setting)
    with app.test_request_context("/"):
        _unlock(app, company_id)
        job = recalculation.start_recalculation(
            company_id,
            "Synthetic",
            {"setting_id": setting_id, "member_ids": run_ids},
        )
        assert job["status"] == "interrupted"
        assert job["items"][0]["derived_id"] is None
        assert "no longer current" in job["items"][0]["error"]
        with db_session() as db:
            assert db.scalar(select(func.count()).select_from(DerivedResult)) == 0
        with pytest.raises(ValueError, match="no longer current"):
            recalculation.retry_recalculation(
                company_id, "Synthetic", job["id"]
            )


def test_restart_recovery_marks_and_retries_interrupted_work(app, monkeypatch):
    company_id, setting_id, run_ids = _seed(app, values=(6.0,))
    _install_contract(monkeypatch)
    with app.test_request_context("/"):
        _unlock(app, company_id)
        with write_session() as db:
            member = recalculation.load_members(
                db, company_id, "Synthetic", run_ids
            )[0]
            pending = RecalculationJob(
                setting_id=setting_id,
                actor="Synthetic owner",
                status="running",
                items=[
                    {
                        "member_id": run_ids[0],
                        "identity": recalculation.member_identity(member),
                        "status": "running",
                        "error": None,
                        "derived_id": None,
                    }
                ],
            )
            db.add(pending)
            db.flush()
            job_id = pending.id

    with app.app_context():
        recalculation.recover_recalculations()
        with db_session() as db:
            recovered = db.get(RecalculationJob, job_id)
            assert recovered.status == "interrupted"
            assert recovered.items[0]["status"] == "interrupted"
            assert "restart" in recovered.items[0]["error"]

    with app.test_request_context("/"):
        _unlock(app, company_id)
        retried = recalculation.retry_recalculation(
            company_id, "Synthetic", job_id
        )
        assert retried["status"] == "succeeded"

    with app.app_context(), write_session() as db:
        run = db.get(AnalysisRun, run_ids[0])
        source = db.get(SourceLog, run.source_id)
        batch = db.get(Batch, source.batch_id)
        batch.visibility = "deleted"
    with app.test_request_context("/"):
        with db_session() as db:
            assert (
                recalculation.get_recalculation(
                    db, company_id, "Synthetic", job_id
                )
                is None
            )
            assert recalculation.list_recalculations(
                db, company_id, "Synthetic"
            ) == []
