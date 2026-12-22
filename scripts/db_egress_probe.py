"""Temporary: what takes the database's space."""
import os, psycopg
with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as c:
    cur = c.cursor()
    cur.execute("""SELECT relname, pg_size_pretty(pg_relation_size(relid)), pg_size_pretty(pg_indexes_size(relid)),
                   pg_size_pretty(pg_total_relation_size(relid) - pg_relation_size(relid) - pg_indexes_size(relid)), n_dead_tup
                   FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 8""")
    for r in cur.fetchall(): print("SZ", r)
    cur.execute("""SELECT indexrelname, pg_size_pretty(pg_relation_size(indexrelid)), idx_scan FROM pg_stat_user_indexes
                   ORDER BY pg_relation_size(indexrelid) DESC LIMIT 12""")
    for r in cur.fetchall(): print("IX", r)
    cur.execute("SELECT avg(octet_length(sku)), avg(octet_length(slug)), avg(octet_length(img)), avg(octet_length(head)), count(DISTINCT head), count(DISTINCT file) FROM noon_index")
    print("NOON", cur.fetchone())
    cur.execute("SELECT head, count(*) FROM noon_index GROUP BY head ORDER BY 2 DESC LIMIT 15")
    print("HEADS", cur.fetchall())
    cur.execute("""SELECT count(*), count(*) FILTER (WHERE same) FROM (SELECT price = LAG(price) OVER w AND
                   in_stock IS NOT DISTINCT FROM LAG(in_stock) OVER w AS same FROM prices WINDOW w AS (PARTITION BY url ORDER BY seen_at)) x""")
    print("PRICE dup", cur.fetchone())
    cur.execute("SELECT count(DISTINCT url), min(seen_at), avg(octet_length(title)), avg(octet_length(url)) FROM prices")
    print("PRICES", cur.fetchone())
    cur.execute("SELECT pg_size_pretty(sum(pg_total_relation_size(c.oid))) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('public') AND c.relkind='r'")
    print("non-public", cur.fetchone())
