# Updating apps: resource handling and preflight

`update-apps.sh` can inspect running containers without starting or modifying them:

```bash
var_container=116,128 var_max_ctid=200 var_dry_run=yes var_skip_confirm=yes \
  bash tools/pve/update-apps.sh
```

This mode reads container configuration, the update entrypoint, OS, root filesystem
usage and installed version markers, and queries app sources and release APIs.
It does not load downloaded shell code, send telemetry, write logs or temporary
host files, repair entrypoints, start/shut down guests, resize resources, or update
apps. Stopped containers and templates are skipped. Version detection remains a
best-effort inspection of a literal `check_for_gh_release` call; apps using other
update mechanisms can report an unknown version.

Explicit selections are validated in full before the first container lookup.
They bypass broad discovery and tag filtering. With `var_max_ctid=200`, automatic
selection probes only individual local configuration paths for IDs 100 through
200; it never uses `pct list`. Without a boundary, automatic selection retains
normal unrestricted discovery. Set the boundary on every invocation where it is
required, including scheduled runs. It is not enabled globally by default.

## Requirements

Vaultwarden and Homepage define literal OS-specific metadata in their app scripts:

```bash
var_update_cpu_debian=4
var_update_ram_debian=6144
var_update_os_ubuntu=debian
```

CPU values are positive core counts; RAM values are positive MiB. OS names match
`ID` from the guest's `/etc/os-release`; an optional literal alias shares the same
requirements between OSes. Aliases resolve once. The app uses these same numeric
variables for its defaults. These requirements currently apply to all supported
architectures; architecture is recorded in update logs.

The updater reads these declarations as text. It never executes app code to
inspect requirements. Duplicate, missing or malformed declarations cause a clear
skip. During migration, apps without metadata can use exactly one literal numeric
`var_cpu="${var_cpu:-N}"` and `var_ram="${var_ram:-N}"` default each. Conditional
or computed defaults are rejected rather than guessed. Apps with requirements
that depend on architecture or installation mode need an extended metadata
contract before automatic resizing can support those differences.

## Update lifecycle

Normal update mode can start stopped guests, repair retired update URLs, perform
backups if requested, change CPU/RAM limits, and run application updates. It is a
mutating operation for the operator to review and execute.

Before resizing, root usage above 80% causes a skip; exactly 80% passes. The log
identifies `/`, percentage used, and available KiB. This conservative guard does
not delete data, expand disks, or override the app's own subsequent storage check.

For finite resource limits, the updater independently selects the greater of the
original allocation and the requirement. Absent/zero CPU limits remain unlimited.
Absent memory uses Proxmox's 512 MiB default for planning. Only changed properties
are submitted to `pct set`; original absence is restored with `--delete`.

The host must have sufficient CPUs and available RAM for the requested increase,
plus `var_host_reserve_mb` (default 1024 MiB). A host lock serializes temporary
resizes by this updater. This is a headroom check, not a physical memory
reservation: other workloads can consume memory during the build.

A resize must succeed, match configuration readback, and become visible through
`nproc` and `/proc/meminfo` inside the guest. Visibility is checked up to ten times,
with a three-second timeout on each probe and one second between probes. Failure
skips the update and attempts restoration, including after a partially applied
resize command. Resource-setting commands have a 30-second timeout.

Normal completion, update failure, EXIT, HUP, INT and TERM trigger restoration.
Restoration compares each changed property against its requested temporary value
before changing it, preserves detected operator changes, and verifies readback.
This comparison is best effort: it cannot detect an operator setting the same
value or eliminate a race between a config read and `pct set`. Avoid concurrent
manual resource changes while the updater runs.

## Logs and recovery

Normal runs write private logs and resource recovery records under
`/usr/local/community-scripts/update_apps/`. Logs include requirement source,
original/temporary resources, guest visibility, disk readings, update exit status,
and restoration outcome. Common credential assignments are redacted. Raw app
output is shown on the terminal rather than copied wholesale into persistent logs.
The summary counts each container once and is also printed on early exit.

Before resizing, a `resource-<CTID>.recovery` record saves original settings,
temporary settings and process ID. Successful, verified restoration removes it.
A remaining record blocks further updates of that container until an operator
reviews the configuration and resolves the record. It never automatically replays
saved settings. SIGKILL, host failure and storage failure can prevent cleanup;
application changes themselves are not rolled back by resource restoration.

## Source revisions

`var_app_source` controls the base HTTPS URL used to inspect app scripts; it can
end in a reviewed Git commit. The log records that URL and a SHA-256 digest of the
inspected script text (with trailing newlines removed by Bash command substitution).
`COMMUNITY_SCRIPTS_CORE_URL` controls the updater's shared core bootstrap in normal
mode. Source URLs must not contain credentials.

**These controls do not pin the code fetched by an existing guest `/usr/bin/update`.**
That entrypoint may use another app branch and load other core/install sources.
Pinning the complete execution chain still requires separately reviewing and
configuring those guest entrypoints and their dependencies. Requirements inspected
from one revision can disagree with code fetched from another. A remaining exit
113 is reported as skipped and resources are restored; it does not establish why
a previous run failed. Review revisions together before deployment.

## Offline verification

```bash
python3 tests/update-apps.py
for script in tools/pve/update-apps.sh ct/vaultwarden.sh ct/homepage.sh; do
  bash -n "$script" || exit 1
done
```

The Python tests use temporary fixture files and mocked Proxmox/network commands;
they do not contact a Proxmox host or guest.
Real resource resizing and application builds still need operator testing on a
suitable non-production Proxmox host before production use.
