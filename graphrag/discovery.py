"""Find and record public bibliographic leads before assessing full-text access."""

import json
import re
from urllib.parse import urlencode

from .literature import dump, search_papers, search_query


EUROPE_PMC = 'https://www.ebi.ac.uk/europepmc/webservices/rest'


def research_questions(brief):
    rows = brief.get('research_questions', [])
    if not isinstance(rows, list):
        raise ValueError('research_questions must be a list')
    for row in rows:
        if not isinstance(row, dict) or any(
            not isinstance(row.get(key), str) or not row[key].strip() for key in ('question', 'query')
        ):
            raise ValueError('Each research question needs question and query text')
        terms = row.get('citation_terms', [])
        if not isinstance(terms, list) or any(not isinstance(term, str) or not term.strip() for term in terms):
            raise ValueError('citation_terms must be a list of nonempty strings')
    return rows


def source_metadata(key, row):
    pmcid = row.get('pmcid') or (key if re.fullmatch(r'PMC\d+', key) else None)
    pmid = row.get('pmid')
    doi = row.get('doi')
    access_reason = ('no_pmcid' if not pmcid else
                     'not_open_access_in_index' if row.get('isOpenAccess') == 'N' else None)
    return {
        'title': row.get('title'), 'pmid': pmid, 'pmcid': pmcid, 'doi': doi,
        'url': f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/' if pmid else
               f'https://doi.org/{doi}' if doi else
               f'https://europepmc.org/articles/{pmcid}' if pmcid else None,
        'abstract': row.get('abstractText'),
        'supplement_available': {'Y': True, 'N': False}.get(row.get('hasSuppl')),
        'access': 'metadata_only' if access_reason else 'xml_candidate',
        'access_reason': access_reason,
    }


def referenced_papers(fetcher, seed, cache_prefix, terms, limit):
    """Resolve one page of references from a known Europe PMC record."""
    source, identifier = seed.get('source', ''), seed.get('id', '')
    if not re.fullmatch(r'[A-Z]+', source) or not re.fullmatch(r'[A-Za-z0-9._-]+', identifier):
        return {}, None
    url = f'{EUROPE_PMC}/{source}/{identifier}/references?' + urlencode({'format': 'json', 'pageSize': 100})
    page = fetcher.get(cache_prefix, url)
    if page['status'] != 200:
        return {}, page['status']
    refs = json.loads(page['response']).get('referenceList', {}).get('reference', [])
    pmids = list(dict.fromkeys(row['id'] for row in refs
                              if row.get('source') == 'MED' and re.fullmatch(r'\d+', row.get('id', ''))
                              and (not terms or any(term.casefold() in (row.get('title') or '').casefold()
                                                    for term in terms))))[:limit]
    if not pmids:
        return {}, None
    query = '(' + ' OR '.join(f'EXT_ID:{pmid}' for pmid in pmids) + ') AND SRC:MED'
    papers, _ = search_papers(fetcher, query, limit=len(pmids), cache_prefix=cache_prefix + '_metadata')
    return papers, None


def discover(fetcher, output, target, questions, explicit, *, broad, limit, question_limit, citation_limit, events):
    sources, queries, errors = {}, [], []

    def add(rows, origin, parent=None):
        for key, row in rows.items():
            metadata = source_metadata(key, row)
            if key not in sources:
                sources[key] = metadata | {'origins': []}
            elif origin != 'supplied':
                sources[key].update({name: value for name, value in metadata.items()
                                     if value is not None and name not in ('access', 'access_reason')})
                if metadata['access'] == 'xml_candidate':
                    sources[key].update(access='xml_candidate', access_reason=None)
            provenance = {'kind': origin}
            if parent is not None:
                provenance['via'] = parent
            if provenance not in sources[key]['origins']:
                sources[key]['origins'].append(provenance)

    def search(query, kind, search_limit, cache_prefix, question=None):
        entry = {'kind': kind, 'query': query, 'limit': search_limit}
        if question is not None:
            entry['question'] = question
        queries.append(entry)
        try:
            rows, _ = search_papers(fetcher, query, limit=search_limit, cache_prefix=cache_prefix)
            return rows
        except (RuntimeError, OSError, ValueError) as exc:
            errors.append({'query': kind, 'reason': type(exc).__name__})
            events.emit('error', 'discovery', f'{kind} search unavailable. See sources.json.', query=kind)
            return {}

    def publish(state):
        dump(output / 'sources.json', {'state': state, 'selected_limit': limit, 'queries': queries,
                                       'errors': errors, 'sources': sources})

    add({key: {} for key in explicit}, 'supplied')
    for index, row in enumerate(questions, 1):
        origin = f'question {index}'
        papers = search(row['query'], origin, question_limit, f'question_{index}', row['question'])
        add(papers, origin)
        publish('running')
        seed = next(((key, paper) for key, paper in papers.items() if paper.get('hasReferences') == 'Y'), None)
        if citation_limit and seed:
            key, paper = seed
            try:
                references, status = referenced_papers(fetcher, paper, f'references_{index}',
                                                       row.get('citation_terms', []), citation_limit)
                if status is not None:
                    errors.append({'query': origin, 'parent': key, 'http_status': status})
                add(references, 'reference', key)
            except (RuntimeError, OSError, ValueError) as exc:
                errors.append({'query': origin, 'parent': key, 'reason': type(exc).__name__})
            publish('running')
    query = search_query(target, open_access=False) if broad else None
    if query:
        add(search(query, 'target', limit, 'search'), 'target')
    publish('partial' if errors else 'complete')
    return list(sources)[:limit], query, sources, bool(errors)
