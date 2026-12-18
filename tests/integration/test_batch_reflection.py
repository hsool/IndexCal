import hashlib
import json
import re
import sqlite3

import pytest

from indexcal import create_app
from indexcal.db import db_session, write_session
from indexcal.models import (
    AnalysisRun,
    Batch,
    BatchItem,
    BatchReflection,
    BatchReview,
    NotebookRevision,
    SharedCopy,
    SourceLog,
)


@pytest.fixture
def app(tmp_path):
    return create_app(
        {
            "DATA_DIR": tmp_path,
            "SECRET_KEY": "reflection-test-key",
            "TESTING": True,
            "SESSION_COOKIE_SECURE": False,
        }
    )


def csrf_token(client):
    response = client.get("/")
    return re.search(
        rb'name="csrf_token" value="([^"]+)"', response.data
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


def create_batch(app, company_id, *, memo=""):
    with app.app_context(), write_session() as db:
        batch = Batch(company_id=company_id, memo=memo)
        db.add(batch)
        db.flush()
        return batch.id


def test_reflection_save_read_isolated_csrf_and_analysis_scope(app):
    owner = app.test_client()
    company_id = create_company(owner, "reflection-owner")
    first_id = create_batch(app, company_id)
    second_id = create_batch(app, company_id)
    first_url = f"/batches/{first_id}/reflection"
    second_url = f"/batches/{second_id}/reflection"

    assert owner.get(first_url).json == {"text": "", "version": 0}
    assert owner.get(second_url).json == {"text": "", "version": 0}

    default_page = owner.get(f"/companies/{company_id}/analysis")
    assert default_page.status_code == 200
    assert b'id="batch-reflection" hidden' in default_page.data
    assert first_url.encode() not in default_page.data

    no_csrf = owner.post(first_url, json={"text": "blocked", "version": 0})
    assert no_csrf.status_code == 400
    assert owner.get(first_url).json == {"text": "", "version": 0}

    text = '<script>alert("reflection")</script>& batch one only'
    saved = post_json(owner, first_url, {"text": text, "version": 0})
    assert saved.status_code == 200
    assert saved.json == {"text": text, "version": 1}
    with app.app_context(), db_session() as db:
        stored = db.get(BatchReflection, first_id)
        assert stored is not None
        stored_before_read = (stored.text, stored.version)
    read = owner.get(first_url)
    head = owner.head(first_url)
    assert head.status_code == read.status_code == 200
    assert head.headers.get("Location") == read.headers.get("Location")
    assert head.data == b""
    assert read.json == {"text": text, "version": 1}
    with app.app_context(), db_session() as db:
        stored = db.get(BatchReflection, first_id)
        assert stored is not None
        assert (stored.text, stored.version) == stored_before_read
    assert owner.get(second_url).json == {"text": "", "version": 0}

    editable_page = owner.get(f"/batches/{first_id}")
    assert editable_page.status_code == 200
    assert "배치 고찰".encode() in editable_page.data
    assert b'<script>alert("reflection")</script>' not in editable_page.data
    assert b"&lt;script&gt;alert" in editable_page.data
    assert b'name="version" value="1"' in editable_page.data

    reader = app.test_client()
    assert reader.get(first_url).json == {"text": text, "version": 1}
    readonly_page = reader.get(f"/batches/{first_id}")
    assert readonly_page.status_code == 200
    assert "읽기 전용".encode() in readonly_page.data
    assert b"&lt;script&gt;alert" in readonly_page.data
    denied = post_json(reader, first_url, {"text": "reader edit", "version": 1})
    assert denied.status_code == 403

    other_company = app.test_client()
    create_company(other_company, "reflection-other")
    denied = post_json(
        other_company,
        first_url,
        {"text": "cross-company edit", "version": 1},
    )
    assert denied.status_code == 403
    assert owner.get(first_url).json == {"text": text, "version": 1}


def test_reflection_revision_conflict_and_shared_validation(app):
    first_writer = app.test_client()
    company_id = create_company(first_writer, "reflection-cas")
    batch_id = create_batch(app, company_id)
    url = f"/batches/{batch_id}/reflection"

    second_writer = app.test_client()
    unlocked = post_form(
        second_writer,
        f"/companies/{company_id}/unlock",
        {"password": "passphrase-reflection-cas"},
    )
    assert unlocked.status_code == 302
    assert first_writer.get(url).json["version"] == 0
    assert second_writer.get(url).json["version"] == 0

    first = post_json(
        first_writer,
        url,
        {"text": "first committed text", "version": 0},
    )
    assert first.status_code == 200
    assert first.json["version"] == 1

    conflict = post_json(
        second_writer,
        url,
        {"text": "stale JSON edit", "version": 0},
    )
    assert conflict.status_code == 409
    assert conflict.json["text"] == "first committed text"
    assert conflict.json["version"] == 1
    assert "먼저" in conflict.json["error"]

    form_conflict = post_form(
        second_writer,
        url,
        {"text": "stale form edit", "version": "0"},
    )
    assert form_conflict.status_code == 409
    assert "다른 사용자가 먼저".encode() in form_conflict.data
    assert b"first committed text" in form_conflict.data
    assert second_writer.get(url).json == {
        "text": "first committed text",
        "version": 1,
    }

    invalid_json = post_json(
        first_writer,
        url,
        {"text": "bad revision", "version": True},
    )
    assert invalid_json.status_code == 400
    assert invalid_json.json["error"] == "고찰 판본이 올바르지 않습니다."
    invalid_form = post_form(
        first_writer,
        url,
        {"text": "bad revision", "version": "not-a-version"},
    )
    assert invalid_form.status_code == 400
    assert invalid_json.json["error"] in invalid_form.get_data(as_text=True)


def test_reflection_preserves_hidden_deleted_access_rules(app):
    owner = app.test_client()
    company_id = create_company(owner, "reflection-visibility")
    batch_id = create_batch(app, company_id)
    url = f"/batches/{batch_id}/reflection"
    saved = post_json(owner, url, {"text": "visibility text", "version": 0})
    assert saved.status_code == 200

    with app.app_context(), write_session() as db:
        db.get(Batch, batch_id).visibility = "hidden"

    reader = app.test_client()
    assert reader.get(url).status_code == 404
    assert owner.get(url).json == {"text": "visibility text", "version": 1}
    hidden_edit = post_json(
        owner,
        url,
        {"text": "hidden owner text", "version": 1},
    )
    assert hidden_edit.status_code == 200
    assert hidden_edit.json["version"] == 2

    with app.app_context(), write_session() as db:
        db.get(Batch, batch_id).visibility = "deleted"

    assert reader.get(url).status_code == 404
    assert owner.get(url).status_code == 404
    deleted_edit = post_json(
        owner,
        url,
        {"text": "must not save", "version": 2},
    )
    assert deleted_edit.status_code == 404
    with app.app_context(), db_session() as db:
        reflection = db.get(BatchReflection, batch_id)
        assert reflection.text == "hidden owner text"
        assert reflection.version == 2


def test_reflection_does_not_mutate_memo_notebook_or_shared_copy(app):
    owner = app.test_client()
    company_id = create_company(owner, "boundary-owner")
    raw = b"immutable source bytes"
    digest = hashlib.sha256(raw).hexdigest()
    memo = "immutable batch memo"
    notebook_record = {"notes": "immutable notebook notes", "custom": [1, 2]}

    with app.app_context(), write_session() as db:
        batch = Batch(company_id=company_id, memo=memo)
        db.add(batch)
        db.flush()
        source = SourceLog(
            company_id=company_id,
            batch_id=batch.id,
            filename="source.csv",
            serial="00000001",
            channel="CH1",
            raw_bytes=raw,
            sha256=digest,
        )
        db.add(source)
        db.flush()
        run = AnalysisRun(
            source_id=source.id,
            company_id=company_id,
            alpha=1.0,
            alpha_mode="off",
            concentration=0.0,
            version="boundary-test",
            repairs=[],
            result={"stored": "result"},
            status="succeeded",
        )
        notebook = NotebookRevision(
            batch_id=batch.id,
            analyte="Archive",
            record=notebook_record,
        )
        db.add_all([run, notebook])
        db.flush()
        item = BatchItem(
            batch_id=batch.id,
            filename=source.filename,
            source_id=source.id,
            run_id=run.id,
            status="succeeded",
            error=None,
        )
        db.add(item)
        db.flush()
        batch_id = batch.id
        source_id = source.id
        run_id = run.id
        notebook_id = notebook.id
        item_id = item.id

    reflection_text = "new reflection must remain separate"
    saved = post_json(
        owner,
        f"/batches/{batch_id}/reflection",
        {"text": reflection_text, "version": 0},
    )
    assert saved.status_code == 200

    review_state = owner.get(f"/batches/{batch_id}/review")
    assert review_state.status_code == 200
    reviewed = post_json(
        owner,
        f"/batches/{batch_id}/review",
        {
            "excluded": [],
            "review_token": review_state.json["review_token"],
        },
    )
    assert reviewed.status_code == 200
    review_id = reviewed.json["review_id"]
    shared = post_json(
        owner,
        f"/batches/{batch_id}/share",
        {"review_id": review_id, "item_ids": [item_id]},
    )
    assert shared.status_code == 201
    shared_id = shared.json["copy_ids"][0]

    with app.app_context(), db_session() as db:
        assert db.get(Batch, batch_id).memo == memo
        assert db.get(SourceLog, source_id).raw_bytes == raw
        assert db.get(AnalysisRun, run_id).result == {"stored": "result"}
        assert db.get(NotebookRevision, notebook_id).record == notebook_record
        frozen_review = db.get(BatchReview, review_id).manifest
        frozen_snapshot = db.get(SharedCopy, shared_id).snapshot
        assert frozen_snapshot["batch_memo"] == memo
        assert frozen_snapshot["notebook"]["record"] == {"custom": [1, 2]}
        assert reflection_text not in json.dumps(frozen_review, sort_keys=True)
        assert reflection_text not in json.dumps(frozen_snapshot, sort_keys=True)
        assert "reflection" not in json.dumps(frozen_snapshot, sort_keys=True)

    updated_text = "later reflection must not rewrite shared history"
    updated = post_json(
        owner,
        f"/batches/{batch_id}/reflection",
        {"text": updated_text, "version": 1},
    )
    assert updated.status_code == 200
    assert updated.json["version"] == 2

    shared_response = owner.get(f"/shared/copies/{shared_id}")
    assert shared_response.status_code == 200
    assert shared_response.json == frozen_snapshot
    serialized = json.dumps(shared_response.json, sort_keys=True)
    assert "reflection" not in serialized
    assert reflection_text not in serialized
    assert updated_text not in serialized
    with app.app_context(), db_session() as db:
        assert db.get(BatchReview, review_id).manifest == frozen_review


def test_v11_migration_adds_empty_reflection_store_without_data_rewrite(app):
    owner = app.test_client()
    company_id = create_company(owner, "reflection-migration")
    batch_id = create_batch(app, company_id, memo="migration memo")
    notebook_record = {"notes": "migration notebook"}
    with app.app_context(), write_session() as db:
        notebook = NotebookRevision(
            batch_id=batch_id,
            analyte="Archive",
            record=notebook_record,
        )
        db.add(notebook)
        db.flush()
        notebook_id = notebook.id

    database_path = app.config["DATA_DIR"] / "indexcal.sqlite3"
    app.extensions["indexcal_engine"].dispose()
    with sqlite3.connect(database_path) as raw_db:
        raw_db.execute("DROP TABLE batch_reflections")
        raw_db.execute(
            "UPDATE indexcal_schema_version SET version = 11, applied_at = 'before-v12'"
        )

    restarted = create_app(
        {
            "DATA_DIR": app.config["DATA_DIR"],
            "SECRET_KEY": "reflection-test-key",
            "TESTING": True,
            "SESSION_COOKIE_SECURE": False,
        }
    )
    with restarted.app_context(), db_session() as db:
        assert db.get(Batch, batch_id).memo == "migration memo"
        assert db.get(NotebookRevision, notebook_id).record == notebook_record
        assert db.get(BatchReflection, batch_id) is None
    with sqlite3.connect(database_path) as raw_db:
        assert raw_db.execute(
            "SELECT version FROM indexcal_schema_version"
        ).fetchone() == (12,)
        assert raw_db.execute(
            "SELECT COUNT(*) FROM batch_reflections"
        ).fetchone() == (0,)
