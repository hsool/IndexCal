import copy
import csv
import hashlib
import html
import io
import math
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from indexcal import create_app
from indexcal.db import write_session
from indexcal.models import (
    AnalysisRun,
    Batch,
    BatchItem,
    BatchManifestSlot,
    BatchSlotAttempt,
    CompanyBasisState,
    SourceLog,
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
    return re.search(
        rb'name="csrf_token" value="([^"]+)"', client.get("/").data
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
            f"2026-12-08,17:{minute:02d}:{clock_second:02d},1,"
            f"{value:.8f},{value:.8f}"
        )
    return ("\n".join(rows) + "\n").encode()


def notebook():
    return {
        "analyte": "IL-6",
        "profile_id": None,
        "record": {
            "sample": "",
            "sample_type": "analysis workspace",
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


def accept_batch(client, company_id, request_key, entries, *, unit="ng/mL"):
    selected = notebook()
    slots = []
    for index, entry in enumerate(entries):
        slots.append(
            {
                "slot_key": f"slot-{request_key}-{index}",
                "filename": entry["filename"],
                "size": len(entry["raw"]),
                "sha256": hashlib.sha256(entry["raw"]).hexdigest(),
                "concentration": entry["concentration"],
                "unit": unit,
            }
        )
    response = post_json(
        client,
        f"/companies/{company_id}/batch-manifests",
        {
            "request_key": request_key,
            "analyte": selected["analyte"],
            "memo": "analysis memo",
            "notebook": selected,
            "slots": slots,
        },
    )
    assert response.status_code == 201
    return response.json


def fill_slot(client, batch_id, slot, raw):
    return post_form(
        client,
        f"/batches/{batch_id}/manifest/slots/fill",
        {
            "slot_key": slot["slot_key"],
            "attempt_id": str(slot["current_attempt_id"]),
            "file": (io.BytesIO(raw), slot["filename"]),
        },
    )


def export_form(client, batch_id, company_id, item_ids, format_name):
    fields = {
        "company_id": str(company_id),
        "format": format_name,
        "view": "raw",
        "item_ids": [str(item_id) for item_id in item_ids],
    }
    return post_form(
        client,
        f"/exports?analysis_batch_id={batch_id}",
        fields,
    )


def export_link(body, label):
    match = re.search(
        rf'href="([^"]+)"[^>]*>{re.escape(label)}</a>',
        body,
    )
    assert match is not None
    return html.unescape(match.group(1))


def add_legacy_result(app, company_id, template_run_id, concentration):
    with app.app_context(), write_session() as db:
        template_run = db.get(AnalysisRun, template_run_id)
        template_source = db.get(SourceLog, template_run.source_id)
        batch = Batch(
            company_id=company_id,
            memo="legacy memo",
            visibility="public",
        )
        db.add(batch)
        db.flush()
        source = SourceLog(
            company_id=company_id,
            batch_id=batch.id,
            filename="LOG_23003560002_CH1_20261208_172459.csv",
            serial=template_source.serial,
            channel=template_source.channel,
            raw_bytes=template_source.raw_bytes,
            sha256=template_source.sha256,
            observed_start=template_source.observed_start,
            observed_end=template_source.observed_end,
            concentration=concentration,
            profile_id=template_source.profile_id,
        )
        db.add(source)
        db.flush()
        run = AnalysisRun(
            source_id=source.id,
            company_id=company_id,
            parent_id=None,
            profile_id=template_run.profile_id,
            profile_name=template_run.profile_name,
            alpha=template_run.alpha,
            alpha_mode=template_run.alpha_mode,
            revision_id=template_run.revision_id,
            concentration=concentration,
            version=template_run.version,
            repairs=copy.deepcopy(template_run.repairs),
            result=copy.deepcopy(template_run.result),
            status=template_run.status,
            error=template_run.error,
        )
        db.add(run)
        db.flush()
        item = BatchItem(
            batch_id=batch.id,
            filename=source.filename,
            source_id=source.id,
            run_id=run.id,
            status=run.status,
            error=run.error,
        )
        db.add(item)
        db.flush()
        return batch.id, item.id, run.id


def exported_rows(response, format_name):
    if format_name == "csv":
        return list(
            csv.DictReader(
                io.StringIO(response.data.decode("utf-8-sig"))
            )
        )
    values = list(
        load_workbook(
            io.BytesIO(response.data), read_only=True
        )["Results"].values
    )
    return [dict(zip(values[0], row)) for row in values[1:]]


def assert_head_parity(client, url, get_response):
    head_response = client.head(url)
    assert head_response.status_code == get_response.status_code
    for header in (
        "Content-Type",
        "Content-Disposition",
        "Content-Length",
        "Cache-Control",
    ):
        assert head_response.headers.get(header) == get_response.headers.get(header)
    assert head_response.data == b""
    return head_response


def assert_unit_measurement(rows, run_id, concentration, unit):
    row = next(row for row in rows if str(row["run_id"]) == str(run_id))
    assert "concentration_pg_ml" not in row
    assert float(row["concentration"]) == pytest.approx(concentration)
    assert row["concentration_unit"] == unit
    return row


def test_analysis_export_detail_and_stored_curve_provenance(app):
    client = app.test_client()
    company_id = create_company(client, "analysis-contract")
    raw = analysis_log()
    first = accept_batch(
        client,
        company_id,
        "analysis-one",
        [
            {"filename": FILENAME, "raw": raw, "concentration": 4.5},
            {
                "filename": "LOG_23003560002_CH1_20261208_172501.csv",
                "raw": raw,
                "concentration": 0,
            },
        ],
    )
    filled = fill_slot(client, first["batch_id"], first["slots"][0], raw)
    assert filled.status_code == 201
    run_id = filled.json["result"]["run_id"]
    item_ids = [slot["batch_item_id"] for slot in first["slots"]]

    second = accept_batch(
        client,
        company_id,
        "analysis-two",
        [
            {
                "filename": "LOG_23003560002_CH1_20261208_172502.csv",
                "raw": raw,
                "concentration": 99,
            }
        ],
    )
    other_item_id = second["slots"][0]["batch_item_id"]

    with app.app_context(), write_session() as db:
        db.get(CompanyBasisState, company_id).comparison_ready = 0
    blocked = export_form(
        client, first["batch_id"], company_id, item_ids, "csv"
    )
    assert blocked.status_code == 409

    with app.app_context(), write_session() as db:
        state = db.get(CompanyBasisState, company_id)
        state.comparison_ready = 1
        run = db.get(AnalysisRun, run_id)
        run.alpha = 1.2
        run.alpha_mode = "manual"
        run.concentration = 777
        stored_curves = copy.deepcopy(run.result["curves"])

    batch_csv_url = (
        f"/exports?analysis_batch_id={first['batch_id']}"
        "&format=csv&view=raw"
    )
    csv_response = client.get(batch_csv_url)
    assert csv_response.status_code == 200
    csv_rows = list(
        csv.DictReader(io.StringIO(csv_response.data.decode("utf-8-sig")))
    )
    assert "concentration_pg_ml" not in csv_rows[0]
    by_filename = {row["filename"]: row for row in csv_rows}
    assert float(by_filename[FILENAME]["concentration"]) == pytest.approx(4.5)
    assert by_filename[FILENAME]["concentration_unit"] == "ng/mL"
    pending = by_filename["LOG_23003560002_CH1_20261208_172501.csv"]
    assert float(pending["concentration"]) == 0
    assert pending["concentration_unit"] == "ng/mL"
    assert pending["run_id"] == ""

    xlsx_response = client.get(
        f"/exports?analysis_batch_id={first['batch_id']}"
        "&format=xlsx&view=raw"
    )
    assert xlsx_response.status_code == 200
    workbook = load_workbook(io.BytesIO(xlsx_response.data), read_only=True)
    values = list(workbook["Results"].values)
    xlsx_rows = [dict(zip(values[0], row)) for row in values[1:]]
    by_filename = {row["filename"]: row for row in xlsx_rows}
    assert by_filename[FILENAME]["concentration"] == pytest.approx(4.5)
    assert by_filename[FILENAME]["concentration_unit"] == "ng/mL"
    pending = by_filename["LOG_23003560002_CH1_20261208_172501.csv"]
    assert pending["concentration"] == 0
    assert pending["concentration_unit"] == "ng/mL"

    mixed = export_form(
        client,
        first["batch_id"],
        company_id,
        [item_ids[0], other_item_id],
        "csv",
    )
    assert mixed.status_code == 400
    assert export_form(client, first["batch_id"], company_id, [], "csv").status_code == 400

    legacy = client.get(
        f"/exports?batch_id={first['batch_id']}&format=csv&view=raw"
    )
    general_batch_row = next(
        csv.DictReader(io.StringIO(legacy.data.decode("utf-8-sig")))
    )
    assert "concentration_pg_ml" not in general_batch_row
    assert float(general_batch_row["concentration"]) == pytest.approx(4.5)
    assert general_batch_row["concentration_unit"] == "ng/mL"
    historical_run = client.get(
        f"/exports?run_id={run_id}&format=csv&view=raw"
    )
    assert historical_run.status_code == 200
    historical_row = next(
        csv.DictReader(io.StringIO(historical_run.data.decode("utf-8-sig")))
    )
    assert "concentration_pg_ml" not in historical_row
    assert float(historical_row["concentration"]) == pytest.approx(4.5)
    assert historical_row["concentration_unit"] == "ng/mL"

    focused = client.get(f"/runs/{run_id}/focus?view=raw")
    assert focused.status_code == 200
    assert focused.json["alpha"] == pytest.approx(1)
    assert focused.json["stored_alpha"] == pytest.approx(1.2)
    assert focused.json["stored_curves"] == stored_curves

    detail = client.get(f"/runs/{run_id}?view=raw")
    assert detail.status_code == 200
    body = detail.get_data(as_text=True)
    assert "당시 농도 4.5 ng/mL" in body
    assert "당시 분석 입력: 4.5 ng/mL" in body
    assert 'id="plot-alpha">1.2</script>' in body

    csv_link = export_link(body, "결과 CSV")
    xlsx_link = export_link(body, "Excel")
    for link in (csv_link, xlsx_link):
        query = parse_qs(urlsplit(link).query)
        assert query["analysis_run_id"] == [str(run_id)]
        assert "run_id" not in query

    linked_csv = client.get(csv_link)
    assert linked_csv.status_code == 200
    linked_csv_rows = list(
        csv.DictReader(io.StringIO(linked_csv.data.decode("utf-8-sig")))
    )
    assert len(linked_csv_rows) == 1
    assert linked_csv_rows[0]["run_id"] == str(run_id)
    assert float(linked_csv_rows[0]["concentration"]) == pytest.approx(4.5)
    assert linked_csv_rows[0]["concentration_unit"] == "ng/mL"

    linked_xlsx = client.get(xlsx_link)
    assert linked_xlsx.status_code == 200
    linked_values = list(
        load_workbook(
            io.BytesIO(linked_xlsx.data), read_only=True
        )["Results"].values
    )
    linked_row = dict(zip(linked_values[0], linked_values[1]))
    assert linked_row["run_id"] == run_id
    assert linked_row["concentration"] == pytest.approx(4.5)
    assert linked_row["concentration_unit"] == "ng/mL"

    with app.app_context(), write_session() as db:
        slot = db.scalar(
            select(BatchManifestSlot).where(
                BatchManifestSlot.batch_id == first["batch_id"],
                BatchManifestSlot.batch_item_id == item_ids[0],
            )
        )
        slot.concentration_unit = "ng/\ufffeL"
    xml_safe = client.get(xlsx_link)
    assert xml_safe.status_code == 200
    xml_values = list(
        load_workbook(
            io.BytesIO(xml_safe.data), read_only=True
        )["Results"].values
    )
    xml_row = dict(zip(xml_values[0], xml_values[1]))
    assert xml_row["run_id"] == run_id
    assert xml_row["concentration_unit"] == r"ng/\ufffeL"

    with app.app_context(), write_session() as db:
        slot = db.scalar(
            select(BatchManifestSlot).where(
                BatchManifestSlot.batch_id == first["batch_id"],
                BatchManifestSlot.batch_item_id == item_ids[0],
            )
        )
        slot.concentration_unit = "ng/mL"
        run = db.get(AnalysisRun, run_id)
        incomplete = copy.deepcopy(run.result)
        incomplete.pop("raw_delta_t50")
        run.result = incomplete
    unavailable_projection = client.get(f"/runs/{run_id}?view=raw")
    assert unavailable_projection.status_code == 200
    unavailable_body = unavailable_projection.get_data(as_text=True)
    assert "미보정 기준값을 계산할 수 없습니다." in unavailable_body
    assert 'id="plot-data"' in unavailable_body
    assert 'id="plot-alpha">1.2</script>' in unavailable_body
    with app.app_context(), write_session() as db:
        db.get(Batch, first['batch_id']).visibility = 'hidden'
    assert app.test_client().get(csv_link).status_code == 404


def test_export_selectors_preserve_authoritative_units_and_head_parity(app):
    client = app.test_client()
    company_id = create_company(client, "export-selector-contract")
    raw = analysis_log()
    accepted = accept_batch(
        client,
        company_id,
        "export-selector-manifest",
        [{"filename": FILENAME, "raw": raw, "concentration": 4.5}],
    )
    filled = fill_slot(
        client,
        accepted["batch_id"],
        accepted["slots"][0],
        raw,
    )
    assert filled.status_code == 201
    manifest_run_id = filled.json["result"]["run_id"]
    manifest_item_id = accepted["slots"][0]["batch_item_id"]

    with app.app_context(), write_session() as db:
        db.get(CompanyBasisState, company_id).comparison_ready = 1
        db.get(AnalysisRun, manifest_run_id).concentration = 777

    legacy_batch_id, legacy_item_id, legacy_run_id = add_legacy_result(
        app,
        company_id,
        manifest_run_id,
        12.5,
    )

    manifest_get_selectors = (
        f"analysis_batch_id={accepted['batch_id']}",
        f"analysis_run_id={manifest_run_id}",
        f"batch_id={accepted['batch_id']}",
        f"run_id={manifest_run_id}",
        f"company_id={company_id}",
    )
    pure_legacy_get_selectors = (
        f"batch_id={legacy_batch_id}",
        f"run_id={legacy_run_id}",
    )
    for format_name in ("csv", "xlsx"):
        for selector in manifest_get_selectors:
            url = f"/exports?{selector}&format={format_name}&view=raw"
            response = client.get(url)
            assert response.status_code == 200
            assert_head_parity(client, url, response)
            rows = exported_rows(response, format_name)
            assert_unit_measurement(
                rows,
                manifest_run_id,
                4.5,
                "ng/mL",
            )
            assert all(
                float(row["concentration"]) != 777
                for row in rows
                if row["concentration"] not in (None, "")
            )
            if selector.startswith("company_id="):
                assert_unit_measurement(
                    rows,
                    legacy_run_id,
                    12.5,
                    "pg/mL",
                )

        for selector in pure_legacy_get_selectors:
            url = f"/exports?{selector}&format={format_name}&view=raw"
            response = client.get(url)
            assert response.status_code == 200
            assert_head_parity(client, url, response)
            rows = exported_rows(response, format_name)
            row = next(
                row
                for row in rows
                if str(row["run_id"]) == str(legacy_run_id)
            )
            assert "concentration_unit" not in row
            assert float(row["concentration_pg_ml"]) == pytest.approx(12.5)

    selected_exports = (
        (
            f"/exports?analysis_batch_id={accepted['batch_id']}",
            {"company_id": str(company_id), "item_ids": [str(manifest_item_id)]},
            (manifest_run_id,),
            True,
        ),
        (
            "/exports",
            {"company_id": str(company_id), "item_ids": [str(manifest_item_id)]},
            (manifest_run_id,),
            True,
        ),
        (
            "/exports",
            {"company_id": str(company_id), "run_ids": [str(manifest_run_id)]},
            (manifest_run_id,),
            True,
        ),
        (
            "/exports",
            {
                "company_id": str(company_id),
                "item_ids": [str(manifest_item_id), str(legacy_item_id)],
            },
            (manifest_run_id, legacy_run_id),
            True,
        ),
        (
            "/exports",
            {
                "company_id": str(company_id),
                "run_ids": [str(manifest_run_id), str(legacy_run_id)],
            },
            (manifest_run_id, legacy_run_id),
            True,
        ),
        (
            "/exports",
            {"company_id": str(company_id), "item_ids": [str(legacy_item_id)]},
            (legacy_run_id,),
            False,
        ),
        (
            "/exports",
            {"company_id": str(company_id), "run_ids": [str(legacy_run_id)]},
            (legacy_run_id,),
            False,
        ),
    )
    for format_name in ("csv", "xlsx"):
        for path, fields, expected_run_ids, unit_aware in selected_exports:
            response = post_form(
                client,
                path,
                {**fields, "format": format_name, "view": "raw"},
            )
            assert response.status_code == 200
            rows = exported_rows(response, format_name)
            assert {
                str(row["run_id"]) for row in rows
            } == {str(run_id) for run_id in expected_run_ids}
            if unit_aware:
                if manifest_run_id in expected_run_ids:
                    assert_unit_measurement(
                        rows,
                        manifest_run_id,
                        4.5,
                        "ng/mL",
                    )
                if legacy_run_id in expected_run_ids:
                    assert_unit_measurement(
                        rows,
                        legacy_run_id,
                        12.5,
                        "pg/mL",
                    )
                assert all(
                    float(row["concentration"]) != 777
                    for row in rows
                )
            else:
                assert "concentration_unit" not in rows[0]
                assert float(rows[0]["concentration_pg_ml"]) == pytest.approx(12.5)

    invalid_url = (
        f"/exports?batch_id={accepted['batch_id']}"
        f"&run_id={manifest_run_id}&format=csv"
    )
    invalid_get = client.get(invalid_url)
    assert invalid_get.status_code == 400
    assert_head_parity(client, invalid_url, invalid_get)

    with app.app_context(), write_session() as db:
        attempt = db.scalar(
            select(BatchSlotAttempt).where(
                BatchSlotAttempt.run_id == manifest_run_id
            )
        )
        attempt.run_id = None
    missing_link_url = f"/exports?run_id={manifest_run_id}&format=csv"
    missing_link = client.get(missing_link_url)
    assert missing_link.status_code == 409
    assert_head_parity(client, missing_link_url, missing_link)
    missing_selected = post_form(
        client,
        "/exports",
        {
            "company_id": str(company_id),
            "run_ids": [str(manifest_run_id)],
        },
    )
    assert missing_selected.status_code == 409

    with app.app_context(), write_session() as db:
        attempt = db.scalar(
            select(BatchSlotAttempt).where(
                BatchSlotAttempt.source_id
                == db.get(AnalysisRun, manifest_run_id).source_id
            )
        )
        attempt.run_id = manifest_run_id
        db.get(Batch, accepted["batch_id"]).visibility = "hidden"

    unauthorized = app.test_client()
    private_urls = (
        f"/exports?analysis_batch_id={accepted['batch_id']}&format=csv",
        f"/exports?analysis_run_id={manifest_run_id}&format=csv",
        f"/exports?batch_id={accepted['batch_id']}&format=csv",
        f"/exports?run_id={manifest_run_id}&format=csv",
    )
    for url in private_urls:
        response = unauthorized.get(url)
        assert response.status_code == 404
        assert_head_parity(unauthorized, url, response)
    assert post_form(
        unauthorized,
        "/exports",
        {
            "company_id": str(company_id),
            "item_ids": [str(manifest_item_id)],
        },
    ).status_code == 404


def test_full_analysis_batch_export_uses_compact_authorized_get(app):
    client = app.test_client()
    company_id = create_company(client, "analysis-large-export")
    raw = b"x"
    accepted = accept_batch(
        client,
        company_id,
        "large-batch",
        [
            {
                "filename": f"LOG_{index + 1:011d}_CH1_20261208_172500.csv",
                "raw": raw,
                "concentration": index,
            }
            for index in range(500)
        ],
    )
    with app.app_context(), write_session() as db:
        db.get(CompanyBasisState, company_id).comparison_ready = 1
        db.get(Batch, accepted['batch_id']).visibility = 'hidden'

    page = client.get(f"/batches/{accepted['batch_id']}")
    assert page.status_code == 200
    link = export_link(page.get_data(as_text=True), "전체 CSV")
    query = parse_qs(urlsplit(link).query)
    assert query == {
        "analysis_batch_id": [str(accepted["batch_id"])],
        "format": ["csv"],
        "view": ["raw"],
    }
    assert len(link.encode("utf-8")) < 200
    assert client.get(f"{link}&item_ids=1").status_code == 400

    exported = client.get(link)
    assert exported.status_code == 200
    rows = list(
        csv.DictReader(io.StringIO(exported.data.decode("utf-8-sig")))
    )
    assert len(rows) == 500
    assert rows[0]["concentration_unit"] == "ng/mL"

    unauthorized = app.test_client()
    assert unauthorized.get(link).status_code == 404


def test_legacy_memo_transport_requires_both_versions(app):
    client = app.test_client()
    company_id = create_company(client, "memo-version-contract")
    raw = analysis_log()
    accepted = accept_batch(
        client,
        company_id,
        "memo-batch",
        [{"filename": FILENAME, "raw": raw, "concentration": 0}],
    )
    batch_id = accepted["batch_id"]
    url = f"/batches/{batch_id}"
    before = client.get(f"{url}/notebook").json

    blind = post_form(client, f"{url}/memo", {"memo": "blind overwrite"})
    assert blind.status_code == 400
    assert client.get(f"{url}/notebook").json["memo"] == before["memo"]

    versioned = {
        "memo": "versioned memo",
        "notebook_version": (
            "" if before["notebook_version"] is None else str(before["notebook_version"])
        ),
        "memo_version": before["memo_version"],
    }
    saved = post_form(client, f"{url}/memo", versioned)
    assert saved.status_code == 200
    assert saved.json["memo"] == "versioned memo"

    stale = post_form(client, f"{url}/memo", {**versioned, "memo": "stale memo"})
    assert stale.status_code == 409
    current = client.get(f"{url}/notebook").json
    assert current["memo"] == "versioned memo"
    assert current["notebook_version"] == saved.json["notebook_version"]
    assert current["memo_version"] == saved.json["memo_version"]
