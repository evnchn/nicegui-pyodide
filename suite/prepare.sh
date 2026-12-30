#!/usr/bin/env bash
# Fetch what run.py and demo.py need into the given folder: NiceGUI's tests, all wheels and Pyodide.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$1/pyodide" "$1/wheels"
git clone -q --depth 1 -b v4.2.0 https://github.com/zauberzeug/nicegui "$1/nicegui"
# --platform any: wheels with a pure Python variant only; the compiled ones come with Pyodide
pip download -q --no-deps --only-binary :all: --python-version 3.14 --platform any -d "$1/wheels" -r "$here/wheels.txt"
python - "$1/pyodide" <<'PY'
import json, pathlib, sys, urllib.request
out = pathlib.Path(sys.argv[1])
url = 'https://cdn.jsdelivr.net/pyodide/v314.0.3/full/'
for name in ['pyodide-lock.json', 'pyodide.mjs', 'pyodide.asm.mjs', 'pyodide.asm.wasm', 'python_stdlib.zip']:
    urllib.request.urlretrieve(url + name, out / name)
packages = json.loads((out / 'pyodide-lock.json').read_text())['packages']
for name in ['pydantic-core', 'orjson', 'multidict', 'markupsafe', 'typing-extensions']:  # what NiceGUI itself needs
    urllib.request.urlretrieve(url + packages[name]['file_name'], out / packages[name]['file_name'])
PY
