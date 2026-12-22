"""Temporary: average bytes per row of the heavy reads, to turn pg_stat_statements rows into bytes."""
import os, time, psycopg

url = os.environ["DATABASE_URL"]
Q = {
 "brand sizes": "SELECT avg(octet_length(sizes)), count(*) FROM brand_products WHERE sizes <> ''",
 "catalog full": "SELECT avg(octet_length(url)+octet_length(store)+octet_length(title)+coalesce(octet_length(image),0)+octet_length(category)+coalesce(octet_length(attrs),0)+coalesce(octet_length(keywords),0)+40), count(*) FROM catalog",
 "catalog url/title/attrs": "SELECT avg(octet_length(url)+octet_length(title)+coalesce(octet_length(attrs),0)+8), count(*) FROM catalog",
 "prices row": "SELECT avg(octet_length(url)+24) FROM (SELECT url FROM prices LIMIT 50000) x",
 "brand_products row": "SELECT avg(octet_length(url)+octet_length(domain)+octet_length(title)+octet_length(kind)+octet_length(gender)+coalesce(octet_length(season),0)+coalesce(octet_length(image),0)+octet_length(sizes)+octet_length(all_sizes)+30), count(*) FROM brand_products",
 "product_pages row": "SELECT avg(octet_length(slug)+octet_length(name)+octet_length(category)+octet_length(brand)+octet_length(urls)+octet_length(offers)+20) FROM product_pages",
 "blocked row": "SELECT avg(octet_length(domain)+octet_length(reason)+20) FROM blocked_sites",
 "brands row": "SELECT avg(octet_length(domain)+octet_length(name)+octet_length(note)+octet_length(instagram)+60) FROM brands",
 "searches payload": "SELECT avg(octet_length(payload)) FROM searches",
}
with psycopg.connect(url, autocommit=True) as c:
    cur = c.cursor()
    for k, q in Q.items():
        try:
            cur.execute(q); print("SIZE", k, cur.fetchone())
        except Exception as e:
            print("SIZE", k, "ERR", e); c.rollback() if not c.autocommit else None
    cur.execute("SELECT now()")
    print("now", cur.fetchone())
    cur.execute("""SELECT calls, rows, left(regexp_replace(query, '\\s+', ' ', 'g'), 400)
                   FROM pg_stat_statements WHERE query ILIKE '%brand_products%' AND query ILIKE 'SELECT%' ORDER BY rows DESC LIMIT 8""")
    for r in cur.fetchall(): print("BQ", r)
    cur.execute("SELECT usename, application_name, client_addr, backend_start, state FROM pg_stat_activity WHERE datname = current_database()")
    for r in cur.fetchall(): print("ACT", r)
