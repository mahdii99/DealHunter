"""Egyptian local clothing brands (app/brands.py), run on GitHub's machines by the "local brands" workflow (or your
PC with DATABASE_URL set), so the free server never reads the shops itself.

  python -m scripts.brands run [domain ...]     read every brand's products (new ones checked first), or these
  python -m scripts.brands discover             web search for new brand shops (the next run reads them)
  python -m scripts.brands add <link> [name]    add a brand's shop (and read it now) or Instagram (as the owner)
  python -m scripts.brands list                 every brand, its state and products
  python -m scripts.brands looks                look-alike fingerprints of the product pictures that have none
"""
import asyncio
import logging
import sys
import time

from app import brands, db

logging.basicConfig(level=logging.WARNING, format="%(message)s")


def _show(report: dict, took: float) -> None:
    for d, what in sorted(report.items(), key=lambda x: x[1]):
        print(f"  {d}: {what}")
    ok = sum(1 for v in report.values() if v.endswith("products"))
    print(f"{len(report)} shops in {took:.0f} s: {ok} read, "
          f"{sum(1 for v in report.values() if v.startswith('rejected'))} turned down")


def main(args: list[str]) -> int:
    what = args[0] if args else "run"
    t = time.time()
    if what == "run":
        _show(asyncio.run(brands.run(args[1:] or None)), time.time() - t)
    elif what == "discover":
        new = asyncio.run(brands.discover())
        print(f"{len(new)} new shops from the web search (read by the next run): {', '.join(new) or '-'}")
    elif what == "add" and len(args) >= 2:
        got = brands.submit(args[1], " ".join(args[2:]), source="owner")
        print(got)
        if got.get("kind") == "shop":  # read it now: it's on the page in minutes, not at the next run
            _show(asyncio.run(brands.run([brands.domain_of(args[1])])), time.time() - t)
    elif what == "looks":
        print(asyncio.run(brands.make_looks()), f"in {time.time() - t:.0f} s")
    elif what == "list":
        for b in db.brand_list():
            print(f"{b['status']:9} {b['platform'] or '-':9} {b['products']:5}  {b['domain']}  {b['name']}  {b['note']}")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
