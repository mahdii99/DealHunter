"""Temporary: rows per query family since the start of the stats, and the database size."""
import os, psycopg
with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as c:
    cur = c.cursor()
    cur.execute("SELECT now(), pg_size_pretty(pg_database_size(current_database()))")
    print("NOW", cur.fetchone())
    cur.execute("""SELECT sum(calls), sum(rows), left(regexp_replace(regexp_replace(query, '\\s+', ' ', 'g'), '\\$[0-9]+', '$', 'g'), 110) AS q
                   FROM pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
                   AND query ~* '^\\s*(SELECT|WITH)' GROUP BY q ORDER BY 2 DESC LIMIT 30""")
    for r in cur.fetchall(): print("FAM", r)
    cur.execute("SELECT relname, pg_size_pretty(pg_total_relation_size(relid)) FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 6")
    print("TABLES", cur.fetchall())
