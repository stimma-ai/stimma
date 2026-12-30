import importlib.util
import io
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('gate', ROOT / 'scripts/wait-for-quality-gate.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


proof_spec = importlib.util.spec_from_file_location('proof', ROOT / 'scripts/ci-quality-proof.py')
proof = importlib.util.module_from_spec(proof_spec)
proof_spec.loader.exec_module(proof)

notary_spec = importlib.util.spec_from_file_location('notary', ROOT / 'scripts/notarize-canary.py')
notary = importlib.util.module_from_spec(notary_spec)
notary_spec.loader.exec_module(notary)

build_old_profile_spec = importlib.util.spec_from_file_location(
    'build_old_profile', ROOT / 'bake/fixtures/build_old_profile.py'
)
build_old_profile = importlib.util.module_from_spec(build_old_profile_spec)
build_old_profile_spec.loader.exec_module(build_old_profile)


def workflow(name):
    return yaml.load((ROOT / '.github/workflows' / name).read_text(), Loader=yaml.BaseLoader)


def job(name='Quality gate / Quality gate passed', status='completed', conclusion='success'):
    return {'name': name, 'status': status, 'conclusion': conclusion}


@unittest.skipUnless(sys.platform == 'linux' and os.uname().machine == 'x86_64',
                     'static FFmpeg installer targets Linux x64')
class FFmpegSetupTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.env = {**os.environ, 'HOME': str(self.root),
                    'PATH': str(self.bin) + os.pathsep + os.environ['PATH'],
                    'RUNNER_ENVIRONMENT': 'self-hosted', 'GITHUB_PATH': str(self.root / 'github-path')}
        self.script = str(ROOT / 'scripts/ci-install-ffmpeg.sh')
        metadata = subprocess.check_output(['bash', self.script, '--cache-metadata'], env=self.env, text=True)
        self.cache = Path(dict(line.split('=', 1) for line in metadata.splitlines())['path'])
        self.stub('ffmpeg', 'test -f "$HOME/system-ready" && echo "ffmpeg version 7.1"')
        self.stub('ffprobe', 'test -f "$HOME/system-ready"')
        self.stub('curl', 'echo download >> "$HOME/calls"; exit 22')
        self.stub('apt-get', 'echo apt >> "$HOME/calls"; touch "$HOME/system-ready"')
        self.stub('sudo', 'exec "$@"')

    def stub(self, name, body, directory=None):
        path = (directory or self.bin) / name
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o755)

    def install(self):
        result = subprocess.run(['bash', self.script], env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.root / 'calls'
        return calls.read_text().splitlines() if calls.exists() else []

    def test_cache_avoids_download_and_apt_and_exports_both_tools(self):
        self.env['RUNNER_ENVIRONMENT'] = 'github-hosted'
        self.cache.mkdir(parents=True)
        for binary in ['ffmpeg', 'ffprobe']:
            self.stub(binary, 'exit 0', self.cache)
        self.assertEqual(self.install(), [])
        self.assertEqual((self.root / 'github-path').read_text().strip(), str(self.cache))

    def test_preinstalled_tools_avoid_download_and_apt(self):
        (self.root / 'system-ready').touch()
        self.assertEqual(self.install(), [])
        self.assertFalse((self.root / 'github-path').exists())

    def test_missing_ffprobe_and_failed_download_fall_back_without_caching_apt(self):
        self.cache.mkdir(parents=True)
        self.stub('ffmpeg', 'exit 0', self.cache)
        self.assertEqual(self.install(), ['download', 'apt', 'apt'])
        self.assertFalse(self.cache.exists())
        self.assertFalse((self.root / 'github-path').exists())

    def test_checksum_failure_never_extracts_or_caches_download(self):
        self.stub('curl', 'while [ "$1" != --output ]; do shift; done; shift; echo corrupt > "$1"')
        self.stub('tar', 'echo extracted >> "$HOME/calls"; exit 1')
        self.assertEqual(self.install(), ['apt', 'apt'])
        self.assertFalse(self.cache.exists())


class QualityProofTests(unittest.TestCase):
    def test_only_complete_identical_tree_suite_and_run_match(self):
        receipt = {'schema': 1, 'tree': 'tree-a', 'suite': 'smoke', 'run_id': '42'}
        self.assertTrue(proof.matches(receipt, 'tree-a', 'smoke', 42))
        for key, value in [('schema', 2), ('tree', 'tree-b'), ('suite', 'full'), ('run_id', '43')]:
            with self.subTest(key=key):
                self.assertFalse(proof.matches(receipt | {key: value}, 'tree-a', 'smoke', 42))
        self.assertFalse(proof.matches(receipt, 'tree-a', 'full', 42))

    def test_forks_failed_cancelled_and_incomplete_runs_cannot_supply_proof(self):
        run = {'event': 'pull_request', 'status': 'completed', 'conclusion': 'success',
               'head_repository': {'full_name': 'org/app'}, 'repository': {'full_name': 'org/app'}}
        self.assertTrue(proof.eligible(run, 'org/app'))
        for update in [{'head_repository': {'full_name': 'fork/app'}}, {'repository': {'full_name': 'other/app'}},
                       {'conclusion': 'failure'}, {'conclusion': 'cancelled'}, {'status': 'in_progress'},
                       {'event': 'push'}]:
            self.assertFalse(proof.eligible(run | update, 'org/app'))

    def test_lookup_requires_unexpired_matching_artifact_from_successful_ci(self):
        run = {'id': 42, 'html_url': 'https://github.com/org/app/actions/runs/42',
               'event': 'pull_request', 'status': 'completed', 'conclusion': 'success',
               'head_repository': {'full_name': 'org/app'}, 'repository': {'full_name': 'org/app'}}
        artifact = {'id': 50, 'name': 'quality-proof-smoke', 'expired': False, 'size_in_bytes': 400}
        receipt = {'schema': 1, 'tree': 'tree-a', 'suite': 'smoke', 'run_id': '42'}
        def get(path, archive=False):
            if archive: return receipt
            if '/artifacts?' in path: return {'artifacts': [artifact]}
            return {'workflow_runs': [run]}
        with patch.dict(os.environ, {'GITHUB_REPOSITORY': 'org/app'}):
            self.assertTrue(proof.lookup('tree-a', 'smoke', get))
            self.assertFalse(proof.lookup('tree-b', 'smoke', get))
            artifact['expired'] = True
            self.assertFalse(proof.lookup('tree-a', 'smoke', get))

    def test_refs_without_proof_helper_pin_source_and_run_checks(self):
        jobs = workflow('quality-gate.yml')['jobs']
        lookup = jobs['evidence']['steps'][-1]['run']
        record = next(s for s in jobs['passed']['steps'] if s.get('id') == 'receipt')['run']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(['git', 'init'], cwd=root, check=True, capture_output=True)
            subprocess.run(['git', '-c', 'user.name=stimmant', '-c', 'user.email=stimmant@stimma.ai',
                            '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-m', 'Old source fixture'],
                           cwd=root, check=True, capture_output=True)
            output = root / 'output'
            env = dict(os.environ, GITHUB_OUTPUT=str(output))
            subprocess.run(['bash', '-e', '-c', lookup], cwd=root, env=env, check=True)
            result = dict(line.split('=', 1) for line in output.read_text().splitlines())
            self.assertEqual(result['reused'], 'false')
            self.assertEqual(result['ref'], subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip())
            output.write_text('')
            subprocess.run(['bash', '-e', '-c', record], cwd=root, env=env, check=True)
            self.assertEqual(output.read_text(), '')

    def test_gate_allows_reuse_or_all_success_but_never_partial_checks(self):
        step = workflow('quality-gate.yml')['jobs']['passed']['steps'][0]
        base = dict(os.environ, EVIDENCE='success', REUSED='false', BACKEND_FAST='success',
                    BACKEND='success', FRONTEND='success', ACCEPTANCE='success',
                    DESKTOP='success', RELEASE_CLEANUP='success')
        def check(**values):
            return subprocess.run(['bash', '-c', step['run']], env=base | values).returncode
        self.assertEqual(check(), 0)
        self.assertEqual(check(REUSED='true', BACKEND_FAST='skipped', BACKEND='skipped', ACCEPTANCE='skipped'), 0)
        for key in ['BACKEND_FAST', 'BACKEND', 'FRONTEND', 'ACCEPTANCE', 'DESKTOP', 'RELEASE_CLEANUP', 'EVIDENCE']:
            self.assertNotEqual(check(**{key: 'failure'}), 0)
        self.assertNotEqual(check(REUSED='true', EVIDENCE='failure'), 0)

    def test_canary_gate_requires_fast_checks_or_reuse_and_fails_closed(self):
        step = workflow('quality-gate.yml')['jobs']['canary-gate']['steps'][0]
        base = dict(os.environ, EVIDENCE='success', REUSED='false', BACKEND_FAST='success',
                    ACCEPTANCE='success', DESKTOP='success', RELEASE_CLEANUP='success')
        def check(**values):
            return subprocess.run(['bash', '-c', step['run']], env=base | values).returncode
        self.assertEqual(check(), 0)
        self.assertEqual(check(REUSED='true', BACKEND_FAST='skipped', ACCEPTANCE='skipped'), 0)
        for key in ['BACKEND_FAST', 'ACCEPTANCE', 'DESKTOP', 'RELEASE_CLEANUP', 'EVIDENCE']:
            self.assertNotEqual(check(**{key: 'failure'}), 0)
        self.assertNotEqual(check(REUSED='true', EVIDENCE='failure'), 0)

    def test_canaries_use_fast_gate_and_backend_shards_enforce_four_minute_cap(self):
        canary = workflow('canary.yml')['jobs']
        quality = workflow('quality-gate.yml')['jobs']
        self.assertEqual(canary['quality-gate']['with']['emit_canary_gate'], 'true')
        for name in ['linux', 'linux-arm64', 'macos', 'windows', 'headless']:
            self.assertEqual(canary[name]['with']['publication_gate'], quality['canary-gate']['name'])
            self.assertEqual(
                canary[name]['with']['wait_for_quality_gate'],
                "${{ github.event_name == 'push' || inputs.publish_updates }}",
            )
        self.assertEqual(canary['linux-ready']['needs'], ['version', 'linux', 'linux-arm64'])
        self.assertIn('acceptance_runs_on', quality['canary-gate']['runs-on'])
        backend = quality['backend-tests']
        self.assertEqual(backend['strategy']['matrix']['shard'], [str(i) for i in range(1, 13)])
        self.assertEqual(backend['timeout-minutes'], '4')
        run_step = next(s for s in backend['steps'] if s.get('name') == 'Run backend tests')
        self.assertIn('not darkroom and not stress', run_step['run'])
        self.assertEqual(workflow('release.yml')['jobs']['quality-gate']['with'].get('acceptance_suite', 'smoke'), 'smoke')
        linux = workflow('linux-appimage.yml')
        update = next(s for s in linux['jobs']['linux-appimage']['steps'] if s.get('name') == 'Test packaged AppImage update cycle')
        self.assertEqual(update['if'], "inputs.channel != 'canary' || inputs.run_updater_tests")
        nightly = workflow('nightly.yml')['jobs']
        self.assertEqual(nightly['updater']['with']['run_updater_tests'], 'true')
        self.assertEqual(nightly['updater']['with']['publish_updates'], 'false')
        self.assertEqual(nightly['stress']['uses'], './.github/workflows/stress.yml')
        self.assertEqual(workflow('ci.yml')['jobs']['quality-gate']['with']['ref'], '${{ github.sha }}')

    def test_release_bake_runs_on_self_hosted_runners_and_wires_into_release_workflow(self):
        bake = workflow('bake.yml')
        self.assertEqual(bake['permissions']['statuses'], 'write')
        self.assertIn('stimma-test', bake['jobs']['plan']['runs-on'])
        self.assertIn('stimma-test', bake['jobs']['verdict']['runs-on'])
        release_jobs = workflow('release.yml')['jobs']
        self.assertEqual(release_jobs['bake']['uses'], './.github/workflows/bake.yml')
        self.assertIn("channel == 'beta'", release_jobs['bake']['if'])
        self.assertIn("channel == 'production'", release_jobs['verify-feeds']['if'])


class PublicationTests(unittest.TestCase):
    def test_ci_workflows_use_the_same_tested_tool_versions(self):
        def walk(value):
            if isinstance(value, dict):
                if 'uses' in value:
                    yield value
                for child in value.values():
                    yield from walk(child)
            elif isinstance(value, list):
                for child in value:
                    yield from walk(child)

        pins = {'astral-sh/setup-uv@': ('version', '0.13.7'),
                'actions/setup-node@': ('node-version', '22.23.4'),
                'dtolnay/rust-toolchain@': ('toolchain', '1.99.1'),
                'denoland/setup-deno@': ('deno-version', 'v2.9.8')}
        for path in (ROOT / '.github/workflows').glob('*.yml'):
            for step in walk(workflow(path.name)):
                if not step['uses'].startswith('./'):
                    self.assertRegex(step['uses'], r'^[\w.-]+/[\w.-]+@[a-f0-9]{40}$')
                for prefix, (key, version) in pins.items():
                    if step['uses'].startswith(prefix):
                        with self.subTest(workflow=path.name, action=prefix):
                            self.assertEqual(step.get('with', {}).get(key), version)

    def test_every_quality_job_respects_the_trusted_pool_and_hosted_default(self):
        jobs = workflow('quality-gate.yml')['jobs']
        for name, config in jobs.items():
            with self.subTest(job=name):
                self.assertIn('inputs.runs_on', config['runs-on'])
        for name in ['canary.yml', 'release.yml', 'build-desktop.yml']:
            self.assertIn('stimma-test', workflow(name)['jobs']['quality-gate']['with']['runs_on'])
        self.assertNotIn('runs_on', workflow('ci.yml')['jobs']['quality-gate']['with'])

    def test_browser_setup_installs_system_packages_only_after_an_unprepared_launch_failure(self):
        action = yaml.load((ROOT / '.github/actions/setup-playwright/action.yml').read_text(), Loader=yaml.BaseLoader)
        install, verify = (step['run'] for step in action['runs']['steps'])
        install_browser = 'playwright install chromium'
        install_deps = 'playwright install-deps chromium'
        with tempfile.TemporaryDirectory() as tmp:
            npx = Path(tmp) / 'npx'
            npx.write_text('#!/bin/sh\nprintf "%s %s %s\\n" "$2" "$3" "$4"\ntouch "$DEPS_READY"\n')
            npx.chmod(0o755)
            node = Path(tmp) / 'node'
            node.write_text('#!/bin/sh\necho launch\n[ "$NEEDS_DEPS" = 0 ] || [ -f "$DEPS_READY" ]\n')
            node.chmod(0o755)
            deps_ready = Path(tmp) / 'deps-ready'
            env = {**os.environ, 'PATH': tmp + os.pathsep + os.environ['PATH'],
                   'DEPS_READY': str(deps_ready)}
            result = subprocess.run(['bash', '-e', '-c', install], check=True,
                                    capture_output=True, text=True, env=env)
            self.assertEqual(result.stdout.strip(), install_browser)
            for prepared, needs_deps, expected, status in [
                ('1', '0', ['launch'], 0),
                ('1', '1', ['launch'], 1),
                ('', '0', ['launch'], 0),
                ('', '1', ['launch', install_deps, 'launch'], 0),
            ]:
                with self.subTest(prepared=prepared, needs_deps=needs_deps):
                    deps_ready.unlink(missing_ok=True)
                    result = subprocess.run(
                        ['bash', '-e', '-c', verify], capture_output=True, text=True,
                        env={**env, 'STIMMA_PREPROVISIONED': prepared, 'NEEDS_DEPS': needs_deps},
                    )
                    commands = [line for line in result.stdout.splitlines()
                                if line == 'launch' or line.startswith('playwright')]
                    self.assertEqual(commands, expected)
                    self.assertEqual(result.returncode, status)
        jobs = workflow('quality-gate.yml')['jobs']
        for name in ['frontend-tests', 'acceptance-tests']:
            steps = jobs[name]['steps']
            setup = next(s for s in steps if s.get('name') == 'Install Playwright Chromium')
            self.assertEqual(setup['uses'], './.github/actions/setup-playwright')
            self.assertTrue(any(s.get('name') == 'Prepare test scratch' for s in steps))
            cleanup = next(s for s in steps if s.get('name') == 'Clean test scratch')
            self.assertEqual(cleanup['if'], 'always()')

    def test_transient_api_failures_retry_then_return_the_actual_response(self):
        for error in [urllib.error.HTTPError('https://api.test', 500, 'temporary', {}, None),
                      urllib.error.HTTPError('https://api.test', 429, 'limited', {'Retry-After': '3'}, None),
                      urllib.error.URLError('connection reset'), TimeoutError('read timed out')]:
            with self.subTest(error=error), \
                    patch.object(gate.urllib.request, 'urlopen', side_effect=[error, io.StringIO('{"jobs": []}')]) as get, \
                    patch.object(gate.time, 'sleep') as sleep:
                self.assertEqual(gate.get_json('request', gate.time.monotonic() + 60), {'jobs': []})
                self.assertEqual(get.call_count, 2)
                sleep.assert_called_once()
                self.assertEqual(sleep.call_args.args[0], 3 if getattr(error, 'code', None) == 429 else 1)

    def test_permanent_or_malformed_api_responses_are_not_retried(self):
        for code in [401, 403, 404]:
            error = urllib.error.HTTPError('https://api.test', code, 'permanent', {}, None)
            with self.subTest(code=code), patch.object(gate.urllib.request, 'urlopen', side_effect=error) as get:
                with self.assertRaises(urllib.error.HTTPError):
                    gate.get_json('request', gate.time.monotonic() + 60)
                self.assertEqual(get.call_count, 1)
        with patch.object(gate.urllib.request, 'urlopen', return_value=io.StringIO('invalid')):
            with self.assertRaises(ValueError):
                gate.get_json('request', gate.time.monotonic() + 60)

    def test_api_retry_exhaustion_and_deadline_fail_closed(self):
        with patch.object(gate.urllib.request, 'urlopen', side_effect=urllib.error.URLError('offline')) as get, \
                patch.object(gate.time, 'sleep') as sleep:
            with self.assertRaisesRegex(TimeoutError, 'refusing publication'):
                gate.get_json('request', gate.time.monotonic() + 60)
            self.assertEqual(get.call_count, 5)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4, 8])
        with patch.object(gate.urllib.request, 'urlopen') as get:
            with self.assertRaises(TimeoutError):
                gate.get_json('request', gate.time.monotonic() - 1)
            get.assert_not_called()

    def test_only_the_requested_gate_can_authorize_publication(self):
        self.assertFalse(gate.gate_result([job()], 'Release publication permitted'))
        self.assertTrue(gate.gate_result([job(), job('Release publication permitted')], 'Release publication permitted'))
        self.assertFalse(gate.gate_result([job(status='in_progress')]))
        self.assertFalse(gate.gate_result([]))

    def test_failed_cancelled_skipped_or_ambiguous_gate_never_publishes(self):
        for conclusion in ['failure', 'cancelled', 'skipped', 'timed_out', None]:
            with self.subTest(conclusion=conclusion), self.assertRaises(RuntimeError):
                gate.gate_result([job('Release publication permitted', conclusion=conclusion)], 'Release publication permitted')
        with self.assertRaises(RuntimeError):
            gate.gate_result([job(), job()])

    def test_release_branches_and_tags_are_not_superseded_by_main(self):
        for ref in ['refs/heads/release/1.2.3', 'refs/tags/v1.2.3', 'refs/tags/v1.2.3-beta.1']:
            gate.check_source('push', ref, 'release-sha', 'release-sha', latest_main='other-sha')
        gate.check_source('workflow_dispatch', 'refs/heads/main', 'requested-sha', 'workflow-sha')

    def test_pushes_match_the_exact_commit_and_main_canaries_cannot_publish_stale_builds(self):
        with self.assertRaisesRegex(RuntimeError, 'triggering commit'):
            gate.check_source('push', 'refs/tags/v1.2.3', 'wrong', 'right')
        with self.assertRaisesRegex(RuntimeError, 'superseded'):
            gate.check_source('push', 'refs/heads/main', 'old', 'old', latest_main='new')
        gate.check_source('push', 'refs/heads/main', 'same', 'same', latest_main='same')

    def test_every_publisher_waits_before_github_assets_and_r2_uploads(self):
        for name in ['release-macos.yml', 'release-windows.yml', 'linux-appimage.yml', 'headless-package.yml']:
            with self.subTest(workflow=name):
                data = workflow(name)
                self.assertEqual(data['on']['workflow_call']['inputs']['publication_gate']['default'], 'Quality gate passed')
                steps = next(iter(data['jobs'].values()))['steps']
                wait = next(i for i, s in enumerate(steps) if s.get('name') == 'Wait for matching quality gate')
                self.assertEqual(steps[wait]['if'], 'inputs.wait_for_quality_gate')
                self.assertEqual(steps[wait]['env']['STIMMA_PUBLICATION_GATE'], '${{ inputs.publication_gate }}')
                publishes = [i for i, s in enumerate(steps) if s.get('name', '').startswith('Publish ')]
                self.assertTrue(publishes)
                self.assertTrue(all(wait < i for i in publishes))

    def test_release_builds_overlap_tests_but_wait_for_tested_tag(self):
        jobs = workflow('release.yml')['jobs']
        self.assertEqual(jobs['quality-gate']['with']['runs_on'], '["self-hosted","linux","x64","stimma-test"]')
        self.assertEqual(jobs['release-ref']['needs'], ['release-meta', 'quality-gate'])
        for name in ['macos', 'windows', 'linux', 'linux-arm64', 'headless']:
            with self.subTest(job=name):
                build = jobs[name]
                self.assertEqual(build['needs'], 'release-meta')
                self.assertEqual(build['with']['ref'], '${{ needs.release-meta.outputs.ref }}')
                self.assertEqual(build['with']['version'], '${{ needs.release-meta.outputs.version }}')
                self.assertEqual(build['with']['publication_gate'], jobs['release-ref']['name'])
                self.assertEqual(build['with']['wait_for_quality_gate'], 'true')
                self.assertEqual(build['with']['publish_updates'], '${{ !inputs.validate_only }}')
                if name != 'headless':
                    self.assertEqual(build['with']['publish_github_release'], '${{ !inputs.validate_only }}')

    def test_version_preview_does_not_tag_and_actual_tag_requires_planned_version(self):
        jobs = workflow('release.yml')['jobs']
        preview = next(s for s in jobs['release-meta']['steps'] if s.get('id') == 'version')['run']
        self.assertIn('--dry-run', preview)
        final = next(s for s in jobs['release-ref']['steps'] if s.get('id') == 'release')['run']
        self.assertIn('--expected-tag "$tag"', final)
        self.assertIn('git rev-parse "$tag^{commit}"', final)
        self.assertIn('needs.quality-gate.result', jobs['release-ref']['if'])

    def test_manual_builds_pin_source_and_keep_external_prs_hosted(self):
        jobs = workflow('build-desktop.yml')['jobs']
        self.assertIn('stimma-test', jobs['quality-gate']['with']['runs_on'])
        for name in ['macos', 'windows', 'linux', 'linux-arm64']:
            self.assertEqual(jobs[name]['needs'], 'source')
            self.assertEqual(jobs[name]['with']['ref'], '${{ needs.source.outputs.ref }}')
            self.assertEqual(jobs[name]['with']['wait_for_quality_gate'], '${{ !inputs.skip_quality_gate }}')
        self.assertNotIn('runs_on', workflow('ci.yml')['jobs']['quality-gate']['with'])
        self.assertEqual(workflow('quality-gate.yml')['on']['workflow_call']['inputs']['runs_on']['default'], '"ubuntu-24.04"')

    def test_publication_requires_frontend_regressions_and_all_acceptance_lanes(self):
        jobs = workflow('quality-gate.yml')['jobs']
        final = jobs['passed']
        self.assertIn('frontend-tests', final['needs'])
        check = final['steps'][0]
        self.assertEqual(check['env']['FRONTEND'], '${{ needs.frontend-tests.result }}')
        self.assertIn('test "$FRONTEND" = success', check['run'])
        self.assertEqual(jobs['frontend-tests']['strategy']['matrix']['shard'], ['1', '2', '3'])
        frontend = next(s for s in jobs['frontend-tests']['steps'] if s.get('name') == 'Run frontend regression tests')
        self.assertIn('--test-shard=${{ matrix.shard }}/3', frontend['run'])
        self.assertEqual(jobs['acceptance-tests']['strategy']['matrix']['lane'], ['desktop', 'phone-1', 'phone-2', 'phone-3'])
        phone = next(s for s in jobs['acceptance-tests']['steps'] if s.get('name') == 'Run phone lane (route audit)')
        self.assertIn('STIMMA_ACCEPTANCE_PHONE_SHARD="${LANE#phone-}/3"', phone['run'])

    def test_headless_workers_have_separate_capability_and_unique_docker_images(self):
        job = workflow('headless-package.yml')['jobs']['package']
        matrix = job['strategy']['matrix']['include']
        self.assertEqual(len(matrix), 2)
        for row in matrix:
            self.assertIn('stimma-headless', row['runs_on'])
            self.assertNotIn('stimma-build', row['runs_on'])
        self.assertIn('github.run_id', job['env']['BOOTSTRAP_IMAGE'])
        self.assertIn('github.run_attempt', job['env']['BOOTSTRAP_IMAGE'])
        self.assertFalse(any('apt-get' in s.get('run', '') for s in job['steps']))

    def test_cli_preview_is_read_only_even_with_uncommitted_changes(self):
        before = subprocess.check_output(['git', 'tag', '--list'], cwd=ROOT)
        cli = ROOT / 'tools/stimma'
        result = subprocess.run([str(cli), 'tag', 'beta', '99.98.97', '--dry-run'], check=False, cwd=ROOT,
                                capture_output=True, text=True, env={**os.environ, 'NO_COLOR': '1'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout.strip(), r'^v99\.98\.97-beta\.\d+$')
        mismatch = subprocess.run([str(cli), 'tag', 'beta', '99.98.97', '--dry-run', '--expected-tag', 'v99.98.97-beta.999999'],
                                  check=False, cwd=ROOT, capture_output=True, text=True)
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn('Beta tags changed', mismatch.stderr)
        self.assertEqual(before, subprocess.check_output(['git', 'tag', '--list'], cwd=ROOT))

    def test_cli_creates_only_the_expected_tag_at_head_in_a_local_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, origin = root / 'repo', root / 'origin.git'
            subprocess.run(['git', 'init', '--bare', str(origin)], check=True, capture_output=True)
            repo.mkdir()
            subprocess.run(['git', 'init', '-b', 'main'], cwd=repo, check=True, capture_output=True)
            for key, value in [('user.name', 'stimmant'), ('user.email', 'stimmant@stimma.ai'),
                               ('commit.gpgsign', 'false'), ('tag.gpgsign', 'false')]:
                subprocess.run(['git', 'config', key, value], cwd=repo, check=True)
            (repo / 'tools').mkdir()
            for name in ['stimma', 'stimma.ts', 'release-tags.ts', 'desktop-identity.ts', 'bake-gate.ts']:
                shutil.copy2(ROOT / 'tools' / name, repo / 'tools' / name)
            subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
            subprocess.run(['git', 'commit', '-m', 'Release tooling fixture'], cwd=repo, check=True, capture_output=True)
            subprocess.run(['git', 'remote', 'add', 'origin', str(origin)], cwd=repo, check=True)
            subprocess.run(['git', 'tag', '-a', 'v1.2.3-beta.1', '-m', 'Fixture'], cwd=repo, check=True)
            cli = repo / 'tools/stimma'
            args = [str(cli), 'tag', 'beta', '1.2.3']
            preview = subprocess.run([*args, '--dry-run'], cwd=repo, check=True, capture_output=True, text=True)
            self.assertEqual(preview.stdout.strip(), 'v1.2.3-beta.2')
            refused = subprocess.run([*args, '--expected-tag', 'v1.2.3-beta.3'], cwd=repo,
                                     check=False, capture_output=True, text=True)
            self.assertNotEqual(refused.returncode, 0)
            self.assertEqual(subprocess.check_output(['git', '--git-dir', str(origin), 'tag', '--list']), b'')
            created = subprocess.run([*args, '--expected-tag', 'v1.2.3-beta.2'], cwd=repo,
                                     check=False, capture_output=True, text=True)
            self.assertEqual(created.returncode, 0, created.stderr)
            expected = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo)
            actual = subprocess.check_output(['git', '--git-dir', str(origin), 'rev-parse', 'v1.2.3-beta.2^{commit}'])
            self.assertEqual(actual, expected)
            refused_again = subprocess.run([*args, '--expected-tag', 'v1.2.3-beta.2'], cwd=repo,
                                           check=False, capture_output=True, text=True)
            self.assertNotEqual(refused_again.returncode, 0)
            self.assertEqual(subprocess.check_output(['git', '--git-dir', str(origin), 'tag', '--list']), b'v1.2.3-beta.2\n')


class DeferredCanaryNotarizationTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.inputs = self.root / 'input'
        self.inputs.mkdir()
        self.archive = self.inputs / 'Canary.zip'
        self.archive.write_bytes(b'original signed updater archive')
        self.output = self.root / 'result'
        self.calls = []
        self.bundle_id = 'ai.stimma.stimma.canary'
        self.status = 'Accepted'
        self.wait_code = 0
        self.wait_timeout = False
        self.staple_code = 0
        self.credentials = {'APPLE_ID': 'notary-user', 'APPLE_PASSWORD': 'secret-password', 'APPLE_TEAM_ID': 'team-id'}
        self.env = patch.dict(os.environ, self.credentials)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.process = patch.object(notary.subprocess, 'run', side_effect=self.command)
        self.process.start()
        self.addCleanup(self.process.stop)

    def command(self, args, **kwargs):
        self.calls.append(args)
        stdout, stderr, code = '', '', 0
        if args[:3] == ['ditto', '-x', '-k']:
            contents = Path(args[-1]) / 'Stimma Canary.app/Contents'
            contents.mkdir(parents=True)
            with (contents / 'Info.plist').open('wb') as fh:
                plistlib.dump({'CFBundleIdentifier': self.bundle_id,
                              'CFBundleShortVersionString': '1.0.18-canary.1'}, fh)
        elif args[:3] == ['xcrun', 'notarytool', 'submit']:
            stdout = json.dumps({'id': '12345678-1234-1234-1234-123456789abc'})
        elif args[:3] == ['xcrun', 'notarytool', 'wait']:
            self.assertTrue((self.output / 'receipt.json').exists())
            if self.wait_timeout:
                raise subprocess.TimeoutExpired(args, 1000)
            stdout = json.dumps({'status': self.status})
            code = self.wait_code
        elif args[:3] == ['xcrun', 'notarytool', 'log']:
            stdout = json.dumps({'status': self.status})
        elif args[:3] == ['xcrun', 'stapler', 'staple']:
            code = self.staple_code
            stderr = 'error for secret-password' if code else ''
        elif args[:3] == ['ditto', '-c', '-k']:
            Path(args[-1]).write_bytes(b'stapled copy')
        return subprocess.CompletedProcess(args, code, stdout, stderr)

    def test_acceptance_precedes_stapling_and_never_rewrites_input(self):
        notary.notarize(self.inputs, self.output)
        self.assertEqual(self.archive.read_bytes(), b'original signed updater archive')
        self.assertEqual((self.output / 'stapled-Canary.zip').read_bytes(), b'stapled copy')
        actions = [args[2] for args in self.calls if args[0] == 'xcrun']
        self.assertEqual(actions, ['submit', 'wait', 'staple', 'validate'])
        self.assertNotIn('--wait', next(args for args in self.calls if args[:3] == ['xcrun', 'notarytool', 'submit']))
        self.calls.clear()
        notary.notarize(self.inputs, self.output)
        self.assertFalse(any(args[:3] == ['xcrun', 'notarytool', 'submit'] for args in self.calls))
        self.archive.write_bytes(b'different build')
        with self.assertRaisesRegex(RuntimeError, 'different archive'):
            notary.notarize(self.inputs, self.output)

    def test_rejection_preserves_receipt_and_cannot_produce_stapled_archive(self):
        self.status = 'Invalid'
        with self.assertRaisesRegex(RuntimeError, 'did not accept'):
            notary.notarize(self.inputs, self.output)
        self.assertTrue((self.output / 'receipt.json').exists())
        self.assertTrue((self.output / 'log.json').exists())
        self.assertFalse(any(args[:2] == ['xcrun', 'stapler'] for args in self.calls))
        self.assertFalse((self.output / 'stapled-Canary.zip').exists())
        self.wait_code = 69
        with self.assertRaisesRegex(RuntimeError, 'Apple wait failed'):
            notary.notarize(self.inputs, self.output)

    def test_timeout_keeps_submission_for_resume_without_exposing_auth_arguments(self):
        self.wait_timeout = True
        with self.assertRaisesRegex(RuntimeError, 'timed out') as error:
            notary.notarize(self.inputs, self.output)
        for credential in self.credentials.values():
            self.assertNotIn(credential, str(error.exception))
        self.assertTrue((self.output / 'receipt.json').exists())
        self.assertFalse((self.output / 'stapled-Canary.zip').exists())
        self.wait_timeout = False
        self.calls.clear()
        notary.notarize(self.inputs, self.output)
        self.assertFalse(any(args[:3] == ['xcrun', 'notarytool', 'submit'] for args in self.calls))

    def test_wrong_channel_cannot_be_submitted_and_stapling_failure_redacts_credentials(self):
        self.bundle_id = 'ai.stimma.stimma.beta'
        with self.assertRaisesRegex(RuntimeError, 'only canary'):
            notary.notarize(self.inputs, self.output)
        self.assertFalse(any(args[:2] == ['xcrun', 'notarytool'] for args in self.calls))
        self.bundle_id = 'ai.stimma.stimma.canary'
        self.staple_code = 1
        with self.assertRaisesRegex(RuntimeError, r'Stapler staple failed: error for \*\*\*'):
            notary.notarize(self.inputs, self.output)
        self.assertFalse((self.output / 'stapled-Canary.zip').exists())

    def test_followup_is_independent_and_only_consumes_a_trusted_main_push(self):
        build = workflow('release-macos.yml')['jobs']['release-macos']
        policy = build['env']['STIMMA_DEFER_NOTARIZATION']
        for guard in ["github.event_name == 'push'", "github.ref == 'refs/heads/main'", "inputs.channel == 'canary'",
                      "vars.CANARY_ASYNC_NOTARIZATION != 'false'"]:
            self.assertIn(guard, policy)
        steps = build['steps']
        index = lambda name: next(i for i, step in enumerate(steps) if step.get('name') == name)
        self.assertLess(index('Archive canary notarization input'), index('Publish updater artifacts to Cloudflare R2'))
        archive = steps[index('Archive canary notarization input')]
        self.assertEqual(archive['with']['name'], 'canary-macos-notary-input-${{ github.run_attempt }}')
        followup = workflow('canary-macos-notarize.yml')
        self.assertNotIn('concurrency', followup)
        self.assertEqual(followup['on']['workflow_run']['branches'], ['main'])
        self.assertEqual(followup['on']['workflow_run']['types'], ['completed'])
        job = followup['jobs']['notarize']
        self.assertIn("workflow_run.event == 'push'", job['if'])
        self.assertIn('workflow_run.head_repository.full_name == github.repository', job['if'])
        download = next(s for s in job['steps'] if s.get('name') == 'Download exact signed canary')
        self.assertEqual(download['with']['run-id'], '${{ github.event.workflow_run.id }}')
        self.assertEqual(download['with']['name'], 'canary-macos-notary-input-${{ github.event.workflow_run.run_attempt }}')
        self.assertEqual(job['runs-on'], 'macos-15')


class OldProfileFixtureTests(unittest.TestCase):
    def test_fixture_config_uses_pinned_legacy_schema_not_head_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'data'
            with patch.object(
                build_old_profile,
                'seed_profile',
                side_effect=lambda _b, _p, pid, rev: {'profile_id': pid, 'seeded_revision': rev},
            ):
                build_old_profile.build_fixture(data_dir, ROOT / 'backend')
            cfg = yaml.safe_load((data_dir / 'config.yaml').read_text(encoding='utf-8'))
            self.assertEqual(
                set(cfg.keys()),
                {'profiles', 'llms', 'clip', 'face_detection', 'server'},
            )
            self.assertEqual([p['id'] for p in cfg['profiles']], ['default', 'bake-secondary'])
            for profile in cfg['profiles']:
                self.assertEqual([m['name'] for m in profile['markers']], ['favorite', 'library'])


if __name__ == '__main__':
    unittest.main()
