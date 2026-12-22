"""Temporary: empty the noon index (switched off, owner approved 2026-12-22) and report the database size."""
import os, psycopg
with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as c:
    cur = c.cursor()
    cur.execute("SELECT pg_size_pretty(pg_database_size(current_database())), (SELECT count(*) FROM noon_index)")
    print("BEFORE", cur.fetchone())
    cur.execute("SET lock_timeout = '20s'")
    cur.execute("TRUNCATE noon_index")
    cur.execute("SELECT pg_size_pretty(pg_database_size(current_database())), (SELECT count(*) FROM noon_index)")
    print("AFTER", cur.fetchone())
