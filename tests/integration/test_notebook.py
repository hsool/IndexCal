import json
import re
import sqlite3

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from werkzeug.datastructures import MultiDict

from indexcal import create_app
from indexcal.db import db_session, write_session
from indexcal.models import Batch, NotebookProfile, NotebookRevision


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


def create_batch(client, company_id, **data):
    response = post_form(client, f"/companies/{company_id}/batches", data)
    assert response.status_code == 201
    return response.json["batch_id"]


def test_migration_merges_latest_notes_once_and_keeps_source_revisions(app):
    client = app.test_client()
    company = create_company(client, 'memo-migration')
    inputs = [('', None, ''), (' only batch ', None, ' only batch '),
              ('', '', ''), ('existing', '', 'existing'), ('\t', '\r', '\r\n\n\t'),
              ('', 'note\r\n', 'note\r\n'), ('same', 'same', 'same'),
              ('B\r', 'N\r\n ', 'N\r\n \n\nB\r'), ('b' * 4000, '𐀀' * 4000, '𐀀' * 4000 + '\n\n' + 'b' * 4000)]
    expected = {}
    legacy_revisions = []
    for memo, notes, merged in inputs:
        batch = create_batch(client, company, memo_json=json.dumps(memo))
        expected[batch] = merged
        if notes is not None:
            for note in ('not the latest note', notes):
                legacy_revisions.append(NotebookRevision(batch_id=batch, analyte='Archive', record={'notes': note}))
    with app.app_context(), write_session() as db:
        db.add_all(legacy_revisions)
    path = app.config['DATA_DIR'] / 'indexcal.sqlite3'
    app.extensions['indexcal_engine'].dispose()
    with sqlite3.connect(path) as db:
        db.execute('UPDATE indexcal_schema_version SET version=7')
        originals = db.execute('SELECT id, record FROM notebook_revisions ORDER BY id').fetchall()
        old_memos = db.execute('SELECT id, memo FROM batches ORDER BY id').fetchall()
        db.execute(f'''CREATE TRIGGER abort_memo_migration BEFORE UPDATE OF memo ON batches
            WHEN NEW.id = {batch} BEGIN SELECT RAISE(ABORT, 'synthetic migration failure'); END''')
    with pytest.raises(IntegrityError, match='synthetic migration failure'):
        create_app(app.config)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT version FROM indexcal_schema_version').fetchone() == (7,)
        assert db.execute('SELECT id, memo FROM batches ORDER BY id').fetchall() == old_memos
        db.execute('DROP TRIGGER abort_memo_migration')
    for _ in range(2):
        restarted = create_app(app.config)
        restarted.extensions['indexcal_engine'].dispose()
        with sqlite3.connect(path) as db:
            assert db.execute('SELECT version FROM indexcal_schema_version').fetchone() == (8,)
            assert dict(db.execute('SELECT id, memo FROM batches')) == expected
            assert db.execute('SELECT id, record FROM notebook_revisions ORDER BY id').fetchall() == originals


def test_single_memo_transport_write_permissions_and_atomic_save(app):
    client = app.test_client()
    company = create_company(client, 'unified-memo')
    text = '𐀀' * 4000 + '\n\n' + 'x' * 4000
    create_url = f'/companies/{company}/batches'
    assert post_form(client, create_url, {'memo_json': '[]'}).status_code == 400
    assert post_form(client, create_url, {'memo': 'old field'}).status_code == 400
    duplicate = MultiDict([('csrf_token', csrf_token(client)), ('memo_json', '"first"'), ('memo_json', '"second"')])
    assert client.post(create_url, data=duplicate).status_code == 400
    batch = create_batch(client, company, memo_json=json.dumps(text, ensure_ascii=False))
    assert batch == 1
    url = f'/batches/{batch}/notebook'
    assert client.get(url).json['memo'] == text
    visitor = app.test_client()
    assert visitor.get(url+'?view=summary').status_code == 200
    assert post_json(visitor, url, {'memo': 'unauthorized'}).status_code == 403
    assert client.post(url, json={'memo': 'no csrf'}).status_code == 400
    assert post_json(client, url, {'memo': 'do not save', 'analyte': '', 'profile_id': None, 'record': {}}).status_code == 400
    assert client.get(url).json['memo'] == text
    created = post_json(client, url, {'memo': 'current', 'analyte': 'Archive', 'profile_id': None,
                                     'record': {'sample_id': '0001', 'sample_lot': '02'}})
    assert created.status_code == 200
    revision = created.json['id']
    assert 'ID: 0001' in client.get(url+'?view=summary').get_data(as_text=True)
    assert post_json(client, url, {'memo': ''}).json['id'] == revision
    assert client.get(url).json['memo'] == ''
    assert post_form(client, f'/batches/{batch}/visibility', {'visibility': 'hidden'}).status_code == 302
    assert visitor.get(url+'?view=summary').status_code == 404


def test_existing_long_memo_is_editable_without_raising_the_standard_limit(app):
    client = app.test_client()
    company = create_company(client, 'long-memo')
    batch = create_batch(client, company)
    url = f'/batches/{batch}/notebook'
    long_memo = '𐀀' * 8100
    with app.app_context(), write_session() as db:
        db.get(Batch, batch).memo = long_memo
    assert client.get(url).json['memo_limit'] == len(long_memo)
    edited = long_memo[:-1] + 'x'
    assert post_json(client, url, {'memo': edited}).json['memo'] == edited
    assert post_json(client, url, {'memo': long_memo + 'x'}).status_code == 400
    assert post_json(client, url, {'memo': 'a\x00b'}).status_code == 400
    assert post_json(client, url, {'memo': ''}).json['memo_limit'] == 8002
    assert post_json(client, url, {'memo': long_memo}).status_code == 400


def test_new_notebook_writes_do_not_copy_the_retired_free_memo(app):
    client = app.test_client()
    company = create_company(client, 'retired-notes')
    batches = [create_batch(client, company, memo_json=json.dumps('the migrated memo')) for _ in range(2)]
    nested = {'wells': [{'well': '7', 'notes': 'archived well'}], 'steps': [{'well': '7', 'notes': 'past step'}]}
    historical = {'sample': 'historic sample', 'notes': 'retired free text', **nested}
    with app.app_context(), write_session() as db:
        profile = NotebookProfile(company_id=company, analyte='Archive', name='Legacy profile', revision=1, record=historical)
        db.add(profile)
        db.flush()
        profile_id = profile.id
        originals = [NotebookRevision(batch_id=batch, analyte='Archive', profile_id=profile_id, record=historical)
                     for batch in batches]
        db.add_all(originals)
        db.flush()
        revision_ids = [revision.id for revision in originals]

    scoped = f'/companies/{company}/notebook'
    choices = client.get(scoped + '?analyte=Archive').json
    assert choices['recent'] == {**historical, 'notes': ''}
    assert choices['profiles'][0]['record'] == {**historical, 'notes': ''}
    assert post_json(client, scoped + '/profiles', {'analyte': 'Archive', 'name': 'Rejected', 'record': historical}).status_code == 400
    urls = [f'/batches/{batch}/notebook' for batch in batches]
    for url, revision_id in zip(urls, revision_ids, strict=True):
        cleared = post_json(client, url, {'memo': ''})
        assert (cleared.json['id'], cleared.json['record'], cleared.json['memo']) == (revision_id, historical, '')
    submission = {'analyte': 'Archive', 'profile_id': profile_id, 'record': historical}
    rejected = post_json(client, urls[0], {**submission, 'memo': 'must not persist'})
    assert rejected.status_code == 400 and 'retired' in rejected.json['error']
    edited = post_json(client, urls[0], {**submission, 'record': {**historical, 'notes': '', 'sample_id': '0007'}})
    assert edited.status_code == 200 and edited.json['memo'] == ''
    assert edited.json['record']['notes'] == '' and edited.json['record']['sample_id'] == '0007'
    assert edited.json['record']['wells'][0]['notes'] == 'archived well'

    classified = post_json(client, scoped + '/classify', {'batch_ids': [batches[1]], 'analyte': 'Other archive'})
    assert classified.status_code == 200
    assert client.get(urls[1]).json['record'] == {**historical, 'notes': ''}
    assert client.get(urls[1]).json['memo'] == ''
    with app.app_context(), db_session() as db:
        assert all(db.get(NotebookRevision, ident).record == historical for ident in revision_ids)
        assert db.get(NotebookProfile, profile_id).record == historical


def notebook_payload(sample, *, analyte="cTnI", profile_id=None):
    return {
        "analyte": analyte,
        "profile_id": profile_id,
        "record": {
            "sample": sample,
            "detector": "archived detector label",
            "detector_concentration": None,
            "detector_unit": "µg/mL",
            "notes": "",
            "program": "recorded program name",
            "wells": [
                {
                    "well": "tip",
                    "content": "stored tip",
                    "volume": None,
                    "unit": "",
                    "notes": "",
                    "mix_speed": 0,
                    "mix_count": 0,
                },
                {
                    "well": "1",
                    "content": "archived content",
                    "volume": 12.5,
                    "unit": "µL",
                    "notes": "",
                    "mix_speed": 50,
                    "mix_count": 2,
                },
            ],
            "steps": [
                {"well": "1", "notes": "first observation"},
                {"well": "tip", "notes": "return"},
                {"well": "1", "notes": "revisited"},
            ],
        },
    }


def test_profiles_are_immutable_and_recent_is_latest_batch_snapshot(app):
    client = app.test_client()
    company_id = create_company(client, "notebook-history")
    first_batch = create_batch(client, company_id)
    second_batch = create_batch(client, company_id)

    empty = client.get(f"/batches/{first_batch}/notebook")
    assert empty.status_code == 200
    assert empty.json == {
        "id": None,
        "analyte": None,
        "profile_id": None,
        "record": {},
        "memo": "",
        "memo_limit": 8002,
    }

    first_profile = post_json(
        client,
        f"/companies/{company_id}/notebook/profiles",
        {
            "analyte": "cTnI",
            "name": "baseline",
            "record": notebook_payload("profile-v1")["record"],
        },
    )
    assert first_profile.status_code == 200
    assert first_profile.json["revision"] == 1
    first_profile_id = first_profile.json["id"]

    attached = notebook_payload("first-batch", profile_id=first_profile_id)
    assert post_json(
        client, f"/batches/{first_batch}/notebook", attached
    ).status_code == 200
    assert post_json(
        client,
        f"/batches/{second_batch}/notebook",
        notebook_payload("second-batch"),
    ).status_code == 200

    second_profile = post_json(
        client,
        f"/companies/{company_id}/notebook/profiles",
        {
            "analyte": "cTnI",
            "name": "baseline",
            "record": notebook_payload("profile-v2")["record"],
        },
    )
    assert second_profile.status_code == 200
    assert second_profile.json["revision"] == 2
    assert second_profile.json["id"] != first_profile_id

    edited = notebook_payload("first-batch-edited", profile_id=first_profile_id)
    edited_response = post_json(
        client, f"/batches/{first_batch}/notebook", edited
    )
    assert edited_response.status_code == 200
    assert edited_response.json["record"]["sample"] == "first-batch-edited"

    company_notebook = client.get(
        f"/companies/{company_id}/notebook?analyte=cTnI"
    )
    assert company_notebook.status_code == 200
    assert company_notebook.json["recent"]["sample"] == "first-batch-edited"
    assert company_notebook.json["profiles"] == [second_profile.json]

    stored = client.get(f"/batches/{first_batch}/notebook").json
    assert stored["profile_id"] == first_profile_id
    assert stored["record"]["sample"] == "first-batch-edited"
    with app.app_context(), db_session() as db:
        old_profile = db.get(NotebookProfile, first_profile_id)
        assert old_profile.revision == 1
        assert old_profile.record["sample"] == "profile-v1"

    assert post_json(client, f"/companies/{company_id}/notebook/classify", {
        "batch_ids": [first_batch], "analyte": "other",
    }).status_code == 200
    assert client.get(f"/companies/{company_id}/notebook?analyte=cTnI").json["recent"]["sample"] == "second-batch"


def test_notebook_scope_authorization_and_deleted_visibility(app):
    owner = app.test_client()
    other_owner = app.test_client()
    visitor = app.test_client()
    company_id = create_company(owner, "notebook-owner")
    other_company_id = create_company(other_owner, "notebook-other")
    batch_id = create_batch(owner, company_id)
    other_batch_id = create_batch(other_owner, other_company_id)

    other_profile = post_json(
        other_owner,
        f"/companies/{other_company_id}/notebook/profiles",
        {
            "analyte": "cTnI",
            "name": "other profile",
            "record": {},
        },
    ).json
    cross_company = notebook_payload(
        "cross-company", profile_id=other_profile["id"]
    )
    assert post_json(
        owner, f"/batches/{batch_id}/notebook", cross_company
    ).status_code == 400
    assert post_json(
        visitor,
        f"/batches/{batch_id}/notebook",
        notebook_payload("unauthorized"),
    ).status_code == 403
    assert post_json(
        visitor,
        f"/companies/{company_id}/notebook/profiles",
        {"analyte": "cTnI", "name": "unauthorized", "record": {}},
    ).status_code == 403
    assert post_json(
        visitor,
        f"/companies/{company_id}/notebook/classify",
        {"batch_ids": [batch_id], "analyte": "cTnI"},
    ).status_code == 403

    saved = post_json(
        owner, f"/batches/{batch_id}/notebook", notebook_payload("visible")
    )
    assert saved.status_code == 200
    assert visitor.get(f"/batches/{batch_id}/notebook").status_code == 200
    assert visitor.get(
        f"/companies/{company_id}/notebook?analyte=cTnI"
    ).json["recent"]["sample"] == "visible"
    assert visitor.get(
        f"/companies/{other_company_id}/notebook?analyte=cTnI"
    ).json["recent"] is None

    hidden = post_form(
        owner, f"/batches/{batch_id}/visibility", {"visibility": "hidden"}
    )
    assert hidden.status_code == 302
    assert visitor.get(f"/batches/{batch_id}/notebook").status_code == 404
    assert visitor.get(
        f"/companies/{company_id}/notebook?analyte=cTnI"
    ).json["recent"] is None
    assert owner.get(f"/batches/{batch_id}/notebook").status_code == 200
    assert owner.get(
        f"/companies/{company_id}/notebook?analyte=cTnI"
    ).json["recent"]["sample"] == "visible"

    deleted = post_form(
        owner, f"/batches/{batch_id}/visibility", {"visibility": "deleted"}
    )
    assert deleted.status_code == 302
    assert owner.get(f"/batches/{batch_id}/notebook").status_code == 404
    assert owner.get(
        f"/companies/{company_id}/notebook?analyte=cTnI"
    ).json["recent"] is None

    atomic = post_json(
        owner,
        f"/companies/{company_id}/notebook/classify",
        {"batch_ids": [batch_id, other_batch_id], "analyte": "Aβ42"},
    )
    assert atomic.status_code == 400


def test_bulk_classification_preserves_records_and_only_matching_profile(app):
    client = app.test_client()
    company_id = create_company(client, "notebook-bulk")
    first_batch = create_batch(client, company_id)
    second_batch = create_batch(client, company_id)
    profile = post_json(
        client,
        f"/companies/{company_id}/notebook/profiles",
        {
            "analyte": "cTnI",
            "name": "cTnI profile",
            "record": {},
        },
    ).json
    assert post_json(
        client,
        f"/batches/{first_batch}/notebook",
        notebook_payload("preserved", profile_id=profile["id"]),
    ).status_code == 200

    same_analyte = post_json(
        client,
        f"/companies/{company_id}/notebook/classify",
        {"batch_ids": [first_batch], "analyte": "cTnI"},
    )
    assert same_analyte.status_code == 200
    assert same_analyte.json["notebooks"][0]["profile_id"] == profile["id"]

    classified = post_json(
        client,
        f"/companies/{company_id}/notebook/classify",
        {"batch_ids": [first_batch, second_batch], "analyte": "Aβ42"},
    )
    assert classified.status_code == 200
    first, second = classified.json["notebooks"]
    assert first["record"]["sample"] == "preserved"
    assert first["profile_id"] is None
    assert second["record"]["sample"] == ""
    assert second["record"]["detector_concentration"] is None
    assert second["profile_id"] is None
    assert client.get(f"/batches/{first_batch}/notebook").json == {**first, 'memo': '', 'memo_limit': 8002}

    with app.app_context(), db_session() as db:
        before = db.scalar(select(func.count(NotebookRevision.id)))
    invalid = post_json(
        client,
        f"/companies/{company_id}/notebook/classify",
        {"batch_ids": [first_batch, 999999], "analyte": "invalid"},
    )
    assert invalid.status_code == 400
    with app.app_context(), db_session() as db:
        assert db.scalar(select(func.count(NotebookRevision.id))) == before


def test_notebook_validation_and_new_batch_snapshot(app):
    client = app.test_client()
    company_id = create_company(client, "notebook-validation")
    initial_count = None
    with app.app_context(), db_session() as db:
        initial_count = db.scalar(select(func.count(Batch.id)))

    payload = notebook_payload("new-batch")
    created = post_form(
        client,
        f"/companies/{company_id}/batches",
        {"memo_json": json.dumps("with notebook"), "notebook": json.dumps(payload)},
    )
    assert created.status_code == 201
    saved = client.get(
        f"/batches/{created.json['batch_id']}/notebook"
    ).json
    assert saved["record"]["sample"] == "new-batch"
    assert saved["record"]["detector_concentration"] is None
    assert saved["record"]["wells"][0]["mix_speed"] == 0
    assert saved["record"]["wells"][0]["mix_count"] == 0
    assert [step["well"] for step in saved["record"]["steps"]] == [
        "1",
        "tip",
        "1",
    ]

    malformed_records = [
        {"unknown": "field"},
        {"wells": [{"well": "1"}, {"well": "1"}]},
        {"wells": [{"well": "9"}]},
        {"wells": [{"well": "1", "mix_speed": 101}]},
        {"wells": [{"well": "1", "mix_count": 1.5}]},
        {"detector_concentration": float("nan")},
        {"notes": "x" * 4001},
        {"steps": [{"well": "1", "extra": True}]},
    ]
    for record in malformed_records:
        malformed = {
            "analyte": "cTnI",
            "profile_id": None,
            "record": record,
        }
        response = post_json(
            client, f"/batches/{created.json['batch_id']}/notebook", malformed
        )
        assert response.status_code == 400
        assert set(response.json) == {"error"}

    malformed_batch = post_form(
        client,
        f"/companies/{company_id}/batches",
        {"notebook": json.dumps({"analyte": "cTnI"})},
    )
    assert malformed_batch.status_code == 400
    invalid_json = post_form(
        client,
        f"/companies/{company_id}/batches",
        {"notebook": "{"},
    )
    assert invalid_json.status_code == 400
    deep = '[' * 1500 + '0' + ']' * 1500
    assert post_form(client, f"/companies/{company_id}/batches", {"notebook": deep}).status_code == 400
    assert client.post(f"/batches/{created.json['batch_id']}/notebook", data=deep,
                       content_type='application/json', headers={'X-CSRFToken': csrf_token(client)}).status_code == 400
    assert post_json(client, f"/companies/{company_id}/notebook/profiles", {
        'analyte': 'cTnI', 'name': chr(0xD800), 'record': {},
    }).status_code == 400
    assert client.get(f"/companies/{2**63}/notebook?analyte=cTnI").status_code == 400
    assert client.get(f"/batches/{2**63}/notebook").status_code == 400
    with app.app_context(), db_session() as db:
        assert db.scalar(select(func.count(Batch.id))) == initial_count + 1
