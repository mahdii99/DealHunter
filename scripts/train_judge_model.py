"""Train the small learned judge (app/judgemodel.py) on the LLM judge's verdicts (table judge_examples).

Usage: python -m scripts.train_judge_model [--db] [--from <file.json>] [--save-examples <file.json>]

--db reads the lessons the site saved (needs DATABASE_URL); --from reads them from a file saved with --save-examples.
It reports, on requests it never saw (requests split in 5 folds, all candidates of a request in one fold), how often it
agrees with the LLM, how often it is sure, how often it is sure and right, and how often it was sure an offer doesn't
fit while the LLM kept it (the mistake that would cost a shopper a good offer). Then writes app/judge_model.json with
those numbers in "_cv": the small judge only judges BESIDE the LLM (shadow), so the weights are written whenever there
are enough lessons (MIN_REQUESTS). Needs scikit-learn (offline only, not on the server).
"""
import json
import os
import sys
import zlib

from sklearn.linear_model import LogisticRegression

from app import judgemodel

MIN_REQUESTS = 15
FOLDS = 5


def lessons(rows):
    out = []
    for r in rows:
        try:
            cand, ctx = json.loads(r["candidate"]), json.loads(r["context"])
            out.append((r["request"], judgemodel.facts(cand, ctx), int(r["fit"])))
        except Exception as e:
            print("  skipped a lesson:", type(e).__name__, e)
    return out


def model():
    try:  # (scikit-learn 1.10 renamed C to alpha = 1/C)
        return LogisticRegression(alpha=1.0, max_iter=3000, class_weight="balanced")
    except TypeError:
        return LogisticRegression(C=1.0, max_iter=3000, class_weight="balanced")


def main():
    if "--from" in sys.argv:
        rows = json.load(open(sys.argv[sys.argv.index("--from") + 1], encoding="utf-8"))
    elif "--db" in sys.argv:
        from app import db
        rows = db.judge_examples()  # (the first query connects: only then does it know whether Postgres answered)
        if os.getenv("DATABASE_URL") and not db._db.pg:
            sys.exit("can't reach DATABASE_URL: not training on the local file")
    else:
        sys.exit("give --db or --from <file>")
    if "--save-examples" in sys.argv:
        json.dump(rows, open(sys.argv[sys.argv.index("--save-examples") + 1], "w", encoding="utf-8"), ensure_ascii=False)
    data = lessons(rows)
    requests = sorted({r for r, _, _ in data})
    print(f"{len(data)} lessons from {len(requests)} requests, {sum(y for _, _, y in data)} kept by the LLM")
    if len(requests) < MIN_REQUESTS:
        print(f"fewer than {MIN_REQUESTS} requests: not training yet")
        return
    keys = sorted({k for _, f, _ in data for k in f})

    def fit(rows):
        m = model()
        m.fit([[f.get(k, 0.0) for k in keys] for _, f, _ in rows], [y for _, _, y in rows])
        return {"bias": float(m.intercept_[0]), **{k: float(c) for k, c in zip(keys, m.coef_[0])}}

    agree = sure = sure_right = no_but_fit = kept = 0
    for k in range(FOLDS):
        fold = lambda r: zlib.crc32(r.encode()) % FOLDS  # noqa: E731  (the same split on every run)
        train = [x for x in data if fold(x[0]) != k]
        test = [x for x in data if fold(x[0]) == k]
        if not test or len({y for _, _, y in train}) < 2:
            continue
        w = fit(train)
        for _, f, y in test:
            p = judgemodel.score(f, w)
            agree += (p >= 0.5) == bool(y)
            kept += y
            if p >= judgemodel.SURE or p <= 1 - judgemodel.SURE:
                sure += 1
                sure_right += (p >= 0.5) == bool(y)
                no_but_fit += p <= 1 - judgemodel.SURE and y == 1
    n = len(data)
    cv = {"lessons": n, "requests": len(requests), "agree": agree, "sure": sure, "sure_right": sure_right,
          "sure_no_but_fit": no_but_fit, "kept": kept}
    print(f"requests it never saw: agrees {agree}/{n}; sure {sure}/{n}, right {sure_right}/{sure}; "
          f"sure it doesn't fit but the LLM kept it: {no_but_fit} of {kept} kept")
    w = fit(data)
    w["_cv"] = cv
    with open(judgemodel.WEIGHTS_FILE, "w", encoding="utf-8") as f:
        json.dump({k: (round(v, 4) if isinstance(v, float) else v) for k, v in w.items()}, f, indent=0, sort_keys=True)
    print("wrote", judgemodel.WEIGHTS_FILE)


if __name__ == "__main__":
    main()
