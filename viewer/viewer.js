'use strict';

const byId = id => document.getElementById(id);
const displayName = node => node.properties?.short_label || node.label;
const kindName = {Protein: 'Protein', Source: 'Source', Idea: 'Claim'};
const classes = {Protein: 'protein', Source: 'source', Idea: 'idea'};
const perTypeLimit = 45;
let snapshot;
let network;
let selected;

function element(tag, text, classname) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (classname) node.className = classname;
  return node;
}

function addLink(container, url, label) {
  try {
    const destination = new URL(url);
    if (!['https:', 'http:'].includes(destination.protocol)) return;
    const link = element('a', label);
    link.href = destination.href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    container.append(link);
  } catch {
    // Local source records can lack public URLs.
  }
}

function inspect(id) {
  const node = snapshot.nodeIndex.get(id);
  const panel = byId('detail');
  selected = node?.id;
  if (!node) {
    panel.replaceChildren(element('p', 'Select a record to inspect its evidence.'));
  } else {
    const props = node.properties || {};
    panel.replaceChildren(element('p', `${kindName[node.type]} · ${node.review_status || 'Graph record'}`), element('h3', node.label));
    if (props.organism) panel.append(element('p', props.organism));
    if (props.condition) panel.append(element('p', props.condition));
    addLink(panel, props.url || props.uniprot_url, 'Open original record');
    const incoming = (snapshot.edgeIndex.get(id) || []).filter(edge => edge.target === id && edge.properties?.evidence_ids?.length);
    for (const edge of incoming.slice(0, 8)) {
      const source = snapshot.nodeIndex.get(edge.source);
      const card = element('article');
      if (source) addLink(card, source.properties?.url, displayName(source));
      for (const evidenceId of edge.properties.evidence_ids.slice(0, 4)) {
        const evidence = snapshot.evidenceIndex.get(evidenceId)?.properties;
        if (!evidence) continue;
        card.append(element(evidence.passage ? 'blockquote' : 'p', evidence.passage || evidence.summary || 'Evidence text unavailable', 'excerpt'));
        if (evidence.location) card.append(element('p', evidence.location));
      }
      panel.append(card);
    }
  }
  network?.nodes().unselect();
  if (selected) network?.getElementById(selected).select();
  for (const button of byId('records').children) {
    button.setAttribute('aria-pressed', String(button.dataset.id === selected));
  }
}

function render() {
  const term = byId('query').value.trim().toLowerCase();
  const types = Array.from(document.querySelectorAll('input[name="kind"]:checked'), input => input.value);
  const matches = snapshot.nodes.filter(node => types.includes(node.type) && (
    !term || [node.label, node.id, node.properties?.condition, node.properties?.organism]
      .some(value => String(value || '').toLowerCase().includes(term))
  ));
  const rows = types.flatMap(type => matches.filter(node => node.type === type).slice(0, perTypeLimit));
  const ids = new Set(rows.map(node => node.id));
  const edges = snapshot.edges.filter(edge => ids.has(edge.source) && ids.has(edge.target));
  const columns = ['Protein', 'Idea', 'Source'].map(type => rows.filter(node => node.type === type)).filter(column => column.length);
  const compact = rows.length <= 18;
  const elements = columns.flatMap((column, x) => column.map((node, y) => ({
    data: {id: node.id, label: node.properties?.map_label || displayName(node)},
    position: {x: x * 178, y: (y - (column.length - 1) / 2) * 65},
    classes: classes[node.type]
  }))).concat(edges.map(edge => ({data: {id: edge.id, source: edge.source, target: edge.target}})));

  network?.destroy();
  network = cytoscape({
    container: byId('graph'), elements, minZoom: 0.12, maxZoom: 2,
    layout: compact ? {name: 'preset', padding: 42} : {name: 'cose', animate: false, randomize: true, padding: 38, nodeRepulsion: 7800, idealEdgeLength: 115},
    style: [
      {selector: 'node', style: {label: 'data(label)', 'background-color': '#17695f', color: '#142d29', width: 29,
        height: 29, 'font-size': 11, 'font-weight': 600, 'text-wrap': 'ellipsis', 'text-max-width': 142,
        'text-background-opacity': 0.94, 'text-background-color': '#f8faf7', 'text-background-padding': '3px',
        'text-valign': 'bottom', 'text-margin-y': 7}},
      {selector: '.source', style: {shape: 'round-rectangle', 'background-color': '#2361a2', width: 24, height: 24}},
      {selector: '.idea', style: {shape: 'diamond', 'background-color': '#ac5c1b', width: 23, height: 23}},
      {selector: ':selected', style: {'border-width': 3, 'border-color': '#181e1b'}},
      {selector: 'edge', style: {width: 1.6, 'line-color': '#a1b3a8', 'curve-style': 'bezier'}}
    ]
  });
  if (network.zoom() > 1.25) network.zoom({level: 1.25, renderedPosition: {x: network.width() / 2, y: network.height() / 2}});
  network.on('tap', 'node', event => inspect(event.target.id()));
  network.on('tap', event => { if (event.target === network) inspect(undefined); });
  const list = byId('records');
  list.replaceChildren(...rows.map(node => {
    const button = element('button', '', 'record');
    button.type = 'button';
    button.dataset.id = node.id;
    button.append(element('span', '', `dot ${classes[node.type]}`), element('span', displayName(node)));
    button.addEventListener('click', () => inspect(node.id));
    return button;
  }));
  byId('visible').textContent = rows.length ? `Showing ${rows.length} of ${matches.length} matching records` : 'No matching records';
  inspect(ids.has(selected) ? selected : undefined);
}

function useSnapshot(data) {
  if (!data || !Array.isArray(data.nodes) || !Array.isArray(data.edges)) throw new Error('Expected a GraphRAG graph.json file');
  const nodes = data.nodes.filter(node => node && typeof node.id === 'string' && typeof node.label === 'string' && kindName[node.type]);
  const nodeIndex = new Map(nodes.map(node => [node.id, node]));
  const edges = data.edges.filter(edge => edge && typeof edge.id === 'string' && nodeIndex.has(edge.source) && nodeIndex.has(edge.target));
  const edgeIndex = new Map();
  for (const edge of edges) {
    if (!edgeIndex.has(edge.target)) edgeIndex.set(edge.target, []);
    edgeIndex.get(edge.target).push(edge);
  }
  snapshot = {nodes, nodeIndex, edges, edgeIndex, evidenceIndex: new Map((data.evidence || []).map(row => [row.id, row]))};
  const manifest = data.manifest || {};
  byId('title').textContent = manifest.target?.label || 'Evidence graph';
  byId('scope').textContent = [manifest.scope, manifest.incomplete_extraction ? 'Partial snapshot' : ''].filter(Boolean).join(' · ');
  byId('organism').textContent = manifest.target?.organism || '';
  for (const [kind, field] of [['Protein', 'proteins'], ['Source', 'sources'], ['Idea', 'claims']]) {
    byId(field).textContent = nodes.filter(node => node.type === kind).length.toLocaleString();
  }
  byId('status').textContent = '';
  selected = nodes.find(node => node.type === 'Idea')?.id;
  render();
}

async function reload() {
  try {
    const response = await fetch('/graph.json', {cache: 'no-store'});
    if (!response.ok) throw new Error('Graph file is unavailable');
    useSnapshot(await response.json());
  } catch (error) {
    byId('status').textContent = error.message;
  }
}

byId('reload').addEventListener('click', reload);
byId('fit').addEventListener('click', () => network?.fit(undefined, 38));
byId('query').addEventListener('input', () => { if (snapshot) render(); });
for (const box of document.querySelectorAll('input[name="kind"]')) box.addEventListener('change', () => { if (snapshot) render(); });
byId('file').addEventListener('change', async event => {
  const file = event.target.files[0];
  if (!file) return;
  try {
    useSnapshot(JSON.parse(await file.text()));
  } catch (error) {
    byId('status').textContent = error.message;
  }
  event.target.value = '';
});
reload();
