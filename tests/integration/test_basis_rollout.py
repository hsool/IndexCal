import sqlite3
from time import time

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import IntegrityError

from indexcal import create_app
from indexcal.auth import create_company
from indexcal.basis_rollout import (
    BasisLeaseConflict,
    BasisRolloutConflict,
    BasisRolloutNotReady,
    begin_candidate_rollout,
    claim_basis_work,
    cutover_basis,
    enumerate_rollout_page,
    expire_reserved_slot,
    finalize_basis_work,
    get_confirmed_outcome,
    get_rollout_progress,
    list_confirmed_outcomes,
    renew_basis_work,
    sync_run_work,
    sync_slot_work,
)
from indexcal.db import db_session, write_session
from indexcal.models import (
    AnalysisRun,
    BasisRevision,
    BasisRollout,
    BasisWorkItem,
    BasisWorkResult,
    Batch,
    BatchItem,
    BatchManifest,
    BatchManifestSlot,
    BatchSettingPin,
    BatchSlotAttempt,
    CompanyBasisState,
    RecalculationJob,
    SettingRevision,
    SourceLog,
)


@pytest.fixture
def app(tmp_path):
    return create_app(
        {
            "DATA_DIR": tmp_path,
            "SECRET_KEY": "test-key",
            "TESTING": True,
            "SESSION_COOKIE_SECURE": False,
        }
    )


def _company(name: str) -> int:
    return create_company(name, f"password-{name}")


def _basis_id(db, company_id: int) -> int:
    return db.get(CompanyBasisState, company_id).confirmed_basis_id


def _standalone_run(
    db,
    company_id: int,
    ordinal: int,
    *,
    analyte: str | None = "IL-6",
    status: str = "succeeded",
):
    batch = Batch(company_id=company_id, memo=f"batch-{ordinal}")
    db.add(batch)
    db.flush()
    source = SourceLog(
        company_id=company_id,
        batch_id=batch.id,
        filename=f"legacy-{ordinal}.csv",
        serial=f"serial-{ordinal % 3}",
        channel=f"channel-{ordinal % 2}",
        raw_bytes=f"raw-{ordinal}".encode(),
        sha256=f"{ordinal:064x}",
        concentration=float(ordinal),
    )
    db.add(source)
    db.flush()
    run = AnalysisRun(
        source_id=source.id,
        company_id=company_id,
        alpha=1.0,
        alpha_mode="unregistered",
        concentration=float(ordinal),
        version="legacy-engine",
        repairs=[],
        result={"historical": ordinal},
        status=status,
        error=None if status == "succeeded" else "legacy failure",
    )
    db.add(run)
    db.flush()
    db.add(
        BatchItem(
            batch_id=batch.id,
            filename=source.filename,
            source_id=source.id,
            run_id=run.id,
            status=status,
            error=None if status == "succeeded" else "legacy failure",
        )
    )
    if analyte is not None:
        db.add(
            BatchSettingPin(
                batch_id=batch.id,
                analyte=analyte,
                setting_ids=[],
            )
        )
    db.flush()
    return run


def _legacy_failure(db, company_id: int, ordinal: int, analyte: str = "IL-6"):
    batch = Batch(company_id=company_id, memo=f"failed-{ordinal}")
    db.add(batch)
    db.flush()
    item = BatchItem(
        batch_id=batch.id,
        filename=f"missing-{ordinal}.csv",
        source_id=None,
        run_id=None,
        status="failed",
        error="source was never stored",
    )
    db.add(item)
    db.add(BatchSettingPin(batch_id=batch.id, analyte=analyte, setting_ids=[]))
    db.flush()
    return item


def _source_only_failure(
    db, company_id: int, ordinal: int, analyte: str = "IL-6"
):
    batch = Batch(company_id=company_id, memo=f"source-only-{ordinal}")
    db.add(batch)
    db.flush()
    source = SourceLog(
        company_id=company_id,
        batch_id=batch.id,
        filename=f"source-only-{ordinal}.csv",
        serial="source-only",
        channel="CH1",
        raw_bytes=b"preserved source",
        sha256=f"{ordinal + 100:064x}",
        concentration=float(ordinal),
    )
    db.add(source)
    db.flush()
    item = BatchItem(
        batch_id=batch.id,
        filename=source.filename,
        source_id=source.id,
        run_id=None,
        status="failed",
        error="analysis could not be created",
    )
    db.add(item)
    db.add(BatchSettingPin(batch_id=batch.id, analyte=analyte, setting_ids=[]))
    db.flush()
    return item, source


def _slot(
    db,
    company_id: int,
    ordinal: int,
    *,
    status: str,
    receive_expires_at: float = 1_000.0,
):
    basis_id = _basis_id(db, company_id)
    batch = Batch(company_id=company_id, memo=f"manifest-{ordinal}")
    db.add(batch)
    db.flush()
    manifest = BatchManifest(
        batch_id=batch.id,
        company_id=company_id,
        request_key=f"request-{company_id}-{ordinal}",
        fingerprint=f"{ordinal + 1:064x}",
        basis_id=basis_id,
        analyte="IL-6" if ordinal % 2 else "TNF",
        initial_memo="",
    )
    item = BatchItem(
        batch_id=batch.id,
        filename=f"slot-{ordinal}.csv",
        source_id=None,
        run_id=None,
        status=status,
        error=None,
    )
    db.add_all((manifest, item))
    db.flush()
    slot = BatchManifestSlot(
        batch_id=batch.id,
        batch_item_id=item.id,
        ordinal=0,
        slot_key=f"slot-{ordinal}",
        filename=item.filename,
        expected_size=10,
        expected_sha256=f"{ordinal + 2:064x}",
        concentration=float(ordinal),
        concentration_unit="pg/mL",
        current_attempt_id=None,
    )
    db.add(slot)
    db.flush()

    source = None
    run = None
    if status in {"succeeded", "failed"}:
        source = SourceLog(
            company_id=company_id,
            batch_id=batch.id,
            filename=item.filename,
            serial="manifest-serial",
            channel="CH1",
            raw_bytes=b"manifest raw",
            sha256=f"{ordinal + 2:064x}",
            concentration=float(ordinal),
        )
        db.add(source)
        db.flush()
        run = AnalysisRun(
            source_id=source.id,
            company_id=company_id,
            alpha=1.0,
            alpha_mode="unregistered",
            concentration=float(ordinal),
            version="manifest-engine",
            repairs=[],
            result={"historical": ordinal} if status == "succeeded" else None,
            status=status,
            error=None if status == "succeeded" else "analysis failed",
        )
        db.add(run)
        db.flush()
        item.source_id = source.id
        item.run_id = run.id
    attempt = BatchSlotAttempt(
        slot_id=slot.id,
        previous_attempt_id=None,
        generation=1,
        request_key=None,
        status=status,
        credential_epoch=1,
        grant_expires_at=10_000.0,
        receive_expires_at=receive_expires_at,
        source_id=source.id if source is not None else None,
        run_id=run.id if run is not None else None,
        error=None,
    )
    db.add(attempt)
    db.flush()
    slot.current_attempt_id = attempt.id
    db.flush()
    return slot, attempt


def _retry_slot_succeeded(db, slot_id: int):
    slot = db.get(BatchManifestSlot, slot_id)
    previous = db.get(BatchSlotAttempt, slot.current_attempt_id)
    manifest = db.get(BatchManifest, slot.batch_id)
    item = db.get(BatchItem, slot.batch_item_id)
    source = SourceLog(
        company_id=manifest.company_id,
        batch_id=slot.batch_id,
        filename=slot.filename,
        serial="retry-serial",
        channel="CH1",
        raw_bytes=b"retry raw",
        sha256="e" * 64,
        concentration=slot.concentration,
    )
    db.add(source)
    db.flush()
    run = AnalysisRun(
        source_id=source.id,
        company_id=manifest.company_id,
        alpha=1.0,
        alpha_mode="unregistered",
        concentration=slot.concentration,
        version="retry-engine",
        repairs=[],
        result={"retry": True},
        status="succeeded",
        error=None,
    )
    db.add(run)
    db.flush()
    attempt = BatchSlotAttempt(
        slot_id=slot.id,
        previous_attempt_id=previous.id,
        generation=previous.generation + 1,
        request_key=f"retry-{slot.id}-{previous.id}",
        status="succeeded",
        credential_epoch=1,
        grant_expires_at=10_000.0,
        receive_expires_at=10_000.0,
        source_id=source.id,
        run_id=run.id,
        error=None,
    )
    db.add(attempt)
    db.flush()
    slot.current_attempt_id = attempt.id
    item.source_id = source.id
    item.run_id = run.id
    item.status = "succeeded"
    db.flush()
    return attempt


def _second_successful_slot(db, first_slot_id: int, ordinal: int):
    first_slot = db.get(BatchManifestSlot, first_slot_id)
    manifest = db.get(BatchManifest, first_slot.batch_id)
    item = BatchItem(
        batch_id=first_slot.batch_id,
        filename=f"same-batch-{ordinal}.csv",
        source_id=None,
        run_id=None,
        status="succeeded",
        error=None,
    )
    db.add(item)
    db.flush()
    slot = BatchManifestSlot(
        batch_id=first_slot.batch_id,
        batch_item_id=item.id,
        ordinal=ordinal,
        slot_key=f"same-batch-{ordinal}",
        filename=item.filename,
        expected_size=10,
        expected_sha256=f"{ordinal + 500:064x}",
        concentration=float(ordinal),
        concentration_unit="pg/mL",
        current_attempt_id=None,
    )
    db.add(slot)
    db.flush()
    source = SourceLog(
        company_id=manifest.company_id,
        batch_id=first_slot.batch_id,
        filename=item.filename,
        serial="same-batch",
        channel=f"CH{ordinal}",
        raw_bytes=f"same-batch-{ordinal}".encode(),
        sha256=f"{ordinal + 500:064x}",
        concentration=float(ordinal),
    )
    db.add(source)
    db.flush()
    run = AnalysisRun(
        source_id=source.id,
        company_id=manifest.company_id,
        alpha=1.0,
        alpha_mode="unregistered",
        concentration=float(ordinal),
        version="same-batch-engine",
        repairs=[],
        result={"same_batch": ordinal},
        status="succeeded",
        error=None,
    )
    db.add(run)
    db.flush()
    item.source_id = source.id
    item.run_id = run.id
    attempt = BatchSlotAttempt(
        slot_id=slot.id,
        previous_attempt_id=None,
        generation=1,
        request_key=None,
        status="succeeded",
        credential_epoch=1,
        grant_expires_at=10_000.0,
        receive_expires_at=10_000.0,
        source_id=source.id,
        run_id=run.id,
        error=None,
    )
    db.add(attempt)
    db.flush()
    slot.current_attempt_id = attempt.id
    db.flush()
    return slot, attempt


def _enumerate(company_id: int, target_basis_id: int, limit: int = 23):
    while True:
        with write_session() as db:
            progress = enumerate_rollout_page(
                db,
                company_id=company_id,
                target_basis_id=target_basis_id,
                limit=limit,
            )
        if progress.enumeration_complete:
            with db_session() as db:
                return get_rollout_progress(
                    db,
                    company_id=company_id,
                    target_basis_id=target_basis_id,
                )


def _finish_one(lease, now: float, payload=None):
    with write_session() as db:
        return finalize_basis_work(
            db,
            work_item_id=lease.work_item_id,
            owner=lease.owner,
            token=lease.token,
            lease_generation=lease.lease_generation,
            now=now,
            payload=payload or {"metric": lease.work_item_id},
            input_version="engine-v2",
        )


def test_candidate_captures_stable_keyset_and_syncs_new_ingress_for_multiple_companies(app):
    with app.test_request_context("/"):
        first = _company("rollout-first")
        second = _company("rollout-second")
        with write_session() as db:
            for ordinal in range(107):
                _standalone_run(
                    db,
                    first,
                    ordinal,
                    analyte="IL-6" if ordinal % 2 else "TNF",
                )
            for ordinal in range(4):
                _legacy_failure(db, first, ordinal, analyte="IL-6")
            _standalone_run(db, second, 1, analyte="other")
            rollout = begin_candidate_rollout(
                db,
                company_id=first,
                actor="company:rollout-first",
                gamma=0.45,
                soft_lambda=2.5,
            )
            target = rollout.target_basis_id
            captured_run_max = rollout.run_scan_max
            late_run = _standalone_run(db, first, 999, analyte="late-target")
            assert late_run.id > captured_run_max
            late_items = sync_run_work(db, run_id=late_run.id)
            assert {item.basis_id for item in late_items} == {
                rollout.previous_basis_id,
                target,
            }
            with pytest.raises(BasisRolloutConflict, match="candidate"):
                begin_candidate_rollout(
                    db,
                    company_id=first,
                    actor="duplicate",
                )

        progress = _enumerate(first, target, limit=17)
        assert progress.scan_maxima[1] == captured_run_max
        assert progress.cursors == progress.scan_maxima
        assert progress.counts["pending"] == 108
        assert progress.counts["terminal"] == 4
        with db_session() as db:
            evidence = db.execute(
                select(
                    BasisWorkItem.evidence_kind,
                    BasisWorkItem.analyte,
                    func.count(BasisWorkItem.id),
                )
                .where(BasisWorkItem.basis_id == target)
                .group_by(BasisWorkItem.evidence_kind, BasisWorkItem.analyte)
            ).all()
            assert sum(row[2] for row in evidence) == 112
            assert {row[1] for row in evidence} >= {
                "IL-6",
                "TNF",
                "late-target",
            }
            assert db.scalar(
                select(func.count(BasisWorkItem.id)).where(
                    BasisWorkItem.basis_id == target,
                    BasisWorkItem.company_id == second,
                )
            ) == 0
            state = db.get(CompanyBasisState, first)
            candidate = db.get(BasisRevision, state.candidate_basis_id)
            assert candidate.gamma == 0.45
            assert candidate.soft_lambda == 2.5


def test_lease_expiry_reclaim_and_stale_result_rejection(app):
    with app.test_request_context("/"):
        company_id = _company("rollout-lease")
        with write_session() as db:
            _standalone_run(db, company_id, 1)
            rollout = begin_candidate_rollout(
                db,
                company_id=company_id,
                actor="lease-test",
            )
            target = rollout.target_basis_id
        _enumerate(company_id, target)

        with write_session() as db:
            first = claim_basis_work(
                db,
                owner="worker-a",
                now=100.0,
                lease_seconds=10.0,
                company_id=company_id,
            )
            assert first is not None
        with write_session() as db:
            renewed = renew_basis_work(
                db,
                work_item_id=first.work_item_id,
                owner=first.owner,
                token=first.token,
                lease_generation=first.lease_generation,
                now=105.0,
                lease_seconds=10.0,
            )
            assert renewed.expires_at == 115.0
        with write_session() as db:
            assert (
                claim_basis_work(
                    db,
                    owner="worker-b",
                    now=114.0,
                    lease_seconds=10.0,
                    company_id=company_id,
                )
                is None
            )
        with write_session() as db:
            second = claim_basis_work(
                db,
                owner="worker-b",
                now=116.0,
                lease_seconds=10.0,
                company_id=company_id,
            )
            assert second is not None
            assert second.work_item_id == first.work_item_id
            assert second.lease_generation == first.lease_generation + 1
            assert second.token != first.token
        with pytest.raises(BasisLeaseConflict, match="stale"):
            with write_session() as db:
                finalize_basis_work(
                    db,
                    work_item_id=first.work_item_id,
                    owner=first.owner,
                    token=first.token,
                    lease_generation=first.lease_generation,
                    now=117.0,
                    payload={"stale": True},
                    input_version="engine-v1",
                )
        with write_session() as db:
            assert (
                finalize_basis_work(
                    db,
                    work_item_id=second.work_item_id,
                    owner=second.owner,
                    token=second.token,
                    lease_generation=second.lease_generation,
                    now=117.0,
                    failure_category="infrastructure",
                    failure_detail="transient worker loss",
                    retryable=True,
                )
                is None
            )
            third = claim_basis_work(
                db,
                owner="worker-c",
                now=118.0,
                lease_seconds=10.0,
                company_id=company_id,
            )
            assert third is not None
            assert third.lease_generation == second.lease_generation + 1
        outcome = _finish_one(third, 119.0, {"metric": 7.5})
        assert outcome.result_key is not None
        assert outcome.payload == {"metric": 7.5}
        with write_session() as db:
            assert (
                claim_basis_work(
                    db,
                    owner="worker-d",
                    now=120.0,
                    lease_seconds=10.0,
                    company_id=company_id,
                )
                is None
            )
            item = db.get(BasisWorkItem, third.work_item_id)
            assert item.failure_count == 1
            result = db.get(BasisWorkResult, item.id)
            assert result.input_version == "engine-v2"


def test_cutover_requires_exact_results_and_terminal_uploads_then_retry_supersedes(app):
    with app.test_request_context("/"):
        company_id = _company("rollout-cutover")
        with write_session() as db:
            success_slot, _ = _slot(db, company_id, 1, status="succeeded")
            failed_slot, _ = _slot(
                db, company_id, 2, status="failed"
            )
            reserved_slot, reserved_attempt = _slot(
                db,
                company_id,
                3,
                status="reserved",
                receive_expires_at=500.0,
            )
            legacy = _legacy_failure(db, company_id, 4)
            rollout = begin_candidate_rollout(
                db,
                company_id=company_id,
                actor="cutover-test",
            )
            target = rollout.target_basis_id
        _enumerate(company_id, target)

        with pytest.raises(BasisRolloutNotReady, match="blocker"):
            with write_session() as db:
                cutover_basis(
                    db,
                    company_id=company_id,
                    target_basis_id=target,
                    now=100.0,
                )
        with write_session() as db:
            lease = claim_basis_work(
                db,
                owner="candidate-worker",
                now=101.0,
                lease_seconds=20.0,
                company_id=company_id,
            )
            assert lease is not None
            assert lease.slot_id == success_slot.id
        _finish_one(lease, 102.0, {"metric": 10.0})

        with pytest.raises(BasisRolloutNotReady, match="blocker"):
            with write_session() as db:
                cutover_basis(
                    db,
                    company_id=company_id,
                    target_basis_id=target,
                    now=200.0,
                )
        with write_session() as db:
            assert db.get(BatchSlotAttempt, reserved_attempt.id).status == "reserved"
            expire_reserved_slot(
                db,
                slot_id=reserved_slot.id,
                attempt_id=reserved_attempt.id,
                now=600.0,
            )
            assert db.get(BatchSlotAttempt, reserved_attempt.id).status == "interrupted"
            assert db.get(
                BatchItem, reserved_slot.batch_item_id
            ).status == "interrupted"
            cutover_basis(
                db,
                company_id=company_id,
                target_basis_id=target,
                now=600.0,
            )

        with db_session() as db:
            state = db.get(CompanyBasisState, company_id)
            assert state.confirmed_basis_id == target
            assert state.candidate_basis_id is None
            assert state.comparison_ready == 1
            assert db.get(BasisRollout, target).status == "cutover"
            success = get_confirmed_outcome(
                db,
                company_id=company_id,
                evidence_kind="slot",
                evidence_id=success_slot.id,
            )
            failed = get_confirmed_outcome(
                db,
                company_id=company_id,
                evidence_kind="slot",
                evidence_id=failed_slot.id,
            )
            expired = get_confirmed_outcome(
                db,
                company_id=company_id,
                evidence_kind="slot",
                evidence_id=reserved_slot.id,
            )
            missing = get_confirmed_outcome(
                db,
                company_id=company_id,
                evidence_kind="legacy_failure",
                evidence_id=legacy.id,
            )
            assert success.payload == {"metric": 10.0}
            assert failed.failure_category == "analysis_failed"
            assert expired.failure_category == "upload_expired"
            assert missing.failure_category == "legacy_failure"
            assert len(list_confirmed_outcomes(db, company_id=company_id)) == 4

        with write_session() as db:
            retry = _retry_slot_succeeded(db, reserved_slot.id)
            (new_work,) = sync_slot_work(db, slot_id=reserved_slot.id)
            assert new_work.representative_generation == 2
            old = db.scalar(
                select(BasisWorkItem).where(
                    BasisWorkItem.basis_id == target,
                    BasisWorkItem.evidence_kind == "slot",
                    BasisWorkItem.evidence_id == reserved_slot.id,
                    BasisWorkItem.representative_generation == 1,
                )
            )
            assert old.attempt_id == reserved_attempt.id
            assert old.status == "superseded"
            assert new_work.attempt_id == retry.id
            assert new_work.status == "pending"
        with db_session() as db:
            assert (
                get_confirmed_outcome(
                    db,
                    company_id=company_id,
                    evidence_kind="slot",
                    evidence_id=reserved_slot.id,
                ).status
                == "pending"
            )
        with write_session() as db:
            retry_lease = claim_basis_work(
                db,
                owner="retry-worker",
                now=700.0,
                lease_seconds=20.0,
                company_id=company_id,
            )
            assert retry_lease.attempt_id == retry.id
        _finish_one(retry_lease, 701.0, {"metric": 20.0})
        with db_session() as db:
            current = get_confirmed_outcome(
                db,
                company_id=company_id,
                evidence_kind="slot",
                evidence_id=reserved_slot.id,
            )
            assert current.representative_generation == 2
            assert current.payload == {"metric": 20.0}


def test_initial_backfill_migration_preserves_history_and_new_company_is_ready(app):
    config = dict(app.config)
    path = app.config["DATA_DIR"] / "indexcal.sqlite3"
    with app.test_request_context("/"):
        migrated = _company("migration-backfill")
        ready = _company("migration-ready")
        leased_company = _company("migration-active-manifest")
        with write_session() as db:
            run = _standalone_run(db, migrated, 1)
            unfinished = _standalone_run(db, migrated, 2, status="running")
            source_only, preserved_source = _source_only_failure(db, migrated, 3)
            historical_result = dict(run.result)
            assert db.get(CompanyBasisState, migrated).comparison_ready == 1
            _, active_attempt = _slot(
                db,
                leased_company,
                1,
                status="succeeded",
            )
            active_attempt.status = "running"
            active_attempt.lease_owner = "upload-worker"
            active_attempt.lease_token = "active-upload-token"
            active_lease_deadline = time() + 3600
            active_attempt.lease_expires_at = active_lease_deadline
            active_item = db.get(
                BatchItem,
                db.get(BatchManifestSlot, active_attempt.slot_id).batch_item_id,
            )
            active_item.status = "running"
            db.get(AnalysisRun, active_attempt.run_id).status = "running"
            setting = SettingRevision(
                company_id=migrated,
                analyte="IL-6",
                metric="gamma",
                value={"gamma": 0.1},
                version=1,
                actor="historical",
            )
            db.add(setting)
            db.flush()
            job = RecalculationJob(
                setting_id=setting.id,
                actor="historical",
                items=[{"historical": True}],
                status="failed",
            )
            db.add(job)
            db.flush()
            run_id = run.id
            unfinished_id = unfinished.id
            source_only_id = source_only.id
            preserved_source_id = preserved_source.id
            active_attempt_id = active_attempt.id
            job_id = job.id
    app.extensions["indexcal_engine"].dispose()
    with sqlite3.connect(path) as raw:
        raw.execute("PRAGMA foreign_keys = OFF")
        raw.execute("DROP TABLE batch_reflections")
        raw.execute("DROP TABLE basis_work_results")
        raw.execute("DROP TABLE basis_work_items")
        raw.execute("DROP TABLE basis_rollouts")
        raw.execute("UPDATE indexcal_schema_version SET version = 10")
        raw.commit()

    restarted = create_app(config)
    with restarted.app_context(), db_session() as db:
        assert db.execute(
            select(func.max(BasisRollout.target_basis_id)).where(
                BasisRollout.company_id == migrated
            )
        ).scalar_one() is not None
        rollout = db.scalar(
            select(BasisRollout).where(BasisRollout.company_id == migrated)
        )
        assert rollout.kind == "initial"
        assert rollout.status == "enumerating"
        assert db.scalar(
            select(func.count(BasisRollout.target_basis_id)).where(
                BasisRollout.company_id == ready
            )
        ) == 0
        ready_state = db.get(CompanyBasisState, ready)
        assert ready_state.comparison_ready == 1
        assert db.get(AnalysisRun, run_id).result == historical_result
        interrupted_run = db.get(AnalysisRun, unfinished_id)
        assert interrupted_run.status == "interrupted"
        assert interrupted_run.result == {"historical": 2}
        assert db.scalar(
            select(BatchItem.status).where(BatchItem.run_id == unfinished_id)
        ) == "interrupted"
        assert db.get(BatchItem, source_only_id).status == "failed"
        assert db.get(SourceLog, preserved_source_id).raw_bytes == b"preserved source"
        unchanged_attempt = db.get(BatchSlotAttempt, active_attempt_id)
        assert unchanged_attempt.status == "running"
        assert unchanged_attempt.lease_owner == "upload-worker"
        assert unchanged_attempt.lease_token == "active-upload-token"
        assert unchanged_attempt.lease_expires_at == active_lease_deadline
        assert db.get(CompanyBasisState, leased_company).comparison_ready == 0
        assert db.scalar(
            select(func.count(BasisRollout.target_basis_id)).where(
                BasisRollout.company_id == leased_company
            )
        ) == 1
        assert db.get(RecalculationJob, job_id).items == [{"historical": True}]
        target = rollout.target_basis_id

    with restarted.app_context():
        _enumerate(migrated, target)
        with write_session() as db:
            lease = claim_basis_work(
                db,
                owner="backfill-worker",
                now=1_000.0,
                lease_seconds=20.0,
                company_id=migrated,
            )
            assert lease.run_id == run_id
        _finish_one(lease, 1_001.0, {"metric": 1.0})
        with write_session() as db:
            cutover_basis(
                db,
                company_id=migrated,
                target_basis_id=target,
                now=1_002.0,
            )
        with db_session() as db:
            assert db.get(CompanyBasisState, migrated).comparison_ready == 1
            assert db.get(AnalysisRun, run_id).result == historical_result
            assert db.get(RecalculationJob, job_id).status == "failed"
            assert get_rollout_progress(
                db,
                company_id=migrated,
                target_basis_id=target,
            ).status == "cutover"
            source_only_outcome = get_confirmed_outcome(
                db,
                company_id=migrated,
                evidence_kind="legacy_failure",
                evidence_id=source_only_id,
            )
            assert source_only_outcome.failure_category == "source_only_failure"


def test_candidate_and_job_roll_back_together(app):
    with app.test_request_context("/"):
        company_id = _company("rollout-rollback")
        with db_session() as db:
            state = db.get(CompanyBasisState, company_id)
            original_basis = state.confirmed_basis_id
            original_count = db.scalar(
                select(func.count(BasisRevision.id)).where(
                    BasisRevision.company_id == company_id
                )
            )
        with pytest.raises(RuntimeError, match="caller rollback"):
            with write_session() as db:
                begin_candidate_rollout(
                    db,
                    company_id=company_id,
                    actor="rollback-test",
                )
                raise RuntimeError("caller rollback")
        with db_session() as db:
            state = db.get(CompanyBasisState, company_id)
            assert state.confirmed_basis_id == original_basis
            assert state.candidate_basis_id is None
            assert db.scalar(
                select(func.count(BasisRevision.id)).where(
                    BasisRevision.company_id == company_id
                )
            ) == original_count
            assert db.scalar(
                select(func.count(BasisRollout.target_basis_id)).where(
                    BasisRollout.company_id == company_id
                )
            ) == 0


def test_permanent_failure_survives_sync_and_cuts_over_while_infrastructure_is_fair(app):
    with app.test_request_context("/"):
        company_id = _company("rollout-failure-state")
        with write_session() as db:
            first_run = _standalone_run(db, company_id, 1)
            second_run = _standalone_run(db, company_id, 2)
            rollout = begin_candidate_rollout(
                db,
                company_id=company_id,
                actor="failure-state-test",
            )
            target = rollout.target_basis_id
        _enumerate(company_id, target)

        with write_session() as db:
            first_lease = claim_basis_work(
                db,
                owner="failure-worker",
                now=100.0,
                lease_seconds=20.0,
                company_id=company_id,
            )
            assert first_lease.run_id == first_run.id
            finalize_basis_work(
                db,
                work_item_id=first_lease.work_item_id,
                owner=first_lease.owner,
                token=first_lease.token,
                lease_generation=first_lease.lease_generation,
                now=101.0,
                failure_category="infrastructure",
                failure_detail="temporary capacity loss",
                retryable=False,
                retry_after_seconds=10.0,
            )
            second_lease = claim_basis_work(
                db,
                owner="healthy-worker",
                now=102.0,
                lease_seconds=20.0,
                company_id=company_id,
            )
            assert second_lease.run_id == second_run.id
        _finish_one(second_lease, 103.0, {"metric": 2.0})

        with write_session() as db:
            retried = claim_basis_work(
                db,
                owner="failure-worker-2",
                now=112.0,
                lease_seconds=20.0,
                company_id=company_id,
            )
            assert retried.run_id == first_run.id
            finalize_basis_work(
                db,
                work_item_id=retried.work_item_id,
                owner=retried.owner,
                token=retried.token,
                lease_generation=retried.lease_generation,
                now=113.0,
                failure_category="calculation_failed",
                failure_detail="input cannot produce the required metric",
            )
        with pytest.raises(BasisRolloutConflict, match="identity changed"):
            with write_session() as db:
                pin = db.scalar(
                    select(BatchSettingPin)
                    .join(BatchItem, BatchItem.batch_id == BatchSettingPin.batch_id)
                    .where(BatchItem.run_id == first_run.id)
                )
                pin.analyte = "changed-target"
                sync_run_work(db, run_id=first_run.id)
        with write_session() as db:
            synced = sync_run_work(db, run_id=first_run.id)
            same_item = next(item for item in synced if item.basis_id == target)
            assert same_item.id == retried.work_item_id
            assert same_item.status == "terminal"
            assert same_item.failure_category == "calculation_failed"
            cutover_basis(
                db,
                company_id=company_id,
                target_basis_id=target,
                now=114.0,
            )

        with db_session() as db:
            failed = get_confirmed_outcome(
                db,
                company_id=company_id,
                evidence_kind="run",
                evidence_id=first_run.id,
            )
            assert failed.status == "terminal"
            assert failed.failure_category == "calculation_failed"
            assert failed.result_key is None


def test_exact_company_batch_target_and_finite_time_contracts(app):
    with app.test_request_context("/"):
        first = _company("rollout-exact-first")
        second = _company("rollout-exact-second")
        with write_session() as db:
            first_slot, first_attempt = _slot(
                db, first, 1, status="succeeded"
            )
            other_run = _standalone_run(db, first, 2)
            foreign_run = _standalone_run(db, second, 1)
            rollout = begin_candidate_rollout(
                db,
                company_id=first,
                actor="exact-input-test",
            )
            target = rollout.target_basis_id

        with pytest.raises(BasisRolloutConflict, match="company and batch"):
            with write_session() as db:
                attempt = db.get(BatchSlotAttempt, first_attempt.id)
                item = db.get(BatchItem, first_slot.batch_item_id)
                attempt.source_id = other_run.source_id
                attempt.run_id = other_run.id
                item.source_id = other_run.source_id
                item.run_id = other_run.id
                sync_slot_work(db, slot_id=first_slot.id)

        with pytest.raises(BasisRolloutConflict, match="company and batch"):
            with write_session() as db:
                attempt = db.get(BatchSlotAttempt, first_attempt.id)
                item = db.get(BatchItem, first_slot.batch_item_id)
                attempt.source_id = foreign_run.source_id
                attempt.run_id = foreign_run.id
                item.source_id = foreign_run.source_id
                item.run_id = foreign_run.id
                sync_slot_work(db, slot_id=first_slot.id)

        with pytest.raises(BasisRolloutConflict, match="target differs"):
            with write_session() as db:
                sync_run_work(db, run_id=foreign_run.id, analyte="wrong-target")

        with pytest.raises(ValueError, match="finite positive"):
            with write_session() as db:
                claim_basis_work(
                    db,
                    owner="invalid-time",
                    now=float("nan"),
                    lease_seconds=10.0,
                )
        with pytest.raises(ValueError, match="finite positive"):
            with write_session() as db:
                claim_basis_work(
                    db,
                    owner="invalid-time",
                    now=100.0,
                    lease_seconds=float("inf"),
                )
        with pytest.raises(IntegrityError):
            with write_session() as db:
                _slot(
                    db,
                    first,
                    3,
                    status="reserved",
                    receive_expires_at=float("inf"),
                )

        _enumerate(first, target)


def test_cutover_detects_missing_producer_sync_without_repairing_queue(app):
    with app.test_request_context("/"):
        company_id = _company("rollout-missing-sync")
        with write_session() as db:
            run = _standalone_run(db, company_id, 1)
            rollout = begin_candidate_rollout(
                db,
                company_id=company_id,
                actor="missing-sync-test",
            )
            target = rollout.target_basis_id
        _enumerate(company_id, target)
        with write_session() as db:
            lease = claim_basis_work(
                db,
                owner="worker",
                now=100.0,
                lease_seconds=20.0,
                company_id=company_id,
            )
        _finish_one(lease, 101.0, {"metric": 1.0})

        with write_session() as db:
            late_run = _standalone_run(db, company_id, 2)
        with pytest.raises(BasisRolloutNotReady, match="blocker"):
            with write_session() as db:
                cutover_basis(
                    db,
                    company_id=company_id,
                    target_basis_id=target,
                    now=102.0,
                )
        with db_session() as db:
            assert db.scalar(
                select(func.count(BasisWorkItem.id)).where(
                    BasisWorkItem.basis_id == target,
                    BasisWorkItem.evidence_kind == "run",
                    BasisWorkItem.evidence_id == late_run.id,
                )
            ) == 0


def test_queue_writes_do_not_select_raw_blob_or_historical_result(app):
    with app.test_request_context("/"):
        company_id = _company("rollout-narrow-reads")
        with write_session() as db:
            _standalone_run(db, company_id, 1)
        engine = app.extensions["indexcal_engine"]
        selected: list[str] = []

        def record_select(_conn, _cursor, statement, _parameters, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                selected.append(statement.lower())

        event.listen(engine, "before_cursor_execute", record_select)
        try:
            with write_session() as db:
                rollout = begin_candidate_rollout(
                    db,
                    company_id=company_id,
                    actor="narrow-read-test",
                )
                target = rollout.target_basis_id
            _enumerate(company_id, target)
            with write_session() as db:
                lease = claim_basis_work(
                    db,
                    owner="narrow-worker",
                    now=100.0,
                    lease_seconds=20.0,
                    company_id=company_id,
                )
                assert lease is not None
        finally:
            event.remove(engine, "before_cursor_execute", record_select)

        assert selected
        assert all("source_logs.raw_bytes" not in statement for statement in selected)
        assert all("analysis_runs.result" not in statement for statement in selected)


@pytest.mark.parametrize("same_transaction", [False, True])
def test_cutover_rejects_null_source_batch_after_exact_slot_result(app, same_transaction):
    with app.test_request_context("/"):
        company_id = _company("rollout-null-owner")
        with write_session() as db:
            slot, attempt = _slot(db, company_id, 1, status="succeeded")
            rollout = begin_candidate_rollout(
                db,
                company_id=company_id,
                actor="null-owner-test",
            )
            target = rollout.target_basis_id
            source_id = attempt.source_id
        _enumerate(company_id, target)
        with write_session() as db:
            lease = claim_basis_work(
                db,
                owner="null-owner-worker",
                now=100.0,
                lease_seconds=20.0,
                company_id=company_id,
            )
            assert lease.slot_id == slot.id
        _finish_one(lease, 101.0, {"metric": 1.0})

        if not same_transaction:
            with write_session() as db:
                db.get(SourceLog, source_id).batch_id = None
        with pytest.raises(BasisRolloutNotReady, match="blocker"):
            with write_session() as db, db.no_autoflush:
                rollout = db.get(BasisRollout, target)
                state = db.get(CompanyBasisState, company_id)
                assert state.candidate_basis_id == rollout.target_basis_id
                if same_transaction:
                    db.get(SourceLog, source_id).batch_id = None
                cutover_basis(
                    db,
                    company_id=company_id,
                    target_basis_id=target,
                    now=102.0,
                )


def test_same_batch_slots_cannot_share_source_or_run_ownership(app):
    with app.test_request_context("/"):
        company_id = _company("rollout-same-batch-owner")
        with write_session() as db:
            first_slot, first_attempt = _slot(
                db,
                company_id,
                1,
                status="succeeded",
            )
            _second_slot, second_attempt = _second_successful_slot(
                db,
                first_slot.id,
                1,
            )
            first_slot_id = first_slot.id
            first_attempt_id = first_attempt.id
            second_attempt_id = second_attempt.id

        with pytest.raises(IntegrityError):
            with write_session() as db:
                first = db.get(BatchSlotAttempt, first_attempt_id)
                second = db.get(BatchSlotAttempt, second_attempt_id)
                item = db.get(
                    BatchItem,
                    db.get(BatchManifestSlot, first_slot_id).batch_item_id,
                )
                first.source_id = second.source_id
                first.run_id = second.run_id
                item.source_id = second.source_id
                item.run_id = second.run_id
                db.flush()


def test_child_run_uses_source_batch_target_and_unknown_target_still_calculates(app):
    with app.test_request_context("/"):
        company_id = _company("rollout-child-target")
        with write_session() as db:
            parent = _standalone_run(
                db,
                company_id,
                1,
                analyte="IL-6",
            )
            child = AnalysisRun(
                source_id=parent.source_id,
                company_id=company_id,
                parent_id=parent.id,
                alpha=1.0,
                alpha_mode="unregistered",
                concentration=parent.concentration,
                version="child-engine",
                repairs=[],
                result={"child": True},
                status="succeeded",
                error=None,
            )
            db.add(child)
            unknown = _standalone_run(
                db,
                company_id,
                2,
                analyte=None,
            )
            db.flush()
            rollout = begin_candidate_rollout(
                db,
                company_id=company_id,
                actor="child-target-test",
            )
            target = rollout.target_basis_id
            parent_id = parent.id
            child_id = child.id
            unknown_id = unknown.id
        _enumerate(company_id, target)

        with db_session() as db:
            work = {
                item.run_id: item
                for item in db.scalars(
                    select(BasisWorkItem).where(
                        BasisWorkItem.basis_id == target,
                        BasisWorkItem.evidence_kind == "run",
                    )
                )
            }
            assert set(work) == {parent_id, child_id, unknown_id}
            assert work[parent_id].analyte == "IL-6"
            assert work[child_id].analyte == "IL-6"
            assert work[unknown_id].analyte is None
            assert {item.status for item in work.values()} == {"pending"}

        completed: set[int] = set()
        while len(completed) < 3:
            with write_session() as db:
                lease = claim_basis_work(
                    db,
                    owner=f"target-worker-{len(completed)}",
                    now=200.0 + len(completed) * 2,
                    lease_seconds=20.0,
                    company_id=company_id,
                )
                assert lease is not None
            completed.add(lease.run_id)
            _finish_one(
                lease,
                201.0 + len(completed) * 2,
                {"metric": lease.run_id},
            )
        assert completed == {parent_id, child_id, unknown_id}
        with write_session() as db:
            cutover_basis(
                db,
                company_id=company_id,
                target_basis_id=target,
                now=210.0,
            )


def test_infrastructure_retry_survives_identical_sync_and_remains_fair(app):
    with app.test_request_context("/"):
        company_id = _company("rollout-infra-sync")
        with write_session() as db:
            first = _standalone_run(db, company_id, 1)
            second = _standalone_run(db, company_id, 2)
            rollout = begin_candidate_rollout(
                db,
                company_id=company_id,
                actor="infra-sync-test",
            )
            target = rollout.target_basis_id
            first_id = first.id
            second_id = second.id
        _enumerate(company_id, target)

        with write_session() as db:
            lease = claim_basis_work(
                db,
                owner="infra-worker",
                now=100.0,
                lease_seconds=20.0,
                company_id=company_id,
            )
            assert lease.run_id == first_id
            finalize_basis_work(
                db,
                work_item_id=lease.work_item_id,
                owner=lease.owner,
                token=lease.token,
                lease_generation=lease.lease_generation,
                now=101.0,
                failure_category="infrastructure",
                failure_detail="temporary capacity loss",
                retry_after_seconds=10.0,
            )
            before = db.get(BasisWorkItem, lease.work_item_id)
            expected = (
                before.status,
                before.failure_category,
                before.failure_detail,
                before.failure_count,
                before.next_eligible_at,
            )
            synced = sync_run_work(db, run_id=first_id)
            same = next(item for item in synced if item.basis_id == target)
            assert (
                same.status,
                same.failure_category,
                same.failure_detail,
                same.failure_count,
                same.next_eligible_at,
            ) == expected
            healthy = claim_basis_work(
                db,
                owner="healthy-worker",
                now=102.0,
                lease_seconds=20.0,
                company_id=company_id,
            )
            assert healthy.run_id == second_id
