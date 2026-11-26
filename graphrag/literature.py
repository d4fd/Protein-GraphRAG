"""Retrieve an open-access Europe PMC snapshot using public identifiers only."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import http.client
import json
from pathlib import Path
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / '.graphrag' / 'cache'
UA = 'Protein-GraphRAG/1.0'


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    for attempt in range(7):
        try:
            tmp.replace(path)
            break
        except PermissionError:
            if attempt == 6:
                raise
            time.sleep(0.05 * 2 ** attempt)


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def licence_declarations(root):
    return [dict(type=e.get('license-type'),
                 urls=sorted({v for node in e.iter() for v in node.attrib.values()
                              if v.startswith(('https://', 'http://'))}))
            for e in root.findall('.//permissions/license')]


class Fetcher:
    def __init__(self, offline=False, retry_failed_once=False, raw_dir=RAW):
        self.offline, self.last = offline, 0
        self.retry_failed_once = retry_failed_once
        self.lock = threading.Lock()
        self.raw_dir = raw_dir

    def get(self, name, url):
        path = self.raw_dir / (name + '.json')
        attempts = 3
        if path.exists():
            record = load(path)
            assert record['url'] == url, 'Cache URL mismatch'
            if self.retry_failed_once and record['status'] != 200:
                dump(path.with_suffix('.previous.json'), record)
                path.unlink()
                attempts = 1
            else:
                return record
        if self.offline:
            raise RuntimeError('Missing cache: ' + name)
        for attempt in range(attempts):
            with self.lock:
                time.sleep(max(0, 1 - (time.monotonic() - self.last)))
                self.last = time.monotonic()
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': UA}), timeout=90) as r:
                    body, status = r.read(), r.status
                break
            except urllib.error.HTTPError as e:
                if e.code in (404, 403):
                    body, status = b'', e.code
                    break
                if e.code not in (429, 500, 502, 503, 504):
                    raise
                if attempt == attempts - 1:
                    body, status = e.read(), e.code
                    break
                time.sleep(max(2 ** attempt, float(e.headers.get('Retry-After', 0))))
            except (urllib.error.URLError, http.client.IncompleteRead, TimeoutError, ConnectionError):
                if attempt == attempts - 1:
                    body, status = b'', 0
                    break
                time.sleep(2 ** attempt)
        record = dict(url=url, status=status, retrieved_at=datetime.now(timezone.utc).isoformat(),
                      sha256=hashlib.sha256(body).hexdigest(), response=body.decode('utf-8'))
        dump(path, record)
        print('GET', status, name, flush=True)
        return record


def search_query(target, *, open_access=True):
    terms = dict.fromkeys(value.strip() for value in (
        target['label'], *target['synonyms'], target.get('uniprot_accession', ''),
        *target.get('query_terms', []),
    ) if value.strip())
    query = '(' + ' OR '.join('"' + value.replace('"', r'\"') + '"' for value in terms) + ')'
    return query + ' AND OPEN_ACCESS:Y' if open_access else query


def search_papers(fetcher, query, *, limit=None, cache_prefix='search'):
    cursor, records, pages = '*', {}, []
    while True:
        url = 'https://www.ebi.ac.uk/europepmc/webservices/rest/search?' + urllib.parse.urlencode(
            dict(query=query, format='json', resultType='core', pageSize=min(limit or 1000, 1000), cursorMark=cursor))
        page = fetcher.get(f'{cache_prefix}_{len(pages)}', url)
        if page['status'] != 200:
            raise RuntimeError(f'Europe PMC search returned status {page["status"]}')
        pages.append({k: v for k, v in page.items() if k != 'response'})
        result = json.loads(page['response'])
        for row in result['resultList']['result']:
            key = row.get('pmcid') or row['source'] + ':' + row['id']
            records[key] = row
        if limit and len(records) >= limit:
            return dict(list(records.items())[:limit]), pages
        nxt = result.get('nextCursorMark')
        if not result['resultList']['result'] or not nxt or nxt == cursor:
            return records, pages
        cursor = nxt
