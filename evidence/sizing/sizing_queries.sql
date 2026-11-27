-- WarAlarm sizing evidence (T22 Step 2-1). Read-only queries against the LOCAL PostgreSQL 16 (docker compose, real collected data).
-- Run: docker exec -i waralarm-postgres-1 psql -U war_alarm -d war_alarm -f - < evidence/sizing/sizing_queries.sql

\echo '== Q1 sources: total / enabled / enabled+official'
select count(*) as total, count(*) filter (where is_enabled) as enabled, count(*) filter (where is_enabled and is_official) as enabled_official from sources;

\echo '== Q2 expected polls per day from the configured poll_interval_seconds (enabled sources)'
select count(*) as enabled_sources,
       round(avg(poll_interval_seconds)) as avg_interval_s,
       round(sum(86400.0 / poll_interval_seconds)) as expected_polls_per_day
from sources where is_enabled;

\echo '== Q3 actual new source_records per KST day'
select (observed_at at time zone 'Asia/Seoul')::date as day_kst, count(*) as records
from source_records group by 1 order by 1;

\echo '== Q4 collection_runs per KST day (actual polls)'
select (started_at at time zone 'Asia/Seoul')::date as day_kst, count(*) as runs
from collection_runs group by 1 order by 1;

\echo '== Q5 observation span'
select min(observed_at) as first_record, max(observed_at) as last_record,
       round(extract(epoch from (max(observed_at) - min(observed_at))) / 86400.0, 2) as span_days,
       count(*) as records from source_records;

\echo '== Q6 table sizes (pg_total_relation_size)'
select c.relname as table_name, pg_total_relation_size(c.oid) as bytes, pg_size_pretty(pg_total_relation_size(c.oid)) as pretty
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'public' and c.relkind = 'r' order by pg_total_relation_size(c.oid) desc;

\echo '== Q7 database size'
select pg_database_size(current_database()) as bytes, pg_size_pretty(pg_database_size(current_database())) as pretty;

\echo '== Q8 row counts of growing tables'
select (select count(*) from source_records) as source_records, (select count(*) from incidents) as incidents,
       (select count(*) from event_assessments) as event_assessments, (select count(*) from collection_runs) as collection_runs,
       (select count(*) from telemetry_snapshots) as telemetry_snapshots, (select count(*) from alert_outbox) as alert_outbox;
