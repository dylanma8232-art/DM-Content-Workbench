#!/bin/bash
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  command -v python3.12 >/dev/null || { echo '请先安装 Python 3.12'; exit 1; }
  python3.12 -m venv .venv
fi
if ! cmp -s requirements.txt .venv/installed-requirements.txt; then
  .venv/bin/python -m pip --version >/dev/null 2>&1 || .venv/bin/python -m ensurepip --upgrade
  .venv/bin/python -m pip install -r requirements.txt
  .venv/bin/python -c "from pathlib import Path; Path('.venv/installed-requirements.txt').write_bytes(Path('requirements.txt').read_bytes())"
fi
.venv/bin/python tools/start_local_workbench.py
