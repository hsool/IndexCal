import csv
import hashlib
import io
import json
import re

import pytest
from openpyxl import load_workbook
from sqlalchemy import event

from indexcal import create_app
from indexcal.comparison import build_comparison_workspace
from indexcal.db import write_session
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
    BatchSlotAttempt,
    CompanyBasisState,
    SourceLog,
)


@pytest.fixture
def app(tmp_path):
    return create_app(
        {
            "DATA_DIR": tmp_path,
            "SECRET_KEY": "comparison-workspace-test",
            "SESSION_COOKIE_SECURE": False,
            "TESTING": True,
        }
    )


def _csrf(client):
    response = client.get("/")
    return re.search(
        rb'name="csrf_token" value="([^"]+)"', response.data
    ).group(1).decode()


def _create_company(client, name):
    response = client.post(
        "/companies",
        data={
            "csrf_token": _csrf(client),
            "name": name,
            "password": f"password-{name}",
        },
    )
    assert response.status_code == 302, response.get_data(as_text=True)
    return int(response.location.split("/")[2])


def _current_payload(value):
    return {
        "result": {
            "index_original": value,
            "index_t50": value,
            "index_auc": value,
            "t50_test": value,
            "t50_ref": value,
            "raw_delta_t50": value,
            "net_delta_t50": value,
            "raw_delta_auc": value,
            "net_delta_auc": value,
            "k_diff_percent": value,
            "min_r2": value,
            "peak_test": False,
            "peak_ref": False,
            "warnings": [],
            "fit_test": {"NormRSF": value},
            "fit_ref": {"NormRSF": value},
        },
        "experimental": {
            "index_k_adjusted": value,
            "index_soft_k": value,
            "soft_k_test": value,
            "soft_k_ref": value,
            "soft_min_r2": value,
            "error": None,
        },
        "alpha": 1.25,
        "alpha_mode": "manual",
        "calibration_revision_id": 7,
        "gamma": 0.5,
        "soft_lambda": 0.75,
        "method_version": "comparison-engine",
    }


def _result_key(label):
    return hashlib.sha256(label.encode()).hexdigest()


def _slot_evidence(
    app,
    company_id,
    label,
    *,
    value,
    visibility="public",
    work_status="succeeded",
    historical_value=987.0,
    concentration=42.0,
    concentration_unit="pg/mL",
    filename=None,
):
    with app.app_context(), write_session() as db:
        state = db.get(CompanyBasisState, company_id)
        assert state.comparison_ready == 1
        batch = Batch(
            company_id=company_id,
            memo=f"memo-{label}",
            visibility=visibility,
        )
        db.add(batch)
        db.flush()
        db.add(
            BatchManifest(
                batch_id=batch.id,
                company_id=company_id,
                request_key=f"request-{label}",
                fingerprint=_result_key(f"fingerprint-{label}"),
                basis_id=state.confirmed_basis_id,
                analyte="cTnI",
                initial_memo=f"memo-{label}",
            )
        )
        raw = f"raw-{label}".encode()
        source_filename = filename or f"{label}.csv"
        source = SourceLog(
            company_id=company_id,
            batch_id=batch.id,
            filename=source_filename,
            serial=f"serial-{label}",
            channel="CH1",
            raw_bytes=raw,
            sha256=hashlib.sha256(raw).hexdigest(),
            observed_start="2026-12-16T01:02:03+00:00",
            observed_end="2026-12-16T01:03:03+00:00",
            concentration=concentration,
        )
        db.add(source)
        db.flush()
        run = AnalysisRun(
            source_id=source.id,
            company_id=company_id,
            alpha=9.0,
            alpha_mode="historical",
            concentration=concentration,
            version="historical-engine",
            repairs=[],
            result={"index_original": historical_value},
            status="succeeded",
        )
        db.add(run)
        db.flush()
        item = BatchItem(
            batch_id=batch.id,
            filename=source.filename,
            source_id=source.id,
            run_id=run.id,
            status="succeeded",
        )
        db.add(item)
        db.flush()
        slot = BatchManifestSlot(
            batch_id=batch.id,
            batch_item_id=item.id,
            ordinal=0,
            slot_key=f"slot-{label}",
            filename=source.filename,
            expected_size=len(raw),
            expected_sha256=source.sha256,
            concentration=concentration,
            concentration_unit=concentration_unit,
        )
        db.add(slot)
        db.flush()
        attempt = BatchSlotAttempt(
            slot_id=slot.id,
            generation=1,
            status="succeeded",
            credential_epoch=1,
            grant_expires_at=4_000_000_000.0,
            receive_expires_at=4_000_000_000.0,
            source_id=source.id,
            run_id=run.id,
        )
        db.add(attempt)
        db.flush()
        slot.current_attempt_id = attempt.id
        work = BasisWorkItem(
            company_id=company_id,
            basis_id=state.confirmed_basis_id,
            evidence_kind="slot",
            evidence_id=slot.id,
            representative_generation=1,
            batch_id=batch.id,
            slot_id=slot.id,
            attempt_id=attempt.id,
            batch_item_id=item.id,
            source_id=source.id,
            run_id=run.id,
            analyte="cTnI",
            status=work_status,
            failure_category=(
                "calculation_failed" if work_status == "terminal" else None
            ),
            failure_detail=("private failure" if work_status == "terminal" else None),
            next_eligible_at=0.0,
        )
        db.add(work)
        db.flush()
        if work_status == "succeeded":
            db.add(
                BasisWorkResult(
                    work_item_id=work.id,
                    result_key=_result_key(f"result-{label}-1"),
                    input_version=f"sha256:{source.sha256}",
                    payload=_current_payload(value),
                )
            )
        return {
            "batch_id": batch.id,
            "slot_id": slot.id,
            "attempt_id": attempt.id,
            "work_id": work.id,
            "item_id": item.id,
            "source_id": source.id,
            "run_id": run.id,
            "basis_id": state.confirmed_basis_id,
            "filename": source.filename,
        }


def _legacy_evidence(app, company_id, label, *, value, historical_value):
    with app.app_context(), write_session() as db:
        state = db.get(CompanyBasisState, company_id)
        batch = Batch(
            company_id=company_id,
            memo=f"legacy-{label}",
            visibility="public",
        )
        db.add(batch)
        db.flush()
        raw = f"legacy-{label}".encode()
        source = SourceLog(
            company_id=company_id,
            batch_id=batch.id,
            filename=f"legacy-{label}.csv",
            serial="legacy-serial",
            channel="CH2",
            raw_bytes=raw,
            sha256=hashlib.sha256(raw).hexdigest(),
            observed_start="2026-12-15T01:02:03+00:00",
            observed_end="2026-12-15T01:03:03+00:00",
            concentration=12.0,
        )
        db.add(source)
        db.flush()
        run = AnalysisRun(
            source_id=source.id,
            company_id=company_id,
            alpha=1.0,
            alpha_mode="historical",
            concentration=12.0,
            version="historical-engine",
            repairs=[],
            result={
                "index_original": historical_value,
                "warnings": [],
            },
            status="succeeded",
        )
        db.add(run)
        db.flush()
        db.add(
            BatchItem(
                batch_id=batch.id,
                filename=source.filename,
                source_id=source.id,
                run_id=run.id,
                status="succeeded",
            )
        )
        work = BasisWorkItem(
            company_id=company_id,
            basis_id=state.confirmed_basis_id,
            evidence_kind="run",
            evidence_id=run.id,
            representative_generation=0,
            batch_id=batch.id,
            source_id=source.id,
            run_id=run.id,
            analyte="cTnI",
            status="succeeded",
            next_eligible_at=0.0,
        )
        db.add(work)
        db.flush()
        db.add(
            BasisWorkResult(
                work_item_id=work.id,
                result_key=_result_key(f"legacy-result-{label}"),
                input_version=f"sha256:{source.sha256}",
                payload=_current_payload(value),
            )
        )
        return run.id, source.id


def _batchless_legacy_evidence(app, company_id):
    with app.app_context(), write_session() as db:
        state = db.get(CompanyBasisState, company_id)
        raw = b"batchless-legacy"
        source = SourceLog(
            company_id=company_id,
            batch_id=None,
            filename="batchless.csv",
            serial="batchless",
            channel="CH0",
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
            alpha_mode="historical",
            concentration=1.0,
            version="historical-engine",
            repairs=[],
            result={"index_original": 777.0},
            status="succeeded",
        )
        db.add(run)
        db.flush()
        work = BasisWorkItem(
            company_id=company_id,
            basis_id=state.confirmed_basis_id,
            evidence_kind="run",
            evidence_id=run.id,
            representative_generation=0,
            batch_id=None,
            source_id=source.id,
            run_id=run.id,
            analyte="cTnI",
            status="succeeded",
            next_eligible_at=0.0,
        )
        db.add(work)
        db.flush()
        db.add(
            BasisWorkResult(
                work_item_id=work.id,
                result_key=_result_key("batchless-result"),
                input_version=f"sha256:{source.sha256}",
                payload=_current_payload(777.0),
            )
        )


def _dashboard_rows(client, company_id, **filters):
    response = client.get(f"/companies/{company_id}/comparison", query_string=filters)
    assert response.status_code == 200
    match = re.search(
        rb'<script type="application/json" id="dashboard-data">(.*?)</script>',
        response.data,
        re.DOTALL,
    )
    assert match is not None
    return json.loads(match.group(1))


def _post_export(client, company_id, selections, fmt):
    return client.post(
        f"/companies/{company_id}/comparison/export",
        json={"format": fmt, "selections": selections},
        headers={"X-CSRFToken": _csrf(client)},
    )


def _csv_rows(payload):
    return list(csv.DictReader(io.StringIO(payload.decode("utf-8-sig"))))


def _xlsx_rows(payload):
    workbook = load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
    sheet = workbook["Results"]
    values = list(sheet.iter_rows(values_only=True))
    headers = values[0]
    rows = [
        {
            header: row[index] if index < len(row) else None
            for index, header in enumerate(headers)
        }
        for row in values[1:]
    ]
    workbook.close()
    return rows


def _replace_slot_attempt(app, evidence, *, value):
    with app.app_context(), write_session() as db:
        old_work = db.get(BasisWorkItem, evidence["work_id"])
        old_work.status = "superseded"
        old_work.failure_category = "superseded"
        old_work.failure_detail = None
        slot = db.get(BatchManifestSlot, evidence["slot_id"])
        item = db.get(BatchItem, evidence["item_id"])
        old_source = db.get(SourceLog, evidence["source_id"])
        raw = b"replacement-input"
        source = SourceLog(
            company_id=old_source.company_id,
            batch_id=old_source.batch_id,
            filename=old_source.filename,
            serial=old_source.serial,
            channel=old_source.channel,
            raw_bytes=raw,
            sha256=hashlib.sha256(raw).hexdigest(),
            observed_start=old_source.observed_start,
            observed_end=old_source.observed_end,
            concentration=42.0,
        )
        db.add(source)
        db.flush()
        run = AnalysisRun(
            source_id=source.id,
            company_id=source.company_id,
            alpha=1.0,
            alpha_mode="unregistered",
            concentration=42.0,
            version="replacement-history",
            repairs=[],
            result={"index_original": 654.0},
            status="succeeded",
        )
        db.add(run)
        db.flush()
        attempt = BatchSlotAttempt(
            slot_id=slot.id,
            previous_attempt_id=evidence["attempt_id"],
            generation=2,
            request_key="replacement-request",
            status="succeeded",
            credential_epoch=1,
            grant_expires_at=4_000_000_000.0,
            receive_expires_at=4_000_000_000.0,
            source_id=source.id,
            run_id=run.id,
        )
        db.add(attempt)
        db.flush()
        slot.current_attempt_id = attempt.id
        item.source_id = source.id
        item.run_id = run.id
        work = BasisWorkItem(
            company_id=source.company_id,
            basis_id=evidence["basis_id"],
            evidence_kind="slot",
            evidence_id=slot.id,
            representative_generation=2,
            batch_id=slot.batch_id,
            slot_id=slot.id,
            attempt_id=attempt.id,
            batch_item_id=item.id,
            source_id=source.id,
            run_id=run.id,
            analyte="cTnI",
            status="succeeded",
            next_eligible_at=0.0,
        )
        db.add(work)
        db.flush()
        db.add(
            BasisWorkResult(
                work_item_id=work.id,
                result_key=_result_key("replacement-result"),
                input_version=f"sha256:{source.sha256}",
                payload=_current_payload(value),
            )
        )


def _candidate_for_slot(app, company_id, evidence, *, value):
    with app.app_context(), write_session() as db:
        state = db.get(CompanyBasisState, company_id)
        confirmed = db.get(BasisRevision, state.confirmed_basis_id)
        candidate = BasisRevision(
            company_id=company_id,
            revision=confirmed.revision + 1,
            calibrations=[],
            gamma=0.9,
            soft_lambda=0.1,
            method_version="candidate-engine",
        )
        db.add(candidate)
        db.flush()
        db.add(
            BasisRollout(
                target_basis_id=candidate.id,
                company_id=company_id,
                previous_basis_id=confirmed.id,
                kind="candidate",
                status="active",
                actor="comparison-test",
                slot_scan_max=evidence["slot_id"],
                run_scan_max=0,
                legacy_scan_max=0,
                slot_cursor=evidence["slot_id"],
                run_cursor=0,
                legacy_cursor=0,
            )
        )
        slot = db.get(BatchManifestSlot, evidence["slot_id"])
        attempt = db.get(BatchSlotAttempt, slot.current_attempt_id)
        item = db.get(BatchItem, evidence["item_id"])
        work = BasisWorkItem(
            company_id=company_id,
            basis_id=candidate.id,
            evidence_kind="slot",
            evidence_id=slot.id,
            representative_generation=attempt.generation,
            batch_id=slot.batch_id,
            slot_id=slot.id,
            attempt_id=attempt.id,
            batch_item_id=item.id,
            source_id=attempt.source_id,
            run_id=attempt.run_id,
            analyte="cTnI",
            status="succeeded",
            next_eligible_at=0.0,
        )
        db.add(work)
        db.flush()
        db.add(
            BasisWorkResult(
                work_item_id=work.id,
                result_key=_result_key("candidate-result"),
                input_version="sha256:candidate-input",
                payload=_current_payload(value),
            )
        )
        state.candidate_basis_id = candidate.id
        return candidate.id


def test_current_projection_preserves_zero_unavailability_and_format_parity(app):
    owner = app.test_client()
    company_id = _create_company(owner, "projection")
    ready = _slot_evidence(
        app,
        company_id,
        "zero",
        value=0.0,
        concentration=1.0,
        concentration_unit="ng/mL",
    )
    _slot_evidence(
        app,
        company_id,
        "unavailable",
        value=123.0,
        work_status="terminal",
        historical_value=777.0,
    )
    _slot_evidence(
        app,
        company_id,
        "pending",
        value=456.0,
        work_status="pending",
        historical_value=888.0,
    )
    with app.app_context(), write_session() as db:
        state = db.get(CompanyBasisState, company_id)
        state.comparison_ready = 0
        db.flush()
        initializing = build_comparison_workspace(
            db,
            company_id=company_id,
            include_hidden=True,
        )
        assert initializing["comparison_ready"] is False
        assert initializing["unavailable_reason"] == "initial_backfill"
        assert initializing["rows"] == []
        state.comparison_ready = 1
    candidate_id = _candidate_for_slot(
        app, company_id, ready, value=999.0
    )

    rows = _dashboard_rows(owner, company_id)
    by_filename = {row["filename"]: row for row in rows}
    zero = by_filename["zero.csv"]
    unavailable = by_filename["unavailable.csv"]
    pending = by_filename["pending.csv"]
    assert zero["index_original"] == 0.0
    assert zero["result_state"] == "ready"
    assert zero["basis_id"] != candidate_id
    assert unavailable["result_state"] == "unavailable"
    assert unavailable["result_key"] is None
    assert unavailable["input_version"] is None
    assert unavailable["index_original"] is None
    assert unavailable["error"] == "calculation_failed"
    assert pending["result_state"] == "not_ready"
    assert pending["result_key"] is None
    assert pending["input_version"] is None
    assert pending["index_original"] is None
    assert "private failure" not in json.dumps(rows)
    assert unavailable["index_original"] is None
    assert pending["index_original"] is None
    assert zero["index_original"] == 0.0

    selections = [zero["selection"], unavailable["selection"]]
    csv_response = _post_export(owner, company_id, selections, "csv")
    xlsx_response = _post_export(owner, company_id, selections, "xlsx")
    assert csv_response.status_code == xlsx_response.status_code == 200
    csv_rows = _csv_rows(csv_response.data)
    xlsx_rows = _xlsx_rows(xlsx_response.data)
    keys = (
        "filename",
        "basis_id",
        "evidence_kind",
        "evidence_id",
        "attempt_id",
        "result_state",
        "result_key",
        "input_version",
    )
    assert [
        {
            key: str(row[key]) if row[key] is not None else ""
            for key in keys
        }
        for row in csv_rows
    ] == [
        {
            key: str(row[key]) if row[key] is not None else ""
            for key in keys
        }
        for row in xlsx_rows
    ]
    exported = {row["filename"]: row for row in csv_rows}
    assert "concentration" in csv_rows[0]
    assert "concentration_unit" in csv_rows[0]
    assert "concentration_pg_ml" not in csv_rows[0]
    assert "batch_memo" not in csv_rows[0]
    assert exported["zero.csv"]["index_original"] == "0.0"
    assert exported["zero.csv"]["concentration"] == "1.0"
    assert exported["zero.csv"]["concentration_unit"] == "ng/mL"
    assert exported["unavailable.csv"]["index_original"] == ""
    exported_xlsx = {row["filename"]: row for row in xlsx_rows}
    assert exported_xlsx["zero.csv"]["index_original"] == 0
    assert exported_xlsx["unavailable.csv"]["index_original"] is None


def test_selection_is_atomic_across_attempt_input_and_basis_replacement(app):
    owner = app.test_client()
    company_id = _create_company(owner, "atomic")
    first = _slot_evidence(app, company_id, "first", value=1.0)
    _slot_evidence(app, company_id, "second", value=2.0)
    original_rows = _dashboard_rows(owner, company_id)
    original_selections = [row["selection"] for row in original_rows]
    first_detail_url = next(
        row["detail_url"]
        for row in original_rows
        if row["filename"] == "first.csv"
    )

    _replace_slot_attempt(app, first, value=3.0)
    stale = _post_export(owner, company_id, original_selections, "csv")
    assert stale.status_code == 409
    assert stale.json == {
        "error": "선택한 비교 자료가 변경되었습니다. 전체 자료를 새로고침한 뒤 다시 선택하세요."
    }
    assert first["filename"] not in stale.get_data(as_text=True)
    assert "slot" not in stale.get_data(as_text=True)
    assert owner.get(first_detail_url).status_code == 409

    replacement_rows = _dashboard_rows(owner, company_id)
    replacement = next(row for row in replacement_rows if row["filename"] == "first.csv")
    assert replacement["representative_generation"] == 2
    assert replacement["attempt_id"] != first["attempt_id"]
    assert replacement["input_version"] != next(
        row for row in original_rows if row["filename"] == "first.csv"
    )["input_version"]

    candidate_id = _candidate_for_slot(
        app, company_id, first, value=4.0
    )
    before_cutover = replacement["selection"]
    with app.app_context(), write_session() as db:
        state = db.get(CompanyBasisState, company_id)
        state.confirmed_basis_id = candidate_id
        state.candidate_basis_id = None
        db.get(BasisRollout, candidate_id).status = "cutover"
    replaced_basis = _post_export(owner, company_id, [before_cutover], "xlsx")
    assert replaced_basis.status_code == 409
    current = _dashboard_rows(owner, company_id)
    current_first = next(row for row in current if row["filename"] == "first.csv")
    assert current_first["basis_id"] == candidate_id
    assert current_first["index_original"] == 4.0


def test_batchless_legacy_is_outside_comparison_visibility_boundary(app):
    owner = app.test_client()
    company_id = _create_company(owner, "batchless")
    _slot_evidence(app, company_id, "visible", value=1.0)
    _batchless_legacy_evidence(app, company_id)

    rows = _dashboard_rows(owner, company_id)
    assert [row["filename"] for row in rows] == ["visible.csv"]
    exported = _post_export(
        owner,
        company_id,
        [rows[0]["selection"]],
        "csv",
    )
    assert exported.status_code == 200
    assert [row["filename"] for row in _csv_rows(exported.data)] == [
        "visible.csv"
    ]


def test_current_classification_filters_and_invalidates_only_changed_projection(app):
    owner = app.test_client()
    reader = app.test_client()
    company_id = _create_company(owner, "classification")
    evidence = _slot_evidence(app, company_id, "visible", value=1.0)
    hidden = _slot_evidence(app, company_id, "hidden", value=2.0, visibility="hidden")
    before = _dashboard_rows(reader, company_id)[0]
    for batch, analyte in ((evidence, "__unassigned__"), (hidden, "private-classification")):
        response = owner.post(
            f"/companies/{company_id}/notebook/classify",
            json={"batch_ids": [batch["batch_id"]], "analyte": analyte},
            headers={"X-CSRFToken": _csrf(owner)},
        )
        assert response.status_code == 200, response.json
    assert reader.get(before["detail_url"]).status_code == 409
    assert _post_export(reader, company_id, [before["selection"]], "csv").status_code == 409
    inactive = reader.get(f"/companies/{company_id}/comparison", query_string={"analyte": f"name:{before['analyte']}"})
    assert re.search(r'<option value="name:[^"]+" selected>선택한 분류에 해당하는 자료 없음</option>', inactive.get_data(as_text=True))
    assert _dashboard_rows(reader, company_id, analyte="__unassigned__") == []
    rows = _dashboard_rows(reader, company_id, analyte="name:__unassigned__", batch_id=evidence["batch_id"])
    assert len(rows) == 1
    row = rows[0]
    assert row["analyte"] == "__unassigned__"
    assert row["calculation_analyte"] == before["analyte"]
    assert row["index_original"] == before["index_original"]
    assert reader.get(row["detail_url"]).json["analyte"] == row["analyte"]
    for fmt, parse in (("csv", _csv_rows), ("xlsx", _xlsx_rows)):
        exported = _post_export(reader, company_id, [row["selection"]], fmt)
        assert exported.status_code == 200
        assert parse(exported.data)[0]["analyte"] == row["analyte"]
        assert parse(exported.data)[0]["calculation_analyte"] == row["calculation_analyte"]
    assert b"private-classification" not in reader.get(f"/companies/{company_id}/comparison").data
    with app.app_context(), write_session() as db:
        from indexcal.models import NotebookRevision
        db.add(NotebookRevision(batch_id=evidence["batch_id"], analyte="미지정", record={}))
        db.add(NotebookRevision(batch_id=hidden["batch_id"], analyte=None, record={}))
    html = owner.get(f"/companies/{company_id}/comparison").get_data(as_text=True)
    assert re.search(r'<option value="__unassigned__"\s*>미지정 \(분류 없음\)</option>', html)
    assert re.search(r'<option value="name:미지정"\s*>미지정</option>', html)


def test_export_rechecks_variable_projection_without_exporting_batch_memo(app):
    owner = app.test_client()
    company_id = _create_company(owner, "projection-identity")
    evidence = _slot_evidence(app, company_id, "mutable", value=1.0)
    row = _dashboard_rows(owner, company_id)[0]

    with app.app_context(), write_session() as db:
        db.get(Batch, evidence["batch_id"]).memo = "changed display memo"
    memo_changed = _post_export(
        owner, company_id, [row["selection"]], "csv"
    )
    assert memo_changed.status_code == 200
    assert "batch_memo" not in _csv_rows(memo_changed.data)[0]

    with app.app_context(), write_session() as db:
        db.get(SourceLog, evidence["source_id"]).observed_end = (
            "2026-12-16T09:09:09+00:00"
        )
    projection_changed = _post_export(
        owner, company_id, [row["selection"]], "csv"
    )
    assert projection_changed.status_code == 409
    assert projection_changed.json == {
        "error": "선택한 비교 자료가 변경되었습니다. 전체 자료를 새로고침한 뒤 다시 선택하세요."
    }


def test_comparison_xlsx_escapes_xml_only_and_export_avoids_archived_blobs(app):
    owner = app.test_client()
    company_id = _create_company(owner, "xml-safe")
    unsafe_filename = "unsafe\x01.csv"
    _slot_evidence(
        app,
        company_id,
        "xml",
        value=1.0,
        filename=unsafe_filename,
    )
    row = _dashboard_rows(owner, company_id)[0]
    statements = []
    engine = app.extensions["indexcal_engine"]

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        csv_response = _post_export(
            owner, company_id, [row["selection"]], "csv"
        )
        xlsx_response = _post_export(
            owner, company_id, [row["selection"]], "xlsx"
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert csv_response.status_code == xlsx_response.status_code == 200
    assert _csv_rows(csv_response.data)[0]["filename"] == unsafe_filename
    assert _xlsx_rows(xlsx_response.data)[0]["filename"] == (
        "unsafe\\u0001.csv"
    )
    normalized = "\n".join(statements).lower()
    assert "source_logs.raw_bytes" not in normalized
    assert "analysis_runs.result" not in normalized


def test_selection_limit_and_malformed_enums_are_explicit_contract(app):
    owner = app.test_client()
    company_id = _create_company(owner, "selection-contract")
    _slot_evidence(app, company_id, "one", value=1.0)
    row = _dashboard_rows(owner, company_id)[0]
    with app.app_context(), write_session() as db:
        workspace = build_comparison_workspace(
            db,
            company_id=company_id,
            include_hidden=True,
        )
    assert workspace["selection_limit"] == 2_000

    for field, malformed in (
        ("contract_version", []),
        ("evidence_kind", []),
        ("batch_visibility", {}),
        ("result_state", []),
        ("evidence_id", 1 << 63),
        ("representative_generation", 1 << 63),
    ):
        selection = dict(row["selection"])
        selection[field] = malformed
        response = _post_export(owner, company_id, [selection], "csv")
        assert response.status_code == 400

    malformed_detail = owner.get(
        f"/companies/{company_id}/comparison/detail",
        query_string={"selection": json.dumps([])},
    )
    assert malformed_detail.status_code == 400
    too_many = [row["selection"]] * (workspace["selection_limit"] + 1)
    assert _post_export(owner, company_id, too_many, "csv").status_code == 400


def test_visibility_authorization_and_cross_company_selection_are_rechecked(app):
    first_owner = app.test_client()
    first_company = _create_company(first_owner, "first-company")
    public = _slot_evidence(app, first_company, "public", value=1.0)
    first_rows = _dashboard_rows(first_owner, first_company)
    public_selection = first_rows[0]["selection"]

    second_owner = app.test_client()
    second_company = _create_company(second_owner, "second-company")
    hidden = _slot_evidence(
        app,
        second_company,
        "protected-hidden",
        value=2.0,
        visibility="hidden",
    )
    with app.app_context(), write_session() as db:
        hidden_workspace = build_comparison_workspace(
            db,
            company_id=second_company,
            include_hidden=True,
        )
    hidden_selection = hidden_workspace["rows"][0]["selection"]

    visitor = app.test_client()
    assert "protected-hidden.csv" not in visitor.get(
        f"/companies/{second_company}/comparison"
    ).get_data(as_text=True)
    hidden_export = _post_export(
        visitor, second_company, [hidden_selection], "csv"
    )
    assert hidden_export.status_code == 409
    assert "protected-hidden" not in hidden_export.get_data(as_text=True)

    cross_company = _post_export(
        first_owner, first_company, [hidden_selection], "csv"
    )
    assert cross_company.status_code == 409
    assert cross_company.json == hidden_export.json

    with app.app_context(), write_session() as db:
        db.get(Batch, public["batch_id"]).visibility = "hidden"
    changed_visibility = _post_export(
        visitor, first_company, [public_selection], "csv"
    )
    assert changed_visibility.status_code == 409
    assert public["filename"] not in changed_visibility.get_data(as_text=True)
    assert hidden["filename"] not in changed_visibility.get_data(as_text=True)


def test_legacy_evidence_uses_current_result_without_changing_historical_routes(app):
    owner = app.test_client()
    company_id = _create_company(owner, "legacy-evidence")
    run_id, source_id = _legacy_evidence(
        app,
        company_id,
        "archived",
        value=5.0,
        historical_value=111.0,
    )

    rows = _dashboard_rows(owner, company_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["evidence_kind"] == "run"
    assert row["evidence_id"] == run_id
    assert row["representative_generation"] == 0
    assert row["attempt_id"] is None
    assert row["index_original"] == 5.0
    assert row["concentration"] == 12.0
    assert row["concentration_unit"] == "pg/mL"
    assert row["detail_url"].startswith(
        f"/companies/{company_id}/comparison/detail?"
    )
    assert row["historical_detail_url"] == f"/runs/{run_id}?view=stored"
    assert set(row["selection"]) == {
        "contract_version",
        "company_id",
        "batch_id",
        "batch_visibility",
        "basis_id",
        "evidence_kind",
        "evidence_id",
        "representative_generation",
        "attempt_id",
        "result_state",
        "result_key",
        "input_version",
        "projection_key",
    }

    historical = owner.get(f"/exports?run_id={run_id}&format=csv")
    assert historical.status_code == 200
    historical_row = _csv_rows(historical.data)[0]
    assert historical_row["index_original"] == "111.0"
    current_detail = owner.get(row["detail_url"])
    assert current_detail.status_code == 200
    assert current_detail.json["detail_kind"] == "current_confirmed"
    assert current_detail.json["result"]["index_original"] == 5.0
    assert current_detail.json["historical_detail_url"] == (
        f"/runs/{run_id}?view=stored"
    )
    current_export = _post_export(
        owner, company_id, [row["selection"]], "csv"
    )
    current_export_row = _csv_rows(current_export.data)[0]
    assert current_export_row["concentration"] == "12.0"
    assert current_export_row["concentration_unit"] == "pg/mL"
    assert owner.get(f"/runs/{run_id}").status_code == 200
    assert owner.get(f"/logs/{source_id}/download").status_code == 200
