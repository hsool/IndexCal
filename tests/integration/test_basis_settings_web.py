import hashlib
import io
import re

import pytest

from indexcal import basis_worker, create_app
from indexcal.basis_rollout import enumerate_rollout_page, seed_initial_rollout
from indexcal.db import db_session, write_session
from indexcal.models import (
    AnalysisRun,
    Batch,
    BatchItem,
    BasisRevision,
    CalibrationRevision,
    Company,
    CompanyBasisState,
    SourceLog,
)
from test_manifest_http import accept, analysis_log, fill, manifest, retry, slot


@pytest.fixture
def app(tmp_path):
    return create_app(
        {
            "DATA_DIR": tmp_path,
            "SECRET_KEY": "basis-settings-web-test-key",
            "TESTING": True,
            "SESSION_COOKIE_SECURE": False,
        }
    )


def _token(client):
    response = client.get("/")
    return re.search(
        rb'name="csrf_token" value="([^"]+)"', response.data
    ).group(1).decode()


def _post(client, path, data=None, **options):
    return client.post(
        path,
        data={"csrf_token": _token(client), **(data or {})},
        **options,
    )


def _create(client, name):
    response = _post(
        client,
        "/companies",
        {"name": name, "password": f"passphrase-{name}"},
    )
    assert response.status_code == 302
    return int(response.location.split("/")[2])


def _basis_ids(app, company_id):
    with app.app_context():
        with db_session() as db:
            state = db.get(CompanyBasisState, company_id)
            return state.confirmed_basis_id, state.candidate_basis_id


def _add_legacy_failure(app, company_id, *, visibility="public", error=None):
    with app.app_context():
        with write_session() as db:
            batch = Batch(company_id=company_id, visibility=visibility)
            db.add(batch)
            db.flush()
            item = BatchItem(
                batch_id=batch.id,
                filename=f"invalid-{visibility}-{batch.id}.csv",
                status="failed",
                error=error or f"{visibility} detail must not be exposed",
            )
            db.add(item)
            db.flush()
            return item.id


def test_progress_counts_source_only_failure_without_counting_hidden_history(app):
    owner = app.test_client()
    reader = app.test_client()
    company_id = _create(owner, "source-and-visibility")
    public_id = _add_legacy_failure(app, company_id)
    _add_legacy_failure(app, company_id, visibility="hidden")
    other_owner = app.test_client()
    other = _create(other_owner, "other-progress-company")
    _add_legacy_failure(app, other)
    assert _post(other_owner, f"/companies/{other}/basis-parameters", {"gamma": "0.4", "soft_lambda": "2"}).status_code == 302
    other_basis = _basis_ids(app, other)[1]
    with app.app_context(), write_session() as db:
        enumerate_rollout_page(db, company_id=other, target_basis_id=other_basis)
        item = db.get(BatchItem, public_id)
        raw = b"retained raw bytes"
        source = SourceLog(company_id=company_id, batch_id=item.batch_id, filename=item.filename,
                           serial="12", channel="CH1", sha256=hashlib.sha256(raw).hexdigest(), raw_bytes=raw)
        db.add(source)
        db.flush()
        source_id = item.source_id = source.id
        state = db.get(CompanyBasisState, company_id)
        state.comparison_ready = 0
        db.flush()
        rollout = seed_initial_rollout(db, company_id=company_id)
        basis_id = rollout.target_basis_id
        first_page = enumerate_rollout_page(db, company_id=company_id, target_basis_id=basis_id, limit=1)
        assert not first_page.enumeration_complete

    path = f"/companies/{company_id}/basis-progress"
    partial = reader.get(path).json
    assert partial["phase"] == "enumerating"
    assert partial["discovered"] == 1
    assert all(partial[key] is None for key in ("total", "completed", "remaining", "failed"))
    assert partial["failure_counts"] == []
    with app.app_context(), write_session() as db:
        second_page = enumerate_rollout_page(db, company_id=company_id, target_basis_id=basis_id, limit=1)
        assert second_page.enumeration_complete
    before_cutover = reader.get(path).json
    assert before_cutover["phase"] == "finalizing"
    assert before_cutover["comparison_ready"] is False
    assert before_cutover["total"] == before_cutover["completed"] == before_cutover["failed"] == 1
    assert before_cutover["remaining"] == 0
    assert [item["code"] for item in before_cutover["failure_counts"]] == ["source_only_failure"]
    assert owner.get(path).json["total"] == 2
    with app.app_context(), write_session() as db:
        # The stored grant is now stale; re-reading must drop hidden data.
        db.get(Company, company_id).credential_epoch += 1
    expired = owner.get(path).json
    assert expired["scope"] == "public"
    assert expired["total"] == 1
    # Independent foreign keys allow a historical source with the wrong
    # owning company; it must not contribute to the visible progress.
    with app.app_context(), write_session() as db:
        db.get(SourceLog, source_id).company_id = other
    mismatched = reader.get(path).json
    assert mismatched["total"] == mismatched["failed"] == 0
    assert mismatched["failure_counts"] == []
    with app.app_context(), write_session() as db:
        db.get(SourceLog, source_id).company_id = company_id
    cycle = basis_worker.run_basis_worker_cycle(app.extensions["indexcal_engine"], owner="source-only-test", company_id=company_id)
    assert cycle.cutovers == 1
    done = reader.get(path).json
    assert done["confirmed_basis_id"] == basis_id
    assert done["comparison_ready"] is True
    assert done["phase"] == "idle"
    assert done["cutover_at"]


def test_progress_denominator_tracks_new_slots_without_counting_replaced_generation(app):
    owner = app.test_client()
    company_id = _create(owner, "dynamic-progress")
    good_raw = analysis_log()
    bad_raw = b"not a LOG\n"
    slots = [slot(f"sample-{n}", f"LOG_{n + 10}_CH1_20261208_172500.csv", good_raw if n != 1 else bad_raw, n)
             for n in range(5)]
    intake = accept(owner, company_id, manifest("progress-samples", slots))
    assert intake.status_code == 201, intake.json
    receipt = intake.json
    assert fill(owner, receipt["batch_id"], receipt["slots"][0], good_raw).status_code == 201
    assert fill(owner, receipt["batch_id"], receipt["slots"][1], bad_raw).status_code == 201
    failed = owner.get(receipt["manifest_url"]).json["slots"][1]
    assert failed["status"] == "failed"
    candidate = _post(owner, f"/companies/{company_id}/basis-parameters", {"gamma": "0.4", "soft_lambda": "2"})
    assert candidate.status_code == 302
    path = f"/companies/{company_id}/basis-progress"
    for _ in range(4):
        basis_worker.run_basis_worker_cycle(app.extensions["indexcal_engine"], owner="dynamic-progress-test", company_id=company_id)
        progress = owner.get(path).json
        if progress["completed"] == 2:
            break
    assert (progress["total"], progress["completed"], progress["remaining"], progress["failed"]) == (5, 2, 3, 1)
    response = retry(owner, receipt["batch_id"], failed, "progress-retry")
    assert response.status_code == 201, response.json
    replaced = owner.get(path).json
    assert (replaced["total"], replaced["completed"], replaced["remaining"], replaced["failed"]) == (5, 1, 4, 0)
    extra = accept(owner, company_id, manifest("progress-more", [slot("sample-extra", "LOG_99_CH1_20261208_172500.csv", good_raw, 8)]))
    assert extra.status_code == 201
    expanded = owner.get(path).json
    assert (expanded["total"], expanded["completed"], expanded["remaining"], expanded["failed"]) == (6, 1, 5, 0)


def test_basis_parameter_http_contract_and_worker_cutover(app):
    owner = app.test_client()
    reader = app.test_client()
    company_id = _create(owner, "basis-http")
    confirmed_id, candidate_id = _basis_ids(app, company_id)
    assert candidate_id is None

    path = f"/companies/{company_id}/basis-parameters"
    unauthorized = _post(
        reader,
        path,
        {"gamma": "0.42", "soft_lambda": "2.25"},
    )
    assert unauthorized.status_code == 403
    assert owner.post(
        path,
        data={"gamma": "0.42", "soft_lambda": "2.25"},
    ).status_code == 400

    # A terminal historical failure makes the standard, count-only failure
    # category visible without exposing its stored error detail.
    _add_legacy_failure(
        app,
        company_id,
        error="stored detail must not be exposed",
    )
    accepted = _post(
        owner,
        path,
        {"gamma": "0.42", "soft_lambda": "2.25"},
    )
    assert accepted.status_code == 302
    assert accepted.location.endswith(
        f"/companies/{company_id}#basis-rollout"
    )

    still_confirmed, candidate_id = _basis_ids(app, company_id)
    assert still_confirmed == confirmed_id
    assert candidate_id is not None and candidate_id != confirmed_id
    with app.app_context():
        with write_session() as db:
            page = enumerate_rollout_page(
                db,
                company_id=company_id,
                target_basis_id=candidate_id,
            )
            assert page.enumeration_complete

    settings = owner.get(f"/companies/{company_id}").get_data(as_text=True)
    assert f"활성 확정 판본 #{confirmed_id}" in settings
    assert f"진행 후보 판본 #{candidate_id}" in settings
    assert "γ 0.42 · λ 2.25" in settings
    assert "legacy_failure" not in settings
    assert "레거시 실패" not in settings
    assert "stored detail must not be exposed" not in settings
    assert "추가 설정 등록이 잠겨 있습니다" in settings

    duplicate = _post(
        owner,
        path,
        {"gamma": "0.5", "soft_lambda": "3"},
    )
    assert duplicate.status_code == 409
    assert "company already has a candidate basis" in duplicate.get_data(
        as_text=True
    )
    assert _basis_ids(app, company_id) == (confirmed_id, candidate_id)

    for page_path in (
        f"/companies/{company_id}/analysis",
        f"/companies/{company_id}/comparison",
    ):
        body = owner.get(page_path).get_data(as_text=True)
        assert f'data-rendered-basis-id="{confirmed_id}"' in body
        assert "새 기준으로 계산 중" in body
        assert 'id="basis-status"' not in body
        assert "stored detail must not be exposed" not in body

    cycle = basis_worker.run_basis_worker_cycle(
        app.extensions["indexcal_engine"],
        owner="basis-settings-web",
        company_id=company_id,
    )
    assert cycle.cutovers == 1
    assert _basis_ids(app, company_id) == (candidate_id, None)

    with app.app_context():
        with db_session() as db:
            confirmed = db.get(BasisRevision, candidate_id)
            assert confirmed.gamma == pytest.approx(0.42)
            assert confirmed.soft_lambda == pytest.approx(2.25)
    settings = owner.get(f"/companies/{company_id}").get_data(as_text=True)
    assert f"활성 확정 판본 #{candidate_id}" in settings
    assert "진행 후보 없음" in settings
    assert "활성 확정 판본 처리 불가" not in settings
    assert "legacy_failure" not in settings
    assert "stored detail must not be exposed" not in settings
    status = owner.get(f"/companies/{company_id}/basis-progress").json
    assert status["confirmed_basis_id"] == candidate_id
    assert status["target_basis_id"] is None
    assert status["phase"] == "idle"


def test_rollout_counts_follow_each_viewers_batch_visibility(app):
    owner = app.test_client()
    reader = app.test_client()
    company_id = _create(owner, "visible-rollout-counts")
    _add_legacy_failure(app, company_id, visibility="public")
    _add_legacy_failure(app, company_id, visibility="hidden")
    _add_legacy_failure(app, company_id, visibility="deleted")
    _add_legacy_failure(
        app,
        company_id,
        visibility="public",
        error="superseded detail must not be exposed",
    )

    accepted = _post(
        owner,
        f"/companies/{company_id}/basis-parameters",
        {"gamma": "0.4", "soft_lambda": "2"},
    )
    assert accepted.status_code == 302
    candidate_id = _basis_ids(app, company_id)[1]
    with app.app_context():
        with write_session() as db:
            enumeration = enumerate_rollout_page(
                db,
                company_id=company_id,
                target_basis_id=candidate_id,
            )
            assert enumeration.enumeration_complete
    progress_path = f"/companies/{company_id}/basis-progress"
    for viewer, expected, scope in ((owner, 3, "editable"), (reader, 2, "public")):
        response = viewer.get(progress_path)
        assert response.headers["Cache-Control"] == "no-store"
        body = response.json
        assert body["scope"] == scope
        assert body["phase"] == "finalizing"
        assert body["total"] == body["completed"] == body["failed"] == expected
        assert body["remaining"] == 0
        assert body["failure_counts"] == [{"code": "legacy_failure", "label": "레거시 실패", "count": expected}]
        assert "cursor" not in response.get_data(as_text=True)
        assert "must not be exposed" not in response.get_data(as_text=True)

    cycle = basis_worker.run_basis_worker_cycle(
        app.extensions["indexcal_engine"],
        owner="visible-rollout-counts",
        company_id=company_id,
    )
    assert cycle.cutovers == 1
    path = f"/companies/{company_id}"
    owner_body = owner.get(path).get_data(as_text=True)
    reader_body = reader.get(path).get_data(as_text=True)
    assert "활성 확정 판본 처리 불가" not in owner_body
    assert "활성 확정 판본 처리 불가" not in reader_body
    assert "legacy_failure" not in owner_body
    assert "legacy_failure" not in reader_body
    assert "deleted detail must not be exposed" not in owner_body
    assert "hidden detail must not be exposed" not in reader_body
    assert "<code>superseded</code>" not in owner_body
    assert "스캔 커서" not in owner_body
    assert "스캔 상한" not in owner_body


def test_manual_and_blank_calibration_forms_return_to_settings_history(app):
    client = app.test_client()
    reader = app.test_client()
    manual_company = _create(client, "manual-alpha")
    calibration_url = f"/companies/{manual_company}/calibrations"

    basis_before_read = _basis_ids(app, manual_company)
    moved = client.get(calibration_url)
    assert moved.status_code == 302
    assert moved.location.endswith(
        f"/companies/{manual_company}#channel-calibrations"
    )
    head = client.head(calibration_url)
    assert head.status_code == moved.status_code
    assert head.location == moved.location
    assert head.data == b""
    assert _basis_ids(app, manual_company) == basis_before_read
    assert client.get(
        f"/validation?company_id={manual_company}"
    ).status_code == 404

    assert _post(
        reader,
        calibration_url,
        {
            "kind": "manual",
            "serial": "23003560002",
            "channel": "CH1",
            "alpha": "1.25",
            "reason": "승인 근거",
        },
    ).status_code == 403
    assert client.post(
        calibration_url,
        data={
            "kind": "manual",
            "serial": "23003560002",
            "channel": "CH1",
            "alpha": "1.25",
        },
    ).status_code == 400

    manual = _post(
        client,
        calibration_url,
        {
            "kind": "manual",
            "serial": "23003560002",
            "channel": "CH1",
            "alpha": "1.25",
            "reason": "승인 근거",
        },
    )
    assert manual.status_code == 302
    assert manual.location.endswith(
        f"/companies/{manual_company}#basis-rollout"
    )
    manual_page = client.get(manual.location).get_data(as_text=True)
    assert "23003560002 CH1" in manual_page
    assert "1.25000" in manual_page
    assert "승인 근거" in manual_page
    assert "후보 변경" in manual_page
    assert '<span class="chip">활성 확정</span>' not in manual_page

    duplicate = _post(
        client,
        calibration_url,
        {
            "kind": "manual",
            "serial": "23003560003",
            "channel": "CH2",
            "alpha": "1.3",
        },
    )
    assert duplicate.status_code == 409
    assert "company already has a candidate basis" in duplicate.get_data(
        as_text=True
    )
    assert "23003560003 CH2" not in client.get(
        f"/companies/{manual_company}"
    ).get_data(as_text=True)

    manual_candidate = _basis_ids(app, manual_company)[1]
    cycle = basis_worker.run_basis_worker_cycle(
        app.extensions["indexcal_engine"],
        owner="manual-alpha-cutover",
        company_id=manual_company,
    )
    assert cycle.cutovers == 1
    assert _basis_ids(app, manual_company) == (manual_candidate, None)
    confirmed_page = client.get(
        f"/companies/{manual_company}"
    ).get_data(as_text=True)
    assert '<span class="chip">활성 확정</span>' in confirmed_page
    assert '<span class="chip">후보 변경</span>' not in confirmed_page

    blank_company = _create(client, "blank-alpha")
    blank_url = f"/companies/{blank_company}/calibrations"
    blank = client.post(
        blank_url,
        data={
            "csrf_token": _token(client),
            "kind": "blank",
            "files": (
                io.BytesIO(analysis_log()),
                "LOG_23003560002_CH1_20261208_172500.csv",
            ),
        },
        content_type="multipart/form-data",
    )
    assert blank.status_code == 302
    assert blank.location.endswith(
        f"/companies/{blank_company}#basis-rollout"
    )
    blank_page = client.get(blank.location).get_data(as_text=True)
    assert "23003560002 CH1" in blank_page
    assert ">blank<" in blank_page
    assert "1개 파일" in blank_page
    assert "후보 변경" in blank_page


def test_initial_backfill_lock_is_not_presented_as_current_confirmed(app):
    client = app.test_client()
    company_id = _create(client, "initial-backfill")
    with app.app_context():
        with write_session() as db:
            state = db.get(CompanyBasisState, company_id)
            calibration = CalibrationRevision(
                company_id=company_id,
                serial="23003560002",
                channel="CH1",
                revision=1,
                alpha=1.125,
                mode="manual",
                n=0,
                sd=None,
                reason="migration calibration",
                producer_version="migration-test",
            )
            db.add(calibration)
            db.flush()
            confirmed = db.get(BasisRevision, state.confirmed_basis_id)
            confirmed.calibrations = [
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
            batch = Batch(company_id=company_id)
            db.add(batch)
            db.flush()
            raw = b"historical raw source\n"
            source = SourceLog(
                company_id=company_id,
                batch_id=batch.id,
                filename="historical.csv",
                serial="23003560002",
                channel="CH1",
                raw_bytes=raw,
                sha256=hashlib.sha256(raw).hexdigest(),
            )
            db.add(source)
            db.flush()
            run = AnalysisRun(
                source_id=source.id,
                company_id=company_id,
                alpha=1.125,
                alpha_mode="stored",
                revision_id=calibration.id,
                version="historical-test",
                repairs=[],
                result=None,
                status="failed",
                error="historical failure",
            )
            db.add(run)
            db.flush()
            db.add(
                BatchItem(
                    batch_id=batch.id,
                    filename=source.filename,
                    source_id=source.id,
                    run_id=run.id,
                    status="failed",
                    error="historical failure",
                )
            )
            batch_id = batch.id
            source_id = source.id
            run_id = run.id
            state.comparison_ready = 0
            db.flush()
            rollout = seed_initial_rollout(db, company_id=company_id)
            initial_basis_id = rollout.target_basis_id

    status = client.get(f"/companies/{company_id}/basis-progress").json
    assert status["confirmed_basis_id"] == initial_basis_id
    assert status["comparison_ready"] is False
    assert status["kind"] == "initial"
    assert status["phase"] == "enumerating"
    assert status["total"] is None
    for workspace in ("analysis", "comparison"):
        body = client.get(f"/companies/{company_id}/{workspace}").get_data(as_text=True)
        assert "기존 결과 준비 중" in body
        assert 'id="basis-status"' not in body
        assert "활성 확정 판본" not in body

    comparison = client.get(
        f"/companies/{company_id}/comparison"
    ).get_data(as_text=True)
    assert "현재 비교값 준비 중" in comparison
    assert "export-selected-csv" not in comparison
    settings = client.get(f"/companies/{company_id}").get_data(as_text=True)
    assert f"초기 판본 #{initial_basis_id}" in settings
    assert "초기 판본 적용 · 비교 미준비" in settings
    assert '<span class="chip">활성 확정</span>' not in settings

    analysis = client.get(
        f"/companies/{company_id}/analysis"
    ).get_data(as_text=True)
    assert "당시 분석 상세" in analysis
    assert "data-export-url" not in analysis
    batch_page = client.get(f"/batches/{batch_id}").get_data(as_text=True)
    assert f'href="/runs/{run_id}"' in batch_page
    assert f'href="/logs/{source_id}/download"' in batch_page
    detail = client.get(f"/runs/{run_id}").get_data(as_text=True)
    assert "초기 비교 백필 중 · 결과 내보내기 잠김" in detail
    assert ">결과 CSV<" not in detail
    assert client.get(f"/logs/{source_id}/download").data == raw

    for format_name in ("csv", "xlsx"):
        blocked = client.get(
            "/exports",
            query_string={
                "company_id": company_id,
                "format": format_name,
                "view": "stored",
            },
        )
        assert blocked.status_code == 409
        assert "초기 비교 백필 중에는 현재 결과를 내보낼 수 없습니다" in (
            blocked.get_data(as_text=True)
        )
    blocked_post = _post(
        client,
        "/exports",
        {
            "company_id": str(company_id),
            "format": "csv",
            "view": "stored",
        },
    )
    assert blocked_post.status_code == 409

    locked = _post(
        client,
        f"/companies/{company_id}/basis-parameters",
        {"gamma": "0.5", "soft_lambda": "2"},
    )
    assert locked.status_code == 409
    assert "initial comparison backfill is still in progress" in locked.get_data(
        as_text=True
    )

    cycle = basis_worker.run_basis_worker_cycle(
        app.extensions["indexcal_engine"],
        owner="initial-settings-web",
        company_id=company_id,
    )
    assert cycle.cutovers == 1
    resumed = client.get(
        "/exports",
        query_string={
            "company_id": company_id,
            "format": "csv",
            "view": "stored",
        },
    )
    assert resumed.status_code == 200
