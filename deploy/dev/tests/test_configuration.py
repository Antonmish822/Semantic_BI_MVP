"""Configuration lifecycle tests with Docker boundary simulated, no remote DB access."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
import io
import json
from pathlib import Path
import stat
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_receive import receiver, SHA

c = receiver._configuration
OTHER_SHA = 'b' * 40
SECRET = 'private-$value-${NOT_AN_ENV}-with=equals'


class DockerBoundary:
    def __init__(self, profile):
        self.profile = profile
        self.calls = []
        self.containers = {}
        self.fail_up = False
        self.fail_health = False
        self.structure_change = False
        self.images = {tag: {'Id': 'sha256:' + tag, 'Config': {'Env': ['PATH=/usr/bin', 'IMAGE_DEFAULT=yes']}}
                       for sha in (SHA, OTHER_SHA) for tag in
                       [*(f'{profile.image_prefix}/{target}:{sha}' for target in receiver.TARGETS), 'redis:7-alpine']}

    def rendered(self, sha, raw):
        values = dict(line.split('=', 1) for line in raw.splitlines() if '=' in line and not line.startswith('#'))
        services = {name: {'image': f'{self.profile.image_prefix}/{target}:{sha}', 'environment': {}}
                    for name, target in c.TARGETS.items()}
        services['auth-redis'] = {'image': 'redis:7-alpine'}
        for name in ('analytics-service', 'ontology-service', 'agent-service', 'mcp-graphdb'):
            services[name]['environment'].update(GRAPHDB_REPOSITORY='bitrix24_demo', GRAPH_PREFIX='urn:bitrix24:entity:demo:', RDF_USERNAME='dev', RDF_PASSWORD=SECRET)
        for name in ('auth-service', 'crm-pulse-monitor'):
            services[name]['environment']['AUTH_INTERNAL_SECRET'] = SECRET
        services['agent-service']['environment'].update(GATEWAY_AGENT_SECRET=SECRET, **values)
        services['crm-pulse-monitor']['ports'] = [{'host_ip': '127.0.0.1', 'published': str(self.profile.port), 'target': 8088}]
        if self.structure_change:
            services['agent-service']['volumes'] = [{'type': 'bind', 'source': '/changed', 'target': '/data'}]
        return {'name': self.profile.project, 'services': services,
                'networks': {'rdf_store': {'external': True, 'name': self.profile.network}}}

    def start(self, data, names=None):
        for name in names if names is not None else c.SERVICES:
            service = data['services'][name]
            self.containers[name] = {'Id': name, 'Image': self.images[service['image']]['Id'],
                                    'State': {'Running': True},
                                    'Config': {'Env': sorted(k + '=' + v for k, v in c.environment(service, self.images[service['image']]).items()),
                                               'Labels': {'com.docker.compose.project': self.profile.project,
                                                          'com.docker.compose.service': name}}}

    def run(self, *args, **kwargs):
        self.calls.append(args)
        result = ''
        if args[:3] == ('docker', 'image', 'inspect'):
            result = json.dumps([self.images[tag] for tag in args[3:]])
        elif args[:2] == ('docker', 'ps'):
            result = '\n'.join(self.containers)
        elif args[:2] == ('docker', 'inspect'):
            result = json.dumps([self.containers[name] for name in args[2:]])
        elif args[:2] == ('docker', 'compose'):
            if 'config' in args:
                env_file = Path(args[args.index('--env-file') + 1])
                sha = kwargs['env']['DEV_RELEASE_SHA']
                result = json.dumps(c.literal_compose(self.rendered(sha, env_file.read_text())))
            elif 'up' in args:
                data = json.loads(Path(args[args.index('-f') + 1]).read_text())
                # Compose interprets $$ literally when loading a compiled snapshot.
                def unescape(value):
                    if isinstance(value, str): return value.replace('$$', '$')
                    if isinstance(value, list): return [unescape(v) for v in value]
                    if isinstance(value, dict): return {k: unescape(v) for k, v in value.items()}
                    return value
                names = args[args.index('--wait-timeout') + 2:]
                self.start(unescape(data), names)
                if self.fail_up:
                    self.fail_up = False
                    return SimpleNamespace(returncode=1, stdout=SECRET, stderr=SECRET)
            elif 'exec' in args and self.fail_health:
                self.fail_health = False
                return SimpleNamespace(returncode=1, stdout=SECRET, stderr=SECRET)
        else:
            raise AssertionError('Unexpected Docker operation: ' + str(args[:3]))
        return SimpleNamespace(returncode=0, stdout=result, stderr='')


class ConfigurationChecks(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.profile = replace(receiver.dev_profile(), state=root, config=root, env_file=root / 'dev.env')
        self.profile.env_file.write_text('SETTING=old\n')
        self.profile.env_file.chmod(0o600)
        for name in ('compose.yaml', 'compose.override.yaml'):
            (root / name).write_text('{}')
        (root / 'current').write_text(SHA + '\n')
        self.docker = DockerBoundary(self.profile)
        self.docker.start(self.docker.rendered(SHA, self.profile.env_file.read_text()))
        self.database = unittest.mock.Mock()
        self.ready = unittest.mock.Mock()
        self.controller = c.Controller(self.profile, self.docker.run, self.database, self.ready)

    def baseline(self):
        return self.controller.bootstrap()

    def edited(self, text='SETTING=new\n'):
        self.profile.env_file.write_text(text)

    def test_check_without_baseline_is_readonly_and_reports_only_names(self):
        self.edited('SETTING=' + SECRET + '\n')
        before = deepcopy(self.docker.containers)
        summary = self.controller.configure()
        self.assertEqual(summary['changes'], {'agent-service': ['SETTING']})
        self.assertFalse(summary['baseline_initialized'])
        self.assertNotIn(SECRET, json.dumps(summary))
        self.assertEqual(self.docker.containers, before)
        self.assertFalse(self.controller.pointer.exists())
        self.assertFalse(any('up' in call for call in self.docker.calls))

    def test_apply_requires_known_working_baseline(self):
        with self.assertRaisesRegex(c.ConfigurationError, 'baseline'):
            self.controller.configure(apply=True)
        self.assertFalse(any('up' in call for call in self.docker.calls))

    def test_bootstrap_refuses_drift_without_explicit_reconciliation(self):
        self.edited()
        with self.assertRaisesRegex(c.ConfigurationError, 'reconciliation'):
            self.baseline()
        result = self.controller.bootstrap(reconcile=True)
        self.assertEqual(result['changes'], {'agent-service': ['SETTING']})
        self.assertEqual(self.controller.configure()['changes'], {})
        with self.assertRaisesRegex(c.ConfigurationError, 'already initialized'):
            self.baseline()

    def test_snapshots_are_private_and_initial_baseline_has_no_restart(self):
        self.baseline()
        for path in self.controller.history.rglob('*'):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600)
        self.assertFalse(any('up' in call for call in self.docker.calls))
        self.assertEqual(stat.S_IMODE(self.controller.pointer.stat().st_mode), 0o600)

    def test_apply_changes_only_affected_service_and_preserves_dollar_secrets(self):
        self.baseline()
        ids = {name: row['Image'] for name, row in self.docker.containers.items()}
        self.edited('SETTING=' + SECRET + '\n')
        result = self.controller.configure(apply=True)
        self.assertEqual(result['status'], 'applied')
        self.assertEqual(result['changes'], {'agent-service': ['SETTING']})
        up = [call for call in self.docker.calls if 'up' in call]
        self.assertEqual(len(up), 1)
        self.assertEqual(up[0][-1], 'agent-service')
        self.assertIn('--no-deps', up[0])
        self.assertEqual(up[0][up[0].index('--pull') + 1], 'never')
        self.assertEqual({name: row['Image'] for name, row in self.docker.containers.items()}, ids)
        self.assertEqual(self.controller.configure()['changes'], {})

    def test_unchanged_apply_checks_health_without_recreating_containers(self):
        self.baseline()
        self.docker.calls.clear()
        self.assertEqual(self.controller.configure(apply=True)['status'], 'unchanged')
        self.assertFalse(any('up' in call for call in self.docker.calls))
        self.ready.assert_called()

    def test_removed_variables_are_detected_including_image_default_restoration(self):
        self.edited('SETTING=old\nIMAGE_DEFAULT=override\nREMOVED=present\n')
        self.controller.bootstrap(reconcile=True)
        self.edited('SETTING=old\n')
        result = self.controller.configure(apply=True)
        self.assertEqual(result['changes']['agent-service'], ['IMAGE_DEFAULT', 'REMOVED'])
        values = self.docker.containers['agent-service']['Config']['Env']
        self.assertIn('IMAGE_DEFAULT=yes', values)
        self.assertFalse(any(value.startswith('REMOVED=') for value in values))

    def test_partial_start_failure_and_failed_health_both_restore_env_and_snapshot(self):
        for failure in ('fail_up', 'fail_health'):
            with self.subTest(failure=failure):
                if not self.controller.pointer.exists(): self.baseline()
                previous = self.controller.pointer.read_text()
                before = deepcopy(self.docker.containers)
                self.edited()
                setattr(self.docker, failure, True)
                with self.assertRaisesRegex(c.ConfigurationError, 'working settings were restored') as error:
                    self.controller.configure(apply=True)
                self.assertNotIn(SECRET, str(error.exception))
                self.assertEqual(self.docker.containers, before)
                self.assertEqual(self.profile.env_file.read_text(), 'SETTING=old\n')
                self.assertEqual(self.controller.pointer.read_text(), previous)
                self.assertEqual((self.profile.state / 'current').read_text().strip(), SHA)
                self.assertEqual(stat.S_IMODE(self.profile.env_file.stat().st_mode), 0o600)
                self.assertTrue(self.controller.restored)
                self.assertTrue(list(self.profile.state.glob('configuration-rejected-*.env')))

    def test_rollback_failure_has_explicit_recovery_message(self):
        self.baseline()
        self.edited()
        self.ready.side_effect = RuntimeError(SECRET)
        with self.assertRaisesRegex(c.ConfigurationError, 'operator recovery required') as error:
            self.controller.configure(apply=True)
        self.assertNotIn(SECRET, str(error.exception))

    def test_bad_database_preflight_does_not_restart_or_discard_pending_env(self):
        self.baseline()
        self.edited()
        self.database.side_effect = ValueError(SECRET)
        with self.assertRaisesRegex(c.ConfigurationError, 'database access validation') as error:
            self.controller.configure(apply=True)
        self.assertNotIn(SECRET, str(error.exception))
        self.assertEqual(self.profile.env_file.read_text(), 'SETTING=new\n')
        self.assertFalse(any('up' in call for call in self.docker.calls))

    def test_cached_image_id_and_manual_runtime_drift_are_rejected(self):
        self.baseline()
        tag = self.docker.rendered(SHA, '')['services']['agent-service']['image']
        self.docker.images[tag]['Id'] = 'sha256:changed'
        with self.assertRaisesRegex(c.ConfigurationError, 'image tags'):
            self.controller.configure(apply=True)
        self.docker.images[tag]['Id'] = 'sha256:' + tag
        self.docker.containers['agent-service']['Config']['Env'].append('UNEXPECTED=1')
        with self.assertRaisesRegex(c.ConfigurationError, 'saved baseline'):
            self.controller.configure(apply=True)

    def test_config_action_rejects_structural_changes_and_modified_compose(self):
        self.baseline()
        self.docker.structure_change = True
        with self.assertRaisesRegex(c.ConfigurationError, 'service structure'):
            self.controller.configure(apply=True)
        self.docker.structure_change = False
        (self.profile.config / 'compose.yaml').write_text('changed')
        with self.assertRaisesRegex(c.ConfigurationError, 'Trusted Compose files changed'):
            self.controller.configure()

    def test_snapshot_integrity_is_checked_before_use(self):
        self.baseline()
        saved = self.controller._current()
        (saved['directory'] / 'source.env').write_text('malformed\n')
        with self.assertRaisesRegex(c.ConfigurationError, 'integrity'):
            self.controller.configure(apply=True)

    def test_repository_and_production_synthetic_guard(self):
        data = self.docker.rendered(SHA, '')
        data['services']['agent-service']['environment']['GRAPHDB_REPOSITORY'] = 'bitrix24'
        with self.assertRaisesRegex(c.ConfigurationError, 'data scope'):
            self.controller._validate(data, SHA)
        prod = replace(self.profile, name='prod')
        controller = c.Controller(prod, self.docker.run, self.database, self.ready)
        data = self.docker.rendered(SHA, '')
        for service in ('analytics-service', 'ontology-service', 'agent-service', 'mcp-graphdb'):
            data['services'][service]['environment'].update(GRAPHDB_REPOSITORY='bitrix24', GRAPH_PREFIX='urn:bitrix24:entity:garpix-bitrix24-ru-v2-parallel:')
        data['services']['mcp-graphdb']['environment']['MCP_SAFE_SPARQL_SYNTHETIC_REPOSITORY'] = '1'
        with self.assertRaisesRegex(c.ConfigurationError, 'must not be marked synthetic'):
            controller._validate(data, SHA)

    def test_normal_deployment_records_new_settings_and_rolls_back_both_on_failure(self):
        self.baseline()
        original = deepcopy(self.docker.containers)
        self.edited()
        with self.assertRaisesRegex(RuntimeError, 'release failure'):
            with self.controller.release(OTHER_SHA) as frozen:
                self.assertNotEqual(frozen.env_file, self.profile.env_file)
                self.docker.start(self.docker.rendered(OTHER_SHA, frozen.env_file.read_text()))
                (self.profile.state / 'current').write_text(OTHER_SHA)
                raise RuntimeError('release failure')
        self.assertEqual(self.docker.containers, original)
        self.assertEqual(self.profile.env_file.read_text(), 'SETTING=old\n')
        self.assertEqual((self.profile.state / 'current').read_text().strip(), SHA)
        rollback = [call for call in self.docker.calls if 'up' in call][-1]
        self.assertIn('auth-redis', rollback)
        self.edited()
        with self.controller.release(OTHER_SHA) as frozen:
            self.docker.start(self.docker.rendered(OTHER_SHA, frozen.env_file.read_text()))
            (self.profile.state / 'current').write_text(OTHER_SHA)
        self.assertEqual(self.controller._current()['metadata']['release'], OTHER_SHA)
        self.assertEqual(self.controller.configure()['changes'], {})

    def test_receiver_deploy_uses_frozen_env_and_controller_rollback(self):
        self.baseline()
        self.edited()
        def activate(sha, frozen):
            self.assertNotEqual(frozen.env_file, self.profile.env_file)
            self.docker.start(self.docker.rendered(sha, frozen.env_file.read_text()))
            raise RuntimeError('activation failed')
        with patch.object(receiver, 'validate_images'), patch.object(receiver, 'load_images'), \
                patch.object(receiver, 'check_database_access', self.database), \
                patch.object(receiver, 'wait_ready', self.ready), \
                patch.object(receiver, 'run', side_effect=self.docker.run), \
                patch.object(receiver, 'activate', side_effect=activate):
            with self.assertRaisesRegex(RuntimeError, 'activation failed'):
                receiver.deploy(OTHER_SHA, Path('unused'), profile=self.profile)
        self.assertEqual(self.profile.env_file.read_text(), 'SETTING=old\n')
        self.assertEqual((self.profile.state / 'current').read_text().strip(), SHA)
        self.assertEqual(self.controller.configure()['changes'], {})

    def test_fixed_commands_do_not_read_stdin_and_cli_redacts_unexpected_errors(self):
        for command, apply in [('config-check', False), ('config-apply', True)]:
            with patch.object(receiver, 'Controller') as controller, \
                    patch.object(receiver.sys, 'argv', ['receive.py', command]), \
                    patch.object(receiver.sys, 'stdin', None), redirect_stdout(io.StringIO()):
                controller.return_value.configure.return_value = {'status': 'valid'}
                receiver.main(self.profile)
                controller.return_value.configure.assert_called_once_with(apply=apply)
        for command in ['config-apply prod', 'config-check; id', 'config-apply /tmp/file']:
            with patch.object(receiver.sys, 'argv', ['receive.py', command]):
                with self.assertRaises(ValueError): receiver.main(self.profile)
        output = io.StringIO()
        with patch.object(receiver, 'main', side_effect=RuntimeError(SECRET)), redirect_stderr(output):
            with self.assertRaises(SystemExit): receiver.cli(self.profile)
        self.assertNotIn(SECRET, output.getvalue())

    @unittest.skipUnless(shutil.which('docker'), 'Docker Compose CLI is not installed')
    def test_compiled_snapshot_preserves_literals_in_real_compose(self):
        probe = subprocess.run(['docker', 'compose', 'version'], capture_output=True)
        if probe.returncode:
            self.skipTest('Docker Compose CLI is not installed')
        values = {'DOLLARS': '$literal${UNSET_CONFIG_TEST}$$', 'SPECIAL': 'a=b\nwith newline'}
        data = {'services': {'probe': {'image': 'redis:7-alpine', 'environment': values}}}
        path = self.profile.state / 'literal-compose.json'
        self.controller._private_json(path, c.literal_compose(data))
        result = subprocess.run(['docker', 'compose', '--project-name', 'literal-test',
                                 '-f', str(path), 'config', '--format', 'json'],
                                capture_output=True, text=True, check=True,
                                env={'PATH': __import__('os').environ['PATH']})
        self.assertEqual(c.resolved_compose(json.loads(result.stdout))['services']['probe']['environment'], values)


if __name__ == '__main__':
    unittest.main()
