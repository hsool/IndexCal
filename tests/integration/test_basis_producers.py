from __future__ import annotations

import hashlib
from time import time

import pytest
from sqlalchemy import func, select
from werkzeug.exceptions import Forbidden

from indexcal import basis_rollout, batch_manifest, create_app, services
from indexcal.auth import create_company, unlock
from indexcal.basis_rollout import BasisRolloutConflict
from indexcal.db import db_session, write_session
from indexcal.models import (
    AnalysisRun,
    BasisRevision,
    BasisWorkItem,
    Batch,
    BatchItem,
    BatchManifest,
    BatchSettingPin,
    BatchSlotAttempt,
    CalibrationRevision,
    CompanyBasisState,
    NotebookRevision,
    SourceLog,
)


@pytest.fixture
def app(tmp_path):
    return create_app(
        {
            "DATA_DIR": tmp_path,
            "SECRET_KEY": "basis-producer-test-key",
            "TESTING": True,
            "SESSION_COOKIE_SECURE": False,
        }
    )


def _company(name: str, *, authorized: bool = True) -> int:
    password = f"password-{name}"
    company_id = create_company(name, password)
    if authorized:
        assert unlock(company_id, password)
    return company_id


def _raw(second: int = 0) -> bytes:
    return (
        "DATE,TIME,SEQ_NUM,TEST,RET\n"
        f"2026-12-08,17:25:{second:02d},1,1,2\n"
    ).encode()


def _filename(second: int = 0) -> str:
    return f"LOG_23003560002_CH1_20261208_1725{second:02d}.csv"


def _slot(raw: bytes, *, key: str = "sample", second: int = 0):
    return {
        "slot_key": key,
        "filename": _filename(second),
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "concentration": 1.5,
        "unit": "pg/mL",
    }


def _accept(company_id: int, request_key: str, raw: bytes, *, second: int = 0):
    return batch_manifest.accept_batch_manifest(
        company_id,
        request_key,
        analyte="IL-6",
        memo="basis producer test",
        slots=[_slot(raw, second=second)],
    )


def _fake_result(log, alpha: float, calibrated: bool):
    return {
        "filename": log.filename,
        "alpha": alpha,
        "calibrated": calibrated,
        "warnings": [],
    }


def _slot_work(db, slot_id: int):
    return db.scalars(
        select(BasisWorkItem)
        .where(
            BasisWorkItem.evidence_kind == "slot",
            BasisWorkItem.evidence_id == slot_id,
        )
        .order_by(BasisWorkItem.basis_id, BasisWorkItem.representative_generation)
    ).all()


def test_manifest_reservation_retry_and_expiry_sync_both_basis_pointers(app):
    with app.test_request_context("/"):
        company_id = _company("manifest-producer")
        candidate_id = services.publish_basis_parameters(
            company_id, gamma=0.4, soft_lambda=2.0
        )
        with db_session() as db:
            state = db.get(CompanyBasisState, company_id)
            confirmed_id = state.confirmed_basis_id
            assert state.candidate_basis_id == candidate_id

        receipt = _accept(company_id, "manifest-ingress", _raw())
        first = receipt.slots[0]
        with db_session() as db:
            work = _slot_work(db, first.slot_id)
            assert {row.basis_id for row in work} == {confirmed_id, candidate_id}
            assert {row.status for row in work} == {"waiting"}
            assert {row.representative_generation for row in work} == {1}

        with write_session() as db:
            attempt = db.get(BatchSlotAttempt, first.current_attempt_id)
            item = db.get(BatchItem, first.batch_item_id)
            attempt.status = "failed"
            attempt.error = "upload failed"
            item.status = "failed"
            item.error = "upload failed"

        retried = batch_manifest.retry_batch_slot(
            company_id,
            receipt.batch_id,
            first.slot_key,
            request_key="retry-1",
            expected_attempt_id=first.current_attempt_id,
        )
        with db_session() as db:
            work = _slot_work(db, first.slot_id)
            current = [
                row
                for row in work
                if row.representative_generation == retried.generation
            ]
            previous = [
                row
                for row in work
                if row.representative_generation == first.attempt_generation
            ]
            assert len(current) == 2
            assert {row.basis_id for row in current} == {confirmed_id, candidate_id}
            assert {row.status for row in current} == {"waiting"}
            assert {row.status for row in previous} == {"superseded"}

        with write_session() as db:
            db.get(
                BatchSlotAttempt, retried.attempt_id
            ).receive_expires_at = time() - 1
        assert services.recover_expired_manifest_attempts() == 1
        with db_session() as db:
            attempt = db.get(BatchSlotAttempt, retried.attempt_id)
            item = db.get(BatchItem, first.batch_item_id)
            current = [
                row
                for row in _slot_work(db, first.slot_id)
                if row.representative_generation == retried.generation
            ]
            assert attempt.status == item.status == "interrupted"
            assert attempt.error == item.error == "upload was not received before its deadline"
            assert {row.status for row in current} == {"terminal"}
            assert {row.failure_category for row in current} == {"upload_expired"}


def test_manifest_sync_failure_rolls_back_reservation_retry_and_expiry(
    app, monkeypatch
):
    def fail_sync(*_args, **_kwargs):
        raise RuntimeError("basis sync failed")

    with app.test_request_context("/"):
        company_id = _company("manifest-rollback")
        services.publish_basis_parameters(company_id, gamma=0.3, soft_lambda=1.5)

        with monkeypatch.context() as scoped:
            scoped.setattr(batch_manifest, "sync_slot_work", fail_sync)
            with pytest.raises(RuntimeError, match="basis sync failed"):
                _accept(company_id, "rolled-back-reservation", _raw())
        with db_session() as db:
            assert db.scalar(
                select(func.count(BatchManifest.batch_id)).where(
                    BatchManifest.company_id == company_id,
                    BatchManifest.request_key == "rolled-back-reservation",
                )
            ) == 0

        receipt = _accept(company_id, "retry-rollback", _raw(), second=1)
        slot = receipt.slots[0]
        with write_session() as db:
            attempt = db.get(BatchSlotAttempt, slot.current_attempt_id)
            item = db.get(BatchItem, slot.batch_item_id)
            attempt.status = "failed"
            attempt.error = "failed before retry"
            item.status = "failed"
            item.error = "failed before retry"
            attempt_count = db.scalar(select(func.count(BatchSlotAttempt.id)))
        with monkeypatch.context() as scoped:
            scoped.setattr(batch_manifest, "sync_slot_work", fail_sync)
            with pytest.raises(RuntimeError, match="basis sync failed"):
                batch_manifest.retry_batch_slot(
                    company_id,
                    receipt.batch_id,
                    slot.slot_key,
                    request_key="rolled-back-retry",
                    expected_attempt_id=slot.current_attempt_id,
                )
        with db_session() as db:
            stored_slot = db.get(BatchItem, slot.batch_item_id)
            assert stored_slot.status == "failed"
            assert db.scalar(select(func.count(BatchSlotAttempt.id))) == attempt_count

        expiring = _accept(company_id, "expiry-rollback", _raw(), second=2)
        expiring_slot = expiring.slots[0]
        with write_session() as db:
            db.get(
                BatchSlotAttempt, expiring_slot.current_attempt_id
            ).receive_expires_at = time() - 1
        with monkeypatch.context() as scoped:
            scoped.setattr(basis_rollout, "sync_slot_work", fail_sync)
            with pytest.raises(RuntimeError, match="basis sync failed"):
                services.recover_expired_manifest_attempts()
        with db_session() as db:
            attempt = db.get(BatchSlotAttempt, expiring_slot.current_attempt_id)
            item = db.get(BatchItem, expiring_slot.batch_item_id)
            assert attempt.status == item.status == "reserved"


def test_manifest_fill_and_failure_sync_exact_current_inputs(app, monkeypatch):
    monkeypatch.setattr(services, "analyze", _fake_result)
    with app.test_request_context("/"):
        company_id = _company("manifest-fill")
        candidate_id = services.publish_basis_parameters(
            company_id, gamma=0.25, soft_lambda=3.0
        )
        with db_session() as db:
            confirmed_id = db.get(
                CompanyBasisState, company_id
            ).confirmed_basis_id

        raw = _raw()
        receipt = _accept(company_id, "fill-success", raw)
        slot = receipt.slots[0]
        filled = services.fill_batch_slot(
            company_id,
            receipt.batch_id,
            slot.slot_key,
            slot.current_attempt_id,
            filename=slot.filename,
            sha256=slot.expected_sha256,
            raw=raw,
        )
        assert filled.status == "succeeded"
        with db_session() as db:
            current = [
                row
                for row in _slot_work(db, slot.slot_id)
                if row.representative_generation == 1
            ]
            assert {row.basis_id for row in current} == {confirmed_id, candidate_id}
            assert {row.status for row in current} == {"pending"}
            assert {row.source_id for row in current} == {filled.source_id}
            assert {row.run_id for row in current} == {filled.run_id}

        failed_receipt = _accept(company_id, "fill-failure", _raw(1), second=1)
        failed_slot = failed_receipt.slots[0]
        with pytest.raises(ValueError, match="measured bytes"):
            services.fill_batch_slot(
                company_id,
                failed_receipt.batch_id,
                failed_slot.slot_key,
                failed_slot.current_attempt_id,
                filename=failed_slot.filename,
                sha256=failed_slot.expected_sha256,
                raw=b"different bytes",
            )
        with db_session() as db:
            attempt = db.get(BatchSlotAttempt, failed_slot.current_attempt_id)
            item = db.get(BatchItem, failed_slot.batch_item_id)
            current = _slot_work(db, failed_slot.slot_id)
            assert attempt.status == item.status == "failed"
            assert {row.status for row in current} == {"terminal"}
            assert {row.failure_category for row in current} == {"upload_failed"}


def test_legacy_success_and_failure_sync_confirmed_and_candidate_work(
    app, monkeypatch
):
    monkeypatch.setattr(services, "analyze", _fake_result)
    with app.test_request_context("/"):
        company_id = _company("legacy-producer")
        candidate_id = services.publish_basis_parameters(
            company_id, gamma=0.2, soft_lambda=4.0
        )
        with db_session() as db:
            confirmed_id = db.get(
                CompanyBasisState, company_id
            ).confirmed_basis_id

        _batch_id, item_ids = services.upload_analysis(
            company_id,
            None,
            [
                {"filename": _filename(), "raw": _raw()},
                {"filename": "invalid.csv", "raw": b"invalid"},
            ],
            return_items=True,
        )
        with db_session() as db:
            items = [db.get(BatchItem, item_id) for item_id in item_ids]
            succeeded = next(item for item in items if item.status == "succeeded")
            failed = next(item for item in items if item.status == "failed")
            run_work = db.scalars(
                select(BasisWorkItem).where(
                    BasisWorkItem.evidence_kind == "run",
                    BasisWorkItem.evidence_id == succeeded.run_id,
                )
            ).all()
            failure_work = db.scalars(
                select(BasisWorkItem).where(
                    BasisWorkItem.evidence_kind == "legacy_failure",
                    BasisWorkItem.evidence_id == failed.id,
                )
            ).all()
            assert {row.basis_id for row in run_work} == {
                confirmed_id,
                candidate_id,
            }
            assert {row.status for row in run_work} == {"pending"}
            assert {row.source_id for row in run_work} == {succeeded.source_id}
            assert {row.basis_id for row in failure_work} == {
                confirmed_id,
                candidate_id,
            }
            assert {row.status for row in failure_work} == {"terminal"}
            assert {row.failure_category for row in failure_work} == {
                "legacy_failure"
            }


def test_slotless_retry_replaces_and_retires_legacy_evidence_during_candidate(
    app, monkeypatch
):
    monkeypatch.setattr(services, "analyze", _fake_result)
    with app.test_request_context("/"):
        company_id = _company("legacy-retry-candidate")
        with write_session() as db:
            batch = Batch(company_id=company_id, memo="migrated batch")
            db.add(batch)
            db.flush()
            db.add(
                NotebookRevision(
                    batch_id=batch.id,
                    analyte="IL-6",
                    profile_id=None,
                    record={"notes": "historical notebook"},
                )
            )
            item = BatchItem(
                batch_id=batch.id,
                filename="invalid.csv",
                source_id=None,
                run_id=None,
                status="failed",
                error="historical upload failure",
            )
            db.add(item)
            db.flush()
            basis_rollout.sync_legacy_failure(db, batch_item_id=item.id)
            batch_id = batch.id
            item_id = item.id
        candidate_id = services.publish_basis_parameters(
            company_id, gamma=0.35, soft_lambda=2.5
        )
        while True:
            with write_session() as db:
                enumeration = basis_rollout.enumerate_rollout_page(
                    db,
                    company_id=company_id,
                    target_basis_id=candidate_id,
                )
            if enumeration.enumeration_complete:
                break
        with db_session() as db:
            confirmed_id = db.get(
                CompanyBasisState, company_id
            ).confirmed_basis_id
            assert db.get(BatchSettingPin, batch_id) is None
            enumerated = db.scalars(
                select(BasisWorkItem).where(
                    BasisWorkItem.evidence_kind == "legacy_failure",
                    BasisWorkItem.evidence_id == item_id,
                )
            ).all()
            assert {row.basis_id for row in enumerated} == {
                confirmed_id,
                candidate_id,
            }
            assert {row.analyte for row in enumerated} == {None}

        retried_batch_id, retried_item_ids = services.upload_analysis(
            company_id,
            None,
            [
                {
                    "filename": _filename(),
                    "raw": _raw(),
                    "retry_item_id": item_id,
                    "alpha_mode": "manual",
                }
            ],
            batch_id=batch_id,
            return_items=True,
        )
        assert retried_batch_id == batch_id
        assert retried_item_ids == [item_id]
        with db_session() as db:
            source_only_item = db.get(BatchItem, item_id)
            source_only_id = source_only_item.source_id
            assert source_only_item.run_id is None
            assert source_only_id is not None
            assert db.get(BatchSettingPin, batch_id).analyte == "IL-6"
            failure_work = db.scalars(
                select(BasisWorkItem).where(
                    BasisWorkItem.evidence_kind == "legacy_failure",
                    BasisWorkItem.evidence_id == item_id,
                )
            ).all()
            assert {row.basis_id for row in failure_work} == {
                confirmed_id,
                candidate_id,
            }
            assert {row.source_id for row in failure_work} == {source_only_id}
            assert {row.analyte for row in failure_work} == {None}
            assert {row.status for row in failure_work} == {"terminal"}
            assert {row.failure_category for row in failure_work} == {
                "source_only_failure"
            }
            assert not basis_rollout._cutover_has_blocker(
                db,
                company_id=company_id,
                target_basis_id=candidate_id,
            )

        retried_batch_id, retried_item_ids = services.upload_analysis(
            company_id,
            None,
            [
                {
                    "filename": _filename(1),
                    "raw": _raw(1),
                    "retry_item_id": item_id,
                }
            ],
            batch_id=batch_id,
            return_items=True,
        )
        assert retried_batch_id == batch_id
        assert retried_item_ids == [item_id]
        with db_session() as db:
            run_backed_item = db.get(BatchItem, item_id)
            run_id = run_backed_item.run_id
            assert run_backed_item.status == "succeeded"
            assert run_id is not None
            assert run_backed_item.source_id != source_only_id
            assert db.get(SourceLog, source_only_id) is not None
            assert db.get(AnalysisRun, run_id).source_id == run_backed_item.source_id
            failure_work = db.scalars(
                select(BasisWorkItem).where(
                    BasisWorkItem.evidence_kind == "legacy_failure",
                    BasisWorkItem.evidence_id == item_id,
                )
            ).all()
            assert {row.status for row in failure_work} == {"superseded"}
            assert {row.failure_category for row in failure_work} == {
                "superseded"
            }
            run_work = db.scalars(
                select(BasisWorkItem).where(
                    BasisWorkItem.evidence_kind == "run",
                    BasisWorkItem.evidence_id == run_id,
                )
            ).all()
            assert {row.basis_id for row in run_work} == {
                confirmed_id,
                candidate_id,
            }
            assert {row.analyte for row in run_work} == {"IL-6"}
            assert {row.status for row in run_work} == {"pending"}

        now = 100.0
        while True:
            with write_session() as db:
                lease = basis_rollout.claim_basis_work(
                    db,
                    owner="legacy-retry-worker",
                    now=now,
                    lease_seconds=30.0,
                    company_id=company_id,
                )
                if lease is None:
                    break
                basis_rollout.finalize_basis_work(
                    db,
                    work_item_id=lease.work_item_id,
                    owner=lease.owner,
                    token=lease.token,
                    lease_generation=lease.lease_generation,
                    now=now + 1.0,
                    payload={"run_id": lease.run_id},
                    input_version="legacy-retry-test",
                )
            now += 2.0

        with write_session() as db:
            basis_rollout.cutover_basis(
                db,
                company_id=company_id,
                target_basis_id=candidate_id,
                now=now,
            )
        with db_session() as db:
            state = db.get(CompanyBasisState, company_id)
            assert state.confirmed_basis_id == candidate_id
            assert state.candidate_basis_id is None
            assert db.scalar(
                select(func.count(BasisWorkItem.id)).where(
                    BasisWorkItem.basis_id == candidate_id,
                    BasisWorkItem.evidence_kind == "legacy_failure",
                    BasisWorkItem.status != "superseded",
                )
            ) == 0


def test_setting_services_create_one_candidate_and_preserve_confirmed_pointer(
    app, monkeypatch
):
    monkeypatch.setattr(
        services,
        "calibration_member",
        lambda _log: {"t50_test": 10.0, "t50_ref": 12.0, "alpha": 1.2},
    )
    monkeypatch.setattr(services, "analyze", _fake_result)
    with app.test_request_context("/"):
        manual_company = _company("manual-candidate")
        with db_session() as db:
            manual_confirmed = db.get(
                CompanyBasisState, manual_company
            ).confirmed_basis_id
        revision_id = services.publish_manual(
            manual_company,
            None,
            "23003560002",
            "CH1",
            1.2,
            "approved",
        )
        with db_session() as db:
            state = db.get(CompanyBasisState, manual_company)
            candidate = db.get(BasisRevision, state.candidate_basis_id)
            assert state.confirmed_basis_id == manual_confirmed
            assert state.candidate_basis_id != manual_confirmed
            assert db.get(CalibrationRevision, revision_id).alpha == 1.2
            assert len(candidate.calibrations) == 1
            revision_count = db.scalar(
                select(func.count(CalibrationRevision.id)).where(
                    CalibrationRevision.company_id == manual_company
                )
            )
        _batch_id, pending_item_ids = services.upload_analysis(
            manual_company,
            None,
            [
                {
                    "filename": _filename(),
                    "raw": _raw(),
                    "alpha_mode": "latest",
                }
            ],
            return_items=True,
        )
        with db_session() as db:
            item = db.get(BatchItem, pending_item_ids[0])
            run = db.get(AnalysisRun, item.run_id)
            assert run.alpha == 1.0
            assert run.revision_id is None
        with pytest.raises(BasisRolloutConflict, match="candidate"):
            services.publish_manual(
                manual_company, None, "23003560002", "CH2", 1.1
            )
        with db_session() as db:
            assert db.scalar(
                select(func.count(CalibrationRevision.id)).where(
                    CalibrationRevision.company_id == manual_company
                )
            ) == revision_count

        blank_company = _company("blank-candidate")
        with db_session() as db:
            blank_confirmed = db.get(
                CompanyBasisState, blank_company
            ).confirmed_basis_id
        blank_revisions = services.publish_blank(
            blank_company,
            None,
            [{"filename": _filename(), "raw": _raw()}],
        )
        with db_session() as db:
            state = db.get(CompanyBasisState, blank_company)
            assert state.confirmed_basis_id == blank_confirmed
            assert state.candidate_basis_id != blank_confirmed
            assert len(blank_revisions) == 1
            assert db.scalar(
                select(func.count(SourceLog.id)).where(
                    SourceLog.company_id == blank_company
                )
            ) == 1

        parameter_company = _company("parameter-candidate")
        with db_session() as db:
            parameter_confirmed = db.get(
                CompanyBasisState, parameter_company
            ).confirmed_basis_id
        parameter_candidate = services.publish_basis_parameters(
            parameter_company,
            gamma=0.6,
            soft_lambda=5.0,
        )
        with db_session() as db:
            state = db.get(CompanyBasisState, parameter_company)
            candidate = db.get(BasisRevision, parameter_candidate)
            assert state.confirmed_basis_id == parameter_confirmed
            assert state.candidate_basis_id == parameter_candidate
            assert candidate.gamma == 0.6
            assert candidate.soft_lambda == 5.0


def test_setting_services_reject_unauthorized_and_initializing_without_writes(app):
    with app.test_request_context("/"):
        unauthorized = _company("unauthorized-candidate", authorized=False)
        with pytest.raises(Forbidden):
            services.publish_basis_parameters(
                unauthorized, gamma=0.5, soft_lambda=2.0
            )
        with db_session() as db:
            unauthorized_state = db.get(CompanyBasisState, unauthorized)
            assert unauthorized_state.candidate_basis_id is None
            assert db.scalar(
                select(func.count(BasisRevision.id)).where(
                    BasisRevision.company_id == unauthorized
                )
            ) == 1

        initializing = _company("initializing-candidate")
        with write_session() as db:
            db.get(CompanyBasisState, initializing).comparison_ready = 0
        with pytest.raises(BasisRolloutConflict, match="backfill"):
            services.publish_manual(
                initializing, None, "23003560002", "CH1", 1.1
            )
        with db_session() as db:
            state = db.get(CompanyBasisState, initializing)
            assert state.candidate_basis_id is None
            assert db.scalar(
                select(func.count(CalibrationRevision.id)).where(
                    CalibrationRevision.company_id == initializing
                )
            ) == 0
