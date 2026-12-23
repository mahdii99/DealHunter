"""Temporary: per statement on catalog / product_pages / prices since the stats began."""
import os, psycopg
with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as c:
    cur = c.cursor()
    cur.execute("""SELECT calls, rows, round(mean_exec_time)::int, left(regexp_replace(query, '\\s+', ' ', 'g'), 330)
                   FROM pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
                   AND query ~* '^\\s*SELECT' AND (query ILIKE '%FROM catalog%' OR query ILIKE '%FROM product_pages%' OR query ILIKE '%string_agg%')
                   ORDER BY rows DESC LIMIT 25""")
    for r in cur.fetchall(): print("ST", r)
    cur.execute("SELECT action, detail, to_timestamp(at) FROM events WHERE kind = 'job' AND at > extract(epoch from now()) - 30*3600 ORDER BY at")
    for r in cur.fetchall(): print("JOB", r)
