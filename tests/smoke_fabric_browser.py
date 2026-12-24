#!/usr/bin/env python3
"""Exercise Fabric Explorer JavaScript in a real browser (desktop AND mobile).

PR previews contain no validated live timing. In preview mode, inject a strictly
local, visibly synthetic measurement into the published structural report to
catch JS scope/rendering errors without publishing or asserting fake RTL proof.
On main, consume actual source-qualified, offline-collected measurements.
"""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import tempfile

from selenium import webdriver
from selenium.webdriver import ChromeOptions
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import TimeoutException


def embedded(html: str) -> tuple[dict, int, int]:
    start_tag = '<script type="application/json" id="fabric-data">'
    start = html.index(start_tag) + len(start_tag)
    end = html.index("</script>", start)
    return json.loads(html[start:end]), start, end


def fixture_html(html: str) -> str:
    """Synthetic frontend-only timing exercises both renderer paths."""
    report, start, end = embedded(html)
    table = copy.deepcopy(report["latency_table"])
    row = next((r for r in table["rows"] if r.get("route_id")
                and r.get("plane") == "data"), None)
    if row is None:
        raise AssertionError("generated Fabric has no reachable data path")
    stats = {
        "min_cycles": 4, "avg_cycles": 5.5, "max_cycles": 7,
        "n": 3, "reference_clock_period_ps": 10000,
        "run_sha": "f" * 40, "source_equivalence": "fixture_not_real_evidence",
    }
    row["end_to_end_cycles"]["read"] = stats
    route = next(r for r in report["routes"] if r["id"] == row["route_id"])
    common = {"fabric_scope": "synthetic_browser_fixture", "matches_site_source": True,
              "operation": "read", "test_scope": "fixture-target", "source_sha": "f"*40,
              "run_report": "fixture-only.html", "source_equivalence": "fixture"}
    route["one_beat_stage_observations"] = [dict(
        common, sample_count=3, clock_period_ps=10000, end_to_end=stats,
        stage_metrics=[dict(kind="mesh", network=net, request_stats=stats,
                            response_stats=stats, sum_stats=stats)
                       for net in row["network_path"]] +
                      [dict(kind="terminal_axi_service", sum_stats=stats)])]
    route["one_beat_observations"] = [dict(
        common, count=3, min_ps=40000, median_ps=55000, p95_ps=70000, simulator="fixture")]
    table["evidence_coverage"] = {
        "status": "synthetic_frontend_fixture_not_published",
        "current_measured_routes": 1, "current_stage_observations": 1,
        "historical_observations": 0, "total_routes": 64,
    }
    table["reference_clock"] = {
        "measured_period_ps": 10000, "measured_frequency_hz": 100000000,
        "signal": "clk_i", "domain": "soc_single_clock",
    }
    report["latency_table"] = table
    report["latency_scopes"] = {"synthetic_browser_fixture": table}
    payload = json.dumps(report, separators=(",", ":"), allow_nan=False)
    return html[:start] + payload.replace("<", "\\u003c") + html[end:]


def exercise(driver, require_measurement: bool) -> None:
    errors = []
    driver.get_log("browser")  # clear prior page's messages
    wait = WebDriverWait(driver, 25)
    try:
        wait.until(lambda d: d.find_elements(By.CSS_SELECTOR,
                                            "#fabric-latency-table tbody tr"))
    except TimeoutException as exc:
        evidence = driver.execute_script("""return {
                table: document.querySelector('#fabric-latency-table')?.outerHTML.slice(0,400),
                scope: document.querySelector('#fabric-scope')?.value,
                coverage: document.querySelector('#fabric-evidence-coverage')?.textContent,
                embedded: document.querySelector('#fabric-data')?.textContent.length,
                body: document.body.innerText.slice(0,300)
            };""")
        raise AssertionError("Fabric desktop never rendered routes: " +
                             repr(evidence) + " browser console=" +
                             repr(driver.get_log("browser"))) from exc
    summary = driver.find_element(By.ID, "fabric-evidence-coverage").text
    if not summary:
        raise AssertionError("Fabric JS never rendered coverage")
    if require_measurement:
        assert "source-verified routes measured" in summary, summary
        assert "Observed simulation reference:" in driver.find_element(
            By.ID, "fabric-reference-clock").text
        rows = driver.find_elements(By.CSS_SELECTOR,
                                    "#fabric-latency-table .metric-line")
        assert any(" / " in x.text and "n=" in x.text for x in rows), (
            "desktop Fabric table contains no actual numerical min/avg/max")
    driver.find_element(By.ID, "fabric-expand").click()
    driver.execute_script("""
        const report=JSON.parse(document.querySelector('#fabric-data').textContent);
        const plane=document.querySelector('#fabric-plane'),scope=document.querySelector('#fabric-scope');
        function pick(el,value){el.value=value;el.dispatchEvent(new Event('change'))}
        const original=scope.value;
        for(const [name,table] of Object.entries(report.latency_scopes)){
          pick(scope,name);
          for(const key of ['data','config']){
            pick(plane,key);
            const rows=table.rows.filter(r=>r.route_id&&r.plane===key);
            for(const view of ['#fabric-wide-view','#fabric-mobile-view']){
              const boxes=document.querySelectorAll(view+' .fabric-steps');
              if(boxes.length!==rows.length)throw Error('Missing timing rows '+view+' '+name+' '+key);
              rows.forEach((row,i)=>{
                const steps=boxes[i].querySelectorAll('.fabric-step');
                if(steps.length!==3+2*row.network_path.length)throw Error('Wrong hop count '+row.route_id);
                const value=steps[1].children[1].textContent;
                if(Boolean(row.end_to_end_cycles.read)===(value==='unmeasured'))
                  throw Error('Wrong request measurement scope '+row.route_id);
                if(row.access==='R'&&steps[1].children[2].textContent!=='—')
                  throw Error('Read-only route shows write timing');
              });
            }
          }
        }
        pick(plane,'data');pick(scope,original);
    """)
    if require_measurement:
        driver.execute_script("""
          const report=JSON.parse(document.querySelector('#fabric-data').textContent);
          const scope=document.querySelector('#fabric-scope').value;
          const data=report.latency_scopes[scope].rows.filter(r=>r.plane==='data');
          const i=data.findIndex(r=>r.route_id&&r.end_to_end_cycles.read);
          if(i<0)throw Error('Missing measured data route');
          document.querySelectorAll('#fabric-latency-table tbody tr:not(.fabric-step-row)')[i]
            .querySelector('button').click();
        """)
        detail = driver.find_element(By.ID, "fabric-route").text
        assert "View measured CI run" in detail and "Open original run report" in detail, detail
    for entry in driver.get_log("browser"):
        if entry.get("level") == "SEVERE":
            errors.append(entry.get("message"))
    assert not errors, "Fabric desktop JS exception: " + repr(errors)
    driver.set_window_size(390, 850)
    driver.refresh()
    try:
        wait.until(lambda d: d.find_elements(By.CSS_SELECTOR,
                                            "#fabric-mobile-routes details"))
    except TimeoutException as exc:
        raise AssertionError(
            "Fabric mobile never rendered route cards: coverage=" +
            repr(driver.find_element(By.ID, "fabric-evidence-coverage").text) +
            " console=" + repr(driver.get_log("browser"))) from exc
    if require_measurement:
        visible = driver.find_elements(By.CSS_SELECTOR,
                                       "#fabric-mobile-routes .fabric-mobile-metric-value")
        assert any(" / " in cell.text for cell in visible), (
            "mobile Fabric cards contain no numerical min/avg/max")
    for entry in driver.get_log("browser"):
        if entry.get("level") == "SEVERE":
            errors.append(entry.get("message"))
    driver.find_element(By.ID, "fabric-expand").click()
    assert driver.find_element(By.CSS_SELECTOR, "#fabric-mobile-routes .fabric-steps").is_displayed()
    assert not errors, "Fabric mobile JS exception: " + repr(errors)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page", type=Path,
                        default=Path(".tools/pages-site/fabric.html"))
    parser.add_argument("--main-evidence", action="store_true",
                        help="require actual current-source measured values, no fixtures")
    args = parser.parse_args()
    source = args.page.read_text(encoding="utf-8")
    original, _, _ = embedded(source)
    coverage = original["latency_table"]["evidence_coverage"]
    # For main, fail instead of falsely passing the deployment without
    # source-qualified measurements. For a PR, test rendering with a mock.
    if args.main_evidence:
        assert coverage["current_measured_routes"] > 0, (
            "main Fabric report lacks current source-qualified measurement")
        html = source
    else:
        html = fixture_html(source)
    options = ChromeOptions()
    for flag in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
                 "--disable-gpu", "--window-size=1400,920"):
        options.add_argument(flag)
    options.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    with tempfile.TemporaryDirectory(prefix="fabric-browser-") as temp:
        page = Path(temp) / "fabric.html"
        page.write_text(html, encoding="utf-8")
        with webdriver.Chrome(options=options) as browser:
            browser.set_window_size(1400, 920)
            browser.get(page.resolve().as_uri())
            exercise(browser, True)
            print("PASS Fabric Explorer actual browser: desktop/mobile numerical "
                  "latency, clock, coverage and zero uncaught JS errors "
                  + ("(current-source evidence)" if args.main_evidence
                     else "(synthetic local UI fixture; not RTL proof)"))


if __name__ == "__main__":
    main()
