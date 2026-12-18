from datetime import datetime, timedelta
from threading import Thread
import hashlib
import json
import re
import time

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from indexcal import create_app
from indexcal.db import write_session
from indexcal.models import (
    AnalysisRun,
    BasisWorkItem,
    BasisWorkResult,
    Batch,
    BatchItem,
    BatchManifest,
    BatchManifestSlot,
    BatchSlotAttempt,
    CompanyBasisState,
    NotebookRevision,
    SourceLog,
)


def _csrf(client):
    response = client.get("/")
    return re.search(
        rb'name="csrf_token" value="([^"]+)"', response.data
    ).group(1).decode()


def _create_company(client):
    response = client.post(
        "/companies",
        data={
            "csrf_token": _csrf(client),
            "name": "비교 브라우저 회귀",
            "password": "comparison-browser-password",
        },
    )
    assert response.status_code == 302
    return int(response.location.split("/")[2])


def _result_payload(value):
    return {
        "result": {
            "index_original": value,
            "index_t50": value + 0.1,
            "index_auc": value + 0.2,
            "t50_test": value,
            "t50_ref": value,
            "raw_delta_t50": value,
            "net_delta_t50": value,
            "raw_delta_auc": value,
            "net_delta_auc": value,
            "k_diff_percent": value,
            "min_r2": 0.99,
            "peak_test": False,
            "peak_ref": False,
            "warnings": [],
            "fit_test": {"NormRSF": value},
            "fit_ref": {"NormRSF": value},
        },
        "experimental": {
            "index_k_adjusted": value + 0.3,
            "index_soft_k": value + 0.4,
            "soft_k_test": value,
            "soft_k_ref": value,
            "soft_min_r2": 0.98,
            "error": None,
        },
        "alpha": 1.0,
        "alpha_mode": "unregistered",
        "calibration_revision_id": None,
        "gamma": 0.5,
        "soft_lambda": 0.75,
        "method_version": "comparison-browser-engine",
    }


def _digest(label):
    return hashlib.sha256(label.encode()).hexdigest()


def _create_batch(app, company_id, label, analyte, unit, concentrations, minute):
    with app.app_context(), write_session() as db:
        state = db.get(CompanyBasisState, company_id)
        assert state is not None and state.comparison_ready == 1
        batch = Batch(
            company_id=company_id,
            memo=f"노트-{label}",
            visibility="public",
        )
        db.add(batch)
        db.flush()
        if label == 'A':
            db.add(NotebookRevision(batch_id=batch.id, analyte=analyte, record={
                'sample_id': '검증 시료 A',
                'steps': [{'well': '7', 'notes': 'TEST 실행'}],
                'wells': [{'well': '7', 'volume': 12, 'unit': 'µL'}],
            }))
        db.add(
            BatchManifest(
                batch_id=batch.id,
                company_id=company_id,
                request_key=f"request-{label}",
                fingerprint=_digest(f"fingerprint-{label}"),
                basis_id=state.confirmed_basis_id,
                analyte=analyte,
                initial_memo=f"노트-{label}",
            )
        )
        for ordinal, concentration in enumerate(concentrations):
            measured = datetime(2026, 12, 16, 9, minute) + timedelta(minutes=ordinal)
            raw = f"raw-{label}-{ordinal}".encode()
            source = SourceLog(
                company_id=company_id,
                batch_id=batch.id,
                filename=f"{label}-{ordinal}.csv",
                serial=f"DEVICE-{label}",
                channel="CH1",
                raw_bytes=raw,
                sha256=hashlib.sha256(raw).hexdigest(),
                observed_start=measured.isoformat() + "+00:00",
                observed_end=(measured + timedelta(minutes=1)).isoformat() + "+00:00",
                concentration=concentration,
            )
            db.add(source)
            db.flush()
            run = AnalysisRun(
                source_id=source.id,
                company_id=company_id,
                alpha=1.0,
                alpha_mode="unregistered",
                concentration=concentration,
                version="stored-browser-engine",
                repairs=[],
                result={"index_original": 999.0},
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
                ordinal=ordinal,
                slot_key=f"slot-{label}-{ordinal}",
                filename=source.filename,
                expected_size=len(raw),
                expected_sha256=source.sha256,
                concentration=concentration,
                concentration_unit=unit,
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
                analyte=analyte,
                status="succeeded",
                next_eligible_at=0.0,
            )
            db.add(work)
            db.flush()
            db.add(
                BasisWorkResult(
                    work_item_id=work.id,
                    result_key=_digest(f"result-{label}-{ordinal}"),
                    input_version=f"sha256:{source.sha256}",
                    payload=_result_payload(ordinal + minute / 10),
                )
            )
        return batch.id


@pytest.fixture
def comparison_server(tmp_path):
    app = create_app(
        {
            "DATA_DIR": tmp_path,
            "SECRET_KEY": "comparison-workspace-browser-key",
            "SESSION_COOKIE_SECURE": False,
            "TESTING": True,
        }
    )
    client = app.test_client()
    company_id = _create_company(client)
    first_batch = _create_batch(
        app, company_id, "A", "cTnI", "pg/mL", [0.0, 5.0], 0
    )
    second_batch = _create_batch(
        app, company_id, "B", "CRP", "ng/mL", [0.0, 10.0], 10
    )
    csrf = _csrf(client)
    for batch_id, body in [
        (first_batch, "첫 배치 고찰 <script>문자열</script>"),
        (second_batch, "두 번째 배치 고찰"),
    ]:
        response = client.post(
            f"/batches/{batch_id}/reflection",
            json={"text": body, "version": 0},
            headers={"X-CSRFToken": csrf},
        )
        assert response.status_code == 200, response.get_data(as_text=True)

    original_reflection = app.view_functions["web.batch_reflection"]

    def delayed_reflection(batch_id):
        if batch_id == first_batch:
            time.sleep(0.25)
        return original_reflection(batch_id)

    app.view_functions["web.batch_reflection"] = delayed_reflection
    httpd = make_server("127.0.0.1", 0, app, threaded=True)
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "app": app,
            "url": f"http://127.0.0.1:{httpd.server_port}",
            "company_id": company_id,
            "first_batch": first_batch,
            "second_batch": second_batch,
        }
    finally:
        httpd.shutdown()
        thread.join()


def _assert_parallel(first, second, stacked):
    first_box = first.bounding_box()
    second_box = second.bounding_box()
    assert first_box is not None and second_box is not None
    if stacked:
        assert second_box["y"] >= first_box["y"] + first_box["height"] - 1
    else:
        assert abs(first_box["y"] - second_box["y"]) <= 2


def _workspace(page):
    return json.loads(page.locator("#dashboard-data").text_content())


@pytest.mark.parametrize("width", [320, 390, 768, 1280])
def test_comparison_toolbar_and_classification_filter(comparison_server, tmp_path, width):
    server = comparison_server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.goto(f"{server['url']}/companies/{server['company_id']}/comparison")
        card = page.locator('.comparison-selection-panel')
        heading = card.locator('.comparison-selection-heading')
        toolbar = card.locator('.comparison-selection-tools')
        boxes = [locator.bounding_box() for locator in (card, heading, toolbar)]
        assert all(boxes)
        outer, title, actions = boxes
        assert title['y'] >= outer['y'] + 8
        assert actions['x'] >= outer['x'] and actions['x'] + actions['width'] <= outer['x'] + outer['width']
        if width == 1280:
            assert actions['x'] >= title['x'] + title['width']
        else:
            assert actions['y'] >= title['y'] + title['height']
        overflow = page.evaluate('''() => [...document.querySelectorAll('body *')].flatMap(el => {
          const rect = el.getBoundingClientRect();
          if (!rect.width || rect.right <= innerWidth + 1) return [];
          for (let parent = el.parentElement; parent; parent = parent.parentElement) {
            if (['auto', 'scroll', 'hidden', 'clip'].includes(getComputedStyle(parent).overflowX)) return [];
          }
          return [[el.tagName, String(el.className), Math.round(rect.right)]];
        }).slice(0, 15)''')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), overflow
        page.screenshot(path=tmp_path / f'comparison-toolbar-{width}.png')
        page.locator('#comparison-analyte-filter').select_option(label='CRP')
        page.get_by_role('button', name='필터 적용').click()
        expect(page.locator('tr[data-selection-key] .comparison-analyte-current')).to_have_text(['현재 분류 · CRP'] * 2)
        page.get_by_role('link', name='초기화').click()
        expect(page.locator('#comparison-analyte-filter')).to_have_value('')
        expect(page.locator('tr[data-selection-key]')).to_have_count(4)
        browser.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_comparison_selection_reflection_statistics_and_export_contract(
    comparison_server, tmp_path, width
):
    server = comparison_server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": width, "height": 1000})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(
            f"{server['url']}/companies/{server['company_id']}/comparison"
        )

        expect(page.locator("#comparison-selected-count")).to_have_text("4개 선택")
        expect(page.locator("#comparison-selection-status")).to_contain_text(
            "최대 2,000개"
        )
        expect(page.locator("#comparison-workspace")).to_have_attribute(
            "data-selection-limit", "2000"
        )
        expect(page.locator(".comparison-batch-group")).to_have_count(2)
        expect(page.locator(".comparison-statistics-series")).to_have_count(2)
        expect(
            page.locator(".comparison-statistics-series").nth(0).locator("tbody tr").first.locator("td").first
        ).to_contain_text("0")
        series_labels = page.locator(".comparison-statistics-series h3").all_text_contents()
        assert set(series_labels) == {"cTnI · pg/mL", "CRP · ng/mL"}

        first_group = page.locator(
            f'.comparison-batch-group[data-batch-id="{server["first_batch"]}"]'
        )
        second_group = page.locator(
            f'.comparison-batch-group[data-batch-id="{server["second_batch"]}"]'
        )
        first_group.locator("[data-row-select]").first.uncheck()
        expect(page.locator("#comparison-selected-count")).to_have_text("3개 선택")
        statistics_before = page.locator("#comparison-statistics").inner_text()

        first_reflection = first_group.locator(".comparison-reflection")
        first_reflection.locator("summary").click()
        expect(first_reflection.locator(".comparison-reflection-text")).to_contain_text(
            "첫 배치 고찰 <script>문자열</script>"
        )
        assert first_reflection.locator("script").count() == 0
        expect(page.locator("#comparison-selected-count")).to_have_text("3개 선택")
        assert page.locator("#comparison-statistics").inner_text() == statistics_before

        notebook = first_group.locator(".comparison-notebook")
        notebook.locator("summary").click()
        expect(notebook.locator(".comparison-reading-content")).to_contain_text("노트-A")
        expect(page.locator("#comparison-selected-count")).to_have_text("3개 선택")
        first_group.get_by_role("button", name="현재 확정 상세").first.click()
        current_detail = page.locator("#comparison-current-detail")
        expect(current_detail).to_be_visible()
        expect(current_detail).to_contain_text("현재 확정 결과")
        expect(current_detail).to_contain_text("comparison-browser-engine")
        expect(current_detail).to_contain_text("NormRSF")
        expect(page.locator("#comparison-selected-count")).to_have_text("3개 선택")
        assert page.locator("#comparison-statistics").inner_text() == statistics_before
        expect(
            first_group.get_by_role("link", name="당시 저장 상세").first
        ).to_have_attribute(
            "target", "_blank"
        )
        expect(first_group.get_by_role("link", name="원본").first).to_have_attribute(
            "target", "_blank"
        )

        first_reflection.locator("summary").click()
        first_reflection.locator("summary").click()
        second_reflection = second_group.locator(".comparison-reflection")
        second_reflection.locator("summary").click()
        expect(second_reflection.locator(".comparison-reflection-text")).to_have_text(
            "두 번째 배치 고찰"
        )
        expect(first_reflection.locator(".comparison-reflection-text")).to_contain_text(
            "첫 배치 고찰"
        )
        page.wait_for_timeout(350)
        expect(second_reflection.locator(".comparison-reflection-text")).to_have_text(
            "두 번째 배치 고찰"
        )
        expect(page.locator("#comparison-selected-count")).to_have_text("3개 선택")
        assert page.locator("#comparison-statistics").inner_text() == statistics_before

        _assert_parallel(
            page.locator(".comparison-linearity-panel"),
            page.locator(".comparison-statistics-panel"),
            stacked=width <= 900,
        )
        _assert_parallel(
            second_group.locator(".comparison-notebook"),
            second_group.locator(".comparison-reflection"),
            stacked=True,
        )
        assert first_group.locator('.comparison-notebook [data-notebook-section]').evaluate_all(
            'sections => sections.map(section => section.dataset.notebookSection)'
        ) == ['record', 'memo', 'steps', 'wells']
        first_group.locator('[data-comparison-record-flow]').screenshot(path=tmp_path / f'comparison-record-{width}.png')

        workspace = _workspace(page)
        checked_keys = set(
            page.locator("[data-row-select]:checked").evaluate_all(
                "elements => elements.map(element => element.dataset.rowSelect)"
            )
        )
        expected_selections = [
            row["selection"]
            for row in workspace
            if f'{row["batch_id"]}:{row["selection_key"]}' in checked_keys
        ]
        assert all(
            selection["contract_version"] == 3
            and re.fullmatch(r"[0-9a-f]{64}", selection["projection_key"])
            for selection in expected_selections
        )
        captured = []
        export_pattern = re.compile(r".*/companies/\d+/comparison/export$")

        def successful_export(route, request):
            captured.append(request.post_data_json)
            route.fulfill(
                status=200,
                headers={"Content-Type": "text/csv; charset=utf-8"},
                body="selection\nverified\n",
            )

        page.route(export_pattern, successful_export)
        with page.expect_download() as download_info:
            page.locator("#comparison-export-csv").click()
        assert download_info.value.suggested_filename.endswith(".csv")
        expect(page.locator("#comparison-export-status")).to_contain_text(
            "선택한 3개 자료"
        )
        assert captured == [
            {"format": "csv", "selections": expected_selections}
        ]

        page.unroute(export_pattern, successful_export)

        def stale_export(route, request):
            captured.append(request.post_data_json)
            route.fulfill(
                status=409,
                content_type="application/json",
                body=json.dumps({"error": "선택한 비교 자료가 변경되었습니다."}),
            )

        page.route(export_pattern, stale_export)
        page.locator("#comparison-export-xlsx").click()
        expect(page.locator("#comparison-refresh")).to_be_visible()
        expect(page.locator("#comparison-export-status")).to_contain_text(
            "전체 자료 갱신"
        )
        expect(page.locator("#comparison-selected-count")).to_have_text("3개 선택")
        assert page.locator("#comparison-statistics").inner_text() == statistics_before
        assert captured[-1] == {
            "format": "xlsx",
            "selections": expected_selections,
        }
        assert not errors, errors
        browser.close()


def test_comparison_selection_limit_is_atomic_for_batch_and_individual(
    comparison_server,
):
    server = comparison_server
    comparison_url = (
        f"{server['url']}/companies/{server['company_id']}/comparison"
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})

        def constrained_contract(route):
            response = route.fetch()
            body = response.body().decode()
            assert 'data-selection-limit="2000"' in body
            route.fulfill(
                response=response,
                body=body.replace(
                    'data-selection-limit="2000"',
                    'data-selection-limit="2"',
                    1,
                ),
            )

        page.route(comparison_url, constrained_contract)
        page.goto(comparison_url)

        expect(page.locator("#comparison-selected-count")).to_have_text("0개 선택")
        expect(page.locator("#comparison-select-all")).to_be_disabled()
        expect(page.locator("#comparison-selection-status")).to_contain_text(
            "자동 선택하지 않았습니다"
        )

        first_group = page.locator(
            f'.comparison-batch-group[data-batch-id="{server["first_batch"]}"]'
        )
        second_group = page.locator(
            f'.comparison-batch-group[data-batch-id="{server["second_batch"]}"]'
        )
        first_group.locator("[data-batch-select]").check()
        expect(page.locator("#comparison-selected-count")).to_have_text("2개 선택")
        expect(second_group.locator("[data-batch-select]")).to_be_disabled()

        second_row = second_group.locator("[data-row-select]").first
        second_row.click()
        expect(second_row).not_to_be_checked()
        expect(page.locator("#comparison-selected-count")).to_have_text("2개 선택")
        expect(page.locator("#comparison-selection-status")).to_contain_text(
            "기존 선택은 유지했습니다"
        )

        first_group.locator("[data-row-select]").first.uncheck()
        second_row.check()
        expect(page.locator("#comparison-selected-count")).to_have_text("2개 선택")
        expect(second_row).to_be_checked()
        browser.close()


def test_expired_current_detail_preserves_selection_and_requires_refresh(
    comparison_server,
):
    server = comparison_server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{server['url']}/companies/{server['company_id']}/comparison"
        )
        statistics_before = page.locator("#comparison-statistics").inner_text()

        def stale_detail(route):
            route.fulfill(
                status=409,
                content_type="application/json",
                body=json.dumps(
                    {"error": "선택한 비교 자료가 변경되었습니다."}
                ),
            )

        page.route(
            re.compile(r".*/companies/\d+/comparison/detail\?.*"),
            stale_detail,
        )
        page.get_by_role("button", name="현재 확정 상세").first.click()

        expect(page.locator("#comparison-refresh")).to_be_visible()
        expect(page.locator("#comparison-current-detail-content")).to_contain_text(
            "선택 상태는 유지"
        )
        expect(page.locator("#comparison-selected-count")).to_have_text("4개 선택")
        assert page.locator("#comparison-statistics").inner_text() == statistics_before
        expect(page.locator("#comparison-export-csv")).to_be_disabled()
        expect(page.locator("#comparison-export-xlsx")).to_be_disabled()
        browser.close()
