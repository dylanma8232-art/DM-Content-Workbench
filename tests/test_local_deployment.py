import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import start_local_workbench as launcher


class LocalDeploymentTests(unittest.TestCase):
    def test_probe_ignores_environment_proxy(self):
        url = 'http://127.0.0.1:8765/api/setup'
        with patch.object(launcher.httpx, 'get') as request:
            request.return_value.status_code = 200
            request.return_value.json.return_value = {'complete': True}
            self.assertEqual(launcher.get(url), {'complete': True})
            request.assert_called_once_with(url, timeout=2, trust_env=False)

    def test_native_server_uses_direct_loopback_connection(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(launcher, 'get', side_effect=[None, {'ready': True}]), patch.object(launcher.subprocess, 'Popen') as spawn:
            spawn.return_value.poll.return_value = None
            launcher.start_service(Path(temp), 'workbench', Path(launcher.sys.executable), 'app:app', 8765, '/health', lambda health: health['ready'])
            command = spawn.call_args.args[0]
            self.assertEqual(command[command.index('--host') + 1], '127.0.0.1')
            self.assertIn('--no-proxy-headers', command)

    def test_docker_entrypoint_preserves_direct_peer(self):
        dockerfile = (launcher.ROOT / 'Dockerfile').read_text(encoding='utf-8')
        command = next(line[4:] for line in dockerfile.splitlines() if line.startswith('CMD '))
        self.assertIn('--no-proxy-headers', json.loads(command))

    def test_cloud_allowed_hosts_and_basic_auth_guard(self):
        import os
        from fastapi.testclient import TestClient
        import app as workbench_app

        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {'DM_DATA_DIR': temp}), TestClient(workbench_app.app) as client:
            # Unlisted domain is rejected by default
            self.assertEqual(client.get('/api/projects', headers={'host': 'cloud.example.com'}).status_code, 400)

            with patch.dict(os.environ, {'DM_ALLOWED_HOSTS': 'cloud.example.com', 'DM_BASIC_AUTH': 'creator:secret123'}):
                # Health endpoint remains reachable for container healthchecks
                self.assertEqual(client.get('/health', headers={'host': '127.0.0.1:8765'}).status_code, 200)
                # Domain accepted, but requires Basic Auth
                res_unauth = client.get('/api/projects', headers={'host': 'cloud.example.com'})
                self.assertEqual(res_unauth.status_code, 401)
                res_wrong = client.get('/api/projects', headers={'host': 'cloud.example.com'}, auth=('creator', 'wrong'))
                self.assertEqual(res_wrong.status_code, 401)
                res_ok = client.get('/api/projects', headers={'host': 'cloud.example.com'}, auth=('creator', 'secret123'))
                self.assertEqual(res_ok.status_code, 200)
