"""Root-side, local-only configuration revisions for fixed Compose profiles.

No env values, rendered Compose documents or subprocess diagnostics are logged.
The SSH caller supplies neither a path, a release nor configuration contents.
"""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

SERVICES = ('crm-pulse-monitor', 'auth-service', 'auth-redis', 'analytics-service',
            'ontology-service', 'agent-service', 'mcp-graphdb')
TARGETS = dict(zip((s for s in SERVICES if s != 'auth-redis'),
                   ('gateway', 'auth', 'analytics', 'ontology', 'agent', 'mcp')))
SHA = re.compile(r'[0-9a-f]{40}')
REVISION = re.compile(r'[0-9]{14}-[0-9a-f]{12}')


class ConfigurationError(ValueError):
    """Only static, public messages belong in this exception."""


def atomic_write(path, data, *, owner=None):
    path = Path(path)
    if isinstance(data, str):
        data = data.encode()
    fd, temporary = tempfile.mkstemp(prefix='.configuration-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o600)
        if owner is not None:
            os.chown(temporary, *owner)
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def literal_compose(value):
    """Prevent a second Compose interpolation of already resolved secrets."""
    if isinstance(value, str):
        return value.replace('$', '$$')
    if isinstance(value, list):
        return [literal_compose(item) for item in value]
    if isinstance(value, dict):
        return {key: literal_compose(item) for key, item in value.items()}
    return value


def resolved_compose(value):
    """Decode config's serialization escaping before comparing actual env.

    docker/compose cmd/compose/config.go escapes every dollar in its output,
    including JSON. A saved input must escape once again, not twice.
    """
    if isinstance(value, str):
        return value.replace('$$', '$')
    if isinstance(value, list):
        return [resolved_compose(item) for item in value]
    if isinstance(value, dict):
        return {resolved_compose(key): resolved_compose(item) for key, item in value.items()}
    return value


def environment(service, image):
    result = dict(item.split('=', 1) for item in image.get('Config', {}).get('Env', []) if '=' in item)
    for key, value in service.get('environment', {}).items():
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
            raise ConfigurationError('Invalid environment variable name')
        if value is None:
            result.pop(key, None)
        else:
            result[key] = str(value)
    return result


class Controller:
    def __init__(self, profile, run, database_check, ready):
        self.profile = profile
        self.run = run
        self.database_check = database_check
        self.ready = ready
        self.history = profile.state / 'configuration-revisions'
        self.pointer = profile.state / 'configuration-current'
        self.rollback_attempted = False
        self.restored = False

    def _call(self, *args, env=None):
        try:
            result = self.run(*args, check=False, capture_output=True, text=True,
                              timeout=180, env=env if env is not None else {
                                  'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'})
        except Exception:
            raise ConfigurationError('Configuration command could not complete') from None
        if result.returncode != 0:
            raise ConfigurationError('Configuration command failed; diagnostics suppressed to protect secrets')
        return result.stdout

    def _json(self, *args, **kwargs):
        try:
            return json.loads(self._call(*args, **kwargs))
        except ConfigurationError:
            raise
        except Exception:
            raise ConfigurationError('Invalid configuration command response') from None

    def current_release(self):
        try:
            sha = (self.profile.state / 'current').read_text().strip()
        except OSError:
            raise ConfigurationError('No active release; deploy the application first') from None
        if not SHA.fullmatch(sha):
            raise ConfigurationError('Invalid active release marker')
        return sha

    def _process_env(self, sha, env_file):
        return {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                self.profile.name.upper() + '_RELEASE_SHA': sha,
                'CRM_MONITOR_ENV_FILE': str(env_file), 'RDF_URL_DOCKER': 'http://graphdb:7200'}

    def _render(self, sha, env_file):
        p = self.profile
        data = self._json('docker', 'compose', '--project-name', p.project,
                          '--env-file', str(env_file), '-f', str(p.config / 'compose.yaml'),
                          '-f', str(p.config / 'compose.override.yaml'), 'config', '--format', 'json',
                          env=self._process_env(sha, env_file))
        data = resolved_compose(data)
        self._validate(data, sha)
        return data

    def _validate(self, data, sha):
        services = data.get('services', {})
        if set(services) != set(SERVICES):
            raise ConfigurationError('Expected the fixed seven application services')
        for service, target in TARGETS.items():
            if services[service].get('image') != f'{self.profile.image_prefix}/{target}:{sha}':
                raise ConfigurationError('Configuration must use the selected environment and exact release images')
        if services['auth-redis'].get('image') != 'redis:7-alpine':
            raise ConfigurationError('Unexpected Redis image')
        network = data.get('networks', {}).get('rdf_store', {})
        if network.get('name') != self.profile.network or not network.get('external'):
            raise ConfigurationError('Database network must remain fixed')
        ports = services['crm-pulse-monitor'].get('ports', [])
        if len(ports) != 1 or ports[0].get('host_ip') != '127.0.0.1' or str(ports[0].get('published')) != str(self.profile.port) or str(ports[0].get('target')) != '8088':
            raise ConfigurationError('Gateway must retain its fixed loopback port')
        if any(services[name].get('ports') for name in SERVICES if name != 'crm-pulse-monitor'):
            raise ConfigurationError('Internal services must not publish ports')
        repository = 'bitrix24_demo' if self.profile.name == 'dev' else 'bitrix24'
        prefix = 'urn:bitrix24:entity:demo:' if self.profile.name == 'dev' else 'urn:bitrix24:entity:garpix-bitrix24-ru-v2-parallel:'
        for name in ('analytics-service', 'ontology-service', 'agent-service', 'mcp-graphdb'):
            e = services[name].get('environment', {})
            if e.get('GRAPHDB_REPOSITORY') != repository or e.get('GRAPH_PREFIX') != prefix:
                raise ConfigurationError('Database repository and graph prefix must retain the environment data scope')
            if not e.get('RDF_USERNAME') or not e.get('RDF_PASSWORD'):
                raise ConfigurationError('Database credentials are required')
        mcp = services['mcp-graphdb'].get('environment', {})
        if mcp.get('MCP_SAFE_SPARQL_SYNTHETIC_ANONYMOUS', '0') != '0':
            raise ConfigurationError('Anonymous MCP database access must remain disabled')
        if self.profile.name == 'prod' and mcp.get('MCP_SAFE_SPARQL_SYNTHETIC_REPOSITORY', '0') != '0':
            raise ConfigurationError('Production real data must not be marked synthetic')
        if mcp.get('MCP_ENABLE_SAFE_SPARQL') == '1':
            if mcp.get('MCP_SAFE_SPARQL_REPOSITORY') != repository or not all(mcp.get(k) for k in ('MCP_SAFE_SPARQL_URL', 'MCP_SAFE_SPARQL_USERNAME', 'MCP_SAFE_SPARQL_PASSWORD')):
                raise ConfigurationError('Enabled MCP requires authenticated access to the same repository')
        for name in ('auth-service', 'crm-pulse-monitor'):
            if not services[name].get('environment', {}).get('AUTH_INTERNAL_SECRET'):
                raise ConfigurationError('Internal authentication secret is required')
        if not services['agent-service'].get('environment', {}).get('GATEWAY_AGENT_SECRET'):
            raise ConfigurationError('Gateway agent secret is required')
        for service in services.values():
            service.pop('build', None)
            service.pop('env_file', None)  # config output already contains resolved values

    def _images(self, data):
        tags = [data['services'][name]['image'] for name in SERVICES]
        rows = self._json('docker', 'image', 'inspect', *tags)
        if len(rows) != len(tags):
            raise ConfigurationError('Current release images must all be cached locally')
        return dict(zip(tags, rows))

    def _running(self):
        ids = self._call('docker', 'ps', '--all', '--filter',
                         'label=com.docker.compose.project=' + self.profile.project,
                         '--format', '{{.ID}}').split()
        if not ids:
            return {}
        result = {}
        for row in self._json('docker', 'inspect', *ids):
            labels = row.get('Config', {}).get('Labels', {})
            if labels.get('com.docker.compose.oneoff', '').lower() == 'true':
                continue
            name = labels.get('com.docker.compose.service')
            if labels.get('com.docker.compose.project') != self.profile.project or name not in SERVICES or name in result:
                raise ConfigurationError('Unexpected or duplicate application container')
            result[name] = row
        return result

    def _diff(self, data, images, running):
        changed = {}
        for name in SERVICES:
            service = data['services'][name]
            image = images[service['image']]
            target = environment(service, image)
            actual = dict(item.split('=', 1) for item in running.get(name, {}).get('Config', {}).get('Env', []) if '=' in item)
            keys = sorted(key for key in target.keys() | actual.keys() if target.get(key) != actual.get(key) or (key in target) != (key in actual))
            if keys or running.get(name, {}).get('Image') != image['Id'] or not running.get(name, {}).get('State', {}).get('Running'):
                changed[name] = keys
        return changed

    def _files_hash(self):
        return {name: hashlib.sha256((self.profile.config / name).read_bytes()).hexdigest()
                for name in ('compose.yaml', 'compose.override.yaml')}

    def _private_json(self, path, value):
        atomic_write(path, json.dumps(value, ensure_ascii=True, sort_keys=True))

    def _compiled(self, directory, data):
        path = directory / 'compose.json'
        self._private_json(path, literal_compose(data))
        return path

    def _structure(self, data):
        result = deepcopy(data)
        for service in result['services'].values():
            service.pop('environment', None)
        return result

    def _up(self, path, names):
        if names:
            self._call('docker', 'compose', '--project-name', self.profile.project,
                       '--env-file', '/dev/null', '-f', str(path), 'up', '-d', '--no-build', '--pull', 'never', '--no-deps',
                       '--wait', '--wait-timeout', '90', *sorted(names),
                       env={'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'})

    def _health(self, data, env_file, directory):
        try:
            self.database_check(profile=replace(self.profile, env_file=env_file))
            path = self._compiled(directory, data)
            self._call('docker', 'compose', '--project-name', self.profile.project,
                       '--env-file', '/dev/null', '-f', str(path),
                       'exec', '-T', 'analytics-service', 'python', '-c',
                       'from common.rdf_transport import create_rdf_transport; '
                       'rows=create_rdf_transport().select("SELECT (1 AS ?health) WHERE {}"); '
                       'assert rows and rows[0]["health"]["value"]=="1"')
            self.ready(profile=self.profile)
        except Exception:
            raise ConfigurationError('Application or database readiness check failed') from None

    def _current(self, required=True):
        if not self.pointer.exists():
            if required:
                raise ConfigurationError('Working configuration baseline is not initialized; operator bootstrap required')
            return None
        revision = self.pointer.read_text().strip()
        if not REVISION.fullmatch(revision):
            raise ConfigurationError('Invalid configuration revision marker')
        directory = self.history / revision
        try:
            metadata = json.loads((directory / 'metadata.json').read_text())
            data = json.loads((directory / 'effective.json').read_text())
            env = (directory / 'source.env').read_bytes()
        except Exception:
            raise ConfigurationError('Working configuration snapshot is unavailable') from None
        if hashlib.sha256(env).hexdigest() != metadata.get('env_sha256') or hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest() != metadata.get('effective_sha256'):
            raise ConfigurationError('Working configuration snapshot integrity check failed')
        return {'revision': revision, 'directory': directory, 'metadata': metadata, 'data': data, 'env': env}

    def _commit(self, sha, data, raw, images):
        self.history.mkdir(mode=0o700, exist_ok=True)
        revision = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S') + '-' + uuid.uuid4().hex[:12]
        directory = self.history / revision
        directory.mkdir(mode=0o700)
        atomic_write(directory / 'source.env', raw)
        self._private_json(directory / 'effective.json', data)
        self._compiled(directory, data)
        self._private_json(directory / 'metadata.json', {
            'release': sha, 'env_sha256': hashlib.sha256(raw).hexdigest(),
            'effective_sha256': hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest(),
            'compose_files': self._files_hash(),
            'image_ids': {tag: image['Id'] for tag, image in images.items()},
        })
        atomic_write(self.pointer, revision + '\n')
        return revision

    def _baseline_matches(self, saved, running):
        images = self._images(saved['data'])
        if any(images[tag]['Id'] != expected for tag, expected in saved['metadata']['image_ids'].items()):
            raise ConfigurationError('Rollback image tags no longer match the working snapshot')
        if self._diff(saved['data'], images, running):
            raise ConfigurationError('Running containers differ from the saved baseline; operator reconciliation required')

    @contextmanager
    def _candidate(self, sha):
        try:
            raw = self.profile.env_file.read_bytes()
            if len(raw) > 256 * 1024:
                raise ConfigurationError('Environment file exceeds the allowed size')
        except ConfigurationError:
            raise
        except Exception:
            raise ConfigurationError('Environment file is unavailable') from None
        with tempfile.TemporaryDirectory(prefix='configuration-', dir=self.profile.state) as name:
            directory = Path(name)
            env_file = directory / 'candidate.env'
            atomic_write(env_file, raw)
            data = self._render(sha, env_file)
            images = self._images(data)
            yield directory, env_file, raw, data, images

    def _restore(self, saved, names, failed_env):
        self.rollback_attempted = True
        try:
            # Preserve the edited candidate before replacing the live file.
            rejected = self.profile.state / ('configuration-rejected-' + uuid.uuid4().hex + '.env')
            atomic_write(rejected, failed_env)
            st = self.profile.env_file.stat()
            atomic_write(self.profile.env_file, saved['env'], owner=(st.st_uid, st.st_gid))
            self._up(saved['directory'] / 'compose.json', names)
            self._health(saved['data'], saved['directory'] / 'source.env', saved['directory'])
            if self._diff(saved['data'], self._images(saved['data']), self._running()):
                raise ConfigurationError('Rollback did not restore the working containers')
            atomic_write(self.profile.state / 'current', saved['metadata']['release'] + '\n')
            atomic_write(self.pointer, saved['revision'] + '\n')
            self.restored = True
        except Exception:
            raise ConfigurationError('Configuration failed and automatic rollback did not complete; operator recovery required') from None

    def configure(self, apply=False):
        sha = self.current_release()
        saved = self._current(required=apply)
        running = self._running()
        if saved:
            if saved['metadata']['release'] != sha:
                raise ConfigurationError('Release and configuration markers disagree; operator reconciliation required')
            if saved['metadata']['compose_files'] != self._files_hash():
                raise ConfigurationError('Trusted Compose files changed; use a reviewed deployment')
            self._baseline_matches(saved, running)
        with self._candidate(sha) as (directory, env_file, raw, data, images):
            # Configuration-only operations must never update application images.
            if set(running) != set(SERVICES) or any(running[n]['Image'] != images[data['services'][n]['image']]['Id'] for n in SERVICES):
                raise ConfigurationError('Configuration apply requires the exact currently running cached images')
            try:
                self.database_check(profile=replace(self.profile, env_file=env_file))
            except Exception:
                raise ConfigurationError('Candidate database access validation failed') from None
            changes = self._diff(data, images, running)
            if saved and self._structure(data) != self._structure(saved['data']):
                raise ConfigurationError('Configuration-only action cannot change mounts, networks or service structure; use a reviewed deployment')
            summary = {'environment': self.profile.name, 'release': sha, 'mode': 'apply' if apply else 'check',
                       'baseline_initialized': saved is not None, 'changes': changes}
            if not apply:
                return {**summary, 'status': 'valid'}
            try:
                self._up(self._compiled(directory, data), changes)
                self._health(data, env_file, directory)
                if self._diff(data, images, self._running()):
                    raise ConfigurationError('Running settings do not match the candidate')
                revision = self._commit(sha, data, raw, images)
            except Exception:
                self._restore(saved, changes, raw)
                raise ConfigurationError('Configuration failed; previous working settings were restored') from None
            return {**summary, 'status': 'applied' if changes else 'unchanged', 'revision': revision}

    def bootstrap(self, reconcile=False):
        """Operator-only setup, not an SSH command. Capture reality before syncing."""
        if self.pointer.exists():
            raise ConfigurationError('Baseline already initialized; use configuration check/apply')
        sha = self.current_release()
        with self._candidate(sha) as (directory, env_file, raw, data, images):
            running = self._running()
            if set(running) != set(SERVICES) or any(running[n]['Image'] != images[data['services'][n]['image']]['Id'] for n in SERVICES):
                raise ConfigurationError('Bootstrap requires the current cached release images')
            changes = self._diff(data, images, running)
            if changes and not reconcile:
                raise ConfigurationError('Existing env differs from running containers; explicit operator reconciliation required')
            # Emergency snapshot uses actual running per-service env, not the edited file.
            actual = deepcopy(data)
            for name in SERVICES:
                actual['services'][name]['environment'] = dict(item.split('=', 1) for item in running[name]['Config']['Env'] if '=' in item)
            # Retain a private recovery file even when bootstrap fails.
            emergency = self.profile.state / ('configuration-bootstrap-' + uuid.uuid4().hex)
            emergency.mkdir(mode=0o700)
            self._compiled(emergency, actual)
            atomic_write(emergency / 'source.env', raw)
            try:
                self._health(actual, env_file, emergency)
                self._up(self._compiled(directory, data), changes)
                self._health(data, env_file, directory)
                if self._diff(data, images, self._running()):
                    raise ConfigurationError('Bootstrap did not establish a consistent baseline')
                revision = self._commit(sha, data, raw, images)
            except Exception:
                try:
                    self._up(emergency / 'compose.json', changes)
                    self.ready(profile=self.profile)
                    if self._diff(actual, images, self._running()):
                        raise ConfigurationError('Bootstrap rollback mismatch')
                except Exception:
                    raise ConfigurationError('Baseline initialization and rollback failed; operator recovery required') from None
                raise ConfigurationError('Baseline initialization failed; running settings restored, env remains pending') from None
            return {'status': 'initialized', 'environment': self.profile.name, 'release': sha,
                    'revision': revision, 'changes': changes}

    @contextmanager
    def release(self, sha):
        """Freeze deploy env, then record it only after readiness; restore on failure."""
        saved = self._current(required=(self.profile.state / 'current').exists())
        if saved:
            if saved['metadata']['release'] != self.current_release():
                raise ConfigurationError('Release and configuration markers disagree')
            self._baseline_matches(saved, self._running())
        with self._candidate(sha) as (directory, env_file, raw, data, images):
            # Deployments may also change non-env settings, including Redis.
            changes = SERVICES
            try:
                yield replace(self.profile, env_file=env_file)
                if self._diff(data, images, self._running()):
                    raise ConfigurationError('Release containers do not match the tested configuration')
                self._commit(sha, data, raw, images)
            except Exception:
                if saved:
                    self._restore(saved, changes, raw)
                raise
