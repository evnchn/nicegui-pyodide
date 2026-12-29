"""Turn a stock NiceGUI script into static files that run it without a server: ``demo.py main.py out/``"""
import argparse
import json
import shutil
from pathlib import Path

from run import HERE, PACKAGE, bundle

PAGE = '''<!DOCTYPE html>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NiceGUI without a server</title>
<style>body { margin: 0; font-family: sans-serif } iframe { border: 0; width: 100vw; height: 100vh } p { margin: 2em }</style>
<p id="loading">Starting Python in your browser...</p>
<script type="module" src="engine.js"></script>
'''

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('main', type=Path)
parser.add_argument('out', type=Path)
parser.add_argument('--wheels', type=Path, required=True)
parser.add_argument('--pyodide', type=Path, required=True)
parser.add_argument('--packages', nargs='*', default=[])
args = parser.parse_args()

engine = args.out / '__engine'
engine.mkdir(parents=True)
(args.out / 'index.html').write_text('<!DOCTYPE html><meta http-equiv="refresh" content="0; url=__engine/">')
(engine / 'index.html').write_text(PAGE)
(engine / 'job').write_text(json.dumps({'design': 'server', 'main': args.main.read_text(), 'packages': args.packages}))
(engine / 'site.zip').write_bytes(bundle(args.wheels, None))
shutil.copy(PACKAGE / 'static/server/sw.js', args.out)
shutil.copy(HERE / 'engine.js', engine)
shutil.copytree(args.pyodide, engine / 'pyodide')
print(f'python -m http.server -d {args.out} 8080')
