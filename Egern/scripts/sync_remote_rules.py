#!/usr/bin/env python3
"""Fetch, convert and validate ALL upstreams before replacing published artifacts."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import json
import os
import subprocess
import tempfile
from rule_converter import convert_text, dump_rule_set

ROOT = Path(__file__).resolve().parents[1]

def download(url):
    run = subprocess.run(['curl', '-fsSL', '--retry', '3', '--retry-delay', '2',
                          '--connect-timeout', '15', '--max-time', '90', url],
                         capture_output=True, check=True)
    return run.stdout.decode('utf-8-sig')

def spec_urls(spec):
    if 'source_urls' in spec:
        urls = spec['source_urls']
        if not isinstance(urls, list) or not urls or 'source_url' in spec:
            raise ValueError(f'Invalid source_urls spec: {spec.get("id")}')
        return urls
    if not spec.get('source_url'):
        raise ValueError(f'Missing source_url spec: {spec.get("id")}')
    return [spec['source_url']]


def merge_converted(urls, texts):
    """Convert and merge multiple upstreams into one Egern rule set."""
    merged, resolves = {}, set()
    seen = {}
    input_rules, converted_rules = 0, 0
    omitted, normalized, lowering = [], [], []
    ci_keys = {'domain_set', 'domain_suffix_set', 'domain_keyword_set'}

    for url, text in zip(urls, texts):
        native, details = convert_text(text, url)
        input_rules += details['input_rules']
        omitted.extend(details['omitted_rules'])
        normalized.extend(details['normalized_cidrs'])
        lowering.extend(details['logical_lowering'])
        if 'no_resolve' in native:
            resolves.add(native['no_resolve'])
        for key, values in native.items():
            if key == 'no_resolve':
                continue
            bucket = merged.setdefault(key, [])
            key_seen = seen.setdefault(key, set())
            for val in values:
                norm = val.lower() if key in ci_keys else val
                if norm in key_seen:
                    omitted.append({
                        'source': url,
                        'rule': f'{key}:{val}',
                        'reason': 'Duplicate rule across merged sources',
                    })
                    continue
                key_seen.add(norm)
                bucket.append(val)
                converted_rules += 1

    if len(resolves) > 1:
        raise ValueError('Mixed IP no-resolve semantics across merged sources')
    if resolves:
        merged = {'no_resolve': resolves.pop(), **merged}
    return merged, {
        'input_rules': input_rules,
        'converted_rules': converted_rules,
        'omitted_rules': omitted,
        'normalized_cidrs': normalized,
        'logical_lowering': lowering,
    }


def sync(root=ROOT, fetch=download):
    specs = json.loads((root / 'sources/remote-rules.json').read_text())
    ids = [x['id'] for x in specs]
    if len(ids) != len(set(ids)) or any('/' in x or '..' in x for x in ids):
        raise ValueError('Invalid or duplicate remote rule IDs')
    all_urls = list(dict.fromkeys(u for spec in specs for u in spec_urls(spec)))
    with ThreadPoolExecutor(max_workers=8) as pool:
        url_texts = dict(zip(all_urls, pool.map(fetch, all_urls)))
    pending, report = {}, {'schema_version': 1, 'sync_interval_seconds': 86400, 'sources': []}
    for spec in specs:
        urls = spec_urls(spec)
        if 'source_urls' in spec:
            texts = [url_texts[u] for u in urls]
            native, details = merge_converted(urls, texts)
            header = [f'# Generated Egern rule set: {spec["id"]}',
                      '# Managed by the daily GitHub Actions workflow; do not edit.']
            header.extend(f'# Source: {u}' for u in urls)
            source_bytes = '\n'.join(f'{u}\n{url_texts[u]}' for u in urls).encode()
        else:
            text = url_texts[urls[0]]
            native, details = convert_text(text, spec['source_url'])
            header = [f'# Generated Egern rule set: {spec["id"]}',
                      f'# Source: {spec["source_url"]}',
                      '# Managed by the daily GitHub Actions workflow; do not edit.']
            # Keep upstream attribution/license comments with the derived rules.
            for line in text.splitlines():
                if line.lstrip().startswith('#'):
                    header.append(line)
            source_bytes = text.encode()
        payload = '\n'.join(header) + '\n' + dump_rule_set(native)
        filename = spec['id'] + '.yaml'
        pending[filename] = payload
        report['sources'].append({**spec, 'output': 'rules/' + filename,
                                  'source_sha256': hashlib.sha256(source_bytes).hexdigest(),
                                  'output_sha256': hashlib.sha256(payload.encode()).hexdigest(), **details})
    pending['sync-report.json'] = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
    output = root / 'rules'
    output.mkdir(exist_ok=True)
    # Network/parser failures above leave every last-known-good artifact intact.
    with tempfile.TemporaryDirectory(prefix='.egern-sync-', dir=root) as temp:
        for filename, content in pending.items():
            (Path(temp) / filename).write_text(content)
        for filename in pending:
            os.replace(Path(temp) / filename, output / filename)
    return report

if __name__ == '__main__':
    report = sync()
    print(json.dumps({'converted_remote_rule_sets': len(report['sources']),
                      'rules': sum(x['converted_rules'] for x in report['sources']),
                      'omitted_process_rules': sum(len(x['omitted_rules']) for x in report['sources'])}, ensure_ascii=False))
