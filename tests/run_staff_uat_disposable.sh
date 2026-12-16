#!/usr/bin/env bash
# This harness owns a fresh private Unix-socket-only cluster; never reads a remote DB URL.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BIN=/usr/lib/postgresql/16/bin
test -x "$BIN/initdb"
tmp="$(mktemp -d)"
chmod 700 "$tmp"
cleanup() { "$BIN/pg_ctl" -D "$tmp/data" -m immediate stop >/dev/null 2>&1 || true; rm -rf "$tmp"; }
trap cleanup EXIT
unset PGHOST PGHOSTADDR PGPORT PGUSER PGPASSWORD PGDATABASE PGSERVICE PGOPTIONS DATABASE_URL SUPABASE_ACCESS_TOKEN SUPABASE_DB_PASSWORD || true
"$BIN/initdb" -D "$tmp/data" --no-locale --auth-local=trust --auth-host=reject > "$tmp/init.log"
"$BIN/pg_ctl" -D "$tmp/data" -l "$tmp/postgres.log" -o "-k $tmp -p 54329 -c listen_addresses='' -c unix_socket_permissions=0700" -w start >/dev/null
psql() { "$BIN/psql" -X -qAt -h "$tmp" -p 54329 -U "$(id -un)" -d postgres -v ON_ERROR_STOP=1 "$@"; }
psql -c "create role anon; create role authenticated; create role service_role bypassrls;"
candidate="$ROOT/supabase/migrations/20261216000100_opsflow_staff_uat.sql"
for migration in "$ROOT"/supabase/migrations/*.sql; do
  [[ "$migration" == "$candidate" ]] && break
  psql -f "$migration" >/dev/null
done
# Baseline authenticated owner/customer provisioning via the actual original RPC.
psql -f "$ROOT/tests/staff_uat_upgrade_seed.sql" >/dev/null
psql -c "select pg_get_functiondef('public.opsflow_session_context(text)'::regprocedure)" > "$tmp/old-context.sql"
printf ';\n' >> "$tmp/old-context.sql"
before="$(psql -c "select public.opsflow_session_context(repeat('1',64))")"
test -n "$before" && test "$before" != 'null'
psql -f "$candidate" >/dev/null
after="$(psql -c "select public.opsflow_session_context(repeat('1',64))")"
test "$before" = "$after"
echo 'PASS baseline owner session compatibility'
psql -f "$ROOT/tests/staff_uat_database.sql" >/dev/null
echo 'PASS original staff database contract'
psql -f "$ROOT/tests/staff_uat_upgrade_checks.sql" >/dev/null
echo 'PASS owner-backed provisioning, least privilege, real cross-tenant read/write denial, role and grant checks'
# Two real independent connections race same staff identity into the same approved company.
race() { psql -c "set role service_role; select public.opsflow_provision_bound_staff_uat(repeat('R',43),'00000000-0000-4000-8000-00000000000$1',repeat('$2',64),'00000000-0000-4000-8000-000000000001','Synthetic race staff','staff')->>'role'"; }
race 7 7 > "$tmp/race1" & p1=$!
race 8 8 > "$tmp/race2" & p2=$!
wait "$p1"; wait "$p2"
test "$(cat "$tmp/race1")" = cashier
test "$(cat "$tmp/race2")" = cashier
test "$(psql -c "select count(*) from public.opsflow_profiles where myops_user_ref=repeat('R',43)")" = 1
test "$(psql -c "select count(*) from public.opsflow_memberships m join public.opsflow_profiles p on p.id=m.profile_id where p.myops_user_ref=repeat('R',43) and m.role='cashier' and m.active")" = 1
test "$(psql -c "select count(*) from public.opsflow_app_sessions s join public.opsflow_profiles p on p.id=s.profile_id where p.myops_user_ref=repeat('R',43) and s.staff_uat")" = 2
echo 'PASS concurrent same identity: one profile and cashier membership, two distinct capped sessions'
# Rollback sequence on this disposable cluster only: retire capped sessions before restoring old context.
psql -c "update public.opsflow_app_sessions set revoked_at=now() where staff_uat and revoked_at is null" >/dev/null
test "$(psql -c "select count(*) from public.opsflow_app_sessions where staff_uat and revoked_at is null")" = 0
psql -f "$tmp/old-context.sql" >/dev/null
psql -c "drop function public.opsflow_provision_bound_staff_uat(text,uuid,text,uuid,text,text); alter table public.opsflow_app_sessions drop column staff_uat" >/dev/null
test "$(psql -c "select public.opsflow_session_context(repeat('1',64))")" = "$before"
test -z "$(psql -c "select public.opsflow_session_context(repeat('7',64))")"
test "$(psql -c "select count(*) from public.opsflow_companies")" = 2
psql -f "$candidate" >/dev/null
test "$(psql -c "select public.opsflow_session_context(repeat('1',64))")" = "$before"
test -z "$(psql -c "select public.opsflow_session_context(repeat('7',64))")"
echo 'PASS rollback and reinstall leave original owner, companies and revocation unchanged'
