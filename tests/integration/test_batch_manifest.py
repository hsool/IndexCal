from contextlib import contextmanager
import hashlib
import sqlite3
from threading import Event, Thread, get_ident

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from werkzeug.exceptions import Forbidden

from indexcal import create_app
from indexcal import services
from indexcal.auth import create_company, rotate_password, unlock
from indexcal.batch_manifest import (
    ManifestConflict,
    SlotAttemptConflict,
    accept_batch_manifest,
    get_batch_manifest,
    retry_batch_slot,
)
from indexcal.db import db_session, write_session
from indexcal.models import (
    AnalysisRun,
    BasisRevision,
    Batch,
    BatchItem,
    BatchManifest,
    BatchManifestSlot,
    BatchSlotAttempt,
    CalibrationRevision,
    CompanyBasisState,
    ExperimentalIndex,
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


def _company(name: str) -> tuple[int, str]:
    password = f"password-{name}"
    company_id = create_company(name, password)
    assert unlock(company_id, password)
    return company_id, password


def _slots() -> list[dict[str, object]]:
    return [
        {
            "slot_key": "sample-a",
            "filename": "LOG_23003560002_CH1_20261208_172500.csv",
            "size": 120,
            "sha256": "a" * 64,
            "concentration": 0,
            "unit": "pg/mL",
        },
        {
            "slot_key": "sample-b",
            "filename": "LOG_23003560002_CH1_20261208_172501.csv",
            "size": 240,
            "sha256": "b" * 64,
            "concentration": "1.50",
            "unit": "pg/mL",
        },
    ]


def _accept(company_id: int, request_key: str = "manifest-request-1"):
    return accept_batch_manifest(
        company_id,
        request_key,
        analyte="IL-6",
        memo="initial batch memo",
        slots=_slots(),
    )


def _analysis_raw(test: float = 1.0, ref: float = 2.0) -> bytes:
    return (
        "DATE,TIME,SEQ_NUM,TEST,RET\n"
        f"2026-12-08,17:25:00,1,{test},{ref}\n"
    ).encode()


def _analysis_filename(second: int = 0) -> str:
    return f"LOG_23003560002_CH1_20261208_1725{second:02d}.csv"


def _analysis_manifest(
    company_id: int,
    *,
    request_key: str,
    raw: bytes,
    filename: str | None = None,
):
    filename = filename or _analysis_filename()
    return accept_batch_manifest(
        company_id,
        request_key,
        analyte="IL-6",
        memo="manifest analysis",
        slots=[
            {
                "slot_key": "sample",
                "filename": filename,
                "size": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "concentration": "1.5",
                "unit": "pg/mL",
            }
        ],
    )


def _fake_result(log, alpha: float, calibrated: bool):
    return {
        "filename": log.filename,
        "alpha": alpha,
        "calibrated": calibrated,
        "calibration_enabled": True,
        "warnings": [],
    }


def test_accept_manifest_is_idempotent_and_preserves_ordered_slot_metadata(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-idempotency")
        accepted = _accept(company_id)
        assert accepted.created is True
        assert accepted.company_id == company_id
        assert [slot.ordinal for slot in accepted.slots] == [0, 1]
        assert [slot.slot_key for slot in accepted.slots] == [
            "sample-a",
            "sample-b",
        ]
        assert [slot.concentration for slot in accepted.slots] == [0.0, 1.5]
        assert [slot.concentration_unit for slot in accepted.slots] == [
            "pg/mL",
            "pg/mL",
        ]
        assert all(slot.attempt_generation == 1 for slot in accepted.slots)
        assert all(slot.attempt_status == "reserved" for slot in accepted.slots)

        equivalent_slots = _slots()
        equivalent_slots[0]["concentration"] = "0.000"
        equivalent_slots[0]["sha256"] = "A" * 64
        equivalent_slots[1]["concentration"] = 1.5
        repeated = accept_batch_manifest(
            company_id,
            "manifest-request-1",
            analyte="IL-6",
            memo="initial batch memo",
            slots=equivalent_slots,
        )
        assert repeated.created is False
        assert repeated.batch_id == accepted.batch_id
        assert repeated.basis_id == accepted.basis_id
        assert repeated.fingerprint == accepted.fingerprint
        assert repeated.slots == accepted.slots

        changed_slots = _slots()
        changed_slots[1]["filename"] = (
            "LOG_23003560002_CH1_20261208_172502.csv"
        )
        with pytest.raises(ManifestConflict, match="different batch manifest"):
            accept_batch_manifest(
                company_id,
                "manifest-request-1",
                analyte="IL-6",
                memo="initial batch memo",
                slots=changed_slots,
            )

        with db_session() as db:
            assert db.scalar(select(func.count(BatchManifest.batch_id))) == 1
            items = db.scalars(
                select(BatchItem)
                .where(BatchItem.batch_id == accepted.batch_id)
                .order_by(BatchItem.id)
            ).all()
            assert [item.id for item in items] == [
                slot.batch_item_id for slot in accepted.slots
            ]
            assert [item.status for item in items] == ["reserved", "reserved"]
            attempts = db.scalars(
                select(BatchSlotAttempt).order_by(BatchSlotAttempt.id)
            ).all()
            assert [attempt.id for attempt in attempts] == [
                slot.current_attempt_id for slot in accepted.slots
            ]
            assert [attempt.request_key for attempt in attempts] == [None, None]


def test_fingerprint_uses_the_exact_stored_float_and_normalizes_signed_zero(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-float-fingerprint")
        zero_slot = [_slots()[0]]
        zero_slot[0]["concentration"] = "-0"
        zero = accept_batch_manifest(
            company_id,
            "signed-zero",
            analyte="IL-6",
            memo="",
            slots=zero_slot,
        )
        zero_slot[0]["concentration"] = 0.0
        assert (
            accept_batch_manifest(
                company_id,
                "signed-zero",
                analyte="IL-6",
                memo="",
                slots=zero_slot,
            ).fingerprint
            == zero.fingerprint
        )
        zero_slot[0]["concentration"] = "1e-400"
        for request_key in ("signed-zero", "underflow"):
            with pytest.raises(ValueError, match="below the supported range"):
                accept_batch_manifest(
                    company_id, request_key, analyte="IL-6", memo="", slots=zero_slot
                )

        precise_slot = [_slots()[0]]
        precise_slot[0]["concentration"] = "0.10000000000000001"
        precise = accept_batch_manifest(
            company_id,
            "stored-float",
            analyte="IL-6",
            memo="",
            slots=precise_slot,
        )
        precise_slot[0]["concentration"] = 0.1
        assert (
            accept_batch_manifest(
                company_id,
                "stored-float",
                analyte="IL-6",
                memo="",
                slots=precise_slot,
            ).fingerprint
            == precise.fingerprint
        )
        precise_slot[0]["concentration"] = "0.10000000000000002"
        with pytest.raises(ManifestConflict):
            accept_batch_manifest(
                company_id,
                "stored-float",
                analyte="IL-6",
                memo="",
                slots=precise_slot,
            )


def test_manifest_normalizes_slot_keys_and_filenames_at_every_boundary(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-identities")
        slots = [_slots()[0]]
        basename = slots[0]["filename"]
        slots[0]["slot_key"] = " cafe\u0301 "
        slots[0]["filename"] = f"C:\\instrument\\{basename}"
        accepted = accept_batch_manifest(
            company_id,
            "normalized-identities",
            analyte="IL-6",
            memo="",
            slots=slots,
            )
        assert accepted.slots[0].slot_key == "café"
        assert accepted.slots[0].filename == basename

        equivalent = [_slots()[0]]
        equivalent[0]["slot_key"] = "café"
        equivalent[0]["filename"] = f"/upload/{basename}"
        repeated = accept_batch_manifest(
            company_id,
            "normalized-identities",
            analyte="IL-6",
            memo="",
            slots=equivalent,
            )
        assert repeated.created is False
        assert repeated.fingerprint == accepted.fingerprint

        invalid = [_slots()[0]]
        invalid[0]["filename"] = "sample-a.csv"
        with pytest.raises(ValueError, match="invalid filename"):
            accept_batch_manifest(
                company_id,
                "invalid-filename",
                analyte="IL-6",
                memo="",
                slots=invalid,
            )


def test_current_limits_apply_only_to_new_reservations_and_each_declared_file(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-limits")
        accepted = _accept(company_id)
        app.config["MAX_BATCH_ITEMS"] = 1
        repeated = _accept(company_id)
        assert repeated.created is False
        assert repeated.batch_id == accepted.batch_id
        with pytest.raises(ValueError, match="at most 1"):
            _accept(company_id, "too-many-new-slots")

        app.config["MAX_BATCH_ITEMS"] = 2
        app.config["MAX_FILE_BYTES"] = 100
        app.config["MAX_BATCH_BYTES"] = 50
        oversized = [_slots()[0]]
        oversized[0]["size"] = 51
        with pytest.raises(ValueError, match="50 bytes"):
            accept_batch_manifest(
                company_id,
                "oversized-declaration",
                analyte="IL-6",
                memo="",
                slots=oversized,
            )

        independently_chunkable = _slots()
        independently_chunkable[0]["size"] = 50
        independently_chunkable[1]["size"] = 50
        chunked = accept_batch_manifest(
            company_id,
            "independently-chunkable",
            analyte="IL-6",
            memo="",
            slots=independently_chunkable,
        )
        assert len(chunked.slots) == 2


def test_manifest_rejects_missing_concentration_and_mixed_units_but_accepts_zero(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-validation")
        invalid = _slots()
        invalid[0]["concentration"] = ""
        with pytest.raises(ValueError, match="finite non-negative"):
            accept_batch_manifest(
                company_id,
                "missing-concentration",
                analyte="IL-6",
                memo="",
                slots=invalid,
            )

        mixed_units = _slots()
        mixed_units[1]["unit"] = "ng/mL"
        with pytest.raises(ValueError, match="same concentration unit"):
            accept_batch_manifest(
                company_id,
                "mixed-units",
                analyte="IL-6",
                memo="",
                slots=mixed_units,
            )

        receipt = accept_batch_manifest(
            company_id,
            "zero-concentration",
            analyte="IL-6",
            memo="",
            slots=[_slots()[0]],
        )
        assert receipt.slots[0].concentration == 0.0
        with db_session() as db:
            assert db.scalar(select(func.count(BatchManifest.batch_id))) == 1


def test_lookup_is_authorized_and_scoped_to_the_requested_company(app):
    with app.test_request_context("/"):
        owner_id, owner_password = _company("manifest-owner")
        accepted = _accept(owner_id)
        other_id, _other_password = _company("manifest-other")

        with pytest.raises(Forbidden):
            _accept(owner_id, "unauthorized-request")
        with pytest.raises(ValueError, match="not found"):
            get_batch_manifest(other_id, batch_id=accepted.batch_id)
        with pytest.raises(ValueError, match="not found"):
            retry_batch_slot(
                other_id,
                accepted.batch_id,
                accepted.slots[0].slot_key,
                request_key="foreign-retry",
                expected_attempt_id=accepted.slots[0].current_attempt_id,
            )
        with pytest.raises(Forbidden):
            get_batch_manifest(owner_id, batch_id=accepted.batch_id)

        assert unlock(owner_id, owner_password)
        recovered = get_batch_manifest(
            owner_id, request_key="manifest-request-1"
        )
        assert recovered.created is False
        assert recovered.batch_id == accepted.batch_id
        assert recovered.slots == accepted.slots


def test_deleted_manifest_key_cannot_be_replayed_looked_up_retried_or_reused(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-deleted")
        accepted = _accept(company_id)
        first_slot = accepted.slots[0]
        with write_session() as db:
            db.get(Batch, accepted.batch_id).visibility = "deleted"
            attempt = db.get(BatchSlotAttempt, first_slot.current_attempt_id)
            attempt.status = "failed"
            db.get(BatchItem, first_slot.batch_item_id).status = "failed"

        with pytest.raises(ValueError, match="not found"):
            _accept(company_id)
        changed = _slots()
        changed[0]["filename"] = "LOG_23003560002_CH1_20261208_172503.csv"
        with pytest.raises(ValueError, match="not found"):
            accept_batch_manifest(
                company_id,
                "manifest-request-1",
                analyte="IL-6",
                memo="initial batch memo",
                slots=changed,
            )
        with pytest.raises(ValueError, match="not found"):
            get_batch_manifest(company_id, batch_id=accepted.batch_id)
        with pytest.raises(ValueError, match="not found"):
            retry_batch_slot(
                company_id,
                accepted.batch_id,
                first_slot.slot_key,
                request_key="deleted-retry",
                expected_attempt_id=first_slot.current_attempt_id,
            )
        with db_session() as db:
            assert db.scalar(select(func.count(BatchManifest.batch_id))) == 1
            assert db.scalar(select(func.count(Batch.id))) == 1


def test_acceptance_pins_basis_in_its_write_transaction(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-basis")
        first = _accept(company_id)
        with write_session() as db:
            state = db.get(CompanyBasisState, company_id)
            original = db.get(BasisRevision, state.confirmed_basis_id)
            replacement = BasisRevision(
                company_id=company_id,
                revision=original.revision + 1,
                calibrations=original.calibrations,
                gamma=original.gamma,
                soft_lambda=original.soft_lambda,
                method_version=original.method_version,
            )
            db.add(replacement)
            db.flush()
            state.confirmed_basis_id = replacement.id
            replacement_id = replacement.id

        repeated = _accept(company_id)
        assert repeated.created is False
        assert repeated.basis_id == first.basis_id
        second = _accept(company_id, "manifest-request-2")
        assert second.created is True
        assert second.basis_id == replacement_id
        assert second.basis_id != first.basis_id


def test_slot_retry_uses_request_idempotency_and_current_attempt_cas(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-retry")
        accepted = _accept(company_id)
        first_slot = accepted.slots[0]
        with write_session() as db:
            attempt = db.get(BatchSlotAttempt, first_slot.current_attempt_id)
            attempt.status = "failed"
            attempt.error = "invalid-file"
            item = db.get(BatchItem, first_slot.batch_item_id)
            item.status = "failed"
            item.error = "invalid-file"

        retried = retry_batch_slot(
            company_id,
            accepted.batch_id,
            first_slot.slot_key,
            request_key="slot-retry-1",
            expected_attempt_id=first_slot.current_attempt_id,
        )
        assert retried.created is True
        assert retried.previous_attempt_id == first_slot.current_attempt_id
        assert retried.generation == 2
        assert retried.status == "reserved"

        repeated = retry_batch_slot(
            company_id,
            accepted.batch_id,
            first_slot.slot_key,
            request_key="slot-retry-1",
            expected_attempt_id=first_slot.current_attempt_id,
        )
        assert repeated.created is False
        assert repeated.attempt_id == retried.attempt_id

        with write_session() as db:
            db.get(BatchSlotAttempt, retried.attempt_id).status = "failed"
            db.get(BatchItem, first_slot.batch_item_id).status = "failed"
        third = retry_batch_slot(
            company_id,
            accepted.batch_id,
            first_slot.slot_key,
            request_key="slot-retry-2",
            expected_attempt_id=retried.attempt_id,
        )
        assert third.created is True
        assert third.generation == 3
        assert third.previous_attempt_id == retried.attempt_id

        delayed_replay = retry_batch_slot(
            company_id,
            accepted.batch_id,
            first_slot.slot_key,
            request_key="slot-retry-1",
            expected_attempt_id=first_slot.current_attempt_id,
        )
        assert delayed_replay.created is False
        assert delayed_replay.attempt_id == retried.attempt_id

        with pytest.raises(SlotAttemptConflict, match="current attempt changed"):
            retry_batch_slot(
                company_id,
                accepted.batch_id,
                first_slot.slot_key,
                request_key="slot-retry-3",
                expected_attempt_id=first_slot.current_attempt_id,
            )

        with db_session() as db:
            slot = db.get(BatchManifestSlot, first_slot.slot_id)
            previous = db.get(BatchSlotAttempt, first_slot.current_attempt_id)
            item = db.get(BatchItem, first_slot.batch_item_id)
            assert slot.current_attempt_id == third.attempt_id
            assert previous.status == "failed"
            assert previous.error == "invalid-file"
            assert item.status == "reserved"
            assert item.source_id is None and item.run_id is None


def test_sqlite_rejects_cross_company_batch_item_and_current_attempt_links(app):
    with app.test_request_context("/"):
        owner_id, _owner_password = _company("manifest-fk-owner")
        owner = _accept(owner_id, "owner-manifest")
        other_id, _other_password = _company("manifest-fk-other")
        other = _accept(other_id, "other-manifest")
        with write_session() as db:
            legacy_batch = Batch(company_id=owner_id, memo="")
            db.add(legacy_batch)
            db.flush()
            foreign_item = BatchItem(
                batch_id=other.batch_id,
                filename="unbound-other.csv",
                source_id=None,
                run_id=None,
                status="failed",
                error=None,
            )
            db.add(foreign_item)
            db.flush()
            legacy_batch_id = legacy_batch.id
            foreign_item_id = foreign_item.id
        with db_session() as db:
            other_basis_id = db.get(
                BatchManifest, other.batch_id
            ).basis_id

    path = app.config["DATA_DIR"] / "indexcal.sqlite3"
    app.extensions["indexcal_engine"].dispose()
    with sqlite3.connect(path) as raw_db:
        raw_db.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            raw_db.execute(
                """
                INSERT INTO batch_manifests (
                    batch_id, company_id, request_key, fingerprint, basis_id,
                    analyte, initial_memo, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    legacy_batch_id,
                    other_id,
                    "cross-company",
                    "c" * 64,
                    other_basis_id,
                    "IL-6",
                    "",
                    "2026-12-17T00:00:00+00:00",
                ),
            )
        raw_db.rollback()

        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            raw_db.execute(
                """
                INSERT INTO batch_manifest_slots (
                    batch_id, batch_item_id, ordinal, slot_key, filename,
                    expected_size, expected_sha256, concentration,
                    concentration_unit, current_attempt_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    owner.batch_id,
                    foreign_item_id,
                    99,
                    "cross-batch-item",
                    "cross.csv",
                    1,
                    "d" * 64,
                    0,
                    "pg/mL",
                ),
            )
        raw_db.rollback()

        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            raw_db.execute(
                """
                UPDATE batch_manifest_slots
                SET current_attempt_id = ?
                WHERE id = ?
                """,
                (
                    other.slots[0].current_attempt_id,
                    owner.slots[0].slot_id,
                ),
            )
        raw_db.rollback()


def test_v9_upgrade_adds_manifest_tables_without_mutating_legacy_batch_items(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-migration")
        with write_session() as db:
            batch = Batch(company_id=company_id, memo="legacy")
            db.add(batch)
            db.flush()
            item = BatchItem(
                batch_id=batch.id,
                filename="legacy.csv",
                source_id=None,
                run_id=None,
                status="failed",
                error="legacy-error",
            )
            db.add(item)
            db.flush()
            legacy_item_id = item.id

    path = app.config["DATA_DIR"] / "indexcal.sqlite3"
    app.extensions["indexcal_engine"].dispose()
    with sqlite3.connect(path) as raw_db:
        raw_db.execute("PRAGMA foreign_keys = OFF")
        for table in ("batch_reflections", "basis_work_results", "basis_work_items", "basis_rollouts"):
            raw_db.execute(f"DROP TABLE {table}")
        raw_db.execute("DROP TABLE batch_slot_attempts")
        raw_db.execute("DROP TABLE batch_manifest_slots")
        raw_db.execute("DROP TABLE batch_manifests")
        raw_db.execute("DROP INDEX ux_batch_items_batch_id_id")
        raw_db.execute("DROP INDEX ux_batches_company_id_id")
        raw_db.execute("UPDATE indexcal_schema_version SET version = 9")

    restarted = create_app(app.config)
    with restarted.app_context(), db_session() as db:
        item = db.get(BatchItem, legacy_item_id)
        assert item.filename == "legacy.csv"
        assert item.status == "failed"
        assert item.error == "legacy-error"
        assert db.scalar(
            select(BatchManifestSlot.id).where(
                BatchManifestSlot.batch_item_id == legacy_item_id
            )
        ) is None
    with sqlite3.connect(path) as raw_db:
        assert raw_db.execute(
            "SELECT version FROM indexcal_schema_version"
        ).fetchone() == (12,)
        tables = {
            row[0]
            for row in raw_db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {
            "batch_manifests",
            "batch_manifest_slots",
            "batch_slot_attempts",
        } <= tables
        attempt_columns = {
            row[1]: row
            for row in raw_db.execute(
                "PRAGMA table_info(batch_slot_attempts)"
            )
        }
        assert attempt_columns["receive_expires_at"][3] == 1
        indexes = {
            row[0]
            for row in raw_db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert {
            "ux_batches_company_id_id",
            "ux_batch_items_batch_id_id",
        } <= indexes

        def composite_fk(table, parent, columns):
            groups = {}
            for row in raw_db.execute(f"PRAGMA foreign_key_list({table})"):
                if row[2] == parent:
                    groups.setdefault(row[0], set()).add((row[3], row[4]))
            return columns in groups.values()

        assert composite_fk(
            "batch_manifests",
            "batches",
            {("company_id", "company_id"), ("batch_id", "id")},
        )
        assert composite_fk(
            "batch_manifest_slots",
            "batch_items",
            {("batch_id", "batch_id"), ("batch_item_id", "id")},
        )
        assert composite_fk(
            "batch_manifest_slots",
            "batch_slot_attempts",
            {("id", "slot_id"), ("current_attempt_id", "id")},
        )
    restarted.extensions["indexcal_engine"].dispose()


def test_slot_fill_rejects_first_fingerprint_then_accepts_retry_bytes_once(
    app, monkeypatch
):
    monkeypatch.setattr(services, "analyze", _fake_result)
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-fill")
        expected = _analysis_raw()
        accepted = _analysis_manifest(
            company_id,
            request_key="manifest-fill",
            raw=expected,
        )
        first = accepted.slots[0]
        replacement = _analysis_raw(test=1.25)

        with pytest.raises(ValueError, match="manifest fingerprint"):
            services.fill_batch_slot(
                company_id,
                accepted.batch_id,
                first.slot_key,
                first.current_attempt_id,
                filename=first.filename,
                sha256=hashlib.sha256(replacement).hexdigest(),
                raw=replacement,
            )
        with db_session() as db:
            assert db.get(
                BatchSlotAttempt, first.current_attempt_id
            ).status == "failed"
            assert db.get(BatchItem, first.batch_item_id).status == "failed"
            assert db.scalar(select(func.count(SourceLog.id))) == 0
            assert db.scalar(select(func.count(AnalysisRun.id))) == 0

        retry = retry_batch_slot(
            company_id,
            accepted.batch_id,
            first.slot_key,
            request_key="replacement-bytes",
            expected_attempt_id=first.current_attempt_id,
        )
        completed = services.fill_batch_slot(
            company_id,
            accepted.batch_id,
            first.slot_key,
            retry.attempt_id,
            filename=f"C:\\instrument\\{first.filename}",
            sha256=hashlib.sha256(replacement).hexdigest(),
            raw=replacement,
        )
        assert completed.status == "succeeded"
        assert completed.created is True

        repeated = services.fill_batch_slot(
            company_id,
            accepted.batch_id,
            f" {first.slot_key} ",
            retry.attempt_id,
            filename=f"/replay/{first.filename}",
            sha256=hashlib.sha256(replacement).hexdigest(),
            raw=replacement,
        )
        assert repeated.batch_id == completed.batch_id
        assert repeated.slot_id == completed.slot_id
        assert repeated.attempt_id == completed.attempt_id
        assert repeated.source_id == completed.source_id
        assert repeated.run_id == completed.run_id
        assert repeated.status == "succeeded"
        assert repeated.created is False
        with pytest.raises(SlotAttemptConflict, match="current attempt changed"):
            services.fill_batch_slot(
                company_id,
                accepted.batch_id,
                first.slot_key,
                first.current_attempt_id,
                filename=first.filename,
                sha256=hashlib.sha256(expected).hexdigest(),
                raw=expected,
            )

        with db_session() as db:
            assert db.scalar(select(func.count(SourceLog.id))) == 1
            assert db.scalar(select(func.count(AnalysisRun.id))) == 1
            source = db.get(SourceLog, completed.source_id)
            run = db.get(AnalysisRun, completed.run_id)
            assert source.raw_bytes == replacement
            assert source.sha256 == hashlib.sha256(replacement).hexdigest()
            assert source.concentration == 1.5
            assert run.concentration == 1.5
            assert run.alpha == 1.0
            assert run.alpha_mode == "off"

        with pytest.raises(ValueError, match="reserved slots"):
            services.upload_analysis(
                company_id,
                None,
                [{"filename": first.filename, "raw": expected}],
                batch_id=accepted.batch_id,
            )
        with pytest.raises(ValueError, match="cannot be reanalyzed"):
            services.reanalyze(completed.run_id, None)
        with pytest.raises(ValueError, match="immutable"):
            services.set_concentration(completed.source_id, 9)


def test_slot_fill_uses_the_manifest_basis_alpha_gamma_and_lambda(
    app, monkeypatch
):
    observed: list[tuple[float, bool]] = []

    def observe_basis(log, alpha, calibrated):
        observed.append((alpha, calibrated))
        return _fake_result(log, alpha, calibrated)

    monkeypatch.setattr(services, "analyze", observe_basis)
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-basis-analysis")
        with write_session() as db:
            calibration = CalibrationRevision(
                company_id=company_id,
                serial="23003560002",
                channel="CH1",
                revision=1,
                alpha=1.25,
                mode="manual",
                n=0,
                sd=None,
                reason="pinned",
                producer_version=services.PRODUCER_VERSION,
                profile_id=None,
            )
            db.add(calibration)
            db.flush()
            state = db.get(CompanyBasisState, company_id)
            pinned = db.get(BasisRevision, state.confirmed_basis_id)
            pinned.calibrations = [
                {
                    "serial": calibration.serial,
                    "channel": calibration.channel,
                    "revision_id": calibration.id,
                    "revision": calibration.revision,
                    "alpha": calibration.alpha,
                    "mode": calibration.mode,
                    "producer_version": calibration.producer_version,
                    "created_at": calibration.created_at,
                }
            ]
            pinned.gamma = 0.2
            pinned.soft_lambda = 3.0

        raw = _analysis_raw()
        accepted = _analysis_manifest(
            company_id,
            request_key="pinned-basis",
            raw=raw,
        )
        with write_session() as db:
            replacement = BasisRevision(
                company_id=company_id,
                revision=2,
                calibrations=[],
                gamma=0.9,
                soft_lambda=9.0,
                method_version=services.METHOD_VERSION,
            )
            db.add(replacement)
            db.flush()
            db.get(
                CompanyBasisState, company_id
            ).confirmed_basis_id = replacement.id

        slot = accepted.slots[0]
        receipt = services.fill_batch_slot(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            slot.current_attempt_id,
            filename=slot.filename,
            sha256=slot.expected_sha256,
            raw=raw,
        )
        assert observed == [(1.25, True)]
        with db_session() as db:
            run = db.get(AnalysisRun, receipt.run_id)
            candidate = db.get(
                ExperimentalIndex,
                (receipt.run_id, services.METHOD_VERSION),
            )
            assert run.alpha == 1.25
            assert run.alpha_mode == "history"
            assert run.revision_id == calibration.id
            assert candidate.gamma == 0.2
            assert candidate.soft_lambda == 3.0


def test_recovery_interrupts_only_expired_manifest_leases(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-lease-recovery")
        raw = _analysis_raw()
        expired_manifest = _analysis_manifest(
            company_id,
            request_key="expired-work",
            raw=raw,
        )
        live_manifest = _analysis_manifest(
            company_id,
            request_key="live-work",
            raw=raw,
            filename=_analysis_filename(second=1),
        )
        expired_slot = expired_manifest.slots[0]
        live_slot = live_manifest.slots[0]
        expired = services._admit_manifest_slot(
            company_id,
            expired_manifest.batch_id,
            expired_slot.slot_key,
            expired_slot.current_attempt_id,
            filename=expired_slot.filename,
            supplied_sha256=expired_slot.expected_sha256,
            raw=raw,
            worker_id="expired-worker",
        )
        live = services._admit_manifest_slot(
            company_id,
            live_manifest.batch_id,
            live_slot.slot_key,
            live_slot.current_attempt_id,
            filename=live_slot.filename,
            supplied_sha256=live_slot.expected_sha256,
            raw=raw,
            worker_id="live-worker",
        )
        assert isinstance(expired, services._ManifestAnalysisWork)
        assert isinstance(live, services._ManifestAnalysisWork)
        with write_session() as db:
            db.get(
                BatchSlotAttempt, expired.attempt_id
            ).lease_expires_at = services.time() - 1
            db.get(
                BatchSlotAttempt, live.attempt_id
            ).lease_expires_at = services.time() + 60

        assert services.recover_expired_manifest_attempts() == 1
        with db_session() as db:
            expired_attempt = db.get(BatchSlotAttempt, expired.attempt_id)
            live_attempt = db.get(BatchSlotAttempt, live.attempt_id)
            assert expired_attempt.status == "interrupted"
            assert expired_attempt.lease_token is None
            assert db.get(AnalysisRun, expired.run_id).status == "interrupted"
            assert live_attempt.status == "running"
            assert live_attempt.lease_token == live.lease_token
            assert db.get(AnalysisRun, live.run_id).status == "running"


def test_expired_unreceived_reservation_is_recovered_by_targeted_retry(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-receive-deadline")
        accepted = _analysis_manifest(
            company_id,
            request_key="unreceived",
            raw=_analysis_raw(),
        )
        slot = accepted.slots[0]
        with write_session() as db:
            attempt = db.get(BatchSlotAttempt, slot.current_attempt_id)
            attempt.receive_expires_at = services.time() - 1

        retried = retry_batch_slot(
            company_id,
            accepted.batch_id,
            f" {slot.slot_key} ",
            request_key="after-unreceived-expiry",
            expected_attempt_id=slot.current_attempt_id,
        )
        assert retried.created is True
        assert retried.status == "reserved"
        assert retried.receive_expires_at > services.time()
        with db_session() as db:
            expired = db.get(BatchSlotAttempt, slot.current_attempt_id)
            replacement = db.get(BatchSlotAttempt, retried.attempt_id)
            item = db.get(BatchItem, slot.batch_item_id)
            assert expired.status == "interrupted"
            assert expired.error == "upload was not received before its deadline"
            assert expired.source_id is None and expired.run_id is None
            assert replacement.receive_expires_at == retried.receive_expires_at
            assert item.status == "reserved"
            assert item.source_id is None and item.run_id is None


def test_only_the_live_current_token_renews_lease_without_extending_grant(app):
    with app.test_request_context("/"):
        company_id, password = _company("manifest-lease-renewal")
        raw = _analysis_raw()
        accepted = _analysis_manifest(
            company_id,
            request_key="renewal",
            raw=raw,
        )
        slot = accepted.slots[0]
        work = services._admit_manifest_slot(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            slot.current_attempt_id,
            filename=slot.filename,
            supplied_sha256=slot.expected_sha256,
            raw=raw,
            worker_id="renewing-worker",
        )
        assert isinstance(work, services._ManifestAnalysisWork)
        with write_session() as db:
            attempt = db.get(BatchSlotAttempt, work.attempt_id)
            original_grant_expiry = attempt.grant_expires_at
            original_receive_expiry = attempt.receive_expires_at
            attempt.lease_expires_at = services.time() + 1

        renewed = services.renew_batch_slot_lease(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            work.attempt_id,
            worker_id=work.lease_owner,
            lease_token=work.lease_token,
        )
        assert renewed.status == "running"
        assert renewed.lease_expires_at > services.time() + 1
        assert renewed.lease_expires_at <= original_grant_expiry
        with db_session() as db:
            attempt = db.get(BatchSlotAttempt, work.attempt_id)
            assert attempt.grant_expires_at == original_grant_expiry
            assert attempt.receive_expires_at == original_receive_expiry

        with pytest.raises(SlotAttemptConflict, match="lease changed"):
            services.renew_batch_slot_lease(
                company_id,
                accepted.batch_id,
                slot.slot_key,
                work.attempt_id,
                worker_id=work.lease_owner,
                lease_token="old-or-forged-token",
            )
        rotate_password(company_id, password, "renewal-password")
        revoked = services.renew_batch_slot_lease(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            work.attempt_id,
            worker_id=work.lease_owner,
            lease_token=work.lease_token,
        )
        assert revoked.status == "interrupted"
        assert revoked.lease_expires_at is None


@pytest.mark.parametrize("first_heartbeat_busy", [False, True])
def test_single_long_analysis_heartbeats_while_a_second_app_runs_recovery(
    app, monkeypatch, first_heartbeat_busy
):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-long-analysis")
        raw = _analysis_raw()
        accepted = _analysis_manifest(
            company_id,
            request_key="long-analysis",
            raw=raw,
        )
        slot = accepted.slots[0]
        app.config["MANIFEST_SLOT_LEASE_SECONDS"] = 1
        second = create_app(
            {
                "DATA_DIR": app.config["DATA_DIR"],
                "SECRET_KEY": "second-app-secret",
                "TESTING": True,
                "SESSION_COOKIE_SECURE": False,
                "MANIFEST_SLOT_LEASE_SECONDS": 1,
            }
        )

        analysis_started = Event()
        recovery_finished = Event()
        recovery_delay = Event()
        recovery_counts: list[int] = []
        recovery_errors: list[BaseException] = []
        renewal_threads: list[int] = []
        busy_raised = False
        main_thread = get_ident()
        real_renew = services.renew_batch_slot_lease

        def observed_renewal(*args, **kwargs):
            nonlocal busy_raised
            thread_id = get_ident()
            renewal_threads.append(thread_id)
            if first_heartbeat_busy and thread_id != main_thread and not busy_raised:
                busy_raised = True
                error = sqlite3.OperationalError("database is locked")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise OperationalError("BEGIN IMMEDIATE", {}, error)
            return real_renew(*args, **kwargs)

        def recover_from_second_app():
            try:
                if not analysis_started.wait(5):
                    raise AssertionError("analysis did not start")
                recovery_delay.wait(1.25)
                with second.app_context():
                    recovery_counts.append(
                        services.recover_expired_manifest_attempts()
                    )
            except BaseException as exc:
                recovery_errors.append(exc)
            finally:
                recovery_finished.set()

        recovery_thread = Thread(
            target=recover_from_second_app,
            name="second-app-slot-recovery",
        )
        recovery_thread.start()

        def long_analysis(log, alpha, calibrated):
            analysis_started.set()
            if not recovery_finished.wait(5):
                raise AssertionError("second app recovery did not finish")
            if recovery_errors:
                raise recovery_errors[0]
            return _fake_result(log, alpha, calibrated)

        monkeypatch.setattr(
            services, "renew_batch_slot_lease", observed_renewal
        )
        monkeypatch.setattr(services, "analyze", long_analysis)
        completed = services.fill_batch_slot(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            slot.current_attempt_id,
            filename=slot.filename,
            sha256=slot.expected_sha256,
            raw=raw,
            worker_id="long-analysis-worker",
        )
        recovery_thread.join()
        assert not recovery_thread.is_alive()
        assert recovery_errors == []
        assert recovery_counts == [0]
        assert completed.status == "succeeded"
        assert busy_raised is first_heartbeat_busy
        assert any(thread_id != main_thread for thread_id in renewal_threads)
        with db_session() as db:
            attempt = db.get(BatchSlotAttempt, completed.attempt_id)
            run = db.get(AnalysisRun, completed.run_id)
            assert attempt.status == "succeeded"
            assert attempt.lease_token is None
            assert run.status == "succeeded"
            assert db.get(
                ExperimentalIndex,
                (completed.run_id, services.METHOD_VERSION),
            ) is not None
        second.extensions["indexcal_engine"].dispose()


def test_publish_and_recovery_read_deadlines_after_acquiring_writer_lock(
    app, monkeypatch
):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-lock-time")
        raw = _analysis_raw()
        accepted = _analysis_manifest(
            company_id,
            request_key="lock-time",
            raw=raw,
        )
        slot = accepted.slots[0]
        work = services._admit_manifest_slot(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            slot.current_attempt_id,
            filename=slot.filename,
            supplied_sha256=slot.expected_sha256,
            raw=raw,
            worker_id="lock-waiter",
        )
        assert isinstance(work, services._ManifestAnalysisWork)
        with db_session() as db:
            lease_expiry = db.get(
                BatchSlotAttempt, work.attempt_id
            ).lease_expires_at
        grant_manifest = _analysis_manifest(
            company_id,
            request_key="grant-lock-time",
            raw=raw,
            filename=_analysis_filename(second=2),
        )
        grant_slot = grant_manifest.slots[0]
        grant_work = services._admit_manifest_slot(
            company_id,
            grant_manifest.batch_id,
            grant_slot.slot_key,
            grant_slot.current_attempt_id,
            filename=grant_slot.filename,
            supplied_sha256=grant_slot.expected_sha256,
            raw=raw,
            worker_id="grant-lock-waiter",
        )
        assert isinstance(grant_work, services._ManifestAnalysisWork)
        second = _analysis_manifest(
            company_id,
            request_key="recovery-lock-time",
            raw=raw,
            filename=_analysis_filename(second=1),
        )
        second_slot = second.slots[0]
        with write_session() as db:
            attempt = db.get(BatchSlotAttempt, grant_work.attempt_id)
            attempt.grant_expires_at = lease_expiry
            attempt.lease_expires_at = lease_expiry + 60
            db.get(
                BatchSlotAttempt, second_slot.current_attempt_id
            ).receive_expires_at = lease_expiry

        real_write_session = services.write_session
        writer_acquired = False

        @contextmanager
        def tracked_write_session():
            nonlocal writer_acquired
            with real_write_session() as db:
                writer_acquired = True
                try:
                    yield db
                finally:
                    writer_acquired = False

        def time_after_lock():
            assert writer_acquired
            return lease_expiry + 1

        monkeypatch.setattr(services, "write_session", tracked_write_session)
        monkeypatch.setattr(services, "time", time_after_lock)
        interrupted = services._publish_manifest_analysis(
            work,
            parsed=None,
            result=None,
            error=None,
            experimental=None,
            derived=(),
        )
        assert interrupted.status == "interrupted"

        grant_interrupted = services._publish_manifest_analysis(
            grant_work,
            parsed=None,
            result=None,
            error=None,
            experimental=None,
            derived=(),
        )
        assert grant_interrupted.status == "interrupted"

        assert services.recover_expired_manifest_attempts() == 1


def test_credential_rotation_during_a_live_lease_interrupts_and_allows_retry(
    app, monkeypatch
):
    with app.test_request_context("/"):
        company_id, password = _company("manifest-live-authorization")
        raw = _analysis_raw()
        accepted = _analysis_manifest(
            company_id,
            request_key="authorization-change",
            raw=raw,
        )
        slot = accepted.slots[0]

        def rotate_during_analysis(log, alpha, calibrated):
            rotate_password(company_id, password, "replacement-password")
            return _fake_result(log, alpha, calibrated)

        monkeypatch.setattr(services, "analyze", rotate_during_analysis)
        interrupted = services.fill_batch_slot(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            slot.current_attempt_id,
            filename=slot.filename,
            sha256=slot.expected_sha256,
            raw=raw,
        )
        assert interrupted.status == "interrupted"
        with db_session() as db:
            assert db.get(
                AnalysisRun, interrupted.run_id
            ).status == "interrupted"
            assert db.get(
                ExperimentalIndex,
                (interrupted.run_id, services.METHOD_VERSION),
            ) is None

        assert unlock(company_id, "replacement-password")
        retry = retry_batch_slot(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            request_key="after-authorization-change",
            expected_attempt_id=slot.current_attempt_id,
        )
        monkeypatch.setattr(services, "analyze", _fake_result)
        completed = services.fill_batch_slot(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            retry.attempt_id,
            filename=slot.filename,
            sha256=slot.expected_sha256,
            raw=raw,
        )
        assert completed.status == "succeeded"


def test_old_manifest_lease_token_cannot_publish_after_slot_retry(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-stale-token")
        raw = _analysis_raw()
        accepted = _analysis_manifest(
            company_id,
            request_key="stale-token",
            raw=raw,
        )
        slot = accepted.slots[0]
        old_work = services._admit_manifest_slot(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            slot.current_attempt_id,
            filename=slot.filename,
            supplied_sha256=slot.expected_sha256,
            raw=raw,
            worker_id="old-worker",
        )
        assert isinstance(old_work, services._ManifestAnalysisWork)
        with write_session() as db:
            db.get(
                BatchSlotAttempt, old_work.attempt_id
            ).lease_expires_at = services.time() - 1
        assert services.recover_expired_manifest_attempts() == 1
        retry = retry_batch_slot(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            request_key="after-expired-token",
            expected_attempt_id=old_work.attempt_id,
        )

        with pytest.raises(SlotAttemptConflict, match="current attempt changed"):
            services._publish_manifest_analysis(
                old_work,
                parsed=None,
                result=None,
                error="late completion",
                experimental=None,
                derived=(),
            )
        with db_session() as db:
            assert db.get(
                BatchSlotAttempt, retry.attempt_id
            ).status == "reserved"
            assert db.scalar(select(func.count(SourceLog.id))) == 1
            assert db.scalar(select(func.count(ExperimentalIndex.run_id))) == 0


def test_expired_write_grant_interrupts_publish_and_leaves_slot_retriable(app):
    with app.test_request_context("/"):
        company_id, _password = _company("manifest-expired-grant")
        raw = _analysis_raw()
        accepted = _analysis_manifest(
            company_id,
            request_key="expired-grant",
            raw=raw,
        )
        slot = accepted.slots[0]
        work = services._admit_manifest_slot(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            slot.current_attempt_id,
            filename=slot.filename,
            supplied_sha256=slot.expected_sha256,
            raw=raw,
            worker_id="grant-worker",
        )
        assert isinstance(work, services._ManifestAnalysisWork)
        with write_session() as db:
            attempt = db.get(BatchSlotAttempt, work.attempt_id)
            attempt.grant_expires_at = services.time() - 1
            attempt.lease_expires_at = services.time() + 60

        interrupted = services._publish_manifest_analysis(
            work,
            parsed=None,
            result=None,
            error=None,
            experimental=None,
            derived=(),
        )
        assert interrupted.status == "interrupted"
        retry = retry_batch_slot(
            company_id,
            accepted.batch_id,
            slot.slot_key,
            request_key="after-expired-grant",
            expected_attempt_id=work.attempt_id,
        )
        assert retry.status == "reserved"
