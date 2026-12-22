"""Temporary: which queries move the most data out of the database (pg_stat_statements), table sizes."""
import os, psycopg

url = os.environ["DATABASE_URL"]
with psycopg.connect(url, autocommit=True) as c:
    cur = c.cursor()
    cur.execute("SELECT pg_size_pretty(pg_database_size(current_database()))")
    print("DB size", cur.fetchone())
    cur.execute("""SELECT relname, pg_size_pretty(pg_total_relation_size(relid)), n_live_tup, seq_scan, idx_scan
                   FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 30""")
    for r in cur.fetchall():
        print("TABLE", r)
    cur.execute("SELECT stats_reset FROM pg_stat_statements_info")
    print("stats since", cur.fetchone())
    cur.execute("""SELECT calls, rows, round(total_exec_time)::bigint, left(regexp_replace(query, '\\s+', ' ', 'g'), 260)
                   FROM pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
                   ORDER BY rows DESC LIMIT 45""")
    for r in cur.fetchall():
        print("ROWS", r)
    cur.execute("""SELECT calls, rows, left(regexp_replace(query, '\\s+', ' ', 'g'), 200)
                   FROM pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
                   ORDER BY calls DESC LIMIT 25""")
    for r in cur.fetchall():
        print("CALLS", r)
    cur.execute("""SELECT tablename, attname, avg_width FROM pg_stats WHERE schemaname='public' AND avg_width > 200
                   ORDER BY avg_width DESC LIMIT 30""")
    for r in cur.fetchall():
        print("WIDE", r)
    cur.execute("SELECT count(*), pg_size_pretty(sum(length(body))::bigint), pg_size_pretty(avg(length(body))::bigint) FROM pictures")
    print("PICTURES", cur.fetchone())
