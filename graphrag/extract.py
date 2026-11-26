"""Parse JATS and verify model-proposed evidence against source passages."""

import html
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter
from functools import lru_cache


VERSION = 'm2-extract-v3'
SUPPORTED_VERSIONS = (VERSION, 'm2-extract-v4', 'm2-extract-v5', 'm2-extract-v6', 'm2-extract-v7', 'm2-extract-v8', 'm2-extract-v9')
HOMOLOGY_VERSIONS = ('m2-extract-v7', 'm2-extract-v8', 'm2-extract-v9')
SCHEMA = {'summary': str, 'experimental_design': list, 'methods': list, 'statements': list}
FIELDS = {'idea_text': str, 'passage': str, 'location': str, 'context': str,
          'attribution': str, 'reference_ids': list, 'organism': str, 'homologue': str,
          'condition': str, 'linked_proteins': list, 'linked_ideas': list, 'explicitly_contradicts': bool,
          'contradicted_claim': str, 'contradicted_reference_ids': list}
FINAL_FIELDS = {**FIELDS, 'kind':str, 'about_target':bool}

def extraction_fields(version=None):
    if (version or VERSION) in HOMOLOGY_VERSIONS:
        return {**FINAL_FIELDS, 'homology_basis':str, 'homology_reference_ids':list, 'homology_passage':str, 'homology_location':str}
    return FIELDS if (version or VERSION)=='m2-extract-v3' else FINAL_FIELDS


def norm(s):
    return ' '.join(s.split())

NORMALIZATION = ('HTML unescape and inline markup removal; JATS bibr spans, mapped author-year and bracketed numeric citation markers; '
                 'NFKC ligatures/NBSP; curly quotes, Unicode dashes/minus, Delta variants (also spelled-out Delta followed by a space);'
                 'PDF line-wrap variants retaining/removing a line-final hyphen; JATS table cell boundaries as whitespace; whitespace collapse and whitespace before punctuation removal')

def passage_norm(s):
    """Comparison only: never rewrite stored passages or source locations."""
    s = html.unescape(s)
    s = re.sub(r'<xref\b[^>]*ref-type=[\"\']bibr[\"\'][^>]*>.*?</xref>', '', s, flags=re.I|re.S)
    s = re.sub(r'</?(?:italic|bold|sup|sub|xref|span|i|b|em|strong|p)(?:\s[^<>]*?)?/?>', '', s, flags=re.I)
    s = re.sub(r'(?<=\w)-[ \t]*\r?\n[ \t]*(?=\w)', '-', s)
    s = unicodedata.normalize('NFKC', s)
    s = s.translate(str.maketrans({'\u2018':"'", '\u2019':"'", '\u201c':'"', '\u201d':'"',
        '\u2010':'-', '\u2011':'-', '\u2012':'-', '\u2013':'-', '\u2014':'-', '\u2212':'-',
        '\u0394':'Delta', '\u2206':'Delta', '\u00ad':''}))
    s = re.sub(r'\bDelta\s+(?=\w)', 'Delta', s)  # spelled-out Delta followed by a space (round 3)
    s = re.sub(r'\[\s*\d+(?:\s*[,;\-]\s*\d+)*\s*\]', '', s)
    s = re.sub(r'\s+([,.;:!?])', r'\1', s)
    return norm(s)

def location_matches(location, region):
    return location in (region['section'],region['section'].split(' | ')[0],
                        region['kind']+': '+region['section'],
                        '['+region['kind']+': '+region['section']+']')

@lru_cache(maxsize=2048)
def comparison_forms(text, labels):
    stripped=text
    for label in labels:
        if re.search(r'[A-Za-z]',label): stripped=stripped.replace(label,'')
    values=[text,re.sub(r'\([\s;,]*\)|\[[\s;,]*\]', '',stripped)]
    return frozenset(passage_norm(v) for value in values for v in (value,re.sub(r'(?<=\w)-[ \t]*\r?\n[ \t]*(?=\w)', '',value)))

def passage_matches(passage,region):
    labels=tuple(c['label'] for c in region.get('citation_map',[]))
    quotes=comparison_forms(passage,labels)
    texts=[region['text'].split('\nXML citation IDs:')[0]]
    if region.get('table_text'): texts.append(region['table_text'])
    if region.get('citation_free_text'): texts.append(region['citation_free_text'])
    return any(q and q in t for q in quotes for text in texts for t in comparison_forms(text,labels))

def validate(value,version=None):
    if not isinstance(value, dict) or any(not isinstance(value.get(k), t) for k,t in SCHEMA.items()):
        raise ValueError('Invalid top-level schema')
    for s in value['statements']:
        if not isinstance(s,dict) or any(not isinstance(s.get(k),t) for k,t in extraction_fields(version).items()):
            raise ValueError('Invalid statement schema')
        if s['attribution'] not in ('own','cited','unclear'):
            raise ValueError('Invalid enum')
        if (version or VERSION)!='m2-extract-v3' and s['kind'] not in ('result','hypothesis'):
            raise ValueError('Invalid kind')
        if not s['idea_text'].strip() or not s['passage'].strip() or not s['location'].strip():
            raise ValueError('Empty required evidence')
        if s['explicitly_contradicts'] != bool(s['contradicted_claim'].strip()):
            raise ValueError('Contradiction flag and claim text disagree')
        for k in ('reference_ids','linked_proteins','linked_ideas','contradicted_reference_ids'):
            if any(not isinstance(v,str) for v in s[k]): raise ValueError('Invalid string array')
        if (version or VERSION) in HOMOLOGY_VERSIONS:
            if s['homology_basis'] not in ('','own','cited'): raise ValueError('Invalid homology basis')
            if any(not isinstance(v,str) for v in s['homology_reference_ids']): raise ValueError('Invalid homology references')
            if s['homology_basis'] and not (s['homologue'] and s['homology_passage'] and s['homology_location']): raise ValueError('Homology requires identity evidence')
            if s['homology_basis']=='own' and s['homology_reference_ids']: raise ValueError('Own homology analysis must not cite background as basis')
    for k in ('methods','experimental_design'):
        if any(not isinstance(v,str) for v in value[k]): raise ValueError('Invalid string array')
    return value

def regions(xml, exclusions=None, include_reviews=False):
    """Use JATS structural paragraphs with inline text intact and citation IDs explicit."""
    root = ET.fromstring(xml)
    result=[]
    ref_labels={norm(r.findtext('label') or '').strip('.'):r.get('id') for r in root.findall('.//ref')}
    def without_citations(el):
        text=el.text or ''
        for child in el:
            if not (child.tag.split('}')[-1]=='xref' and child.get('ref-type')=='bibr'):
                text+=without_citations(child)
            text+=child.tail or ''
        return re.sub(r'\([\s;,]*\)|\[[\s;,]*\]', '',text)
    def citation_map(el):
        xrefs=[x for x in el.iter('xref') if x.get('ref-type')=='bibr']
        parents={child:parent for parent in el.iter() for child in parent}
        mapped=[];i=0
        while i<len(xrefs):
            x=xrefs[i];label=norm(''.join(x.itertext()));ids=x.get('rid','').split()
            if i+1<len(xrefs):
                nxt=xrefs[i+1];end=norm(''.join(nxt.itertext()));parent=parents.get(x)
                if (norm(x.tail or '') in ('-','\u2013','\u2014','\u2212') and label.isdigit() and end.isdigit()
                        and parent is parents.get(nxt) and list(parent).index(nxt)==list(parent).index(x)+1):
                    numbers=list(range(int(label),int(end)+1))
                    if numbers and all(ref_labels.get(str(n)) for n in numbers):
                        label+='-'+end;ids=[ref_labels[str(n)] for n in numbers];i+=1
            mapped.append({'label':label,'reference_ids':ids});i+=1
        return mapped
    def walk(el, section='article', path='article', excluded=False):
        tag=el.tag.split('}')[-1]
        title = norm(''.join(el.find('title').itertext())) if el.find('title') is not None else ''
        review = tag in ('sub-article', 'response') or el.get('article-type', '') in ('peer-review', 'reviewer-report', 'decision-letter', 'author-response') or (tag == 'sec' and bool(re.search(r'peer.?review|reviewer.*comment|decision letter|author response', title, re.I)))
        if review and exclusions is not None:
            exclusions.append({'path':path,'tag':tag,'id':el.get('id'), 'title':title,'characters':len(''.join(el.itertext()))})
        excluded=excluded or tag=='ref-list' or (review and not include_reviews)
        if excluded: return
        if tag=='sec': section=norm(''.join(el.find('title').itertext())) if el.find('title') is not None else el.get('id',section)
        if tag in ('fig','table-wrap','abstract'): section=el.get('id',tag)
        if tag in ('p','caption','table','article-title'):
            text=norm(''.join(el.itertext()))
            if text:
                refs=[x.get('rid','') for x in el.iter('xref') if x.get('ref-type')=='bibr']
                result.append({'kind':tag,'section':path+' | '+section,'text':text+'\nXML citation IDs: '+', '.join(refs),
                               'citation_map':citation_map(el)})
                result[-1]['citation_free_text']=norm(without_citations(el))
                if tag=='table':
                    result[-1]['table_text']='\n'.join('\t'.join(norm(''.join(c.itertext())) for c in row if c.tag.split('}')[-1] in ('th','td')) for row in el.iter('tr'))
            return
        for i,c in enumerate(el): walk(c,section,path+'/'+c.tag.split('}')[-1]+'['+str(i)+']',excluded)
    walk(root)
    return result

def reference_catalog(xml):
    rows=[]
    for ref in ET.fromstring(xml).findall('.//ref'):
        ids={x.get('pub-id-type'):norm(''.join(x.itertext())) for x in ref.iter('pub-id')}
        title=ref.find('.//article-title')
        rows.append({'reference_id':ref.get('id'),'label':ref.findtext('label'),
                     'authors':[norm(''.join(x.itertext())) for x in ref.findall('.//surname')][:2],
                     'year':ref.findtext('.//year'),'title':norm(''.join(title.itertext())) if title is not None else '',
                     'pmid':ids.get('pmid'),'doi':ids.get('doi'),
                     'unstructured_citation':norm(''.join(ref.itertext())) if title is None else ''})
    return rows

def compact_reference_catalog(xml):
    """Keep citation identity without repeating an already mapped author-year entry."""
    labels={}
    for region in regions(xml):
        for citation in region.get('citation_map',[]):
            if re.search(r'[A-Za-z]',citation['label']):
                for rid in citation['reference_ids']: labels.setdefault(rid,set()).add(citation['label'])
    catalogue=reference_catalog(xml)
    keys={}
    for row in catalogue:
        match=re.search(r'\(\d{4}[a-z]?\)',row['unstructured_citation'])
        if match: keys[row['reference_id']]=row['unstructured_citation'][:match.end()]
    counts=Counter(keys.values())
    result=[]
    for row in catalogue:
        item={k:v for k,v in row.items() if v and k!='unstructured_citation'}
        if row['reference_id'] in labels: item['citation_labels']=sorted(labels[row['reference_id']])
        key=keys.get(row['reference_id'])
        if key and counts[key]==1: item['citation_key']=key
        elif row['unstructured_citation']: item['unstructured_citation']=row['unstructured_citation']
        result.append(item)
    return result
