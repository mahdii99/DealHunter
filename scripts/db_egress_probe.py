"""Temporary: rows per query family (IN-lists of different lengths grouped)."""
import os, psycopg
with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as c:
    cur = c.cursor()
    cur.execute("""SELECT count(*), sum(calls), sum(rows), left(regexp_replace(regexp_replace(query, '\\s+', ' ', 'g'), '\\$[0-9]+', '$', 'g'), 110) AS q
                   FROM pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
                   AND query ~* '^\\s*(SELECT|WITH)' GROUP BY q ORDER BY 3 DESC LIMIT 40""")
    for r in cur.fetchall(): print("FAM", r)
    cur.execute("SELECT count(*) FROM pg_stat_statements")
    print("entries", cur.fetchone())
    cur.execute("SELECT * FROM pg_stat_statements_info")
    print("info", cur.fetchone())
