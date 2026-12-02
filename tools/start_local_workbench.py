"""Start the workbench and its local AI engine. Bind both services to this Mac only."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import webbrowser

import httpx
import psutil
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import updater  # noqa: E402


def get(url):
    try:
        response = httpx.get(url, timeout=2, trust_env=False)
        if response.status_code == 200:
            return response.json()
    except (httpx.HTTPError, ValueError):
        pass
    return None


def stop_existing_workbench(folder: Path, port: int = 8765):
    """Stop the managed local workbench process on `port` so newly pulled code takes effect."""
    targets = []
    meta_file = folder / 'local-services.json'
    recorded_pid = None
    if meta_file.is_file():
        try:
            recorded_pid = int((json.loads(meta_file.read_text(encoding='utf-8')).get('workbench') or {}).get('pid') or 0)
        except Exception:
            recorded_pid = None

    for proc in psutil.process_iter(['pid', 'cmdline', 'cwd']):
        try:
            pid = proc.info['pid']
            if pid == os.getpid():
                continue
            cmd = ' '.join(proc.info.get('cmdline') or [])
            if ('uvicorn' in cmd and 'app:app' in cmd and str(port) in cmd) or (recorded_pid and pid == recorded_pid and 'uvicorn' in cmd):
                targets.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    for proc in targets:
        try:
            proc.send_signal(signal.SIGTERM)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if get(f'http://127.0.0.1:{port}/api/setup') is None:
            return True
        time.sleep(0.2)
    return False


def start_service(folder, name, python, application, port, health_path, matches):
    url = f'http://127.0.0.1:{port}'
    health = get(url + health_path)
    if health is not None:
        if not isinstance(health, dict) or not matches(health):
            raise RuntimeError(f'端口 {port} 已由其他服务使用')
        return {'url': url, 'status': 'running'}
    if not python.is_file():
        raise RuntimeError(f'缺少 {python.relative_to(ROOT)}，请按 README 安装运行环境')
    log_path = folder / f'{name}-service.log'
    with log_path.open('ab') as log:
        process = subprocess.Popen([str(python), '-m', 'uvicorn', application,
            '--host', '127.0.0.1', '--port', str(port), '--workers', '1', '--no-proxy-headers'],
            cwd=ROOT, env=os.environ.copy(), stdout=log, stderr=log, start_new_session=os.name != 'nt')
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f'{name} 启动失败，请查看 {log_path.name}')
        health = get(url + health_path)
        if isinstance(health, dict) and matches(health):
            return {'url': url, 'status': 'running', 'pid': process.pid}
        time.sleep(.3)
    raise RuntimeError(f'{name} 启动超时，请查看 {log_path.name}')


def restart_workbench_only():
    load_dotenv(ROOT / '.dm.env', override=True)
    time.sleep(0.9)
    folder = ROOT / '.dm-data'
    folder.mkdir(exist_ok=True)
    interpreter = Path('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    stop_existing_workbench(folder, 8765)
    wb = start_service(
        folder, 'workbench', ROOT / '.venv' / interpreter,
        'app:app', 8765, '/api/setup', lambda health: 'project_id' in health and 'complete' in health
    )
    meta_file = folder / 'local-services.json'
    existing = {}
    if meta_file.is_file():
        try:
            existing = json.loads(meta_file.read_text(encoding='utf-8'))
        except Exception:
            existing = {}
    existing['workbench'] = wb
    meta_file.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding='utf-8')
    return existing


def start():
    load_dotenv(ROOT / '.dm.env', override=True)
    folder = ROOT / '.dm-data'
    folder.mkdir(exist_ok=True)
    interpreter = Path('Scripts/python.exe' if os.name == 'nt' else 'bin/python')

    update_receipt = updater.startup_auto_update(ROOT, folder)
    if update_receipt.get('updated') and get('http://127.0.0.1:8765/api/setup') is not None:
        stop_existing_workbench(folder, 8765)

    receipt = {'workbench': start_service(folder, 'workbench', ROOT / '.venv' / interpreter,
        'app:app', 8765, '/api/setup', lambda health: 'project_id' in health and 'complete' in health)}
    if update_receipt.get('updated'):
        receipt['updated_commit'] = update_receipt.get('commit')
    try:
        receipt['engine'] = start_service(folder, 'engine', ROOT / '.venv-local-ai' / interpreter,
            'local_ai:app', 8770, '/health', lambda health: health.get('service') == 'dm-local-ai')
    except (RuntimeError, OSError) as exc:
        receipt['engine'] = {'status': 'unavailable', 'detail': str(exc)}
        print(f'工作台已就绪，可先导入文字素材。本机 AI 引擎暂不可用：{exc}', file=sys.stderr)
    (folder / 'local-services.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2))
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return receipt


if __name__ == '__main__':
    if '--restart-workbench' in sys.argv[1:]:
        restart_workbench_only()
    else:
        receipt = start()
        webbrowser.open(receipt['workbench']['url'])
