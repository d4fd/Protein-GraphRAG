"""Assemble a graph from passage-backed proposals and their source records."""
import argparse, json, hashlib, re
from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime, timezone
import xml.etree.ElementTree as ET
from .extract import regions, norm, validate, location_matches, passage_matches
from .literature import ROOT, load, dump

def reference_identifiers(ref):
    """Resolve identifiers explicitly present in cached JATS, without lookups."""
    if ref is None: return {}
    identifiers={e.get('pub-id-type'):norm(''.join(e.itertext())) for e in ref.iter('pub-id')}
    text=' '.join(ref.itertext())+' '+ ' '.join(e.get('{http://www.w3.org/1999/xlink}href','') for e in ref.iter())
    if not identifiers.get('doi'):
        match=re.search(r'(?:https?://(?:dx\.)?doi\.org/|\bdoi\s*:\s*|\b)(10\.\d{4,9}/[^\s<>"\']+)',text,re.I)
        if match:
            doi=match.group(1).rstrip('.,;]')
            while doi.endswith(')') and doi.count(')')>doi.count('('): doi=doi[:-1]
            identifiers['doi']=doi
    if not identifiers.get('pmid'):
        match=re.search(r'(?:pubmed\.ncbi\.nlm\.nih\.gov/|ncbi\.nlm\.nih\.gov/pubmed/|\bPMID\s*:\s*)(\d+)',text,re.I)
        if match: identifiers['pmid']=match.group(1)
    if identifiers.get('doi'):
        identifiers['doi']=re.sub(r'^https?://(?:dx\.)?doi\.org/','',identifiers['doi'],flags=re.I)
    return identifiers

def locate_passage(statement, regions):
    candidates=[r for r in regions if passage_matches(statement['passage'],r)]
    direct=[r for r in candidates if location_matches(statement['location'],r)]
    supplied=statement['location'].strip().strip('[]')
    supplied=re.sub(r'^(?:p|caption|table|pdf|article-title):\s*','',supplied)
    named=[r for r in candidates if supplied==r['section'].rsplit(' | ',1)[-1]]
    selected=direct if len(direct)==1 else named if len(named)==1 else candidates if len(candidates)==1 else []
    return {'location':selected[0]['section'] if selected else statement['location'],
            'model_location':statement['location'],
            'location_resolution':'supplied' if direct else 'unique_source_match' if selected else 'unresolved',
            'location_candidates':[r['section'] for r in candidates],
            'verbatim_match':bool(candidates),'passage_location_match':bool(selected),
            'model_passage_location_match':bool(direct)}

def homologues(value,target,same_organism):
    aliases=[target['label'], *target['synonyms']]
    target_names={norm(alias).casefold() for alias in aliases}
    result=[]
    for segment in value.split('/'):
        names=[norm(segment).casefold()]
        if same_organism and any(n in target_names for n in names): continue
        # Preserve a model-named identity; prose words are not separate proteins.
        if segment.strip(): result.append(norm(segment))
    # A slash in a non-target organism can denote aliases of one protein.
    # Retain that unresolved name rather than inventing distinct identities.
    if not same_organism and result: result=['/'.join(result)]
    return list(dict.fromkeys(result))


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-root',type=Path,required=True)
    parser.add_argument('--data-root', type=Path, required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--seed', type=Path, required=True, help='Protein node for this target, in graph schema')
    args=parser.parse_args(argv); source=args.input_root
    split=load(source/'split.json'); ids=sorted(split['optimization']+split['held_out'])
    corpus={r['id']:r for r in load(args.data_root/'corpus.json')['papers']}
    doi_pmids=defaultdict(set)
    for paper in corpus.values():
        if paper.get('doi') and paper.get('pmid'):
            doi_pmids[re.sub(r'^https?://(?:dx\.)?doi\.org/','',paper['doi'],flags=re.I).casefold()].add(paper['pmid'])
    target=load(args.data_root/'target.json')
    aliases=re.compile(r'(?<!\w)(?:'+'|'.join(re.escape(v) for v in [target['label']]+target['synonyms'])+r')(?!\w)',re.I)
    seed=load(args.seed)
    organism_names={norm(name).casefold() for name in [target['organism'], *target.get('organism_aliases', [])]}
    def same_organism(name):
        return not name or norm(name).casefold() in organism_names
    nodes={seed['id']:seed}; edges=[]; evidence=[]; rows=[];
    def node(i,t,label,props,prov,status='proposed'):
        value=dict(id=i,type=t,label=label,properties=props,provenance=[prov],review_status=status)
        if i not in nodes or props.get('pmcid') or props.get('source_key'): nodes[i]=value
        return i
    def edge(t,a,b,props,prov,status='proposed'):
        i='m2:'+t+':'+str(len(edges))
        edges.append(dict(id=i,type=t,label=t,source=a,target=b,properties=props,provenance=[prov],review_status=status))
        return i
    # Shared source-backed homologue inventory; resource relations are used as given.
    inventory=load(args.data_root/'homologues.json'); inventory_ids={}
    for src in inventory['sources']:
        node('inventory_source:'+src['id'],'Source',src['resource'],{k:v for k,v in src.items() if k not in ('id','type')},dict(resource=src['resource'],version=src.get('version'),retrieved_at=src.get('retrieved_at'),url=src.get('url'),method='homologue inventory'),'imported')
    for entry in inventory['entries']:
        inventory_ids[entry['id']]=node('homologue:inventory:'+entry['id'],'Protein',entry['names'][0],{'organism':entry['organism'],'names':entry['names'],'identifiers':entry.get('identifiers',{}),'description':entry.get('description',''),'identity_status':'homologue inventory'},dict(resource='homologue inventory',method='homologue inventory'),'imported')
    inventory_ids[inventory.get('target_id', 'target:'+target['label'].upper())]=seed['id']
    for entry in inventory['entries']:
        edge('is_homologue',inventory_ids[entry['related_to']],inventory_ids[entry['id']],{'symmetric':True,'homology_type':entry['homology_type'],'resource_homology_type':entry.get('resource_homology_type'),'basis':entry['basis'],'homology_source_id':'inventory_source:'+entry['backing_source_id'],'reference_ids':entry.get('reference_ids',[]),'taxonomy_level':entry.get('taxonomy_level'),'type_note':entry.get('type_note'),'evidence_ids':[]},dict(resource='homologue inventory',method='source-backed homologue inventory',url=next(x.get('url') for x in inventory['sources'] if x['id']==entry['backing_source_id'])),'imported')
    def inventory_entry(name,organism):
        species=norm(organism).casefold().split()[-1:] if organism.strip() else []
        return next((e for e in inventory['entries'] if name.casefold() in {v.casefold() for v in e['names']} and species and e['organism'].casefold().split()[-1]==species[0]),None)
    for pmc in ids:
        row=load(source/(pmc+'.json')); paper=corpus[pmc]; depth=row['depth']; rows.append(row)
        assert row['complete'] and row['prompt_version'] in ('m2-extract-v4','m2-extract-v5','m2-extract-v6','m2-extract-v7','m2-extract-v8','m2-extract-v9'), 'Build only the supported extraction schema'
        review=load(source/'reviews'/(pmc+'.json'))
        unreviewed=review.get('status')=='not_reviewed'
        assert review['complete'] or unreviewed, 'Every final paper requires a review or explicit not_reviewed status'
        decisions={(s['part'],s['statement']):s for s in review['statement_reviews']}
        expected={(p['index'],i) for p in row['parts'] for i,_ in enumerate(p['extraction']['statements'])}
        assert unreviewed or (len(decisions)==len(review['statement_reviews']) and set(decisions)==expected), 'Final reviews must cover each statement exactly once'
        paper_edge_start=len(edges); paper_node_start=set(nodes); paper_evidence_start=len(evidence)
        raw_xml=load(ROOT/paper['full_text']['cache'])['response']
        rs=regions(raw_xml)
        root=ET.fromstring(raw_xml)
        authors=[norm(' '.join(n.itertext())) for n in
                 root.findall('./front/article-meta/contrib-group/contrib[@contrib-type="author"]/name')]
        actual_models=[u['model'] for p in row['parts'] for u in p['usage']]
        prov=dict(resource=row.get('extraction_resource','Europe PMC; OpenCode extraction'),version=row['prompt_version'],retrieved_at=paper['full_text']['retrieved_at'],url=paper['url'],method='model extraction; proposed',producing_models=actual_models,input_sha256=row['input_sha256'],text_source='pdf' if paper.get('resource') else 'xml')
        pmcid=paper.get('pmcid',pmc)
        sid=(
            'pubmed:'+paper['pmid'] if paper.get('pmid') else
            'pmc:'+pmcid if pmcid else
            'doi:'+paper['doi'].casefold() if paper.get('doi') else 'source:'+pmc
        )
        if paper.get('resource'):
            prov['pdf_sha256']=paper['full_text']['pdf_sha256']
        node(sid,'Source',paper['title'],{'pmcid':pmcid,'source_key':pmc,'input_origin':paper.get('resource'),'pmid':paper.get('pmid'),'doi':paper.get('doi'),'url':paper['url'],'depth':depth,'summary':[p['extraction']['summary'] for p in row['parts']],'experimental_design':[v for p in row['parts'] for v in p['extraction']['experimental_design']],'methods':[v for p in row['parts'] for v in p['extraction']['methods']]},prov)
        if authors:
            nodes[sid]['properties']['authors'] = authors
        def mention_text(region):
            return region.get('table_text') or region['text'].split('\nXML citation IDs:')[0]
        mentions=[r for r in rs if aliases.search(mention_text(r))]
        if mentions:
            eid=edge('source_contains',sid,seed['id'],{'depth':depth,'locations':[r['section'] for r in mentions]},dict(prov,method='deterministic alias matching on included extraction text',producing_models=[]),'imported')
        refs={r.get('id'):r for r in root.findall('.//ref')}
        for part in row['parts']:
            validate(part['extraction'],row['prompt_version'])
            prov=dict(prov,producing_models=[u['model'] for u in part['usage']])
            for j,s in enumerate(part['extraction']['statements']):
                decision=decisions.get((part['index'],j),{'verdict':'not_reviewed','reason':review.get('reason','')})
                if decision.get('method_only'):
                    if depth=='studied':
                        props=nodes[sid]['properties']
                        if s['idea_text'] not in props['methods']: props['methods'].append(s['idea_text'])
                        props.setdefault('method_records',[]).append({'passage':s['passage'],'location':s['location'],'producing_models':s.get('producing_models',[])})
                    continue
                base=pmc+':'+str(part['index'])+':'+str(j); iid='idea:'+base; eid='evidence:'+base
                locator=locate_passage(s,rs);matched=locator['verbatim_match']
                common={'depth':depth,'source_id':sid,'url':paper['url'],**locator,'attribution':s['attribution'],'kind':s['kind'],'about_target':s['about_target'],
                        'extraction_review':{'reviewer':review['reviewer'],'verdict':decision['verdict'],'reason':decision['reason'],'expected_kind':decision.get('expected_kind'),'reviewer_model':review.get('reviewer_model')}}
                node(iid,'Idea',s['idea_text'],dict(common,organism=s['organism'],condition=s['condition'],linked_proteins=s['linked_proteins'],linked_ideas=s['linked_ideas'],explicitly_contradicts=s['explicitly_contradicts'],contradicted_claim=s['contradicted_claim'],contradicted_reference_ids=s['contradicted_reference_ids']),prov)
                evidence.append(dict(id=eid,type='Evidence',label=s['passage'][:90],properties={**s,**common},provenance=[prov],review_status='proposed'))
                cited=[]
                if s['attribution']!='own':
                    for rid in dict.fromkeys(token for value in s['reference_ids'] for token in value.split()):
                        ref=refs.get(rid); identifiers=reference_identifiers(ref)
                        pmid=identifiers.get('pmid');doi=identifiers.get('doi')
                        known_pmids=doi_pmids.get(doi.casefold(),set()) if doi else set()
                        if not pmid and len(known_pmids)==1: pmid=next(iter(known_pmids))
                        cid='pubmed:'+pmid if pmid else 'doi:'+doi.lower() if doi else 'citation:'+pmc+':'+rid
                        url='https://pubmed.ncbi.nlm.nih.gov/'+pmid+'/' if pmid else 'https://doi.org/'+doi if doi else paper['url']+'#'+rid
                        title=ref.find('.//article-title') if ref is not None else None
                        node(cid,'Source',norm(''.join(title.itertext())) if title is not None else cid,{'pmid':pmid,'doi':doi,'xml_reference_id':rid,'url':url,'citation_only':True},prov)
                        cited.append({'source_id':cid,'reference_id':rid,'pmid':pmid,'doi':doi,'resolved':bool(pmid or doi),'url':url})
                relation='source_proposes' if s['attribution']=='own' else 'citation_proposes'
                props=dict(common,evidence_ids=[eid])
                if relation=='citation_proposes': props.update(cited_sources=cited,no_reference_given=not bool(s['reference_ids']))
                edge(relation,sid,iid,props,prov)
                names=homologues(s['homologue'],target,same_organism(s['organism']))
                homology_basis=s.get('homology_basis','')
                homology_refs=s.get('homology_reference_ids',[])
                homology_locator=None
                if row['prompt_version'] in ('m2-extract-v7','m2-extract-v8','m2-extract-v9') and homology_basis:
                    homology_locator=locate_passage({'passage':s['homology_passage'],'location':s['homology_location']},rs)
                    if not homology_locator['passage_location_match']: homology_basis=''
                for name in names:
                    listed=inventory_entry(name,s['organism'])
                    homology_type=listed['homology_type'] if listed else 'unspecified'
                    if listed:
                        hid=inventory_ids[listed['id']]
                    else:
                        hid='homologue:'+hashlib.sha256((name.casefold()+'|'+s['organism'].casefold()).encode()).hexdigest()[:16]
                        node(hid,'Protein',name,{'organism':s['organism'],'string_id':None,'identity_status':'model named; unresolved'},prov)
                    if homology_basis or row['prompt_version'] not in ('m2-extract-v7','m2-extract-v8','m2-extract-v9'):
                        existing=next((e for e in edges if e['type']=='is_homologue' and e['target']==hid and e['provenance'][0].get('method')!='source-backed homologue inventory' and e['properties'].get('basis','')==homology_basis and e['properties'].get('reference_ids',[])==homology_refs and (not homology_basis or e['properties'].get('homology_source_id')==sid)),None)
                        if existing is None:
                            edge('is_homologue',seed['id'],hid,{'symmetric':True,'homology_type':homology_type,'verbatim_match':matched,'evidence_ids':[eid],'depths':[depth],**({'basis':homology_basis,'homology_source_id':sid,'reference_ids':homology_refs,'no_reference_given':homology_basis=='cited' and not bool(homology_refs),'homology_passage':s['homology_passage'],'homology_location':homology_locator['location']} if homology_basis else {})},prov)
                        else:
                            existing['properties']['evidence_ids'].append(eid)
                            existing['properties']['verbatim_match'] &= matched
                            if depth not in existing['properties']['depths']: existing['properties']['depths'].append(depth)
                    edge('idea_about',iid,hid,common,prov)
                if s['about_target']: edge('idea_about',iid,seed['id'],common,prov)
        if unreviewed:
            for record in edges[paper_edge_start:]+evidence[paper_evidence_start:]+[nodes[k] for k in set(nodes)-paper_node_start]: record['review_status']='proposed, unreviewed'
    assert len({r['prompt_sha256'] for r in rows})==1, 'Final optimization and held-out prompt hashes differ'
    assert all(e['source'] in nodes and e['target'] in nodes for e in edges)
    assert all(re.fullmatch('[a-z][a-z0-9_]*',e['type']) for e in edges)
    graph={'schema_version':'0','generated_at':datetime.now(timezone.utc).isoformat(),
           'nodes':list(nodes.values()),'edges':edges,'evidence':evidence,
           'manifest':{'paper_count':len(rows),'seed':seed['id']}}
    dump(args.output,graph)
    evidence_ids={e['id'] for e in evidence}
    proposals=[e for e in edges if e['type'] in ('source_proposes','citation_proposes')]
    validation={
        'papers':len(rows),
        'complete_papers':sum(r['complete'] for r in rows),
        'single_final_prompt':len({r['prompt_sha256'] for r in rows})==1,
        'endpoints_resolved':all(e['source'] in nodes and e['target'] in nodes for e in edges),
        'snake_case_relationships':all(re.fullmatch('[a-z][a-z0-9_]*',e['type']) is not None for e in edges),
        'no_evidence_nodes':all(n['type']!='Evidence' for n in nodes.values()),
        'proposal_evidence_resolved':all(e['properties']['evidence_ids'] and set(e['properties']['evidence_ids'])<=evidence_ids for e in proposals),
        'passages':len(evidence),
        'verbatim_failures':sum(not e['properties']['verbatim_match'] for e in evidence),
        'passage_location_failures':sum(not e['properties']['passage_location_match'] for e in evidence),
        'review_status':'Model proposals; scientific correctness is reported separately in paper reviews',
    }
    dump(source/'validation.json',validation)

if __name__=='__main__': main()
