"""Exercise both Waypoint watchdogs on disposable, local Jupyter servers."""
import argparse
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parent / 'tests' / 'interruption'
sys.path.insert(0, str(HERE.parent))
from runtime_authority import Authority, DockerBackend, RuntimeDispatcher, VERSION, bootstrap
from worker_runtime import WorkerJournal, WorkerRuntime, worker_binding

WORKER, COURSE = 'worker-one', 'course-main'
INSTANCE, KIND = 'educloud.workspace.instance', 'educloud.workspace.kind'
USERS = ('alice', 'bob')


def key(user):
    return hashlib.sha256(user.encode()).hexdigest()[:24]


def client(socket):
    import docker
    return docker.DockerClient(base_url=socket, timeout=15)


def call(dispatcher, operation, payload, role='hub'):
    principal = dict(role=role, worker_id=WORKER, course_id=COURSE,
                     cert_sha256='e' * 64, authorize=lambda: None)
    return dispatcher.dispatch(principal, operation, COURSE, payload)


def heartbeat(dispatcher):
    identity = dispatcher.backend.guardian_identity(WORKER)
    assert call(dispatcher, 'guardian.observe', identity, 'guardian')['authorized']


def spawn(dispatcher, user, token):
    heartbeat(dispatcher)
    hub = dispatcher.backend.course(WORKER, COURSE)['hub_container']
    api = 'http://' + hub + ':8081/hub/api'
    prefix = '/user/' + user + '/'
    env = dict(JUPYTERHUB_USER=user, JUPYTERHUB_API_TOKEN=token, JUPYTERHUB_API_URL=api,
               JUPYTERHUB_CLIENT_ID='jupyterhub-user-' + user, JUPYTERHUB_BASE_URL='/',
               JUPYTERHUB_SERVICE_PREFIX=prefix, JUPYTERHUB_SERVICE_URL='http://0.0.0.0:8888' + prefix,
               JUPYTERHUB_ACTIVITY_URL=api + '/users/' + user + '/activity',
               JUPYTERHUB_OAUTH_CALLBACK_URL=prefix + 'oauth_callback',
               JUPYTERHUB_OAUTH_ACCESS_SCOPES=json.dumps(['access:servers!server=' + user + '/']))
    return call(dispatcher, 'hub.spawn', dict(subject=user, expected_epoch=1, environment=env))['server_id']


def provision(pipe, phase, socket, config, directory, token):
    """A fresh interpreter opens the real ledger. Block only AFTER Docker replies."""
    try:
        backend = DockerBackend(config, client(socket))
        authority = Authority.open(directory, config['authority_id'], backend)
        dispatcher = RuntimeDispatcher(authority, backend, lambda *_: None)
        api = backend.client.api
        operation = 'create_container' if phase == 'create' else 'start'
        original = getattr(api, operation)

        def hold(*args, **kwargs):
            reply = original(*args, **kwargs)
            pipe.send(reply['Id'] if phase == 'create' else args[0])
            pipe.poll(60)
            raise RuntimeError('interruption_not_delivered')

        with patch.object(api, operation, hold):
            spawn(dispatcher, 'alice', token)
    except Exception:
        # No Docker exception bodies or tokens in public logs.
        raise SystemExit(1) from None


def inventory(socket, instance):
    """Independent all-state CLI scan, including created and exited containers."""
    def rows(*args, template):
        result = subprocess.run(['docker', '--host', socket, *args, '--filter', 'name=' + instance,
                                 '--format', template], capture_output=True, text=True, check=True, timeout=15)
        return result.stdout.splitlines()
    containers = {}
    for line in rows('ps', '-a', '--no-trunc', template='{{.Names}} {{.ID}} {{.State}}'):
        name, identity, state = line.split()
        containers[name] = (identity, state)
    networks = dict(line.split() for line in rows('network', 'ls', '--no-trunc', template='{{.Name}} {{.ID}}'))
    volumes = set(rows('volume', 'ls', template='{{.Name}}'))
    return containers, networks, volumes


class Trial:
    def __init__(self, socket, image, root, report):
        self.socket, self.image, self.root, self.report = socket, image, root, report
        self.docker = client(socket)
        self.instance = 'wp-cut-' + secrets.token_hex(10)
        self.tokens = {user: secrets.token_hex(32) for user in USERS}
        self.homes = {user: root / 'homes' / (self.instance + '-home-' + key(user)) for user in USERS}
        self.controls = {}
        self.saved = {}
        self.networks = {}

    def control(self, role, command, labels, **options):
        name = self.instance + '-' + role
        item = self.docker.containers.create(self.image, name=name, command=command, labels=labels,
            user='1000:1000', read_only=True, cap_drop=['ALL'], security_opt=['no-new-privileges:true'],
            mem_limit='96m', pids_limit=64, **options)
        self.controls[name] = item.id
        item.reload()
        if item.attrs['HostConfig'].get('PortBindings') or item.attrs['HostConfig'].get('PublishAllPorts'):
            raise RuntimeError('published_control_port')
        item.start()

    def setup(self):
        net = self.docker.networks.create(self.instance + '-control', internal=True,
                                          labels={INSTANCE: self.instance})
        net.reload()
        if net.attrs.get('Internal') is not True:
            raise RuntimeError('network_not_internal')
        self.control('hub', ['python', '-c', (FIXTURES/'hub.py').read_text()],
                     {INSTANCE: self.instance, KIND: 'hub'}, network=net.name,
                     environment=dict(WAYPOINT_FIXTURE='internal-interruption',
                                      ALICE=self.tokens['alice'], BOB=self.tokens['bob']))
        for path in self.homes.values():
            (path/'work').mkdir(parents=True)
            if sys.platform == 'linux':
                for target in (path, path/'work'):
                    os.chown(target, 1000, 1000)
            self.docker.volumes.create(name=path.name, labels={INSTANCE: self.instance, KIND: 'home'},
                driver_opts=dict(type='none', o='bind', device=str(path)))
        for file in ('snapshot', 'runtime'):
            (self.root/file).write_text('synthetic')
        info = self.docker.info()
        cpu = 1 if info['NCPU'] >= 4 else .25
        profile = dict(active_limit=2, learner_memory_mb=1024, learner_cpu=cpu, memory_mb=3072, cpu=1+2*cpu)
        self.report['learner_cpu'] = cpu
        worker = dict(worker_id=WORKER, provider_id='local-test', boot_id='1'*32, policy_sha256='a'*64,
                      memory_budget_mb=3072, cpu_budget=profile["cpu"], capacity_memory_mb=info['MemTotal']//1024**2,
                      capacity_cpu=info['NCPU'])
        course = dict(instance=self.instance, image_id=self.image, profile=profile, subjects=list(USERS),
            hub_container=self.instance + '-hub', home_root=str(self.root/'homes'),
            snapshot_path=str(self.root/'snapshot'), runtime_path=str(self.root/'runtime'),
            logical_identity=dict(origin='https://course.test', dns_subtree='course.test',
                                  issuer='https://identity.test/realms/test', client_id=COURSE))
        guardian = dict(container_name=self.instance + '-guardian', image_id=self.image, heartbeat_seconds=10)
        config = dict(version=VERSION, authority_id='0'*32, daemon_id=info['ID'],
            backend_directory=str(self.root/'backend'), workers={WORKER: worker}, courses={WORKER: {COURSE: course}},
            guardians={WORKER: guardian}, host_reserve_cpu=.5, host_reserve_mb=1024)
        self.authority, self.backend, self.config = bootstrap(config, self.root/'authority', self.docker)
        self.control('guardian', ['sleep','600'], {'educloud.runtime.authority': self.authority.authority_id,
            'educloud.runtime.worker': WORKER, 'educloud.runtime.kind': 'guardian'}, network_mode='none')
        self.authority.register_worker(WORKER)
        self.authority.register_course(COURSE, WORKER)
        self.dispatcher = RuntimeDispatcher(self.authority, self.backend, lambda *_: None)
        self.monitor = self.dispatcher
        if self.report['supervisor'] == 'worker':
            journal = WorkerJournal.create(self.root/'journal', self.backend.authority_id, WORKER,
                                           [COURSE], worker_binding(self.backend, WORKER))
            self.monitor = WorkerRuntime(self.backend, journal, WORKER)

    def observe(self, phase, expected):
        rows, nets, homes = inventory(self.socket, self.instance)
        assert homes == {p.name for p in self.homes.values()}
        for name, cid in self.controls.items():
            assert rows.pop(name) == (cid, 'running')
        assert rows == {self.instance + '-learner-' + key(s): pair for s, pair in expected.items()}
        if self.networks:
            assert nets == self.networks
        if 'alice' in expected and not self.networks:
            assert set(nets) == {self.instance + '-control'} | {self.instance + '-user-' + key(s) for s in USERS}
            self.networks = nets
        actual = {item.id: self.backend.verified_container(item, WORKER, COURSE, check_policy=True)
                  for item in self.backend.containers(WORKER, COURSE)}
        assert actual == {cid: (s, 1) for s, (cid, _) in expected.items()}
        ledger = self.authority.inventory()
        assert ledger['pending_transfers'] == 0 and ledger['reservations'][WORKER]['count'] == 1
        with self.authority._connection() as conn:
            owner = self.authority._course(conn, COURSE)
        assert (owner['owner'], owner['epoch'], owner['pending']) == (WORKER, 1, None)
        if isinstance(self.monitor, WorkerRuntime):
            assert not self.monitor.failed.is_set()
            assert not self.monitor.journal.state(COURSE)['quarantined']
        self.report['observations'][phase] = sorted(state for _, state in expected.values())

    def notebook(self, user, cid, action='read'):
        heartbeat(self.dispatcher)
        command = ['docker', '--host', self.socket, 'exec', cid, 'python', '-c',
                   (FIXTURES/'probe.py').read_text(), user, action]
        deadline = time.monotonic() + 90
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                while True:
                    try:
                        output, _ = proc.communicate(timeout=2)
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= deadline:
                            raise TimeoutError('probe_deadline') from None
                        heartbeat(self.dispatcher)
            finally:
                if proc.poll() is None:
                    proc.kill()
            if proc.returncode:
                self.report['probe_exit'] = proc.returncode
                raise RuntimeError('notebook_probe_failed')
        reply = json.loads(output)
        assert reply['answer'] == {'alice':'42', 'bob':'15'}[user] and reply['started']
        digest = hashlib.sha256((self.homes[user]/'work/recovery.ipynb').read_bytes()).hexdigest()
        if action == 'save':
            self.saved[user] = digest
        assert self.saved[user] == digest
        heartbeat(self.dispatcher)
        return reply['started']

    def interrupt(self, phase):
        ctx = multiprocessing.get_context('spawn')
        parent, child = ctx.Pipe()
        process = ctx.Process(target=provision, args=(child, phase, self.socket, self.config,
                                                     self.root/'authority', self.tokens['alice']))
        process.start()
        child.close()
        try:
            assert parent.poll(45)
            cid = parent.recv()
            self.monitor.supervision_tick()
            endpoint = COURSE if isinstance(self.monitor, WorkerRuntime) else (WORKER, COURSE)
            assert set(self.monitor.busy_since) == {endpoint}
            rows, _, _ = inventory(self.socket, self.instance)
            assert rows[self.instance + '-learner-' + key('alice')][0] == cid
        finally:
            if process.is_alive():
                process.kill()
            process.join(10)
            parent.close()
        assert process.exitcode == -signal.SIGKILL
        return cid

    def stop(self, user, cid):
        assert call(self.dispatcher, 'hub.stop', dict(subject=user, server_id=cid, epoch=1))['stopped']

    def defer_once(self, cid, peer, peer_start):
        import docker
        def unavailable(target, **kwargs):
            assert target == cid and not kwargs['force'] and not kwargs['v']
            raise docker.errors.APIError('synthetic_removal_error')
        with patch.object(self.docker.api, 'remove_container', side_effect=unavailable) as attempt:
            self.monitor.supervision_tick()
            assert attempt.call_count == 1
        self.observe('deferred', dict(alice=(cid,'created'), bob=(peer,'running')))
        assert self.notebook('bob', peer) == peer_start

    def exercise(self):
        self.report['stage'] = 'peer_spawn'
        peer = spawn(self.dispatcher, 'bob', self.tokens['bob'])
        self.report['stage'] = 'peer_save'
        peer_start = self.notebook('bob', peer, 'save')
        peer_only = {'bob': (peer, 'running')}
        self.observe('before', peer_only)
        for phase in ('create', 'start'):
            self.report['stage'] = phase
            old = self.interrupt(phase)
            state = 'created' if phase == 'create' else 'running'
            both = dict(peer_only, alice=(old, state))
            self.observe(phase + '_killed', both)
            heartbeat(self.dispatcher)
            if phase == 'create':
                self.defer_once(old, peer, peer_start)
            self.monitor.supervision_tick()
            assert not self.monitor.busy_since
            self.observe(phase + '_supervised', peer_only if phase == 'create' else both)
            if phase == 'start':
                started = self.notebook('alice', old)
            current = spawn(self.dispatcher, 'alice', self.tokens['alice'])
            if phase == 'create':
                assert current != old
                self.stop('alice', old)
                self.notebook('alice', current, 'save')
            else:
                assert current == old and self.notebook('alice', current) == started
            self.observe(phase + '_retried', dict(peer_only, alice=(current, 'running')))
            assert self.notebook('bob', peer) == peer_start
            self.stop('alice', current)
        self.stop('bob', peer)
        self.observe('stopped', {})
        self.report['stage'] = 'expiry'
        fresh = spawn(self.dispatcher, 'alice', self.tokens['alice'])
        self.notebook('alice', fresh)
        self.observe('reopened', dict(alice=(fresh, 'running')))
        time.sleep(10.25)
        self.monitor.supervision_tick()
        self.observe('expired', {})
        self.report['notebook_sha256'] = self.saved

    def remove_container(self, name, cid):
        item = self.docker.containers.get(cid)
        assert item.attrs['Name'] == '/' + name and item.attrs['Image'] == self.image
        if name not in self.controls:
            self.backend.verified_container(item, WORKER, COURSE)
        else:
            assert self.controls[name] == cid
        item.remove(force=True, v=False)

    def remove_network(self, name, nid):
        item = self.docker.networks.get(nid)
        assert item.name == name and item.attrs['Labels'] == {INSTANCE: self.instance}
        assert item.attrs['Internal'] is True
        item.remove()

    def remove_volume(self, name):
        item = self.docker.volumes.get(name)
        assert name in {p.name for p in self.homes.values()}
        assert item.attrs['Labels'] == {INSTANCE: self.instance, KIND: 'home'}
        assert item.attrs['Options'] == dict(type='none', o='bind', device=str(self.root/'homes'/name))
        item.remove()

    def cleanup(self):
        containers, networks, homes = inventory(self.socket, self.instance)
        failures = 0
        steps = [(self.remove_container, (name, cid)) for name, (cid, _) in containers.items()]
        steps += [(self.remove_network, pair) for pair in networks.items()]
        steps += [(self.remove_volume, (name,)) for name in homes]
        for remove, args in steps:
            try:
                remove(*args)
            except Exception:
                failures += 1   # Still attempt the other exact, verified resources.
        remaining = inventory(self.socket, self.instance)
        self.report['remaining'] = [len(group) for group in remaining]
        return failures == 0 and not any(remaining)


def run_trial(trial):
    assert not any(inventory(trial.socket, trial.instance))
    try:
        trial.setup()
        trial.exercise()
    finally:
        trial.report['cleanup_verified'] = trial.cleanup()
    if not trial.report['cleanup_verified']:
        raise RuntimeError('cleanup_unverified')
    trial.report['stage'] = 'complete'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Preloaded course content ID')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not __debug__ or not re.fullmatch(r'sha256:[0-9a-f]{64}', args.image):
        parser.error('require assertions and an immutable image ID')
    if os.environ.get('DOCKER_HOST') or (sys.platform == 'linux' and os.geteuid() != 0):
        parser.error('use local Docker and run as root on disposable Linux')
    os.umask(0o077)
    socket = subprocess.check_output(['docker','context','inspect','--format','{{.Endpoints.docker.Host}}'],
                                     text=True, timeout=10).strip()
    if not socket.startswith('unix:///'):
        parser.error('local Docker socket required')
    revision = subprocess.check_output(['git','-C',str(HERE),'rev-parse','HEAD'], text=True).strip()
    dirty = bool(subprocess.check_output(['git', '-C', str(HERE), 'status', '--porcelain', '--',
                                          '..', '../../.github/workflows']))
    if dirty:
        parser.error('commit course and workflow changes before recording release evidence')
    report = dict(version=1, dirty=dirty, scope='synthetic-local-jupyter', revision=revision, image=args.image,
                  status='FAIL', runs=[])
    with args.output.open('x') as output:
        try:
            for mode in ('authority', 'worker'):
                row = dict(supervisor=mode, stage='setup', observations={}, cleanup_verified=False)
                report['runs'].append(row)
                print('Checking', mode, flush=True)
                with tempfile.TemporaryDirectory(dir='/tmp') as root:
                    trial = Trial(socket, args.image, Path(root).resolve(), row)
                    if trial.docker.images.get(args.image).id != args.image:
                        raise RuntimeError('image_identity_changed')
                    run_trial(trial)
            report['status'] = 'PASS'
        except Exception as error:
            # Retain a bounded diagnostic, never a Docker body, environment or credential.
            tb = error.__traceback__
            while tb:
                if Path(tb.tb_frame.f_code.co_filename).resolve() == Path(__file__).resolve():
                    report['failure_line'] = tb.tb_lineno
                tb = tb.tb_next
            raise SystemExit('Jupyter interruption check failed') from None
        finally:
            json.dump(report, output, indent=2)


if __name__ == '__main__':
    main()
