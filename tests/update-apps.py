#!/usr/bin/env python3
"""Offline regression tests. All Proxmox, network and guest commands are mocked."""
import json
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
UPDATER = ROOT / 'tools/pve/update-apps.sh'

MOCK_PCT = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
root = pathlib.Path(os.environ['MOCK_ROOT'])
a = sys.argv[1:]
with (root / 'calls').open('a') as f: f.write(json.dumps(a) + '\n')
if a[0] == 'list':
    raise SystemExit('unscoped discovery forbidden')
if len(a) < 2 or not 100 <= int(a[1]) <= 200:
    raise SystemExit('disallowed container lookup')
state = json.loads((root / 'state').read_text())
if a[0] == 'config':
    print('hostname: fixture\nostype: debian\ntags: community-script')
    for k in ('cores', 'memory'):
        if k in state: print(f'{k}: {state[k]}')
elif a[0] == 'status':
    print('status: ' + os.environ.get('MOCK_STATUS', 'running'))
elif a[0] == 'set':
    if os.environ.get('MOCK_IGNORE_RESIZE'): raise SystemExit(0)
    if os.environ.get('MOCK_RESTORE_FAIL') and a[2:] == ['--cores', '1']:
        raise SystemExit('mock restoration failure')
    for i in range(2, len(a), 2):
        key, val = a[i:i+2]
        if key == '--delete': state.pop(val, None)
        else: state[key[2:]] = int(val)
        # A failed command may have applied the first option.
        if os.environ.get('MOCK_RESIZE_FAIL') and val == '2':
            (root / 'state').write_text(json.dumps(state))
            raise SystemExit('mock partial resize failure')
    (root / 'state').write_text(json.dumps(state))
elif a[0] == 'exec':
    cmd = a[3:]
    if cmd == ['cat', '/usr/bin/update']:
        print('export UPDATE_SCRIPT_NAME="homepage"')
    elif cmd == ['uname', '-m']:
        print('x86_64')
    elif len(cmd) == 3 and cmd[:2] == ['sh', '-c']:
        code = cmd[2]
        if '/etc/os-release' in code: print('debian')
        elif 'df -Pk /' in code: print(os.environ.get('MOCK_DISK', '50% 1048576'))
        elif code.startswith('nproc;'):
            probes = root / 'probes'
            n = int(probes.read_text()) + 1 if probes.exists() else 1
            probes.write_text(str(n))
            if os.environ.get('MOCK_INVISIBLE') or n <= int(os.environ.get('MOCK_DELAY', '0')):
                print('1\n1024')
            else: print(str(state.get('cores', 8)) + '\n' + str(state.get('memory', 512)))
        elif os.environ.get('MOCK_ALLOW_UPDATE') and '/usr/bin/update' in code: raise SystemExit(1)
        elif os.environ.get('MOCK_ALLOW_UPDATE') and '.errinfo' in code: pass
        else: raise SystemExit('unexpected guest command: ' + repr(cmd))
    elif len(cmd) == 3 and cmd[:2] == ['bash', '-c'] and cmd[2].startswith('cat $HOME/.'):
        print('1.0.0')
    elif os.environ.get('MOCK_ALLOW_UPDATE'):
        if cmd and cmd[0] == 'touch': pass
        elif cmd[:2] == ['bash', '-c'] and 'update;' in cmd[2]:
            print('mock app update result')
            raise SystemExit(int(os.environ.get('MOCK_UPDATE_EXIT', '0')))
        elif cmd and cmd[0] == '[': raise SystemExit(1)
        else: raise SystemExit('unexpected simulated update command: ' + repr(cmd))
    else: raise SystemExit('guest mutation or unexpected command: ' + repr(cmd))
else:
    raise SystemExit('host mutation or unexpected command: ' + repr(a))
'''


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'state').write_text(json.dumps({'cores': 1, 'memory': 1024}))
        (self.root / 'calls').touch()
        self.env = dict(os.environ, MOCK_ROOT=str(self.root),
                        PATH=str(self.root) + ':' + os.environ['PATH'], TERM='dumb')
        self.write_command('pct', MOCK_PCT)
        self.write_command('nproc', '#!/bin/sh\necho 128\n')
        self.write_command('curl', '''#!/bin/bash
[[ " $* " == *' -o /dev/null '* ]] && exit 0
case "${*: -1}" in
  */core/core.func)
    echo 'msg_info() { echo "$*"; }; msg_ok() { echo "$*"; }; msg_error() { echo "$*" >&2; }';;
  */api/api.func) :;;
  */ct/homepage.sh) cat "$FIXTURE_ROOT/ct/homepage.sh";;
  */releases/latest) echo '{"tag_name": "v2.0.0"}';;
  *) echo "unexpected fetch: $*" >&2; exit 1;;
esac
''')
        self.env['FIXTURE_ROOT'] = str(ROOT)
        self.env['REAL_AWK'] = shutil.which('awk')
        self.write_command('awk', '''#!/bin/bash
if [[ "${*: -1}" == /proc/meminfo && "$1" == *MemAvailable* ]]; then
  echo 16384
else
  exec "$REAL_AWK" "$@"
fi
''')
        self.write_command('clear', '#!/bin/sh\nexit 0\n')

    def write_command(self, name, content):
        p = self.root / name
        p.write_text(content)
        p.chmod(0o755)

    def bash(self, body, *, ok=True, **env):
        prefix = '''source "$FIXTURE_ROOT/tools/pve/update-apps.sh"
log_write() { printf '%s\\n' "$*" >>"$MOCK_ROOT/log"; }
LOG_DIR="$MOCK_ROOT"
resource_touched=()
active_container=""
guest_os=debian
guest_arch=x86_64
container=128
build_cpu=2
build_ram=4096
requirement_source=fixture
sleep() { :; }
'''
        result = subprocess.run(['bash', '-e', '-c', prefix + body],
                                env=dict(self.env, **env), text=True, capture_output=True)
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def state(self):
        return json.loads((self.root / 'state').read_text())

    def calls(self):
        return [json.loads(line) for line in (self.root / 'calls').read_text().splitlines()]

    def test_os_requirements(self):
        self.bash('''
for row in 'alpine 1 256' 'ubuntu 4 6144' 'debian 4 6144'; do
  read -r os cpu ram <<<"$row"
  read_requirements "$(cat "$FIXTURE_ROOT/ct/vaultwarden.sh")" "$os"
  [[ "$build_cpu $build_ram" == "$cpu $ram" ]]
done
read_requirements "$(cat "$FIXTURE_ROOT/ct/homepage.sh")" debian
[[ "$build_cpu $build_ram" == '2 4096' ]]
! read_requirements "$(cat "$FIXTURE_ROOT/ct/homepage.sh")" alpine
''')

    def test_legacy_literals_and_ambiguous_requirements(self):
        self.bash('''
text='var_cpu="${var_cpu:-2}"
var_ram="${var_ram:-4096}"'
read_requirements "$text" debian
[[ "$build_cpu $build_ram" == '2 4096' ]]
! read_requirements "$text
var_cpu=1" debian
! read_requirements 'var_cpu="${var_cpu:-oops}"' debian
! read_requirements 'var_update_cpu_debian=2
var_update_cpu_debian=4
var_update_ram_debian=4096' debian
! read_requirements 'var_update_cpu_debian=2
var_update_cpu_debian=oops
var_update_ram_debian=4096' debian
! read_requirements 'var_cpu="${var_cpu:-$(touch /should-never-exist)}"' debian
''')

    def test_entire_selection_rejected_before_lookup(self):
        self.bash('''
var_max_ctid=200
var_container=116,201
! discover_containers
var_container=116,0200
! discover_containers
var_container=116,128
validate_scope
discover_containers
''')
        self.assertEqual({call[1] for call in self.calls()}, {'116', '128'})

    def test_resize_and_exact_restore(self):
        self.bash('''prepare_resources 128
[[ "$target_cpu $target_ram" == '2 4096' ]]
restore_resources
[[ ! -e "$MOCK_ROOT/resource-128.recovery" ]]
''')
        self.assertEqual(self.state(), {'cores': 1, 'memory': 1024})

    def test_never_reduce_existing_dimension(self):
        (self.root / 'state').write_text(json.dumps({'cores': 8, 'memory': 1024}))
        self.bash('prepare_resources 128; restore_resources')
        self.assertFalse(any('--cores' in c for c in self.calls()))
        self.assertEqual(self.state(), {'cores': 8, 'memory': 1024})

    def test_absent_and_unlimited_cpu_preserved(self):
        for cpu in (None, 0):
            state = {'memory': 1024}
            if cpu is not None:
                state['cores'] = cpu
            (self.root / 'state').write_text(json.dumps(state))
            # A configured zero means unlimited in the host mock too.
            self.bash('''visible_resources() { visible_cpu=8; visible_ram=4096; }
prepare_resources 128
restore_resources''')
            self.assertEqual(self.state(), state)
        self.assertFalse(any('--cores' in c for c in self.calls()))

    def test_absent_memory_restored_by_deletion(self):
        (self.root / 'state').write_text(json.dumps({'cores': 2}))
        self.bash('prepare_resources 128; restore_resources')
        self.assertEqual(self.state(), {'cores': 2})
        self.assertIn(['set', '128', '--delete', 'memory'], self.calls())

    def test_partial_resize_failure_is_restored(self):
        self.bash('''! prepare_resources 128
[[ "$preflight_error" == *'partial resize failure'* ]]
restore_resources''', MOCK_RESIZE_FAIL='1')
        self.assertEqual(self.state(), {'cores': 1, 'memory': 1024})

    def test_config_readback_mismatch_prevents_update(self):
        self.bash('''! prepare_resources 128
[[ "$preflight_error" == *'readback mismatch'* ]]
restore_resources''', MOCK_IGNORE_RESIZE='1')
        self.assertEqual(self.state(), {'cores': 1, 'memory': 1024})

    def test_delayed_visibility(self):
        self.bash('prepare_resources 128; restore_resources', MOCK_DELAY='2')
        self.assertEqual((self.root / 'probes').read_text(), '3')

    def test_visibility_failure_prevents_update_and_restores(self):
        self.bash('''! prepare_resources 128
[[ "$preflight_error" == *'after 10 probes'* ]]
restore_resources''', MOCK_INVISIBLE='1')
        self.assertEqual((self.root / 'probes').read_text(), '10')
        self.assertEqual(self.state(), {'cores': 1, 'memory': 1024})

    def test_failed_restoration_retains_record(self):
        self.bash('''prepare_resources 128
! restore_resources
[[ -s "$MOCK_ROOT/resource-128.recovery" ]]''', MOCK_RESTORE_FAIL='1')
        self.assertIn('RESTORE-FAILED', (self.root / 'log').read_text())

    def test_concurrent_operator_change_preserved(self):
        self.bash('''prepare_resources 128
pct set 128 --cores 6
! restore_resources
[[ -s "$MOCK_ROOT/resource-128.recovery" ]]''')
        self.assertEqual(self.state(), {'cores': 6, 'memory': 1024})

    def test_recovery_record_blocks_new_resize(self):
        (self.root / 'resource-128.recovery').write_text('operator review needed')
        self.bash('! prepare_resources 128; restore_resources')
        self.assertFalse(any(c[0] == 'set' for c in self.calls()))
        self.assertTrue((self.root / 'resource-128.recovery').exists())

    def test_invalid_resource_configuration(self):
        for value in ('oops', -1, '99999999999999999999'):
            (self.root / 'state').write_text(json.dumps({'cores': value, 'memory': 1024}))
            self.bash('! prepare_resources 128; restore_resources')
        self.assertFalse(any(c[0] == 'set' for c in self.calls()))

    def test_insufficient_headroom(self):
        self.bash('var_host_reserve_mb=999999999; ! prepare_resources 128; restore_resources')
        self.assertFalse(any(c[0] == 'set' for c in self.calls()))

    def test_disk_boundary_and_label(self):
        self.bash('disk_preflight 128', MOCK_DISK='80% 1048576')
        self.bash('''! disk_preflight 128
[[ "$preflight_error" == *'Filesystem / used=81%'* ]]
[[ "$preflight_error" != *'/boot'* ]]''', MOCK_DISK='81% 1048576')
        self.bash('! disk_preflight 128', MOCK_DISK='invalid')
        self.assertFalse(any(c[0] == 'set' for c in self.calls()))

    def test_failure_and_signal_cleanup(self):
        for ending, expected in [('exit 42', 42), ('kill -TERM $$', 143), ('kill -INT $$', 130),
                                 ('kill -HUP $$', 129)]:
            result = self.bash('''
service=homepage
print_summary() { :; }
trap cleanup_resources EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
trap 'exit 129' HUP
prepare_resources 128
''' + ending, ok=False)
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertEqual(self.state(), {'cores': 1, 'memory': 1024})
            self.assertFalse((self.root / 'resource-128.recovery').exists())

    def test_result_counts_one_outcome_per_container(self):
        result = self.bash('''
LOG_FILE=/dev/null
log_result 116 vaultwarden OK updated
log_result 128 homepage SKIPPED preflight
log_result 128 homepage RESTORE-FAILED recovery
log_result 130 jellyseerr FAILED update
print_summary
''')
        self.assertIn('OK=1 SKIPPED=0 FAILED=1 RESTORE-FAILED=1', result.stdout)

    def test_full_dry_run_has_only_scoped_reads(self):
        for name in ('mkdir', 'mktemp', 'touch', 'chmod', 'rm'):
            self.write_command(name, '#!/bin/sh\necho mutation >> "$MOCK_ROOT/unexpected"\nexit 1\n')
        for state in ('running', 'stopped'):
            result = subprocess.run(['bash', str(UPDATER)], text=True, capture_output=True,
                                    env=dict(self.env, var_container='116,128', var_max_ctid='200',
                                             var_dry_run='yes', var_skip_confirm='yes', MOCK_STATUS=state))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('No containers were modified', result.stdout)
            if state == 'running':
                self.assertIn('required CPU=2 RAM=4096', result.stdout)
                self.assertIn('Proposed cores=2 (0=unlimited) memory=4096', result.stdout)
                self.assertIn('1.0.0 → 2.0.0', result.stdout)
            else:
                self.assertIn('SKIPPED=2', result.stdout)
        self.assertTrue(all(c[0] in ('config', 'status', 'exec') for c in self.calls()))
        self.assertEqual({c[1] for c in self.calls()}, {'116', '128'})
        self.assertFalse((self.root / 'unexpected').exists())
        self.assertEqual(self.state(), {'cores': 1, 'memory': 1024})

    def test_bounded_automatic_discovery(self):
        runtime = self.root / 'preflight.sh'
        runtime.write_text(UPDATER.read_text().replace('/etc/pve/lxc/', '$MOCK_ROOT/lxc/'))
        (self.root / 'lxc').mkdir()
        for cid in (128, 201):
            (self.root / 'lxc' / f'{cid}.conf').touch()
        result = subprocess.run(['bash', str(runtime)], text=True, capture_output=True,
                                env=dict(self.env, var_container='all_running', var_max_ctid='200',
                                         var_dry_run='yes', var_skip_confirm='yes'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('required CPU=2 RAM=4096', result.stdout)
        self.assertEqual({c[1] for c in self.calls()}, {'128'})

    def test_structured_log_redaction(self):
        result = self.bash("safe_log_text 'password=hunter2 token=abc Bearer abcd.123 secret=hidden'")
        self.assertNotIn('hunter2', result.stdout)
        self.assertNotIn('abc', result.stdout)
        self.assertNotIn('hidden', result.stdout)
        self.assertEqual(result.stdout.count('[REDACTED]'), 4)

    def test_full_update_success_failure_and_guard_outcomes(self):
        # Redirect only the production log directory into this test's isolated directory.
        runtime = self.root / 'update-apps.sh'
        runtime.write_text(UPDATER.read_text().replace(
            'LOG_DIR="/usr/local/community-scripts/update_apps"', 'LOG_DIR="$MOCK_ROOT"'))
        for code, expected in [('0', 'OK'), ('42', 'FAILED'), ('113', 'SKIPPED'), ('114', 'SKIPPED')]:
            result = subprocess.run(['bash', str(runtime)], text=True, capture_output=True,
                                    env=dict(self.env, var_container='128', var_max_ctid='200',
                                             var_skip_confirm='yes', var_backup='no',
                                             var_unattended='yes', var_auto_reboot='no',
                                             MOCK_ALLOW_UPDATE='1', MOCK_UPDATE_EXIT=code))
            self.assertEqual(result.returncode, 42 if code == '42' else 0, result.stderr)
            self.assertIn(expected, result.stdout)
            self.assertIn('mock app update result', result.stdout)
            self.assertNotIn('/boot', result.stdout)
            self.assertEqual(self.state(), {'cores': 1, 'memory': 1024})
            self.assertFalse((self.root / 'resource-128.recovery').exists())

    def test_full_dry_run_rejects_boundary_before_any_command(self):
        result = subprocess.run(['bash', str(UPDATER)], text=True, capture_output=True,
                                env=dict(self.env, var_container='116,201', var_max_ctid='200',
                                         var_dry_run='yes', var_skip_confirm='yes'))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.calls(), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
