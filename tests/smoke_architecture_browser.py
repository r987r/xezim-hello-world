#!/usr/bin/env python3
"""Visual browser smoke test of published self-contained hierarchical explorer.

Requires selenium and the Chrome/Chromedriver pair available on GitHub's
Ubuntu runner. Captures views for reviewer QA; validates actual SVG DOM
and drilled-down router structures, not just static HTML presence.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from urllib.parse import parse_qs, urlsplit

from selenium import webdriver
from selenium.webdriver import ChromeOptions
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page",type=Path,default=Path(".tools/pages-site/explorer.html"))
    parser.add_argument("--screenshots",type=Path,default=Path(".tools/architecture-screenshots"))
    args=parser.parse_args()
    args.screenshots.mkdir(parents=True,exist_ok=True)
    options=ChromeOptions()
    for flag in ("--headless=new","--no-sandbox","--disable-dev-shm-usage",
                 "--disable-gpu","--window-size=1600,1000"):
        options.add_argument(flag)
    with webdriver.Chrome(options=options) as driver:
        driver.get(args.page.resolve().as_uri())
        wait=WebDriverWait(driver,20)
        wait.until(lambda d:"SYSTEM-ON-CHIP" in d.find_element(By.ID,"arch-svg").text)
        semantic=json.loads((args.page.resolve().parent/"data/design-a-semantic-diff.json").read_text())
        driver.execute_script("document.getElementById('arch-historical-port-comparison').open=true")
        rows=driver.find_elements(By.CSS_SELECTOR,'#arch-semantic-comparison table[data-semantic-category="ports"] tbody tr')
        assert len(rows)==sum(len(semantic["ports"][key]) for key in ("added","removed","changed")), "missing actual port changes"
        historical=driver.find_element(By.ID,"arch-historical-port-comparison")
        links=[link.get_attribute("href") for link in historical.find_elements(By.CSS_SELECTOR,"a")]
        for side in ("before","after"):
            source=semantic[side]
            assert any(f"/actions/runs/{source['run_id']}/attempts/{source['attempt']}" in link for link in links), "wrong semantic CI source"
        if not semantic["parameter_selection"]["matches_simulation_parameters"]:
            assert "standalone hardware-top defaults" in historical.text
        driver.execute_script("""
            document.querySelector('#arch-semantic-comparison table[data-semantic-category="direct_bindings"]')
              .closest('details').open=true;
        """)
        bindings=driver.find_elements(By.CSS_SELECTOR,'#arch-semantic-comparison table[data-semantic-category="direct_bindings"] tbody tr')
        assert len(bindings)==len(semantic["direct_bindings"]["before"].keys()|semantic["direct_bindings"]["after"].keys())
        dfi = semantic.get('dfi_boundary', {})
        if dfi.get('status') == 'unavailable':
            available = [dfi[stage] for stage in ('before', 'after')
                         if dfi.get(stage, {}).get('status') == 'available']
            dfi_rows = driver.find_elements(By.CSS_SELECTOR, '#arch-semantic-comparison table[data-semantic-category="dfi_aliases"] tbody tr')
            assert len(dfi_rows) == sum(len(side['values']) for side in available), 'missing original DFI alias rows'
            if available:
                driver.execute_script("""
                    document.querySelector('#arch-semantic-comparison table[data-semantic-category="dfi_aliases"]')
                      .closest('details').open=true;
                """)
                text = historical.text
                assert 'passive observation only' in text and 'no native consumer' in text
                assert 'physical DDR operation' in text
        record=json.loads((args.page.resolve().parent/'data/design-a-historical-ports.json').read_text())
        if 'qualification' in record:
            driver.execute_script("document.getElementById('arch-rtl-negative-replay').open=true")
            negative=driver.find_element(By.ID,'arch-rtl-negative-replay').text
            for side in ('default','opt_in'):
                for case in record[side]['rtl_negative_replay']['cases']:
                    assert case['name'] in negative and case['reverified_diagnostic'] in negative
            examples = record['focused_review_examples']
            assert examples == json.loads((args.page.resolve().parent/'data/focused-review-examples.json').read_text())
            assert examples['source_head'] == record['qualification']['tested_head']
            driver.execute_script("document.getElementById('arch-focused-review-examples').open=true")
            example_panel = driver.find_element(By.ID, 'arch-focused-review-examples')
            example_text = example_panel.text.lower()
            assert 'compiler' in example_text and 'fixture' in example_text and 'historical' in example_text
            example_links = [item.get_attribute('href') for item in example_panel.find_elements(By.CSS_SELECTOR, 'a')]
            assert any('/actions/runs/' + str(record['qualification']['comparison_run_id']) + '/attempts/' in url
                       for url in example_links), 'focused examples lost original CI run link'
        driver.execute_script("document.getElementById('arch-historical-port-comparison').open=false")
        directory=driver.find_element(By.ID,"arch-directory")
        directory_labels=directory.text
        for subsystem in ("compute0","compute1","memory0","pcie0","ethernet0"):
            assert subsystem in directory_labels, f"missing subsystem directory entry: {subsystem}"
        for network in ("global_data","global_config","compute0_local_data",
                        "compute0_local_config","pcie0_local_data","ethernet0_local_config"):
            assert network in directory_labels, f"missing NoC directory entry: {network}"
        # Exercise directory navigation, not just presence of labels.
        driver.execute_script("""
            const b=[...document.querySelectorAll('#arch-directory button')]
              .find(x=>x.textContent.includes('memory0_local_data'));
            if(!b)throw new Error('missing memory-local NoC shortcut');
            b.click();
        """)
        assert "memory0_local_data" in driver.find_element(By.ID,"arch-crumbs").text
        driver.execute_script("""
            document.querySelector('#arch-crumbs button').click();
        """)
        assert "GLOBAL FABRIC" in driver.find_element(By.ID,"arch-svg").text
        assert "COMPUTE0" in driver.find_element(By.ID,"arch-svg").text
        assert "MEMORY0" in driver.find_element(By.ID,"arch-svg").text
        # The overview must not be tiny merely because the tall diagram
        # cannot fit the viewport height. The viewport scrolls vertically.
        visible_width=driver.execute_script(
            "return document.getElementById('arch-svg').getBoundingClientRect().width")
        assert visible_width>1100, f"desktop architecture scaled too small: {visible_width}"
        # The same generated topology must reflect the *selected* RTL/test
        # actor manifest, not a stale boot-only DMA placeholder.
        assert driver.find_element(By.ID,"arch-profile").get_attribute("value")=="chip-dma"
        assert "Real PULP iDMA RTL" in driver.find_element(By.ID,"arch-svg").text
        assert "AXI RAM model" in driver.find_element(By.ID,"arch-svg").text
        driver.execute_script(
            """const p=document.getElementById('arch-profile');
               p.value='chip-boot';p.dispatchEvent(new Event('change',{bubbles:true}));""")
        assert "AXI verification BFM" in driver.find_element(By.ID,"arch-svg").text
        driver.execute_script(
            """const p=document.getElementById('arch-profile');
               p.value='chip-dma';p.dispatchEvent(new Event('change',{bubbles:true}));""")
        driver.save_screenshot(str(args.screenshots/"01-full-chip.png"))

        def dblclick_by_label(label):
            driver.execute_script(
                """const node=[...document.querySelectorAll('#arch-svg .arch-click')]
                     .find(n=>n.getAttribute('aria-label')===arguments[0]);
                   if(!node)throw new Error('not clickable: '+arguments[0]);
                   node.dispatchEvent(new MouseEvent('dblclick',{bubbles:true}));""",label)

        dblclick_by_label("compute0")
        wait.until(lambda d:"compute0" in d.find_element(By.ID,"arch-crumbs").text.lower() and "SUBSYSTEM COMPOSITION" in d.find_element(By.ID,"arch-svg").text)
        assert "LOCAL FABRICS" in driver.find_element(By.ID,"arch-svg").text
        driver.save_screenshot(str(args.screenshots/"02-compute0-composition.png"))

        # An ordinary IP must open its nested compiler-parsed implementation.
        dblclick_by_label("compute0.cpu")
        wait.until(lambda d:"IP COMPOSITION" in d.find_element(By.ID,"arch-svg").text)
        assert "picorv32_cpu_adapter" in driver.find_element(By.ID,"arch-svg").text, driver.find_element(By.ID,"arch-svg").text[:1500]
        driver.save_screenshot(str(args.screenshots/"03-compute0-cpu-ip.png"))
        driver.execute_script(
            """const b=[...document.querySelectorAll("#arch-crumbs button")]
               .find(b=>b.textContent==="compute0");if(!b)throw new Error("missing breadcrumb");b.click();""")
        dblclick_by_label("compute0_local_data")
        wait.until(lambda d:"compute0_local_data" in d.find_element(By.ID,"arch-crumbs").text and "FLOONOC ROUTERS" in d.find_element(By.ID,"arch-svg").text)
        mesh=driver.find_element(By.ID,"arch-svg").text
        assert "9 routers" in mesh
        assert len(driver.find_elements(By.XPATH,
            "//*[name()='svg' and @id='arch-svg']//*[name()='text' and text()='ROUTER']"))==9
        driver.save_screenshot(str(args.screenshots/"03-compute0-data-mesh.png"))

        driver.execute_script(
            """const e=document.getElementById('ex-endpoint');
               e.value='compute0_local_data.cpu';
               e.dispatchEvent(new Event('change',{bubbles:true}));""")
        driver.execute_script("document.getElementById('arch-signals').open=true")
        wait.until(lambda d: "awaddr" in d.find_element(By.ID,"ex-signal-rows").text)
        rows=driver.find_element(By.ID,"ex-signal-rows").text
        assert "awaddr" in rows and "araddr" in rows and "rdata" in rows
        # Synthetic monitor evidence checks the browser UI without publishing
        # fake CI records or relying on PR-preview historical run availability.
        with tempfile.TemporaryDirectory() as scratch:
            original=args.page.read_text()
            synthetic={
                'run_id':12345,'attempt':1,'target':'chip-pcie-host',
                'source_sha':'b'*40,'recorded_at':'2026-11-06T00:00:00Z',
                'passed':True,'workflow':'PCIe0 integrated test',
                'report_path':'runs/12345/chip-pcie-host/protocols.html',
                'axi_report_path':'runs/12345/chip-pcie-host/report.html',
                'raw_path':'runs/12345/chip-pcie-host/protocol-transactions.json',
                'links':{'capture_complete':True,'sources':[
                    {'source':'pcie0.rx_req','protocol':'pcie',
                     'role':'target','clock_domain':'soc_single_clock',
                     'implementation':'upstream_pcieifframe','count':1,
                     'operations':{'mem_read':1},
                     'preview':[{'kind':'transaction','operation':'mem_read',
                                 'id':'02:3','start_ps':1000,'end_ps':3000,
                                 'status':'complete',
                                 'fields':{'tag':'0x3','address':'0x4000',
                                           'length_dw':1,'header_hex':'0x123'}}]}]}}
            marker='<script type="application/json" id="arch-embedded-protocol-links">'
            start=original.index(marker)+len(marker)
            end=original.index('</script>',start)
            copied=Path(scratch)/'explorer.html'
            synthetic_ddr={
                'run_id':67890,'attempt':1,'target':'ddr4-standalone',
                'source_sha':'c'*40,'recorded_at':'2026-11-06T00:01:00Z',
                'passed':True,'workflow':'DDR4 verified foundation',
                'report_path':'runs/67890/ddr4-standalone/protocols.html',
                'axi_report_path':'runs/67890/ddr4-standalone/report.html',
                'raw_path':'runs/67890/ddr4-standalone/protocol-transactions.json',
                'links':{'capture_complete':True,'sources':[
                    {'source':'memory0.ddr0.dfi','protocol':'dfi',
                     'role':'link','clock_domain':'ddr_source_clk',
                     'implementation':'litedram_flat_dfi_probe','count':2,
                     'operations':{'rd':1,'wr':1},
                     'preview':[{'kind':'event','operation':'rd',
                                 'id':None,'start_ps':45000,'end_ps':45000,
                                 'status':'observed',
                                 'fields':{'bank':2,'dfi_phase':3,'address':128}}]}]}}
            # A separate test in the same workflow attempt, with a capture
            # owned by the same architecture node, must not select the first.
            peer=deepcopy(synthetic)
            peer_id="verilator/soc-pcie-outbound/endpoint-dma-write/ci-12345-a1-012345abcdef"
            peer_path="runs/"+peer_id
            peer.update(target="chip-pcie-outbound",canonical_id=peer_id,
                        report_path=peer_path+"/protocols.html",
                        axi_report_path=peer_path+"/report.html",
                        raw_path=peer_path+"/protocol-transactions.json")
            peer["links"]["sources"][0]["preview"][0]["fields"]["address"]="0x8000"
            copied.write_text(original[:start]+json.dumps([synthetic,peer,synthetic_ddr])+
                              original[end:])
            driver.get(copied.as_uri())
            wait.until(lambda d:"SYSTEM-ON-CHIP" in d.find_element(By.ID,"arch-svg").text)
            dblclick_by_label("pcie0")
            wait.until(lambda d:"pcie0" in d.find_element(By.ID,"arch-crumbs").text.lower())
            dblclick_by_label("pcie0.ip")
            wait.until(lambda d:"IP COMPOSITION" in d.find_element(By.ID,"arch-svg").text)
            traffic=driver.find_element(By.ID,"arch-link-traffic")
            assert traffic.is_displayed(), "verified TLP traffic inspector hidden"
            assert "mem_read" in driver.find_element(By.ID,"arch-traffic-rows").text
            assert "0x4000" in driver.find_element(By.ID,"arch-traffic-rows").text
            detail=driver.find_element(By.CSS_SELECTOR,
                "#arch-traffic-actions a").get_attribute("href")
            assert "protocol=pcie" in detail and "source=pcie0.rx_req" in detail
            driver.save_screenshot(str(args.screenshots/"04-pcie-verified-tlp-link.png"))
            select=driver.find_element(By.ID,"arch-traffic-run")
            options=select.find_elements(By.TAG_NAME,"option")
            assert len(options)==2
            assert "Historical: chip-pcie-host" in options[0].text
            assert peer_id in options[1].text
            assert len({o.get_dom_attribute("value") for o in options})==2
            driver.execute_script("""
                const s=arguments[0];s.selectedIndex=1;s.dispatchEvent(new Event("change"));
                // The monitor handler must resolve the same selected run.
                document.getElementById("arch-traffic-source").dispatchEvent(new Event("change"));
                """,select)
            assert "0x8000" in driver.find_element(By.ID,"arch-traffic-rows").text
            assert "0x4000" not in driver.find_element(By.ID,"arch-traffic-rows").text
            assert peer_id in driver.find_element(By.ID,"arch-traffic-context").text
            deep,raw,report=[a.get_attribute("href") for a in
                              driver.find_elements(By.CSS_SELECTOR,"#arch-traffic-actions a")]
            assert parse_qs(urlsplit(deep).query)=={
                "run":["12345-1/chip-pcie-outbound"],"protocol":["pcie"],"source":["pcie0.rx_req"]}
            assert raw.endswith(peer_path+"/protocol-transactions.json")
            assert report.endswith(peer_path+"/report.html")
            driver.execute_script("""
                const s=arguments[0];s.selectedIndex=0;s.dispatchEvent(new Event("change"));
                """,select)
            assert "0x4000" in driver.find_element(By.ID,"arch-traffic-rows").text
            driver.get(copied.as_uri())
            wait.until(lambda d:"SYSTEM-ON-CHIP" in d.find_element(By.ID,"arch-svg").text)
            dblclick_by_label("memory0")
            wait.until(lambda d:"memory0" in d.find_element(By.ID,"arch-crumbs").text.lower())
            dblclick_by_label("memory0.ddr0")
            wait.until(lambda d: d.find_element(By.ID,"arch-link-traffic").is_displayed())
            assert "ddr_source_clk" in driver.find_element(By.ID,"arch-traffic-context").text
            assert "rd" in driver.find_element(By.ID,"arch-traffic-rows").text
            assert "dfi" in driver.find_element(By.ID,"arch-traffic-source").text
            detail=driver.find_element(By.CSS_SELECTOR,
                "#arch-traffic-actions a").get_attribute("href")
            assert "protocol=dfi" in detail and "source=memory0.ddr0.dfi" in detail
            driver.save_screenshot(str(args.screenshots/"05-ddr-nested-dfi-link.png"))

        # Verify mobile visibility of the same canonical generated SVG.
        # This is a browser layout test, not a second hand-authored image.
        driver.set_window_size(400,850)
        driver.get(args.page.resolve().as_uri())
        driver.execute_script("""
            const d=document.getElementById('arch-historical-port-comparison');
            d.open=true; d.scrollIntoView();
        """)
        dims=driver.execute_script("""
            const panel=document.getElementById('arch-semantic-comparison');
            const table=panel.querySelector('.arch-semantic-scroll');
            const paragraphs=[...document.querySelectorAll('#arch-historical-port-comparison > p')];
            return {right:panel.getBoundingClientRect().right, viewport:innerWidth,
                    scroll:table.scrollWidth, client:table.clientWidth,
                    paragraphs:paragraphs.map(p=>({scroll:p.scrollWidth,client:p.clientWidth}))};
        """)
        assert dims["right"]<=dims["viewport"], "semantic evidence panel overflows mobile viewport"
        assert dims["scroll"]>dims["client"], "mobile semantic rows are not horizontally scrollable"
        # The panel box can fit while a full commit SHA overflows its paragraph.
        assert dims["paragraphs"], "missing semantic comparison introduction"
        assert all(p["scroll"]<=p["client"] for p in dims["paragraphs"]), "semantic comparison introduction overflows on mobile"
        driver.save_screenshot(str(args.screenshots/"06-semantic-comparison-mobile.png"))
        if 'qualification' in record:
            dims = driver.execute_script("""
                const examples=document.getElementById('arch-focused-review-examples');
                examples.open=true; examples.scrollIntoView();
                return {right:examples.getBoundingClientRect().right, viewport:innerWidth};
            """)
            assert dims['right'] <= dims['viewport'], 'focused review examples overflow mobile viewport'
            driver.save_screenshot(str(args.screenshots/'07-focused-review-examples-mobile.png'))
        homepage=args.page.resolve().parent/"soc-overview.html"
        driver.get(homepage.as_uri())
        wait.until(lambda d:d.execute_script(
            "return document.querySelector('.topology-pan img')?.naturalWidth>0"))
        dims=driver.execute_script("""
            const wrap=document.querySelector('.topology-pan');
            const img=wrap.querySelector('img');
            return {scroll:wrap.scrollWidth,client:wrap.clientWidth,
                    image:img.getBoundingClientRect().width};
        """)
        assert dims["scroll"]>dims["client"], "mobile topology not horizontally pannable"
        assert dims["image"]>=1050, "mobile topology shrank its connection strokes"
        driver.save_screenshot(str(args.screenshots/"06-overview-topology-mobile.png"))
        print("PASS: architecture wiring, readable desktop zoom, mobile-pan topology and drilldown")



if __name__=="__main__":
    main()
