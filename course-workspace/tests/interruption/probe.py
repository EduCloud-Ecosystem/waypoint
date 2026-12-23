"""Run inside a disposable learner. Exercise Jupyter over loopback, never the host."""
import json
import os
import sys
import time
import uuid
from contextlib import closing

import requests
import websocket


def execute(request, url, headers, code):
    if not url.startswith('http://127.0.0.1:8888/user/'):
        raise ValueError('loopback_required')
    kernel = request('api/kernels', 'POST', json={'name': 'python3'})['id']
    try:
        endpoint = url.replace('http://', 'ws://') + 'api/kernels/' + kernel + '/channels'
        session = uuid.uuid4().hex
        msg_id = uuid.uuid4().hex
        with closing(websocket.create_connection(endpoint + '?session_id=' + session,
                     header=headers, timeout=20, suppress_origin=True)) as ws:
            ws.send(json.dumps(dict(
                header=dict(msg_id=msg_id, username='synthetic', session=session,
                            msg_type='execute_request', version='5.3'),
                parent_header={}, metadata={}, channel='shell', buffers=[],
                content=dict(code=code, silent=False, store_history=True, user_expressions={},
                             allow_stdin=False, stop_on_error=True))))
            output = ''
            count = None
            for _ in range(80):
                reply = json.loads(ws.recv())
                if reply.get('parent_header', {}).get('msg_id') != msg_id:
                    continue
                content = reply['content']
                if reply['header']['msg_type'] == 'stream':
                    output += content['text']
                if reply['header']['msg_type'] == 'execute_reply':
                    assert content['status'] == 'ok'
                    count = content['execution_count']
                if count and output:
                    return count, output
            raise RuntimeError('missing_kernel_result')
    finally:
        request('api/kernels/' + kernel, 'DELETE')


def probe(user, action):
    if user not in ('alice', 'bob') or action not in ('save', 'read'):
        raise ValueError('invalid_fixture_request')
    prefix = 'http://127.0.0.1:8888/user/' + user + '/'
    http = requests.Session()
    http.trust_env = False
    headers = {'Authorization': 'token ' + os.environ['JUPYTERHUB_API_TOKEN']}

    def request(path, method='GET', **kwargs):
        response = http.request(method, prefix + path, headers=headers, allow_redirects=False, timeout=8, **kwargs)
        assert 200 <= response.status_code < 300
        return response.json() if response.content else None

    deadline = time.monotonic() + 45
    while True:
        try:
            started = request('api/status')['started']
            break
        except requests.ConnectionError:
            if time.monotonic() > deadline:
                raise TimeoutError('notebook_not_ready') from None
            time.sleep(.4)
    # Separate session so authenticated cookies cannot satisfy the negative control.
    with requests.Session() as anonymous:
        anonymous.trust_env = False
        denied = anonymous.get(prefix + 'api/contents', allow_redirects=False, timeout=5)
        assert denied.status_code in (302, 401, 403)
    path = 'api/contents/recovery.ipynb'
    code, expected = {'alice': ('print(sum([12, 14, 16]))', '42'),
                      'bob': ('print(sum([3, 5, 7]))', '15')}[user]
    if action == 'save':
        count, output = execute(request, prefix, headers, code)
        assert output.strip() == expected
        cell = dict(cell_type='code', id='recovery', metadata={}, source=code, execution_count=count,
                    outputs=[dict(output_type='stream', name='stdout', text=output)])
        notebook = dict(nbformat=4, nbformat_minor=5, metadata={}, cells=[cell])
        request(path, 'PUT', json=dict(type='notebook', format='json', content=notebook))
    cell = request(path)['content']['cells'][0]
    assert cell['source'] == code and cell['outputs'][0]['text'].strip() == expected
    print(json.dumps({'started': started, 'answer': expected}))


if __name__ == '__main__':
    if not __debug__:
        raise SystemExit(1)
    try:
        probe(*sys.argv[1:])
    except Exception as error:
        # Return only the failing probe line. No connection details or credentials.
        tb = error.__traceback__
        line = 1
        while tb:
            if tb.tb_frame.f_code.co_filename == '<string>':
                line = tb.tb_lineno
            tb = tb.tb_next
        raise SystemExit(line) from None
