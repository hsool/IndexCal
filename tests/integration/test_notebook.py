import json
import re

import pytest
from sqlalchemy import func, select

from indexcal import create_app
from indexcal.db import db_session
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


def notebook_payload(sample, *, analyte="cTnI", profile_id=None):
    return {
        "analyte": analyte,
        "profile_id": profile_id,
        "record": {
            "sample": sample,
            "detector": "archived detector label",
            "detector_concentration": None,
            "detector_unit": "µg/mL",
            "notes": "user-entered notes",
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
    assert client.get(f"/batches/{first_batch}/notebook").json == first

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
        {"memo": "with notebook", "notebook": json.dumps(payload)},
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
