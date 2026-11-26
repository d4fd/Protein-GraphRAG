"""Bounded read-only graph queries; standard library only."""
import argparse
import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOPICS = ('aggregation', 'sequestration', 'disaggregation', 'mitochond', 'proteasom',
          'prion', 'oxid', 'phosphorylat', 'aging', 'germination', 'fermentation',
          'transcription', 'heat', 'chaperon')


def load(path):
    p = (ROOT / path).resolve()
    if not any(p.is_relative_to(ROOT / folder) for folder in ('.graphrag', 'examples')):
        raise ValueError('Graph queries read paths under .graphrag/ and examples/.')
    return json.loads(p.read_text(encoding='utf-8'))


class Graph:
    def __init__(self, path, groups=None, scores=None):
        self.g = load(path)
        self.directory = (ROOT / path).resolve().parent
        target = self.g.get('manifest', {}).get('target')
        self.topics = target.get('topics', []) if isinstance(target, dict) else TOPICS
        self.nodes = {n['id']: n for n in self.g['nodes']}
        self.evidence = {n['id']: n for n in self.g.get('evidence', [])}
        self.edges = self.g['edges']
        self.groups = load(groups) if groups else {'nodes': [], 'edges': []}
        ideas = {i for i, n in self.nodes.items() if n['type'] == 'Idea'}
        members = {e['source'] for e in self.groups['edges']}
        # Reject pilot sidecars on a different graph, even when some IDs overlap.
        digest = self.groups.get('input_sha256')
        actual = hashlib.sha256((ROOT / path).read_bytes()).hexdigest()
        if digest and digest != actual or not members <= ideas:
            raise ValueError('Group sidecar does not match graph snapshot')
        score_data = load(scores) if scores else {}
        self.scores = {s['edge_id']: s for s in score_data.get('scores', [])}
        # IDs restart between graph builds: require endpoint/context identity, not IDs alone.
        expected = score_data.get('config', {}).get('graph_sha256')
        self.score_status = 'not supplied'
        canonical = hashlib.sha256(json.dumps(self.g, sort_keys=True).encode()).hexdigest()
        if expected in (actual, canonical):
            self.score_status = 'matched snapshot; coverage may be partial'
            if score_data.get('config', {}).get('calibrated') is False:
                self.score_status += '; uncalibrated model judgments'
        elif self.scores:
            self.scores = {}
            self.score_status = 'snapshot mismatch; scores withheld'
        edge_ids = {e['id'] for e in self.edges}
        if not set(self.scores) <= edge_ids:
            raise ValueError('Score edge IDs absent from bound snapshot')
        self.idea_sources = defaultdict(set)
        self.idea_evidence = defaultdict(set)
        self.idea_proteins = defaultdict(set)
        self.member_groups = defaultdict(set)
        for e in self.edges:
            if e['type'] in ('source_proposes', 'citation_proposes'):
                self.idea_sources[e['target']].add(e['source'])
                self.idea_evidence[e['target']].update(e.get('properties', {}).get('evidence_ids', []))
            if e['type'] == 'idea_about':
                self.idea_proteins[e['source']].add(e['target'])
        for e in self.groups['edges']:
            self.member_groups[e['source']].add(e['target'])

    def facets(self, n):
        p = n.get('properties', {})
        text = (n['label'] + ' ' + str(p.get('condition', ''))).lower()
        topics = self.member_groups[n['id']] if self.groups['nodes'] else {t for t in self.topics if t.lower() in text}
        return {'topic': topics or {'other'}, 'source': self.idea_sources[n['id']],
                'protein': self.idea_proteins[n['id']],
                **{k: {str(p.get(k) or 'unknown')} for k in ('organism', 'condition', 'kind', 'attribution', 'depth')}}

    def overview(self, limit, offset):
        counts = defaultdict(Counter)
        sources = defaultdict(lambda: defaultdict(set))
        for n in self.nodes.values():
            if n['type'] != 'Idea':
                continue
            for facet, values in self.facets(n).items():
                for value in values:
                    counts[facet][value] += 1
                    sources[facet][value].update(self.idea_sources[n['id']])
        facets = {}
        for facet, counter in counts.items():
            ordered = sorted(counter, key=lambda v: (-counter[v], v))
            facets[facet] = {'total_values': len(ordered), 'offset': offset,
                'next_offset': offset + limit if offset + limit < len(ordered) else None,
                'items': [{'value': v, 'label': self.nodes.get(v, {}).get('label', v),
                           'ideas': counter[v], 'source_count': len(sources[facet][v]),
                           'source_ids': sorted(sources[facet][v])[:20],
                           'source_ids_truncated': len(sources[facet][v]) > 20} for v in ordered[offset:offset+limit]]}
        homology = [e for e in self.edges if e['type'] == 'is_homologue']
        homologues = {e[k] for e in homology for k in ('source', 'target')}
        coverage = [{'protein_id': i, 'label': self.nodes.get(i, {}).get('label', i),
                     'ideas': counts['protein'][i], 'source_count': len(sources['protein'][i])} for i in sorted(homologues)]
        return {'ideas': sum(n['type'] == 'Idea' for n in self.nodes.values()),
                'proposing_sources': len(set().union(*self.idea_sources.values())) if self.idea_sources else 0,
                'topic_basis': 'supplied groups' if self.groups['nodes'] else 'deterministic substring facets; overlapping, not scientific grouping',
                'facets': facets, 'homologue_coverage': coverage[offset:offset+limit],
                'homologue_total': len(coverage),
                'homologue_next_offset': offset+limit if offset+limit < len(coverage) else None,
                'independence': 'Distinct sources are not necessarily independent; author/citation dependence may be unknown.'}

    def ranked_groups(self, limit=20, offset=0, text='', topic='', contested=''):
        if not hasattr(self, '_ranked_groups'):
            summaries = []
            for node in self.groups['nodes']:
                item = self.query('groups', id=node['id'])['result']['items'][0]
                relations = item['aggregation_option']
                summaries.append({'id': node['id'], 'label': node['label'],
                    'topics': [t for t in TOPICS if t in node['label'].lower()] or ['other'],
                    'supports': {k: relations['supports'][k] for k in ('distinct_sources', 'mean', 'noisy_or')},
                    'contradicts': {k: relations['contradicts'][k] for k in ('distinct_sources', 'mean', 'noisy_or')},
                    'contradicting_links': sum(e['type'] == 'contradicts' for e in item['links']),
                    'independence_flags': node.get('properties', {}).get('aggregation', {}),
                    'score_caveat': 'Source maxima; noisy-OR assumes independence, is non-independent where flagged; unknown metadata does not establish independence.'})
            summaries.sort(key=lambda g: (-g['supports']['distinct_sources'],
                -(g['supports']['mean'] if g['supports']['mean'] is not None else -1),
                -(g['supports']['noisy_or'] if g['supports']['noisy_or'] is not None else -1),
                -g['contradicting_links'], -g['contradicts']['distinct_sources'], g['id']))
            self._ranked_groups = summaries
        matches = [g for g in self._ranked_groups if text.lower() in g['label'].lower()
                   and (not topic or topic in g['topics'])
                   and (not contested or bool(g['contradicting_links']) == (contested == 'yes'))]
        return {'total': len(matches), 'items': matches[offset:offset+limit],
                'next_offset': offset+limit if offset+limit < len(matches) else None,
                'order': 'support sources, support mean, support noisy-OR, contradicting links, contradicting sources; descending'}

    def edge(self, e):
        return dict(e, score=self.scores.get(e['id'], {'probability': None, 'reason_code': 'unscored'}),
                    evidence=[self.evidence[i] for i in e.get('properties', {}).get('evidence_ids', []) if i in self.evidence])

    def matching_passages(self, idea_id, text):
        for evidence_id in sorted(self.idea_evidence[idea_id]):
            row = self.evidence.get(evidence_id, {}).get('properties', {})
            if row.get('passage_location_match') and text in row.get('passage', '').casefold():
                yield {'id': evidence_id, 'source_id': row['source_id'],
                       'passage': row['passage'], 'location': row['location']}

    def query(self, action, **kw):
        limit = max(1, min(int(kw.get('limit', 8)), 20))
        offset = max(0, int(kw.get('offset', 0)))
        identity = kw.get('id', '')
        if action == 'ranked_groups':
            result = self.ranked_groups(limit, offset, kw.get('text', ''), kw.get('topic', ''), kw.get('contested', ''))
        elif action == 'overview':
            result = self.overview(limit, offset)
        elif action == 'search':
            matches = []
            text = kw.get('text', '').casefold()
            for n in self.nodes.values():
                p = n.get('properties', {})
                if n['type'] != 'Idea':
                    continue
                if any(kw.get(k) and str(p.get(k, '')).lower() != kw[k].lower() for k in ('kind', 'attribution', 'depth')):
                    continue
                if text not in n['label'].casefold() and not next(self.matching_passages(n['id'], text), None):
                    continue
                facets = self.facets(n)
                if any(kw.get(k) and kw[k] not in facets[k] for k in ('topic', 'source', 'organism', 'condition')):
                    continue
                if kw.get('protein') and not any(e['source'] == n['id'] and e['type'] == 'idea_about' and kw['protein'].lower() in json.dumps(self.nodes.get(e['target'], {})).lower() for e in self.edges):
                    continue
                matches.append(n)
            # Stable source-balanced order avoids a page being dominated by one paper.
            buckets = defaultdict(list)
            for n in matches:
                buckets[min(self.idea_sources[n['id']], default='unknown')].append(n)
            matches = []
            while any(buckets.values()):
                for source in sorted(buckets):
                    if buckets[source]:
                        matches.append(buckets[source].pop(0))
            result = {'total': len(matches), 'offset': offset, 'next_offset': offset+limit if offset+limit < len(matches) else None,
                      'order': 'stable round-robin by proposing source', 'items': matches[offset:offset+limit]}
        elif action == 'methods':
            text = kw.get('text', '').casefold()
            if not text.strip():
                raise ValueError('Supply --text to search methods')
            passages = {}
            for n in self.nodes.values():
                if n['type'] != 'Idea':
                    continue
                for row in self.matching_passages(n['id'], text):
                    if identity and row['source_id'] != identity:
                        continue
                    key = (row['source_id'], row['location'], row['passage'])
                    match = passages.setdefault(key, {'kind': 'cited_passage', 'idea_ids': [], **row})
                    if n['id'] not in match['idea_ids']:
                        match['idea_ids'].append(n['id'])
            matches = list(passages.values())
            for n in self.nodes.values():
                if n['type'] != 'Source' or identity and n['id'] != identity:
                    continue
                methods = n.get('properties', {}).get('methods', [])
                matches.extend({'kind': 'method_summary', 'source_id': n['id'], 'summary': method}
                               for method in methods if text in method.casefold())
            result = {'total': len(matches), 'items': matches[offset:offset+limit],
                      'next_offset': offset+limit if offset+limit < len(matches) else None}
        elif action in ('idea', 'source'):
            n = self.nodes[identity]
            edges = [e for e in self.edges if identity in (e['source'], e['target'])]
            result = {'node': n, 'edges': [self.edge(e) for e in edges[offset:offset+limit]], 'total_edges': len(edges),
                      'next_offset': offset+limit if offset+limit < len(edges) else None}
            if action == 'source':
                result['ideas'] = [self.nodes[e['target']] for e in edges if e['type'] in ('source_proposes', 'citation_proposes')][offset:offset+limit]
        elif action == 'groups':
            items = []
            for n in self.groups['nodes']:
                if identity and n['id'] != identity or kw.get('text', '').lower() not in n['label'].lower():
                    continue
                links = [e for e in self.groups['edges'] if e['target'] == n['id']]
                by_relation = {}
                for relation in ('supports', 'contradicts'):
                    ids = {e['source'] for e in links if e['type'] == relation}
                    by_source = {}
                    total = scored = 0
                    nulls = Counter()
                    source_ids = set()
                    score_edges = []
                    for e in self.edges:
                        if e['target'] in ids and e['type'] in ('source_proposes', 'citation_proposes'):
                            total += 1
                            source_ids.add(e['source'])
                            score_edges.append({'edge_id': e['id'], 'idea_id': e['target'], 'source_id': e['source'], **self.scores.get(e['id'], {'probability': None, 'reason_code': 'unscored'})})
                            p = self.scores.get(e['id'], {}).get('probability')
                            if isinstance(p, (float, int)) and math.isfinite(p):
                                scored += 1
                                by_source[e['source']] = max(p, by_source.get(e['source'], 0))
                            else:
                                nulls[self.scores.get(e['id'], {}).get('reason_code', 'unscored')] += 1
                    ps = list(by_source.values())
                    by_relation[relation] = {'total_edges': total, 'scored_edges': scored, 'distinct_sources': len(source_ids), 'source_ids': sorted(source_ids), 'null_counts_by_reason': dict(nulls), 'edge_probabilities': [{k: row[k] for k in ('edge_id','idea_id','source_id','probability','reason_code')} for row in score_edges], 'source_probabilities': by_source,
                        'mean': sum(ps)/len(ps) if ps else None, 'max': max(ps) if ps else None,
                        'noisy_or': 1-math.prod(1-p for p in ps) if ps else None}
                n = json.loads(json.dumps(n))
                n['properties']['aggregation']['m3_edge_probabilities'] = by_relation
                items.append({'group': n, 'links': links, 'members': [self.nodes[e['source']] for e in links], 'aggregation_option': by_relation})
            result = {'total': len(items), 'items': items[offset:offset+limit], 'next_offset': offset+limit if offset+limit < len(items) else None, 'warning': 'No groups supplied' if not self.groups['nodes'] else 'Aggregates are options, not calibrated certainty; noisy-OR assumes independence; member-to-group scores may be absent.'}
        elif action == 'measurements':
            rows = self.g.get('manifest', {}).get('experimental_measurements', [])
            result = {'total': len(rows), 'items': rows[offset:offset+limit],
                      'next_offset': offset+limit if offset+limit < len(rows) else None}
        elif action == 'section':
            pmcid = kw.get('pmcid', '')
            source = self.nodes[identity]['properties'] if identity else {}
            key = source.get('source_key') or source.get('pmcid') or pmcid
            if not re.fullmatch(r'PMC\d+|paper-[a-f0-9]{20}', key):
                raise ValueError('Supply a valid PMCID or graph source ID')
            suffix = '.pdf.json' if source.get('input_origin') else '.json'
            cache = self.directory / 'raw' / (key + suffix)
            if not cache.exists() and not identity:
                cache = self.directory / 'raw' / (key + '.pdf.json')
            if not cache.exists():
                result = {'status': 'local full text unavailable', 'pmcid': pmcid}
            else:
                raw = load(str(cache.relative_to(ROOT)))
                location = kw.get('location', '').split(' | ')[0]
                if not location:
                    raise ValueError('A section location is required')
                xml = raw.get('response')
                if isinstance(xml, str):
                    tree = ET.fromstring(xml)
                    matches = []
                    def walk(node, path='article'):
                        if path == location:
                            matches.append({'location': path, 'text': ' '.join(node.itertext())[:24000]})
                        for i, child in enumerate(node):
                            walk(child, path + '/' + child.tag.split('}')[-1] + '[' + str(i) + ']')
                    walk(tree)
                else:
                    matches = find_sections(raw, location)
                result = {'status': 'cache present' if matches else 'location not found', 'location': location, 'matches': matches[:limit]}
        else:
            raise ValueError('Unknown action')
        return {'score_status': self.score_status, 'result': result}


def find_sections(value, location):
    found = []
    if isinstance(value, dict):
        if location and location in str(value.get('location', '')):
            found.append(value)
        else:
            for v in value.values():
                found.extend(find_sections(v, location))
    elif isinstance(value, list):
        for v in value:
            found.extend(find_sections(v, location))
    return found


def source_catalogue(graph_path, *, text='', identity='', offset=0, limit=8):
    directory = (ROOT / graph_path).resolve().parent
    catalogue = load(directory / 'sources.json')
    path = directory / 'coverage.json'
    coverage = load(path)['papers'] if path.is_file() else {}
    requests_file = directory / 'paper-requests.json'
    inbox = load(requests_file) if requests_file.is_file() else {}
    requests = {row['id']: row for row in inbox.get('papers', [])}
    sources = dict(catalogue['sources'])
    for row in inbox.get('imports', {}).values():
        requests.setdefault(row['id'], row | {'status': 'parsed'})
        sources.setdefault(row['id'], {k: row.get(k) for k in ('title', 'doi', 'pmid', 'pmcid', 'url')} | {
            'abstract': None, 'origins': [{'kind': 'user_supplied'}], 'access': 'local_pdf'})
    text, identity = text.casefold(), identity.casefold()
    matches = []
    for key, row in sources.items():
        identifiers = [key, row.get('doi'), row.get('pmid'), row.get('pmcid')]
        if identity and identity not in [value.casefold() for value in identifiers if value]:
            continue
        if text and all(text not in str(value or '').casefold()
                        for value in (*identifiers, row['title'], row['abstract'])):
            continue
        request = requests.get(key)
        source_key = request['source_key'] if request else key
        status = coverage.get(source_key, {}).get('status', row['access'])
        matches.append({'id': key, **row, 'status': status, 'paper_request': request})
    return {'state': catalogue['state'], 'total': len(matches), 'items': matches[offset:offset+limit],
            'next_offset': offset+limit if offset+limit < len(matches) else None}


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--graph', required=True)
    p.add_argument('--groups')
    p.add_argument('--scores')
    p.add_argument('action', choices=['overview', 'search', 'methods', 'sources', 'idea', 'source',
                                    'groups', 'ranked_groups', 'measurements', 'section'])
    for name in ('id', 'text', 'protein', 'kind', 'attribution', 'depth', 'pmcid', 'location', 'topic', 'source', 'organism', 'condition', 'contested'):
        p.add_argument('--' + name, default='')
    p.add_argument('--limit', type=int, default=8)
    p.add_argument('--offset', type=int, default=0)
    args = vars(p.parse_args())
    path, groups, scores, action = (args.pop(key) for key in ('graph', 'groups', 'scores', 'action'))
    if action == 'sources':
        result = source_catalogue(path, text=args['text'], identity=args['id'],
                                  offset=max(0, args['offset']), limit=max(1, min(args['limit'], 20)))
        response = {'result': result}
    else:
        response = Graph(path, groups, scores).query(action, **args)
    print(json.dumps(response, ensure_ascii=True))
