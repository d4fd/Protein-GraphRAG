"""Local setup and offline verification for Protein GraphRAG."""

import argparse
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

from .graph import Graph


ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / '.graphrag'
EXAMPLE = ROOT / 'examples' / 'hsp42.json'


def initialize():
    STATE.mkdir(exist_ok=True)
    brief = STATE / 'brief.json'
    try:
        with brief.open('x', encoding='utf-8') as stream:
            stream.write((ROOT / 'examples' / 'brief.template.json').read_text(encoding='utf-8'))
    except FileExistsError:
        pass
    print('Local brief ready at .graphrag/brief.json')
    print('Run python -m graphrag view to explore the offline Hsp42 example.')


def check():
    graph = Graph(EXAMPLE)
    if any(edge['source'] not in graph.nodes or edge['target'] not in graph.nodes for edge in graph.edges):
        raise ValueError('The example contains an unresolved edge')
    json.loads((ROOT / 'examples' / 'brief.template.json').read_text(encoding='utf-8'))
    return subprocess.call([sys.executable, '-m', 'unittest', 'discover', '-s', 'graphrag', '-t', '.'], cwd=ROOT)


class ViewerHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, files, **kwargs):
        self.files = files
        super().__init__(*args, **kwargs)

    def do_GET(self):
        if self.headers.get('Host') != f'127.0.0.1:{self.server.server_port}':
            self.send_error(403)
            return
        item = self.files.get(urlsplit(self.path).path)
        if item is None:
            self.send_error(404)
            return
        path, mime = item
        try:
            data = path.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)


def view(port, graph):
    folder = ROOT / 'viewer'
    files = {
        '/': (folder / 'index.html', 'text/html; charset=utf-8'),
        '/styles.css': (folder / 'styles.css', 'text/css; charset=utf-8'),
        '/viewer.js': (folder / 'viewer.js', 'text/javascript; charset=utf-8'),
        '/vendor/cytoscape.min.js': (folder / 'vendor' / 'cytoscape.min.js', 'text/javascript'),
        '/graph.json': (graph or EXAMPLE, 'application/json'),
    }
    if graph is not None:
        Graph(graph)
    handler = partial(ViewerHandler, files=files)
    with ThreadingHTTPServer(('127.0.0.1', port), handler) as server:
        print(f'Open http://127.0.0.1:{server.server_port}/', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('init', help='Create a local brief without replacing an existing one')
    commands.add_parser('check', help='Run the offline tests')
    browser = commands.add_parser('view', help='Serve the local graph viewer')
    browser.add_argument('--graph', type=Path, help='Show an existing build snapshot instead of the example')
    browser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    if sys.version_info < (3, 12):
        parser.error('Python 3.12 or newer is required')
    if args.command == 'init':
        initialize()
    elif args.command == 'check':
        return check()
    else:
        view(args.port, args.graph.resolve() if args.graph else None)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
