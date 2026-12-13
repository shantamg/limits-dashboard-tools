# Limits Dashboard

Limits Dashboard collects usage windows, serves a SQLite dashboard and
keeps local history. The collector can report banked resets and their
expiry dates. There is no reset monitor or redemption workflow, deployment
kit, service installer or scheduler. The original guide and dedicated
monitor, kit, quota and review tests are excluded. The projection checks
below are new.

## Offline example

From the checkout root use a POSIX shell, Python 3.10+ with SQLite and
America/Los_Angeles timezone data, and mktemp. This creates a fictional
status file, reads it through the collector, imports a corresponding hub
row twice and tests the local projection. No login, network, browser,
provider software or running services are needed.

```sh
(
  set -eu
  umask 077
  work=$(mktemp -d /tmp/limits-demo.XXXXXXXX)
  trap 'rm -rf "$work"' EXIT
  export HOME="$work" TMPDIR="$work"
  offline() { env -i HOME="$HOME" TMPDIR="$TMPDIR" PATH="$PATH" python3 -I -B "$@"; }
  mkdir "$work/sample"
  cat > "$work/sample/limits-snapshot.json" <<'JSON'
{"written_at":1700000000,"rate_limits":{"five_hour":{"used_percentage":25,"resets_at":1700018000}}}
JSON
  cat > "$work/config.json" <<'JSON'
{"machine":"node-a","claude_usage":false,"codex_usage":false,"sources":[{"provider":"claude","account":"Demo","home":"~/sample"}]}
JSON
  offline collector/limits_collector.py --config "$work/config.json" --dry-run
  cat > "$work/export.jsonl" <<'JSON'
{"id":1,"machine":"node-a","provider":"claude","account":"Demo","observed_at":1700000000,"five_used":25,"five_reset":1700018000,"week_used":null,"week_reset":null}
JSON
  offline history/usage_history.py --data "$work/history" import-hub "$work/export.jsonl"
  offline history/usage_history.py --data "$work/history" import-hub "$work/export.jsonl"
  offline tests/test_local_projection.py
)
```

Expect one Demo reading with 25 percent used and a null weekly window.
The send time varies. The first import adds one limit line and the second
adds zero. The test ends with OK. The shell removes the scratch directory
on exit. The collector dry run stops before posting or writing a projection.

## Configuration

Keep config, account directories, credentials, logs, snapshots and databases
private and outside the checkout. Pass a JSON file to the collector with
`--config`. Give each machine a unique name. Each source pairs a provider
and account label with a home directory. The newest observation wins per
provider and label. Dry runs can still read private files, query providers
and print sensitive data. For offline use keep both usage switches false,
use only the example source and leave account discovery, health checks,
alerts and export off.

Sending requires a separate `token_file` and HTTPS `hub_url` ending in
`/ingest`. The hub takes `--config`, a private SQLite path via `--db` and
a listener. Reserve an unused `--socket` path because startup unlinks an
existing entry. Hub JSON needs a `viewers` list and a `machines` map keyed
by machine name with a lowercase SHA-256 token digest in `token_sha256`
and allowed client addresses in `ips`. An empty IP list leaves that filter
off. Restrict access to a trusted proxy that verifies viewer identity and
supplies the client address. No proxy, endpoint or credentials are provided.

### Local quota projection

For local export set `quota_snapshot` to a private file path with a directory
and supply an ordered `quota_sources` list of provider, home and account
objects. The file contains a single `readings` array in that order, even
when dashboard rows or collection results arrive in another order. Empty
input replaces the list with an empty array.

Match a configured fixed home by exact home string and provider, then
look up the dashboard label within that provider. Export under the quota
label without changing the dashboard. If unavailable, collect just that
source with discovery and login health disabled. Each row includes the
provider, account, observation time (`observed_at`) and both `five_hour`
and `weekly`. Each window is null or contains only `used_percent` and
`resets_at`. Include nonempty `scoped` entries in order with only `name`,
`used_percent`, `resets_at` and `observed_at` (missing fields become null).
Keep any non-null `resets` inventory intact, including zero counts, targets
and expiries. Drop other row fields. A failed collection that raises or a
failed file replacement should leave the previous file in place.

## Usage history

Pass `--data` before the subcommand. Start in an empty directory.
`import-hub FILE` accepts trusted JSON Lines as illustrated above. Supply
increasing integer IDs from one export stream, safe machine names,
provider, account, observation time, optional credits and the two pairs
of percentage and reset fields. Use epoch seconds. Each non-null usage
value contributes one window. The importer remembers the highest ID and
checks stored ID/window pairs on retry. Keep the same data directory for
subsequent imports.

`limits` records changed readings, `weeks` closes past windows and `spend`
estimates daily usage from local logs. LIMITS_LOCAL defaults to local.
Remote machines in LIMITS_MACHINES need separate hc setup. Spend uses
Pacific days and ordered session copies. Start fresh for incompatible
cursors. Late closed-day edits, reordered copies and same-size rewrites
can require rebuilding. Review supports `--dry-run check` and
`--dry-run lookback`. Keep reports private. Delivery needs separate desk
and dashboard configuration. The timeout override schedules nothing.

## Optional desktop integrations and checks

The usage popup needs Herdr and an HTTPS STATUS setting. Its shortcut
needs a matching local profile and leaves Enter to the operator. The
portal destination is blank. Its installer can copy mods and change a
key binding. Check for conflicts first. Live desktop behavior is unverified.
For broader checks use isolated temporary homes, Python unittest discovery
under tests and Node 20+ for the three test.mjs suites.
