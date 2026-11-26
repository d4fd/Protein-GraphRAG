"""Request unavailable papers and import their local PDF text with page provenance."""

from datetime import datetime, timezone
from hashlib import sha256
from html import unescape
from io import BytesIO
import re
import xml.etree.ElementTree as ET

from .literature import dump, load


MISSING = {'full_text_unavailable', 'metadata_only', 'no_pmcid'}
DOI = re.compile(r'(?i)\b10\.\d{4,9}/[-._;()/:A-Z0-9]+')
DOI_LINE = re.compile(r'(?i)^(?:doi\s*:?\s*|https?://(?:dx\.)?doi\.org/)\s*'
                      r'(10\.\d{4,9}/[-._;()/:A-Z0-9]+)\s*$')
BODY_HEADING = re.compile(r'(?i)^(?:\d+\.?\s+)?(?:abstract|introduction|references|literature cited)\b')
SUPPLEMENT = re.compile(r'(?i)\b(?:supplementary|supplemental|supporting|online supplement)\b')
SUPPLEMENT_FILENAME = re.compile(r'(?i)(?:\b(?:suppl|suppinfo|esm\d*|moesm\d+)\b|\.s\d{2,}$)')


def plain(text):
    return unescape(re.sub(r'<[^>]+>', '', text or ''))


def article_key(key):
    return key if re.fullmatch(r'PMC\d+', key) else 'paper-' + sha256(key.encode()).hexdigest()[:20]


def pdf_pages(data):
    from pypdf import PdfReader
    return [page.extract_text() or '' for page in PdfReader(BytesIO(data)).pages]


def identity_text(text):
    return ''.join(c for c in plain(text).casefold() if c.isalnum())


def doi_key(text):
    match = DOI.search(text or '')
    return match[0].rstrip('.,;').casefold() if match else ''


def front_matter(page):
    lines = []
    for line in page.splitlines():
        line = line.strip()
        if BODY_HEADING.match(line) or len(lines) == 16:
            break
        if line:
            lines.append(line)
    return lines


class PaperIdentityError(ValueError):
    """A PDF needs manual classification before it can become a paper source."""


def inbox_files(folder):
    files = {}
    for path in folder.iterdir() if folder.is_dir() else ():
        if path.suffix.casefold() != '.pdf' or path.is_symlink():
            continue
        try:
            if path.is_file():
                stat = path.stat()
                files[path] = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            continue
    return files


def read_pdf(data):
    pages = pdf_pages(data)
    if not any(page.strip() for page in pages):
        raise ValueError('No readable PDF text layer')
    return pages


def convert_pdf(data, request, pages):
    root = ET.Element('article')
    meta = ET.SubElement(ET.SubElement(root, 'front'), 'article-meta')
    for key in ('pmid', 'pmcid', 'doi'):
        if request.get(key):
            ET.SubElement(meta, 'article-id', {'pub-id-type': key}).text = request[key]
    ET.SubElement(ET.SubElement(meta, 'title-group'), 'article-title').text = request['title']
    body = ET.SubElement(root, 'body')
    for page, text in enumerate(pages, 1):
        paragraphs = [' '.join(block.split()) for block in re.split(r'\n\s*\n', text) if block.strip()]
        if not paragraphs:
            continue
        region = ET.SubElement(body, 'sec', {'id': f'page-{page}'})
        ET.SubElement(region, 'title').text = f'Page {page}'
        for paragraph in paragraphs:
            ET.SubElement(region, 'p').text = paragraph
    xml = ET.tostring(root, encoding='unicode')
    return {'response': xml, 'sha256': sha256(xml.encode()).hexdigest(),
            'pdf_sha256': sha256(data).hexdigest(), 'url': request['url'],
            'retrieved_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}


class PaperInbox:
    def __init__(self, output, catalogue, target, limit, events):
        self.folder = output / 'paper-inbox'
        self.path = output / 'paper-requests.json'
        self.raw = output / 'raw'
        self.catalogue = catalogue
        self.events = events
        self.limit = limit
        self.aliases = [name.casefold() for name in [target['label'], *target['synonyms']]]
        state = load(self.path) if self.path.exists() else {}
        self.requests = state.get('papers', [])
        self.imports = state.get('imports', {})
        self.files = state.get('files', {})
        self.recovered = False
        for path in self.raw.glob('*.pdf.json'):
            key = path.name.removesuffix('.pdf.json')
            if key in self.imports:
                continue
            cache = load(path)
            saved = cache.get('intake')
            if not saved or saved['paper']['source_key'] != key:
                continue
            paper = saved['paper']
            self.imports[key] = paper
            self.files[paper['file']] = saved['file']
            self.recovered = True
        self.folder.mkdir(exist_ok=True)

    def cache_path(self, key):
        return self.raw / (key + '.pdf.json')

    def rank(self, key):
        paper = self.catalogue[key]
        origins = [origin['kind'] for origin in paper['origins']]
        title = plain(paper['title']).casefold()
        abstract = plain(paper['abstract']).casefold()
        return ('supplied' not in origins, not any(kind.startswith('question ') for kind in origins),
                not any(name in title for name in self.aliases),
                not any(name in abstract for name in self.aliases), 'reference' not in origins)

    def identify(self, path, pages, records):
        header = front_matter(pages[0])
        name = re.sub(r'[_-]+', ' ', path.stem)
        if (SUPPLEMENT.search(name) or SUPPLEMENT_FILENAME.search(name)
                or any(SUPPLEMENT.match(line) for line in header)):
            raise PaperIdentityError('Supplementary PDF requires manual review.')
        dois = {doi_key(match[1]) for line in header if (match := DOI_LINE.fullmatch(line))}
        if len(dois) > 1:
            raise PaperIdentityError('Several DOI labels appear on the first page.')
        doi = next(iter(dois), None)
        # A full title line may wrap in the PDF. Substrings in prose and later pages
        # are citation evidence, never evidence of the supplied document's identity.
        title_starts = range(len(header)) if doi else range(min(len(header), 1))
        title_lines = {identity_text(' '.join(header[start:end])) for start in title_starts
                       for end in range(start + 1, min(len(header), start + 4) + 1)}
        known = dict(self.catalogue)
        known.update((row['id'], row) for row in self.imports.values())
        known.update((key, row['paper']) for key, row in records.items() if 'paper' in row)
        titles = [(key, paper) for key, paper in known.items()
                  if (title := identity_text(paper.get('title'))) and title in title_lines]
        if doi:
            matches = [(key, paper) for key, paper in titles if doi_key(paper.get('doi')) == doi]
            if matches:
                return matches[0]
            if any(doi_key(paper.get('doi')) == doi for paper in known.values()):
                raise PaperIdentityError('The DOI matches a known paper, but its title is missing from the first page.')
            if any(paper.get('doi') for _, paper in titles):
                raise PaperIdentityError('The DOI and the first-page title identify different papers.')
        if len(titles) == 1:
            return titles[0]
        if titles:
            raise PaperIdentityError('The first-page title matches multiple records.')
        # Preserve local identity when the PDF front matter has no unambiguous DOI.
        # A normalized text fingerprint also detects copies with altered PDF metadata.
        fingerprint = sha256(' '.join('\n'.join(pages).split()).encode()).hexdigest()
        key = 'DOI:' + doi if doi else 'local:' + fingerprint
        paper = {'title': path.stem, 'doi': doi, 'pmid': None, 'pmcid': None,
                 'url': 'https://doi.org/' + doi if doi else None}
        return key, paper

    def refresh(self, records):
        existing = {row['id'] for row in self.requests}
        candidates = [key for key, paper in self.catalogue.items()
                      if key not in existing and paper['title'] and paper['url'] and key in records
                      and records[key]['status'] in MISSING
                      and records[key].get('http_status', 404) in (403, 404)]
        candidates = sorted(candidates, key=self.rank)[:max(0, self.limit - len(self.requests))]
        changed = self.recovered or bool(candidates) or not self.path.is_file()
        for key in candidates:
            paper = self.catalogue[key]
            source_key = article_key(key)
            self.requests.append({'id': key, 'source_key': source_key,
                                  'title': plain(paper['title']), 'doi': paper['doi'], 'pmid': paper['pmid'],
                                  'pmcid': paper['pmcid'],
                                  'url': 'https://doi.org/' + paper['doi'] if paper['doi'] else paper['url'],
                                  'supplement_available': paper.get('supplement_available'),
                                  'status': 'requested'})
        by_hash = {row['pdf_sha256']: row['source_key'] for row in self.imports.values()}
        for path, version in sorted(inbox_files(self.folder).items()):
            previous = self.files.get(path.name, {})
            version = list(version)
            if previous.get('version') == version:
                continue
            entry = {'version': version}
            try:
                data = path.read_bytes()
                signature = sha256(data).hexdigest()
                if signature in by_hash:
                    entry.update(status='duplicate', source_key=by_hash[signature])
                else:
                    pages = read_pdf(data)
                    original, paper = self.identify(path, pages, records)
                    key = article_key(original)
                    current = records.get(original, {})
                    if key in self.imports or current.get('parts'):
                        entry.update(status='duplicate', source_key=key if key in self.imports else original)
                    else:
                        request = {k: paper.get(k) for k in
                                   ('title', 'doi', 'pmid', 'pmcid', 'url', 'supplement_available')}
                        request.update(id=original, source_key=key, file=path.name, pdf_sha256=signature)
                        entry.update(status='parsed', source_key=key)
                        cache = convert_pdf(data, request, pages)
                        cache['intake'] = {'paper': request, 'file': entry}
                        dump(self.cache_path(key), cache)
                        self.imports[key] = request
                        by_hash[signature] = key
                        self.events.emit('info', 'paper_intake', 'A supplied PDF was parsed locally.', paper=original)
            except Exception as error:
                entry = {'version': version, 'status': 'needs_attention', 'error': type(error).__name__}
                if isinstance(error, PaperIdentityError):
                    entry['detail'] = str(error)
                self.events.emit('warning', 'paper_intake', 'A supplied PDF needs attention. See paper-requests.json.',
                                 attention=True, file=path.name)
            self.files[path.name] = entry
            changed = True
        for row in self.requests:
            if row['source_key'] in self.imports and row['status'] != 'parsed':
                row.update(status='parsed', file=self.imports[row['source_key']]['file'])
                changed = True
        if changed:
            dump(self.path, {'inbox': self.folder.name, 'limit': self.limit, 'papers': self.requests,
                             'imports': self.imports, 'files': self.files})
            self.recovered = False
        if candidates:
            self.events.emit('info', 'paper_requests',
                             f'Paper requests ready ({len(self.requests)}). See paper-requests.json. '
                             'Drop available PDFs into paper-inbox/.',
                             attention=True, papers=candidates)
        return list(self.imports.values())
