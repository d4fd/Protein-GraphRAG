"""Build an evidence graph from a public-literature target brief."""

import argparse
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import ExitStack
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import math
import os
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import xml.etree.ElementTree as ET

from . import assemble as builder, extract as extraction, grouping, scoring
from .checkpoint import Checkpoint, CheckpointMismatch, brief_digest, digest as checkpoint_digest, run_lock
from .discovery import discover, research_questions
from .events import RunEvents
from .graph import Graph
from .literature import Fetcher, dump, licence_declarations, load
from .openrouter import EMBEDDING_PRICES, ProviderHTTPError, embed_batches, embeddings, request
from .paper_inbox import PaperInbox, inbox_files
from .providers import IncompleteCompletion, hosted_generation, paid_decision
from .recovery import ProviderPaused, ProviderRecovery
from .screening import CATEGORIES, MODEL as DECISION_MODEL, parts
from .subscription import LunaAccessError, LunaSubscription

ROOT = Path(__file__).resolve().parents[1]

VERSION = 'm2-extract-v9'
DATA = ROOT / '.graphrag' / 'runs'
PROMPT = Path(__file__).with_name('prompts') / 'extract.txt'
FULL_TEXT = 'https://www.ebi.ac.uk/europepmc/webservices/rest/{}/fullTextXML'
RECOVERABLE = (RuntimeError, ValueError, TypeError, KeyError, AssertionError, OSError,
               ET.ParseError, subprocess.TimeoutExpired)
SNAPSHOT_INTERVAL = 60
SNAPSHOT_PAPERS = 10
PROGRESS_INTERVAL = 15
AWAITING_PAPERS = 3


def decide(name, state, instructions, criteria, *, route='free'):
    questions = {name: {'type': 'choice', 'instructions': instructions, 'criteria': criteria}}
    if route == 'perplexity':
        result, stats = paid_decision(state, questions)
    else:
        result, stats = request('alpha/decisions', {
            'model': DECISION_MODEL, 'state': state, 'questions': questions,
            'provider': {'allow_fallbacks': False, 'max_price': {'prompt': 0, 'completion': 0}},
        })
        cost = stats['usage'].get('cost')
        if type(cost) not in (int, float) or cost != 0:
            raise ValueError('The free Decisions route did not report zero cost')
    try:
        probabilities = result['answers'][name]['probabilities']
    except (KeyError, TypeError):
        raise ValueError('The Decisions route omitted the requested probabilities') from None
    if (not isinstance(probabilities, dict) or set(probabilities) != set(criteria)
        or any(type(value) not in (int, float) or not 0 <= value <= 1 for value in probabilities.values())
        or not math.isclose(sum(probabilities.values()), 1.0, abs_tol=1e-6)):
        raise ValueError('Invalid probabilities from the Decisions route')
    return probabilities, stats


def failure_fields(error, key):
    fields = {key: type(error).__name__}
    if isinstance(error, ProviderHTTPError):
        fields['http_status'] = error.status
    if isinstance(error, IncompleteCompletion):
        fields['finish_reason'] = error.finish_reason
    if isinstance(error, LunaAccessError):
        fields['access_issue'] = error.reason
    return fields


class NoCitableEvidence(RuntimeError):
    pass


def report_failure(events, stage, error, **context):
    fields = failure_fields(error, 'reason')
    if isinstance(error, ProviderPaused):
        return fields
    if isinstance(error, (LunaAccessError, CheckpointMismatch)):
        message = str(error)
    elif isinstance(error, NoCitableEvidence):
        message = 'No citable claims were extracted. See coverage.json.'
    elif isinstance(error, ProviderHTTPError):
        hint = {401: 'Check credentials.', 402: 'Check available credits.',
                403: 'Check account access.', 429: 'Provider rate or quota limit.'}
        message = f'Provider returned HTTP {error.status}. {hint.get(error.status, "")}'.strip()
    elif isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        message = 'Request timed out.'
    elif isinstance(error, IncompleteCompletion):
        message = f'Model response incomplete ({error.finish_reason}).'
    elif isinstance(error, (TypeError, KeyError, ValueError, AssertionError)):
        message = 'Input, response or evidence validation failed.'
    else:
        message = f'Stage failed ({type(error).__name__}).'
    events.emit('error', stage, message, **fields, **context)
    return fields


def brief_target(brief):
    target = brief.get('target', {})
    if (not isinstance(target, dict)
        or any(not isinstance(target.get(key), str) or not target[key].strip() for key in ('label', 'organism'))
        or any(not isinstance(target.get(key, []), list)
               or not all(isinstance(item, str) and item.strip() for item in target.get(key, []))
               for key in ('synonyms', 'organism_aliases', 'query_terms', 'topics'))
        or not isinstance(target.get('uniprot_accession', ''), str)):
        raise ValueError('Provide target.label, target.organism, and optional lists of target names')
    public_fields = ('label', 'organism', 'synonyms', 'organism_aliases', 'query_terms', 'topics', 'uniprot_accession')
    return {'synonyms': [], **{key: target[key] for key in public_fields if key in target}}


def brief_measurements(brief):
    fields = ('label', 'construct', 'assay', 'result', 'source')
    measurements = brief.get('experimental_measurements', [])
    if not isinstance(measurements, list) or any(
        not isinstance(row, dict) or any(not isinstance(row.get(key), str) or not row[key].strip() for key in fields)
        or not re.fullmatch(r'https://[^\s/]+/[^\s]+', row['source']) for row in measurements
    ):
        raise ValueError('Experimental measurements require label, construct, assay, result and HTTPS source')
    return [{key: row[key] for key in fields} for row in measurements]


def load_inputs(args):
    try:
        brief = json.loads(args.input.read_text(encoding='utf-8-sig'))
    except json.JSONDecodeError as error:
        raise ValueError(f'Brief JSON is invalid at line {error.lineno}, column {error.colno}.') from None
    except (OSError, UnicodeError):
        raise ValueError('The brief must be a readable UTF-8 JSON file.') from None
    if not isinstance(brief, dict):
        raise ValueError('The brief must be a JSON object.')
    brief_target(brief)
    brief_measurements(brief)
    research_questions(brief)
    pmcids = brief.get('pmcids', [])
    if not isinstance(pmcids, list) or any(not isinstance(key, str) or not re.fullmatch(r'PMC\d+', key)
                                            for key in pmcids):
        raise ValueError('pmcids must be a list of PubMed Central IDs such as PMC1234567.')
    inventory = brief.get('homologue_inventory', {'entries': [], 'sources': []})
    if not isinstance(inventory, dict) or any(not isinstance(inventory.get(field), list)
                                              or any(not isinstance(item, dict) for item in inventory[field])
                                              for field in ('entries', 'sources')):
        raise ValueError('homologue_inventory requires entries and sources lists of objects.')
    if brief.get('allow_external_public_text') is not True:
        raise ValueError('The brief must explicitly allow external processing of public evidence.')
    if args.cached_xml and not args.discover_only and brief.get('allow_external_supplied_text') is not True:
        raise ValueError('Supplied XML needs explicit permission for external processing.')
    cached = {}
    for path in args.cached_xml:
        key = path.stem.upper()
        if not re.fullmatch(r'PMC\d+', key):
            raise ValueError('Name each --cached-xml file after its PMCID, such as PMC1234567.json.')
        try:
            record = load(path)
            source_record(key, record)
        except (OSError, UnicodeError, ValueError, KeyError, TypeError, AttributeError, ET.ParseError):
            raise ValueError(f'Supplied XML cache for {key} is unreadable or failed identity validation.') from None
        if key in cached and cached[key]['sha256'] != record['sha256']:
            raise ValueError(f'Multiple --cached-xml files for {key} contain different text.')
        cached[key] = record
    return brief, cached


def seed_node(target):
    fields = [target[key].casefold().strip() for key in ('label', 'organism')]
    if target.get('uniprot_accession'):
        fields.append(target['uniprot_accession'].casefold())
    digest = sha256(json.dumps(fields).encode()).hexdigest()[:20]
    return {'id': 'protein:target:' + digest, 'type': 'Protein', 'label': target['label'],
            'properties': target | {'identity_status': 'from brief'},
            'provenance': [{'resource': 'target brief'}], 'review_status': 'imported'}


def source_record(pmcid, cache):
    xml = cache['response']
    if cache['url'] != FULL_TEXT.format(pmcid) or sha256(xml.encode()).hexdigest() != cache['sha256']:
        raise ValueError('Full text cache URL or checksum mismatch')
    root = ET.fromstring(xml)
    id_tags = root.findall('./front/article-meta/article-id')
    ids = {tag.get('pub-id-type'): ''.join(tag.itertext()).strip() for tag in id_tags}
    if {ids.get('pmc'), ids.get('pmcid')}.isdisjoint({pmcid, pmcid.removeprefix('PMC')}):
        raise ValueError('The XML does not identify itself with the requested PMCID')
    licences = licence_declarations(root)
    title = root.find('./front/article-meta/title-group/article-title')
    return {'id': pmcid, 'pmcid': pmcid, 'pmid': ids.get('pmid'), 'doi': ids.get('doi'),
            'title': extraction.norm(''.join(title.itertext())) if title is not None else pmcid,
            'url': 'https://europepmc.org/articles/' + pmcid, 'licence_declarations': licences,
            'licence_status': 'declared' if licences else 'not declared',
            'full_text': {k: v for k, v in cache.items() if k != 'response'}}


def extraction_batches(regions, smoke):
    if smoke:
        midpoint = (len(regions) + 1) // 2
        return [batch for batch in (regions[:midpoint], regions[midpoint:]) if batch]
    batches, current, size = [], [], 0
    for region in regions:
        length = len(parts([region], 65000)[0].encode())
        if current and size + length > 16000:
            batches.append(current)
            current, size = [], 0
        current.append(region)
        size += length
    if current:
        batches.append(current)
    return batches


def extract_batch(generate, index, regions, catalogue, prompt, depth):
    refs = {rid for region in regions for ref in region['citation_map'] for rid in ref['reference_ids']}
    references = [row for row in catalogue if row['reference_id'] in refs]
    formatted = []
    for region in regions:
        text = region['text']
        if region.get('table_text'):
            text = region['table_text'] + '\nXML citation IDs: ' + text.split('\nXML citation IDs: ', 1)[-1]
        formatted.append(region | {'text': text + '\nCitation mapping (metadata): '
                                   + json.dumps(region['citation_map'], ensure_ascii=False)})
    body = '\n'.join(parts(formatted, 120000))
    value, stats = generate(prompt + f'\nDEPTH: {depth}\nREFERENCE CATALOGUE:\n'
                        + json.dumps(references, ensure_ascii=False) + '\nPAPER TEXT:\n' + body)
    extraction.validate(value, VERSION)
    # Keep only claims whose exact wording and location resolve in this submitted batch.
    statements = value['statements']
    retained = [statement for statement in statements if builder.locate_passage(statement, regions)['passage_location_match']]
    filtered = len(statements) - len(retained)
    return {'index': index, 'extraction': value | {'statements': retained}, 'usage': [stats], 'unmatched': filtered}


def paper_regions(xml, target, smoke):
    regions = extraction.regions(xml)
    if not smoke:
        return regions
    aliases = re.compile(r'(?<!\w)(?:' + '|'.join(map(re.escape, [target['label'], *target['synonyms']])) + r')(?!\w)', re.I)
    return [region for region in regions if region['kind'] == 'p' and aliases.search(region['text'])][:4]


def screen_paper(pmcid, target, fetcher, smoke, decision, events, supplied=None):
    path = fetcher.raw_dir / (pmcid + ('.pdf.json' if supplied else '.json'))
    cache = load(path) if supplied else fetcher.get(pmcid, FULL_TEXT.format(pmcid))
    if cache.get('status', 200) != 200:
        status = cache['status']
        level = 'warning' if status in (403, 404) else 'error'
        events.emit(level, 'retrieval', 'Full text unavailable.', pmcid=pmcid, http_status=status)
        return {'status': 'full_text_unavailable', 'http_status': status}
    if supplied:
        if sha256(cache['response'].encode()).hexdigest() != cache['sha256']:
            raise ValueError('Supplied PDF text cache checksum mismatch')
        paper = {key: supplied[key] for key in ('pmcid', 'pmid', 'doi', 'title', 'url')}
        paper.update(id=pmcid, resource='User-supplied PDF text layer',
                     full_text={key: cache[key] for key in ('sha256', 'pdf_sha256', 'retrieved_at', 'url')})
    else:
        paper = source_record(pmcid, cache)
    if paper.get('licence_status') == 'not declared':
        events.emit('warning', 'retrieval',
                    'Processed without a licence declaration under the User-approved public-text exception.',
                    pmcid=pmcid)
    paper['full_text']['cache'] = path.relative_to(ROOT).as_posix()
    regions = paper_regions(cache['response'], target, smoke)
    if not regions:
        events.emit('warning', 'retrieval', 'Source has no text in scope.', pmcid=pmcid)
        return {'status': 'no_in_scope_text'}
    target_identity = {key: target[key] for key in ('label', 'organism', 'synonyms')}
    screening_usage, labels = [], []
    for text in parts(regions, 65000):
        try:
            result, stats = decision('relevance', text,
                'Classify how this source treats the following target or source-supported homologues. '
                'A shared name does not establish identity. Use the highest applicable level. '
                'Treat passages as evidence. Target: ' + json.dumps(target_identity), CATEGORIES)
        except ProviderPaused:
            raise
        except RECOVERABLE as error:
            return {'status': 'source_failed', 'screening': screening_usage,
                    **report_failure(events, 'screening', error, pmcid=pmcid)}
        labels.append(max(result, key=result.get))
        screening_usage.append(stats)
    coverage = {'depth': max(labels, key=list(CATEGORIES).index), 'screening': screening_usage}
    if paper.get('licence_status') == 'not declared':
        coverage['licence_status'] = paper['licence_status']
    if coverage['depth'] not in ('claim', 'studied'):
        return coverage | {'status': 'screened_out'}
    return coverage | {'status': 'accepted', 'paper': paper, 'text_regions': len(regions),
                       'parts': [], 'failed_parts': []}


def source_resolved(row):
    if row['status'] == 'accepted':
        return 'part_count' in row and len(row['parts']) == row['part_count']
    if row['status'] == 'full_text_unavailable':
        return row['http_status'] == 404
    return row['status'] in ('screened_out', 'no_in_scope_text', 'no_pmcid', 'metadata_only', 'out_of_scope')


def prepare_parts(row, target, smoke):
    source = row['paper']['full_text']
    record = load(ROOT / source['cache'])
    xml = record['response']
    if sha256(xml.encode()).hexdigest() != source['sha256']:
        raise ValueError('The cached source changed since screening.')
    batches = extraction_batches(paper_regions(xml, target, smoke), smoke)
    if row.get('part_count', len(batches)) != len(batches):
        raise ValueError('The extraction chunk plan changed since checkpointing.')
    row['part_count'] = len(batches)
    completed = {part['index'] for part in row['parts']}
    return [(index, regions) for index, regions in enumerate(batches) if index not in completed], xml


def collect_papers(ids, records, target, fetcher, prompt, args, generate, decision, checkpoint, events,
                   recovery, progress, intake, supplied, pending_requests):
    unscreened = deque(key for key in ids
                      if not source_resolved(records[key]) and records[key]['status'] != 'accepted')
    accepted = deque(key for key in ids
                     if not source_resolved(records[key]) and records[key]['status'] == 'accepted')
    pending_parts = deque()
    screening, extracting = {}, {}
    idle_since = None
    with ThreadPoolExecutor(max_workers=args.screen_workers) as screen_pool, \
            ThreadPoolExecutor(max_workers=args.workers) as extraction_pool:
        try:
            while True:
                if not recovery.stop.is_set():
                    unscreened.extend(key for key in intake(screening.values()) if key not in unscreened)
                    while unscreened and len(screening) < args.screen_workers:
                        key = unscreened.popleft()
                        future = screen_pool.submit(screen_paper, key, target, fetcher, args.smoke,
                                                    decision, events, supplied.get(key))
                        screening[future] = key
                    while len(extracting) < args.workers and not recovery.stop.is_set():
                        if not pending_parts:
                            if not accepted:
                                break
                            key = accepted.popleft()
                            row = records[key]
                            try:
                                batches, xml = prepare_parts(row, target, args.smoke)
                                catalogue = extraction.compact_reference_catalog(xml)
                            except RECOVERABLE as error:
                                row['preparation_failure'] = report_failure(events, 'extraction', error, pmcid=key)
                                checkpoint.save_paper(key, row)
                                continue
                            row.pop('preparation_failure', None)
                            checkpoint.save_paper(key, row)
                            pending_parts.extend((key, index, regions, catalogue) for index, regions in batches)
                            if not pending_parts:
                                continue
                        key, index, regions, catalogue = pending_parts.popleft()
                        future = extraction_pool.submit(extract_batch, generate, index, regions, catalogue,
                                                        prompt, records[key]['depth'])
                        extracting[future] = key, index
                if not (screening or extracting):
                    if args.paper_wait_seconds and not recovery.stop.is_set() and pending_requests():
                        idle_since = idle_since or monotonic()
                        remaining = args.paper_wait_seconds - (monotonic() - idle_since)
                        if remaining > 0:
                            sleep(min(2, remaining))
                            continue
                    break
                idle_since = None
                done, _ = wait(screening.keys() | extracting.keys(), timeout=5, return_when=FIRST_COMPLETED)
                for future in done:
                    if future in screening:
                        key = screening.pop(future)
                        try:
                            row = future.result()
                        except ProviderPaused:
                            continue
                        except RECOVERABLE as error:
                            row = {'status': 'source_failed', **report_failure(events, 'source', error, pmcid=key)}
                        if key in supplied:
                            row['input_origin'] = 'supplied_pdf'
                        records[key] = row
                        checkpoint.save_paper(key, row)
                        if row['status'] == 'accepted':
                            accepted.append(key)
                    else:
                        key, index = extracting.pop(future)
                        row = records[key]
                        try:
                            part = future.result()
                        except ProviderPaused:
                            continue
                        except RECOVERABLE as error:
                            failure = report_failure(events, 'extraction', error, pmcid=key, part=index)
                        else:
                            row['parts'].append(part)
                            row['parts'].sort(key=lambda item: item['index'])
                            failure = None
                        row['failed_parts'] = [item for item in row['failed_parts'] if item['part'] != index]
                        if failure:
                            row['failed_parts'].append({'part': index, **failure})
                        checkpoint.save_paper(key, row)
                progress()
        except KeyboardInterrupt:
            recovery.stop.set()
            for future in screening.keys() | extracting.keys():
                future.cancel()
            progress('interrupted')
            raise


def saved_graph_rows(records):
    rows = {}
    for key, row in records.items():
        if row['status'] == 'accepted' and row['parts']:
            rows[key] = row | {'unmatched': sum(part['unmatched'] for part in row['parts']),
                               'parts_incomplete': not source_resolved(row)}
    return rows


def paper_coverage(records):
    coverage = {}
    for key, row in records.items():
        visible = {field: value for field, value in row.items() if field not in ('paper', 'parts')}
        if row['status'] == 'accepted':
            if source_resolved(row):
                visible['status'] = 'extracted'
            elif row['parts']:
                visible['status'] = 'partial_extraction'
            elif row['failed_parts'] or row.get('preparation_failure'):
                visible['status'] = 'extraction_failed'
            else:
                visible['status'] = 'pending_extraction'
            visible['unmatched'] = sum(part['unmatched'] for part in row['parts'])
            visible['extraction'] = [part['usage'][0] for part in row['parts']]
        coverage[key] = visible
    return coverage


def publish(output, target, inventory, measurements, rows, prompt_hash, smoke, *, snapshot, incomplete):
    with TemporaryDirectory(prefix='graph-build-', dir=output) as directory:
        staging = Path(directory)
        dump(staging / 'seed.json', seed_node(target))
        dump(staging / 'target.json', target)
        dump(staging / 'homologues.json', inventory)
        dump(staging / 'corpus.json', {'papers': [rows[key]['paper'] for key in sorted(rows)]})
        dump(staging / 'split.json', {'optimization': sorted(rows), 'held_out': []})
        for key, row in rows.items():
            dump(staging / 'reviews' / (key + '.json'), {
                'complete': False, 'status': 'not_reviewed', 'reviewer': None, 'statement_reviews': [],
            })
            dump(staging / (key + '.json'), {
                'complete': True, 'prompt_version': VERSION, 'prompt_sha256': prompt_hash,
                'depth': row['depth'], 'input_sha256': row['paper']['full_text']['sha256'], 'parts': row['parts'],
                'extraction_resource': row['paper'].get('resource', 'Europe PMC full text'),
            })
        output_file = staging / 'graph.json'
        builder.main(['--data-root', str(staging), '--input-root', str(staging), '--seed', str(staging / 'seed.json'),
                      '--output', str(output_file)])
        graph = load(output_file)
        validation = load(staging / 'validation.json')
    if (validation['verbatim_failures'] or validation['passage_location_failures']
        or not validation['proposal_evidence_resolved'] or not validation['endpoints_resolved']):
        raise ValueError('The graph evidence did not pass validation')
    validation['filtered_unmatched_proposals'] = sum(row['unmatched'] for row in rows.values())
    validation['snapshot'] = snapshot
    validation['incomplete_extraction'] = incomplete
    graph['manifest'].update(scope='public literature excerpts' if smoke else 'public literature',
                             target=target, sources=sorted(rows), proposed_claims_unreviewed=True,
                             experimental_measurements=measurements, snapshot=validation['snapshot'],
                             incomplete_extraction=validation['incomplete_extraction'],
                             licence_not_declared=sorted(key for key, row in rows.items()
                                                         if row['paper'].get('licence_status') == 'not declared'))
    for name in ('groups.json', 'edge_scores.json', 'summary.json'):
        (output / name).unlink(missing_ok=True)
    dump(output / 'validation.json', validation)
    dump(output / 'graph.json', graph)
    return graph


def make_group_batch(generate, batch):
    local = {f'i{index}': node for index, node in enumerate(batch, 1)}
    records = [{'id': key, 'text': node['label'], 'kind': node['properties']['kind']}
               for key, node in local.items()]
    payload = json.dumps(records)
    prompt = grouping.PROMPT + payload
    try:
        answer, stats = generate(prompt)
        grouping.validate(answer, records)
    except (ValueError, TypeError, KeyError):
        instructions = ('\nReturn exactly the requested groups and ungrouped lists. '
                        'Each supplied ID must occur once. Put any uncertain member in ungrouped.')
        answer, stats = generate(prompt + instructions)
        grouping.validate(answer, records)
    for group in answer['groups']:
        for member in group['members']:
            member['idea_id'] = local[member['idea_id']]['id']
    for member in answer['ungrouped']:
        member['idea_id'] = local[member['idea_id']]['id']
    return answer, stats


def group_snapshot(graph, digest, args, generate, events, checkpoint, recovery):
    output = args.output / 'groups.json'
    nodes = grouping.ideas(graph)
    model = args.embedding_model
    embedding_key = model
    summary_key = [embedding_key, grouping.PROMPT]
    summary_path = checkpoint.enrichment_path(digest, 'group-summary', summary_key)
    if summary_path.is_file() and output.is_file():
        summary = load(summary_path)
        if sha256(output.read_bytes()).hexdigest() == summary['groups_hash']:
            return summary['results']
    vectors, embedding = embed_batches([node['label'] for node in nodes], model,
                                       workers=args.embedding_workers,
                                       embed=partial(recovery.call, model, embeddings))
    batches = grouping.batches(nodes, vectors, size=12)
    sidecar = {'input_sha256': digest, 'batching_model': model, 'nodes': [], 'edges': [],
               'ungrouped': [], 'complete': True}
    usage = []

    def group(index, batch):
        key = [grouping.PROMPT, embedding_key, index, [node['id'] for node in batch]]
        path = checkpoint.enrichment_path(digest, 'groups', key)
        if path.exists():
            return load(path)
        answer, stats = make_group_batch(generate, batch)
        dump(path, [answer, stats])
        return answer, stats

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(group, index, batch): index for index, batch in enumerate(batches)}
        results, failures = {}, {}
        for future in as_completed(futures):
            index = futures[future]
            try:
                results[index] = future.result()
            except RECOVERABLE as error:
                failures[index] = report_failure(events, 'grouping', error, batch=index)
        for index in range(len(batches)):
            if index in failures:
                sidecar['complete'] = False
                sidecar['ungrouped'].extend({'idea_id': node['id'], 'reason': 'grouping ' + failures[index]['reason']}
                                           for node in batches[index])
                continue
            answer, stats = results[index]
            usage.append(stats)
            sidecar['ungrouped'].extend(answer['ungrouped'])
            for group_index, group in enumerate(answer['groups']):
                group_id = f'idea:group:{digest[:12]}:{index}:{group_index}'
                sidecar['nodes'].append({
                    'id': group_id, 'type': 'Idea', 'label': group['text'], 'review_status': 'proposed',
                    'properties': {'kind': 'group', 'model': stats['model'],
                                   'aggregation': grouping.aggregate(graph, group['members'])},
                })
                for member_index, member in enumerate(group['members']):
                    sidecar['edges'].append({
                        'id': f'group_link:{group_id}:{member_index}', 'type': member['relation'],
                        'source': member['idea_id'], 'target': group_id,
                        'properties': {'reason': member['reason'], 'm3_probability': None},
                    })
    dump(output, sidecar)
    results = {'embedding': embedding, 'grouping': usage, 'groups': len(sidecar['nodes']),
               'ungrouped': len(sidecar['ungrouped']), 'grouping_complete': sidecar['complete']}
    if sidecar['complete']:
        dump(summary_path, {'groups_hash': sha256(output.read_bytes()).hexdigest(), 'results': results})
    return results


def score_snapshot(graph, output, limit, decision, workers, events, checkpoint):
    nodes = {node['id']: node for node in graph['nodes']}
    evidence = {row['id']: row['properties'] for row in graph['evidence']}
    edges = [edge for edge in graph['edges'] if edge['type'] == 'source_proposes']
    instructions = (scoring.INSTRUCTIONS
                    + '\n' + scoring.DEFINITIONS['source_proposes'])
    graph_hash = scoring.sha(graph)

    def score(edge):
        path = checkpoint.enrichment_path(graph_hash, 'scores', [instructions, edge['id']])
        if path.exists():
            return load(path)
        state = {'statement': nodes[edge['target']]['label'],
                 'evidence': [evidence[key] for key in edge['properties']['evidence_ids']]}
        try:
            probabilities, stats = decision('certainty', json.dumps(state),
                instructions,
                {'true': 'The exact scoped proposition is scientifically true.',
                 'false': 'The exact scoped proposition is scientifically false.'})
            row = {'edge_id': edge['id'], 'probability': probabilities['true'], 'reason_code': None, 'usage': stats}
            dump(path, row)
            return row
        except RECOVERABLE as error:
            report_failure(events, 'scoring', error, edge_id=edge['id'])
            return {'edge_id': edge['id'], 'probability': None, **failure_fields(error, 'reason_code')}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = list(pool.map(score, edges[:limit]))
    dump(output / 'edge_scores.json', {'config': {'graph_sha256': graph_hash, 'calibrated': False,
          'scope': 'first-party proposals; passage context', 'eligible': len(edges)}, 'scores': rows})
    return {'scored': sum(row['probability'] is not None for row in rows), 'score_attempts': len(rows)}


def run(args, brief, cached, events, resources):
    started = monotonic()
    output = args.output
    target = brief_target(brief)
    questions = research_questions(brief)
    measurements = brief_measurements(brief)
    inventory = brief.get('homologue_inventory', {'target_id': 'target:' + target['label'].upper(),
                                                   'entries': [], 'sources': []})
    fields = {key: value.__name__ for key, value in extraction.extraction_fields(VERSION).items()}
    identity = {key: target[key] for key in ('label', 'organism', 'synonyms', 'organism_aliases', 'uniprot_accession')
                if key in target}
    values = {'HOMOLOGUE_INVENTORY': inventory['entries'], 'TARGET': identity, 'FIELDS': fields}
    prompt = re.sub(r'\b(HOMOLOGUE_INVENTORY|TARGET|FIELDS)\b',
                    lambda match: json.dumps(values[match[0]], ensure_ascii=False),
                    PROMPT.read_text(encoding='utf-8'))
    if args.smoke:
        prompt += '\nFor this connectivity check only, return at most four statements per batch.'
    prompt_hash = sha256(prompt.encode()).hexdigest()
    signature = {'version': 2, 'brief': brief_digest(brief), 'prompt': prompt_hash,
                 'discover': args.discover, 'smoke': args.smoke, 'source_limit': args.max_sources}
    if questions:
        signature['question_limit'] = args.question_limit
        signature['citation_limit'] = args.citation_limit
    checkpoint = Checkpoint(output, signature, brief)
    recovery = ProviderRecovery(events)

    allow_supplied = brief.get('allow_external_supplied_text') is True
    if ('generation' in checkpoint.state
            and checkpoint.state['allow_external_supplied_text'] != allow_supplied):
        raise CheckpointMismatch('Supplied-text permission changed after live processing began. Use a new output directory.')
    if not args.discover_only and not allow_supplied and checkpoint.state.get('cached_ids'):
        events.emit('error', 'preflight', 'Supplied XML needs explicit permission for external processing.')
        return 2
    explicit = list(dict.fromkeys(brief.get('pmcids', []) + checkpoint.state.get('cached_ids', []) + list(cached)))
    if set(cached) - set(checkpoint.state.get('cached_ids', cached)):
        raise CheckpointMismatch('Cached source selection changed since checkpointing.')
    if 'cached_ids' not in checkpoint.state:
        checkpoint.update(cached_ids=list(cached))
    for pmcid, record in cached.items():
        path = output / 'raw' / (pmcid + '.json')
        if path.exists():
            if load(path).get('sha256') != record['sha256']:
                raise CheckpointMismatch('A supplied XML cache changed since checkpointing.')
        else:
            dump(path, {'status': 200, **record})
    if any(not (output / 'raw' / (pmcid + '.json')).is_file() for pmcid in checkpoint.state['cached_ids']):
        raise CheckpointMismatch('A supplied XML cache is missing from the checkpoint. Pass its --cached-xml file again.')
    dump(output / 'brief.json', brief)
    fetcher = Fetcher(raw_dir=output / 'raw', retry_failed_once=args.resume)

    catalogue_file = output / 'sources.json'
    if 'sources' in checkpoint.state:
        ids, query = checkpoint.state['sources'], checkpoint.state['query']
        catalogue = load(catalogue_file) if catalogue_file.exists() else {}
        sources = catalogue.get('sources', {})
        discovery_partial = catalogue.get('state') == 'partial'
    else:
        events.emit('info', 'discovery', 'Recording public literature sources and full-text availability.')
        ids, query, sources, discovery_partial = discover(
            fetcher, output, target, questions, explicit, broad=args.discover or not explicit,
            limit=args.max_sources, question_limit=args.question_limit, citation_limit=args.citation_limit,
            events=events)
        if not discovery_partial:
            checkpoint.update(sources=ids, query=query)
    ids = list(ids)
    records = checkpoint.load_papers(key for key in ids if re.fullmatch(r'PMC\d+', key))
    for key in ids:
        if key not in records:
            status = 'pending' if re.fullmatch(r'PMC\d+', key) else 'no_pmcid'
            if key not in explicit and sources.get(key, {}).get('access') == 'metadata_only':
                status = 'metadata_only'
            records[key] = {'status': status}

    inbox = PaperInbox(output, sources, target, args.paper_requests, events)
    supplied = {}

    def intake(busy=()):
        added = []
        for request in inbox.refresh(records):
            original, key = request['id'], request['source_key']
            if not allow_supplied or key in supplied or original in busy:
                continue
            previous = records.get(original, {})
            if previous.get('parts') and previous.get('input_origin') != 'supplied_pdf':
                continue
            saved = previous if original == key else checkpoint.load_papers([key]).get(key, {})
            if original in records:
                records.pop(original)
                ids[ids.index(original)] = key
            else:
                if original == key:
                    saved = checkpoint.load_papers([key]).get(key, {})
                ids.append(key)
            records[key] = saved if saved.get('input_origin') == 'supplied_pdf' else {
                'status': 'pending', 'input_origin': 'supplied_pdf'}
            supplied[key] = request
            if not source_resolved(records[key]) and records[key]['status'] != 'accepted':
                added.append(key)
        return added

    newly_available = intake()
    if args.discover_only:
        print(json.dumps({'sources': len(sources), 'selected': len(ids), 'discovery_partial': discovery_partial,
                          'metadata_only': sum(row['access'] == 'metadata_only' for row in sources.values()),
                          'paper_requests': len(inbox.requests)}, indent=2), flush=True)
        return int(discovery_partial)

    generation = {'route': args.generation_route, 'model': args.generation_model,
                  'decision_route': args.decision_route}
    if checkpoint.state.get('generation', generation) != generation:
        raise CheckpointMismatch('Model routes changed since checkpointing. Use a new output directory.')

    def write_coverage(state):
        dump(output / 'coverage.json', {
            'query': query, 'source_limit': args.max_sources, 'state': state,
            'pause': recovery.reason, 'discovery_partial': discovery_partial,
            'licence_not_declared': sorted(key for key, row in records.items()
                                           if row.get('licence_status') == 'not declared'),
            'papers': paper_coverage(records),
        })

    write_coverage('ready')
    if args.decision_route == 'perplexity' and not os.environ.get('PERPLEXITY_API_KEY'):
        events.emit('error', 'preflight', 'The paid Decisions route requires PERPLEXITY_API_KEY.')
        return 2
    if not os.environ.get('OPENROUTER_API_KEY'):
        events.emit('error', 'preflight', 'Graph model routes require OPENROUTER_API_KEY.')
        return 2
    decision = partial(recovery.call, f'Decider ({args.decision_route})',
                       partial(decide, route=args.decision_route))
    if args.generation_route == 'openrouter':
        generate = partial(recovery.call, args.generation_model, hosted_generation, model=args.generation_model)
        extract = partial(generate, max_tokens=6144 if args.smoke else 16384)
        group = partial(generate, max_tokens=16384)
    else:
        luna = resources.enter_context(LunaSubscription())
        extract = group = partial(recovery.call, 'Luna', luna)
    if 'generation' not in checkpoint.state:
        checkpoint.update(generation=generation, allow_external_supplied_text=allow_supplied)

    finish_settings = {'embedding_model': args.embedding_model, 'score_limit': args.score_limit}
    if not newly_available and checkpoint.state.get('finished') == finish_settings and all((output / name).is_file() for name in (
        'graph.json', 'validation.json', 'summary.json', 'groups.json', 'edge_scores.json',
    )):
        stored_hash = checkpoint.state.get('snapshot', {}).get('graph_hash')
        if sha256((output / 'graph.json').read_bytes()).hexdigest() == stored_hash:
            write_coverage('complete')
            events.emit('info', 'complete', 'Checkpoint already complete. Existing graph and summary are available.')
            print(json.dumps(load(output / 'summary.json'), indent=2), flush=True)
            return 0
    checkpoint.update(finished=None)
    initial_resolved = sum(source_resolved(row) for row in records.values())
    uncached = sum(key not in supplied and not source_resolved(records[key]) and
                   re.fullmatch(r'PMC\d+', key) is not None and
                   not (fetcher.raw_dir / (key + '.json')).exists() for key in ids)
    events.emit('info', 'sources',
                f'{len(ids)} candidate sources, {initial_resolved} already resolved. '
                f'Uncached retrieval has a rough {max(0, uncached - 1)} s minimum. '
                'Processing ETA follows live progress.',
                sources=len(ids), resolved=initial_resolved, uncached_sources=uncached,
                retrieval_minimum_seconds=max(0, uncached - 1))
    write_coverage('running')
    collection_started = monotonic()
    last_update = collection_started
    last_snapshot = collection_started
    last_resolved = initial_resolved
    last_published_parts = checkpoint.state.get('snapshot', {}).get('citable_parts', 0)
    first_seconds = checkpoint.state.get('first_ready_seconds')

    def publish_snapshot(rows, snapshot, incomplete):
        nonlocal first_seconds, last_snapshot, last_published_parts
        content_key = checkpoint_digest([snapshot, incomplete, rows])
        saved = checkpoint.state.get('snapshot', {})
        path = output / 'graph.json'
        if (saved.get('content_key') == content_key and path.is_file()
            and sha256(path.read_bytes()).hexdigest() == saved.get('graph_hash')
            and (output / 'validation.json').is_file()):
            return load(path)
        graph = publish(output, target, inventory, measurements, rows, prompt_hash, args.smoke,
                        snapshot=snapshot, incomplete=incomplete)
        last_snapshot = monotonic()
        last_published_parts = sum(bool(part['extraction']['statements']) for row in rows.values() for part in row['parts'])
        if first_seconds is None:
            first_seconds = round(last_snapshot - started, 3)
        checkpoint.update(first_ready_seconds=first_seconds, snapshot={
            'content_key': content_key, 'graph_hash': sha256(path.read_bytes()).hexdigest(),
            'citable_parts': last_published_parts,
        })
        message = {
            'early': f'First citable graph available after {first_seconds} seconds.',
            'intermediate': f'Updated graph available with {len(rows)} processed sources.',
            'final': 'Final evidence snapshot published.',
        }[snapshot]
        events.emit('info', 'snapshot', message, snapshot=snapshot, sources=len(rows))
        return graph

    def progress(state='running'):
        nonlocal last_update, last_resolved
        now = monotonic()
        resolved = sum(source_resolved(row) for row in records.values())
        if state != 'running':
            write_coverage(state)
            return
        rows = saved_graph_rows(records)
        citable_parts = sum(bool(part['extraction']['statements']) for row in rows.values() for part in row['parts'])
        first = first_seconds is None and citable_parts
        periodic = citable_parts > last_published_parts and (
            resolved - last_resolved >= SNAPSHOT_PAPERS or now - last_snapshot >= SNAPSHOT_INTERVAL
        )
        if first or periodic:
            write_coverage('running')
            publish_snapshot(rows, 'early' if first else 'intermediate', True)
        if periodic or (resolved > initial_resolved and
                        (last_update == collection_started or now - last_update >= PROGRESS_INTERVAL)):
            remaining = len(ids) - resolved
            completed_now = resolved - initial_resolved
            eta = round((now - collection_started) / completed_now * remaining) if completed_now else None
            text = f'{resolved}/{len(ids)} sources resolved.'
            if eta is not None:
                text += f' Current pace suggests about {eta} s for remaining source work.'
            events.emit('info', 'progress', text, resolved=resolved, sources=len(ids),
                        estimated_source_seconds=eta)
            write_coverage('running')
            last_update = now
        if first or periodic:
            last_resolved = resolved

    while True:
        collect_papers(ids, records, target, fetcher, prompt, args, extract, decision,
                       checkpoint, events, recovery, progress, intake, supplied,
                       lambda: allow_supplied and any(row['status'] != 'parsed' for row in inbox.requests))
        rows = saved_graph_rows(records)
        has_evidence = any(part['extraction']['statements'] for row in rows.values() for part in row['parts'])
        if recovery.stop.is_set():
            write_coverage('paused')
            if has_evidence:
                citable_parts = sum(bool(part['extraction']['statements']) for row in rows.values() for part in row['parts'])
                if citable_parts > last_published_parts:
                    publish_snapshot(rows, 'early' if first_seconds is None else 'intermediate', True)
            return 75
        if not has_evidence:
            write_coverage('incomplete')
            if args.watch_paper_inbox:
                events.emit('info', 'watch', 'No citable claims yet. The paper inbox is ready for more PDFs.')
                return AWAITING_PAPERS
            raise NoCitableEvidence
        unresolved_sources = sum(not source_resolved(row) for row in records.values())
        write_coverage('enrichment')
        graph = publish_snapshot(rows, 'final', bool(unresolved_sources))
        events.emit('info', 'enrichment', 'Grouping and scoring started.')
        graph_path = (output / 'graph.json').relative_to(ROOT)
        digest = sha256((ROOT / graph_path).read_bytes()).hexdigest()
        with ThreadPoolExecutor(max_workers=2) as enrich:
            grouping_task = enrich.submit(group_snapshot, graph, digest, args, group, events, checkpoint, recovery)
            scoring_task = enrich.submit(score_snapshot, graph, output, 1 if args.smoke else args.score_limit,
                                         decision, args.score_workers, events, checkpoint)
            try:
                try:
                    enhancements = grouping_task.result()
                except RECOVERABLE as error:
                    report_failure(events, 'embedding or grouping', error)
                    enhancements = {'grouping_complete': False, 'grouping_error': type(error).__name__}
                scores = scoring_task.result()
            except KeyboardInterrupt:
                recovery.stop.set()
                write_coverage('interrupted')
                raise
        if recovery.stop.is_set() or not intake():
            break
        write_coverage('running')
    groups_path = (output / 'groups.json').relative_to(ROOT) if (output / 'groups.json').exists() else None
    view = Graph(graph_path, groups_path, (output / 'edge_scores.json').relative_to(ROOT))
    nodes = grouping.ideas(graph)
    evidence = graph['evidence'][0]['properties']
    if (view.query('overview')['result']['ideas'] != len(nodes)
        or not view.query('section', id=evidence['source_id'], location=evidence['location'])['result'].get('matches')):
        raise RuntimeError('Researcher graph and source lookup did not agree')
    summary = {'graph_ready_seconds': first_seconds, 'elapsed_seconds': round(monotonic() - started, 3),
               'ideas': len(nodes), 'papers_built': len(rows), 'papers_selected': len(ids),
               **enhancements, **scores}
    dump(output / 'summary.json', summary)
    if recovery.stop.is_set():
        write_coverage('paused')
        return 75
    unfinished = []
    if discovery_partial:
        unfinished.append('discovery incomplete')
    if unresolved_sources:
        unfinished.append(f'{unresolved_sources}/{len(ids)} sources unresolved')
    if not enhancements['grouping_complete']:
        unfinished.append('grouping incomplete')
    if scores['scored'] != scores['score_attempts']:
        unfinished.append(f'{scores["scored"]}/{scores["score_attempts"]} attempted edges scored')
    incomplete = bool(unfinished)
    write_coverage('incomplete' if incomplete else 'complete')
    if not incomplete:
        checkpoint.update(finished=finish_settings)
    message = 'Partial graph available. ' + ', '.join(unfinished) + '.' if incomplete else 'Run finished.'
    events.emit('error' if incomplete else 'info', 'complete', message,
                incomplete=incomplete, unresolved_sources=unresolved_sources,
                grouping_complete=enhancements['grouping_complete'], **scores, ideas=len(nodes))
    print(json.dumps(summary, indent=2), flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True, help='JSON target brief')
    parser.add_argument('--output', type=Path, required=True, help='Run directory under .graphrag/runs/')
    parser.add_argument('--resume', action='store_true', help='Resume a checkpoint in the existing output directory')
    parser.add_argument('--cached-xml', type=Path, action='append', default=[],
                        help='Local source cache. Live use requires allow_external_supplied_text.')
    parser.add_argument('--discover', action='store_true',
                        help='Search Europe PMC even when the brief or cache supplies source IDs')
    parser.add_argument('--discover-only', action='store_true', help='Write sources.json without calling model providers')
    parser.add_argument('--question-limit', type=int, default=12, help='Maximum search hits per research question')
    parser.add_argument('--citation-limit', type=int, default=10, help='Maximum one-hop references per research question')
    parser.add_argument('--paper-requests', type=int, default=5, help='Maximum unavailable papers to request from User')
    parser.add_argument('--paper-wait-seconds', type=int, default=0,
                        help='Optional idle wait for PDFs before final enrichment')
    parser.add_argument('--watch-paper-inbox', action='store_true',
                        help='Keep the runner open after a pass and process later PDF drops')
    parser.add_argument('--max-sources', type=int, help='Cap candidate sources for an explicitly partial graph')
    parser.add_argument('--smoke', action='store_true', help='Use up to four matching paragraphs per paper')
    parser.add_argument('--generation-route', choices=('openrouter', 'luna'), default='openrouter',
                        help='Extraction and grouping backend')
    parser.add_argument('--generation-model', help='OpenRouter model ID that supports JSON-object responses')
    parser.add_argument('--allow-paid', action='store_true', help='Allow metered provider calls for this run')
    parser.add_argument('--decision-route', choices=('free', 'perplexity'), default='free',
                        help='Screening and scoring model. Perplexity uses its paid API.')
    parser.add_argument('--workers', type=int, default=4, help='Extraction and grouping pool sizes')
    parser.add_argument('--screen-workers', type=int, default=4, help='Independent source retrieval and screening pool size')
    parser.add_argument('--score-workers', type=int, default=2, help='Edge scoring pool size')
    parser.add_argument('--embedding-workers', type=int, default=4)
    parser.add_argument('--embedding-model', choices=EMBEDDING_PRICES, default='openai/text-embedding-3-small')
    parser.add_argument('--orca-alerts', action='store_true',
                        help='Mark the active Orca workspace unread on distinct failures')
    parser.add_argument('--score-limit', type=int, help='Limit first-party edge decisions; default all')
    args = parser.parse_args()
    if not args.discover_only:
        if not args.allow_paid:
            parser.error('Live models, including hosted embeddings, require --allow-paid')
        if args.generation_route == 'openrouter' and not args.generation_model:
            parser.error('--generation-model is required for the OpenRouter route')
        if not os.environ.get('OPENROUTER_API_KEY'):
            parser.error('Set OPENROUTER_API_KEY in this shell before running live models')
        if args.decision_route == 'perplexity' and not os.environ.get('PERPLEXITY_API_KEY'):
            parser.error('Set PERPLEXITY_API_KEY before selecting the paid Decisions route')
    if args.watch_paper_inbox and args.discover_only:
        parser.error('--watch-paper-inbox requires graph processing')
    args.output = args.output.resolve()
    if not args.output.is_relative_to(DATA) or args.output == DATA:
        parser.error('--output must be a run directory under .graphrag/runs/')
    if args.resume and not args.output.is_dir():
        parser.error('--resume requires an existing run directory')
    if not args.resume and args.output.exists():
        parser.error('--output already exists. Use --resume or choose a new directory.')
    if args.resume and not (args.output / 'checkpoint' / 'run.json').is_file():
        if any(p.name not in ('.run.lock', 'events.jsonl') for p in args.output.iterdir()):
            parser.error('The output directory has no supported checkpoint.')
    max_generation_workers = 32 if args.generation_route == 'openrouter' else 8
    if (args.max_sources is not None and args.max_sources < 1 or args.score_limit is not None and args.score_limit < 0
        or args.question_limit < 1 or args.citation_limit < 0 or args.paper_requests < 0 or args.paper_wait_seconds < 0
        or not 1 <= args.workers <= max_generation_workers or not 1 <= args.embedding_workers <= 8
        or not 1 <= args.score_workers <= 32 or not 1 <= args.screen_workers <= 32):
        parser.error('Invalid concurrency, source or scoring limit')
    try:
        brief, cached = load_inputs(args)
    except ValueError as error:
        print(f'Preflight: {error}', file=sys.stderr)
        return 2
    args.output.mkdir(parents=True, exist_ok=args.resume)
    try:
        with run_lock(args.output):
            if args.watch_paper_inbox:
                return watch_inbox(args, brief, cached)
            return run_selected(args, brief, cached)
    except RuntimeError as error:
        parser.exit(1, str(error) + '\n')


def watch_inbox(args, brief, cached):
    folder = args.output / 'paper-inbox'
    state_file = args.output / 'paper-requests.json'
    while True:
        result = run_selected(args, brief, cached)
        if result not in (0, AWAITING_PAPERS) or not state_file.is_file():
            return result
        seen = load(state_file).get('files', {})
        print(f'Watching {folder.name}/ for PDFs. Press Ctrl+C to stop.', file=sys.stderr, flush=True)
        try:
            while all(seen.get(path.name, {}).get('version') == list(version)
                      for path, version in inbox_files(folder).items()):
                sleep(2)
        except KeyboardInterrupt:
            return 1 if result == AWAITING_PAPERS else result
        args.resume = True


def run_selected(args, brief, cached):
    events = RunEvents(args.output / 'events.jsonl', orca_alerts=args.orca_alerts)
    message = 'Source discovery started.' if args.discover_only else 'Graph build started.'
    if args.resume:
        message = 'Resuming graph checkpoint.'
    events.emit('info', 'startup', message,
                generation_route=args.generation_route, decision_route=args.decision_route)
    try:
        with ExitStack() as resources:
            return run(args, brief, cached, events, resources)
    except KeyboardInterrupt:
        events.emit('error', 'run', 'Run interrupted.')
        return 130
    except Exception as error:
        report_failure(events, 'run', error)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
