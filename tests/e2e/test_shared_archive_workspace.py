from threading import Thread
from urllib.parse import parse_qs, urlparse
import json

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from indexcal import create_app


@pytest.fixture
def server(tmp_path):
    app = create_app({
        "DATA_DIR": tmp_path,
        "SECRET_KEY": "shared-archive-browser-key",
        "SESSION_COOKIE_SECURE": False,
        "TESTING": True,
    })
    httpd = make_server("127.0.0.1", 0, app, threaded=True)
    worker = Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        worker.join()


def _snapshot(
    copy_id,
    company_id,
    company_name,
    concentration,
    unit,
    value,
    *,
    basis_id,
    gamma,
    measurement_time,
    measurement_time_status,
    measurement_timezone=None,
    analysis_version="analysis-frozen-v1",
):
    known_basis = basis_id is not None
    snapshot = {
        "company_name": company_name,
        "batch_id": company_id * 10,
        "source_id": 100 + copy_id,
        "run_id": 200 + copy_id,
        "filename": f"LOG_{copy_id:08d}_CH1_20261208_170000.csv",
        "serial": f"{copy_id:08d}",
        "channel": "CH1",
        "concentration": concentration,
        "unit": unit,
        "result": {
            "index_original": value,
            "index_t50": value + 0.25,
            "index_auc": value + 0.5,
        },
        "repairs": [],
        "alpha_mode": "manual",
        "revision_id": copy_id,
        "version": analysis_version,
        "experimental": {
            "index_k_adjusted": value + 0.1,
            "index_soft_k": value + 0.2,
            # A legacy nested value must not be promoted to a known v2 basis.
            "gamma": gamma if known_basis else 0.99,
            "soft_lambda": 1.5 if known_basis else 9.9,
            "method_version": "nested-legacy",
        },
        "measurement_time": measurement_time,
        "measurement_timezone": measurement_timezone,
        "measurement_time_status": measurement_time_status,
        "notebook": {
            "analyte": "TnI",
            "record": {
                "sample_type": "혈청",
                "sample_id": f"S-{copy_id}",
                "sample_lot": "LOT-A",
                "detector": "공개 검출 항체",
                "detector_concentration": 2.5,
                "detector_unit": "µg/mL",
                "program": "공개 프로그램",
                "notes": "비공개 노트",
                "wells": [{"well": "A1", "notes": "비공개 웰 노트"}],
            },
        },
        "batch_memo": f"공개 메모 {company_name}",
        "reflection": "비공개 고찰",
        "registered_at": "2027-01-02T03:04:05+00:00",
        "current_basis": {"gamma": 0.88},
    }
    if known_basis:
        snapshot.update({
            "shared_snapshot_version": 2,
            "alpha": 1.1 + company_id / 10,
            "gamma": gamma,
            "soft_lambda": 1.5 + company_id / 10,
            "method_version": f"frozen-method-{company_id}",
            "basis_id": basis_id,
        })
    else:
        snapshot.update({"shared_snapshot_version": 1})
    return snapshot


def _archive_rows():
    rows = []
    copy_id = 1
    for company_id, company_name, basis_id, gamma, offset in (
        (1, "연구실 A", 11, 0.2, 0.0),
        (2, "연구실 B", 22, 0.4, 0.5),
    ):
        for concentration in (0, 1, 2):
            status = "known"
            measurement_time = f"2026-12-08T17:0{concentration}:00+09:00"
            timezone = "+09:00"
            if company_id == 2 and concentration == 0:
                status = "timezone_unknown"
                measurement_time = "2026-12-08T17:00:00"
                timezone = None
            snapshot = _snapshot(
                copy_id,
                company_id,
                company_name,
                concentration,
                "ng/L",
                concentration + 1 + offset,
                basis_id=basis_id,
                gamma=gamma,
                measurement_time=measurement_time,
                measurement_time_status=status,
                measurement_timezone=timezone,
                analysis_version=(
                    "analysis-frozen-v2"
                    if company_id == 1 and concentration == 2
                    else "analysis-frozen-v1"
                ),
            )
            rows.append(_row(copy_id, company_id, snapshot))
            copy_id += 1

    tiny = _snapshot(
        copy_id,
        1,
        "연구실 A",
        1e-5,
        "ng/L",
        1.00001,
        basis_id=11,
        gamma=0.2,
        measurement_time="2026-12-08T17:00:01+09:00",
        measurement_time_status="known",
        measurement_timezone="+09:00",
    )
    rows.append(_row(copy_id, 1, tiny))
    copy_id += 1

    unknown = _snapshot(
        copy_id,
        2,
        "연구실 B",
        3,
        "ng/L",
        4.8,
        basis_id=None,
        gamma=None,
        measurement_time=None,
        measurement_time_status="time_unknown",
    )
    rows.append(_row(copy_id, 2, unknown))
    copy_id += 1

    other_unit = _snapshot(
        copy_id,
        1,
        "연구실 A",
        0,
        "µg/L",
        0.7,
        basis_id=11,
        gamma=0.2,
        measurement_time="2026-12-08T17:10:00+09:00",
        measurement_time_status="known",
        measurement_timezone="+09:00",
    )
    rows.append(_row(copy_id, 1, other_unit))
    return rows


def _row(copy_id, company_id, snapshot):
    return {
        "id": copy_id,
        "company_id": company_id,
        "batch_id": snapshot["batch_id"],
        "source_id": snapshot["source_id"],
        "run_id": snapshot["run_id"],
        "analyte": "TnI",
        "sha256": f"{copy_id:064x}",
        "snapshot": snapshot,
        "created_at": snapshot["registered_at"],
    }


def _install_archive_api(page, rows, observed_queries):
    def records(route):
        query = parse_qs(urlparse(route.request.url).query)
        observed_queries.append(query)
        analyte = query.get("analyte", [None])[0]
        selected = [row for row in rows if analyte in (None, "", row["analyte"])]

        concentrations = {}
        for row in selected:
            snapshot = row["snapshot"]
            concentrations[(snapshot["concentration"], snapshot["unit"])] = {
                "value": snapshot["concentration"],
                "unit": snapshot["unit"],
            }

        concentration_text = query.get("concentration", [None])[0]
        concentration = float(concentration_text) if concentration_text is not None else None
        unit = query.get("unit", [None])[0]
        concentration_rows = [
            row for row in selected
            if concentration is None or row["snapshot"]["concentration"] == concentration
        ]
        if unit is not None:
            concentration_rows = [row for row in concentration_rows if row["snapshot"]["unit"] == unit]

        laboratories = {}
        for row in concentration_rows:
            laboratories[row["company_id"]] = row["snapshot"]["company_name"]
        company_text = query.get("company_id", [None])[0]
        company_id = int(company_text) if company_text is not None else None
        filtered = [
            row for row in concentration_rows
            if company_id is None or row["company_id"] == company_id
        ]
        payload = {
            "analytes": ["TnI"],
            "concentrations": sorted(
                concentrations.values(),
                key=lambda item: (item["value"], item["unit"]),
            ),
            "laboratories": [
                {"company_id": key, "name": laboratories[key]}
                for key in sorted(laboratories)
            ],
            "filters": {
                "analyte": analyte,
                "concentration": concentration,
                "unit": unit,
                "company_id": company_id,
            },
            "rows": filtered,
        }
        route.fulfill(
            status=200,
            content_type="application/json; charset=utf-8",
            body=json.dumps(payload, ensure_ascii=False),
        )

    def copy_detail(route):
        copy_id = int(urlparse(route.request.url).path.rstrip("/").split("/")[-1])
        row = next(row for row in rows if row["id"] == copy_id)
        route.fulfill(
            status=200,
            content_type="application/json; charset=utf-8",
            body=json.dumps(row["snapshot"], ensure_ascii=False),
        )

    page.route("**/shared/records*", records)
    page.route("**/shared/copies/*", copy_detail)


def test_shared_comparison_distinguishes_missing_statistics_and_keeps_archive_error(server):
    rows = _archive_rows()
    observed_queries = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.route("**/static/statistics.js*", lambda route: route.abort())
        _install_archive_api(page, rows, observed_queries)

        page.goto(server + "/shared")
        expect(page.locator("[data-comparison-valid]")).to_have_text("9/9개 · 그래프 9개")
        known_series = page.locator('[data-comparison-series] tr[data-basis-status="known"]')
        expect(known_series.first).to_contain_text("통계 기능 없음")
        expect(known_series.first).not_to_contain_text("자료 부족")
        expect(page.locator("[data-unit-chart] svg.main-svg").first).to_be_visible()
        marker_points = page.locator("[data-unit-chart]").evaluate_all(
            "charts => charts.reduce((total, chart) => total + "
            "chart.data.filter(trace => trace.mode === 'markers')"
            ".reduce((count, trace) => count + trace.x.length, 0), 0)"
        )
        assert marker_points == 9

        page.unroute("**/shared/records*")
        page.route(
            "**/shared/records*",
            lambda route: route.fulfill(
                status=503,
                content_type="application/json; charset=utf-8",
                body=json.dumps({"error": "공동 자료 조회 실패"}, ensure_ascii=False),
            ),
        )
        page.locator("#shared-concentration-filter").select_option(label="0 ng/L")
        comparison_status = page.locator("[data-comparison-status]")
        expect(comparison_status).to_have_text("목록을 불러오지 못해 그래프를 표시할 수 없습니다.")
        page.locator("[data-comparison-metric]").select_option("index_k_adjusted")
        expect(comparison_status).to_have_text("목록을 불러오지 못해 그래프를 표시할 수 없습니다.")
        assert page.evaluate("window.IndexCalSharedRecords.getState().phase") == "error"
        browser.close()


def test_disappeared_archive_options_refetch_before_publishing_rows(server):
    rows = _archive_rows()
    observed_queries = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script(
            """
            window.__archiveStates = [];
            document.addEventListener('indexcal:shared-records', event => {
              window.__archiveStates.push({
                phase: event.detail.phase,
                ids: event.detail.rows.map(row => row.id),
                filters: event.detail.filters,
              });
            });
            """
        )
        _install_archive_api(page, rows, observed_queries)

        page.goto(server + "/shared")
        table_rows = page.locator("[data-shared-rows] tr[data-copy-id]")
        expect(table_rows).to_have_count(9)
        page.locator("#shared-concentration-filter").select_option(label="1 ng/L")
        expect(table_rows).to_have_count(2)

        page.evaluate("window.__archiveStates = []")
        rows[:] = [
            row for row in rows
            if not (row["company_id"] == 2 and row["snapshot"]["concentration"] == 1)
        ]
        page.locator("#shared-laboratory-filter").select_option(label="연구실 B")
        expect(table_rows).to_have_count(1)
        expect(table_rows).to_contain_text("연구실 A")
        expect(page.locator("[data-comparison-count]")).to_have_text("1개 사본")
        assert page.locator("#shared-laboratory-filter").input_value() == ""
        query = parse_qs(urlparse(page.url).query)
        assert query["concentration"] == ["1"]
        assert query["unit"] == ["ng/L"]
        assert "company_id" not in query
        ready_states = page.evaluate(
            "window.__archiveStates.filter(state => state.phase === 'ready')"
        )
        assert [state["ids"] for state in ready_states] == [[2]]

        page.evaluate("window.__archiveStates = []")
        rows[:] = [
            row for row in rows
            if not (
                row["snapshot"]["concentration"] == 2
                and row["snapshot"]["unit"] == "ng/L"
            )
        ]
        page.locator("#shared-concentration-filter").select_option(label="2 ng/L")
        expect(table_rows).to_have_count(6)
        expect(page.locator("[data-comparison-count]")).to_have_text("6개 사본")
        assert page.locator("#shared-concentration-filter").input_value() == ""
        assert page.locator("#shared-laboratory-filter").input_value() == ""
        query = parse_qs(urlparse(page.url).query)
        assert query == {"analyte": ["TnI"]}
        ready_states = page.evaluate(
            "window.__archiveStates.filter(state => state.phase === 'ready')"
        )
        assert len(ready_states) == 1
        assert ready_states[0]["ids"] == [row["id"] for row in rows]
        assert ready_states[0]["filters"]["concentration"] is None
        expect(page.locator("[data-unit-chart] svg.main-svg").first).to_be_visible()
        marker_points = page.locator("[data-unit-chart]").evaluate_all(
            "charts => charts.reduce((total, chart) => total + "
            "chart.data.filter(trace => trace.mode === 'markers')"
            ".reduce((count, trace) => count + trace.x.length, 0), 0)"
        )
        assert marker_points == len(rows)
        assert observed_queries[-1] == {"analyte": ["TnI"]}
        browser.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_shared_archive_filters_frozen_series_and_responsive_detail(server, width):
    rows = _archive_rows()
    observed_queries = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        _install_archive_api(page, rows, observed_queries)

        page.goto(server + "/shared")
        table_rows = page.locator("[data-shared-rows] tr[data-copy-id]")
        expect(table_rows).to_have_count(9)
        expect(page.locator("[data-comparison-count]")).to_have_text("9개 사본")
        expect(page.locator("[data-unit-chart]")).to_have_count(2)
        expect(page.locator('[data-unit-chart="ng/L"] svg.main-svg').first).to_be_visible()
        expect(page.locator('[data-unit-chart="µg/L"] svg.main-svg').first).to_be_visible()

        ng_traces = page.locator('[data-unit-chart="ng/L"]').evaluate(
            "chart => chart.data.map(trace => ({name: trace.name, mode: trace.mode}))"
        )
        assert sum(trace["mode"] == "lines" for trace in ng_traces) == 2
        assert any("연구실 A" in trace["name"] and "γ 0.2" in trace["name"] for trace in ng_traces)
        assert any("연구실 B" in trace["name"] and "γ 0.4" in trace["name"] for trace in ng_traces)
        assert any(
            "연구실 A" in trace["name"]
            and "계산 frozen-method-1" in trace["name"]
            and "분석 analysis-frozen-v1" in trace["name"]
            and trace["mode"] == "lines"
            for trace in ng_traces
        )
        assert any(
            "연구실 A" in trace["name"]
            and "분석 analysis-frozen-v2" in trace["name"]
            and trace["mode"] == "markers"
            for trace in ng_traces
        )
        assert not any(
            "분석 analysis-frozen-v2" in trace["name"] and trace["mode"] == "lines"
            for trace in ng_traces
        )
        assert any("계산 기준 미상" in trace["name"] for trace in ng_traces)
        legends = page.locator('.shared-chart-legend-item')
        expect(legends.first).to_be_visible()
        assert all(legend.evaluate('''el => {
          const plot = el.closest('ul').previousElementSibling;
          const label = el.lastElementChild.textContent;
          const trace = plot.data.find(candidate => candidate.mode === 'markers' && candidate.name === label);
          return trace?.marker.color === el.style.getPropertyValue('--series-color') &&
            el.lastElementChild.scrollWidth <= el.lastElementChild.clientWidth + 1;
        }''') for legend in legends.all())
        assert not any(
            trace["mode"] == "lines" and "계산 기준 미상" in trace["name"]
            for trace in ng_traces
        )
        expect(page.locator('[data-comparison-series] tr[data-basis-status="unknown"]')).to_contain_text("회귀 제외")
        expect(page.locator(".shared-records-table")).to_contain_text("γ 0.2")
        expect(page.locator(".shared-records-table")).not_to_contain_text("0.88")
        expect(page.locator('[data-measurement-status="timezone_unknown"]')).to_contain_text("시간대 미상")
        expect(page.locator('[data-measurement-status="time_unknown"]')).to_contain_text("측정 시각 미상")
        assert page.locator("[data-comparison-save], [data-comparison-preview]").count() == 0

        first = page.locator('[data-shared-rows] tr[data-copy-id="1"]')
        first.get_by_role("button", name="상세 · 원본").click()
        detail = page.locator("[data-shared-detail]")
        expect(detail).to_be_visible()
        expect(page.locator("[data-detail-summary]")).to_contain_text("기준 #11")
        expect(page.locator("[data-detail-summary]")).to_contain_text("γ 0.2")
        expect(page.locator("[data-detail-summary] dl").filter(has_text="농도")).to_contain_text("0 ng/L")
        expect(page.locator("[data-detail-notebook]")).to_contain_text("공개 메모 연구실 A")
        expect(detail).not_to_contain_text("비공개 노트")
        expect(detail).not_to_contain_text("비공개 웰 노트")
        expect(detail).not_to_contain_text("비공개 고찰")

        page.locator("#shared-concentration-filter").select_option(label="0.00001 ng/L")
        expect(table_rows).to_have_count(1)
        expect(table_rows.locator("td:nth-child(5)")).to_contain_text("0.00001")
        table_rows.get_by_role("button", name="상세 · 원본").click()
        concentration_detail = page.locator("[data-detail-summary] dl").filter(has_text="농도")
        expect(concentration_detail).to_contain_text("0.00001 ng/L")
        assert any(
            query.get("concentration") == ["0.00001"] and query.get("unit") == ["ng/L"]
            for query in observed_queries
        )

        page.locator("#shared-concentration-filter").select_option(label="0 ng/L")
        expect(table_rows).to_have_count(2)
        expect(page.locator("[data-comparison-count]")).to_have_text("2개 사본")
        expect(page.locator("[data-unit-chart]")).to_have_count(1)
        expect(detail).to_be_hidden()
        page.locator("#shared-laboratory-filter").select_option(label="연구실 B")
        expect(table_rows).to_have_count(1)
        expect(table_rows).to_contain_text("연구실 B")
        expect(table_rows.locator('[data-measurement-status="timezone_unknown"]')).to_contain_text("시간대 미상")
        assert any(query.get("concentration") == ["0"] and query.get("unit") == ["ng/L"] for query in observed_queries)
        assert any(query.get("company_id") == ["2"] for query in observed_queries)

        page.locator("#shared-concentration-filter").select_option("")
        expect(table_rows).to_have_count(9)
        page.locator("#shared-laboratory-filter").select_option(label="연구실 B")
        expect(table_rows).to_have_count(4)
        expect(table_rows.locator('[data-measurement-status="time_unknown"]')).to_have_count(1)
        expect(page.locator('[data-comparison-series] tr[data-basis-status="unknown"]')).to_have_count(1)
        lab_b_traces = page.locator('[data-unit-chart="ng/L"]').evaluate(
            "chart => chart.data.map(trace => ({name: trace.name, mode: trace.mode}))"
        )
        assert sum(trace["mode"] == "lines" for trace in lab_b_traces) == 1

        unknown = page.locator('[data-shared-rows] tr[data-copy-id="8"]')
        unknown.get_by_role("button", name="상세 · 원본").click()
        measurement_detail = page.locator("[data-detail-summary] dl").filter(has_text="측정 시각")
        expect(measurement_detail).to_contain_text("측정 시각 미상")
        expect(measurement_detail).not_to_contain_text("2027")
        expect(page.locator("[data-detail-summary]")).to_contain_text("계산 기준 미상")
        expect(page.locator("[data-detail-provenance]")).not_to_contain_text("0.99")

        page.wait_for_function("document.documentElement.scrollWidth <= window.innerWidth + 1")
        assert errors == []
        browser.close()
