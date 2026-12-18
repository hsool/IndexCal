from datetime import datetime, timedelta
from threading import Thread
from urllib.parse import urljoin
import math
import re

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from indexcal import basis_worker, create_app
from indexcal.basis_rollout import begin_candidate_rollout, enumerate_rollout_page, seed_initial_rollout
from indexcal.db import write_session
from indexcal.models import Batch, BatchItem, Company, CompanyBasisState


@pytest.fixture
def analysis_server(tmp_path):
    app = create_app(
        {
            "DATA_DIR": tmp_path,
            "SECRET_KEY": "analysis-workspace-browser-key",
            "SESSION_COOKIE_SECURE": False,
            "TESTING": True,
        }
    )
    httpd = make_server("127.0.0.1", 0, app, threaded=True)
    server_thread = Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    try:
        yield app, f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        server_thread.join()


def synthetic_log(test_mid=170, start_minute=0):
    start = datetime(2026, 12, 8, 17, start_minute)
    lines = ["DATE,TIME,SEQ_NUM,TEST,RET"]
    for index in range(405):
        timestamp = start + timedelta(seconds=index)
        test = 2000 + 48000 / (1 + math.exp(-0.03 * (index - test_mid)))
        reference = 2000 + 48000 / (1 + math.exp(-0.03 * (index - 180)))
        lines.append(
            f"{timestamp:%Y-%m-%d},{timestamp:%H:%M:%S},1,"
            f"{test:.8f},{reference:.8f}"
        )
    return ("\n".join(lines) + "\n").encode()


def register(page, server, name):
    page.goto(server)
    page.get_by_label("회사 이름").fill(name)
    page.get_by_label("공용 수정 비밀번호").fill("e2e-password")
    page.get_by_role("button", name="워크스페이스 만들기").click()
    expect(page.locator("#upload-form")).to_have_attribute("data-ready", "true")


def confirm_alpha_basis(page, app, server):
    page.goto(f"{server}/companies/1")
    manual = page.locator("#channel-calibrations form").nth(1)
    manual.locator('[name="serial"]').fill("2")
    manual.locator('[name="channel"]').fill("CH1")
    manual.locator('[name="alpha"]').fill("1.2")
    manual.locator('[name="reason"]').fill("analysis workspace regression")
    manual.get_by_role("button", name="보정 후보 등록").click()
    expect(page.locator("#basis-rollout")).to_contain_text("진행 후보")
    cycle = basis_worker.run_basis_worker_cycle(
        app.extensions["indexcal_engine"],
        owner="analysis-workspace-e2e",
        company_id=1,
    )
    assert cycle.cutovers == 1
    page.goto(f"{server}/companies/1/analysis")
    expect(page.locator("[data-basis-progress-summary]")).to_contain_text("계산 상태")


def assert_responsive_pair(first, second, *, stacked):
    first_box = first.bounding_box()
    second_box = second.bounding_box()
    assert first_box is not None and second_box is not None
    if stacked:
        assert second_box["y"] >= first_box["y"] + first_box["height"] - 1
    else:
        assert abs(first_box["y"] - second_box["y"]) <= 2


def test_initial_backfill_upload_transmits_reserved_file(analysis_server):
    app, server = analysis_server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        register(page, server, "초기 백필 업로드")
        with app.app_context(), write_session() as db:
            state = db.get(CompanyBasisState, 1)
            state.comparison_ready = 0
            db.flush()
            seed_initial_rollout(db, company_id=1)
        page.reload()
        expect(page.locator("#upload-form")).to_have_attribute(
            "data-ready", "true"
        )
        expect(page.locator("[data-basis-progress-summary]")).to_contain_text("기존 결과 준비 중")
        expect(page.locator("#dashboard")).to_have_count(0)

        upload_notebook = page.locator('[data-notebook-editor="upload"]')
        upload_notebook.locator("[data-notebook-analyte]").select_option("TnI")
        page.locator("#log-files").set_input_files(
            {
                "name": "LOG_1_CH1_20261208_170000.csv",
                "mimeType": "text/csv",
                "buffer": synthetic_log(168),
            }
        )
        page.locator(
            '#file-options [data-option="concentration"]'
        ).fill("0")
        page.locator("#concentration-unit").fill("ng/mL")

        with page.expect_response(
            re.compile(r"/batches/1/manifest/slots/fill$"),
            timeout=30000,
        ) as fill_response:
            page.locator("#analysis-submit").click()
        assert fill_response.value.ok
        expect(page.locator("#upload-status")).to_contain_text(
            "성공 1개 · 실패/중단 0개"
        )
        assert page.url == f"{server}/batches/1"
        receipt = page.request.get(f"{server}/batches/1/manifest").json()
        assert receipt["slots"][0]["status"] == "succeeded"
        expect(page.locator("#batch-reflection")).to_be_visible()
        backfill_row = page.locator(
            '#backfill-result-rows tr[data-item-id="1"]'
        )
        expect(backfill_row).to_contain_text("완료")
        expect(backfill_row.get_by_role("link", name="상세")).to_be_visible()
        expect(
            backfill_row.get_by_role("link", name="원본 CSV")
        ).to_be_visible()
        assert not errors, errors
        browser.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_basis_progress_popup_preserves_comparison_selection(analysis_server, tmp_path, width):
    app, server = analysis_server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 750})
        register(page, server, f"계산 진행 {width}")
        page.locator('[data-notebook-editor="upload"] [data-notebook-analyte]').select_option("TnI")
        page.locator("#log-files").set_input_files({
            "name": "LOG_1_CH1_20261208_170000.csv",
            "mimeType": "text/csv",
            "buffer": synthetic_log(),
        })
        page.locator('#file-options [data-option="concentration"]').fill("1")
        page.locator("#concentration-unit").fill("ng/mL")
        page.locator("#analysis-submit").click()
        expect(page.locator("#upload-status")).to_contain_text("성공 1개")
        run_link = page.get_by_role("link", name="LOG_1_CH1_20261208_170000.csv", exact=True).get_attribute("href")
        assert run_link
        with app.app_context(), write_session() as db:
            candidate_id = begin_candidate_rollout(
                db, company_id=1, actor="browser-regression", gamma=.4,
            ).target_basis_id

        comparison_url = server + "/companies/1/comparison#comparison-workspace"
        page.goto(comparison_url)
        row = page.locator("tr[data-selection-key]")
        expect(row).to_have_count(1)
        row.get_by_role("checkbox").uncheck()
        selection = row.get_attribute("data-selection-key")
        summary = page.locator("[data-basis-progress-summary]")
        trigger = page.locator("[data-basis-progress]")
        expect(summary).to_have_count(1)
        expect(summary).to_contain_text("새 기준으로 계산 중")
        assert trigger.evaluate("node => Boolean(node.compareDocumentPosition(document.querySelector('#company-select')) & Node.DOCUMENT_POSITION_FOLLOWING)")
        trigger.focus()
        page.keyboard.press("Enter")
        panel = page.locator("[data-basis-progress-panel]")
        expect(panel).to_be_visible()
        expect(panel).to_contain_text("이력 확인 중")
        popup = panel.bounding_box()
        assert popup and popup["x"] >= 0 and popup["x"] + popup["width"] <= width + 1
        assert popup["y"] + popup["height"] <= 751
        export = page.locator("#comparison-export-xlsx").bounding_box()
        assert export and export["x"] + export["width"] <= width
        page.screenshot(path=tmp_path / f"basis-progress-{width}.png")
        assert page.locator("body").evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")

        stalled = []
        page.route("**/basis-progress", lambda route: stalled.append(route), times=1)
        expect(panel).to_contain_text("상태를 확인하지 못했습니다", timeout=12000)
        assert stalled
        expect(panel.locator("[data-basis-progress-counts]")).to_be_hidden()
        before_scroll = page.evaluate("scrollY")

        for _ in range(4):
            cycle = basis_worker.run_basis_worker_cycle(app.extensions["indexcal_engine"], owner="popup-ui", company_id=1)
            if cycle.cutovers == 1:
                break
        assert cycle.cutovers == 1
        expect(panel).to_contain_text("결과가 갱신되었습니다", timeout=12000)
        assert row.get_attribute("data-selection-key") == selection
        assert page.evaluate("scrollY") == before_scroll
        expect(row.get_by_role("checkbox")).not_to_be_checked()
        page.route("**/basis-progress", lambda route: route.abort(), times=1)
        expect(panel).to_contain_text("상태를 확인하지 못했습니다", timeout=10000)
        expect(panel.locator("[data-basis-progress-refresh-notice]")).to_be_hidden()
        expect(panel.locator("[data-basis-progress-last-change]")).to_be_hidden()
        page.keyboard.press("Escape")
        expect(panel).to_be_hidden()
        expect(trigger).to_be_focused()
        expect(summary).to_have_text("계산 상태")

        trigger.click()
        expect(panel).to_contain_text("결과가 갱신되었습니다")
        with page.expect_navigation():
            panel.locator("[data-basis-progress-refresh]").click()
        expect(page.locator("[data-basis-progress-root]")).to_have_attribute(
            "data-rendered-basis-id", str(candidate_id),
        )
        assert page.url == comparison_url
        trigger.click()
        expect(panel).to_contain_text("현재 수정 권한 범위")
        page.keyboard.press("Escape")
        with app.app_context(), write_session() as db:
            db.get(Company, 1).credential_epoch += 1
        with page.expect_request("**/basis-progress"):
            page.route("**/basis-progress", lambda route: route.abort(), times=1)
            trigger.click()
        expect(panel).not_to_contain_text("현재 수정 권한 범위")
        expect(panel.locator("[data-basis-progress-counts]")).to_be_hidden()
        expect(panel).to_contain_text("현재 공개 범위", timeout=10000)
        expect(panel.locator("[data-basis-progress-last-change]")).to_contain_text("아직 없음")
        operator = page.locator("[data-operator-menu]")
        operator.locator("summary").click()
        expect(panel).to_be_hidden()
        trigger.click()
        expect(panel).to_be_visible()
        expect(operator).not_to_have_attribute("open", "")

        for path in ("/shared", run_link):
            page.goto(urljoin(server, path))
            expect(summary).to_have_count(1)
            trigger.click()
            expect(panel).to_be_visible()
            expect(panel).to_contain_text("현재 공개 범위")
        page.evaluate("""() => {
            window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}));
            window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}));
        }""")
        expect(panel).to_be_hidden()
        expect(panel).not_to_contain_text("현재 공개 범위")
        trigger.click()
        expect(panel).to_contain_text("현재 공개 범위")
        browser.close()


def test_basis_progress_notices_initial_cutover_without_a_new_basis_id(analysis_server):
    app, server = analysis_server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        register(page, server, "초기 상태 전환")
        with app.app_context(), write_session() as db:
            state = db.get(CompanyBasisState, 1)
            state.comparison_ready = 0
            basis_id = state.confirmed_basis_id
            db.flush()
            seed_initial_rollout(db, company_id=1)
        page.goto(server + "/companies/1/comparison")
        trigger = page.locator("[data-basis-progress]")
        panel = page.locator("[data-basis-progress-panel]")
        trigger.click()
        expect(panel).to_contain_text("이력 확인 중")
        cycle = basis_worker.run_basis_worker_cycle(
            app.extensions["indexcal_engine"], owner="popup-initial", company_id=1,
        )
        assert cycle.cutovers == 1
        assert page.request.get(server + "/companies/1/basis-progress").json()["confirmed_basis_id"] == basis_id
        expect(panel).to_contain_text("결과가 갱신되었습니다", timeout=10000)
        expect(page.locator("#comparison-workspace")).to_have_count(0)
        browser.close()


def test_basis_progress_reopen_clears_previous_hidden_announcement(analysis_server):
    app, server = analysis_server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        register(page, server, "권한별 진행 안내")
        with app.app_context(), write_session() as db:
            for visibility in ("public", "hidden"):
                batch = Batch(company_id=1, visibility=visibility)
                db.add(batch)
                db.flush()
                db.add(BatchItem(batch_id=batch.id, filename=f"{visibility}.csv", status="failed"))
            db.flush()
            rollout = begin_candidate_rollout(db, company_id=1, actor="scope-regression", gamma=.4)
            enumerate_rollout_page(db, company_id=1, target_basis_id=rollout.target_basis_id)
        page.reload()
        trigger = page.locator("[data-basis-progress]")
        announcement = page.locator("[data-basis-progress-announcement]")
        trigger.click()
        expect(announcement).to_contain_text("전체 2건")
        page.keyboard.press("Escape")
        with app.app_context(), write_session() as db:
            db.get(Company, 1).credential_epoch += 1
        held = []
        page.route("**/basis-progress", lambda route: held.append(route), times=1)
        with page.expect_request("**/basis-progress"):
            trigger.click()
        expect(announcement).to_have_text("")
        assert held
        held[0].continue_()
        expect(announcement).to_contain_text("전체 1건")
        browser.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_analysis_workspace_current_batch_zero_and_applied_curve(
    analysis_server, width
):
    app, server = analysis_server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        register(page, server, f"분석 워크스페이스 {width}")
        confirm_alpha_basis(page, app, server)

        notebook_pane = page.locator(".analysis-notebook-pane")
        concentration_pane = page.locator(".analysis-concentration-pane")
        assert_responsive_pair(
            notebook_pane,
            concentration_pane,
            stacked=width <= 900,
        )

        upload_notebook = page.locator('[data-notebook-editor="upload"]')
        upload_notebook.locator("[data-notebook-analyte]").select_option("TnI")
        page.locator("#log-files").set_input_files(
            [
                {
                    "name": "LOG_1_CH1_20261208_170000.csv",
                    "mimeType": "text/csv",
                    "buffer": synthetic_log(168),
                },
                {
                    "name": "LOG_2_CH1_20261208_170100.csv",
                    "mimeType": "text/csv",
                    "buffer": synthetic_log(172, 1),
                },
                {
                    "name": "LOG_3_CH1_20261208_170200.csv",
                    "mimeType": "text/csv",
                    "buffer": b"not,a,measurement,log\n",
                },
            ]
        )
        concentrations = page.locator(
            '#file-options [data-option="concentration"]'
        )
        concentrations.nth(0).fill("0")
        concentrations.nth(1).fill("5")
        concentrations.nth(2).fill("10")
        unit = page.locator("#concentration-unit")
        unit.fill("   ")
        page.locator("#analysis-submit").click()
        assert unit.evaluate("element => !element.validity.valid")
        assert page.url == f"{server}/companies/1/analysis"
        unit.fill("ng/mL")
        page.evaluate(
            """
            () => {
              const originalFetch = window.fetch.bind(window);
              let held = false;
              window.fetch = (input, options) => {
                const url = typeof input === 'string' ? input : input.url;
                if (!held && url.endsWith('/manifest/slots/fill')) {
                  held = true;
                  return new Promise((resolve, reject) => {
                    window.releaseFirstFill = () => {
                      window.releaseFirstFill = null;
                      originalFetch(input, options).then(resolve, reject);
                    };
                  });
                }
                return originalFetch(input, options);
              };
            }
            """
        )
        page.locator("#analysis-submit").click()
        page.wait_for_function("typeof window.releaseFirstFill === 'function'")
        expect(page.locator("#batch-reflection")).to_be_visible()
        reflection_form = page.locator("#batch-reflection form")
        expect(
            reflection_form.get_by_role("button", name="고찰 저장")
        ).to_be_disabled()
        assert not reflection_form.evaluate(
            """
            form => form.dispatchEvent(new SubmitEvent(
              'submit', {bubbles: true, cancelable: true}
            ))
            """
        )
        expect(page.locator("#upload-status")).to_have_text(
            "파일 전송이 끝난 뒤 고찰을 저장하세요."
        )
        assert page.url == f"{server}/batches/1"
        page.evaluate("window.releaseFirstFill()")

        rows = page.locator("#result-rows tr[data-item-id]")
        expect(rows).to_have_count(3, timeout=30000)
        expect(page.locator("#upload-status")).to_contain_text(
            "성공 2개 · 실패/중단 1개"
        )
        expect(page.locator("#retry-failed")).to_be_visible()
        expect(page.locator("#retry-failed")).to_be_enabled()
        assert page.url == f"{server}/batches/1"

        receipt = page.request.get(f"{server}/batches/1/manifest").json()
        assert [slot["concentration"] for slot in receipt["slots"]] == [0, 5, 10]
        assert {slot["unit"] for slot in receipt["slots"]} == {"ng/mL"}
        assert receipt["analyte"] == "TnI"

        reflection = page.locator("#batch-reflection-text")
        expect(reflection).to_be_visible()
        reflection.fill("업로드 직후 저장한 배치 고찰")
        page.locator("#batch-reflection").get_by_role(
            "button", name="고찰 저장"
        ).click()
        page.wait_for_url(f"{server}/batches/1")
        expect(page.locator("#batch-reflection-text")).to_have_value(
            "업로드 직후 저장한 배치 고찰"
        )

        expect(page.locator("#result-view")).to_have_value("stored")
        expect(
            page.locator('#result-view option[value="stored"]')
        ).to_have_text("당시 실제 적용값")
        expect(page.locator("#result-concentration-heading")).to_have_text(
            "농도 (ng/mL)"
        )
        expect(
            page.locator("#statistics-concentration-heading")
        ).to_have_text("농도 (ng/mL)")
        assert page.locator("#linearity-chart").evaluate(
            "element => element._fullLayout.xaxis.title.text"
        ) == "농도 (ng/mL)"
        assert "analysis_batch_id=1" in page.locator(
            "#dashboard"
        ).get_attribute("data-export-url")
        batch_export = page.locator(
            '[data-batch-export][href*="format=csv"]'
        )
        expect(batch_export).to_be_visible()
        batch_export_href = batch_export.get_attribute("href")
        assert "analysis_batch_id=1" in batch_export_href
        assert "item_ids=" not in batch_export_href
        assert sorted(
            batch_export.evaluate(
                "link => [...new URL(link.href).searchParams.keys()]"
            )
        ) == ["analysis_batch_id", "format", "view"]

        with page.expect_download() as export_download:
            batch_export.click()
        assert export_download.value.suggested_filename.endswith(".csv")

        zero_row = rows.filter(has_text="LOG_1_CH1_20261208_170000.csv")
        calibrated_row = rows.filter(has_text="LOG_2_CH1_20261208_170100.csv")
        failed_row = rows.filter(has_text="LOG_3_CH1_20261208_170200.csv")
        expect(zero_row.locator("td").nth(3)).to_have_text("0")
        expect(calibrated_row.locator("td").nth(4)).to_contain_text("1.2")
        expect(calibrated_row.locator(".result-actions")).to_contain_text(
            re.compile("상세.*원본")
        )
        expect(failed_row).to_contain_text("실패")
        expect(failed_row.locator(".metric-unavailable").first).to_contain_text(
            "실패"
        )
        expect(page.locator(".statistics-panel")).to_contain_text("미산출")

        def fail_projection(route):
            response = route.fetch()
            payload = response.json()
            payload["result"] = None
            payload["error"] = "선택 보기 투영 실패"
            route.fulfill(response=response, json=payload)

        page.route(re.compile(r"/runs/\d+/focus(?:\?.*)?$"), fail_projection)
        calibrated_row.locator("td").nth(2).click()
        expect(page.locator("#focus-status")).to_contain_text(
            "당시 실제 적용 α 1.2"
        )
        expect(page.locator("#focus-warnings")).to_contain_text(
            "선택 보기 투영 실패"
        )
        expect(page.locator("#focus-raw-plot .plotly")).to_be_visible()
        expect(page.locator("#focus-normalized-plot .plotly")).to_be_visible()
        correction_names = page.locator("#focus-normalized-plot").evaluate(
            "element => element.data.map(trace => trace.name)"
        )
        assert any(name.startswith("TEST 실제 α 1.2 적용") for name in correction_names)
        assert "TEST 원시 시간축" not in correction_names

        page.locator("#result-view").select_option("raw")
        expect(page.locator("#focus-status")).to_contain_text(
            "보정 OFF · 당시 실제 적용 α 1.2"
        )
        raw_view_correction_names = page.locator(
            "#focus-normalized-plot"
        ).evaluate("element => element.data.map(trace => trace.name)")
        assert any(
            name.startswith("TEST 실제 α 1.2 적용")
            for name in raw_view_correction_names
        )

        zero_row.locator("td").nth(2).click()
        expect(page.locator("#focus-status")).to_contain_text(
            "당시 실제 적용 α 1"
        )
        expect(page.locator("#focus-normalized-plot")).to_be_hidden()

        assert_responsive_pair(
            page.locator(".linearity-panel"),
            page.locator(".focus-panel"),
            stacked=width <= 900,
        )
        expect(page.locator(".analysis-workspace #bar-chart")).to_be_hidden()

        expect(page.locator("#log-files")).to_be_disabled()
        page.locator("#new-upload").click()
        page.wait_for_url(f"{server}/companies/1/analysis")
        expect(page.locator("#batch-label")).to_have_text("새 배치")
        expect(page.locator("#result-rows tr[data-item-id]")).to_have_count(0)
        expect(page.locator("#log-files")).to_be_enabled()
        assert page.locator("[data-analysis-export]").evaluate_all(
            "elements => elements.length === 4"
            " && elements.every(element => element.hidden)"
        )
        assert page.locator("#batch-history").input_value() == ""
        assert not errors, errors
        browser.close()
