#!/usr/bin/env python3
"""Build the static GitHub Pages hub from repo sources and actual CI artifacts.

Evidence always retains its own workflow run, attempt and tested commit.
The builder never treats an older green run as current-source validation.
"""
import argparse
import base64
import binascii
from datetime import datetime, timezone
import hashlib
from html import escape
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from markdown_it import MarkdownIt
import yaml

from axi_report import render_report
import historical_ports
from run_page_chrome import decorate_run_pages
from report_transport import asset_link, compressed_assets, compress_originals, reader as capture_reader
import project_boot_evidence as boot_evidence
import pcie_connected_publication as connected
from protocol_report import render as render_protocol_report
from test_flow_report import render_summary as render_test_flow
from test_intent import (catalog as intended_flow_catalog, plan as intended_flow_plan,
                         render as render_intended_flow, validate_snapshot)

ROOT=Path(__file__).resolve().parents[1]
SELECTED_RTL_MANIFEST='selected-rtl-manifest.json'
FILES={'result.json','plan.json','sources.f','simulation.log','build.log','results.xml',
       'axi-transactions.json','axi-events.jsonl',
       'protocol-transactions.json','protocol-events.jsonl','memory-operations.json',
       'test-flow.json','test-flow-events.jsonl','traffic-latency.json',
       'ddr-native-csr-map.json','ddr4_fullchip_evidence.json','ddr4_mrs_evidence.json',
       'planned-flow.json','memory-lifetimes.json','scenario-execution.json','scenario-plan.json',
       'variant-connectivity.json','variant-topology.json','variant-chip-manifest.json',
       'selected-test-plan.json','runner-events.json','selected-flow-correlation.json',
       'identity.json','fabric-benchmark-plan.json','fabric-benchmark-evidence.json',
       SELECTED_RTL_MANIFEST}


def dump(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(data,indent=2)+'\n')


def render_historical_ports(body, record, repository):
    if 'qualification' in record:
        from compare_selected_elaboration import validate_pair_record
        validate_pair_record(record)
        head = record['qualification']['tested_head']
        body = body.replace('Design A: historical elaborated top-level ports',
                            'Design A: selected elaboration comparison')
        body = body.replace('These two CI artifacts describe their own tested inputs, not the sources published on this page. '
                            'This inventory does not qualify internal wiring, clock/reset crossings, traffic or Design B.',
                            'Both original CI archives were replayed for commit ' + escape(head) + '. '
                            'The selected bindings, compiler parameters and deliberate RTL negatives are verified below. '
                            'Runtime traffic and general CDC safety retain separate qualification.')
    values = historical_ports.counts(record)
    summary = (
        f"Default: {values['default']} top-level port paths. Opt-in: {values['opt_in']}. "
        f"{values['unchanged']} shared paths had the same recorded directions and bit ranges; "
        f"{values['changed']} shared {'path' if values['changed'] == 1 else 'paths'} differed. "
        f"The opt-in added {values['opt_in_only']} paths; "
        f"{values['default_only']} paths appeared only in the default."
    )
    links, expiries = [], []
    for key, label in (("default", "Default"), ("opt_in", "Opt-in")):
        source = record[key]
        url = f"https://github.com/{repository}/actions/runs/{source['run_id']}/attempts/{source['attempt']}"
        links.append(f'<a href="{escape(url)}">{label} {escape(source["profile"])} CI run '
                     f'({escape(source["tested_head"][:8])})</a>')
        if source.get('artifact_url'):
            archive_url = f'https://github.com/{repository}/actions/runs/{source["run_id"]}/artifacts/{source["artifact_id"]}'
            links.append(f'<a href="{escape(archive_url)}">{label} original graph archive</a>')
        expiry = source["expires_at"]
        instant = datetime.fromisoformat(expiry.replace('Z', '+00:00'))
        readable = f"{instant:%B} {instant.day}, {instant:%Y at %H:%M UTC}"
        expiries.append(f'the {label.lower()} ZIP ({source["artifact_id"]}) is scheduled to expire '
                        f'<time datetime="{escape(expiry)}">{readable}</time>')
    expiry_note = '; '.join(expiries) + '.'
    expiry_note = expiry_note[0].upper() + expiry_note[1:]
    semantics = render_historical_semantics(record)
    if record.get('focused_review_examples') is not None:
        from selected_diff_examples import examples_markdown
        examples = record['focused_review_examples']
        qualification = record.get('qualification', {})
        if examples.get('source_head') != qualification.get('tested_head'):
            raise ValueError('focused review examples belong to another comparison revision')
        run_url = (f'https://github.com/{repository}/actions/runs/'
                   f'{qualification["comparison_run_id"]}/attempts/{qualification["comparison_attempt"]}')
        semantics += ('<details id="arch-focused-review-examples" class="arch-semantic-details">'
                      '<summary>Focused width and source-pin comparison examples</summary>'
                      '<p>These separate examples demonstrate diff behavior. The compiler fixture and historical '
                      'source changes retain their own evidence tiers; they do not add changes to the selected chip pair.</p>'
                      '<div class="actions"><a href="data/focused-review-examples.json">Example JSON</a>'
                      '<a href="data/focused-review-examples.md">Example Markdown</a>'
                      '<a href="' + escape(run_url, quote=True) + '">Original CI run and raw example files</a></div>'
                      + '<div class="scroll arch-semantic-scroll">'
                      + MarkdownIt('commonmark', {'html': False}).enable('table').render(examples_markdown(examples))
                      + '</div></details>')
    return (body.replace('__HISTORICAL_PORT_COUNTS__', summary)
            .replace('__HISTORICAL_PORT_LINKS__', ' '.join(links))
            .replace('__HISTORICAL_PORT_EXPIRY__', expiry_note)
            .replace('__HISTORICAL_SEMANTIC_COMPARISON__', semantics))


def historical_semantic_difference(record):
    from design_explorer import (elaborated_port_signatures, elaborated_variant_difference,
                                 validate_elaborated_snapshot)
    snapshots = [record[key].get('semantic_snapshot') for key in ('default', 'opt_in')]
    if snapshots == [None, None]:
        return None
    if any(snapshot is None for snapshot in snapshots):
        raise ValueError('missing one selected semantic comparison snapshot')
    for key, snapshot in zip(('default', 'opt_in'), snapshots):
        validate_elaborated_snapshot(snapshot, record[key])
        if snapshot['ports'] != elaborated_port_signatures(record[key]['ports']):
            raise ValueError('semantic snapshot differs from retained Port projection')
    return elaborated_variant_difference(*snapshots)


def render_historical_semantics(record):
    """Use the existing Explorer panel for explicit per-category evidence."""
    comparison = historical_semantic_difference(record)
    if comparison is None:
        return '<p class="muted">Semantic comparison unavailable for these retained projections.</p>'

    def cell(value):
        if value is None:
            return '<span class="muted">Absent</span>'
        if 'declared_bit_count' in value and 'consumer_class' in value:
            src, dst = value['source_slice'], value['destination_slice']
            consumer = {'model': 'internal model consumer', 'observation_only': 'passive observation only',
                        'unconsumed': 'no native consumer'}[value['consumer_class']]
            return escape(f"{value['declared_bit_count']} exact alias bits; source [{src[1]}:{src[0]}] → "
                          f"destination [{dst[1]}:{dst[0]}]; {consumer}")
        if {'ip', 'rtl_attachment', 'csr_attachment', 'local_data_noc', 'local_config_noc'} <= set(value):
            data = value['rtl_attachment']
            config = value['csr_attachment']
            instance = ('; RTL ' + value['rtl_module'] + ' ' + value['rtl_instance']
                        if 'rtl_instance' in value else '')
            csr = ('; CSR RTL ' + value['csr_module'] + ' ' + value['csr_instance']
                   if 'csr_instance' in value else '')
            return escape(f"{value['ip']}; data: {data} at {value['local_data_noc']}{instance}; "
                          f"config: {config} at {value['local_config_noc']}{csr}")
        if set(value) == {'direction', 'bounds', 'width'}:
            low, high = value['bounds']
            unit = 'bit' if value['width'] == 1 else 'bits'
            return escape(f"{value['direction']}, {value['width']} {unit} [{high}:{low}]")
        if {'source', 'destination', 'channel', 'source_port_width', 'destination_port_width', 'connected_bit_count'} <= set(value):
            protocol = value.get('protocol', value['channel'])
            field = '.'.join(part for part in (value['channel'] if value['channel'] != protocol else '',
                                               value.get('field', '')) if part and part != 'full')
            if 'source_slice' in value and 'destination_slice' in value:
                src, dst = value['source_slice'], value['destination_slice']
                coordinates = f"source [{src[1]}:{src[0]}] → destination [{dst[1]}:{dst[0]}]"
            else:
                low, high = value['packed_slice']
                coordinates = f"packed [{high}:{low}]"
            scope = {'direct_interface_port_edge_not_internal_functional_route': 'direct edge',
                     'exact_direct_port_binding_with_compiler_coordinates': 'exact direct binding',
                     'exact_structural_port_binding_via_compiler_bit_identity': 'exact structural binding',
                     'conditional_structural_bit_identity_under_declared_guard': 'conditional structural binding',
                     'root_reset_dependency_not_polarity_or_timing': 'reset dependency only'}.get(value['scope'], value['scope'])
            guard = value.get('condition')
            qualification = (f"; when {guard['symbol']}[{guard['bounds'][0]}] = {guard['value']}"
                             if guard else '')
            return escape(f"{protocol}{' ' + field if field else ''}; "
                          f"{value['source_port_width']} → {value['destination_port_width']} bits; "
                          f"{value['connected_bit_count']} connected, {coordinates}; {scope}{qualification}")
        return '<code>' + escape(json.dumps(value, sort_keys=True)) + '</code>'

    def table(category, *, include_unchanged=False):
        delta = comparison[category]
        keys = sorted(set(delta['added']) | set(delta['removed']) | set(delta['changed']))
        if include_unchanged:
            keys = sorted(delta['before'].keys() | delta['after'].keys())
        rows = []
        for key in keys:
            status = ('Added' if key in delta['added'] else 'Removed' if key in delta['removed']
                      else 'Changed' if key in delta['changed'] else 'Unchanged')
            rows.append('<tr><th scope="row"><code>' + escape(key) + '</code></th><td>' +
                        cell(delta['before'].get(key)) + '</td><td>' + cell(delta['after'].get(key)) +
                        '</td><td>' + status + '</td></tr>')
        if not rows:
            return '<p class="muted">No semantic changes in this category.</p>'
        return ('<p class="arch-semantic-pan muted">Scroll horizontally to compare both variants.</p>'
                '<div class="scroll arch-semantic-scroll"><table data-semantic-category="' + category + '">'
                '<thead><tr><th>Port / binding / source</th><th>Default</th><th>Opt-in</th><th>Change</th></tr></thead>'
                '<tbody>' + ''.join(rows) + '</tbody></table></div>')

    def summary(category):
        d = comparison[category]
        return f"{len(d['added'])} added, {len(d['removed'])} removed, {len(d['changed'])} changed, {d['unchanged']} unchanged"

    def dfi_side(side):
        values = side['values']
        counts = {kind: sum(row['consumer_class'] == kind for row in values.values())
                  for kind in ('model', 'observation_only', 'unconsumed')}
        bits = sum(row['declared_bit_count'] for row in values.values())
        rows = []
        for name, value in values.items():
            rows.append('<tr><th scope="row">' + escape(name) + '</th><td><code>' +
                        escape(value['source']) + ' → ' + escape(value['destination']) + '</code></td><td>' +
                        cell(value) + '</td></tr>')
        return ('<p>' + str(len(values)) + ' exact internal aliases covering ' + str(bits) + ' bits. '
                + str(counts['model']) + ' aliases have internal model consumers; '
                + str(counts['observation_only']) + ' reach passive observation only; '
                + str(counts['unconsumed']) + ' have no native consumer.</p>'
                '<p class="muted">These are original continuous-assignment identities between internal variables. '
                'They do not establish controller behavior, protocol timing or physical DDR operation.</p>'
                '<div class="scroll arch-semantic-scroll"><table data-semantic-category="dfi_aliases">'
                '<thead><tr><th>Phase / field</th><th>Original source → destination</th><th>Bits and consumers</th></tr></thead>'
                '<tbody>' + ''.join(rows) + '</tbody></table></div>')

    if comparison['parameter_selection']['matches_simulation_parameters']:
        parameter_note = ('<p><strong>Parameter scope: selected simulation instances.</strong> '
                          'Each export retains its own compiler-evaluated DUT parameter overrides.</p>'
                          '<details class="arch-semantic-details"><summary>DUT parameter changes</summary><pre>' +
                          escape(json.dumps(comparison['parameter_selection']['changes'], indent=2, sort_keys=True)) +
                          '</pre></details>')
        contexts = {label: comparison['parameter_selection'][side]['effective_preprocessor_context']
                    for side, label in (('before', 'Default'), ('after', 'Opt-in'))}
        parameter_note += ('<details class="arch-semantic-details"><summary>Selected simulator preprocessing</summary>'
                           '<p>Both parameter queries and graph exports use the retained Cocotb runner flags '
                           'and native Verilator definitions. Every RTL negative uses the same context as its positive export.</p>'
                           '<pre>' + escape(json.dumps(contexts, indent=2, sort_keys=True)) + '</pre></details>')
    else:
        parameter_note = ('<p class="arch-semantic-unavailable"><strong>Parameter scope: standalone hardware-top defaults.</strong> '
                          'At least one historical export did not retain the simulation instance parameter overrides. '
                          'This comparison does not qualify the selected simulation’s parameterized DUT.</p>')
    parts = ['<div id="arch-semantic-comparison">',
             '<h3>Semantic changes in the recorded exports</h3>', parameter_note,
             '<p class="muted">Port directions and bit coverage come from the original graph. '
             'Binding evidence replays its bit coordinates and recorded assignment certificates against original enabled edges. '
             'Source files and configuration retain their separate source-only evidence tier.</p>',
             '<h4>Top-level port geometry</h4>', table('ports'),
             '<details class="arch-semantic-details"><summary>Verified static bindings: ' + summary('direct_bindings') + '</summary>',
             '<p class="muted">Only the listed source-to-destination bindings are verified. '
             'Conditional rows require the displayed binary guard; runtime activation is not observed. '
             'Graph node numbering and duplicate identical slices do not create changes.</p>',
             table('direct_bindings', include_unchanged=True), '</details>']
    for category, label in (('source_attachments', 'Selected peripheral attachments'),
                            ('clock_reset_bindings', 'Clock and reset binding evidence'),
                            ('csr_windows', 'Selected CSR windows'), ('csr_map', 'Selected CSR register values'),
                            ('dfi_boundary', 'DFI internal alias boundary')):
        item = comparison[category]
        if item['status'] == 'unavailable':
            parts.append('<p class="arch-semantic-unavailable"><strong>' + label + ': unavailable.</strong> '
                         'The original archives do not provide comparable evidence for both sides.</p>')
            for stage, stage_label in (('before', 'Default'), ('after', 'Opt-in')):
                side = item.get(stage, {})
                if side.get('status') == 'available':
                    if category == 'dfi_boundary':
                        parts.append('<details class="arch-semantic-details"><summary>' + stage_label +
                                     ': verified DFI internal aliases</summary>' + dfi_side(side) + '</details>')
                        continue
                    parts.append('<details class="arch-semantic-details"><summary>' + stage_label +
                                 ': archived ' + label.lower() + '</summary><p class="muted">'
                                 'These values belong to this selected source only. The unavailable side does not '
                                 'establish an empty map or missing hardware.</p><pre>' +
                                 escape(json.dumps(side, indent=2, sort_keys=True)) + '</pre></details>')
        else:
            scope = ('Reserved and live states are declarations from each hash-verified selected chip manifest. '
                     'A live declaration does not establish bit connectivity, accepted traffic or PHY behavior; '
                     'the static bindings above retain their independent proof.'
                     if category == 'source_attachments' else
                     'These are root clock/reset dependencies; reset polarity and CDC safety remain unqualified.'
                     if category == 'clock_reset_bindings' else
                     'Original internal DFI aliases retain separate model-consumer and passive-observer scope.'
                     if category == 'dfi_boundary' else
                     'These apertures come from each hash-verified selected configuration. '
                     'They declare address windows, not register behavior or runtime address decoding.'
                     if category == 'csr_windows' else
                     'Selected CSR source values do not imply runtime register access.')
            parts.append('<details class="arch-semantic-details"><summary>' + label + ': ' + summary(category) +
                         '</summary><p class="muted">' + scope + '</p>' +
                         table(category, include_unchanged=category in (
                             'clock_reset_bindings', 'csr_windows', 'source_attachments', 'dfi_boundary')) + '</details>')
    declarations = comparison['declarations']
    if declarations['status'] == 'available':
        changes = declarations['changed']
        selected_config = declarations['evidence'] == 'hash_verified_selected_configuration_not_wiring'
        label = 'selected' if selected_config else 'base'
        scope = ('These bytes match the configuration named by each selected plan. They describe declared '
                 'addresses, buses and backends; elaborated bindings and runtime access retain separate evidence.'
                 if selected_config else
                 'These bytes match each invocation’s base SoC hash. They describe declared addresses, buses and '
                 'backends; they do not substitute for an opt-in resolved CSR map or elaborated wiring.')
        parts.append('<details class="arch-semantic-details"><summary>Hash-verified ' + label + ' configuration: ' +
                     str(len(changes)) + ' changed sections</summary><p class="muted">'
                     + scope + '</p>' +
                     ('<pre>' + escape(json.dumps(changes, indent=2, sort_keys=True)) + '</pre>' if changes else
                      '<p>No declared ' + label + '-configuration changes.</p>') + '</details>')
    for category, label in (('source_files', 'Selected compiler source files'), ('source_locks', 'Pinned source and interface contracts')):
        parts += ['<details class="arch-semantic-details"><summary>' + label + ': ' + summary(category) + '</summary>',
                  '<p class="muted">Source hashes and locations, not an elaborated connection verdict. '
                  'Run-local path prefixes are normalized; original compiler inputs remain in each linked CI artifact.</p>',
                  table(category), '</details>']
    for category, label in (('contract_scope', 'Contract coverage and remaining boundaries'),
                            ('negative_controls', 'Negative controls on original selected edges')):
        if any(value is not None for value in comparison[category].values()):
            parts += ['<details class="arch-semantic-details"><summary>' + label + '</summary>',
                      '<p class="muted">Each result belongs to its own selected graph. Edge projection '
                      'mutations do not claim an RTL re-export or runtime test.</p>']
            for stage, label in (('before', 'Default'), ('after', 'Opt-in')):
                value = comparison[category][stage]
                parts.append('<h4>' + label + '</h4>' +
                             ('<pre>' + escape(json.dumps(value, indent=2, sort_keys=True)) + '</pre>'
                              if value is not None else '<p>Unavailable in this original artifact.</p>'))
            parts.append('</details>')
    if 'qualification' in record:
        parts += ['<details class="arch-semantic-details" id="arch-rtl-negative-replay">'
                  '<summary>Actual RTL negative exports: independently replayed</summary>',
                  '<p class="muted">Each mutation elaborated successfully, then failed its named original bit contract. '
                  'These deliberate faulty designs remain separate from the selected positive designs.</p>']
        for key, label in (('default', 'Default'), ('opt_in', 'Opt-in')):
            value = record[key]['rtl_negative_replay']
            parts.append('<h4>' + label + ': ' + str(value['reverified_case_count']) + ' rejected exports</h4><pre>' +
                         escape(json.dumps(value['cases'], indent=2, sort_keys=True)) + '</pre>')
        parts.append('</details>')
    parts += ['<div class="actions"><a href="data/design-a-semantic-diff.json">Semantic comparison JSON</a>'
              '<a href="data/design-a-semantic-diff.md">Semantic comparison for PR review</a></div>', '</div>']
    return ''.join(parts)


class StripAuthRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        result=super().redirect_request(req,fp,code,msg,headers,newurl)
        if result is not None and urllib.parse.urlsplit(newurl).netloc!='api.github.com':
            result.remove_header('Authorization')
        return result


class GitHub:
    def __init__(self,repository,token=None):
        if not re.fullmatch(r'[\w.-]+/[\w.-]+',repository):
            raise ValueError('invalid repository')
        self.repository=repository
        self.token=token
        self.opener=urllib.request.build_opener(StripAuthRedirect())

    def request(self,path,method='GET',data=None,binary=False):
        if not path.startswith('/repos/'+self.repository+'/'):
            raise ValueError('request outside the selected repository')
        headers={'Accept':'application/vnd.github+json','User-Agent':'soc-verification-pages',
                 'X-GitHub-Api-Version':'2022-11-28'}
        if self.token: headers['Authorization']='Bearer '+self.token
        body=json.dumps(data).encode() if data is not None else None
        req=urllib.request.Request('https://api.github.com'+path,headers=headers,data=body,method=method)
        with self.opener.open(req,timeout=180 if binary else 60) as response:
            raw=response.read()
        return raw if binary else json.loads(raw) if raw else {}

    def pages(self):
        path='/repos/'+self.repository+'/pages'
        site=self.request(path)
        if site.get('build_type')!='workflow':
            self.request(path,'PUT',{'build_type':'workflow'})
            site=self.request(path)
        if site.get('build_type')!='workflow':
            raise ValueError('GitHub Pages must use the GitHub Actions publishing source')
        return site


def extract_archive(data,destination,config,digest=None,*,evidence_only=False,
                    allowed_files=None, flat_archive=True):
    """Verify CI ZIP provenance and safely extract only useful regression evidence.

    Simulator object directories can be >1 GiB even for a small test.
    Selection happens *before* the expanded-size limit; we still inspect
    every member for traversal/symlinks, and never use discarded build files
    as evidence of a passing run.
    """
    if len(data)>config['max_archive_mib']*1024**2:
        raise ValueError('CI archive exceeds publication size limit')
    if digest and digest.startswith('sha256:') and hashlib.sha256(data).hexdigest()!=digest[7:]:
        raise ValueError('CI archive digest mismatch')
    import io
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        selected=[]
        for info in archive.infolist():
            path=PurePosixPath(info.filename)
            mode=info.external_attr>>16
            if path.is_absolute() or '..' in path.parts or '\\' in info.filename or stat.S_ISLNK(mode):
                raise ValueError('unsafe CI archive member')
            if allowed_files is not None:
                if (flat_archive and path.parts != (path.name,)) or path.name not in allowed_files:
                    raise ValueError('unexpected file in project boot archive')
                if any(previous.filename == info.filename for previous in selected):
                    raise ValueError('duplicate file in project boot archive')
            if evidence_only:
                # Reject simulator products and previously generated HTML: the
                # trusted Pages builder re-renders reports from checked JSON.
                base=path.name
                if base not in FILES and not base.endswith(('.log','.f')):
                    continue
                if any(part in ('obj_dir','sim_build','noc_build','full_chip_build') for part in path.parts):
                    continue
            selected.append(info)
        if sum(i.file_size for i in selected)>config['max_expanded_mib']*1024**2:
            raise ValueError('expanded CI archive exceeds publication size limit')
        archive.extractall(destination, members=selected)


def merged_main_pr_heads(client):
    """Map exact merged head SHA + source branch to PR number on main."""
    heads={}
    for page in range(1,6):
        prs=client.request(f'/repos/{client.repository}/pulls?state=closed&base=main&per_page=100&page={page}')
        for pr in prs:
            if pr.get('merged_at') and (pr.get('base') or {}).get('ref')=='main':
                head=pr.get('head') or {}
                if head.get('sha') and head.get('ref'):
                    heads[(head['sha'],head['ref'])]=pr['number']
        if len(prs)<100:
            break
    return heads


def verified_merged_pr(run,merged_heads):
    """GitHub may clear workflow_run.pull_requests after a PR merges."""
    if run.get('event')!='pull_request':
        return None
    return merged_heads.get((run.get('head_sha'),run.get('head_branch')))


def verified_pr_test_commit(client,run,tested_sha,cache=None):
    """Accept head SHA or GitHub's authentic temporary PR merge commit.

    For pull_request checkout@v4, GitHub tests refs/pull/N/merge rather than
    the PR head. The merge commit must have the exact tested PR head as its
    second parent. A trace still must match its CI run ID, attempt and clean
    source state; an arbitrary SHA in an artifact is never sufficient.
    """
    if tested_sha==run['head_sha']:
        return True
    if not run.get('verified_merged_pr') or not isinstance(tested_sha,str):
        return False
    if not re.fullmatch(r'[a-f0-9]{40}',tested_sha):
        return False
    cache={} if cache is None else cache
    key=(tested_sha,run['head_sha'])
    if key not in cache:
        try:
            commit=client.request(f'/repos/{client.repository}/git/commits/{tested_sha}')
            parents=[item['sha'] for item in commit.get('parents',[])]
            cache[key]=len(parents)==2 and parents[1]==run['head_sha']
        except (urllib.error.HTTPError, KeyError, TypeError, ValueError):
            cache[key]=False
    return cache[key]



def verified_pr_tree_equivalent(client, run, tested_sha, site_sha, cache=None):
    """Only a validated merged-PR test commit with the exact site Git tree.

    A GitHub temporary PR merge commit has a different SHA from the real
    main merge commit even when they contain *identical files*. Validate
    both authentic Git commit trees; never infer equivalence from PR number,
    filename, address map or the appearance of a passing run.
    """
    if (not run.get("verified_merged_pr")
            or not isinstance(tested_sha, str) or not isinstance(site_sha, str)
            or not re.fullmatch(r'[a-f0-9]{40}', site_sha)
            or not verified_pr_test_commit(client, run, tested_sha)):
        return False
    cache = {} if cache is None else cache
    for sha in (tested_sha, site_sha):
        if sha not in cache:
            try:
                obj = client.request(f'/repos/{client.repository}/git/commits/{sha}')
                tree = (obj.get('tree') or {}).get('sha')
                cache[sha] = tree if isinstance(tree, str) and re.fullmatch(r'[a-f0-9]{40}', tree) else None
            except (urllib.error.HTTPError, KeyError, TypeError, ValueError):
                cache[sha] = None
    return bool(cache[tested_sha]) and cache[tested_sha] == cache[site_sha]



# The equivalence fingerprint is a simulation *input* manifest, rather than
# a whole-repository commit SHA. Documentation and report presentation do not
# alter tested RTL, AXI traffic, clocks or the generated source files.
# All unlisted files remain fingerprinted (safe default).
FABRIC_EXCLUDED_PREFIXES = (
    'docs/', 'tests/', '.github/workflows/', 'tools/templates/site_',
    # Static schematic assets are not compiled into RTL or testbench executables.
    'gen/diagrams/',
    # The checked-in project/variant review tree contains byte-for-byte
    # copies of generated RTL for browsing. Bender selects gen/chip/soc_top.sv,
    # never gen/projects/**; Bender.yml and all active gen/chip/supernoc/NoC
    # sources remain fingerprinted. A changed *compiled* top still invalidates
    # latency, while adding a duplicate preview must not.
    'gen/projects/',
    # Staged DDR4 generation/test *not* in the active Bender NoC or chip
    # simulation source lists. Future integration changes the included
    # Bender/config/generated RTL input hashes and invalidates old evidence.
    'rtl/memory/ddr4/',
    # The standalone CSR backdoor hierarchy probe uses its own top/Verilator
    # workflow, not Bender's supernoc/chip_boot source selections.
    'dv/csr_runtime/',
)
FABRIC_EXCLUDED_FILES = {
    'README.md', 'AGENTS.md', 'tools/publish_site.py',
    'tools/fabric_report.py', 'tools/templates/site.html',
    # Project scaffolding and the separate native Verilator boot receipt
    # are not imported by the controlled Cocotb AXI latency benchmark.
    'tools/project_scaffold.py', 'tools/project_smoke.py',
    'tools/project_boot_evidence.py',
    'tools/templates/run_report.html',
    # Generation-control metadata is not an executable simulation input.
    # The benchmark's make check-generated gate verifies generated outputs,
    # and the authenticated Git tree still fingerprints every selected
    # gen/chip, gen/supernoc, NoC RTL, catalog and Bender file itself.
    'gen/manifest.json', 'tools/generate.py',
    # Source-selected RTL staging is a read-only review/attestation path,
    # not invoked by dv-fabric-latency's simulator or cocotb run.
    'tools/stage_selected_rtl.py',
    # Separate opt-in review builder. It invokes regress --stage files for
    # source staging; Fabric benchmark workflows run tools/regress.py directly
    # and never invoke this wrapper.
    'tools/build_hardware_variant.py',
    # Read-only CSR backdoor runtime and standalone opt-in probe are not
    # imported by the serial one-beat NoC/full-chip latency tests. Their
    # separate probe runs a distinct csr_runtime_tb top outside Bender.
    'tools/csr_runtime.py', 'tools/run_csr_runtime_probe.py',
    # Read-only architecture extraction and diagram rendering have no
    # simulator or AXI monitor runtime side effects.
    'tools/rtl_instance_parser.py', 'tools/design_explorer.py',
    'tools/signal_inventory.py', 'tools/signal_paths.py',
    'tools/design_elaborate.py', 'tools/design_netlist.py',
    'tools/noc_diagrams.py', 'tools/diagram_svg.py', 'tools/diagram_gen.py',
}
# CI execution jobs (tool versions and invocation) must also be identical.
# Trigger/scheduling-only edits do not alter simulated timing and are ignored.
FABRIC_EXECUTION_WORKFLOWS = ('floonoc-elab.yml', 'full-chip.yml', 'dv-fabric-latency.yml')
FABRIC_REQUIRED_INPUTS = frozenset({
    'config/soc.yaml', 'config/interface_contracts.yaml',
    'config/regression.yaml', 'config/ip.lock.yaml', 'config/fabric_latency.yaml',
    'dv/supernoc/test_supernoc.py', 'dv/supernoc/test_latency.py',
    'dv/common/fabric_latency.py', 'dv/common/axi_outstanding.py',
    'dv/full_chip/test_latency.py',
    'tools/fabric_benchmark.py', 'dv/full_chip/test_boot.py',
    'dv/common/axi_trace.py',
    'tools/memory_service.py', 'tools/memory_report.py',
    'tools/supernoc_gen.py', 'tools/floonoc_gen.py',
    'tools/axi_report.py', 'tools/regress.py', 'tools/sim_cocotb.py',
    'gen/supernoc/soc_noc.sv', 'gen/supernoc/axi_monitors.json',
    'gen/noc/floonoc/manifest.json', 'Bender.yml', 'Bender.lock',
    'requirements.txt',
})


def fabric_execution_fingerprint(client, commit_sha, cache=None):
    """SHA-256 of the Git-authenticated NoC simulation and RTL inputs.

    A changed config, generated RTL, AXI monitor, model, test, clock, toolchain
    pin or unexpected file invalidates reuse. Exclude only known
    non-executable files. Reject incomplete or malformed Git tree listings.
    """
    if not isinstance(commit_sha, str) or not re.fullmatch(r'[a-f0-9]{40}', commit_sha):
        return None
    cache = {} if cache is None else cache
    if commit_sha in cache:
        return cache[commit_sha]
    cache[commit_sha] = None
    try:
        commit = client.request(f'/repos/{client.repository}/git/commits/{commit_sha}')
        tree_sha = (commit.get('tree') or {}).get('sha')
        if not isinstance(tree_sha, str) or not re.fullmatch(r'[a-f0-9]{40}', tree_sha):
            return None
        tree = client.request(f'/repos/{client.repository}/git/trees/{tree_sha}?recursive=1')
        if tree.get('truncated') or not isinstance(tree.get('tree'), list):
            return None
        files = {}
        for item in tree['tree']:
            if item.get('type') != 'blob':
                continue
            path, blob_sha = item.get('path'), item.get('sha')
            if not isinstance(path, str) or not isinstance(blob_sha, str):
                return None
            if path in FABRIC_EXCLUDED_FILES or path.startswith(FABRIC_EXCLUDED_PREFIXES):
                continue
            if not re.fullmatch(r'[a-f0-9]{40}', blob_sha) or path in files:
                return None
            files[path] = blob_sha
        if not FABRIC_REQUIRED_INPUTS.issubset(files):
            return None
        workflow_jobs = {}
        for name in FABRIC_EXECUTION_WORKFLOWS:
            wf_path = '.github/workflows/' + name
            wf_sha = next((item['sha'] for item in tree['tree']
                           if item.get('path') == wf_path and item.get('type') == 'blob'), None)
            if not isinstance(wf_sha, str) or not re.fullmatch(r'[a-f0-9]{40}', wf_sha):
                return None
            blob = client.request(f'/repos/{client.repository}/git/blobs/{wf_sha}')
            if blob.get('encoding') != 'base64':
                return None
            workflow = yaml.safe_load(base64.b64decode(blob['content']).decode('utf-8'))
            if not isinstance(workflow, dict) or not isinstance(workflow.get('jobs'), dict):
                return None
            workflow_jobs[name] = workflow['jobs']
        blob_manifest = json.dumps({'files': files, 'jobs': workflow_jobs},
                                   sort_keys=True, separators=(',', ':')).encode()
        result = {'policy': 'fabric-execution-inputs-v2',
                  'digest': hashlib.sha256(blob_manifest).hexdigest(),
                  'file_count': len(files)}
        cache[commit_sha] = result
        return result
    except (urllib.error.HTTPError, KeyError, TypeError, ValueError, binascii.Error,
            UnicodeDecodeError, yaml.YAMLError):
        return None


def verified_fabric_execution_equivalent(client, run, tested_sha, site_sha, cache=None):
    """Accept equivalent RTL only from already trusted CI provenance."""
    if not isinstance(tested_sha, str) or not isinstance(site_sha, str):
        return False
    if run.get('head_branch') == 'main':
        if tested_sha != run.get('head_sha'):
            return False
    elif not verified_pr_test_commit(client, run, tested_sha):
        return False
    tested = fabric_execution_fingerprint(client, tested_sha, cache)
    published = fabric_execution_fingerprint(client, site_sha, cache)
    return bool(tested and published and tested == published)



TEST_WORKFLOW_COMMAND=re.compile(
    r"\b(?:pytest|unittest|iverilog|verilator|cocotb|regress\.py)\b|\bmake\s+(?:dv-|test|check-)",
    re.IGNORECASE)


def discover_test_workflows(root=ROOT):
    """Auto-discover CI checks and their canonical regression artifacts.

    Test workflows with no canonical results are still included in workflow
    history (status-only). Discover *any* explicitly archived versioned
    protocol capture by filename, without PCIe/DDR/Ethernet exceptions.
    Canonical regression artifacts still require their original result.json;
    a capture-only artifact never becomes a synthetic regression PASS.
    """
    producers={}
    for file in sorted((root/".github/workflows").glob("*.yml")):
        if file.name in ("pages.yml", "publish-xezim.yml"):
            continue  # Site publishing and simulator release are not test suites.
        workflow=yaml.safe_load(file.read_text()) or {}
        if not isinstance(workflow, dict):
            continue
        artifacts=[]
        is_test=False
        for job in (workflow.get("jobs") or {}).values():
            if not isinstance(job, dict):
                continue
            for step in job.get("steps", []) or []:
                if not isinstance(step, dict):
                    continue
                command=str(step.get("run", ""))
                if TEST_WORKFLOW_COMMAND.search(command):
                    is_test=True
                if not str(step.get("uses", "")).startswith("actions/upload-artifact@"):
                    continue
                opts=step.get("with") or {}
                paths=str(opts.get("path", ""))
                # Keep both canonical-only DMA producer archives and
                # generic protocol captures visible without legacy mirrors.
                if (".tools/regression/" in paths
                        or ".tools/runs/" in paths
                        or "protocol-transactions.json" in paths):
                    name=str(opts.get("name", ""))
                    if name:
                        artifacts.append(name)
        if artifacts or is_test:
            producers[file.name]={"file":file.name,
                                  "label":str(workflow.get("name") or file.stem),
                                  "artifacts":artifacts}
    return producers

def collection_run_key(run):
    run_id,attempt=run.get('id'),run.get('run_attempt',1)
    if type(run_id) is not int or type(attempt) is not int or min(run_id,attempt) < 1:
        raise ValueError('invalid Actions run ID or attempt')
    return f'{run_id}-{attempt}'


def select_workflow_runs(client, producers, merged_heads, history, *, max_pages=10):
    """Collect recent trusted history for EACH test workflow independently.

    A global latest-500 run window starves infrequent DDR/Ethernet/PCIe tests
    when agents trigger many unrelated jobs. Workflow-scoped pagination also
    bounds the number of archives to the configured history depth.
    """
    if history <= 0 or max_pages <= 0:
        raise ValueError("workflow history and pagination bounds must be positive")
    selected={name:[] for name in producers}
    notes=[]
    for name in producers:
        seen={}
        # The workflow file is a repository-controlled filename, not a URL
        # from an artifact or an Actions response.
        workflow_id=urllib.parse.quote(name, safe="")
        for page in range(1, max_pages+1):
            response=client.request(
                f"/repos/{client.repository}/actions/workflows/{workflow_id}/runs?per_page=100&page={page}")
            batch=response.get("workflow_runs", [])
            for raw in batch:
                if raw.get("path", "").split("/")[-1] != name:
                    continue
                merged_pr=verified_merged_pr(raw, merged_heads)
                if raw.get("head_branch") != "main" and merged_pr is None:
                    continue
                run=dict(raw)
                if merged_pr is not None:
                    run["verified_merged_pr"]=merged_pr
                # Offset pagination can repeat a run while more runs arrive.
                # It still consumes one slot, never another cache directory.
                identity=(collection_run_key(run),run.get("head_sha"),run.get("head_branch"),
                          run.get("event"),merged_pr)
                if run["id"] in seen:
                    if seen[run["id"]] != identity:
                        raise ValueError('conflicting duplicate Actions run identity')
                    continue
                seen[run["id"]]=identity
                selected[name].append(run)
                if len(selected[name]) >= history:
                    break
            if len(selected[name]) >= history or len(batch) < 100:
                break
        else:
            notes.append(f"{name}: trusted history truncated after {max_pages} workflow pages")
    return selected, notes


def authenticated_runner_revisions(client, run, artifact_folder, cache=None):
    """Attest #129's original selected commit, including no-AXI CI jobs.

    PR workflows may checkout refs/pull/N/merge; the *actual Git commit*
    must be a verified GitHub merge with the CI PR head as second parent.
    A malformed snapshot or foreign checkout is NEVER repaired by replacing
    its source SHA with today's main. The caller quarantines the archive.
    """
    from runtime_contract import load as load_runner_selection
    verified=set()
    for file in sorted(artifact_folder.rglob('selected-test-plan.json')):
        try:
            snapshot=load_runner_selection(file)
            tested=snapshot['source_revision']
        except (ValueError,TypeError,KeyError,OSError) as exc:
            raise ValueError(f'invalid selected runner snapshot: {exc}') from exc
        if run.get('head_branch')=='main':
            accepted=tested==run.get('head_sha')
        else:
            accepted=verified_pr_test_commit(client,run,tested,cache)
        if not accepted:
            raise ValueError(f'original runner checkout not authenticated: {tested}')
        verified.add(tested)
    return verified


def verify_archived_identity(source_dir, plan, result, target, run):
    """Authenticate the original run-local identity without reconstructing it.

    This single contract is checked when first collecting an archive and
    again before publishing it, including direct/offline evidence builds.
    Legacy runs with no claimed identity retain their historical path.
    """
    from test_identity import load as load_identity, relative_path as canonical_path
    identity_file=source_dir/'identity.json'
    selected=(load_identity(identity_file,target=target,plan=plan)
              if identity_file.is_file() else None)
    if selected is not None:
        if (plan.get('identity')!=selected
                or result.get('identity_sha256')!=selected['identity_sha256']
                or result.get('canonical_id')!=canonical_path(selected).as_posix()):
            raise ValueError('archived run identity differs from original plan/result')
        expected_filelist=selected['selection'].get('filelist_sha256')
        if expected_filelist is not None:
            original_list=source_dir/'sources.f'
            if (not original_list.is_file()
                    or hashlib.sha256(original_list.read_bytes()).hexdigest()!=expected_filelist):
                raise ValueError('original archived source filelist differs from selected identity')
        prefix=f"ci-{run['id']}-a{run.get('run_attempt',1)}-"
        if selected['run_id'].startswith('ci-') and not selected['run_id'].startswith(prefix):
            raise ValueError('canonical run ID refers to a different CI attempt')
    elif (plan.get('identity') is not None
          or result.get('identity_sha256') is not None
          or result.get('canonical_id') is not None):
        raise ValueError('archived run identity source missing')
    return selected


def archived_selected_rtl_manifest(source_dir, plan, identity, run):
    """Require the optional compiler manifest to match the original run inputs."""
    from runtime_contract import digest

    manifest=source_dir/SELECTED_RTL_MANIFEST
    if not manifest.exists() and not manifest.is_symlink():
        return None
    prefix=f"ci-{run['id']}-a{run.get('run_attempt',1)}-"
    if manifest.is_symlink() or not manifest.is_file() or not identity:
        raise ValueError('compiler manifest must accompany an original run identity')
    if not identity['run_id'].startswith(prefix):
        raise ValueError('compiler manifest identity is not bound to this CI attempt')
    recorded=json.loads(manifest.read_text())
    selected=plan.get('selected_source_manifest')
    if not isinstance(recorded,dict) or not isinstance(selected,dict):
        raise ValueError('missing compiler manifest plan reference')
    content={key:value for key,value in recorded.items() if key!='manifest_sha256'}
    if (type(recorded.get('schema_version')) is not int
            or recorded['schema_version']!=1
            or recorded.get('evidence')!='selected_filelist_and_copied_generated_inputs_not_elaborated_or_observed'
            or recorded.get('manifest_sha256')!=digest(content)):
        raise ValueError('compiler manifest failed its integrity check')
    expected_filelist=identity['selection'].get('filelist_sha256')
    filelist=source_dir/'sources.f'
    if (recorded.get('profile')!=plan.get('target')
            or recorded.get('identity_sha256')!=identity['identity_sha256']
            or recorded.get('config_sha256')!=identity['config_sha256']
            or recorded.get('compiled_top')!=plan.get('top')
            or not expected_filelist
            or recorded.get('filelist_sha256')!=expected_filelist
            or filelist.is_symlink() or not filelist.is_file()
            or hashlib.sha256(filelist.read_bytes()).hexdigest()!=expected_filelist):
        raise ValueError('compiler manifest does not match run identity, top or filelist')
    if any(recorded.get(key)!=plan.get(key,[]) for key in ('includes','defines','args')):
        raise ValueError('compiler manifest flags or arguments differ from the original plan')
    fields=('includes','defines','args','source_sha256','include_headers_sha256',
            'filelist_sha256','network_filelists','config_sha256','generated_sha256')
    projection={key:recorded[key] for key in fields}
    projection.update(engine=plan['engine'],top=plan.get('top'),
                      source_target=plan['source_target'],firmware_mode=plan.get('firmware_mode'))
    compiler_sha=digest(projection)
    declared_path=PurePosixPath(selected.get('path',''))
    expected_archive=declared_path.parent/'selected-rtl'/compiler_sha[:20]
    if (declared_path.is_absolute() or '..' in declared_path.parts
            or declared_path.name!=SELECTED_RTL_MANIFEST
            or recorded.get('archive')!=expected_archive.as_posix()
            or recorded.get('compiler_input_sha256')!=compiler_sha
            or selected.get('compiler_input_sha256')!=compiler_sha):
        raise ValueError('compiler manifest differs from the selected plan fingerprint')
    sources=recorded['source_sha256']
    top=recorded.get('selected_soc_top')
    count=recorded.get('source_count')
    if (not isinstance(sources,dict) or type(count) is not int or not sources
            or len(sources)!=count or (top is not None and
                (not isinstance(top,str) or top not in sources))):
        raise ValueError('invalid compiler manifest source inventory')
    return {'path':SELECTED_RTL_MANIFEST,'compiler_input_sha256':compiler_sha,
            'source_count':count,'selected_soc_top':top}


def invalid_artifact_identity_provenance(artifact_folder, run):
    """Quarantine an entire incomplete identity archive, not the whole site.

    A missing identity.json cannot be synthesized from a plan/result: doing
    so would relabel unauthenticated evidence as current-source proof.
    """
    for result_path in sorted(artifact_folder.rglob('result.json')):
        relative=result_path.relative_to(artifact_folder).as_posix()
        try:
            result=json.loads(result_path.read_text())
            plan_file=result_path.parent/'plan.json'
            plan=json.loads(plan_file.read_text()) if plan_file.is_file() else {}
            if not isinstance(result,dict) or not isinstance(plan,dict):
                raise ValueError('archived plan/result must be JSON objects')
            verify_archived_identity(result_path.parent,plan,result,
                                     result.get('target'),run)
        except (ValueError, KeyError, TypeError, UnicodeError, OSError) as exc:
            return f'{relative}: {exc}'
    return None


def invalid_artifact_trace_provenance(artifact_folder, run):
    """Reject an untrustworthy capture *before* copying it into Pages.

    A historical run is allowed in the run list, but its trace bytes only
    appear as observed evidence if source, clean-state, CI run and attempt
    match the exact authenticated workflow metadata. Never rewrite an
    invalid trace to manufacture a pass or a "current" source SHA.
    """
    allowed=set(run.get('verified_tested_shas',[])) | {run['head_sha']}
    for basename in ('axi-transactions.json','protocol-transactions.json'):
        for trace in sorted(artifact_folder.rglob(basename)):
            relative=trace.relative_to(artifact_folder).as_posix()
            try:
                payload=json.loads(trace.read_text())
                actual=payload.get('run',{})
                if not isinstance(actual,dict):
                    raise ValueError('run provenance must be an object')
            except (ValueError,TypeError,UnicodeError,OSError) as exc:
                return f'{relative}: invalid JSON / provenance structure ({exc})'
            commit=actual.get('commit')
            if not isinstance(commit,str) or commit not in allowed:
                return (f'{relative}: tested SHA mismatch: recorded={commit!r}, '
                        f'expected one of {sorted(allowed)}')
            if actual.get('dirty') is not False:
                return f'{relative}: dirty/missing clean-source assertion'
            if str(actual.get('workflow_run_id')) != str(run['id']):
                return (f'{relative}: workflow_run_id mismatch: '
                        f"recorded={actual.get('workflow_run_id')!r}, expected={run['id']}")
            expected=run.get('run_attempt',1)
            if str(actual.get('workflow_attempt'))!=str(expected):
                return (f'{relative}: workflow_attempt mismatch: '
                        f"recorded={actual.get('workflow_attempt')!r}, expected={expected}")
    return None


def collect_project_boot(client, config, folder, run, artifact, projects,
                         site_sha, tree_cache, verified_cache):
    """Admit only bounded, original native boot output from trusted CI."""
    match=re.fullmatch(r'project-boot-([a-z][a-z0-9_]*)-([0-9]+)-([0-9]+)', artifact["name"])
    project=projects.get(match[1]) if match else None
    if not project:
        raise ValueError("unknown project identity")
    if not run.get("verified_merged_pr") and (run.get("head_branch") != "main"
            or run.get("event") != "workflow_dispatch"
            or (run.get("head_repository") or {}).get("full_name") != client.repository):
        raise ValueError("project boot run is not main or an exact merged PR")
    digest=artifact.get("digest") or ""
    if (artifact.get("expired") or artifact.get("size_in_bytes", 0) > 8 * 1024**2
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest)):
        raise ValueError("project boot archive expired, oversized or missing digest")
    artifact_id=artifact.get("id")
    if type(artifact_id) is not int or artifact_id < 1:
        raise ValueError("invalid project boot artifact ID")
    target=folder/f"project-boot-{artifact_id}"
    if target.exists():
        shutil.rmtree(target)
    try:
        raw=download_current_artifact(client,artifact_id)
        target.mkdir()
        limits=dict(config, max_archive_mib=min(config['max_archive_mib'],8),
                    max_expanded_mib=min(config['max_expanded_mib'],32))
        extract_archive(raw,target,limits,digest,allowed_files=boot_evidence.FILES)
        result=boot_evidence.validate(target,project,run,artifact["name"])
        tested_sha=result["tested_sha"]
        if not verified_pr_test_commit(client,run,tested_sha,verified_cache):
            raise ValueError("project boot source commit mismatch")
        record=dict(project_id=project["id"], config_sha256=project["config_sha256"],
                    status=result["status"], tested_sha=tested_sha,
                    cpu_count=result["cpu_count"], filelist_sha256=result["filelist_sha256"],
                    run_id=run["id"], attempt=run.get("run_attempt",1),
                    run_url=f'https://github.com/{client.repository}/actions/runs/{run["id"]}')
        if tested_sha != site_sha and verified_pr_tree_equivalent(
                client,run,tested_sha,site_sha,tree_cache):
            record["equivalent_site_sha"]=site_sha
        if result.get("traffic"):
            record["traffic"] = True
            record["workflow_conclusion"] = run["conclusion"]
            record["recorded_at"] = run.get("created_at", "")
        dump(target/'verified-boot.json',record)
    except (ValueError,OSError,zipfile.BadZipFile):
        shutil.rmtree(target,ignore_errors=True)
        raise


def collect_connected(client, config, folder, run, artifact, jobs, verified_cache):
    """Use the provider digest and original dedicated job, never a synthetic result."""
    if (artifact.get('name') != f"pcie-connected-memory-{run['id']}"
            or not (run.get('verified_merged_pr') or (
                run.get('head_branch') == 'main' and run.get('event') == 'workflow_dispatch'
                and (run.get('head_repository') or {}).get('full_name') == client.repository))):
        raise ValueError('connected artifact is not from a trusted exact run')
    digest = artifact.get('digest') or ''
    expiry = datetime.fromisoformat(artifact.get('expires_at', '').replace('Z', '+00:00'))
    if (artifact.get('expired') is not False or expiry <= datetime.now(timezone.utc)
            or not 0 < artifact.get('size_in_bytes', 0) <= 1024**2
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest)):
        raise ValueError('expired, oversized or unhashed connected artifact')
    artifact_id = artifact.get('id')
    if type(artifact_id) is not int or artifact_id < 1:
        raise ValueError('invalid connected artifact ID')
    job_id = connected.require_job(run, jobs)
    def read_tracked(path, sha):
        source = client.request(f'/repos/{client.repository}/contents/{path}?ref={sha}')
        raw = base64.b64decode(''.join(source['content'].split()), validate=True)
        if (source.get('type') != 'file' or source.get('path') != path
                or source.get('encoding') != 'base64' or len(raw) > 1024**2
                or hashlib.sha1(f'blob {len(raw)}\0'.encode()+raw).hexdigest() != source.get('sha')):
            raise ValueError('unverified connected tracked inputs')
        return raw
    target = folder/f'connected-artifact-{artifact_id}'
    raw = download_current_artifact(client, artifact_id)
    target.mkdir()
    try:
        extract_archive(raw, target, dict(config, max_archive_mib=min(1, config['max_archive_mib']),
                        max_expanded_mib=min(4, config['max_expanded_mib'])), digest,
                        allowed_files=connected.FILES, flat_archive=False)
        record = connected.validate(target, run, read_tracked, lambda sha: verified_pr_test_commit(
            client, run, sha, verified_cache))
        dump(target/'verified-connected.json', dict(record, job_id=job_id,
             artifact_id=artifact_id, expires_at=expiry.isoformat(), archive_digest=digest))
    except (ValueError, TypeError, KeyError, AttributeError, OSError, zipfile.BadZipFile):
        shutil.rmtree(target, ignore_errors=True)
        raise


class ArtifactUnavailable(ValueError):
    """The provider no longer exposes an artifact it just listed."""


def download_current_artifact(client, artifact_id):
    try:
        return client.request(f'/repos/{client.repository}/actions/artifacts/{artifact_id}/zip',
                              binary=True)
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            raise ArtifactUnavailable('expired or removed during collection') from exc
        raise


def owned_collection_entry(path):
    """Recognize this collector's cache metadata, not arbitrary numeric directories."""
    def read_metadata(file):
        if file.is_symlink() or not file.is_file():
            return None
        try:
            data=json.loads(file.read_text())
        except (ValueError, OSError):
            return None
        return data if isinstance(data, dict) else None

    if path.name=='collection.json':
        data=read_metadata(path)
        return (data is not None and set(data)=={'notes'} and isinstance(data['notes'],list)
                and all(isinstance(note,str) for note in data['notes']))
    if path.is_symlink() or not path.is_dir() or not re.fullmatch(r'[1-9][0-9]*-[1-9][0-9]*',path.name):
        return False
    run=read_metadata(path/'run.json')
    workflow=read_metadata(path/'workflow.json')
    try:
        run_key=collection_run_key(run) if run is not None else None
    except ValueError:
        return False
    return (workflow is not None and path.name==run_key
            and isinstance(workflow.get('file'),str)
            and run.get('path')==f".github/workflows/{workflow['file']}"
            and isinstance(workflow.get('label'),str)
            and isinstance(workflow.get('artifacts'),list))


def replace_collection_cache(destination, snapshot, backup):
    """Commit one complete refresh; caller must keep concurrent cache readers quiescent."""
    if destination.is_symlink():
        raise ValueError('evidence cache must not be a symlink')
    destination.mkdir(exist_ok=True)
    owned={path.name:path for path in destination.iterdir() if owned_collection_entry(path)}
    incoming=sorted(snapshot.iterdir(),key=lambda path:(path.name=='collection.json',path.name))
    for source in incoming:
        target=destination/source.name
        if source.name not in owned and (target.exists() or target.is_symlink()):
            raise ValueError(f'unowned path collides with evidence cache: {target}')
    moved=[]
    installed=[]
    try:
        for path in owned.values():
            saved=path.rename(backup/path.name)
            moved.append((saved,path))
        for source in incoming:
            target=source.rename(destination/source.name)
            installed.append((target,source))
    except OSError:
        for target,source in reversed(installed):
            target.rename(source)
        for saved,path in reversed(moved):
            saved.rename(path)
        raise


def collect_legacy_comparisons(client, config, snapshot, seed, notes):
    """Carry only the bounded, previously published original legacy routes."""
    reports=seed['reports']
    production=seed['production']
    sha=re.compile(r'[a-f0-9]{40}')
    digest=re.compile(r'sha256:[a-f0-9]{64}')
    if (seed['repository']!=client.repository or type(production['run_id']) is not int
            or production['run_id']<1 or not sha.fullmatch(production['source_sha'])
            or not re.fullmatch(r'[a-f0-9]{64}',production['site_index_sha256'])
            or not isinstance(reports,list) or len(reports)>4):
        raise ValueError('invalid or oversized legacy comparison inventory')
    run_keys=set()
    artifact_ids=set()
    result_rows=[]
    for report in reports:
        run_id,attempt,artifact_id=(report[k] for k in ('run_id','attempt','artifact_id'))
        path=re.fullmatch(r'runs/([1-9][0-9]*)-([1-9][0-9]*)/([a-z][a-z0-9-]*)/report[.]html',
                          report['report_path'])
        if (not path or any(type(i) is not int or i<1 for i in
                            (run_id,attempt,artifact_id,report['merged_pr']))
                or path.group(1,2)!=(str(run_id),str(attempt))
                or not re.fullmatch(r'[.]github/workflows/[a-zA-Z0-9_.-]+[.]yml',report['workflow'])
                or not re.fullmatch(r'[a-zA-Z0-9_.-]+',report['artifact_name'])
                or not sha.fullmatch(report['head_sha']) or not sha.fullmatch(report['tested_sha'])
                or not digest.fullmatch(report['artifact_digest'])
                or run_id in run_keys or artifact_id in artifact_ids):
            raise ValueError('invalid or duplicate original legacy report coordinates')
        run_keys.add(run_id)
        artifact_ids.add(artifact_id)
        folder=snapshot/f'{run_id}-{attempt}'
        # A currently selected producer already admitted this exact digest.
        metadata=folder/f'artifact-{artifact_id}.json'
        if metadata.is_file():
            if json.loads(metadata.read_text()).get('digest')!=report['artifact_digest']:
                raise ValueError('current and retained legacy artifact digests disagree')
            continue
        result_rows.append((report,path[3],folder))
    if not result_rows:
        return
    api=f'/repos/{client.repository}'
    deployed=client.request(f'{api}/actions/runs/{production["run_id"]}')
    if (deployed.get('id')!=production['run_id']
            or deployed.get('path')!='.github/workflows/pages.yml'
            or deployed.get('head_sha')!=production['source_sha']
            or deployed.get('head_branch')!='main' or deployed.get('event')!='workflow_dispatch'
            or deployed.get('status')!='completed' or deployed.get('conclusion')!='success'
            or (deployed.get('repository') or {}).get('full_name')!=client.repository):
        raise ValueError('legacy inventory is not from a verified production Pages run')
    zip_bytes=0
    expanded_bytes=0
    for report,target,folder in result_rows:
        run_id,attempt,artifact_id=(report[k] for k in ('run_id','attempt','artifact_id'))
        try:
            run=client.request(f'{api}/actions/runs/{run_id}/attempts/{attempt}')
            artifact=client.request(f'{api}/actions/artifacts/{artifact_id}')
        except urllib.error.HTTPError as exc:
            if exc.code not in (404,410):
                raise
            notes.append(f'Legacy comparison {run_id}-{attempt}: original run or artifact no longer offered')
            continue
        if (run.get('id')!=run_id or run.get('run_attempt')!=attempt
                or run.get('path')!=report['workflow'] or run.get('head_sha')!=report['head_sha']
                or run.get('event')!='pull_request' or run.get('status')!='completed'
                or (run.get('repository') or {}).get('full_name')!=client.repository
                or (run.get('head_repository') or {}).get('full_name')!=client.repository
                or artifact.get('id')!=artifact_id or artifact.get('name')!=report['artifact_name']
                or artifact.get('digest')!=report['artifact_digest']
                or (artifact.get('workflow_run') or {}).get('id')!=run_id):
            raise ValueError('original legacy run or artifact identity mismatch')
        if artifact.get('expired') is True:
            notes.append(f'Legacy comparison {run_id}-{attempt}: original artifact expired')
            continue
        if artifact.get('expired') is not False:
            raise ValueError('original legacy artifact expiry could not be verified')
        size=artifact.get('size_in_bytes')
        if type(size) is not int or not 0<size<=1024**2-zip_bytes:
            raise ValueError('legacy comparison ZIP budget exceeded')
        pr=client.request(f'{api}/pulls/{report["merged_pr"]}')
        head=pr.get('head') or {}
        base=pr.get('base') or {}
        if (not pr.get('merged_at') or pr.get('number')!=report['merged_pr']
                or head.get('sha')!=report['head_sha'] or head.get('ref')!=run.get('head_branch')
                or base.get('ref')!='main'
                or (base.get('repo') or {}).get('full_name')!=client.repository):
            raise ValueError('original legacy run was not verified as merged to main')
        run['verified_merged_pr']=report['merged_pr']
        if not verified_pr_test_commit(client,run,report['tested_sha']):
            raise ValueError('original legacy tested SHA is not attested by its merged PR')
        run['verified_tested_shas']=[report['tested_sha']]
        try:
            raw=download_current_artifact(client,artifact_id)
        except ArtifactUnavailable:
            notes.append(f'Legacy comparison {run_id}-{attempt}: original artifact no longer offered')
            continue
        if len(raw)!=size:
            raise ValueError('original legacy artifact size mismatch')
        zip_bytes+=len(raw)
        # The seed must refer to one original report, never a bundled artifact
        # that could silently admit another test or a new canonical result.
        path=folder/f'artifact-{artifact_id}'
        path.mkdir(parents=True)
        limits=dict(config,max_archive_mib=min(config['max_archive_mib'],1),
                    max_expanded_mib=min(config['max_expanded_mib'],8))
        extract_archive(raw,path,limits,report['artifact_digest'],evidence_only=True)
        expanded_bytes+=sum(f.stat().st_size for f in path.rglob('*') if f.is_file())
        if expanded_bytes>8*1024**2:
            raise ValueError('legacy comparison expanded budget exceeded')
        results=list(path.rglob('result.json'))
        traces=list(path.rglob('protocol-transactions.json'))
        if len(results)!=1 or len(traces)!=1 or results[0].parent!=traces[0].parent:
            raise ValueError('legacy comparison archive must contain one original result and capture')
        result=json.loads(results[0].read_text())
        plan=json.loads((results[0].parent/'plan.json').read_text())
        trace_run=json.loads(traces[0].read_text())['run']
        if (result.get('target')!=target or trace_run.get('target')!=target
                or trace_run.get('commit')!=report['tested_sha']
                or results[0].parent.name not in (target,path.name)
                or verify_archived_identity(results[0].parent,plan,result,target,run) is not None
                or invalid_artifact_trace_provenance(path,run)):
            raise ValueError('legacy comparison original capture failed source or route verification')
        if not (folder/'run.json').is_file():
            dump(folder/'run.json',run)
            dump(folder/'workflow.json',{'file':Path(report['workflow']).name,
                 'label':run['name'],'artifacts':[report['artifact_name']]})
        else:
            active=json.loads((folder/'run.json').read_text())
            if (active.get('head_sha')!=run['head_sha']
                    or active.get('verified_merged_pr')!=run['verified_merged_pr']):
                raise ValueError('refresh disagrees with original legacy run provenance')
            active['verified_tested_shas']=sorted(set(active.get('verified_tested_shas',[])) |
                                                  {report['tested_sha']})
            dump(folder/'run.json',active)
        dump(folder/f'artifact-{artifact_id}.json',dict(artifact,retained_legacy_path=report['report_path']))


def collect(client,config,destination,legacy_seed=None):
    destination.parent.mkdir(parents=True,exist_ok=True)
    # Collect outside the live cache. No API failure can partially change
    # the preceding snapshot, and no expired/unselected artifact is reused.
    with tempfile.TemporaryDirectory(prefix='.pages-evidence-',dir=destination.parent) as staging:
        temp=Path(staging)
        snapshot=temp/'snapshot'
        backup=temp/'previous'
        snapshot.mkdir()
        backup.mkdir()
        collect_snapshot(client,config,snapshot,legacy_seed)
        replace_collection_cache(destination,snapshot,backup)


def collect_snapshot(client,config,destination,legacy_seed=None):
    producers=discover_test_workflows()
    merged_heads=merged_main_pr_heads(client)
    selected,notes=select_workflow_runs(
        client,producers,merged_heads,config["history_per_workflow"],
        max_pages=config.get("max_history_pages_per_workflow",10))
    site_sha=subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip()
    tree_cache={}
    fabric_cache={}
    # Publish only main or exact merged-PR source; PR artifact bytes are
    # never executed by this trusted Pages job.

    verified_cache={}
    boot_projects=None
    selected_run_ids=set()
    for workflow in producers.values():
        for run in selected[workflow['file']]:
            run_key=collection_run_key(run)
            if run['id'] in selected_run_ids:
                raise ValueError('duplicate Actions run across selected workflows')
            selected_run_ids.add(run['id'])
            folder=destination/run_key
            folder.mkdir()
            dump(folder/'workflow.json',workflow)
            if run['status']!='completed':
                dump(folder/'run.json',run)
                continue
            artifacts=client.request(f'/repos/{client.repository}/actions/runs/{run["id"]}/artifacts?per_page=100')['artifacts']
            # Only collect named archives uploaded by this CI workflow.
            connected_jobs = None
            for artifact in artifacts:
                if workflow['file'] == connected.WORKFLOW:
                    if (artifact.get('name') != f"pcie-connected-memory-{run['id']}"
                            or run.get('conclusion') != 'success' or artifact.get('expired') is not False):
                        continue
                    try:
                        if connected_jobs is None:
                            connected_jobs = client.request(
                                f'/repos/{client.repository}/actions/runs/{run["id"]}'
                                f'/attempts/{run.get("run_attempt", 1)}/jobs?per_page=100')['jobs']
                        collect_connected(client, config, folder, run, artifact,
                                          connected_jobs, verified_cache)
                    except urllib.error.HTTPError as exc:
                        if exc.code not in (404, 410):
                            raise
                        notes.append(f"Run {run['id']}: connected source or job no longer available")
                    except (ValueError, TypeError, KeyError, OSError, AttributeError, zipfile.BadZipFile) as exc:
                        notes.append(f"Run {run['id']}: excluded unverified connected archive ({exc})")
                    continue
                if (workflow['file'] == boot_evidence.WORKFLOW
                        and artifact['name'].startswith('project-boot-')):
                    if boot_projects is None:
                        from project_catalog import projects
                        boot_projects={p["id"]:p for p in projects(ROOT)}
                    try:
                        collect_project_boot(client, config, folder, run, artifact,
                                             boot_projects, site_sha, tree_cache, verified_cache)
                    except urllib.error.URLError:
                        raise
                    except (ValueError, OSError, zipfile.BadZipFile) as exc:
                        notes.append(f'Run {run["id"]}, artifact {artifact["name"]}: '
                                     f'excluded unverified project boot evidence ({exc})')
                    continue
                allowed=workflow['artifacts']
                if not any(artifact['name']==pattern or
                           ('${' in pattern and artifact['name'].startswith(pattern.split('${',1)[0]))
                           for pattern in allowed):
                    continue
                if artifact.get('size_in_bytes',0)>config['max_archive_mib']*1024**2:
                    notes.append(f'Run {run["id"]}: archive too large {artifact["name"]}')
                    continue
                if artifact['expired']:
                    notes.append(f'Run {run["id"]}: expired artifact {artifact["name"]}')
                    continue
                artifact_id=artifact['id']
                if type(artifact_id) is not int or artifact_id < 1:
                    raise ValueError('invalid Actions artifact ID')
                target=folder/f'artifact-{artifact_id}'
                try:
                    raw=download_current_artifact(client,artifact_id)
                except ArtifactUnavailable as exc:
                    notes.append(f'Run {run["id"]}, artifact {artifact["name"]}: {exc}')
                    continue
                target.mkdir()
                extract_archive(raw,target,config,artifact.get('digest'),evidence_only=True)
                (target/'.complete').write_text('verified\n')
                # A partially archived immutable run identity is not a
                # publishable legacy result. Exclude that archive while
                # retaining other independent, source-verified CI artifacts.
                invalid=invalid_artifact_identity_provenance(target,run)
                if invalid:
                    shutil.rmtree(target)
                    notes.append(
                        f'Run {run["id"]}, artifact {artifact["name"]}: '
                        f'excluded unverified identity ({invalid})')
                    # CI logs must show which archive was quarantined, not
                    # just a generic downstream "Unmeasured" state.
                    print("PUBLICATION QUARANTINE: " + notes[-1], flush=True)
                    continue
                try:
                    runner_revisions=authenticated_runner_revisions(
                        client,run,target,verified_cache)
                except ValueError as exc:
                    shutil.rmtree(target)
                    notes.append(f'Run {run["id"]}, artifact {artifact["name"]}: '
                                 f'excluded unverified runner source ({exc})')
                    continue
                if run.get('verified_merged_pr') is not None:
                    verified=set(run.get('verified_tested_shas',[])) | runner_revisions
                    invalid=None
                    for trace_file in [*target.rglob('axi-transactions.json'), *target.rglob('protocol-transactions.json')]:
                        trace_run=json.loads(trace_file.read_text()).get('run',{})
                        tested_sha=trace_run.get('commit')
                        if not verified_pr_test_commit(client,run,tested_sha,verified_cache):
                            invalid=f'PR merge commit not verifiable: {tested_sha}'
                            break
                        verified.add(tested_sha)
                        if verified_pr_tree_equivalent(client,run,tested_sha,site_sha,tree_cache):
                            matches=run.setdefault('verified_equivalent_site_shas',{})
                            matches[tested_sha]=site_sha
                    if invalid:
                        # Do not publish artifacts with unverified tested SHAs.
                        shutil.rmtree(target)
                        notes.append(f'Run {run["id"]}, artifact {artifact["name"]}: excluded ({invalid})')
                        continue
                    run['verified_tested_shas']=sorted(verified)
                # One legacy/incorrectly relabeled CI artifact must never
                # hide unrelated verified tests or take the full hub offline.
                # Keep the strict provenance contract: quarantine the entire
                # offending archive and expose the cause in publication notes.
                invalid=invalid_artifact_trace_provenance(target,run)
                if invalid:
                    shutil.rmtree(target)
                    notes.append(
                        f'Run {run["id"]}, artifact {artifact["name"]}: '
                        f'excluded unverified capture ({invalid})')
                    continue
                # For clean CI captures, attest execution-input equivalence
                # against the current published source using authenticated Git
                # blob IDs. Never infer that a changed RTL still has old timing.
                for trace_file in target.rglob('axi-transactions.json'):
                    trace_run=json.loads(trace_file.read_text()).get('run',{})
                    tested_sha=trace_run.get('commit')
                    if (trace_run.get('dirty') is False
                            and str(trace_run.get('workflow_run_id'))==str(run['id'])
                            and str(trace_run.get('workflow_attempt'))==str(run.get('run_attempt',1))
                            and verified_fabric_execution_equivalent(
                                client,run,tested_sha,site_sha,fabric_cache)):
                        run.setdefault('verified_equivalent_fabric_shas',{})[tested_sha]=site_sha
                dump(folder/('artifact-'+str(artifact['id'])+'.json'),artifact)
            dump(folder/'run.json',run)
    if legacy_seed is not None:
        collect_legacy_comparisons(client,config,destination,legacy_seed,notes)
    dump(destination/'collection.json',{'notes':notes})



def protocol_link_catalog(protocol_data, *, preview_per_source=12):
    """Build a bounded protocol-neutral index from verified monitor records.

    Protocol-specific fields remain opaque data owned by the VIP adapter.
    Bindings are source IDs, not inferred PHY wires or elaborated connectivity.
    """
    if not protocol_data:
        return None
    sources = {item['id']: item for item in protocol_data.get('sources', [])
               if isinstance(item, dict) and isinstance(item.get('id'), str)}
    indexed = {}
    for row in protocol_data.get('records', []):
        source = row.get('source')
        if source not in sources or row.get('kind') not in ('transaction', 'event'):
            continue
        group = indexed.setdefault(source, {
            'source': source, 'protocol': sources[source]['protocol'],
            'role': sources[source].get('role', 'unknown'),
            'clock_domain': sources[source].get('clock_domain', 'unknown'),
            'implementation': sources[source].get('implementation', 'unrecorded'),
            'count': 0, 'operations': {}, 'preview': []
        })
        group['count'] += 1
        operation = row.get('operation', 'unknown')
        group['operations'][operation] = group['operations'].get(operation, 0) + 1
        if len(group['preview']) < preview_per_source:
            group['preview'].append({
                'kind': row['kind'], 'operation': operation,
                'id': row.get('id'), 'start_ps': row.get('start_ps'),
                'end_ps': row.get('end_ps'), 'status': row.get('status'),
                # Bounded rows only; preserve native, protocol-specific fields
                # (PCIe tags/headers/bytes, Ethernet EtherType, APB regs,
                # AXI5 transaction attributes) without parsing or inference.
                'fields': row.get('fields', {})
            })
    return {'capture_complete': protocol_data.get('capture_complete') is True,
            'sources': list(indexed.values())} if indexed else None



def append_capture_only_entries(folder, run, verified_shas, output, entries, notes, repository, site_sha):
    """Publish authentic protocol JSON without inventing a canonical result.

    A source-selected stand-alone PCIe, DDR/DFI or future monitor need not
    manufacture a full-chip result.json. The observed-only status is *never*
    a PASS and cannot contribute to AXI/Fabric or DDR qualification.
    """
    for trace_file in sorted(folder.glob("artifact-*/**/protocol-transactions.json")):
        source_dir=trace_file.parent
        if (source_dir/"result.json").is_file():
            continue  # The canonical regression collector already owns it.
        try:
            payload=json.loads(trace_file.read_text())
            if (not isinstance(payload,dict) or payload.get("schema_version")!=1
                    or payload.get("capture_complete") is not True
                    or payload.get("issues") != []):
                raise ValueError("incomplete, failed, or unsupported protocol capture")
            capture_run=payload.get("run")
            if not isinstance(capture_run,dict):
                raise ValueError("capture-only trace lacks original run metadata")
            target=capture_run.get("target")
            if not isinstance(target,str) or not re.fullmatch(r"[a-z][a-z0-9-]*",target):
                raise ValueError("capture-only protocol target is invalid")
            sha=capture_run.get("commit")
            if (sha not in (verified_shas | {run["head_sha"]})
                    or capture_run.get("dirty") is not False
                    or str(capture_run.get("workflow_run_id"))!=str(run["id"])
                    or str(capture_run.get("workflow_attempt"))!=str(run.get("run_attempt",1))):
                raise ValueError("capture-only tested source/run/attempt is unverified")
            from test_identity import load as load_identity, relative_path as canonical_path
            identity_path=source_dir/"identity.json"
            selected_capture=None
            if (identity_path.exists() or identity_path.is_symlink()
                    or re.fullmatch(r"ci-[0-9]+-a[0-9]+-[a-f0-9]{12}",source_dir.name)):
                plan=json.loads((source_dir/"plan.json").read_text())
                selected_capture=load_identity(identity_path,target=target,plan=plan)
                prefix=f"ci-{run['id']}-a{run.get('run_attempt',1)}-"
                expected=selected_capture["selection"].get("filelist_sha256")
                if (plan.get("identity")!=selected_capture or plan.get("target")!=target
                        or plan.get("source_revision")!=sha
                        or plan.get("evidence_scope")!="isolated_observation_only"
                        or capture_run.get("engine")!=selected_capture["engine"]
                        or not selected_capture["run_id"].startswith(prefix)
                        or tuple(source_dir.parts[-4:])!=canonical_path(selected_capture).parts
                        or not expected
                        or hashlib.sha256((source_dir/"sources.f").read_bytes()).hexdigest()!=expected):
                    raise ValueError("capture-only identity, compiler filelist or attempt mismatch")
            source_rows=payload.get("sources")
            records=payload.get("records")
            if (not isinstance(source_rows,list) or not source_rows
                    or not isinstance(records,list) or not records):
                raise ValueError("capture-only protocol monitor inventory is empty")
            sources={}
            for source in source_rows:
                if (not isinstance(source,dict) or
                        not isinstance(source.get("id"),str) or
                        not isinstance(source.get("protocol"),str) or
                        source["id"] in sources):
                    raise ValueError("invalid or duplicated protocol source")
                sources[source["id"]]=source["protocol"]
            for record in records:
                if (not isinstance(record,dict) or
                        record.get("source") not in sources or
                        record.get("protocol")!=sources[record["source"]] or
                        record.get("kind") not in ("transaction","event") or
                        record.get("status") not in ("complete","observed","error") or
                        type(record.get("start_ps")) is not int or
                        type(record.get("end_ps")) is not int or
                        record["end_ps"] < record["start_ps"]):
                    raise ValueError("invalid capture-only protocol record or timing")
                if ((record["kind"]=="event") !=
                        (record["status"]=="observed")):
                    raise ValueError("capture-only event/transaction status mismatch")
            # A GitHub Pages path must not inherit hidden .tools directories
            # or arbitrary extraction internals. Keep the authenticated run,
            # artifact and source-scope identity in a stable public-safe slug.
            source_key=source_dir.relative_to(folder)
            if not source_key.parts or not re.fullmatch(r"artifact-[0-9]+",source_key.parts[0]):
                raise ValueError("unexpected archive scope for capture-only publication")
            digest=hashlib.sha256(source_key.as_posix().encode()).hexdigest()[:12]
            relative=(Path("runs")/canonical_path(selected_capture) if selected_capture else
                      Path("runs")/"capture-only"/
                      (str(run["id"])+"-"+str(run.get("run_attempt",1)))/
                      source_key.parts[0]/(target+"-"+digest))
            destination=output/relative
            if destination.exists():
                raise ValueError("duplicate capture-only publication directory")
            destination.mkdir(parents=True)
            assets=[]
            for item in sorted(source_dir.iterdir()):
                if item.is_file() and item.name in FILES:
                    shutil.copyfile(item,destination/item.name)
                    assets.append(item.name)
            compressed=compressed_assets(destination,assets)
            render_protocol_report(payload,destination/"protocols.html",
                                   capture_source=compressed.get('protocol-transactions.json'),
                                   original_download=bool(compressed.get('protocol-transactions.json')))
            # The source monitor is observed, not a conventional regression.
            # Even a successful workflow with other green jobs cannot upgrade
            # these standalone observations to a full-chip PASS.
            status=("CI "+str(run.get("conclusion") or "unfinished")).upper()
            html=(destination/"protocols.html").read_text()
            notice=('<p class="warning"><strong>ISOLATED CAPTURE ONLY — NOT A '
                    'FULL-CHIP REGRESSION PASS.</strong> Source-verifiable '
                    'protocol observations from '+escape(target)+'. '
                    'Workflow outcome: '+escape(status)+'. No regression '
                    'result.json, memory scoreboard or cross-domain path '
                    'latency is implied.</p>')
            (destination/"report.html").write_text(
                html.replace("<main>","<main>"+notice,1))
            decorate_run_pages(destination,relative,repository,site_sha or run['head_sha'],shell_fn=shell)
            entry={
                "target":target, "suite":"protocol",
                "evidence_only":True, "evidence_scope":"isolated_observation_only",
                "workflow_conclusion":run.get("conclusion"),
                "passed":None, "expected_failure":None,
                "run_id":run["id"], "attempt":run.get("run_attempt",1),
                "source_sha":sha, "recorded_at":run["created_at"],
                "workflow":run["label"], "workflow_url":run["html_url"],
                "path":str(relative/"report.html"), "assets":assets,
                "axi":False, "protocols":sorted(set(sources.values())),
                "protocol_observations":len(records),
                "protocol_links":protocol_link_catalog(payload),
                "flow_steps":0, "identity_status":"capture_only_no_result_json",
            }
            if selected_capture:
                entry.update(
                    canonical_id=canonical_path(selected_capture).as_posix(),
                    canonical_url=(relative/"report.html").as_posix(),
                    config_target=selected_capture["config_target"],
                    testname=selected_capture["testname"],
                    simulator=selected_capture["simulator"],
                    execution_id=selected_capture["run_id"],
                    identity_status="source_verified_capture_only",
                )
            if compressed:
                entry['compressed_assets']=compressed
            entries.append(entry)
        except (ValueError, TypeError, KeyError, OSError, UnicodeError) as exc:
            notes.append(
                f"Run {run['id']}: omitted unverified standalone "
                f"protocol archive {trace_file.relative_to(folder)} ({exc})")


def append_connected_entries(folder, run, output, entries, notes, repository, site_sha):
    for receipt in sorted(folder.glob('connected-artifact-*/verified-connected.json')):
        try:
            record = json.loads(receipt.read_text())
            canonical = record['canonical_id']
            tested = record['tested_sha']
            if (run.get('conclusion') != 'success' or not connected.matches_run(canonical, run)
                    or not re.fullmatch('[a-f0-9]{40}', tested)
                    or not re.fullmatch('sha256:[a-f0-9]{64}', record['archive_digest'])
                    or any(type(record[k]) is not int or record[k] < 1 for k in ('artifact_id', 'job_id', 'sources'))
                    or receipt.parent.name != f"connected-artifact-{record['artifact_id']}"
                    or datetime.fromisoformat(record['expires_at']) <= datetime.now(timezone.utc)):
                raise ValueError('unverified or expired connected collection receipt')
            source = receipt.parent/canonical
            assets = sorted(connected.FILES)
            for name in assets:
                asset = source/name
                if asset.is_symlink() or connected.digest(asset.read_bytes()) != record['files'][name]:
                    raise ValueError('connected original bytes no longer match')
            relative = Path('runs')/canonical
            destination = output/relative
            if destination.exists():
                raise ValueError('duplicate canonical connected report')
            destination.mkdir(parents=True)
            for name in assets:
                shutil.copyfile(source/name, destination/name)
            job_url = f"https://github.com/{repository}/actions/runs/{run['id']}/job/{record['job_id']}"
            archive_url = f"https://github.com/{repository}/actions/runs/{run['id']}/artifacts/{record['artifact_id']}"
            body = ('<p><strong>ISOLATED HOST-TO-SRAM CHECK PASSED</strong>. Not a full-chip regression '
                    'or a measured Fabric route. The original host wrote through the real PCIe bridge and '
                    'generated NoC to SRAM and verified the returned bytes. No traffic trace or latency is inferred.</p>'
                    f'<p>Tested SHA <code>{tested}</code> · {record["sources"]} compiler inputs · '
                    f'<a href="{escape(job_url)}">Native CI job</a> · '
                    f'<a href="{escape(archive_url)}">Original CI archive</a></p><ul>'
                    + ''.join('<li>'+asset_link(name,{})+'</li>' for name in assets)+'</ul>')
            page = (relative/'report.html').as_posix()
            (destination/'report.html').write_text(shell('PCIe host-to-SRAM roundtrip', body,
                                                         relative/'report.html', repository, site_sha or run['head_sha']))
            entries.append(dict(target=connected.TARGET, suite='isolated-checker', project_id=None,
                 evidence_only=True, evidence_scope=connected.SCOPE, passed=None, expected_failure=None,
                 path=page, canonical_url=page, canonical_id=canonical,
                 simulator='verilator', config_target=canonical.split('/')[1],
                 testname='host-to-sram-roundtrip', execution_id=canonical.split('/')[-1],
                 source_sha=tested, run_id=run['id'], attempt=run.get('run_attempt', 1), workflow=run['label'],
                 workflow_url=run['html_url'], workflow_conclusion=run['conclusion'],
                 recorded_at=run['created_at'], assets=assets, axi=False, protocols=[], flow_steps=0,
                 identity_status='source_verified_isolated_checker'))
        except (ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
            notes.append(f"Run {run['id']}: omitted unverified connected report ({exc})")


def evidence_index(evidence,output,repository,site_sha=None):
    runs,entries,notes=[],[],[]
    if (evidence/'collection.json').exists():notes=json.loads((evidence/'collection.json').read_text()).get('notes',[])
    for file in sorted(evidence.glob('*/run.json')):
        source=json.loads(file.read_text())
        workflow=json.loads((file.parent/'workflow.json').read_text())
        run={k:source.get(k) for k in ('id','name','status','conclusion','head_sha','head_branch','run_attempt','html_url','created_at','updated_at','path')}
        run['label']=workflow['label']
        verified_shas=set(source.get('verified_tested_shas',[]))
        # The PR head is not necessarily the commit the runner checked out.
        run['tested_sha']=(next(iter(verified_shas)) if len(verified_shas)==1 else run['head_sha'])
        if run['head_branch']!='main':
            number=source.get('verified_merged_pr')
            if source.get('event')!='pull_request' or type(number) is not int or number<=0:
                raise ValueError('publication cache contains unverified non-main run')
            run['merged_pr']=number
        runs.append(run)
        if workflow.get('file') == connected.WORKFLOW:
            append_connected_entries(file.parent, run, output, entries, notes, repository, site_sha)
            continue
        found=set()
        for result_path in sorted(file.parent.glob('artifact-*/**/result.json')):
            result=json.loads(result_path.read_text())
            target=result.get('target','')
            if not isinstance(target,str) or not re.fullmatch(r'[a-z][a-z0-9-]*',target):
                raise ValueError('invalid target in CI result artifact')
            if target in found:raise ValueError('duplicate target evidence in one workflow run')
            found.add(target)
            source_dir=result_path.parent
            plan=json.loads((source_dir/'plan.json').read_text()) if (source_dir/'plan.json').exists() else {}
            # Verify immutable identity BEFORE determining the artifact layout:
            # a canonical writer's leaf is a unique run_id, not its legacy
            # target. Accept it only when the original identity matches both
            # plan/result and the last four directory components. Old target-
            # named archives retain their original acceptance policy.
            from test_identity import relative_path as canonical_path
            selected_identity=verify_archived_identity(source_dir,plan,result,target,run)
            legacy_location=(target==source_dir.name or
                             re.fullmatch(r'artifact-[0-9]+',source_dir.name) is not None)
            canonical_location=(selected_identity is not None and
                                tuple(source_dir.parts[-4:])==
                                canonical_path(selected_identity).parts)
            if not (legacy_location or canonical_location):
                raise ValueError('invalid target in CI result artifact')
            # Canonical names are the *only* published paths for new runs.
            # Historical captures lack immutable identity and stay under their
            # original verified run/target path for explicit comparison.
            relative=(Path('runs')/canonical_path(selected_identity)
                      if selected_identity is not None else
                      Path('runs')/(str(run['id'])+'-'+str(run.get('run_attempt',1)))/target)
            artifact_metadata=file.parent/(result_path.relative_to(file.parent).parts[0]+'.json')
            retained_path=(json.loads(artifact_metadata.read_text()).get('retained_legacy_path')
                           if artifact_metadata.is_file() else None)
            if retained_path and (selected_identity is not None
                                  or retained_path!=(relative/'report.html').as_posix()):
                raise ValueError('retained legacy comparison cannot change identity or route')
            destination=output/relative
            if destination.exists():
                raise ValueError('duplicate published canonical run or historical evidence path')
            destination.mkdir(parents=True,exist_ok=False)
            assets=[]
            try:
                compiler_inputs=archived_selected_rtl_manifest(source_dir,plan,selected_identity,run)
            except (ValueError,KeyError,TypeError,OSError) as exc:
                compiler_inputs=None
                notes.append(f"Run {run['id']}, {target}: compiler manifest withheld ({exc})")
            compiler_artifact=None
            if compiler_inputs is not None:
                artifact_folder=result_path.relative_to(file.parent).parts[0]
                artifact_id=re.fullmatch(r'artifact-([1-9][0-9]*)',artifact_folder)
                if (artifact_id and (file.parent/artifact_folder/'.complete').is_file()
                        and type(run['id']) is int and run['id'] > 0):
                    compiler_artifact=int(artifact_id[1])
            compiler_note=''
            if compiler_inputs is not None:
                compiler_note=(f'<p><a href="{SELECTED_RTL_MANIFEST}">Archived compiler input manifest</a>'
                               f' · {compiler_inputs["source_count"]} selected RTL sources. '
                               'Source selection only, not execution or traffic proof.</p>')
                if compiler_artifact is not None:
                    compiler_note+=(f'<p><a href="https://github.com/{escape(repository, quote=True)}'
                                    f'/actions/runs/{run["id"]}/artifacts/{compiler_artifact}">'
                                    'Original selected RTL archive in CI</a> (subject to GitHub retention).</p>')
            for item in source_dir.iterdir():
                if item.name==SELECTED_RTL_MANIFEST and compiler_inputs is None:
                    continue
                if item.is_file() and (item.name in FILES or item.suffix in ('.log','.f')):
                    shutil.copyfile(item,destination/item.name);assets.append(item.name)
            # Benchmark-run publication must retain and independently check
            # the selected cases against original passive AXI transactions.
            # Merely emitting a planned benchmark cannot populate timing.
            if plan.get('report',{}).get('fabric_benchmark') and result.get('passed') is True:
                from fabric_benchmark import validate as validate_fabric
                selected_bench=source_dir/'fabric-benchmark-plan.json'
                verified_bench=source_dir/'fabric-benchmark-evidence.json'
                if not selected_bench.is_file() or not verified_bench.is_file():
                    raise ValueError('passing latency benchmark lacks complete proof')
                stored=json.loads(verified_bench.read_text())
                original=json.loads((source_dir/'axi-transactions.json').read_text())
                checked=validate_fabric(original,json.loads(selected_bench.read_text()))
                if checked!=stored or stored.get('scope')!=target:
                    raise ValueError('archived latency benchmark proof disagrees with accepted AXI')
            compressed=compressed_assets(destination,assets)
            trace_path=source_dir/'axi-transactions.json'
            trace=json.loads(trace_path.read_text()) if trace_path.exists() else None
            protocol_path=source_dir/'protocol-transactions.json'
            protocol_data=json.loads(protocol_path.read_text()) if protocol_path.exists() else None
            # Trust MRS only if this exact artifact's independent scoreboard
            # agrees with its separately captured DFI protocol events.
            mrs_path=source_dir/'ddr4_mrs_evidence.json'
            mr_view=None
            if mrs_path.is_file():
                if not protocol_path.is_file() or result.get('passed') is not True:
                    raise ValueError('unqualified DDR4 MR evidence without passing protocol capture')
                from ddr_mr_report import read_evidence
                mr_view=read_evidence(mrs_path,protocol_path)
                if target not in ('ddr4-standalone','chip-ddr4-real','chip-ethernet-ddr-pcie'):
                    raise ValueError('DDR4 MRS artifact belongs to an unrelated target')
            flow_path=source_dir/'test-flow.json'
            flow_data=json.loads(flow_path.read_text()) if flow_path.exists() else None
            # Runner dispatch is a separate factual command-bound envelope, not
            # a competing intended-flow viewer or proof of internal actions.
            selected_correlation=source_dir/'selected-flow-correlation.json'
            selected_path=source_dir/'selected-test-plan.json'
            runner_path=source_dir/'runner-events.json'
            from runtime_contract import load as load_selected_plan, check_events
            runtime_selected=(load_selected_plan(selected_path,target)
                              if selected_path.is_file() else None)
            if selected_correlation.is_file():
                correlated=json.loads(selected_correlation.read_text())
                if (runtime_selected is None or result.get('passed') is not True
                        or correlated.get('status')!='observed_required_milestones'
                        or correlated.get('plan_sha256')!=runtime_selected['plan_sha256']
                        or correlated.get('evidence_kind')!=
                           'observed_flow_milestones_not_all_internal_actions'):
                    raise ValueError('historical selected flow correlation is not source-qualified')
            if runtime_selected is not None:
                if (runtime_selected.get('identity_sha256') !=
                        (selected_identity['identity_sha256'] if selected_identity else None)):
                    raise ValueError('selected runner plan and canonical run identity disagree')
                if (runtime_selected.get('source_revision') not in verified_shas | {run['head_sha']}
                        or runtime_selected.get('engine')!=plan.get('engine')
                        or runtime_selected.get('stage')!=plan.get('stage')):
                    raise ValueError('selected historical command plan disagrees with tested run')
                if runner_path.is_file():
                    runner_data=json.loads(runner_path.read_text())
                    if (runner_data.get('target')!=target or
                            runner_data.get('plan_sha256')!=runtime_selected['plan_sha256']):
                        raise ValueError('runner dispatch fingerprint differs from selected plan')
                    if len(runner_data.get('events',[])) == 2*len(runtime_selected['command_argv']):
                        check_events(runtime_selected,runner_data['events'])
                    elif result.get('passed') is True:
                        raise ValueError('passing run lacks complete command dispatch events')
                elif result.get('passed') is True and runtime_selected['command_argv']:
                    raise ValueError('passing run lacks observed command dispatch')
            latency_path=source_dir/'traffic-latency.json'
            latency_data=json.loads(latency_path.read_text()) if latency_path.exists() else None
            variant_view=None
            variant_graph=None
            view_file=source_dir/'variant-connectivity.json'
            if view_file.is_file():
                from variant_connectivity import render_html as render_variant_html
                variant_view=json.loads(view_file.read_text())
                variant_graph=json.loads((source_dir/'variant-topology.json').read_text())
                manifest_bytes=(source_dir/'variant-chip-manifest.json').read_bytes()
                orig_manifest=variant_view.get('source_manifest')
                names=variant_view.get('source_sha256') or {}
                expected_manifest_hash=names.get(orig_manifest)
                if (variant_view.get('schema_version')!=1
                        or variant_view.get('target')!=target
                        or variant_view.get('top')!=plan.get('top')
                        or variant_view.get('elaborated') is not False
                        or variant_view.get('observed_protocol_traffic') is not False
                        or variant_view.get('source_proof')!=
                           'generator_manifest_plus_selected_RTL_filelist_plus_actual_AXImon_taps_not_elaboration'
                        or not isinstance(expected_manifest_hash,str)
                        or hashlib.sha256(manifest_bytes).hexdigest()!=expected_manifest_hash):
                    raise ValueError('variant inventory source provenance or selected manifest mismatch')
                source_chip=json.loads(manifest_bytes)
                if (source_chip.get('top')!='soc_top'
                        or plan.get('top') not in (source_chip.get('testbench'),
                                                   source_chip.get('dma_testbench'))):
                    raise ValueError('variant chip source does not match selected testbench')
                if (variant_graph.get('variant_source_manifest_sha256')!=expected_manifest_hash
                        or variant_graph.get('variant_top_source_sha256') !=
                           names.get(variant_view.get('selected_soc_top'))
                        or variant_graph.get('status')!='selected_generated_variant_topology_not_elaborated'):
                    raise ValueError('variant 2D diagram differs from selected RTL/source manifest')
                configured_protocol_sources=variant_view.get('protocol_sources') or []
                if configured_protocol_sources and result.get('passed') is True:
                    if not protocol_data or protocol_data.get('capture_complete') is not True:
                        raise ValueError('passing variant has no complete required native protocol capture')
                    actual_sources={r['id']:r for r in protocol_data.get('sources',[])}
                    for declared in configured_protocol_sources:
                        observed=actual_sources.get(declared['id'])
                        if observed is None or any(
                                observed.get(key)!=declared.get(key)
                                for key in ('protocol','clock_domain','role','implementation','modeling')):
                            raise ValueError('passing native protocol source differs from selected YAML catalog')
                records=variant_view.get('boundaries')
                if (not isinstance(records,list) or
                        len(records)!=variant_view.get('summary',{}).get('monitors')
                        or len({r.get('id') for r in records})!=len(records)
                        or trace is None or
                        {r['id'] for r in records} !=
                        {m['id'] for m in trace['sections']['axi']['monitors']}):
                    raise ValueError('variant AXI monitor inventory differs from accepted per-run report')
            # Memory lifetimes must be re-derived from actual archived RTL
            # run inputs before being displayed. Never trust artifact HTML or
            # an unverified memory-lifetimes.json at face value.
            memory_view=None
            memory_file=source_dir/'memory-lifetimes.json'
            if memory_file.is_file():
                from scenario_memory_trace import build as build_memory
                mode=plan.get('firmware_mode')
                if mode not in ('cpu_dma_scenario','scenario_bfm') or result.get('passed') is not True:
                    raise ValueError('memory lifetime artifact from unqualified scenario')
                original_plan=(source_dir/'variant/scenario-plan.json'
                               if mode=='cpu_dma_scenario' else source_dir/'scenario-plan.json')
                execution_file=source_dir/'scenario-execution.json'
                if (not original_plan.is_file() or not execution_file.is_file()
                        or trace is None):
                    raise ValueError('memory lifetime artifact lacks its original run inputs')
                memory_view=build_memory(
                    original_plan.read_bytes(),axi=trace,
                    execution=json.loads(execution_file.read_text()),result=result)
                if memory_view != json.loads(memory_file.read_text()):
                    raise ValueError('archived memory lifetime table differs from verified evidence')
                shutil.copyfile(original_plan,destination/'scenario-plan.json')
            if flow_data is not None:
                planned=plan.get('report',{}).get('flow',{}).get('required_steps')
                status=result.get('test_flow',{})
                if (flow_data.get('schema_version')!=1 or
                        flow_data.get('expected_steps')!=planned or
                        flow_data.get('passed') is not status.get('passed') or
                        len(flow_data.get('rows',[])) != status.get('steps')):
                    raise ValueError('test-flow JSON disagrees with verified regression plan/result')
                render_test_flow(flow_data,destination/'test-flow.html')
            # Preserve source-selected per-run declared intent. Never load
            # the current website's scenario definition into historical runs:
            # the tested revision may have selected different actions/args.
            archived=source_dir/'planned-flow.json'
            if archived.is_file():
                declared=json.loads(archived.read_text())
                intended=validate_snapshot(declared,target=target)
                snapshot_status='captured_before_simulation'
                declared_hash=declared['plan_sha256']
            else:
                # Legacy archives lack selected plans. Show only the exact
                # regression metadata present in that archive, never today's
                # scenario actions or a fictitious dispatch record.
                intended=intended_flow_plan(target,plan)
                snapshot_status='legacy_run_selection_not_archived'
                declared_hash=None
            if flow_data is not None:
                observed_hash=flow_data.get('planned_flow_sha256')
                if declared_hash is not None and observed_hash != declared_hash:
                    raise ValueError('observed test-flow evidence references a different selected plan')
                if declared_hash is None and observed_hash is not None:
                    raise ValueError('observed test-flow SHA lacks original archived plan')
            dump(destination/'test-intent.json',intended)
            if latency_data is not None and (
                    not protocol_data or protocol_data.get('latency')!=latency_data):
                raise ValueError('published PCIe latency summary differs from verified protocol report')
            if protocol_data and protocol_data.get('latency') and latency_data is None:
                raise ValueError('PCIe latency evidence file missing')
            compile_only = (result.get('stage') == 'build' or plan.get('mode') == 'compile'
                            or plan.get('engine') in ('xezim-compile', 'verilator-lint'))
            entry={'target':target,'passed':result.get('passed') is True,
                   'acceptance_scope':'compile_only' if compile_only else 'regression',
                   'fabric_scope':(plan.get('report') or {}).get('fabric_scope','unspecified'),
                   'expected_failure':plan.get('expect_failure'),'stage':result.get('stage'),
                   'run_id':run['id'],'attempt':run.get('run_attempt',1),'source_sha':run['tested_sha'],
                   'canonical_id':canonical_path(selected_identity).as_posix() if selected_identity else None,
                   'config_target':selected_identity['config_target'] if selected_identity else None,
                   'testname':selected_identity['testname'] if selected_identity else None,
                   'simulator':selected_identity['simulator'] if selected_identity else None,
                   'execution_id':selected_identity['run_id'] if selected_identity else None,
                   'identity_status':'source_verified' if selected_identity else 'historical_not_recorded',
                   'pr_head_sha':run['head_sha'],'merged_pr':run.get('merged_pr'),
                   'recorded_at':run['created_at'],'workflow':run['label'],'workflow_url':run['html_url'],
                   'path':str(relative/'report.html'),'assets':sorted(assets),
                   'compiler_inputs':compiler_inputs, 'compiler_artifact_id':compiler_artifact,
                   'axi':trace is not None,
                   'protocols':sorted({r['protocol'] for r in protocol_data.get('records',[])}) if protocol_data else [],
                   'protocol_observations':len(protocol_data['records']) if protocol_data else 0,
                   'flow_steps':len(flow_data['rows']) if flow_data else 0,
                   'variant_connectivity':variant_view is not None,
                   'variant_chip_profile':variant_view.get('chip_variant') if variant_view else None,
                   'memory_lifetimes':memory_view is not None,
                   'ddr_mrs_status':mr_view['status'] if mr_view else 'unmeasured',
                   'ddr_mrs_writes':mr_view['observed_writes'] if mr_view else None,
                   'selected_plan_sha256':runtime_selected['plan_sha256'] if runtime_selected else None,
                   'runtime_adapter':runtime_selected['adapter'] if runtime_selected else 'historical_unrecorded',
                   'planned_flow_status':snapshot_status,'planned_flow_sha256':declared_hash,
                   'planned_flow_intent':intended if declared_hash is not None else None,
                   'pcie_latency_measured':bool(latency_data and latency_data.get('passed')),
                   'result':result}
            if retained_path:
                entry['retained_legacy_comparison']=True
            if selected_identity is not None:
                # No by-test alias or competing legacy report is emitted.
                # The canonical hierarchy is the primary, single stored
                # copy of current capture, logs, filelists and run reports.
                entry['canonical_url']=(relative/'report.html').as_posix()
            if protocol_data:
                protocol_run=protocol_data.get('run',{})
                protocol_sha=protocol_run.get('commit')
                if (protocol_sha not in (verified_shas | {run['head_sha']})
                    or protocol_run.get('dirty') is not False
                    or str(protocol_run.get('workflow_run_id'))!=str(run['id'])
                    or str(protocol_run.get('workflow_attempt'))!=str(run.get('run_attempt',1))):
                    raise ValueError('protocol report provenance differs from clean CI run')
                if protocol_data.get('schema_version')!=1:
                    raise ValueError('unsupported protocol publication schema')
                entry['source_sha']=protocol_sha
                # Keep original CI protocol JSON byte-exact; generate a
                # distinct, read-only decoded view only after the separate
                # MR scoreboard has been reconciled to captured DFI pins.
                visible_protocol = protocol_data
                if mr_view is not None:
                    from ddr_mr_report import annotate_protocol
                    visible_protocol = annotate_protocol(protocol_data, mr_view)
                    dump(destination/'protocol-transactions-decoded.json',
                         visible_protocol)
                    compressed.update(compressed_assets(destination,['protocol-transactions-decoded.json']))
                    decoded_name=compressed.get('protocol-transactions-decoded.json',
                                                'protocol-transactions-decoded.json')
                    entry['protocol_decode_href']=(relative/decoded_name).as_posix()
                link_catalog = protocol_link_catalog(visible_protocol)
                if link_catalog:
                    entry['protocol_links'] = link_catalog
                # Do not publish artifact-supplied HTML. Render from verified
                # protocol JSON; never mutate the original CI capture.
                protocol_name=('protocol-transactions-decoded.json' if mr_view is not None
                               else 'protocol-transactions.json')
                render_protocol_report(visible_protocol, destination/'protocols.html',
                                       capture_source=compressed.get(protocol_name),
                                       original_download=bool(compressed.get('protocol-transactions.json')))
            if compressed:
                entry['compressed_assets']=compressed
            if variant_view is not None:
                page=render_variant_html(variant_view,variant_graph)
                (destination/'variant-architecture.html').write_text(
                    shell('Selected variant connectivity',page,
                          relative/'variant-architecture.html',repository,site_sha or run['head_sha']))
            if trace:
                tested_sha=trace['run'].get('commit')
                if (tested_sha not in (verified_shas | {run['head_sha']})
                    or trace['run'].get('dirty') is not False
                    or str(trace['run'].get('workflow_run_id'))!=str(run['id'])
                    or str(trace['run'].get('workflow_attempt'))!=str(run.get('run_attempt',1))):
                    raise ValueError('AXI report provenance differs from its clean CI workflow run')
                # Show the actual source tested by the PR merge build, not the
                # branch head supplied by the GitHub Actions run metadata.
                entry['source_sha']=tested_sha
                # The collector validated both authentic Git trees before
                # recording this equality; the publisher never trusts a
                # shared PR branch name as evidence of source equivalence.
                matches=source.get('verified_equivalent_site_shas') or {}
                if (run.get('merged_pr') and
                        matches.get(tested_sha) and
                        re.fullmatch(r'[a-f0-9]{40}',matches[tested_sha])):
                    entry['verified_site_source_sha']=matches[tested_sha]
                # Only the trusted collector sets this attestation using
                # the checked-in hardware/DV execution-input fingerprint.
                fabric_matches=source.get('verified_equivalent_fabric_shas') or {}
                if (fabric_matches.get(tested_sha)
                        and re.fullmatch(r'[a-f0-9]{40}',fabric_matches[tested_sha])):
                    entry['verified_fabric_source_sha']=fabric_matches[tested_sha]
                if mr_view is not None:
                    trace['sections']['ddr_mrs']=mr_view
                render_report(trace,destination/'report.html',
                              capture_source=compressed.get('axi-transactions.json'))
                if memory_view is not None:
                    from scenario_memory_trace import embed_in_run_report
                    embed_in_run_report(destination/'report.html',memory_view)
                html=(destination/'report.html').read_text()
                up=os.path.relpath(output,destination).replace(os.sep,'/')
                nav=f'<p style="margin:0 0 12px"><a href="{up}/index.html">Verification hub</a> · <a href="{up}/runs.html">All runs</a> · <a href="{escape(run["html_url"])}">CI evidence</a></p>'
                nav+=compiler_note+'<details><summary>Original evidence: raw events, transactions, logs, plan and filelists</summary><ul>'
                nav+=''.join('<li>'+asset_link(name,compressed)+'</li>' for name in sorted(assets))+'</ul></details>'
                if protocol_data:
                    # The canonical per-test landing page contains a visible
                    # read-only protocol viewer for *all* observed sources,
                    # not just a link or the AXI-only transaction table.
                    # Protocols HTML is always re-rendered from trusted JSON.
                    nav+=('<section class="card" id="all-protocol-traffic" '
                          'aria-label="All captured protocol traffic">'
                          '<h2>All captured protocol traffic</h2>'
                          '<p>Same test and CI attempt: Ethernet, PCIe, DFI, '
                          'AXI, APB and future monitor records, where present. '
                          'This is the independently verified protocol capture, '
                          'not a synthetic combined trace.</p>'
                          '<p><a href="protocols.html">Open full protocol explorer</a>'
                          ' · '+asset_link('protocol-transactions.json',compressed)+'</p>'
                          '<iframe src="protocols.html?embed=1" loading="lazy" '
                          'title="Source-verified per-test protocol observations" '
                          'style="display:block;width:100%;height:640px;'
                          'border:1px solid var(--line);border-radius:8px">'
                          '</iframe></section>')
                nav+=('<p><strong>Selected plan:</strong> '+escape(snapshot_status)
                      +(' · SHA-256 <code>'+escape(declared_hash[:16])+'</code>'
                        +' · <a href="planned-flow.json">Archived pre-run plan</a>'
                        if declared_hash else
                        ' · no original pre-run snapshot in this historical archive')
                      +'</p>')
                if variant_view is not None:
                    nav+=('<p><a href="variant-architecture.html">Selected variant 2D NoC/initiator/monitor diagram</a> '
                          '(generated source only; open accepted traffic below for runtime proof)</p>')
                if flow_data:
                    nav+='<p><a href="test-flow.html">INIT/RUN/CHECK verified steps</a></p>'
                (destination/'report.html').write_text(html.replace('<main>','<main>'+nav,1))
                transactions=trace['sections']['axi']['transactions']
                entry['observations']=len(transactions)
                entry['expected_errors']=sum(r.get('error_intent')=='expected' and r['role']=='initiator' for r in transactions)
                entry['undeclared_errors']=sum(r.get('error_intent')=='undeclared' and r['role']=='initiator' for r in transactions)
                entry['annotations']=trace['run'].get('annotations_available',False)
            else:
                if protocol_data and (destination/'protocols.html').is_file():
                    (destination/'report.html').write_text((destination/'protocols.html').read_text())
                    html=(destination/'report.html').read_text()
                    if '<main>' in html:
                        (destination/'report.html').write_text(
                            html.replace('<main>','<main>'+compiler_note+(
                                '<p><strong>Canonical run:</strong> <code>'+escape(canonical_path(selected_identity).as_posix())+
                                '</code> · <a href="identity.json">Immutable identity</a></p>'
                                if selected_identity else '')+render_intended_flow(intended),1))
                    decorate_run_pages(destination,relative,repository,
                                       site_sha or run['head_sha'],shell_fn=shell)
                    entries.append(entry)
                    continue
                body=compiler_note+'<p>This scope publishes its actual result, plan, filelist and logs. It has no AXI traffic observer.</p>'
                label = 'Compile/lint only' if compile_only else 'Regression'
                if compile_only:
                    body += '<p>Compiler or lint outcome only. No simulation or protocol qualification.</p>'
                if selected_identity:
                    body += ('<p><strong>Canonical run:</strong> <code>'+escape(entry['canonical_id'])+
                             '</code> · <a href="identity.json">Immutable identity</a></p>')
                body+=f'<p><strong>{label} {"PASS" if entry["passed"] else "FAIL"}</strong> · tested SHA <code>{escape(entry["source_sha"])}</code></p>'
                if entry['expected_failure']:body+='<p>Expected-failure case: '+escape(entry['expected_failure'])+'</p>'
                body+='<pre>'+escape(json.dumps(result,indent=2))+'</pre>'
                body+='<ul>'+''.join('<li>'+asset_link(name,compressed)+'</li>' for name in assets)+'</ul>'
                (destination/'report.html').write_text(shell(target,body,relative/'report.html',repository,site_sha or run['head_sha']))
            # Original report now has a definition-only flow independently of
            # the optional validated test-flow evidence overlay.
            report_html=destination/'report.html'
            if report_html.is_file():
                html=report_html.read_text()
                if '<main>' in html:
                    catalog=(runtime_selected.get('actor_monitor_catalog',{})
                             if runtime_selected else {})
                    declared=catalog.get('monitors',{})
                    source_count=declared.get('count')
                    initiators=declared.get('declared_initiators',[])
                    actor_note=(
                        '<p>Selected source monitor catalog: '+escape(str(source_count))+
                        ' boundaries, '+escape(str(len(initiators)))+
                        ' declared initiators · '+escape(declared.get('status','not_declared'))+
                        '. These are NOT proof of elaborated pins or accepted AXI traffic.</p>'
                        if source_count is not None else
                        '<p>Selected actor/monitor catalog unavailable for this run.</p>')
                    note=(
                        '<p>Selected per-run snapshot '+escape(runtime_selected['plan_sha256'][:16])+
                        ' · adapter '+escape(runtime_selected['adapter'])+
                        ' · internal steps independently instrumented only where available.</p>'+actor_note
                        if runtime_selected else
                        '<p>Historical run: command dispatch snapshot unavailable; '
                        'no unobserved actions implied.</p>')
                    if selected_identity is not None:
                        note+=('<p><strong>Canonical run:</strong> <code>'+
                               escape(canonical_path(selected_identity).as_posix())+
                               '</code> · <a href="identity.json">Immutable identity</a>. '
                               'Legacy report URL retained for historical compatibility.</p>')
                    report_html.write_text(html.replace('<main>','<main>'+note+render_intended_flow(intended),1))
            decorate_run_pages(destination,relative,repository,
                               site_sha or run['head_sha'],shell_fn=shell)
            entries.append(entry)
        append_capture_only_entries(file.parent,run,verified_shas,output,entries,notes,
                                    repository,site_sha)
    runs.sort(key=lambda r:r['created_at'],reverse=True)
    entries.sort(key=lambda r:r['recorded_at'],reverse=True)
    return runs,entries,notes



def default_project(projects):
    """The compatibility reports describe the checked-in default SoC only."""
    return next((p for p in projects if p['config']=='config/soc.yaml'),None)


def project_entries(entries, project_id, default_id):
    return [entry for entry in entries if entry.get('project_id',default_id)==project_id]


def architecture_compiler_links(entries, base, repository):
    """Expose the newest available verified original selection per target."""
    rows={}
    for entry in entries:  # evidence_index already orders newest first
        path=entry.get('path', '')
        inputs=entry.get('compiler_inputs')
        target=entry.get('target')
        if (not target or target in rows or entry.get('evidence_only') or not inputs
                or inputs.get('path')!=SELECTED_RTL_MANIFEST
                or SELECTED_RTL_MANIFEST not in entry.get('assets', ())
                or not re.fullmatch(r'runs/(?:[a-z0-9_-]+/)+report\.html',path)
                or not entry.get('canonical_id')):
            continue
        run, attempt=entry.get('run_id'), entry.get('attempt')
        if any(type(n) is not int or n < 1 for n in (run,attempt,inputs.get('source_count'))):
            continue
        prefix=escape(base,quote=True)
        manifest=Path(path).with_name(SELECTED_RTL_MANIFEST).as_posix()
        artifact=entry.get('compiler_artifact_id')
        ci=f'https://github.com/{escape(repository,quote=True)}/actions/runs/{run}'
        archive=(f' · <a href="{ci}/artifacts/{artifact}">Original RTL archive</a>'
                 if type(artifact) is int and artifact > 0 else '')
        rows[target]=(f'<li><code>{escape(target)}</code> · '
                      f'<a href="{prefix}{escape(path,quote=True)}">Run {run}, attempt {attempt}</a> · '
                      f'tested <code>{escape(str(entry.get("source_sha",""))[:12])}</code> · '
                      f'<a href="{prefix}{escape(manifest,quote=True)}">Compiler manifest</a> '
                      f'({inputs["source_count"]} inputs){archive}</li>')
    details=('The newest available verified selection per target is shown here. '
             'It may be older than this site; it does not prove a simulation passed. '
             'GitHub archives are subject to retention.')
    content=('<ul class="list">'+''.join(rows[k] for k in sorted(rows))+'</ul>'
             if rows else '<p>No verified compiler manifests published for this chip design.</p>')
    return ('<details id="arch-compiler-provenance" class="arch-signal-panel">'
            '<summary>Original compiler inputs by test target</summary>'
            f'<p class="muted">{details}</p>{content}</details>')


def project_fabric_page(project, measured=None, *, detailed=False):
    """Render declared project connectivity, never an inferred timing matrix."""
    design=project['design']
    nets=design['networks']
    links=project['data_links']
    data_network='direct_data' if 'direct_data' in nets else 'global_data'
    ingress=nets.get(data_network,{})
    rows=[('Data link',link['name'],
           (' ↔ ' if link['duplex'] else ' → ').join(link['endpoints']),'—') for link in links]
    if links:
        from fabric_report import number, windows
        # Name only exact address windows owned by this project. A link peer
        # is a configured next hop, not necessarily the final target owner.
        targets={(number(region['base']),number(region['size'])):region['name']
                 for region in project['address_map']['data']}
        for link in links:
            a,b=link['endpoints']
            directions=((a,b),(b,a)) if link['duplex'] else ((a,b),)
            for source,peer in directions:
                profile=design['noc_profiles'].get(source+'_local_data',{})
                for endpoint in profile.get('endpoints',[]):
                    if endpoint['name']!='to_'+peer:
                        continue
                    for window in windows(endpoint):
                        base,size=number(window['base']),number(window['size'])
                        target=targets.get((base,size),'Unnamed decode window')
                        rows.append(('Data address decode',source,target,
                                     f'{base:#x} via {endpoint["name"]} → {peer}'))
    rows += [('Data target',output['name'],output['target'],'—')
             for output in ingress.get('memory_outputs' if data_network=='direct_data' else 'outputs',[])]
    rows += [('Configuration','global_config',target,'—')
             for target in nets.get('global_config',{}).get('reachable_subsystems',[])]
    def table(head, entries, empty):
        if not entries:
            return '<p class="muted">'+escape(empty)+'</p>'
        return ('<div class="scroll"><table><thead><tr>'+
                ''.join('<th>'+escape(cell)+'</th>' for cell in head)+
                '</tr></thead><tbody>'+
                ''.join('<tr>'+''.join('<td>'+escape(str(cell))+'</td>' for cell in row)+'</tr>'
                        for row in entries)+'</tbody></table></div>')

    timing = ('No published project-qualified Fabric latency. Unmeasured is not zero.')
    if detailed:
        timing = 'See the route matrix above for timing and source status. Unmeasured is not zero.'
    detail=''
    if measured is not None:
        count=measured['current_measured_routes']
        if count:
            timing=f'{count} routes have qualified current-source latency for this project.'
        detail=('<p><a href="../../fabric.html">Open this project’s detailed route matrix '
                'and measured latency</a></p>')
    networks=[(network['plane'],name,network['family'],len(network['endpoints']))
              for name,network in design['noc_profiles'].items()]
    return ('<section id="project-fabric"><h2>Fabric routes</h2>'
            '<p id="project-fabric-timing" class="scope-note">'+escape(timing)+'</p>'+detail+
            '<p>Connectivity below is declared by this project’s configuration and generator profiles. '
            'An address decode shows the local egress and next hop, not measured traffic or a '
            'proof of end-to-end reachability.</p>'
            '<h3>Configured links and targets</h3>'+
            table(('Purpose','Link, ingress or source','Configured target or endpoints','Address / egress → next hop'),rows,
                  'No inter-subsystem links or targets declared.')+
            '<h3>Configured network inventory</h3>'+
            table(('Plane','Network','Family','Endpoint count'),networks,
                  'No FlooGen networks configured.')+
            '<p><a href="address-map.html">This project’s address map</a> · '
            '<a href="runs.html">This project’s test results</a></p></section>')


def project_traffic_views(base, project, boot, repository, sha):
    """Rebuild trusted viewers from a project-owned, digest-checked capture."""
    import axi_report
    import fabric_report
    import protocol_report
    relative = Path(boot["traffic"])
    folder = base/relative
    receipt = json.loads((folder/"traffic-result.json").read_text())
    capture = json.loads((folder/"axi-transactions.json").read_text())
    axi_report.render_report(capture, folder/"report.html")
    protocols = protocol_report.build(folder, {"report": {}, "target": "supernoc-latency",
                                               "engine": "cocotb-verilator"}, axi_payload=capture)
    dump(folder/"protocol-transactions.json", protocols)
    target = "supernoc-latency"
    entry = dict(project_id=project["id"], target=target, source_sha=boot["tested_sha"],
                 canonical_id=project["id"] + "/" + target, passed=True,
                 path=(relative/"report.html").as_posix(), axi=True, simulator="verilator",
                 workflow="Selected project SuperNoC RTL", workflow_url=boot["run_url"],
                 run_id=boot["run_id"], attempt=boot["attempt"], recorded_at=boot["recorded_at"],
                 protocols=["axi4"], protocol_observations=len(protocols["records"]),
                 protocol_links=protocol_link_catalog(protocols),
                 observations=len(capture["sections"]["axi"]["transactions"]),
                 assets=["axi-transactions.json"], fabric_scope="connected_noc",
                 verified_site_source_sha=boot.get("equivalent_site_sha"))
    dump(folder/"fabric-benchmark-plan.json", receipt["benchmark"])
    dump(folder/"fabric-benchmark-evidence.json", receipt["proof"])
    fabric = receipt["fabric"]
    for route in fabric["routes"]:
        route["one_beat_observations"] = []
        route["one_beat_stage_observations"] = []
    fabric_report.attach_one_beat_observations(fabric, [entry], base, sha)
    dump(base/"data/fabric.json", fabric)
    viewer = (ROOT/"tools/templates/site_fabric.html").read_text()
    viewer = viewer[:viewer.index('<p class="scope-note">')] + (
        '<p class="scope-note">Selected SuperNoC RTL with AXI agents and sparse memory. '
        'Unmeasured is not zero. Device, GMII and TLP timing remain unqualified.</p>'
        '<div class="actions"><a href="architecture.html">Architecture</a>'
        '<a href="data/fabric.json">Download fabric report JSON</a></div>') + viewer[
            viewer.index('</div>', viewer.index('<div class="actions">'))+6:]
    viewer = viewer.replace("__FABRIC_DATA__", json.dumps(fabric, separators=(",", ":")).replace("<", "\\u003c"))
    workflow = dict(id=entry["run_id"], label=entry["workflow"], html_url=boot["run_url"],
                    created_at=entry["recorded_at"], head_sha=entry["source_sha"], status="completed", conclusion=boot["workflow_conclusion"])
    tests = {target: dict(engine="cocotb-verilator", top="supernoc_tb", report={"axi": True},
                          **{"pass": "All allowed AXI windows, responses, bytes and stage samples"})}
    phases = {"init": ["Bind project AXI agents, reset and install passive monitors"],
              "run": ["Warm each route and measure serial single-beat transfers"],
              "check": ["Check status, target bytes and complete per-mesh timing"]}
    if receipt.get("ordering"):
        phases["run"].insert(0, "Stall DDR and issue ID 1 reads to DDR then CPU SRAM from both initiators")
        phases["check"].append("Check ID 1 responses and byte order on each initiator")
    intent = dict(module="dv/supernoc/test_latency.py", context=capture["run"]["context"],
                  declared_actions=sum(map(len, phases.values())), acceptance=tests[target]["pass"],
                  phases={key: [dict(label=line, kind="required_milestone",
                                     source="tools/project_traffic.py") for line in lines]
                          for key, lines in phases.items()})
    dataset = dict(repository=repository, source_sha=sha, tests=tests, entries=[entry],
                   test_intents={target: intent},
                   runs=[workflow], notes=[], test_names={target: entry["canonical_id"]})
    template = (ROOT/"tools/templates/site_runs.html").read_text()
    traffic_js = (ROOT/"tools/templates/site_runs_traffic.js").read_text()
    runs = capture_reader(template.replace("__RUN_TRAFFIC_JS__", traffic_js))
    runs = runs.replace('href="docs/repository-map.html"', 'href="files.html"')
    runs = runs.replace("__SITE_DATA__", json.dumps(dataset, separators=(",", ":")).replace("<", "\\u003c"))
    seed = capture["run"]["seed"]
    entry["seed"] = seed
    prefix = escape(relative.as_posix(), quote=True)
    provenance = (
        '<section class="card" id="project-axi-source" style="overflow-wrap:anywhere"><h2>SuperNoC run details</h2>'
        f'<p>Verilator seed <code>{int(seed)}</code> · Attempt {int(boot["attempt"])} · '
        f'<a href="{prefix}/axi-transactions.json">AXI capture</a> · '
        f'<a href="{prefix}/traffic-result.json">Benchmark and source hashes</a></p>'
        f'<p>Tested commit <code>{escape(boot["tested_sha"])}</code><br>'
        f'Configuration SHA-256 <code>{escape(receipt["source_config_sha256"])}</code><br>'
        f'File list SHA-256 <code>{escape(receipt["filelist_sha256"])}</code></p></section>')
    return dict(entry, path=f"projects/{project['id']}/" + entry["path"]), viewer, provenance + runs


def project_pages(output, projects, entries, repository, sha, *, boots=None, default_fabric=None):
    """Publish a catalog-sized project workspace without sharing B's test PASS.

    This is deliberately driven by the catalog, not a special branch for two
    named designs. Compiled CI products are linked to the source-qualified
    workflow artifact, while only checked-in RTL can be served as static files.
    """
    from project_catalog import QUALIFICATIONS
    project_ids = {p['id'] for p in projects}
    if len(project_ids) != len(projects):
        raise ValueError('duplicate project page id')
    unknown = {e.get('project_id') for e in entries
               if e.get('project_id') is not None} - project_ids
    if unknown:
        raise ValueError('run has unknown project identity: ' + str(sorted(unknown)))
    # Untagged historical evidence belongs only to the canonical default
    # SoC config, never to a newly cataloged project.
    legacy=default_project(projects)
    legacy_id=legacy['id'] if legacy else None
    cards = []
    for project in projects:
        pid = project['id']
        qualification = project['qualification']
        if qualification not in QUALIFICATIONS:
            raise ValueError('unknown project qualification')
        name = escape(project['title'])
        published = qualification == 'generated_default'
        compiled_ci = qualification == 'ci_generated_compiled'
        status = (
            'Generated RTL · detailed source-qualified test results' if published else
            'CI-selected RTL · see project compile and boot results' if compiled_ci else
            'Configuration defined · RTL not yet qualified'
        )
        cards.append(
            '<a class="project-card" href="projects/' + pid + '/index.html">'
            '<div class="eyebrow">' + escape(pid) + '</div><h2>' + name + '</h2>'
            '<p>' + escape(project['subtitle']) + '</p><p class="muted">' +
            escape(status) + '</p><span class="project-open">Open project →</span></a>'
        )
        base = output / 'projects' / pid
        (base / 'data').mkdir(parents=True, exist_ok=True)
        selected=project_entries(entries,pid,legacy_id)
        if selected and qualification=='source_contract_only':
            raise ValueError('source-only project cannot have runtime evidence')
        workflow_url = (f'https://github.com/{repository}/actions/workflows/'
                        'project-compile.yml')
        files = [
            {'role': 'Project configuration', 'path': project['config'],
             'location': 'published', 'url': '../../' + project['config']},
            {'role': 'Shared AXI and NoC contract',
             'path': 'config/interface_contracts.yaml', 'location': 'published',
             'url': '../../config/interface_contracts.yaml'},
            {'role': 'Pinned IP selection', 'path': 'config/ip.lock.yaml',
             'location': 'published', 'url': '../../config/ip.lock.yaml'},
            {'role': 'Shared Bender source manifest', 'path': 'Bender.yml',
             'location': 'published', 'url': '../../Bender.yml'},
            {'role': 'Project build recipe', 'path': 'tools/project_build.py',
             'location': 'repository',
             'url': f'https://github.com/{repository}/blob/{sha}/tools/project_build.py'},
        ]
        if published:
            for role, path in [
                ('Selected SoC RTL top', project['generated_source']),
                ('NoC RTL wrapper', 'gen/supernoc/soc_noc.sv'),
                ('Whole-chip testbench', 'gen/chip/full_chip_tb.sv'),
                ('NoC RTL inventory', 'gen/noc/floonoc/manifest.json'),
                ('Chip source manifest', 'gen/chip/manifest.json'),
                ('Selected variant review top',
                 f'gen/projects/{pid}/variants/default/rtl/soc_top.sv'),
                ('Selected variant manifest',
                 f'gen/projects/{pid}/variants/default/manifest.json'),
                ('Topology JSON', 'gen/diagrams/noc-topology.json'),
                ('AXI monitor inventory', 'gen/supernoc/axi_monitors.json')
            ]:
                candidate = ROOT / path
                if not candidate.is_file() or candidate.is_symlink():
                    raise ValueError('missing required generated project file: ' + path)
                files.append({'role': role, 'path': path,
                              'location': 'published', 'url': '../../' + path})
        elif compiled_ci:
            for role, path in [
                ('Selected SoC RTL top', 'chip/soc_top.sv'),
                ('Generated NoC wrapper', 'supernoc/soc_noc.sv'),
                ('Whole-chip testbench', 'chip/full_chip_tb.sv'),
                ('Complete selected compiler filelist', 'chip/sources.f'),
                ('Project compilation verdict', 'chip/compile-result.json'),
                ('Verilator diagnostics', 'chip/compile.log'),
                ('FlooGen instance manifest', 'noc/floonoc/manifest.json'),
                ('Selected RTL and boot inventory', 'manifest.json')
            ]:
                files.append({'role': role, 'path': path, 'location': 'ci_artifact',
                              'url': workflow_url})
        boot=(boots or {}).get(pid)
        if boot and boot["config_sha256"] != project["config_sha256"]:
            boot=None
        boot_status = ('<p class="scope-note">Native CPU cold boot: no verified '
                       "project-owned result is available.</p>")
        if boot and (published or compiled_ci):
            label = "PASS" if boot["status"] == "passed" else "FAIL"
            scope_label = "Current source" if boot["current_source"] else "Historical source"
            boot_status = ('<p class="scope-note">Native CPU cold boot: <strong>' +
                           scope_label + ' ' + label + '</strong> · tested <code>' +
                           escape(boot["tested_sha"][:12]) + '</code> · <a href="' +
                           escape(boot["run_url"], quote=True) + '">GitHub Actions run</a>' +
                           ''.join(' · <a href="' + escape(path, quote=True) + '">' +
                                   escape(name) + '</a>' for name,path in boot["logs"].items()) +
                           '. Boot is not routed protocol or payload qualification.</p>')
        if not (published or compiled_ci):
            boot_status = ''
            boot = None
        fabric_view = runs_view = ""
        if boot and boot.get("traffic"):
            entry, fabric_view, runs_view = project_traffic_views(base, project, boot, repository, sha)
            selected = [entry, *selected]
        data = dict(project, native_boot=boot, runs=[
            {'target': e.get('target'), 'path': e.get('path'),
             'source_sha': e.get('source_sha'), 'passed': e.get('passed'),
             **({'seed': e['seed']} if 'seed' in e else {})}
            for e in selected
        ], site_source_sha=sha, files=files,
            selected_compile_workflow=workflow_url,
            historical_run_records_present=bool(selected),
            current_source_functional_pass=any(
                e.get('project_id') == pid and
                e.get('source_sha') == sha and
                e.get('passed') is True for e in selected))
        dump(base / 'data/project.json', data)
        info = ('<div class="eyebrow">' + escape(pid) +
                '</div><h1>' + name + '</h1><p class="lede">' +
                escape(project['subtitle']) + '</p>')
        explorer = project.get('architecture_explorer')
        if explorer and not (output / explorer).is_file():
            raise ValueError('catalog-selected project explorer was not published: ' + explorer)
        architecture_href = 'architecture.html'
        nav = ('<div class="actions">'
               '<a href="index.html">Overview</a>'
               '<a href="' + architecture_href + '">Architecture</a>'
               '<a href="fabric.html">Fabric routes</a>'
               '<a href="address-map.html">Addresses</a>'
               '<a href="files.html">RTL &amp; files</a>'
               '<a href="runs.html">Test runs</a></div>')
        scope = ('<p class="scope-note">Generated design. Test outcomes are '
                 'qualified per original run and tested source; an older PASS '
                 'is not a PASS on this source.</p>' if published else
                 '<p class="scope-note">Selected RTL generated and compiled '
                 'in CI. Check the selected commit and archived build verdict; '
                 'no functional AXI PASS is inferred from compilation.</p>'
                 if compiled_ci else
                 '<p class="scope-note">Design configuration only. No RTL '
                 'compile or functional simulation qualified.</p>')
        overview = (info + nav + scope + boot_status +
                    '<h2>Subsystems</h2><p>' +
                    escape(' · '.join(project['subsystems'])) +
                    '</p><h2>Memory targets</h2><p>' +
                    escape(' · '.join(project['memory_targets'])) + '</p>'
                    '<h2>Design sources</h2><p><a href="files.html">'
                    'Selected top RTL, NoC and input manifests</a></p>')
        addresses = (
            '<div class="scroll"><table><thead><tr><th>Plane</th>'
            '<th>Target</th><th>Base</th><th>Size</th></tr></thead><tbody>' +
            ''.join(
                '<tr><td>' + escape(plane) + '</td><td><code>' +
                escape(item['name']) + '</code></td><td><code>' +
                escape(str(item['base'])) + '</code></td><td><code>' +
                escape(str(item['size'])) + '</code></td></tr>'
                for plane in ('data', 'config')
                for item in project['address_map'][plane]
            ) + '</tbody></table></div>'
            '<p class="muted">Address allocation does not imply a qualified '
            'transaction or verified real memory controller.</p>')
        if pid == legacy_id:
            addresses += (
                '<p><a href="../../address-map.html">Open PCIe and DDR register '
                'definitions for this chip</a>. Observed accesses remain in '
                '<a href="runs.html">individual test reports</a>.</p>')
        file_rows = ''.join(
            '<tr><td>' + escape(item['role']) + '</td>'
            '<td><code>' + escape(item['path']) + '</code></td>'
            '<td><a href="' + escape(item['url'], quote=True) + '">' +
            ('Open file' if item['location'] == 'published' else
             'Open source' if item['location'] == 'repository' else
             'CI artifact') + '</a></td></tr>'
            for item in files
        )
        files_page = (
            '<p>Selected top, build inputs, generated NoC and testbench '
            'sources for this project. All files retain their own source '
            'identity; external IP remains pinned by the shared lockfile.</p>' +
            ('<p class="scope-note">CI-generated RTL is stored in the '
             '<a href="' + escape(workflow_url, quote=True) +
             '">project compile workflow</a> under the artifact named '
             '<code>project-compile-' + escape(pid) +
             '-&lt;run_id&gt;</code>. Open the latest successful run '
             'for the matching source SHA, then download its artifact. '
             'These files are not copied into the static website.</p>'
             if compiled_ci else '') +
            '<div class="scroll"><table><thead><tr><th>Purpose</th>'
            '<th>Path</th><th>Location</th></tr></thead><tbody>' +
            file_rows + '</tbody></table></div>' +
            '<p><a href="data/project.json">Machine-readable selected file '
            'index and source fingerprints</a></p>'
        )
        if selected:
            run_rows = ''.join(
                '<li><a href="../../' + escape(e['path'], quote=True) + '">' +
                escape(str(e['target'])) + '</a> · ' +
                ('Recorded PASS' if e.get('passed') is True else
                 'Recorded FAIL' if e.get('passed') is False else
                 'Outcome unavailable') + ' · tested <code>' +
                escape(str(e.get('source_sha', 'unknown'))[:12]) +
                '</code></li>' for e in selected if e.get('path')
            )
            runs = ('<p class="scope-note">Per-run source, selected variant '
                    'and captured traffic are authoritative.</p>'
                    '<ul class="list">' + run_rows + '</ul>')
            if pid==legacy_id:
                runs+='<p><a href="../../runs.html">Full archived test viewer for this project</a></p>'
        else:
            runs = ('<p class="empty">No project-qualified traffic-test rows are published. '
                    'Other project results are not substituted.</p>')
        planned = "".join(
            "<li>" + escape(scope["name"]) + " · " + escape(scope.get("status", "declared"))
            + " · " + escape(", ".join(scope.get("checks", []))) + "</li>"
            for scope in project.get("verification_scopes", []))
        runs = boot_status + runs + runs_view
        if planned:
            runs += "<h2>Configured verification scopes</h2><ul>" + planned + "</ul>"
        # Every project uses the exact SAME architecture page and diagram
        # renderer. A project-owned detailed compiler-parsed explorer is an
        # optional drill-down, not an alternate main architecture UI.
        template = (ROOT/'tools/templates/site_project_hierarchy.html').read_text()
        hierarchy = json.dumps({
            'id': pid, 'title': project['title'],
            'config': project['config'],
            'config_sha256': project['config_sha256'],
            'qualification': qualification,
            'design': project['design'],
            'layout': project.get('layout'),
            'address_map': project['address_map'],
        }, separators=(',', ':')).replace('<', '\\u003c')
        topology_js = (ROOT/'tools/templates/site_project_topology.js').read_text()
        composition_js = (ROOT/'tools/templates/site_project_composition.js').read_text()
        if topology_js.count('/*__COMPOSITION_IMPL__*/') != 1:
            raise ValueError('missing project composition renderer insertion point')
        topology_js = topology_js.replace('/*__COMPOSITION_IMPL__*/', composition_js)
        detailed = (
            '<div class="actions"><a href="../../' +
            escape(explorer, quote=True) +
            '">Open detailed generated RTL / router / signal explorer</a></div>'
            if explorer else
            '<p class="muted">Compiler-parsed RTL/router-level explorer '
            'not published for this project. Build source files and '
            'compile verdicts remain available under RTL &amp; files.</p>'
        )
        architecture = (info + nav +
                        template.replace('__PROJECT_HIERARCHY_JSON__', hierarchy)
                                .replace('__PROJECT_TOPOLOGY_JS__', topology_js)
                                .replace('__PROJECT_EVIDENCE_SCOPE__', scope) +
                        detailed + architecture_compiler_links(selected, '../../', repository))
        pages = {
            'index.html': overview,
            'architecture.html': architecture,
            'fabric.html': info + nav + fabric_view + project_fabric_page(
                project,default_fabric if pid==legacy_id else None, detailed=bool(fabric_view)),
            'address-map.html': info + nav + scope + addresses,
            'files.html': info + nav + scope + files_page,
            'runs.html': info + nav + scope + runs,
        }
        for filename, body in pages.items():
            (base / filename).write_text(
                shell(project['title'], body,
                      Path('projects') / pid / filename, repository, sha))
    chooser = (ROOT / 'tools/templates/site_projects.html').read_text()
    chooser = chooser.replace('__PROJECT_CARDS__', ''.join(cards))
    (output / 'index.html').write_text(
        shell('Choose a chip project', chooser, Path('index.html'), repository, sha))
    dump(output / 'data/projects.json',
         {'schema_version': 1, 'site_source_sha': sha,
          'projects': [{k: v for k, v in p.items()
                        if k not in ('layout', 'address_map')}
                       for p in projects]})


def shell(title,body,relative,repository,sha):
    prefix=os.path.relpath('.',str(Path(relative).parent)).replace(os.sep,'/')
    if prefix=='.':prefix=''
    else:prefix+='/'
    template=(ROOT/'tools/templates/site.html').read_text()
    relative_parts=Path(relative).parts
    if len(relative_parts)>=3 and relative_parts[0]=='projects':
        # Projects can scale to many without adding global legacy links to
        # an unrelated project's header. Project-id is catalog validated.
        base='projects/'+relative_parts[1]+'/'
        navigation_items=[
            ('index.html','Projects'), (base+'index.html','Overview'),
            (base+'architecture.html','Architecture'),
            (base+'fabric.html','Fabric routes'),
            (base+'address-map.html','Addresses'),
            (base+'files.html','RTL & files'),
            (base+'runs.html','Test runs'),
            ('docs.html','Documentation')]
    else:
        navigation_items=[('index.html','Projects'),('soc-overview.html','Overview'),
                          ('topology.html','Topology'),('explorer.html','Chip architecture'),
                          ('fabric.html','Fabric routes'),('address-map.html','Addresses'),
                          ('runs.html','Test runs'),('docs.html','Documentation'),
                          ('reference.html','Source data')]
    active=('docs.html' if str(relative).startswith('docs/') or str(relative)=='readme.html'
            else 'runs.html' if str(relative).startswith('runs/')
            else ('projects/'+relative_parts[1]+'/'+relative_parts[-1])
            if len(relative_parts)>=3 and relative_parts[0]=='projects'
            else str(relative) if str(relative) in {path for path,_ in navigation_items} else '')
    navigation=''.join(
        f'<a href="{prefix}{path}"'+(' aria-current="page"' if path==active else '')+
        f'>{label}</a>' for path,label in navigation_items)
    return (template.replace('__TITLE__',escape(title)).replace('__NAV__',navigation).replace('__HOME__',prefix+'index.html')
            .replace('__CONTENT__',body).replace('__SOURCE__',escape(sha[:12]))
            .replace('__REPO__',f'https://github.com/{repository}/tree/{sha}'))


def markdown_pages(output,repository,sha):
    files=[ROOT/'README.md',ROOT/'AGENTS.md',*sorted((ROOT/'docs').glob('*.md')),ROOT/'gen/README.md']
    mapping={p.resolve():Path('readme.html') if p.name=='README.md' and p.parent==ROOT else p.relative_to(ROOT).with_suffix('.html') for p in files}
    listing=[]
    for source,relative in mapping.items():
        parser=MarkdownIt('commonmark',{'html':False}).enable(['table','strikethrough'])
        tokens=parser.parse(re.sub(r'<!--.*?-->','',source.read_text(),flags=re.S))
        seen={}
        for i,token in enumerate(tokens):
            if token.type=='heading_open':
                slug=re.sub(r'[^\w\- ]','',tokens[i+1].content.lower()).strip().replace(' ','-')
                count=seen.get(slug,0);seen[slug]=count+1
                token.attrSet('id',slug+(f'-{count}' if count else ''))
        def rewrite(items):
            for token in items:
                for attribute in ('href','src'):
                    value=token.attrGet(attribute)
                    if not value or value.startswith(('#','https:','http:','mailto:')):continue
                    url=urllib.parse.urlsplit(value)
                    target=(source.parent/urllib.parse.unquote(url.path)).resolve()
                    if not target.is_relative_to(ROOT):continue
                    if target in mapping:destination=mapping[target]
                    elif target.is_file() and (target.is_relative_to(ROOT/'gen') or target.is_relative_to(ROOT/'config') or target.name in ('Bender.yml','Bender.lock')):
                        destination=target.relative_to(ROOT)
                    elif target.is_dir() and target.is_relative_to(ROOT/'gen'):destination=Path('reference.html')
                    else:
                        kind='tree' if target.is_dir() else 'blob'
                        token.attrSet(attribute,f'https://github.com/{repository}/{kind}/{sha}/{target.relative_to(ROOT).as_posix()}'+('#'+url.fragment if url.fragment else ''))
                        continue
                    href=os.path.relpath(destination,relative.parent).replace(os.sep,'/')
                    token.attrSet(attribute,href+('#'+url.fragment if url.fragment else ''))
                if token.children:rewrite(token.children)
        rewrite(tokens)
        title=next((tokens[i+1].content for i,t in enumerate(tokens) if t.type=='heading_open'),'Documentation')
        content=parser.renderer.render(tokens,parser.options,{})
        destination=output/relative;destination.parent.mkdir(parents=True,exist_ok=True)
        destination.write_text(shell(title,'<article class="prose">'+content+'</article>',relative,repository,sha))
        listing.append({'title':title,'path':relative.as_posix()})
    return listing


def ddr_mr_views(entries, output):
    """Source-proven per-test DRAM MR writes; never infer from a CSR map.

    A previous successful run must retain both its exact evidence file and
    passive DFI protocol capture. Missing/old artifacts stay unavailable.
    """
    from ddr_mr_report import read_evidence
    views=[]
    for item in entries:
        if (item.get('target') not in ('ddr4-standalone','chip-ddr4-real','chip-ethernet-ddr-pcie')
                or item.get('passed') is not True or
                (not item.get('axi') and 'dfi' not in item.get('protocols', []))):
            continue
        folder=output/Path(item['path']).parent
        raw=folder/'ddr4_mrs_evidence.json'
        protocol=folder/'protocol-transactions.json'
        if not raw.is_file() or not protocol.is_file():
            continue
        evidence=read_evidence(raw,protocol)
        views.append({
            'label': item['target']+' · CI '+str(item['run_id']),
            'target':item['target'],
            'run_id':item['run_id'],
            'source_sha':item['source_sha'],
            'report_href':item['path'],
            'evidence_href':(Path(item['path']).parent/'ddr4_mrs_evidence.json').as_posix(),
            'evidence':evidence,
        })
    return views[:16]


def ddr_csr_views(entries, output):
    """Only source-verified, successful DDR run JSON can supply DDR CSR rows.

    Existing evidence_index() already rejects PR artifacts without verified
    original run+commit provenance. Do not treat an opt-in controller's CSR
    catalog as registers present in the default AXI-RAM chip.
    """
    views = []
    for item in entries:
        if item.get('target') != 'chip-ddr4-real' or not item.get('passed') or not item.get('axi'):
            continue
        path = output / Path(item['path']).parent / 'axi-transactions.json'
        if not path.is_file():
            continue
        data = json.loads(path.read_text())
        model = data.get('sections', {}).get('address_map', {})
        if model.get('variant') != 'ddr_real' or model.get('schema_version') != 1:
            continue
        regions = [r for r in model.get('regions', []) if r.get('name') == 'memory0.ctrl']
        if (len(regions) != 1 or regions[0].get('size') != '0x4000'
                or regions[0].get('base') != '0x40030000'
                or not regions[0].get('registers')
                or not all(r.get('definition_status') ==
                           'native_LiteDRAM_generated_CSR_not_bus_coverage'
                           for r in regions[0]['registers'])):
            continue
        # The static address-map page may reuse a tested variant's *register
        # definitions*, but never its observed read/write counts. The original
        # per-test report retains those exact observations and provenances.
        static_model = json.loads(json.dumps(model))
        for region in static_model['regions']:
            region.pop('observations', None)
            for register in region.get('registers', []):
                register.pop('observations', None)
        views.append({
            'label': f"Real LiteDRAM · {item['target']} · {item['run_id']}",
            'source_sha': item['source_sha'],
            'run_id': item['run_id'],
            'report_href': item['path'],
            'catalog': static_model,
        })
    return views[:12]


def combined_source_review(source_root, site_root):
    """Link only the checked generated snapshots, never a run or bit-level claim."""
    from design_explorer import source_text_diff
    from generate_combined_variant import VARIANT, verify_published_tree

    cfg = source_root / 'config/soc.yaml'
    project = yaml.safe_load(cfg.read_text())['name']
    if not re.fullmatch(r'[a-z][a-z0-9_]*', project):
        raise ValueError('invalid generated project name')
    base = Path('gen/projects') / project / 'variants'
    combined = base / VARIANT
    if not (source_root / combined).exists() and not (source_root / combined).is_symlink():
        return ''
    selected = verify_published_tree(source_root / combined, cfg)
    default = base / 'default'
    default_rtl = default / 'rtl/soc_top.sv'
    combined_rtl = combined / 'rtl/soc_top.sv'
    default_manifest = json.loads((source_root / default / 'manifest.json').read_text())
    default_bytes = (source_root / default_rtl).read_bytes()
    if 'rtl/soc_top.sv' not in selected['files']:
        raise ValueError('combined generated review top is not hash-bound')
    if (default_manifest.get('project') != project
            or default_manifest.get('variant') != 'default'
            or default_manifest.get('source') != 'gen/chip/soc_top.sv'
            or default_manifest.get('generated_sv_sha256') != hashlib.sha256(default_bytes).hexdigest()
            or default_bytes != (site_root / 'gen/chip/soc_top.sv').read_bytes()):
        raise ValueError('default generated review top differs from its source or manifest')
    diff = source_text_diff(source_root / default_rtl, source_root / combined_rtl,
                            default_rtl.as_posix(), combined_rtl.as_posix())
    diff_path = Path('data/default-vs-combined-top.diff')
    (site_root / diff_path).write_text(
        '# SHA-checked generated top text; not an elaborated or semantic diff.\n'
        f'# {diff["total"]} diff lines' + (' (first 500 shown)' if diff['truncated'] else '') +
        '\n' + '\n'.join(diff['diff_lines']) + '\n')
    links = (
        ('Default generated top', default_rtl),
        ('Combined selected top', combined_rtl),
        ('Top RTL text diff', diff_path),
        ('Combined source hashes', combined / 'manifest.json'),
        ('Portable compiler source order', combined / 'compiler/sources.f'),
    )
    actions = ''.join(f'<a href="{path.as_posix()}">{label}</a>' for label, path in links)
    return ('<details id="arch-combined-source" class="arch-signal-panel">'
            '<summary>Review default and combined RTL sources</summary>'
            '<p class="muted">SHA-checked generated source only. The combined Ethernet, DDR and '
            f'PCIe compiler list identifies {selected["source_count"]} source inputs. '
            'The top text diff does not show elaborated connections or observed traffic.</p>'
            f'<div class="actions">{actions}</div></details>')


def build(output,evidence,repository,sha,config,*,comparison_record=None):
    if comparison_record is not None:
        from compare_selected_elaboration import validate_pair_record, validate_published_pair
        if 'publication' in comparison_record:
            validate_published_pair(comparison_record, sha)
        else:
            validate_pair_record(comparison_record, sha)
    if output.exists():
        if not (output/'.soc-site').is_file():raise ValueError('refusing to replace an unowned site directory')
        shutil.rmtree(output)
    output.mkdir(parents=True);(output/'.soc-site').write_text('v1\n');(output/'.nojekyll').touch()
    for name in ('gen','config'):shutil.copytree(ROOT/name,output/name)
    for name in ('Bender.yml','Bender.lock'):shutil.copyfile(ROOT/name,output/name)
    docs=markdown_pages(output,repository,sha)
    runs,entries,notes=evidence_index(evidence,output,repository,site_sha=sha)
    from project_catalog import projects
    catalog_projects=projects(ROOT)
    legacy=default_project(catalog_projects)
    if legacy is None:
        raise ValueError('default SoC required for compatibility reports')
    legacy_id=legacy['id']
    legacy_entries=project_entries(entries,legacy_id,legacy_id)
    # The root reports and their compiled topology are the historical default
    # project. Cross-project reports retain their own canonical URLs and project
    # ledger but must not feed this project's views or timing attestation.
    run_key=lambda entry:(entry['run_id'],entry['attempt'])
    project_only={run_key(e) for e in entries if e.get('project_id',legacy_id)!=legacy_id}
    project_only.difference_update(run_key(e) for e in legacy_entries)
    legacy_runs=[run for run in runs if (run['id'],run['run_attempt']) not in project_only]
    import fabric_report
    fabric = fabric_report.load(ROOT)
    catalog=yaml.safe_load((ROOT/'config/regression.yaml').read_text())
    source_scenario=json.loads((ROOT/'config/scenarios/cpu-bfm-ddr-roundtrip.json').read_text())
    flow_intents=intended_flow_catalog(catalog,scenario=source_scenario)
    from test_identity import catalog as identity_catalog
    test_names={target:'/'.join(identity)
                for identity,target in identity_catalog(catalog['tests']).items()}
    noc=json.loads((ROOT/'gen/noc/floonoc/manifest.json').read_text())
    chip=json.loads((ROOT/'gen/chip/manifest.json').read_text())
    monitors=json.loads((ROOT/'gen/supernoc/axi_monitors.json').read_text())
    fabric_report.attach_one_beat_observations(fabric, legacy_entries, output, sha)
    coverage=fabric['latency_table']['evidence_coverage']
    print("FABRIC COVERAGE: " + json.dumps({
        'source_sha':sha,'status':coverage['status'],
        'measured_routes':coverage['current_measured_routes'],
        'historical_observations':coverage['historical_observations']},
        sort_keys=True),flush=True)
    dump(output/'data/fabric.json',fabric)
    # Config is authoritative for addresses. Optional pinned RDL output adds
    # register definitions, but never asserts active RTL or observed traffic.
    import address_map
    csr_path=ROOT/'.tools/csr-verified/csr-map.json'
    csr_ready=csr_path.is_file()
    address_catalog=address_map.build(ROOT/'config/soc.yaml',
        csr_path=csr_path if csr_ready else None,
        variant='cold_boot' if csr_ready else 'architecture')
    # All config IPs are discovered from SoC composition. C/RTL crosschecked
    # register references are a distinct layer from actually qualified CSRs.
    # Unknown future subsystem/CSR sources fail CI unless explicitly explained.
    from csr_source_references import attach_sources
    source_coverage=attach_sources(address_catalog)
    dump(output/'data/csr-source-coverage.json',source_coverage)
    dump(output/'data/soc-address-map.json',address_catalog)
    dump(output/'data/test-intents.json',flow_intents)
    ddr_views = ddr_csr_views(legacy_entries, output)
    dump(output/'data/ddr-csr-verified-runs.json', ddr_views)
    from ddr_mr_report import layout as mr_layout
    mr_catalog=mr_layout(ROOT/'csr/rdl/ddr4_mode_registers.rdl')
    dump(output/'data/ddr4-mr-definitions.json', mr_catalog)
    ddr_mr_evidence=ddr_mr_views(legacy_entries, output)
    dump(output/'data/ddr4-mr-verified-runs.json', ddr_mr_evidence)
    (output/'data/soc-data-memories.rdl').write_text(address_map.memory_rdl_view(address_catalog))
    if csr_ready:
        for filename in ('csr-map.json','soc_csr_bases.h','soc_boot_reset_ctrl_regs.h','boot_reset_ctrl_types.h'):
            file=csr_path.parent/filename
            if not file.is_file():
                raise ValueError('incomplete PeakRDL catalog: '+filename)
            shutil.copyfile(file,output/'data'/filename)
        # Publish the header consumed by production DMA C firmware, with
        # byte-for-byte SystemRDL source validation. This is not MMIO proof.
        from csr_dma_headers import extract as dma_extract, header as dma_header
        dma_source=ROOT/'sw/dma/generated/soc_dma_shim_regs.h'
        if not dma_source.is_file() or dma_source.read_text()!=dma_header(dma_extract()):
            raise ValueError('production DMA CSR header missing or differs from SystemRDL')
        shutil.copyfile(dma_source,output/'data/soc_dma_shim_regs.h')
    from design_explorer import catalog as design_catalog
    design_graph = design_catalog(ROOT)
    dump(output/'data/design-graph.json', design_graph)
    from signal_inventory import build as signal_inventory_build
    signal_inventory = signal_inventory_build(ROOT)
    dump(output/'data/signal-inventory.json', signal_inventory)
    # Optional compiler-parsed *actual* RTL instance/port evidence. The
    # source fingerprints prevent stale output from another generated chip
    # from being presented as current. Local docs previews can omit this.
    rtl_source=ROOT/'.tools/rtl-architecture.json'
    parsed_rtl={"schema_version":1,"producer":"slang",
                "evidence":"compiler_parse_not_run",
                "modules":[],"fabric_contract":{},
                "summary":{"modules":0,"instances":0,"noc_instances":0}}
    if rtl_source.is_file():
        candidate=json.loads(rtl_source.read_text())
        if candidate.get("producer")!="slang" or candidate.get("schema_version")!=1:
            raise ValueError("invalid parsed RTL architecture schema")
        for rel,digest in candidate.get("source_sha256",{}).items():
            expected=hashlib.sha256((ROOT/rel).read_bytes()).hexdigest()
            if expected!=digest:
                raise ValueError("stale slang RTL architecture: "+rel)
        if not candidate.get("fabric_contract",{}).get("independent_planes"):
            raise ValueError("parsed RTL failed independent data/config fabric contract")
        parsed_rtl=candidate
    dump(output/'data/rtl-architecture.json', parsed_rtl)
    # Index *actual parsed root instances* for every generic diagram
    # boundary. Ambiguous or missing mappings remain explicitly unresolved;
    # a source name match is never treated as selected-variant elaboration.
    from rtl_instance_bindings import resolve as resolve_rtl_instance_bindings
    rtl_bindings=resolve_rtl_instance_bindings(
        design_graph, parsed_rtl, top=chip['top'])
    dump(output/'data/rtl-instance-bindings.json', rtl_bindings)
    dataset={'schema_version':1,'title':config['title'],'source_sha':sha,'repository':repository,
             'production_dma_header_sha256':(hashlib.sha256(
                 (output/'data/soc_dma_shim_regs.h').read_bytes()).hexdigest() if csr_ready else None),
             'built_at':datetime.now(timezone.utc).isoformat(),'runs':legacy_runs,'entries':legacy_entries,
             'notes':notes,'documents':docs,'networks':noc['networks'],'chip':chip,
             'monitors':monitors['monitors'],'fabric':fabric['summary'],'tests':catalog['tests'],
             'test_names':test_names,'test_intents':flow_intents}
    dump(output/'data/site.json',dataset)
    data=json.dumps(dataset,separators=(',',':')).replace('<','\\u003c')
    isolated_checks=[e for e in entries if e.get('evidence_scope')==connected.SCOPE]
    isolated_keys={run_key(e) for e in isolated_checks}
    runs_data=json.dumps(dict(dataset,
        runs=[r for r in runs if (r['id'],r['run_attempt']) not in project_only
              or (r['id'],r['run_attempt']) in isolated_keys],
        # Retain the evidence index's order without changing project ownership.
        entries=[e for e in entries if e.get('project_id',legacy_id)==legacy_id
                 or e.get('evidence_scope')==connected.SCOPE]),
        separators=(',',':')).replace('<','\\u003c')
    for page in ('index','topology','explorer','fabric','address-map','runs','docs','reference'):
        body=(ROOT/('tools/templates/site_'+page+'.html')).read_text().replace('__SITE_DATA__',runs_data if page=='runs' else data)
        if page in ('fabric','runs','address-map'):
            body=('<p class="scope-note">Chip design: <a href="projects/'+escape(legacy_id)+
                  '/index.html">'+escape(legacy['title'])+'</a> only. '
                  '<a href="index.html">Choose another chip design</a>.'+
                  (' Isolated checker evidence is listed separately and is not chip-design coverage.'
                   if page=='runs' and isolated_checks else '')+'</p>')+body
        if page=='explorer':
            comparison = (comparison_record if comparison_record is not None else
                          json.loads((ROOT / historical_ports.RECORD).read_text()))
            if comparison['schema_version'] != 1 or comparison['project'] != legacy_id:
                raise ValueError('invalid historical Explorer comparison scope')
            dump(output/'data/design-a-historical-ports.json', comparison)
            semantic_comparison = historical_semantic_difference(comparison)
            if semantic_comparison is not None:
                from design_explorer import elaborated_variant_markdown
                dump(output/'data/design-a-semantic-diff.json', semantic_comparison)
                (output/'data/design-a-semantic-diff.md').write_text(
                    elaborated_variant_markdown(semantic_comparison))
            if comparison.get('focused_review_examples') is not None:
                from selected_diff_examples import examples_markdown
                dump(output/'data/focused-review-examples.json', comparison['focused_review_examples'])
                (output/'data/focused-review-examples.md').write_text(
                    examples_markdown(comparison['focused_review_examples']))
            body = render_historical_ports(body, comparison, repository)
            body = body.replace('__COMBINED_SOURCE_REVIEW__', combined_source_review(ROOT, output))
            body = body.replace('__ARCH_COMPILER_PROVENANCE__',
                                architecture_compiler_links(legacy_entries, '', repository))
            graph_data = json.dumps(design_graph, separators=(',', ':')).replace('<','\\u003c')
            body = body.replace('__GRAPH_DATA__',graph_data)
            signal_data = json.dumps(signal_inventory, separators=(',', ':')).replace('<','\\u003c')
            body = body.replace('__SIGNAL_DATA__', signal_data)
            parsed_data = json.dumps(parsed_rtl, separators=(',', ':')).replace('<','\\u003c')
            body = body.replace('__RTL_PARSE_DATA__', parsed_data)
            bindings_data = json.dumps(rtl_bindings, separators=(',', ':')).replace('<','\\u003c')
            body = body.replace('__RTL_INSTANCE_BINDINGS__', bindings_data)
            # Every protocol monitor with verified evidence is discoverable:
            # source ID, protocol and role come from the audited VIP capture,
            # not manually registered workflow names or guessed hardware.
            link_runs = [
                {'run_id': e['run_id'], 'attempt': e['attempt'],
                 'target': e['target'], 'recorded_at': e['recorded_at'],
                 'canonical_id': e.get('canonical_id'), 'evidence_only': e.get('evidence_only', False),
                 'source_sha': e['source_sha'], 'passed': e['passed'],
                 'workflow': e['workflow'],
                 'report_path': e['path'].rsplit('/',1)[0] + '/protocols.html',
                 'axi_report_path': e['path'],
                 'raw_path': (Path(e['path']).parent/e.get('compressed_assets',{}).get(
                     'protocol-transactions.json','protocol-transactions.json')).as_posix(),
                 'links': e['protocol_links']}
                for e in legacy_entries if e.get('protocol_links')
            ]
            protocol_links_json=json.dumps(link_runs,separators=(',',':')).replace('<','\\u003c')
            body=body.replace('__PROTOCOL_LINK_DATA__',protocol_links_json)
            architecture_js = (ROOT/'tools/templates/site_arch_explorer.js').read_text()
            body = body.replace('__ARCH_JS__', architecture_js)
        if page=='address-map':
            map_json=json.dumps(address_catalog,separators=(',',':')).replace('<','\\u003c')
            body=body.replace('__ADDRESS_MAP_DATA__',map_json)
            ddr_json = json.dumps(ddr_views,separators=(',',':')).replace('<','\\u003c')
            body=body.replace('__DDR_CSR_VARIANTS__',ddr_json)
            mr_json=json.dumps(mr_catalog,separators=(',',':')).replace('<','\\u003c')
            body=body.replace('__DDR_MR_CATALOG__',mr_json)
            details=('<a href="data/csr-map.json">Generated CSR metadata</a> · '
                     '<a href="data/soc_boot_reset_ctrl_regs.h">Reset CSR C header</a> · '
                     '<a href="data/soc_dma_shim_regs.h">Production DMA CSR C header</a> · '
                     '<a href="data/soc_csr_bases.h">Instance-base C header</a>') if csr_ready else (
                     'RDL register details unavailable in this local preview')
            body=body.replace('__CSR_SOURCE_LINKS__',details)
        if page=='reference':
            body=body.replace('__CSR_SOURCE_LINKS__',
                '<li><a href="data/csr-map.json">Generated CSR metadata</a></li>'
                '<li><a href="data/soc_dma_shim_regs.h">Production DMA CSR C header</a></li>'
                if csr_ready else '')
        if page=='runs':
            # Trusted static JavaScript, not CI-supplied executable HTML.
            traffic_js=(ROOT/'tools/templates/site_runs_traffic.js').read_text()
            body=capture_reader(body.replace('__RUN_TRAFFIC_JS__',traffic_js))
        if page=='fabric':
            fabric_data=json.dumps(fabric,separators=(',',':')).replace('<','\\u003c')
            body=body.replace('__FABRIC_DATA__',fabric_data)
        published_page = 'soc-overview.html' if page == 'index' else page + '.html'
        (output/published_page).write_text(
            shell(config['title'], body, Path(published_page), repository, sha))
    project_pages(output,catalog_projects,entries,repository,sha,
                  boots=boot_evidence.publish(evidence,output,sha),default_fabric=coverage)
    # All Python verification and rendering above saw the original bytes.
    # This last step compresses storage only, without dropping report entries.
    compress_originals(output,entries)
    byte_count=sum(f.stat().st_size for f in output.rglob('*') if f.is_file())
    if byte_count>1000**3:
        raise ValueError(f'Pages size limit exceeded: {byte_count:,} bytes after lossless packing')
    print(f'PAGES FILE BYTES: {byte_count:,}',flush=True)
    return dataset


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,default=ROOT/'.tools/pages-site')
    parser.add_argument('--evidence',type=Path,default=ROOT/'.tools/pages-evidence')
    parser.add_argument('--repository',default=os.environ.get('GITHUB_REPOSITORY','r987r/xezim-hello-world'))
    parser.add_argument('--collect',action='store_true')
    parser.add_argument('--ensure-pages',action='store_true')
    parser.add_argument('--comparison-record',type=Path,
                        help='verified same-head default/opt-in replay receipt for this checkout')
    parser.add_argument('--review-examples',type=Path,
                        help='separate raw-verifiable compiler-width and historical source-pin examples')
    args=parser.parse_args()
    client=GitHub(args.repository,os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN'))
    if args.ensure_pages:
        site=client.pages();print('PAGES_URL='+site['html_url']);return
    config=yaml.safe_load((ROOT/'config/publication.yaml').read_text())
    if config['schema_version']!=1:raise ValueError('unsupported publication schema')
    if args.collect:
        legacy=(yaml.safe_load((ROOT/'config/publication-legacy.yaml').read_text())
                if client.repository=='r987r/xezim-hello-world' else None)
        collect(client,config,args.evidence,legacy)
    sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    comparison = json.loads(args.comparison_record.read_text()) if args.comparison_record else None
    if args.review_examples is not None:
        if comparison is None:
            raise ValueError('focused review examples require the selected comparison record')
        from selected_diff_examples import verify_examples
        comparison['focused_review_examples'] = verify_examples(
            json.loads(args.review_examples.read_text()),
            lambda member: (args.review_examples.parent / member).read_bytes(), expected_head=sha)
    if args.collect and comparison is None:
        from compare_selected_elaboration import collect_published_pair
        comparison = collect_published_pair(client, sha)
        if comparison is not None:
            dump(args.evidence/'selected-comparison-record.json', comparison)
    result=build(args.output,args.evidence,args.repository,sha,config,comparison_record=comparison)
    print(f'Built {len(result["documents"])} docs, {len(result["runs"])} CI runs, {len(result["entries"])} test-result pages at {args.output}')


if __name__=='__main__':main()
