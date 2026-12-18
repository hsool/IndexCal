import hashlib
import math
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Event, current_thread
from time import sleep

import pytest
from sqlalchemy import select

from indexcal import create_app
from indexcal.auth import create_company
from indexcal import basis_worker
from indexcal.calc import experimental as experimental_module
from indexcal.calc.experimental import compute_experimental_candidate
from indexcal.calc.indices import analyze
from indexcal.calc.logio import parse_log
from indexcal.basis_rollout import (
    BasisLeaseConflict,
    begin_candidate_rollout,
    claim_basis_work,
    enumerate_rollout_page,
    finalize_basis_work,
    seed_initial_rollout,
)
from indexcal.db import db_session, write_session
from indexcal.models import (
    AnalysisRun,
    BasisWorkItem,
    BasisWorkResult,
    Batch,
    BatchItem,
    BatchManifest,
    BatchManifestSlot,
    BatchSlotAttempt,
    CalibrationRevision,
    Company,
    CompanyBasisState,
    SourceLog,
)


@pytest.fixture
def app(tmp_path):
    return create_app(
        {
            "DATA_DIR": tmp_path,
            "SECRET_KEY": "basis-worker-test-key",
            "TESTING": True,
            "SESSION_COOKIE_SECURE": False,
        }
    )


def _raw_log(test_midpoint: float = 170, ref_midpoint: float = 180) -> bytes:
    start = datetime(2026, 12, 8, 17)
    lines = ["DATE,TIME,SEQ_NUM,TEST,RET"]
    for index in range(405):
        observed = start + timedelta(seconds=index)
        test = 2_000 + 48_000 / (1 + math.exp(-0.03 * (index - test_midpoint)))
        ref = 2_000 + 48_000 / (1 + math.exp(-0.03 * (index - ref_midpoint)))
        lines.append(
            f"{observed:%Y-%m-%d},{observed:%H:%M:%S},{index},{test},{ref}"
        )
    return ("\n".join(lines) + "\n").encode()


def _company(name: str) -> int:
    return create_company(name, f"password-{name}")


def _standalone_run(
    db,
    company_id: int,
    *,
    serial: str,
    channel: str = "CH1",
    raw: bytes | None = None,
):
    raw = raw or _raw_log()
    filename = f"LOG_{serial}_{channel}_20261208_170000.csv"
    source = SourceLog(
        company_id=company_id,
        batch_id=None,
        filename=filename,
        serial=serial,
        channel=channel,
        raw_bytes=raw,
        sha256=hashlib.sha256(raw).hexdigest(),
        concentration=1.0,
    )
    db.add(source)
    db.flush()
    run = AnalysisRun(
        source_id=source.id,
        company_id=company_id,
        alpha=1.0,
        alpha_mode="unregistered",
        concentration=1.0,
        version="historical",
        repairs=[],
        result={"historical": True},
        status="succeeded",
        error=None,
    )
    db.add(run)
    db.flush()
    return source, run


def _completed_slot(db, company_id: int, *, serial: str):
    state = db.get(CompanyBasisState, company_id)
    raw = _raw_log()
    digest = hashlib.sha256(raw).hexdigest()
    filename = f"LOG_{serial}_CH1_20261208_170000.csv"
    batch = Batch(company_id=company_id, memo="worker batch")
    db.add(batch)
    db.flush()
    manifest = BatchManifest(
        batch_id=batch.id,
        company_id=company_id,
        request_key=f"worker-{company_id}",
        fingerprint="a" * 64,
        basis_id=state.confirmed_basis_id,
        analyte="IL-6",
        initial_memo="",
    )
    item = BatchItem(
        batch_id=batch.id,
        filename=filename,
        source_id=None,
        run_id=None,
        status="succeeded",
        error=None,
    )
    db.add_all((manifest, item))
    db.flush()
    slot = BatchManifestSlot(
        batch_id=batch.id,
        batch_item_id=item.id,
        ordinal=0,
        slot_key="sample",
        filename=filename,
        expected_size=len(raw),
        expected_sha256=digest,
        concentration=1.0,
        concentration_unit="pg/mL",
        current_attempt_id=None,
    )
    db.add(slot)
    db.flush()
    source = SourceLog(
        company_id=company_id,
        batch_id=batch.id,
        filename=filename,
        serial=serial,
        channel="CH1",
        raw_bytes=raw,
        sha256=digest,
        concentration=1.0,
    )
    db.add(source)
    db.flush()
    run = AnalysisRun(
        source_id=source.id,
        company_id=company_id,
        alpha=1.0,
        alpha_mode="unregistered",
        concentration=1.0,
        version="historical",
        repairs=[],
        result={"historical": True},
        status="succeeded",
        error=None,
    )
    db.add(run)
    db.flush()
    attempt = BatchSlotAttempt(
        slot_id=slot.id,
        previous_attempt_id=None,
        generation=1,
        request_key=None,
        status="succeeded",
        credential_epoch=1,
        grant_expires_at=10.0,
        receive_expires_at=20.0,
        source_id=source.id,
        run_id=run.id,
        error=None,
    )
    db.add(attempt)
    db.flush()
    slot.current_attempt_id = attempt.id
    item.source_id = source.id
    item.run_id = run.id
    return source, run, attempt


def _incomplete_slot(
    db,
    company_id: int,
    *,
    ordinal: int,
    status: str = "reserved",
    receive_expires_at: float = 10_000,
    lease_expires_at: float | None = None,
):
    state = db.get(CompanyBasisState, company_id)
    raw = _raw_log()
    digest = hashlib.sha256(raw).hexdigest()
    filename = f"LOG_{company_id:04d}_CH1_20261208_17{ordinal:04d}.csv"
    batch = Batch(company_id=company_id, memo=f"incomplete-{ordinal}")
    db.add(batch)
    db.flush()
    manifest = BatchManifest(
        batch_id=batch.id,
        company_id=company_id,
        request_key=f"incomplete-{company_id}-{ordinal}",
        fingerprint=f"{ordinal + 1:064x}",
        basis_id=state.confirmed_basis_id,
        analyte="IL-6",
        initial_memo="",
    )
    item = BatchItem(
        batch_id=batch.id,
        filename=filename,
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
        slot_key=f"incomplete-{ordinal}",
        filename=filename,
        expected_size=len(raw),
        expected_sha256=digest,
        concentration=1.0,
        concentration_unit="pg/mL",
        current_attempt_id=None,
    )
    db.add(slot)
    db.flush()

    source = None
    run = None
    if status in {"pending", "running"}:
        source = SourceLog(
            company_id=company_id,
            batch_id=batch.id,
            filename=filename,
            serial=f"{company_id:04d}",
            channel="CH1",
            raw_bytes=raw,
            sha256=digest,
            concentration=1.0,
        )
        db.add(source)
        db.flush()
        run = AnalysisRun(
            source_id=source.id,
            company_id=company_id,
            alpha=1.0,
            alpha_mode="unregistered",
            concentration=1.0,
            version="historical",
            repairs=[],
            result=None,
            status=status,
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
        status=status,
        credential_epoch=1,
        grant_expires_at=20_000,
        receive_expires_at=receive_expires_at,
        lease_owner="producer" if lease_expires_at is not None else None,
        lease_token="producer-token" if lease_expires_at is not None else None,
        lease_expires_at=lease_expires_at,
        source_id=source.id if source is not None else None,
        run_id=run.id if run is not None else None,
        error=None,
    )
    db.add(attempt)
    db.flush()
    slot.current_attempt_id = attempt.id
    return slot, attempt


def _candidate(
    db,
    company_id: int,
    *,
    gamma: float = 0.31,
    soft_lambda: float = 2.75,
):
    return begin_candidate_rollout(
        db,
        company_id=company_id,
        actor="basis-worker-test",
        gamma=gamma,
        soft_lambda=soft_lambda,
    )


def test_two_processes_use_pinned_numeric_basis_after_authorization_expires(
    app, tmp_path
):
    with app.app_context():
        registered_company = _company("worker-registered")
        unregistered_company = _company("worker-unregistered")
        with write_session() as db:
            registered_source, _, _ = _completed_slot(
                db, registered_company, serial="0001"
            )
            unregistered_source, _ = _standalone_run(
                db, unregistered_company, serial="0002"
            )
            db.add(
                CalibrationRevision(
                    company_id=registered_company,
                    serial=registered_source.serial,
                    channel=registered_source.channel,
                    revision=1,
                    alpha=1.0,
                    mode="manual",
                    n=1,
                    sd=0.0,
                    reason="registered one",
                    producer_version="test",
                )
            )
            registered_rollout = _candidate(db, registered_company)
            unregistered_rollout = _candidate(db, unregistered_company)
            db.get(Company, registered_company).credential_epoch += 1
            db.get(Company, unregistered_company).credential_epoch += 1

        first_engine = app.extensions["indexcal_engine"]
        second_engine = basis_worker.create_worker_engine(
            tmp_path / "indexcal.sqlite3"
        )
        try:
            first = basis_worker.run_basis_worker_cycle(
                first_engine,
                owner="process-one",
                company_id=registered_company,
                now=1_000,
            )
            second = basis_worker.run_basis_worker_cycle(
                second_engine,
                owner="process-two",
                company_id=unregistered_company,
                now=1_000,
            )
        finally:
            second_engine.dispose()

        assert first.work_outcome == second.work_outcome == "succeeded"
        assert first.cutovers == second.cutovers == 1
        with db_session() as db:
            registered_state = db.get(CompanyBasisState, registered_company)
            unregistered_state = db.get(CompanyBasisState, unregistered_company)
            assert registered_state.confirmed_basis_id == registered_rollout.target_basis_id
            assert unregistered_state.confirmed_basis_id == unregistered_rollout.target_basis_id
            registered_payload = db.scalar(
                select(BasisWorkResult.payload)
                .join(BasisWorkItem)
                .where(BasisWorkItem.company_id == registered_company)
            )
            unregistered_payload = db.scalar(
                select(BasisWorkResult.payload)
                .join(BasisWorkItem)
                .where(BasisWorkItem.company_id == unregistered_company)
            )

        assert set(
            ("result", "experimental", "alpha", "gamma", "soft_lambda", "method_version")
        ).issubset(registered_payload)
        assert registered_payload["alpha"] == 1.0
        assert registered_payload["alpha_mode"] == "manual"
        assert registered_payload["calibration_revision_id"] is not None
        assert unregistered_payload["alpha"] == 1.0
        assert unregistered_payload["alpha_mode"] == "unregistered"
        assert unregistered_payload["calibration_revision_id"] is None
        for payload in (registered_payload, unregistered_payload):
            assert payload["gamma"] == 0.31
            assert payload["soft_lambda"] == 2.75
            assert payload["experimental"]["gamma"] == 0.31
            assert payload["experimental"]["soft_lambda"] == 2.75
            assert payload["experimental"]["method_version"] == payload["method_version"]
            assert payload["result"]["alpha"] == payload["alpha"]
            expected = compute_experimental_candidate(
                payload["result"], 0.31, 2.75
            )
            assert payload["experimental"]["index_k_adjusted"] == pytest.approx(
                expected["index_k_adjusted"]
            )
            assert payload["experimental"]["index_soft_k"] == pytest.approx(
                expected["index_soft_k"]
            )


def test_retry_bytes_use_current_generation_and_non_default_alpha(app):
    with app.app_context():
        company_id = _company("worker-retry-bytes")
        with write_session() as db:
            _, _, first_attempt = _completed_slot(
                db, company_id, serial="0010"
            )
            slot = db.get(BatchManifestSlot, first_attempt.slot_id)
            item = db.get(BatchItem, slot.batch_item_id)
            replacement_raw = _raw_log(test_midpoint=155, ref_midpoint=182)
            replacement_digest = hashlib.sha256(replacement_raw).hexdigest()
            replacement_source = SourceLog(
                company_id=company_id,
                batch_id=slot.batch_id,
                filename=slot.filename,
                serial="0010",
                channel="CH1",
                raw_bytes=replacement_raw,
                sha256=replacement_digest,
                concentration=1.0,
            )
            db.add(replacement_source)
            db.flush()
            replacement_run = AnalysisRun(
                source_id=replacement_source.id,
                company_id=company_id,
                alpha=1.0,
                alpha_mode="unregistered",
                concentration=1.0,
                version="historical",
                repairs=[],
                result={"historical": "replacement"},
                status="succeeded",
                error=None,
            )
            db.add(replacement_run)
            db.flush()
            retry = BatchSlotAttempt(
                slot_id=slot.id,
                previous_attempt_id=first_attempt.id,
                generation=2,
                request_key="retry-with-new-bytes",
                status="succeeded",
                credential_epoch=1,
                grant_expires_at=10.0,
                receive_expires_at=20.0,
                source_id=replacement_source.id,
                run_id=replacement_run.id,
                error=None,
            )
            db.add(retry)
            db.flush()
            slot.current_attempt_id = retry.id
            item.source_id = replacement_source.id
            item.run_id = replacement_run.id
            db.add(
                CalibrationRevision(
                    company_id=company_id,
                    serial="0010",
                    channel="CH1",
                    revision=1,
                    alpha=1.25,
                    mode="manual",
                    n=1,
                    sd=0.0,
                    reason="non-default retry alpha",
                    producer_version="test",
                )
            )
            rollout = _candidate(db, company_id)

        cycle = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="retry-byte-process",
            company_id=company_id,
            now=1_000,
        )
        assert cycle.work_outcome == "succeeded"
        assert cycle.cutovers == 1
        with db_session() as db:
            work = db.scalar(
                select(BasisWorkItem).where(
                    BasisWorkItem.basis_id == rollout.target_basis_id
                )
            )
            result = db.get(BasisWorkResult, work.id)
        expected = analyze(
            parse_log(slot.filename, replacement_raw),
            alpha=1.25,
            calibrated=True,
        )
        assert work.representative_generation == 2
        assert result.input_version == f"sha256:{replacement_digest}"
        assert result.payload["alpha"] == 1.25
        assert result.payload["result"]["net_delta_t50"] == pytest.approx(
            expected["net_delta_t50"]
        )
        assert result.result_key


def test_worker_recovers_only_bounded_company_expirations(app):
    with app.app_context():
        company_id = _company("worker-expiry-scope")
        other_company_id = _company("worker-expiry-other")
        with write_session() as db:
            _, expired_reserved = _incomplete_slot(
                db,
                company_id,
                ordinal=1,
                receive_expires_at=10,
            )
            _, expired_processing = _incomplete_slot(
                db,
                company_id,
                ordinal=2,
                status="running",
                receive_expires_at=100,
                lease_expires_at=10,
            )
            _, valid_reserved = _incomplete_slot(
                db,
                company_id,
                ordinal=3,
                receive_expires_at=10_000,
            )
            _, other_expired = _incomplete_slot(
                db,
                other_company_id,
                ordinal=4,
                receive_expires_at=10,
            )
            _candidate(db, company_id)

        first = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="expiry-process",
            company_id=company_id,
            now=100,
            recovery_limit=1,
        )
        second = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="expiry-process",
            company_id=company_id,
            now=100,
            recovery_limit=1,
        )
        assert first.expired_attempts == second.expired_attempts == 1
        with db_session() as db:
            assert db.get(BatchSlotAttempt, expired_reserved.id).status == "interrupted"
            assert db.get(BatchSlotAttempt, expired_processing.id).status == "interrupted"
            assert db.get(BatchSlotAttempt, valid_reserved.id).status == "reserved"
            assert db.get(BatchSlotAttempt, other_expired.id).status == "reserved"


def test_active_lease_survives_worker_start_then_expiry_is_released(app, monkeypatch):
    with app.app_context():
        company_id = _company("worker-takeover")
        with write_session() as db:
            _standalone_run(db, company_id, serial="0003")
            rollout = _candidate(db, company_id)
            enumerate_rollout_page(
                db,
                company_id=company_id,
                target_basis_id=rollout.target_basis_id,
            )
        with write_session() as db:
            old_lease = claim_basis_work(
                db,
                owner="old-process",
                company_id=company_id,
                now=100,
                lease_seconds=10,
            )
        assert old_lease is not None

        before_expiry = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="new-process",
            company_id=company_id,
            now=105,
        )
        assert not before_expiry.claimed
        assert before_expiry.cutovers == 0
        assert before_expiry.expired_attempts == 0
        assert before_expiry.expired_lease_takeovers == 0
        with db_session() as db:
            active = db.get(BasisWorkItem, old_lease.work_item_id)
            assert active.status == "leased"
            assert active.lease_owner == "old-process"
            assert active.lease_generation == old_lease.lease_generation

        original_process_lease = basis_worker._process_lease
        takeover_leases = []

        def observe_takeover(engine, lease, **options):
            takeover_leases.append(lease)
            return original_process_lease(engine, lease, **options)

        monkeypatch.setattr(basis_worker, "_process_lease", observe_takeover)
        after_expiry = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="new-process",
            company_id=company_id,
            now=111,
        )
        assert after_expiry.work_outcome == "succeeded"
        assert after_expiry.cutovers == 1
        assert after_expiry.expired_attempts == 0
        assert after_expiry.expired_lease_takeovers == 1
        assert len(takeover_leases) == 1
        assert takeover_leases[0].expired_takeover
        assert takeover_leases[0].token != old_lease.token
        with write_session() as db:
            with pytest.raises(BasisLeaseConflict, match="stale or expired"):
                finalize_basis_work(
                    db,
                    work_item_id=old_lease.work_item_id,
                    owner=old_lease.owner,
                    token=old_lease.token,
                    lease_generation=old_lease.lease_generation,
                    now=109,
                    payload={"stale": True},
                    input_version="stale",
                )
        with db_session() as db:
            work = db.get(BasisWorkItem, old_lease.work_item_id)
            result = db.get(BasisWorkResult, old_lease.work_item_id)
            assert work.lease_generation == old_lease.lease_generation + 1
            assert result.payload.get("stale") is None


def test_worker_reports_oldest_pending_age_from_injected_clock(app):
    with app.app_context():
        company_id = _company("worker-pending-age")
        with write_session() as db:
            _standalone_run(db, company_id, serial="0011")
            _standalone_run(db, company_id, serial="0013")
            rollout = _candidate(db, company_id)
            enumerate_rollout_page(
                db,
                company_id=company_id,
                target_basis_id=rollout.target_basis_id,
            )
            pending_items = db.scalars(
                select(BasisWorkItem).where(
                    BasisWorkItem.company_id == company_id,
                    BasisWorkItem.status == "pending",
                ).order_by(BasisWorkItem.id)
            ).all()
            assert len(pending_items) == 2
            for pending, timestamp in zip(pending_items, (900, 950), strict=True):
                pending.updated_at = datetime.fromtimestamp(
                    timestamp, timezone.utc
                ).isoformat()
                pending.next_eligible_at = 2_000

        cycle = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="pending-age-process",
            company_id=company_id,
            clock=lambda: 1_000,
        )

        assert not cycle.claimed
        assert cycle.oldest_pending_seconds == 100.0
        assert cycle.expired_lease_takeovers == 0


def test_supervisor_reports_stalled_backlog_without_logging_empty_cycles(app, monkeypatch):
    stop_event = Event()
    cycles = iter([None, 90, 91, 150, None])
    times = iter([1, 2, 3, 62, 63])
    reported = []

    def cycle(*_args, **_kwargs):
        age = next(cycles)
        if age is None and reported:
            stop_event.set()
        return basis_worker.WorkerCycleResult(0, 0, False, None, 0, oldest_pending_seconds=age)

    monkeypatch.setattr(basis_worker, 'run_basis_worker_cycle', cycle)
    monkeypatch.setattr(basis_worker, 'monotonic', lambda: next(times))
    basis_worker.run_basis_worker(
        app.extensions['indexcal_engine'].url.database, stop_event=stop_event,
        idle_seconds=.001, reporter=reported.append,
    )
    assert [result.oldest_pending_seconds for result in reported] == [90, 150]


def test_infrastructure_retries_but_corrupt_source_is_terminal(app, monkeypatch):
    with app.app_context():
        retry_company = _company("worker-infrastructure")
        corrupt_company = _company("worker-corrupt")
        with write_session() as db:
            _standalone_run(db, retry_company, serial="0004")
            corrupt_source, _ = _standalone_run(
                db, corrupt_company, serial="0005"
            )
            corrupt_source.raw_bytes += b"tampered"
            retry_rollout = _candidate(db, retry_company)
            corrupt_rollout = _candidate(db, corrupt_company)

        original_analyze = basis_worker.analyze

        def unavailable(*_args, **_kwargs):
            raise OSError("temporary compute host failure")

        monkeypatch.setattr(basis_worker, "analyze", unavailable)
        retry = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="retry-process",
            company_id=retry_company,
            now=200,
            retry_after_seconds=5,
        )
        assert retry.work_outcome == "retry"
        assert retry.cutovers == 0
        assert retry.expired_lease_takeovers == 0
        with db_session() as db:
            work = db.scalar(
                select(BasisWorkItem).where(
                    BasisWorkItem.basis_id == retry_rollout.target_basis_id
                )
            )
            assert work.status == "pending"
            assert work.failure_category == "infrastructure"
            assert work.next_eligible_at == 205

        monkeypatch.setattr(basis_worker, "analyze", original_analyze)
        recovered = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="retry-process",
            company_id=retry_company,
            now=205,
        )
        terminal = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="corrupt-process",
            company_id=corrupt_company,
            now=300,
        )
        assert recovered.work_outcome == "succeeded"
        assert recovered.cutovers == 1
        assert recovered.expired_lease_takeovers == 0
        assert terminal.work_outcome == "terminal"
        assert terminal.cutovers == 1
        with db_session() as db:
            corrupt_work = db.scalar(
                select(BasisWorkItem).where(
                    BasisWorkItem.basis_id == corrupt_rollout.target_basis_id
                )
            )
            assert corrupt_work.status == "terminal"
            assert corrupt_work.failure_category == "invalid_input"
            assert db.get(BasisWorkResult, corrupt_work.id) is None


def test_experimental_resource_failure_is_not_converted_to_missing_metric(
    monkeypatch,
):
    result = analyze(parse_log(
        "LOG_0009_CH1_20261208_170000.csv",
        _raw_log(),
    ))

    def unavailable(*_args, **_kwargs):
        raise OSError("numeric host unavailable")

    monkeypatch.setattr(
        experimental_module, "k_adjusted_index", unavailable
    )
    with pytest.raises(OSError, match="numeric host unavailable"):
        experimental_module.compute_experimental_candidate(result)


def test_deterministic_numeric_failure_is_terminal(app, monkeypatch):
    with app.app_context():
        company_id = _company("worker-numeric-failure")
        with write_session() as db:
            _standalone_run(db, company_id, serial="0011")
            rollout = _candidate(db, company_id)

        def invalid_numeric_input(*_args, **_kwargs):
            raise ValueError("deterministic numeric defect")

        monkeypatch.setattr(basis_worker, "analyze", invalid_numeric_input)
        cycle = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="numeric-process",
            company_id=company_id,
            now=350,
        )
        assert cycle.work_outcome == "terminal"
        assert cycle.cutovers == 1
        with db_session() as db:
            work = db.scalar(
                select(BasisWorkItem).where(
                    BasisWorkItem.basis_id == rollout.target_basis_id
                )
            )
            assert work.status == "terminal"
            assert work.failure_category == "calculation_failed"


def test_long_calculation_renews_the_same_lease_token(app, monkeypatch):
    with app.app_context():
        company_id = _company("worker-heartbeat")
        with write_session() as db:
            _standalone_run(db, company_id, serial="0007")
            _candidate(db, company_id)

        renew_threads = []
        original_renew = basis_worker.renew_basis_work
        original_calculate = basis_worker._calculate_payload

        def observed_renew(*args, **kwargs):
            renew_threads.append(current_thread().name)
            return original_renew(*args, **kwargs)

        def slow_calculation(*args, **kwargs):
            sleep(0.08)
            return original_calculate(*args, **kwargs)

        monkeypatch.setattr(basis_worker, "renew_basis_work", observed_renew)
        monkeypatch.setattr(basis_worker, "_calculate_payload", slow_calculation)
        cycle = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="heartbeat-process",
            company_id=company_id,
            lease_seconds=1,
            heartbeat_seconds=0.01,
        )

        assert cycle.work_outcome == "succeeded"
        assert "indexcal-basis-lease-heartbeat" in renew_threads
        with db_session() as db:
            work = db.scalar(
                select(BasisWorkItem).where(
                    BasisWorkItem.company_id == company_id
                )
            )
            assert work.lease_generation == 1
            assert work.lease_owner is None
            assert work.lease_token is None


def test_cycle_reads_claim_and_recovery_time_after_write_lock(app, monkeypatch):
    with app.app_context():
        company_id = _company("worker-lock-clock")
        original_write_session = basis_worker._write_session
        inside_write = False
        clock_calls = 0

        @contextmanager
        def tracked_write_session(engine):
            nonlocal inside_write
            with original_write_session(engine) as db:
                inside_write = True
                try:
                    yield db
                finally:
                    inside_write = False

        def guarded_clock():
            nonlocal clock_calls
            assert inside_write
            clock_calls += 1
            return 500.0

        monkeypatch.setattr(
            basis_worker, "_write_session", tracked_write_session
        )
        cycle = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="lock-clock-process",
            company_id=company_id,
            clock=guarded_clock,
        )
        assert not cycle.claimed
        assert clock_calls == 2


def test_failure_timestamp_after_lock_rejects_expired_owner(app, monkeypatch):
    with app.app_context():
        company_id = _company("worker-failure-clock")
        with write_session() as db:
            _standalone_run(db, company_id, serial="0012")
            rollout = _candidate(db, company_id)
            enumerate_rollout_page(
                db,
                company_id=company_id,
                target_basis_id=rollout.target_basis_id,
            )
        with write_session() as db:
            lease = claim_basis_work(
                db,
                owner="expiring-process",
                company_id=company_id,
                now=500,
                lease_seconds=10,
            )
        assert lease is not None

        original_write_session = basis_worker._write_session
        inside_write = False

        @contextmanager
        def tracked_write_session(engine):
            nonlocal inside_write
            with original_write_session(engine) as db:
                inside_write = True
                try:
                    yield db
                finally:
                    inside_write = False

        def after_wait_clock():
            assert inside_write
            return 511.0

        monkeypatch.setattr(
            basis_worker, "_write_session", tracked_write_session
        )
        with pytest.raises(BasisLeaseConflict, match="stale or expired"):
            basis_worker._finalize_failure(
                app.extensions["indexcal_engine"],
                lease,
                clock=after_wait_clock,
                category="calculation_failed",
                detail="must not publish after expiry",
                retryable=False,
                retry_after_seconds=5,
            )
        with db_session() as db:
            work = db.get(BasisWorkItem, lease.work_item_id)
            assert work.status == "leased"
            assert work.failure_category is None


def test_rollout_scan_wraps_past_blocked_front_companies(app):
    with app.app_context():
        company_ids = [
            _company(f"worker-scan-{ordinal}") for ordinal in range(3)
        ]
        rollout_ids = []
        with write_session() as db:
            for ordinal, company_id in enumerate(company_ids):
                _incomplete_slot(
                    db,
                    company_id,
                    ordinal=20 + ordinal,
                    receive_expires_at=10_000,
                )
                rollout_ids.append(
                    _candidate(db, company_id).target_basis_id
                )

        first = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="scan-process",
            now=600,
            max_rollouts=2,
        )
        second = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="scan-process",
            now=600,
            max_rollouts=2,
            rollout_after=first.next_rollout_cursor,
        )
        assert first.next_rollout_cursor == (
            company_ids[1],
            rollout_ids[1],
        )
        assert second.next_rollout_cursor == (
            company_ids[0],
            rollout_ids[0],
        )
        with db_session() as db:
            assert db.get(
                BasisWorkItem,
                db.scalar(
                    select(BasisWorkItem.id).where(
                        BasisWorkItem.basis_id == rollout_ids[2]
                    )
                ),
            ) is not None


def test_initial_backfill_uses_same_cycle_and_publishes_readiness(app):
    with app.app_context():
        company_id = _company("worker-initial")
        with write_session() as db:
            _standalone_run(db, company_id, serial="0006")
            state = db.get(CompanyBasisState, company_id)
            state.comparison_ready = 0
            rollout = seed_initial_rollout(db, company_id=company_id)

        cycle = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"],
            owner="initial-process",
            company_id=company_id,
            now=400,
        )
        assert cycle.enumerated == 1
        assert cycle.work_outcome == "succeeded"
        assert cycle.cutovers == 1
        with db_session() as db:
            state = db.get(CompanyBasisState, company_id)
            assert state.confirmed_basis_id == rollout.target_basis_id
            assert state.candidate_basis_id is None
            assert state.comparison_ready == 1
