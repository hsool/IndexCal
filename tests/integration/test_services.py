from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import func, select
from werkzeug.exceptions import Forbidden

from indexcal import basis_worker, create_app
from indexcal.auth import create_company, require_write, rotate_password, unlock
from indexcal.basis import get_confirmed_basis
from indexcal.db import db_session, init_db, write_session
from indexcal.models import (
    AnalysisRun,
    Batch,
    BatchItem,
    CalibrationMember,
    CalibrationRevision,
    Profile,
    SourceLog,
)
from indexcal import services


def _raw(second: int = 0, test: float = 1.0, ref: float = 2.0) -> bytes:
    return (
        "DATE,TIME,SEQ_NUM,TEST,RET\n"
        f"2026-12-08,17:25:{second:02d},1,{test},{ref}\n"
    ).encode()


def _filename(serial: str = "23003560002", channel: str = "CH1", second: int = 0) -> str:
    return f"LOG_{serial}_{channel}_20261208_1725{second:02d}.csv"


@pytest.fixture
def app(tmp_path):
    application = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "integration-test-secret",
            "DATA_DIR": tmp_path,
            "WTF_CSRF_ENABLED": False,
            "SESSION_COOKIE_SECURE": False,
        }
    )
    init_db(application)
    return application


def _company_and_profile(name: str, password: str = "correct horse") -> tuple[int, int]:
    company_id = create_company(name, password)
    unlock(company_id, password)
    with write_session() as db:
        require_write(db, company_id)
        profile = Profile(company_id=company_id, name=f"{name} operator")
        db.add(profile)
        db.flush()
        return company_id, profile.id


def _fake_result(log, alpha: float, calibrated: bool):
    return {
        "filename": log.filename,
        "alpha": alpha,
        "calibrated": calibrated,
        "warnings": [],
    }


def _confirm_candidate_basis(app, company_id: int) -> None:
    for _ in range(100):
        cycle = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner=f"services-test-{company_id}",
            company_id=company_id,
        )
        if cycle.cutovers == 1:
            return
    raise AssertionError("candidate basis did not become confirmed")


def test_upload_freezes_latest_revision_and_isolates_item_failures(
    app, monkeypatch
):
    with app.test_request_context("/"):
        company_id, profile_id = _company_and_profile("Acme")
        first_revision = services.publish_manual(
            company_id, profile_id, "23003560002", "CH1", 1.1
        )
        _confirm_candidate_basis(app, company_id)
        published_during_fit: list[int] = []

        def analyze_with_concurrent_revision(log, alpha, calibrated):
            if not published_during_fit:
                published_during_fit.append(
                    services.publish_manual(
                        company_id,
                        profile_id,
                        "23003560002",
                        "CH1",
                        1.2,
                        "published after admission",
                    )
                )
            if log.filename == _filename(second=3):
                raise ValueError("synthetic fitting failure")
            return _fake_result(log, alpha, calibrated)

        monkeypatch.setattr(services, "analyze", analyze_with_concurrent_revision)
        good_one = _raw(0)
        good_two = _raw(1, 1.5, 2.5)
        broken = b"DATE,TIME,SEQ_NUM,TEST,RET\nnot,a,valid,row\n"
        batch_id = services.upload_analysis(
            company_id,
            profile_id,
            [
                {"filename": _filename(second=0), "raw": good_one, "alpha_mode": "latest"},
                {"filename": _filename(second=1), "raw": good_two, "alpha_mode": "latest"},
                {"filename": _filename(second=2), "raw": broken, "alpha_mode": "latest"},
                {"filename": _filename(second=3), "raw": _raw(3), "alpha_mode": "latest"},
                {"filename": "FIT_23003560002_CH1.csv", "raw": b"fit"},
            ],
        )

        with db_session() as db:
            items = db.scalars(
                select(BatchItem)
                .where(BatchItem.batch_id == batch_id)
                .order_by(BatchItem.id)
            ).all()
            assert [item.status for item in items] == [
                "succeeded",
                "succeeded",
                "failed",
                "failed",
                "failed",
            ]
            assert items[2].source_id is not None
            assert items[2].run_id is not None
            assert "synthetic fitting failure" in items[3].error
            assert items[4].source_id is None
            assert items[4].run_id is None
            assert "invalid filename" in items[4].error

            runs = db.scalars(
                select(AnalysisRun)
                .where(AnalysisRun.company_id == company_id)
                .order_by(AnalysisRun.id)
            ).all()
            assert len(runs) == 4
            assert {run.alpha for run in runs} == {1.1}
            assert {run.revision_id for run in runs} == {first_revision}
            assert runs[0].result["calibrated"] is True
            assert runs[-1].result is None
            assert "synthetic fitting failure" in runs[-1].error

            sources = db.scalars(
                select(SourceLog)
                .where(SourceLog.company_id == company_id)
                .order_by(SourceLog.id)
            ).all()
            assert len(sources) == 4
            assert sources[0].raw_bytes == good_one
            assert sources[0].sha256 == hashlib.sha256(good_one).hexdigest()
            assert sources[2].raw_bytes == broken
            assert sources[2].observed_start is None
            assert {source.batch_id for source in sources} == {batch_id}
            assert all(source.company_id == company_id for source in sources)
        assert len(published_during_fit) == 1
        with db_session() as db:
            before_cutover = get_confirmed_basis(db, company_id).calibration_for(
                "23003560002", "CH1"
            )
            assert before_cutover is not None
            assert before_cutover.revision_id == first_revision
        _confirm_candidate_basis(app, company_id)
        with db_session() as db:
            after_cutover = get_confirmed_basis(db, company_id).calibration_for(
                "23003560002", "CH1"
            )
            assert after_cutover is not None
            assert after_cutover.revision_id == published_during_fit[0]


def test_upload_limits_and_cross_company_references_write_nothing(app, monkeypatch):
    monkeypatch.setattr(services, "analyze", _fake_result)
    app.config["MAX_FILES"] = 1
    with app.test_request_context("/"):
        company_a, profile_a = _company_and_profile("Company A", "password-a")
        company_b, profile_b = _company_and_profile("Company B", "password-b")
        unlock(company_b, "password-b")
        foreign_revision = services.publish_manual(
            company_b, profile_b, "23003560002", "CH1", 1.3
        )
        unlock(company_a, "password-a")

        with pytest.raises(ValueError, match="at most 1 files"):
            services.upload_analysis(
                company_a,
                profile_a,
                [
                    {"filename": _filename(second=0), "raw": _raw(0)},
                    {"filename": _filename(second=1), "raw": _raw(1)},
                ],
            )
        with pytest.raises(ValueError, match="profile does not belong"):
            services.upload_analysis(
                company_a,
                profile_b,
                [{"filename": _filename(), "raw": _raw()}],
            )
        with db_session() as db:
            assert db.scalar(
                select(func.count(Batch.id)).where(Batch.company_id == company_a)
            ) == 0
            assert db.scalar(
                select(func.count(SourceLog.id)).where(
                    SourceLog.company_id == company_a
                )
            ) == 0

        failed_batch = services.upload_analysis(company_a, profile_a, [{
            'filename': _filename(), 'raw': _raw(), 'alpha_mode': 'history', 'revision_id': foreign_revision,
        }])
        with db_session() as db:
            item = db.scalar(select(BatchItem).where(BatchItem.batch_id == failed_batch))
            assert item.status == 'failed' and item.run_id is None and item.source_id is not None
            assert 'does not match' in item.error


def test_file_local_options_and_invalid_filename_date_preserve_siblings(app, monkeypatch):
    monkeypatch.setattr(services, 'analyze', _fake_result)
    with app.test_request_context('/'):
        company, profile = _company_and_profile('file-local')
        batch_id = services.upload_analysis(company, profile, [
            {'filename': _filename(), 'raw': _raw(), 'concentration': 'bad'},
            {'filename': 'LOG_23003560002_CH1_20260230_170000.csv', 'raw': _raw()},
            {'filename': _filename(second=1), 'raw': _raw(), 'alpha_mode': 'manual', 'alpha': '-1'},
            {'filename': _filename(second=2), 'raw': _raw()},
        ])
        with db_session() as db:
            items = db.scalars(select(BatchItem).where(BatchItem.batch_id == batch_id).order_by(BatchItem.id)).all()
            assert [i.status for i in items] == ['failed', 'failed', 'failed', 'succeeded']
            assert all(i.source_id is not None for i in items)
            assert items[0].run_id is None and items[2].run_id is None
            assert db.get(SourceLog, items[1].source_id).raw_bytes == _raw()


def test_chunked_batch_returns_ordered_item_ids_and_enforces_capacity(
    app, monkeypatch
):
    monkeypatch.setattr(services, "analyze", _fake_result)
    app.config["MAX_BATCH_ITEMS"] = 3
    with app.test_request_context("/"):
        company_id, profile_id = _company_and_profile("Chunked")
        batch_id = services.create_analysis_batch(company_id)

        first_batch_id, first_item_ids = services.upload_analysis(
            company_id,
            profile_id,
            [
                {"filename": _filename(second=0), "raw": _raw(0)},
                {"filename": _filename(second=1), "raw": _raw(1)},
            ],
            batch_id=batch_id,
            return_items=True,
        )
        second_batch_id, second_item_ids = services.upload_analysis(
            company_id,
            profile_id,
            [{"filename": _filename(second=2), "raw": _raw(2)}],
            batch_id=batch_id,
            return_items=True,
        )

        assert first_batch_id == second_batch_id == batch_id
        assert len(first_item_ids) == 2
        assert len(second_item_ids) == 1
        with db_session() as db:
            items = db.scalars(
                select(BatchItem)
                .where(BatchItem.batch_id == batch_id)
                .order_by(BatchItem.id)
            ).all()
            assert [item.id for item in items] == first_item_ids + second_item_ids
            assert [item.status for item in items] == [
                "succeeded",
                "succeeded",
                "succeeded",
            ]
            source_count = db.scalar(select(func.count(SourceLog.id)))
            run_count = db.scalar(select(func.count(AnalysisRun.id)))

        with pytest.raises(ValueError, match="at most 3 items"):
            services.upload_analysis(
                company_id,
                profile_id,
                [{"filename": _filename(second=3), "raw": _raw(3)}],
                batch_id=batch_id,
            )
        with db_session() as db:
            assert db.scalar(
                select(func.count(BatchItem.id)).where(
                    BatchItem.batch_id == batch_id
                )
            ) == 3
            assert db.scalar(select(func.count(SourceLog.id))) == source_count
            assert db.scalar(select(func.count(AnalysisRun.id))) == run_count


def test_retry_reuses_item_id_preserves_old_records_and_successful_sibling(
    app, monkeypatch
):
    with app.test_request_context("/"):
        company_id, profile_id = _company_and_profile("Retry")

        def fail_second(log, alpha, calibrated):
            if log.filename == _filename(second=1):
                raise ValueError("first attempt failed")
            return _fake_result(log, alpha, calibrated)

        monkeypatch.setattr(services, "analyze", fail_second)
        batch_id, item_ids = services.upload_analysis(
            company_id,
            profile_id,
            [
                {"filename": _filename(second=0), "raw": _raw(0)},
                {"filename": _filename(second=1), "raw": _raw(1)},
            ],
            return_items=True,
        )
        success_item_id, retry_item_id = item_ids
        with db_session() as db:
            success_item = db.get(BatchItem, success_item_id)
            failed_item = db.get(BatchItem, retry_item_id)
            success_source_id = success_item.source_id
            success_run_id = success_item.run_id
            success_result = dict(db.get(AnalysisRun, success_run_id).result)
            old_source_id = failed_item.source_id
            old_run_id = failed_item.run_id
            assert failed_item.status == "failed"
            assert db.get(SourceLog, old_source_id).batch_id == batch_id

        invalid_batch_id, invalid_item_ids = services.upload_analysis(
            company_id,
            profile_id,
            [
                {
                    "filename": "not-a-log.csv",
                    "raw": b"invalid retry",
                    "retry_item_id": retry_item_id,
                }
            ],
            batch_id=batch_id,
            return_items=True,
        )
        assert invalid_batch_id == batch_id
        assert invalid_item_ids == [retry_item_id]
        with db_session() as db:
            item = db.get(BatchItem, retry_item_id)
            assert item.status == "failed"
            assert item.source_id is None
            assert item.run_id is None
            assert "invalid filename" in item.error
            assert db.get(SourceLog, old_source_id).raw_bytes == _raw(1)
            assert db.get(AnalysisRun, old_run_id).status == "failed"

        _, option_item_ids = services.upload_analysis(
            company_id,
            profile_id,
            [
                {
                    "filename": _filename(second=2),
                    "raw": _raw(2),
                    "concentration": "invalid",
                    "retry_item_id": retry_item_id,
                }
            ],
            batch_id=batch_id,
            return_items=True,
        )
        assert option_item_ids == [retry_item_id]
        with db_session() as db:
            item = db.get(BatchItem, retry_item_id)
            invalid_option_source_id = item.source_id
            assert invalid_option_source_id is not None
            assert db.get(SourceLog, invalid_option_source_id).batch_id == batch_id
            assert item.run_id is None
            assert item.status == "failed"
            assert "concentration" in item.error

        with write_session() as db:
            require_write(db, company_id)
            db.get(BatchItem, retry_item_id).status = "interrupted"

        monkeypatch.setattr(services, "analyze", _fake_result)
        retried_batch_id, retried_item_ids = services.upload_analysis(
            company_id,
            profile_id,
            [
                {
                    "filename": _filename(second=3),
                    "raw": _raw(3, 3.0, 4.0),
                    "retry_item_id": retry_item_id,
                }
            ],
            batch_id=batch_id,
            return_items=True,
        )
        assert retried_batch_id == batch_id
        assert retried_item_ids == [retry_item_id]

        with db_session() as db:
            items = db.scalars(
                select(BatchItem)
                .where(BatchItem.batch_id == batch_id)
                .order_by(BatchItem.id)
            ).all()
            assert [item.id for item in items] == item_ids
            success_item, retried_item = items
            assert success_item.source_id == success_source_id
            assert success_item.run_id == success_run_id
            assert success_item.status == "succeeded"
            assert db.get(SourceLog, success_source_id).raw_bytes == _raw(0)
            assert db.get(AnalysisRun, success_run_id).result == success_result
            assert retried_item.status == "succeeded"
            assert retried_item.source_id not in {
                old_source_id,
                invalid_option_source_id,
            }
            assert retried_item.run_id != old_run_id
            assert db.get(SourceLog, old_source_id).raw_bytes == _raw(1)
            assert db.get(SourceLog, old_source_id).batch_id == batch_id
            assert db.get(SourceLog, invalid_option_source_id) is not None
            assert db.get(SourceLog, invalid_option_source_id).batch_id == batch_id
            assert db.get(SourceLog, retried_item.source_id).batch_id == batch_id
            assert db.get(AnalysisRun, old_run_id).status == "failed"


def test_retry_validation_and_batch_authorization_write_nothing(app, monkeypatch):
    monkeypatch.setattr(services, "analyze", _fake_result)
    with app.test_request_context("/"):
        company_a, profile_a = _company_and_profile(
            "Batch owner", "owner-password"
        )
        batch_a, item_ids = services.upload_analysis(
            company_a,
            profile_a,
            [
                {"filename": _filename(second=0), "raw": _raw(0)},
                {"filename": "failed.csv", "raw": b"failed"},
            ],
            return_items=True,
        )
        success_id, failed_id = item_ids
        other_batch, other_item_ids = services.upload_analysis(
            company_a,
            profile_a,
            [{"filename": "other-failed.csv", "raw": b"failed"}],
            return_items=True,
        )

        with pytest.raises(ValueError, match="must not be duplicated"):
            services.upload_analysis(
                company_a,
                profile_a,
                [
                    {
                        "filename": _filename(second=1),
                        "raw": _raw(1),
                        "retry_item_id": failed_id,
                    },
                    {
                        "filename": _filename(second=2),
                        "raw": _raw(2),
                        "retry_item_id": failed_id,
                    },
                ],
                batch_id=batch_a,
            )
        with pytest.raises(ValueError, match="failed or interrupted"):
            services.upload_analysis(
                company_a,
                profile_a,
                [
                    {
                        "filename": _filename(second=1),
                        "raw": _raw(1),
                        "retry_item_id": success_id,
                    }
                ],
                batch_id=batch_a,
            )
        with write_session() as db:
            require_write(db, company_a)
            db.get(BatchItem, failed_id).status = "pending"
        with pytest.raises(ValueError, match="failed or interrupted"):
            services.upload_analysis(
                company_a,
                profile_a,
                [
                    {
                        "filename": _filename(second=1),
                        "raw": _raw(1),
                        "retry_item_id": failed_id,
                    }
                ],
                batch_id=batch_a,
            )
        with write_session() as db:
            require_write(db, company_a)
            db.get(BatchItem, failed_id).status = "failed"
        with pytest.raises(ValueError, match="does not belong to the batch"):
            services.upload_analysis(
                company_a,
                profile_a,
                [
                    {
                        "filename": _filename(second=1),
                        "raw": _raw(1),
                        "retry_item_id": other_item_ids[0],
                    }
                ],
                batch_id=batch_a,
            )
        with pytest.raises(ValueError, match="requires an existing batch_id"):
            services.upload_analysis(
                company_a,
                profile_a,
                [
                    {
                        "filename": _filename(second=1),
                        "raw": _raw(1),
                        "retry_item_id": failed_id,
                    }
                ],
            )

        with db_session() as db:
            owner_source_count = db.scalar(
                select(func.count(SourceLog.id)).where(
                    SourceLog.company_id == company_a
                )
            )
            owner_item_count = db.scalar(
                select(func.count(BatchItem.id))
                .join(Batch, Batch.id == BatchItem.batch_id)
                .where(Batch.company_id == company_a)
            )

        company_b, profile_b = _company_and_profile(
            "Other company", "other-password"
        )
        batch_b = services.create_analysis_batch(company_b)
        with pytest.raises(Forbidden):
            services.create_analysis_batch(company_a)
        with pytest.raises(Forbidden):
            services.upload_analysis(
                company_a,
                profile_a,
                [{"filename": _filename(second=3), "raw": _raw(3)}],
                batch_id=batch_a,
            )
        with pytest.raises(ValueError, match="batch does not belong"):
            services.upload_analysis(
                company_b,
                profile_b,
                [{"filename": _filename(second=3), "raw": _raw(3)}],
                batch_id=batch_a,
            )
        with pytest.raises(ValueError, match="does not belong to the batch"):
            services.upload_analysis(
                company_b,
                profile_b,
                [
                    {
                        "filename": _filename(second=3),
                        "raw": _raw(3),
                        "retry_item_id": failed_id,
                    }
                ],
                batch_id=batch_b,
            )

        with db_session() as db:
            assert db.scalar(
                select(func.count(SourceLog.id)).where(
                    SourceLog.company_id == company_a
                )
            ) == owner_source_count
            assert db.scalar(
                select(func.count(BatchItem.id))
                .join(Batch, Batch.id == BatchItem.batch_id)
                .where(Batch.company_id == company_a)
            ) == owner_item_count
            assert db.scalar(
                select(func.count(BatchItem.id)).where(
                    BatchItem.batch_id == batch_b
                )
            ) == 0
            assert db.get(Batch, other_batch).company_id == company_a


def test_reanalysis_uses_same_source_and_preserves_old_snapshots(app, monkeypatch):
    monkeypatch.setattr(services, "analyze", _fake_result)
    with app.test_request_context("/"):
        company_id, profile_id = _company_and_profile("Reanalysis")
        batch_id = services.upload_analysis(
            company_id,
            profile_id,
            [
                {
                    "filename": _filename(),
                    "raw": _raw(),
                    "concentration": 2.5,
                    "alpha_mode": "manual",
                    "alpha": 1.25,
                }
            ],
        )
        with db_session() as db:
            original = db.scalar(
                select(AnalysisRun).join(
                    BatchItem, BatchItem.run_id == AnalysisRun.id
                ).where(BatchItem.batch_id == batch_id)
            )
            original_id = original.id
            source_id = original.source_id
            old_result = dict(original.result)

        with write_session() as db:
            require_write(db, company_id)
            db.get(Profile, profile_id).name = "Renamed operator"
        services.set_concentration(source_id, 0)
        previous_id = services.reanalyze(
            original_id, profile_id, alpha_mode="previous"
        )
        latest_revision = services.publish_manual(
            company_id, profile_id, "23003560002", "CH1", 1.5
        )
        before_cutover_id = services.reanalyze(
            original_id, profile_id, alpha_mode="latest"
        )
        _confirm_candidate_basis(app, company_id)
        latest_id = services.reanalyze(original_id, profile_id, alpha_mode="latest")
        wrong_channel = services.publish_manual(
            company_id, profile_id, "23003560002", "CH2", 1.8
        )

        with db_session() as db:
            count_before = db.scalar(select(func.count(AnalysisRun.id)))
        with pytest.raises(ValueError, match="does not match"):
            services.reanalyze(
                original_id,
                profile_id,
                alpha_mode="history",
                revision_id=wrong_channel,
            )
        with db_session() as db:
            assert db.scalar(select(func.count(AnalysisRun.id))) == count_before
            original = db.get(AnalysisRun, original_id)
            previous = db.get(AnalysisRun, previous_id)
            before_cutover = db.get(AnalysisRun, before_cutover_id)
            latest = db.get(AnalysisRun, latest_id)
            source = db.get(SourceLog, source_id)

            assert source.concentration == 0
            assert original.concentration == 2.5
            assert original.alpha == 1.25
            assert original.alpha_mode == "manual"
            assert original.profile_name == "Reanalysis operator"
            assert original.result == old_result

            assert previous.parent_id == original.id
            assert previous.source_id == original.source_id
            assert previous.profile_name == "Renamed operator"
            assert previous.alpha_mode == "previous"
            assert previous.alpha == original.alpha
            assert previous.concentration == 0
            assert previous.result["calibrated"] is True

            assert before_cutover.parent_id == original.id
            assert before_cutover.source_id == original.source_id
            assert before_cutover.alpha_mode == "latest"
            assert before_cutover.alpha == 1
            assert before_cutover.revision_id is None
            assert before_cutover.result["calibrated"] is False

            assert latest.parent_id == original.id
            assert latest.source_id == original.source_id
            assert latest.profile_name == "Renamed operator"
            assert latest.alpha == 1.5
            assert latest.revision_id == latest_revision
            assert latest.concentration == 0


def test_blank_publication_groups_keys_and_keeps_member_provenance(
    app, monkeypatch
):
    def fake_member(log):
        alpha = 1.1 if log.channel == "CH1" else 1.4
        return {"t50_test": 10.0, "t50_ref": 10.0 * alpha, "alpha": alpha}

    monkeypatch.setattr(services, "calibration_member", fake_member)
    with app.test_request_context("/"):
        company_id, profile_id = _company_and_profile("Blank")
        revision_ids = services.publish_blank(
            company_id,
            profile_id,
            [
                {"filename": _filename(channel="CH1", second=0), "raw": _raw(0)},
                {"filename": _filename(channel="CH1", second=1), "raw": _raw(1)},
                {"filename": _filename(channel="CH2", second=2), "raw": _raw(2)},
            ],
        )
        assert len(revision_ids) == 2

        with db_session() as db:
            revisions = [db.get(CalibrationRevision, value) for value in revision_ids]
            by_channel = {revision.channel: revision for revision in revisions}
            assert by_channel["CH1"].n == 2
            assert by_channel["CH1"].alpha == 1.1
            assert by_channel["CH1"].sd == 0
            assert by_channel["CH2"].n == 1
            assert by_channel["CH2"].alpha == 1.4
            members = db.scalars(
                select(CalibrationMember).where(
                    CalibrationMember.revision_id.in_(revision_ids)
                )
            ).all()
            assert len(members) == 3
            assert all(member.result["repairs"] == [] for member in members)
            assert all(db.get(SourceLog, member.source_id) is not None for member in members)
            assert all(
                db.get(SourceLog, member.source_id).batch_id is None
                for member in members
            )
            revision_count = db.scalar(select(func.count(CalibrationRevision.id)))
            source_count = db.scalar(select(func.count(SourceLog.id)))

        with pytest.raises(ValueError, match="cannot be used for blank calibration"):
            services.publish_blank(
                company_id,
                profile_id,
                [
                    {"filename": _filename(channel="CH1", second=3), "raw": _raw(3)},
                    {
                        "filename": _filename(channel="CH1", second=4),
                        "raw": b"broken",
                    },
                ],
            )
        with db_session() as db:
            assert db.scalar(select(func.count(CalibrationRevision.id))) == revision_count
            assert db.scalar(select(func.count(SourceLog.id))) == source_count


def test_manual_validation_and_unauthorized_source_update(app, monkeypatch):
    monkeypatch.setattr(services, "analyze", _fake_result)
    with app.test_request_context("/"):
        company_a, profile_a = _company_and_profile("Owner", "owner-password")
        batch_id = services.upload_analysis(
            company_a,
            profile_a,
            [{"filename": _filename(), "raw": _raw()}],
        )
        with db_session() as db:
            source_id = db.scalar(
                select(BatchItem.source_id).where(BatchItem.batch_id == batch_id)
            )
        with pytest.raises(ValueError, match="positive finite"):
            services.publish_manual(
                company_a, profile_a, "23003560002", "CH1", float("nan")
            )
        with pytest.raises(ValueError, match="non-negative"):
            services.set_concentration(source_id, -1)

        _company_and_profile("Intruder", "intruder-password")
        with pytest.raises(Forbidden):
            services.set_concentration(source_id, 3)
        with db_session() as db:
            assert db.get(SourceLog, source_id).concentration is None


def test_batch_memo_rejects_xlsx_invalid_characters(app):
    with app.test_request_context("/"):
        company_id, _profile_id = _company_and_profile("Memo validation")
        batch_id = services.create_analysis_batch(
            company_id, "탭\t줄바꿈\n캐리지\r리턴"
        )

        for invalid_character in (
            chr(0),
            chr(0x08),
            chr(0x0B),
            chr(0x0C),
            chr(0x0E),
            chr(0x1F),
            chr(0xD800),
            chr(0xFFFE),
            chr(0xFFFF),
        ):
            with pytest.raises(ValueError, match="허용되지 않는 문자"):
                services.set_batch_memo(
                    batch_id, f"invalid{invalid_character}memo"
                )

        with db_session() as db:
            batch = db.get(Batch, batch_id)
            assert batch.memo == "탭\t줄바꿈\n캐리지\r리턴"
            assert batch.visibility == "public"


def test_batch_visibility_requires_grant_and_rejects_active_work(
    app, monkeypatch
):
    monkeypatch.setattr(services, "analyze", _fake_result)
    with app.test_request_context("/"):
        company_id, profile_id = _company_and_profile(
            "Visibility owner", "owner-password"
        )
        batch_id = services.upload_analysis(
            company_id,
            profile_id,
            [{"filename": _filename(), "raw": _raw()}],
        )
        with db_session() as db:
            item = db.scalar(
                select(BatchItem).where(BatchItem.batch_id == batch_id)
            )
            item_id = item.id
            run_id = item.run_id
            source_id = item.source_id
            assert db.get(SourceLog, source_id).batch_id == batch_id

        _company_and_profile("Visibility intruder", "intruder-password")
        with pytest.raises(Forbidden):
            services.set_batch_visibility(batch_id, "hidden")
        with db_session() as db:
            assert db.get(Batch, batch_id).visibility == "public"

        unlock(company_id, "owner-password")
        with pytest.raises(ValueError, match="public, hidden, or deleted"):
            services.set_batch_visibility(batch_id, "private")

        with write_session() as db:
            require_write(db, company_id)
            db.get(AnalysisRun, run_id).status = "pending"
        with pytest.raises(ValueError, match="pending or running"):
            services.set_batch_visibility(batch_id, "hidden")

        with write_session() as db:
            require_write(db, company_id)
            db.get(AnalysisRun, run_id).status = "succeeded"
            db.get(BatchItem, item_id).status = "running"
        with pytest.raises(ValueError, match="pending or running"):
            services.set_batch_visibility(batch_id, "deleted")

        with write_session() as db:
            require_write(db, company_id)
            db.get(BatchItem, item_id).status = "succeeded"
        services.set_batch_visibility(batch_id, "hidden")
        services.set_batch_memo(batch_id, "hidden remains editable")
        services.set_concentration(source_id, 2)
        child_id = services.reanalyze(run_id, profile_id)
        services.upload_analysis(
            company_id,
            profile_id,
            [{"filename": _filename(second=1), "raw": _raw(1)}],
            batch_id=batch_id,
        )
        services.set_batch_visibility(batch_id, "public")

        with db_session() as db:
            assert db.get(Batch, batch_id).visibility == "public"
            assert db.get(Batch, batch_id).memo == "hidden remains editable"
            assert db.get(SourceLog, source_id).concentration == 2
            assert db.get(AnalysisRun, child_id).source_id == source_id
            assert db.get(SourceLog, source_id).batch_id == batch_id


def test_deleted_batch_rejects_writes_without_deleting_history(
    app, monkeypatch
):
    monkeypatch.setattr(services, "analyze", _fake_result)
    with app.test_request_context("/"):
        company_id, profile_id = _company_and_profile("Deleted batch")
        batch_id, item_ids = services.upload_analysis(
            company_id,
            profile_id,
            [{"filename": _filename(), "raw": _raw()}],
            return_items=True,
        )
        with db_session() as db:
            item = db.get(BatchItem, item_ids[0])
            source_id = item.source_id
            run_id = item.run_id
            source_count = db.scalar(select(func.count(SourceLog.id)))
            run_count = db.scalar(select(func.count(AnalysisRun.id)))
            raw_bytes = db.get(SourceLog, source_id).raw_bytes

        services.set_batch_visibility(batch_id, "deleted")

        with pytest.raises(ValueError):
            services.set_batch_memo(batch_id, "cannot change")
        with pytest.raises(ValueError):
            services.upload_analysis(
                company_id,
                profile_id,
                [{"filename": _filename(second=1), "raw": _raw(1)}],
                batch_id=batch_id,
            )
        with pytest.raises(ValueError):
            services.upload_analysis(
                company_id,
                profile_id,
                [
                    {
                        "filename": _filename(second=1),
                        "raw": _raw(1),
                        "retry_item_id": item_ids[0],
                    }
                ],
                batch_id=batch_id,
            )
        with pytest.raises(ValueError):
            services.reanalyze(run_id, profile_id)
        with pytest.raises(ValueError):
            services.set_concentration(source_id, 1)
        with pytest.raises(ValueError, match="cannot be changed"):
            services.set_batch_visibility(batch_id, "public")

        with db_session() as db:
            assert db.get(Batch, batch_id).visibility == "deleted"
            assert db.get(BatchItem, item_ids[0]).source_id == source_id
            assert db.get(SourceLog, source_id).raw_bytes == raw_bytes
            assert db.get(SourceLog, source_id).batch_id == batch_id
            assert db.scalar(select(func.count(SourceLog.id))) == source_count
            assert db.scalar(select(func.count(AnalysisRun.id))) == run_count


def test_credential_revocation_during_analysis_interrupts_without_result(
    app, monkeypatch
):
    with app.test_request_context("/"):
        old_password = "initial-password"
        company_id, profile_id = _company_and_profile(
            "Revocation", old_password
        )

        def revoke_during_analysis(log, alpha, calibrated):
            rotate_password(company_id, old_password, "replacement-password")
            return _fake_result(log, alpha, calibrated)

        monkeypatch.setattr(services, "analyze", revoke_during_analysis)
        batch_id = services.upload_analysis(
            company_id,
            profile_id,
            [{"filename": _filename(), "raw": _raw()}],
        )

        with db_session() as db:
            item = db.scalar(
                select(BatchItem).where(BatchItem.batch_id == batch_id)
            )
            run = db.get(AnalysisRun, item.run_id)
            assert item.status == "interrupted"
            assert run.status == "interrupted"
            assert item.error == run.error
            assert "write authorization changed" in run.error
            assert run.result is None


def test_recover_interrupted_marks_only_incomplete_records(app, monkeypatch):
    monkeypatch.setattr(services, "analyze", _fake_result)
    with app.test_request_context("/"):
        company_id, profile_id = _company_and_profile("Recovery")
        batch_id = services.upload_analysis(
            company_id,
            profile_id,
            [{"filename": _filename(), "raw": _raw()}],
        )
        with write_session() as db:
            require_write(db, company_id)
            success_item = db.scalar(
                select(BatchItem).where(BatchItem.batch_id == batch_id)
            )
            success_run = db.get(AnalysisRun, success_item.run_id)
            pending = AnalysisRun(
                source_id=success_run.source_id,
                company_id=company_id,
                parent_id=success_run.id,
                profile_id=profile_id,
                alpha=success_run.alpha,
                alpha_mode="previous",
                revision_id=success_run.revision_id,
                concentration=success_run.concentration,
                version=success_run.version,
                repairs=[],
                result=None,
                status="pending",
                error=None,
            )
            running = AnalysisRun(
                source_id=success_run.source_id,
                company_id=company_id,
                parent_id=success_run.id,
                profile_id=profile_id,
                alpha=success_run.alpha,
                alpha_mode="previous",
                revision_id=success_run.revision_id,
                concentration=success_run.concentration,
                version=success_run.version,
                repairs=[],
                result=None,
                status="running",
                error=None,
            )
            db.add_all([pending, running])
            db.flush()
            pending_id, running_id, success_id = pending.id, running.id, success_run.id
            pending_item = BatchItem(
                batch_id=batch_id,
                filename="pending.csv",
                source_id=success_run.source_id,
                run_id=pending.id,
                status="pending",
                error=None,
            )
            running_item = BatchItem(
                batch_id=batch_id,
                filename="running.csv",
                source_id=success_run.source_id,
                run_id=running.id,
                status="running",
                error=None,
            )
            db.add_all([pending_item, running_item])
            db.flush()
            pending_item_id, running_item_id = pending_item.id, running_item.id

        services.recover_interrupted()
        with db_session() as db:
            assert db.get(AnalysisRun, success_id).status == "succeeded"
            assert db.get(AnalysisRun, pending_id).status == "interrupted"
            assert db.get(AnalysisRun, running_id).status == "interrupted"
            assert db.get(BatchItem, pending_item_id).status == "interrupted"
            assert db.get(BatchItem, running_item_id).status == "interrupted"
            assert "application restart" in db.get(AnalysisRun, pending_id).error
