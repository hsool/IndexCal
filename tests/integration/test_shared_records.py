import hashlib
import io
import re
import sqlite3
from datetime import datetime, timedelta

import numpy as np
import pytest
from sqlalchemy import select

from indexcal import create_app
from indexcal import basis_worker
from test_comparison_workspace import _dashboard_rows
from test_manifest_http import accept, fill, manifest, retry, slot
from indexcal.auth import unlock
from indexcal.db import db_session, write_session
from indexcal.models import (
    AnalysisRun,
    Batch,
    BatchReflection,
    BatchItem,
    BasisRevision,
    CalibrationRevision,
    CompanyBasisState,
    ExperimentalIndex,
    NotebookRevision,
    SharedCopy,
    SharedEvent,
    SourceLog,
)
from indexcal.calc.experimental import METHOD_VERSION
from indexcal.services import (
    create_analysis_batch as create_legacy_analysis_batch,
    fill_batch_slot,
    set_concentration as set_legacy_concentration,
    shared_copies_for_ids,
    upload_analysis as upload_legacy_analysis,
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


def csrf_token(client):
    return re.search(
        rb'name="csrf_token" value="([^"]+)"', client.get("/").data
    ).group(1).decode()


def post_form(client, path, data=None):
    return client.post(
        path,
        data={"csrf_token": csrf_token(client), **(data or {})},
    )


def post_json(client, path, payload):
    return client.post(
        path,
        json=payload,
        headers={"X-CSRFToken": csrf_token(client)},
    )


def create_company(client, name):
    response = post_form(
        client,
        "/companies",
        {"name": name, "password": f"passphrase-{name}"},
    )
    assert response.status_code == 302
    return int(response.location.split("/")[2])


def make_log():
    t = np.arange(0.0, 405.0)
    y = 2000 + 48000 / (1 + np.exp(-0.03 * (t - 180)))
    start = datetime(2026, 12, 8, 17)
    rows = ["DATE,TIME,SEQ_NUM,TEST,RET"]
    for index, value in enumerate(y):
        observed = start + timedelta(seconds=index)
        rows.append(
            f"{observed:%Y-%m-%d},{observed:%H:%M:%S},1,{value:.8f},{value:.8f}"
        )
    return ("\n".join(rows) + "\n").encode()


def notebook_payload(sample="archived sample", analyte="cTnI"):
    return {
        "analyte": analyte,
        "profile_id": None,
        "record": {
            "sample": sample,
            "detector": "archived detector",
            "detector_concentration": None,
            "detector_unit": "µg/mL",
            "notes": "",
            "program": "recorded program",
            "wells": [],
            "steps": [],
        },
    }


def create_batch(
    client,
    company_id,
    files,
    *,
    memo="archive memo",
    analyte="cTnI",
):
    prepared = [
        {
            **definition,
            "raw": (
                make_log()
                if definition.get("raw") is None
                else definition["raw"]
            ),
        }
        for definition in files
    ]
    request_hash = hashlib.sha256(
        "\0".join(
            f"{definition['filename']}:{hashlib.sha256(definition['raw']).hexdigest()}"
            for definition in prepared
        ).encode()
    ).hexdigest()
    accepted = post_json(
        client,
        f"/companies/{company_id}/batch-manifests",
        {
            "request_key": f"shared-records-{request_hash}",
            "analyte": analyte,
            "memo": memo,
            "notebook": None,
            "slots": [
                {
                    "slot_key": f"archive-{index}",
                    "filename": definition["filename"],
                    "size": len(definition["raw"]),
                    "sha256": hashlib.sha256(definition["raw"]).hexdigest(),
                    "concentration": definition.get("concentration", "1"),
                    "unit": definition.get("unit", "pg/mL"),
                }
                for index, definition in enumerate(prepared)
            ],
        },
    )
    assert accepted.status_code == 201
    batch_id = accepted.json["batch_id"]
    rows = []
    for definition, slot in zip(prepared, accepted.json["slots"], strict=True):
        filled = post_form(
            client,
            f"/batches/{batch_id}/manifest/slots/fill",
            {
                "slot_key": slot["slot_key"],
                "attempt_id": str(slot["current_attempt_id"]),
                "file": (
                    io.BytesIO(definition["raw"]),
                    definition["filename"],
                ),
            },
        )
        assert filled.status_code == 201
        rows.append(
            next(
                row
                for row in filled.json["rows"]
                if row["item_id"] == slot["batch_item_id"]
            )
        )
    return batch_id, rows


def create_legacy_batch(app, company_id, name, *, memo="archive memo"):
    with app.test_request_context("/"):
        assert unlock(company_id, f"passphrase-{name}")
        return create_legacy_analysis_batch(company_id, memo=memo)


def upload_legacy(
    app,
    client,
    company_id,
    name,
    batch_id,
    filename,
    *,
    concentration="1",
):
    with app.test_request_context("/"):
        assert unlock(company_id, f"passphrase-{name}")
        _, item_ids = upload_legacy_analysis(
            company_id,
            None,
            [{
                "filename": filename,
                "raw": make_log(),
                "concentration": concentration,
            }],
            batch_id=batch_id,
            return_items=True,
        )
    rows = client.get(f"/batches/{batch_id}/items").json["rows"]
    return next(row for row in rows if row["item_id"] == item_ids[0])


def categorize(client, batch_id, sample="archived sample", analyte="cTnI"):
    url = f"/batches/{batch_id}/notebook"
    current = client.get(url)
    assert current.status_code == 200
    response = post_json(
        client,
        url,
        {
            **notebook_payload(sample, analyte),
            "notebook_version": current.json["notebook_version"],
            "memo_version": current.json["memo_version"],
        },
    )
    assert response.status_code == 200
    return response.json


def review(client, batch_id, excluded=None):
    state = client.get(f"/batches/{batch_id}/review")
    return post_json(
        client,
        f"/batches/{batch_id}/review",
        {"excluded": excluded or [], "review_token": state.json.get("review_token") if state.is_json else None},
    )


def share(client, batch_id, review_id, item_ids):
    return post_json(
        client,
        f"/batches/{batch_id}/share",
        {"review_id": review_id, "item_ids": item_ids},
    )


def test_comparison_share_requires_current_batch_reviews_and_exact_selection(app):
    owner = app.test_client()
    reader = app.test_client()
    company = create_company(owner, "comparison-share-owner")
    path = f"/companies/{company}/comparison/share"
    batches = []
    for serials in ((1, 2), (3,)):
        batch, _ = create_batch(owner, company, [
            {"filename": f"LOG_{serial}_CH1_20261208_170000.csv"} for serial in serials
        ])
        batches.append(batch)
    for _ in range(4):
        basis_worker.run_basis_worker_cycle(app.extensions["indexcal_engine"], owner="comparison-share-test", company_id=company)
    selections = {}
    for row in _dashboard_rows(owner, company):
        selections.setdefault(row["batch_id"], row["selection"])
    payload = {"selections": list(selections.values())}
    assert len(payload["selections"]) == 2
    assert post_json(reader, path + "/preview", payload).status_code == 403
    assert owner.post(path + "/preview", json=payload).status_code == 400
    missing = post_json(owner, path + "/preview", payload)
    assert missing.status_code == 200 and not missing.json["registration_allowed"]
    assert all(any(reason["code"] == "notebook_classification_required" for reason in batch["reasons"])
               for batch in missing.json["batches"])
    for batch in batches:
        assert categorize(owner, batch)["analyte"] == "cTnI"
    assert review(owner, batches[0]).status_code == 200
    assert post_json(owner, path, payload).status_code == 409
    with app.app_context(), db_session() as db:
        assert db.scalars(select(SharedCopy)).all() == []
    assert review(owner, batches[1]).status_code == 200
    eligible = post_json(owner, path + "/preview", payload)
    assert eligible.json["registration_allowed"]
    assert any(not item["selected"] for batch in eligible.json["batches"] for item in batch["items"])
    posted = post_json(owner, path, payload)
    assert posted.status_code == 201, posted.json
    assert post_json(owner, path, payload).status_code == 409
    active = post_json(owner, path + "/preview", payload).json
    copy_ids = [copy["id"] for batch in active["batches"] for copy in batch["active_copies"]]
    assert len(copy_ids) == 2
    withdraw_path = f"/shared/copies/{copy_ids[0]}/withdraw"
    assert post_json(reader, withdraw_path, {"reason": "not authorized"}).status_code == 403
    assert post_json(owner, withdraw_path, {"reason": ""}).status_code == 400
    assert post_json(owner, withdraw_path, {"reason": "선택 사본 철회"}).status_code == 200
    with app.app_context(), db_session() as db:
        assert len(db.scalars(select(SharedCopy)).all()) == 2
        assert len(db.scalars(select(AnalysisRun)).all()) == 3


def test_open_manifest_slots_block_whole_batch_review_and_registration(app):
    owner = app.test_client()
    company = create_company(owner, "reserved-share-owner")
    raw, invalid = make_log(), b"invalid LOG\n"
    submitted_slots = [
        slot("done", "LOG_1_CH1_20261208_170000.csv", raw, 1),
        slot("later", "LOG_2_CH1_20261208_170000.csv", invalid, 2),
    ]
    accepted = accept(owner, company, manifest("reserved-share", submitted_slots, notebook_payload()))
    assert accepted.status_code == 201
    receipt = accepted.json
    batch = receipt["batch_id"]
    assert fill(owner, batch, receipt["slots"][0], raw).status_code == 201
    basis_worker.run_basis_worker_cycle(app.extensions["indexcal_engine"], owner="reserved-share-test", company_id=company)
    path = f"/companies/{company}/comparison/share"
    payload = {"selections": [next(row["selection"] for row in _dashboard_rows(owner, company) if row["result_state"] == "ready")]}

    def assert_blocked(review_id):
        assert review(owner, batch).status_code in (400, 409)
        preview = post_json(owner, path + "/preview", payload)
        assert preview.status_code == 200 and not preview.json["registration_allowed"]
        assert preview.json["batches"][0]["busy"]
        assert post_json(owner, path, payload).status_code == 409
        if review_id is not None:
            assert share(owner, batch, review_id, [receipt["slots"][0]["batch_item_id"]]).status_code in (400, 409)
        with app.app_context(), db_session() as db:
            assert db.scalars(select(SharedCopy)).all() == []
            assert db.scalars(select(SharedEvent)).all() == []

    assert_blocked(None)

    def fail_fingerprint(slot_data):
        with app.test_request_context('/'):
            assert unlock(company, 'passphrase-reserved-share-owner')
            with pytest.raises(ValueError, match='uploaded SHA-256 does not match'):
                fill_batch_slot(company, batch, slot_data['slot_key'], slot_data['current_attempt_id'],
                                filename=slot_data['filename'], sha256='0' * 64, raw=invalid)

    fail_fingerprint(receipt["slots"][1])
    approved = review(owner, batch)
    assert approved.status_code == 200
    failed = owner.get(receipt["manifest_url"]).json["slots"][1]
    reserved = retry(owner, batch, failed, "reserved-retry")
    assert reserved.status_code == 201
    assert_blocked(approved.json["review_id"])
    current_slot = owner.get(receipt["manifest_url"]).json["slots"][1]
    fail_fingerprint(current_slot)
    review_after_retry = owner.get(f'/batches/{batch}/review').json
    assert not review_after_retry['current']
    assert review_after_retry['review_token'] != approved.json['review_token']
    assert post_json(owner, path, payload).status_code == 409
    assert review(owner, batch).status_code == 200
    assert post_json(owner, path, payload).status_code == 201


def test_review_requires_categorized_settled_batch_and_freezes_decisions(app):
    owner = app.test_client()
    visitor = app.test_client()
    company_id = create_company(owner, "review-owner")
    create_company(visitor, "review-visitor")
    batch_id, rows = create_batch(
        owner,
        company_id,
        [
            {
                "filename": "LOG_00000002_CH1_20261208_170000.csv",
                "concentration": "1",
            },
            {
                "filename": "LOG_00000003_CH1_20261208_170100.csv",
                "concentration": "2",
            },
            {
                "filename": "LOG_00000004_CH1_20261208_170200.csv",
                "raw": b"invalid",
            },
        ],
    )
    first, second, failed = rows

    assert review(owner, batch_id).status_code == 400
    categorize(owner, batch_id)
    assert visitor.get(f"/batches/{batch_id}/review").status_code == 403
    old_token = owner.get(f"/batches/{batch_id}/review").json["review_token"]
    categorize(owner, batch_id, sample="updated archived record")
    stale = post_json(owner, f"/batches/{batch_id}/review", {"excluded": [], "review_token": old_token})
    assert stale.status_code == 400
    assert "changed" in stale.json["error"]

    with app.app_context(), write_session() as db:
        db.get(BatchItem, second["item_id"]).status = "pending"
        db.get(AnalysisRun, second["run_id"]).status = "pending"
    assert owner.get(f"/batches/{batch_id}/review").json["busy"] is True
    assert review(owner, batch_id).status_code == 400
    with app.app_context(), write_session() as db:
        db.get(BatchItem, second["item_id"]).status = "succeeded"
        db.get(AnalysisRun, second["run_id"]).status = "succeeded"

    excluded = [{"item_id": first["item_id"], "reason": "operator-marked issue"}]
    before_review = owner.get(f"/batches/{batch_id}/review").json["review_token"]
    response = review(owner, batch_id, excluded)
    assert response.status_code == 200
    state = response.json
    assert state["review_id"] > 0
    assert state["analyte"] == "cTnI"
    assert state["current"] is True
    assert state["active_copy_ids"] == []
    assert [item["item_id"] for item in state["items"]] == [
        first["item_id"],
        second["item_id"],
        failed["item_id"],
    ]
    by_id = {item["item_id"]: item for item in state["items"]}
    assert by_id[first["item_id"]]["approved"] is False
    assert by_id[first["item_id"]]["reason"] == "operator-marked issue"
    assert by_id[second["item_id"]]["approved"] is True
    assert by_id[second["item_id"]]["reason"] is None
    assert by_id[failed["item_id"]]["approved"] is False
    assert by_id[failed["item_id"]]["reason"]
    stale_approval = post_json(owner, f"/batches/{batch_id}/review", {"excluded": [], "review_token": before_review})
    assert stale_approval.status_code == 400
    assert owner.get(f"/batches/{batch_id}/review").json["review_id"] == state["review_id"]

    assert review(
        owner,
        batch_id,
        [
            {"item_id": first["item_id"], "reason": "exclude"},
            {"item_id": second["item_id"], "reason": "exclude"},
        ],
    ).status_code == 400
    assert share(
        owner, batch_id, state["review_id"], [first["item_id"]]
    ).status_code == 400


def test_stale_review_and_shared_snapshot_are_fail_closed_and_independent(app):
    owner = app.test_client()
    visitor = app.test_client()
    name = "snapshot-owner"
    company_id = create_company(owner, name)
    create_company(visitor, "snapshot-visitor")
    batch_id = create_legacy_batch(
        app,
        company_id,
        name,
        memo="memo at registration",
    )
    row = upload_legacy(
        app,
        owner,
        company_id,
        name,
        batch_id,
        "LOG_00000005_CH2_20261208_170300.csv",
        concentration="2.5",
    )
    notebook = categorize(owner, batch_id, sample="notebook at registration")
    with app.app_context(), write_session() as db:
        archived = db.get(NotebookRevision, notebook['id'])
        notebook['record'] = {**notebook['record'], 'notes': 'old free memo',
                              'wells': [{'well': '7', 'notes': 'frozen well note'}],
                              'steps': [{'well': '7', 'notes': 'frozen occurrence note'}]}
        archived.record = notebook['record']
    first_review = review(owner, batch_id).json

    with app.test_request_context("/"):
        assert unlock(company_id, f"passphrase-{name}")
        set_legacy_concentration(row["source_id"], 9)
    before_added = owner.get(f"/batches/{batch_id}/review").json["review_token"]
    added = upload_legacy(
        app,
        owner,
        company_id,
        name,
        batch_id,
        "LOG_00000007_CH2_20261208_170500.csv",
        concentration="4",
    )
    stale_state = owner.get(f"/batches/{batch_id}/review").json
    assert stale_state["current"] is False
    assert post_json(owner, f"/batches/{batch_id}/review", {"excluded": [], "review_token": before_added}).status_code == 400
    assert [item["item_id"] for item in stale_state["items"]] == [
        row["item_id"],
        added["item_id"],
    ]
    assert share(
        owner, batch_id, first_review["review_id"], [row["item_id"]]
    ).status_code == 400

    current_review = review(
        owner,
        batch_id,
        [{"item_id": added["item_id"], "reason": "not selected for archive"}],
    )
    assert current_review.status_code == 200
    registered = share(
        owner,
        batch_id,
        current_review.json["review_id"],
        [row["item_id"]],
    )
    assert registered.status_code == 201
    copy_id = registered.json["copy_ids"][0]
    state = owner.get(f"/batches/{batch_id}/review").json
    assert state["visibility"] == "public" and state["busy"] is False
    assert state["active_copies"] == [{"id": copy_id, "source_id": row["source_id"], "run_id": row["run_id"], "filename": row["filename"]}]
    original_raw = make_log()
    original_sha = hashlib.sha256(original_raw).hexdigest()

    listing = visitor.get("/shared/records?analyte=cTnI")
    assert listing.status_code == 200
    assert listing.json["analytes"] == ["cTnI"]
    assert [record["id"] for record in listing.json["rows"]] == [copy_id]
    listed = listing.json["rows"][0]
    assert listed["sha256"] == original_sha
    assert "curves" not in listed["snapshot"]["result"]
    assert listed["snapshot"]["registered_at"] == listed["created_at"]

    detail = visitor.get(f"/shared/copies/{copy_id}")
    assert detail.status_code == 200
    snapshot = detail.json
    assert set(snapshot) == {
        "company_name",
        "batch_id",
        "source_id",
        "run_id",
        "shared_snapshot_version",
        "filename",
        "serial",
        "channel",
        "concentration",
        "unit",
        "result",
        "repairs",
        "alpha",
        "alpha_mode",
        "revision_id",
        "version",
        "experimental",
        "gamma",
        "soft_lambda",
        "method_version",
        "basis_id",
        "measurement_time",
        "measurement_timezone",
        "measurement_time_status",
        "notebook",
        "batch_memo",
        "registered_at",
    }
    assert snapshot["concentration"] == 2.5
    assert snapshot["unit"] == "pg/mL"
    assert snapshot["notebook"] == {
        **{key: notebook[key] for key in ('id', 'analyte', 'profile_id')},
        'record': {key: value for key, value in notebook['record'].items() if key != 'notes'},
    }
    assert snapshot["batch_memo"] == "memo at registration"
    assert snapshot["experimental"]
    assert snapshot["gamma"] == snapshot["experimental"]["gamma"]
    assert snapshot["soft_lambda"] == snapshot["experimental"]["soft_lambda"]
    assert snapshot["method_version"] == snapshot["experimental"]["method_version"]
    assert snapshot["measurement_time"] == "2026-12-08T17:00:00"
    assert snapshot["measurement_timezone"] is None
    assert snapshot["measurement_time_status"] == "timezone_unknown"
    assert "curves" in snapshot["result"]
    assert visitor.get(f"/shared/copies/{copy_id}/download").data == original_raw

    with app.app_context(), write_session() as db:
        source = db.get(SourceLog, row["source_id"])
        source.raw_bytes = b"changed original"
        source.sha256 = hashlib.sha256(source.raw_bytes).hexdigest()
        run = db.get(AnalysisRun, row["run_id"])
        run.result = {"changed": True, "curves": {"changed": True}}
        db.get(Batch, batch_id).memo = "changed memo"
        db.get(NotebookRevision, notebook["id"]).record = {
            **notebook["record"],
            "sample": "changed notebook",
        }

    assert visitor.get(f"/shared/copies/{copy_id}").json == snapshot
    assert visitor.get(f"/shared/copies/{copy_id}/download").data == original_raw
    with app.app_context(), db_session() as db:
        selected = shared_copies_for_ids(db, "cTnI", [copy_id])
        assert [copy.id for copy in selected] == [copy_id]
        assert selected[0].raw_bytes == original_raw
        with pytest.raises(ValueError, match="unavailable"):
            shared_copies_for_ids(db, "other analyte", [copy_id])


def test_share_freezes_exact_nondefault_basis_measurements_and_time_status(app):
    owner = app.test_client()
    visitor = app.test_client()
    name = "frozen-basis-owner"
    company_id = create_company(owner, name)
    create_company(visitor, "frozen-basis-visitor")

    with app.app_context(), write_session() as db:
        calibration = CalibrationRevision(
            company_id=company_id,
            serial="00000030",
            channel="CH1",
            revision=1,
            alpha=1.37,
            mode="manual",
            n=0,
            sd=None,
            reason=None,
            producer_version="test",
            profile_id=None,
        )
        db.add(calibration)
        db.flush()
        nondefault = BasisRevision(
            company_id=company_id,
            revision=2,
            calibrations=[{
                "serial": calibration.serial,
                "channel": calibration.channel,
                "revision_id": calibration.id,
                "revision": calibration.revision,
                "alpha": calibration.alpha,
                "mode": calibration.mode,
                "producer_version": calibration.producer_version,
                "created_at": calibration.created_at,
            }],
            gamma=0.37,
            soft_lambda=2.4,
            method_version=METHOD_VERSION,
        )
        db.add(nondefault)
        db.flush()
        db.get(CompanyBasisState, company_id).confirmed_basis_id = nondefault.id
        approved_basis_id = nondefault.id

    batch_id, rows = create_batch(
        owner,
        company_id,
        [
            {
                "filename": "LOG_00000030_CH1_20261208_170000.csv",
                "concentration": "0",
                "unit": "ng/L",
            },
        ],
        memo="public frozen memo",
        analyte="frozen-target",
    )
    other_batch_id, other_rows = create_batch(
        owner,
        company_id,
        [
            {
                "filename": "LOG_00000031_CH1_20261208_170100.csv",
                "concentration": "2.5",
                "unit": "µg/L",
            },
        ],
        memo="public frozen memo",
        analyte="frozen-target",
    )
    notebook = categorize(owner, batch_id, analyte="frozen-target")
    categorize(owner, other_batch_id, analyte="frozen-target")
    with app.app_context(), write_session() as db:
        first_source = db.get(SourceLog, rows[0]["source_id"])
        second_source = db.get(SourceLog, other_rows[0]["source_id"])
        first_source.observed_start = "2026-12-08T17:00:00+09:00"
        second_source.observed_start = None
        revision = db.get(NotebookRevision, notebook["id"])
        revision.record = {**revision.record, "notes": "private notebook note"}
        db.add(BatchReflection(
            batch_id=batch_id,
            text="private batch reflection",
            version=1,
        ))

    approved = review(owner, batch_id)
    other_approved = review(owner, other_batch_id)
    assert approved.status_code == 200
    assert other_approved.status_code == 200
    with app.app_context(), write_session() as db:
        replacement = BasisRevision(
            company_id=company_id,
            revision=3,
            calibrations=[],
            gamma=0.81,
            soft_lambda=7.2,
            method_version=METHOD_VERSION,
        )
        db.add(replacement)
        db.flush()
        db.get(CompanyBasisState, company_id).confirmed_basis_id = replacement.id

    registered = share(
        owner,
        batch_id,
        approved.json["review_id"],
        [row["item_id"] for row in rows],
    )
    assert registered.status_code == 201
    other_registered = share(owner, other_batch_id, other_approved.json["review_id"],
                             [other_rows[0]["item_id"]])
    assert other_registered.status_code == 201
    first_id, = registered.json["copy_ids"]
    second_id, = other_registered.json["copy_ids"]
    first = visitor.get(f"/shared/copies/{first_id}").json
    second = visitor.get(f"/shared/copies/{second_id}").json

    assert first["shared_snapshot_version"] == 2
    assert first["alpha"] == pytest.approx(1.37)
    assert first["gamma"] == pytest.approx(0.37)
    assert first["soft_lambda"] == pytest.approx(2.4)
    assert first["method_version"] == METHOD_VERSION
    assert first["basis_id"] == approved_basis_id
    assert (first["concentration"], first["unit"]) == (0, "ng/L")
    assert first["measurement_time"] == "2026-12-08T17:00:00+09:00"
    assert first["measurement_timezone"] == "+09:00"
    assert first["measurement_time_status"] == "known"
    assert second["measurement_time"] is None
    assert second["measurement_timezone"] is None
    assert second["measurement_time_status"] == "time_unknown"
    assert first["batch_memo"] == "public frozen memo"
    assert "notes" not in first["notebook"]["record"]
    assert "reflection" not in first
    assert "private batch reflection" not in repr(first)

    filtered = visitor.get(
        "/shared/records",
        query_string={
            "analyte": "frozen-target",
            "concentration": "0",
            "unit": "ng/L",
            "company_id": str(company_id),
        },
    )
    assert filtered.status_code == 200
    assert filtered.json["filters"] == {
        "analyte": "frozen-target",
        "concentration": 0.0,
        "unit": "ng/L",
        "company_id": company_id,
    }
    assert [row["id"] for row in filtered.json["rows"]] == [first_id]
    assert filtered.json["laboratories"] == [{
        "company_id": company_id,
        "name": name,
    }]
    assert {
        (option["value"], option["unit"])
        for option in filtered.json["concentrations"]
    } == {(0.0, "ng/L"), (2.5, "µg/L")}
    assert visitor.get(
        "/shared/records", query_string={"unit": "ng/L"}
    ).status_code == 400


def test_withdrawal_visibility_and_company_scope_deactivate_without_resurrection(app):
    owner = app.test_client()
    other = app.test_client()
    company_id = create_company(owner, "visibility-owner")
    create_company(other, "visibility-other")
    batch_id, rows = create_batch(
        owner,
        company_id,
        [{"filename": "LOG_00000006_CH3_20261208_170400.csv"}],
        analyte="Aβ42 oligomer",
    )
    row = rows[0]
    categorize(owner, batch_id, analyte="Aβ42 oligomer")
    reviewed = review(owner, batch_id).json
    first_copy = share(
        owner, batch_id, reviewed["review_id"], [row["item_id"]]
    ).json["copy_ids"][0]

    assert post_json(
        other,
        f"/shared/copies/{first_copy}/withdraw",
        {"reason": "not the owner"},
    ).status_code == 403
    assert review(other, batch_id).status_code == 403
    assert share(
        other, batch_id, reviewed["review_id"], [row["item_id"]]
    ).status_code == 403
    withdrawn = post_json(
        owner,
        f"/shared/copies/{first_copy}/withdraw",
        {"reason": "owner correction"},
    )
    assert withdrawn.status_code == 200
    assert withdrawn.json == {"id": first_copy, "active": False}
    assert other.get(f"/shared/copies/{first_copy}").status_code == 404
    assert other.get(f"/shared/copies/{first_copy}/download").status_code == 404

    second_registration = share(
        owner, batch_id, reviewed["review_id"], [row["item_id"]]
    )
    assert second_registration.status_code == 201
    second_copy = second_registration.json["copy_ids"][0]
    duplicate = share(
        owner, batch_id, reviewed["review_id"], [row["item_id"]]
    )
    assert duplicate.status_code == 400
    assert duplicate.json["error"] == "an active shared copy already exists"

    hidden = post_form(
        owner, f"/batches/{batch_id}/visibility", {"visibility": "hidden"}
    )
    assert hidden.status_code == 302
    assert other.get(f"/shared/copies/{second_copy}").status_code == 404
    assert other.get("/shared/records").json["rows"] == []
    with app.app_context(), db_session() as db:
        assert db.get(SharedCopy, first_copy).active is False
        assert db.get(SharedCopy, second_copy).active is False
        events = db.scalars(
            select(SharedEvent)
            .where(SharedEvent.copy_id.in_([first_copy, second_copy]))
            .order_by(SharedEvent.id)
        ).all()
        assert [(event.copy_id, event.action) for event in events] == [
            (first_copy, "registered"),
            (first_copy, "withdrawn"),
            (second_copy, "registered"),
            (second_copy, "deactivated"),
        ]
        assert events[1].reason == "owner correction"

    assert post_form(
        owner, f"/batches/{batch_id}/visibility", {"visibility": "public"}
    ).status_code == 302
    assert other.get(f"/shared/copies/{second_copy}").status_code == 404
    with app.app_context(), db_session() as db:
        with pytest.raises(ValueError, match="unavailable"):
            shared_copies_for_ids(db, "Aβ42 oligomer", [second_copy])


def test_v7_shared_copy_stays_frozen_when_new_copy_uses_the_cleared_memo(app):
    owner = app.test_client()
    name = 'historical-memo-copy'
    company_id = create_company(owner, name)
    batch_id, files = create_batch(
        owner,
        company_id,
        [
            {"filename": f"LOG_{serial}_CH1_20261208_170000.csv"}
            for serial in (20, 21)
        ],
        memo="old batch memo",
    )
    note = categorize(owner, batch_id)
    historical_record = {
        **note['record'], 'notes': 'old notebook memo',
        'wells': [{'well': '7', 'notes': 'frozen well note'}],
        'steps': [{'well': '7', 'notes': 'frozen occurrence note'}],
    }
    approved = review(owner, batch_id).json
    old_id = share(owner, batch_id, approved['review_id'], [files[0]['item_id']]).json['copy_ids'][0]
    old_url = f'/shared/copies/{old_id}'
    with app.app_context(), write_session() as db:
        db.get(NotebookRevision, note['id']).record = historical_record
        copy = db.get(SharedCopy, old_id)
        frozen = {
            key: value
            for key, value in copy.snapshot.items()
            if key not in {
                'shared_snapshot_version', 'gamma', 'soft_lambda',
                'method_version', 'basis_id', 'measurement_time',
                'measurement_timezone', 'measurement_time_status',
            }
        }
        frozen['notebook'] = {
            **frozen['notebook'],
            'record': historical_record,
        }
        copy.snapshot = frozen

    app.extensions['indexcal_engine'].dispose()
    with sqlite3.connect(app.config['DATA_DIR'] / 'indexcal.sqlite3') as db:
        db.execute('DROP TABLE batch_slot_attempts')
        db.execute('DROP TABLE batch_manifest_slots')
        db.execute('DROP TABLE batch_manifests')
        db.execute('DROP TABLE company_basis_states')
        db.execute('DROP TABLE basis_revisions')
        db.execute('DROP INDEX ux_batch_items_batch_id_id')
        db.execute('DROP INDEX ux_batches_company_id_id')
        db.execute('UPDATE indexcal_schema_version SET version=7')
    upgraded = create_app(app.config)
    owner, visitor = upgraded.test_client(), upgraded.test_client()
    assert post_form(owner, f'/companies/{company_id}/unlock', {'password': f'passphrase-{name}'}).status_code == 302
    note_url = f'/batches/{batch_id}/notebook'
    current = owner.get(note_url)
    assert current.json['memo'] == 'old notebook memo\n\nold batch memo'
    assert visitor.get(old_url).json == frozen
    cleared = post_json(owner, note_url, {
        'memo': '',
        'notebook_version': current.json['notebook_version'],
        'memo_version': current.json['memo_version'],
    })
    assert (cleared.json['id'], cleared.json['memo']) == (note['id'], '')
    approved = review(owner, batch_id).json
    added = share(owner, batch_id, approved['review_id'], [files[1]['item_id']])
    assert added.status_code == 201
    fresh = visitor.get(f"/shared/copies/{added.json['copy_ids'][0]}").json
    assert fresh['shared_snapshot_version'] == 2
    assert fresh['batch_memo'] == ''
    assert fresh['notebook']['record'] == {key: value for key, value in historical_record.items() if key != 'notes'}
    assert 'shared_snapshot_version' not in frozen
    assert 'measurement_time_status' not in frozen
    assert visitor.get(old_url).json == frozen
    assert owner.get(note_url).json['record'] == historical_record
