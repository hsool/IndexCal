import hashlib
import io
import math
import re
import sqlite3

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from indexcal import create_app
from indexcal.db import db_session, write_session
from indexcal.models import (
    BatchItem,
    BatchManifest,
    BatchManifestSlot,
    BatchSlotAttempt,
)


FILENAME = "LOG_23003560002_CH1_20261208_172500.csv"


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


def csrf(client):
    response = client.get("/")
    return re.search(
        rb'name="csrf_token" value="([^"]+)"', response.data
    ).group(1).decode()


def post_form(client, path, data=None):
    return client.post(
        path,
        data={"csrf_token": csrf(client), **(data or {})},
    )


def post_json(client, path, payload):
    return client.post(
        path,
        json=payload,
        headers={"X-CSRFToken": csrf(client)},
    )


def create_company(client, name):
    response = post_form(
        client,
        "/companies",
        {"name": name, "password": f"password-{name}"},
    )
    assert response.status_code == 302
    return int(response.location.split("/")[2])


def analysis_log():
    rows = ["DATE,TIME,SEQ_NUM,TEST,RET"]
    for second in range(405):
        value = 2000 + 48000 / (1 + math.exp(-0.03 * (second - 180)))
        minute, clock_second = divmod(second, 60)
        rows.append(
            f"2026-12-08,17:{minute:02d}:{clock_second:02d},1,{value:.8f},{value:.8f}"
        )
    return ("\n".join(rows) + "\n").encode()


def notebook(sample="selected initial note"):
    return {
        "analyte": "IL-6",
        "profile_id": None,
        "record": {
            "sample": "",
            "sample_type": sample,
            "sample_id": "sample-001",
            "sample_lot": "lot-a",
            "detector": "",
            "detector_concentration": None,
            "detector_unit": "µg/mL",
            "notes": "",
            "program": "",
            "wells": [],
            "steps": [],
        },
    }


def slot(slot_key, filename, raw, concentration):
    return {
        "slot_key": slot_key,
        "filename": filename,
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "concentration": concentration,
        "unit": "pg/mL",
    }


def manifest(request_key, slots, note=None):
    selected = note or notebook()
    return {
        "request_key": request_key,
        "analyte": selected["analyte"],
        "memo": "initial batch memo",
        "notebook": selected,
        "slots": slots,
    }


def accept(client, company_id, payload):
    return post_json(
        client, f"/companies/{company_id}/batch-manifests", payload
    )


def fill(client, batch_id, slot_data, raw, upload_name=None):
    return post_form(
        client,
        f"/batches/{batch_id}/manifest/slots/fill",
        {
            "slot_key": slot_data["slot_key"],
            "attempt_id": str(slot_data["current_attempt_id"]),
            "file": (
                io.BytesIO(raw),
                upload_name or slot_data["filename"],
            ),
        },
    )


def retry(client, batch_id, slot_data, request_key):
    return post_json(
        client,
        f"/batches/{batch_id}/manifest/slots/retry",
        {
            "slot_key": slot_data["slot_key"],
            "request_key": request_key,
            "expected_attempt_id": slot_data["current_attempt_id"],
        },
    )


def stored_manifest_state(app, batch_id):
    with app.app_context(), db_session() as db:
        stored = db.get(BatchManifest, batch_id)
        assert stored is not None
        slots = db.scalars(
            select(BatchManifestSlot)
            .where(BatchManifestSlot.batch_id == batch_id)
            .order_by(BatchManifestSlot.ordinal)
        ).all()
        slot_state = []
        for saved_slot in slots:
            attempt = db.get(
                BatchSlotAttempt, saved_slot.current_attempt_id
            )
            assert attempt is not None
            slot_state.append(
                (
                    saved_slot.slot_key,
                    saved_slot.current_attempt_id,
                    attempt.generation,
                )
            )
        return (
            (
                stored.request_key,
                stored.fingerprint,
                stored.basis_id,
                stored.analyte,
                stored.initial_memo,
                stored.created_at,
            ),
            tuple(slot_state),
        )


def test_initial_notebook_write_failure_does_not_accept_manifest(app):
    owner = app.test_client()
    company_id = create_company(owner, "manifest-atomic-note")
    path = app.config["DATA_DIR"] / "indexcal.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TRIGGER abort_initial_notebook BEFORE INSERT ON notebook_revisions
            BEGIN SELECT RAISE(ABORT, 'synthetic notebook failure'); END""")
    definition = manifest("atomic-note", [slot("sample", FILENAME, analysis_log(), 0)])
    with pytest.raises(IntegrityError, match="synthetic notebook failure"):
        accept(owner, company_id, definition)
    lookup = f"/companies/{company_id}/batch-manifests?request_key=atomic-note"
    assert owner.get(lookup).status_code == 404
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM batches").fetchone() == (0,)
        db.execute("DROP TRIGGER abort_initial_notebook")
    assert accept(owner, company_id, definition).status_code == 201


def test_manifest_acceptance_is_idempotent_conflict_safe_and_protected(app):
    owner = app.test_client()
    visitor = app.test_client()
    company_id = create_company(owner, "manifest-http-owner")
    raw = analysis_log()
    definition = manifest(
        "stable-client-request",
        [
            slot("sample-zero", FILENAME, raw, 0),
            slot(
                "sample-one",
                "LOG_23003560002_CH1_20261208_172501.csv",
                raw,
                "1.5",
            ),
        ],
    )

    assert owner.post(
        f"/companies/{company_id}/batch-manifests", json=definition
    ).status_code == 400
    created = accept(owner, company_id, definition)
    assert created.status_code == 201
    receipt = created.json
    batch_id = receipt["batch_id"]
    assert receipt["created"] is True
    assert receipt["request_key"] == "stable-client-request"
    assert receipt["analyte"] == "IL-6"
    assert receipt["initial_memo"] == "initial batch memo"
    assert receipt["initial_notebook"] == definition["notebook"]
    assert receipt["url"] == f"/batches/{batch_id}"
    assert receipt["manifest_url"] == f"/batches/{batch_id}/manifest"
    assert [value["slot_key"] for value in receipt["slots"]] == [
        "sample-zero",
        "sample-one",
    ]
    zero_slot = receipt["slots"][0]
    assert zero_slot["filename"] == FILENAME
    assert zero_slot["size"] == len(raw)
    assert zero_slot["sha256"] == hashlib.sha256(raw).hexdigest()
    assert zero_slot["concentration"] == 0.0
    assert zero_slot["unit"] == "pg/mL"
    assert zero_slot["status"] == "reserved"
    assert zero_slot["attempt_request_key"] is None
    assert zero_slot["fill_permitted"] is True
    assert zero_slot["retry_permitted"] is False
    assert zero_slot["deadline_kind"] == "receive"
    assert zero_slot["deadline_expired"] is False

    repeated = accept(owner, company_id, definition)
    assert repeated.status_code == 200
    assert repeated.json["created"] is False
    assert repeated.json["batch_id"] == batch_id
    assert repeated.json["fingerprint"] == receipt["fingerprint"]
    assert repeated.json["slots"] == receipt["slots"]

    conflicting = manifest(
        "stable-client-request",
        [slot("sample-zero", FILENAME, raw + b"changed", 0)],
    )
    conflict = accept(owner, company_id, conflicting)
    assert conflict.status_code == 409
    assert "different batch manifest" in conflict.json["error"]

    changed_note = manifest(
        "stable-client-request",
        definition["slots"],
        notebook("different initial note"),
    )
    note_conflict = accept(owner, company_id, changed_note)
    assert note_conflict.status_code == 409
    assert "different batch manifest" in note_conflict.json["error"]

    lookup_url = f"/companies/{company_id}/batch-manifests"
    lookup_query = {"request_key": "stable-client-request"}
    stored_before_lookup = stored_manifest_state(app, batch_id)
    by_key = owner.get(lookup_url, query_string=lookup_query)
    by_key_head = owner.head(lookup_url, query_string=lookup_query)
    assert by_key_head.status_code == by_key.status_code == 200
    assert by_key_head.headers.get("Location") == by_key.headers.get(
        "Location"
    )
    assert by_key_head.data == b""
    assert stored_manifest_state(app, batch_id) == stored_before_lookup
    by_id = owner.get(f"/batches/{batch_id}/manifest")
    assert by_key.status_code == by_id.status_code == 200
    assert by_key.json["batch_id"] == by_id.json["batch_id"] == batch_id
    assert owner.get(
        f"/companies/{company_id}/batch-manifests",
        query_string={"request_key": "not-accepted"},
    ).status_code == 404
    assert visitor.get(f"/batches/{batch_id}/manifest").status_code == 403
    assert visitor.get(
        f"/companies/{company_id}/batch-manifests",
        query_string={"request_key": "stable-client-request"},
    ).status_code == 403

    saved_note = owner.get(f"/batches/{batch_id}/notebook")
    assert saved_note.status_code == 200
    assert saved_note.json["analyte"] == "IL-6"
    assert saved_note.json["record"]["sample_type"] == "selected initial note"
    assert saved_note.json["memo"] == "initial batch memo"
    edited_note = notebook("later mutable note")
    edited_note["memo"] = "later memo"
    edited_note["notebook_version"] = saved_note.json["notebook_version"]
    edited_note["memo_version"] = saved_note.json["memo_version"]
    assert post_json(
        owner, f"/batches/{batch_id}/notebook", edited_note
    ).status_code == 200
    assert accept(owner, company_id, definition).status_code == 200

    batch_page = owner.get(receipt["url"])
    assert batch_page.status_code == 200
    assert b'id="manifest-slots"' in batch_page.data
    assert b"sample-zero" in batch_page.data
    empty_analysis = owner.get(f"/companies/{company_id}/analysis")
    assert empty_analysis.status_code == 200
    assert "새 배치" in empty_analysis.get_data(as_text=True)
    assert b'id="manifest-slots"' not in empty_analysis.data
    assert f'data-batch-id="{batch_id}"'.encode() not in empty_analysis.data
    sha_script = owner.get("/static/sha256.js")
    assert sha_script.status_code == 200
    for public_digest in (
        b"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        b"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        b"248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1",
    ):
        assert public_digest in sha_script.data
    assert b"verifyNative" in sha_script.data
    assert b"compareNative" in sha_script.data
    assert b"sha256.js" in empty_analysis.data
    assert empty_analysis.data.index(b"sha256.js") < empty_analysis.data.index(
        b"upload.js"
    )


def test_manifest_accepts_required_analyte_without_optional_notebook(app):
    client = app.test_client()
    company_id = create_company(client, "manifest-no-note")
    raw = analysis_log()
    definition = manifest(
        "no-note-request", [slot("sample", FILENAME, raw, 0)]
    )
    definition["notebook"] = None
    accepted = accept(client, company_id, definition)
    assert accepted.status_code == 201
    saved = client.get(f"/batches/{accepted.json['batch_id']}/notebook")
    assert saved.status_code == 200
    assert saved.json["id"] is None
    assert saved.json["analyte"] is None
    assert accepted.json["analyte"] == "IL-6"
    assert accepted.json["initial_notebook"] is None
    later = notebook("later optional note")
    later["notebook_version"] = saved.json["notebook_version"]
    later["memo_version"] = saved.json["memo_version"]
    assert post_json(
        client, f"/batches/{accepted.json['batch_id']}/notebook", later
    ).status_code == 200
    looked_up = client.get(
        f"/batches/{accepted.json['batch_id']}/manifest"
    )
    assert looked_up.status_code == 200
    assert looked_up.json["initial_notebook"] is None


def test_reserved_fill_preserves_zero_and_blocks_legacy_and_unreserved_paths(app):
    client = app.test_client()
    company_id = create_company(client, "manifest-http-fill")
    raw = analysis_log()
    definition = manifest(
        "fill-request",
        [slot("zero-slot", FILENAME, raw, 0)],
    )
    accepted = accept(client, company_id, definition).json
    batch_id = accepted["batch_id"]
    reserved = accepted["slots"][0]

    wrong_attempt = {**reserved, "current_attempt_id": reserved["current_attempt_id"] + 1}
    assert fill(client, batch_id, wrong_attempt, raw).status_code == 409
    missing_slot = {**reserved, "slot_key": "not-reserved"}
    assert fill(client, batch_id, missing_slot, raw).status_code == 404
    assert post_form(
        client,
        f"/batches/{batch_id}/manifest/slots/fill",
        {
            "slot_key": reserved["slot_key"],
            "attempt_id": str(reserved["current_attempt_id"]),
            "alpha": "1.25",
            "file": (io.BytesIO(raw), FILENAME),
        },
    ).status_code == 400

    wrong_name_definition = manifest(
        "wrong-initial-name",
        [slot("wrong-name-slot", FILENAME, raw, 1)],
    )
    wrong_name = accept(client, company_id, wrong_name_definition).json
    wrong_fill = fill(
        client,
        wrong_name["batch_id"],
        wrong_name["slots"][0],
        raw,
        upload_name="LOG_23003560002_CH1_20261208_172501.csv",
    )
    assert wrong_fill.status_code == 400
    assert "filename does not match" in wrong_fill.json["error"]
    assert wrong_fill.json["manifest"]["slots"][0]["status"] == "failed"

    filled = fill(client, batch_id, reserved, raw)
    assert filled.status_code == 201
    assert filled.json["result"]["status"] == "succeeded"
    assert filled.json["result"]["created"] is True
    assert filled.json["slots"][0]["concentration"] == 0.0
    assert filled.json["slots"][0]["unit"] == "pg/mL"
    run_id = filled.json["result"]["run_id"]
    source_id = filled.json["result"]["source_id"]

    duplicate_fill = fill(client, batch_id, reserved, raw)
    assert duplicate_fill.status_code == 200
    assert duplicate_fill.json["result"]["created"] is False
    assert duplicate_fill.json["result"]["run_id"] == run_id

    arbitrary_alpha = {**manifest("manual-alpha", [slot("alpha", FILENAME, raw, 1)]), "alpha": 1.25}
    response = accept(client, company_id, arbitrary_alpha)
    assert response.status_code == 400
    assert "unsupported fields" in response.json["error"]

    assert post_form(
        client,
        f"/companies/{company_id}/analysis",
        {"files": (io.BytesIO(raw), FILENAME), "alpha_0": "1.25"},
    ).status_code == 405
    assert post_form(client, f"/companies/{company_id}/batches").status_code == 405
    assert post_form(
        client,
        f"/batches/{batch_id}/items",
        {"files": (io.BytesIO(raw), FILENAME)},
    ).status_code == 405
    assert post_form(
        client,
        f"/runs/{run_id}/reanalyze",
        {"alpha_mode": "manual", "alpha": "1.25"},
    ).status_code == 405
    assert post_form(
        client,
        f"/logs/{source_id}/concentration",
        {"concentration": "4", "run_id": str(run_id)},
    ).status_code == 405
    assert client.get(f"/batches/{batch_id}/items").status_code == 200
    assert client.get(f"/runs/{run_id}").status_code == 200


def test_failed_and_interrupted_current_attempts_retry_by_stable_key(app):
    client = app.test_client()
    company_id = create_company(client, "manifest-http-retry")
    good = analysis_log()
    bad = b"not,a,valid,instrument,log\n"
    definition = manifest(
        "retry-batch",
        [
            slot("failed-slot", FILENAME, bad, 1),
            slot(
                "interrupted-slot",
                "LOG_23003560002_CH1_20261208_172501.csv",
                good,
                2,
            ),
        ],
    )
    accepted = accept(client, company_id, definition).json
    batch_id = accepted["batch_id"]
    failed_slot, interrupted_slot = accepted["slots"]

    failed_fill = fill(client, batch_id, failed_slot, bad)
    assert failed_fill.status_code == 201
    assert failed_fill.json["result"]["status"] == "failed"
    failed_slot = failed_fill.json["slots"][0]

    first_retry = retry(client, batch_id, failed_slot, "stable-retry-key")
    assert first_retry.status_code == 201
    assert first_retry.json["created"] is True
    assert first_retry.json["previous_attempt_id"] == failed_slot["current_attempt_id"]
    assert first_retry.json["request_key"] == "stable-retry-key"
    assert first_retry.json["is_current"] is True
    assert first_retry.json["fill_permitted"] is True
    retry_url = f"/batches/{batch_id}/manifest/slots/retry"
    retry_query = {
        "slot_key": failed_slot["slot_key"],
        "request_key": "stable-retry-key",
    }
    stored_before_lookup = stored_manifest_state(app, batch_id)
    retry_lookup = client.get(retry_url, query_string=retry_query)
    retry_lookup_head = client.head(
        retry_url, query_string=retry_query
    )
    assert retry_lookup_head.status_code == retry_lookup.status_code == 200
    assert retry_lookup_head.headers.get(
        "Location"
    ) == retry_lookup.headers.get("Location")
    assert retry_lookup_head.data == b""
    assert stored_manifest_state(app, batch_id) == stored_before_lookup
    assert retry_lookup.json["attempt_id"] == first_retry.json["attempt_id"]
    assert retry_lookup.json["previous_attempt_id"] == failed_slot["current_attempt_id"]
    current_manifest = client.get(
        f"/batches/{batch_id}/manifest"
    ).json
    current_retry_slot = current_manifest["slots"][0]
    assert current_retry_slot["attempt_request_key"] == "stable-retry-key"
    assert current_retry_slot["previous_attempt_id"] == failed_slot["current_attempt_id"]
    assert current_retry_slot["fill_permitted"] is True
    assert app.test_client().get(
        f"/batches/{batch_id}/manifest/slots/retry",
        query_string={
            "slot_key": failed_slot["slot_key"],
            "request_key": "stable-retry-key",
        },
    ).status_code == 403
    assert client.get(
        f"/batches/{batch_id}/manifest/slots/retry",
        query_string={
            "slot_key": failed_slot["slot_key"],
            "request_key": "unknown-retry-key",
        },
    ).status_code == 404
    repeated_retry = retry(client, batch_id, failed_slot, "stable-retry-key")
    assert repeated_retry.status_code == 200
    assert repeated_retry.json["created"] is False
    assert repeated_retry.json["attempt_id"] == first_retry.json["attempt_id"]
    assert retry(client, batch_id, failed_slot, "different-retry-key").status_code == 409

    replacement_slot = {
        **failed_slot,
        "current_attempt_id": first_retry.json["attempt_id"],
    }
    replacement = fill(
        client,
        batch_id,
        replacement_slot,
        good,
        upload_name="replacement-file.csv",
    )
    assert replacement.status_code == 201
    assert replacement.json["result"]["status"] == "succeeded"
    assert replacement.json["slots"][0]["filename"] == FILENAME
    stale_retry_lookup = client.get(
        f"/batches/{batch_id}/manifest/slots/retry",
        query_string={
            "slot_key": failed_slot["slot_key"],
            "request_key": "stable-retry-key",
        },
    )
    assert stale_retry_lookup.status_code == 200
    assert stale_retry_lookup.json["is_current"] is True
    assert stale_retry_lookup.json["fill_permitted"] is False
    current_failed_slot = replacement.json["slots"][0]
    assert retry(
        client, batch_id, current_failed_slot, "successful-slot-retry"
    ).status_code == 400

    with app.app_context(), write_session() as db:
        attempt = db.get(
            BatchSlotAttempt, interrupted_slot["current_attempt_id"]
        )
        item = db.get(BatchItem, interrupted_slot["batch_item_id"])
        attempt.status = "interrupted"
        attempt.error = "synthetic receive interruption"
        item.status = "interrupted"
        item.error = attempt.error

    refreshed = client.get(f"/batches/{batch_id}/manifest").json
    interrupted_slot = next(
        value
        for value in refreshed["slots"]
        if value["slot_key"] == "interrupted-slot"
    )
    interrupted_retry = retry(
        client, batch_id, interrupted_slot, "interrupted-retry-key"
    )
    assert interrupted_retry.status_code == 201
    retried_slot = {
        **interrupted_slot,
        "current_attempt_id": interrupted_retry.json["attempt_id"],
    }
    interrupted_fill = fill(client, batch_id, retried_slot, good)
    assert interrupted_fill.status_code == 201
    assert interrupted_fill.json["result"]["status"] == "succeeded"
    final_slots = interrupted_fill.json["slots"]
    assert [value["attempt_generation"] for value in final_slots] == [2, 2]
    assert [value["status"] for value in final_slots] == [
        "succeeded",
        "succeeded",
    ]


def test_manifest_reports_receive_and_lease_expiry_as_retry_permits(app):
    client = app.test_client()
    company_id = create_company(client, "manifest-http-expiry")
    raw = analysis_log()
    definition = manifest(
        "expiry-batch",
        [
            slot("receive-expired", FILENAME, raw, 1),
            slot(
                "lease-expired",
                "LOG_23003560002_CH1_20261208_172501.csv",
                raw,
                2,
            ),
            slot(
                "lease-active",
                "LOG_23003560002_CH1_20261208_172502.csv",
                raw,
                3,
            ),
        ],
    )
    accepted = accept(client, company_id, definition).json
    batch_id = accepted["batch_id"]
    with app.app_context(), write_session() as db:
        receive = db.get(
            BatchSlotAttempt,
            accepted["slots"][0]["current_attempt_id"],
        )
        receive.receive_expires_at = 1
        lease_expired = db.get(
            BatchSlotAttempt,
            accepted["slots"][1]["current_attempt_id"],
        )
        lease_expired.status = "running"
        lease_expired.lease_owner = "expired-worker"
        lease_expired.lease_token = "expired-token"
        lease_expired.lease_expires_at = 1
        db.get(
            BatchItem, accepted["slots"][1]["batch_item_id"]
        ).status = "running"
        lease_active = db.get(
            BatchSlotAttempt,
            accepted["slots"][2]["current_attempt_id"],
        )
        lease_active.status = "running"
        lease_active.lease_owner = "active-worker"
        lease_active.lease_token = "active-token"
        lease_active.lease_expires_at = 4_102_444_800
        db.get(
            BatchItem, accepted["slots"][2]["batch_item_id"]
        ).status = "running"

    refreshed = client.get(f"/batches/{batch_id}/manifest").json["slots"]
    receive, expired, active = refreshed
    assert receive["deadline_kind"] == "receive"
    assert receive["deadline_expired"] is True
    assert receive["fill_permitted"] is False
    assert receive["retry_permitted"] is True
    assert expired["status"] == "running"
    assert expired["deadline_kind"] == "lease"
    assert expired["deadline_expired"] is True
    assert expired["retry_permitted"] is True
    assert active["deadline_kind"] == "lease"
    assert active["deadline_expired"] is False
    assert active["retry_permitted"] is False
    page = client.get(f"/batches/{batch_id}")
    assert page.status_code == 200
    assert "수신 만료" in page.get_data(as_text=True)
    assert "처리 임대 만료" in page.get_data(as_text=True)

    receive_retry = retry(client, batch_id, receive, "receive-expiry-retry")
    expired_retry = retry(client, batch_id, expired, "lease-expiry-retry")
    assert receive_retry.status_code == expired_retry.status_code == 201
    assert retry(
        client, batch_id, active, "active-lease-retry"
    ).status_code == 400
