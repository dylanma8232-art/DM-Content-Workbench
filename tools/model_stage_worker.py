"""Run a model or an asynchronous HTTPS agent as a local workbench stage worker."""

import argparse
from contextlib import ExitStack
import getpass
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
from fastapi import HTTPException

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stage_bots import validated


class WorkerError(Exception):
    """Operator-facing error with no credentials, stage data or upstream body."""


class JobFailed(WorkerError):
    """The workbench has acknowledged this job's terminal failure."""


class ResumeLater(WorkerError):
    """Keep the remote job pending for the next workbench lease."""


class ResponseError(WorkerError):
    def __init__(self, label, status):
        self.status = status
        super().__init__(f'{label} returned HTTP {status}.')


def base_url(value, *, local=False):
    try:
        parts = urlsplit(value)
        hostname = parts.hostname or ''
        parts.port
        try:
            loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            loopback = hostname == 'localhost'
        if (not hostname or parts.username is not None or parts.password is not None
                or parts.query or parts.fragment or any(char.isspace() for char in value)
                or chr(92) in value or parts.scheme not in ('http', 'https')
                or (local or parts.scheme == 'http') and not loopback):
            raise ValueError
    except ValueError:
        raise WorkerError('Use a loopback workbench URL and HTTPS for remote models. '
                          'Remove URL credentials, query strings and fragments.') from None
    return value.rstrip('/')


def segment(value):
    if not isinstance(value, str) or not value or value in ('.', '..') or '/' in value or chr(92) in value:
        raise WorkerError('Invalid project or job identifier.')
    return quote(value, safe='')


def post(client, url, token, body, label, *, allow_empty=False):
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    try:
        response = client.post(url, headers=headers, json=body, follow_redirects=False)
    except httpx.TimeoutException:
        if label == 'Model':
            raise ModelTimeout('Model request timed out.') from None
        raise WorkerError(f'{label} request failed (timeout).') from None
    except (httpx.HTTPError, UnicodeError) as error:
        raise WorkerError(f'{label} request failed ({type(error).__name__}).') from None
    if allow_empty and response.status_code == 204:
        return None
    if not response.is_success:
        raise ResponseError(label, response.status_code)
    try:
        data = response.json()
        if isinstance(data, dict):
            return data
    except (ValueError, UnicodeError):
        pass
    raise WorkerError(f'{label} returned an invalid JSON object.')


class ModelTimeout(WorkerError):
    pass


def model_result(client, url, token, model, payload):
    instruction = payload.get('instruction')
    messages = payload.get('messages')
    if (not isinstance(instruction, str) or not isinstance(messages, list) or not messages
            or not isinstance(payload.get('input'), dict) or not isinstance(payload.get('output_schema'), dict)
            or any(not isinstance(msg, dict) or msg.get('role') != 'user'
                   or not isinstance(msg.get('content'), str) for msg in messages)):
        raise WorkerError('Invalid stage instructions or source messages.')
    request = {'model': model, 'messages': [{'role': 'system', 'content': instruction},
               *[{'role': msg['role'], 'content': msg['content']} for msg in messages]]}
    for key in ('temperature', 'max_tokens'):
        if key in payload:
            value = payload[key]
            if ((key == 'temperature' and (type(value) not in (float, int) or not 0 <= value <= 2))
                    or (key == 'max_tokens' and (type(value) is not int or value < 1))):
                raise WorkerError('Invalid model generation options.')
            request[key] = value
    reply = post(client, url + '/chat/completions', token, request, 'Model')
    try:
        choice = reply['choices'][0]
        content = choice['message']['content']
        if not isinstance(content, str) or not content.strip():
            raise ValueError
        content.encode('utf-8')
        result = {'content': content}
        if choice.get('finish_reason') is not None:
            if choice['finish_reason'] != 'stop':
                raise ValueError
            result['finish_reason'] = 'stop'
        if reply.get('usage') is not None:
            usage = reply['usage']
            if not isinstance(usage, dict):
                raise ValueError
            counts = {key: usage[key] for key in ('prompt_tokens', 'completion_tokens', 'total_tokens') if key in usage}
            if any(type(value) is not int or value < 0 for value in counts.values()):
                raise ValueError
            if counts:
                result['usage'] = counts
        return result
    except (KeyError, IndexError, TypeError, ValueError):
        raise WorkerError('Model response has invalid or incomplete stage content.') from None


def lease_seconds(timestamp):
    try:
        expiry = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
        seconds = (expiry - datetime.now(timezone.utc)).total_seconds()
        if seconds > 0:
            return seconds
    except (AttributeError, ValueError, TypeError, OverflowError):
        pass
    raise WorkerError('Invalid or expired workbench lease.')


def renew_lease(client, url, token, lease_id, seconds, stop, errors):
    try:
        while not stop.wait(min(15, seconds / 3)):
            receipt = post(client, url + '/renew', token, {'lease_id': lease_id}, 'Renew')
            seconds = lease_seconds(receipt.get('lease_expires_at'))
    except WorkerError as error:
        errors.append(error)


def collect(path):
    if path is None:
        raise WorkerError('Collection requires --records with actual source records.')
    try:
        records = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(records, list) or not records
                or any(not isinstance(record, dict) or not record for record in records)):
            raise ValueError
    except (ValueError, OSError):
        raise WorkerError('Records must be a readable UTF-8 JSON array of actual records.') from None
    return {'content': json.dumps({'materials': records}, ensure_ascii=False)}


def validate_result(stage, content, inputs):
    try:
        validated(stage, content, inputs)
    except (HTTPException, ValueError, KeyError, TypeError):
        raise WorkerError('Stage output violates its JSON format or source references.') from None


def agent_endpoint(value):
    url = base_url(value)
    if urlsplit(url).scheme != 'https':
        raise WorkerError('The asynchronous agent requires an HTTPS endpoint.')
    return url


def async_result(client, journal, args, job, request_id, remote_id, lease_errors):
    endpoint = agent_endpoint(args.agent_base) + '/jobs'
    headers = {'Authorization':'Bearer '+args.agent_token}
    failures = 0
    while True:
        if lease_errors:
            raise ResumeLater('Lease renewal interrupted. Resume with the next lease.')
        try:
            if remote_id is None:
                body = dict(request_id=request_id,stage_id=job['stage_id'],payload=job['payload'])
                response = client.post(endpoint, json=body, headers={**headers,'Idempotency-Key':request_id},follow_redirects=False)
            else:
                response = client.get(endpoint+'/'+remote_id,headers=headers,follow_redirects=False)
        except httpx.RequestError:
            response = None
        if response is None or response.status_code in (408,429) or response.status_code>=500:
            failures += 1
            if failures >= 3:
                raise ResumeLater('Agent temporarily unavailable. Resume this job with the same journal.')
            time.sleep(args.poll_seconds * failures)
            continue
        if response.status_code not in (200,201,202):
            raise WorkerError(f'Agent returned HTTP {response.status_code}. Redirects are not followed.')
        failures = 0
        try:
            reply = response.json()
        except ValueError:
            raise WorkerError('Agent returned invalid JSON.') from None
        if not isinstance(reply,dict) or reply.get('request_id')!=request_id:
            raise WorkerError('Agent receipt does not match the request ID.')
        ident = reply.get('job_id')
        if not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',ident) or remote_id and ident!=remote_id:
            raise WorkerError('Agent returned an invalid or mismatched job ID.')
        if remote_id is None:
            with journal:
                journal.execute('UPDATE async_agents SET remote_id=? WHERE id=?',(ident,request_id))
            remote_id = ident
        status = reply.get('status')
        if status=='succeeded' and isinstance(reply.get('result'),dict):
            return {'content':json.dumps(reply['result'],ensure_ascii=False)}
        if status=='failed':
            raise WorkerError('Remote agent reported failure.')
        if status not in ('queued','running'):
            raise WorkerError('Agent returned an invalid job status or missing result.')
        time.sleep(args.poll_seconds)


def process_job(client, journal, args, prefix, job, *, agent_client=None):
    job_url = prefix + '/jobs/' + segment(job.get('job_id'))
    lease_id = job.get('lease_id')
    seconds = lease_seconds(job.get('lease_expires_at'))
    if not isinstance(lease_id, str) or not lease_id:
        raise WorkerError('Invalid workbench lease identifier.')
    digest = hashlib.sha256(job_url.encode()).hexdigest()
    agent = getattr(args,'agent_base',None)
    with journal:
        journal.execute('CREATE TABLE IF NOT EXISTS async_agents(id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, remote_id TEXT)')
        claimed = journal.execute('INSERT OR IGNORE INTO attempts(id) VALUES (?)', (digest,)).rowcount
        if agent and claimed:
            journal.execute('INSERT INTO async_agents(id,endpoint) VALUES(?,?)',(digest,agent_endpoint(agent)))
        record = journal.execute('SELECT endpoint,remote_id FROM async_agents WHERE id=?',(digest,)).fetchone()
        saved, = journal.execute('SELECT terminal FROM attempts WHERE id=?',(digest,)).fetchone()
    if saved is None and record and (not agent or record[0]!=agent_endpoint(agent)):
        raise ResumeLater('Resume with the original async agent endpoint and journal.')
    if claimed or (record and saved is None):
        stop = threading.Event()
        errors = []
        heartbeat = threading.Thread(target=renew_lease, daemon=True, args=(
            client, job_url, args.worker_token, lease_id, seconds, stop, errors))
        heartbeat.start()
        try:
            stage = job.get('stage_id')
            if record:
                if agent_client is None:
                    raise ResumeLater('Async agent requires its own HTTPS client.')
                result = async_result(agent_client,journal,args,job,digest,record[1],errors)
            elif stage == 'collection':
                result = collect(args.records)
            elif stage in ('cleaning', 'analysis', 'topic') and isinstance(job.get('payload'), dict):
                result = model_result(client, args.model_base, args.api_key, args.model, job['payload'])
            else:
                raise WorkerError('Unsupported stage or malformed payload.')
            validate_result(stage, result['content'], job.get('payload', {}).get('input', {}))
            terminal = {'status': 'succeeded', 'result': result}
        except ResumeLater:
            raise
        except WorkerError as error:
            code = 'provider_timeout' if isinstance(error, ModelTimeout) else 'adapter_error'
            terminal = {'status': 'failed', 'error': {'code': code, 'message': str(error)}}
        finally:
            stop.set()
            heartbeat.join()
        with journal:
            journal.execute('UPDATE attempts SET terminal=? WHERE id=?', (json.dumps(terminal), digest))
        if errors:
            raise errors[0]
    else:
        if saved is None:
            terminal = {'status':'failed','error':{'code':'unconfirmed_call',
                        'message':'A prior model attempt is unresolved. Check the provider receipt before retrying.'}}
        else:
            terminal = json.loads(saved)
    try:
        receipt = post(client, job_url + '/finish', args.worker_token, {'lease_id': lease_id, **terminal}, 'Finish')
    except ResponseError as error:
        if error.status != 422 or terminal['status'] != 'succeeded':
            raise
        terminal = {'status': 'failed', 'error': {'code': 'invalid_result', 'message': 'Workbench rejected stage output.'}}
        with journal:
            journal.execute('UPDATE attempts SET terminal=? WHERE id=?', (json.dumps(terminal), digest))
        receipt = post(client, job_url + '/finish', args.worker_token, {'lease_id': lease_id, **terminal}, 'Finish')
    if receipt.get('job_id') != job['job_id'] or receipt.get('status') != terminal['status']:
        raise WorkerError('Finish receipt does not match the job. Saved result retained.')
    if job.get('trial_id') and receipt.get('trial_id') != job['trial_id']:
        raise WorkerError('Finish receipt does not match the sample trial. Saved result retained.')
    if terminal['status'] == 'failed':
        raise JobFailed(terminal['error']['message'])


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, epilog=(
        'Example:\n  .venv/bin/python tools/model_stage_worker.py --workbench http://127.0.0.1:8765 '
        '--project 1 --model gpt-4o-mini '
        '--model-base https://api.openai.com/v1 --once\n\n'
        'Credentials: STAGE_BOT_TOKEN and OPENAI_API_KEY (prompted if unset).\n'
        'Leave the model key blank for an unauthenticated local endpoint.\n'
        'Collection: add --records collected.json with actual {title,body,url} records.'))
    parser.add_argument('--project', default=os.getenv('STAGE_BOT_PROJECT'), help='Project ID (STAGE_BOT_PROJECT)')
    parser.add_argument('--workbench', default=os.getenv('WORKBENCH_URL', 'http://127.0.0.1:8765'),
                        help='Local loopback workbench (WORKBENCH_URL, default http://127.0.0.1:8765)')
    parser.add_argument('--model-base', default=os.getenv('OPENAI_BASE_URL', 'https://api.openai.com/v1'),
                        help='OpenAI-compatible API base including /v1 (OPENAI_BASE_URL)')
    parser.add_argument('--model', default=os.getenv('OPENAI_MODEL'), help='Provider model ID (OPENAI_MODEL)')
    parser.add_argument('--agent-base', help='Generic asynchronous HTTPS agent base URL (uses AGENT_API_TOKEN)')
    parser.add_argument('--poll-seconds',type=int,choices=range(1,61),metavar='1..60',default=3)
    parser.add_argument('--once', action='store_true', help='Pull at most one job, then exit')
    parser.add_argument('--records', type=Path, help='Actual collected records as a UTF-8 JSON array')
    parser.add_argument('--journal', type=Path, default=Path(__file__).resolve().parents[1] / '.dm-data/model-worker.sqlite3',
                        help='Persistent local attempt journal. Reuse across restarts and workers for this project.')
    args = parser.parse_args(argv)
    if not args.project or not (args.agent_base or args.model):
        parser.error('--project and either --model or --agent-base are required')
    if args.agent_base and args.records:
        parser.error('--records is for the local file collector only')
    return args


def main(argv=None):
    args = arguments(argv)
    try:
        prefix = base_url(args.workbench, local=True) + '/api/projects/' + segment(args.project) + '/bots'
        if args.agent_base:
            args.agent_base = agent_endpoint(args.agent_base)
        else:
            args.model_base = base_url(args.model_base)
        args.worker_token = os.getenv('STAGE_BOT_TOKEN') or getpass.getpass('Workbench worker token: ')
        if not args.worker_token:
            raise WorkerError('A worker token is required.')
        if args.agent_base:
            args.agent_token = os.getenv('AGENT_API_TOKEN') or getpass.getpass('Remote agent API token: ')
            if not args.agent_token or args.agent_token==args.worker_token:
                raise WorkerError('Provide a separate remote agent credential.')
        else:
            args.api_key = os.getenv('OPENAI_API_KEY')
            if args.api_key is None:
                args.api_key = getpass.getpass('Model API key (blank for local model): ')
        args.journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        args.journal.touch(mode=0o600, exist_ok=True)
        journal = sqlite3.connect(args.journal)
        try:
            journal.execute('CREATE TABLE IF NOT EXISTS attempts (id TEXT PRIMARY KEY, terminal TEXT)')
            with ExitStack() as stack:
                client = stack.enter_context(httpx.Client(timeout=120,trust_env=False))
                agent_client = stack.enter_context(httpx.Client(timeout=120,trust_env=False)) if args.agent_base else None
                while True:
                    job = post(client, prefix + '/pull', args.worker_token, {}, 'Pull', allow_empty=True)
                    if job is not None:
                        try:
                            process_job(client, journal, args, prefix, job, agent_client=agent_client)
                        except ResumeLater as error:
                            if args.once:
                                raise
                            print(f'Stage awaiting recovery: {error}', file=sys.stderr, flush=True)
                            continue
                        except JobFailed as error:
                            if args.once:
                                raise
                            print(f'Stage failed: {error}', file=sys.stderr, flush=True)
                            continue
                        except ResponseError as error:
                            if args.once or error.status != 409:
                                raise
                            print('Stage lease or inputs changed. Pulling the next job.', file=sys.stderr, flush=True)
                            continue
                        print('Stage result accepted.', flush=True)
                    if args.once:
                        if job is None:
                            print('No pending job.')
                        return 0
                    if job is None:
                        time.sleep(3)
        finally:
            journal.close()
    except WorkerError as error:
        print(str(error), file=sys.stderr)
    except (sqlite3.Error, OSError, EOFError, ValueError):
        print('Check the worker configuration, credential input and writable journal.', file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1


if __name__ == '__main__':
    sys.exit(main())
