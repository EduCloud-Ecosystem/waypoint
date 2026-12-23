"""Two-user synthetic identity endpoint for an internal fixture network only."""
import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FixtureHub(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('X-JupyterHub-Version', '6.0.1')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip('/') == '/hub/api':
            return self.reply(200, {'version': '6.0.1'})
        for user in ('alice', 'bob'):
            if hmac.compare_digest(self.headers.get('Authorization', ''), 'token ' + os.environ[user.upper()]):
                if self.path.split('?')[0] == '/hub/api/user':
                    return self.reply(200, dict(name=user, kind='user', admin=False, groups=[],
                        scopes=['access:servers!server=' + user + '/']))
                if self.path == '/hub/api/users/' + user + '/activity':
                    return self.reply(200, {})
        self.reply(403, {})

    do_POST = do_GET


if __name__ == '__main__' and os.environ.get('WAYPOINT_FIXTURE') == 'internal-interruption':
    ThreadingHTTPServer(('0.0.0.0', 8081), FixtureHub).serve_forever()
