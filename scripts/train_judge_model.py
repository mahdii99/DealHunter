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

from sklearn.ensemble import GradientBoostingClassifier
from sklearn.linear_model import LogisticRegression

from app import judgemodel

MIN_REQUESTS = 15
FOLDS = 5
# the small judge may leave a candidate out of the LLM judge's list only below a chance of fitting where, on requests
# it never saw, it dropped at most this share of the offers the LLM kept
MAX_LOST = 0.0025  # (1 in 400)
TREES = 150
RATE = 0.1
CUTS = (0.005, 0.01, 0.02, 0.03, 0.05, 0.08, 0.1, 0.15, 0.2)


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
        """Small boosted trees (exported as plain lists, read by judgemodel.score with no library on the server)."""
        xs, ys = [[f.get(k, 0.0) for k in keys] for _, f, _ in rows], [y for _, _, y in rows]
        pos = sum(ys) or 1
        neg = (len(ys) - pos) or 1
        sw = [len(ys) / (2 * pos) if y else len(ys) / (2 * neg) for y in ys]  # balanced, like the logistic one
        m = GradientBoostingClassifier(n_estimators=TREES, max_depth=3, learning_rate=RATE, subsample=0.9,
                                       random_state=0)
        m.fit(xs, ys, sample_weight=sw)
        trees = []
        for est in m.estimators_[:, 0]:
            t = est.tree_
            trees.append([[keys[t.feature[i]], round(float(t.threshold[i]), 6), int(t.children_left[i]),
                           int(t.children_right[i])] if t.children_left[i] != -1 else [round(float(t.value[i][0][0]), 6)]
                          for i in range(t.node_count)])
        w = {"_trees": trees, "_base": 0.0, "_rate": RATE}
        x0 = dict(zip(keys, xs[0]))  # the trees' start value: the model's raw answer less what the trees add
        w["_base"] = float(m.decision_function([xs[0]])[0]) - RATE * sum(judgemodel._tree(t, x0) for t in trees)
        for x, p in zip(xs[:50], m.predict_proba(xs[:50])[:, 1]):  # the exported trees give sklearn's own answer
            assert abs(judgemodel.score(dict(zip(keys, x)), w) - p) < 1e-3, "exported trees disagree"
        return w

    agree = sure = sure_right = no_but_fit = kept = 0
    at_cut = {c: [0, 0] for c in CUTS}  # chance cut -> [candidates dropped, of them kept by the LLM]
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
            for c in CUTS:
                if p <= c:
                    at_cut[c][0] += 1
                    at_cut[c][1] += y
    print("leave out below chance c: c dropped (of them kept by the LLM)")
    for c, (dropped, lost) in at_cut.items():
        print(f"  {c}: {dropped} ({lost})")
    ok = [c for c, (dropped, lost) in at_cut.items() if lost <= MAX_LOST * max(kept, 1)]
    no_cut = max(ok) if ok else None
    n = len(data)
    cv = {"lessons": n, "requests": len(requests), "agree": agree, "sure": sure, "sure_right": sure_right,
          "sure_no_but_fit": no_but_fit, "kept": kept,
          **({"no_cut_dropped": at_cut[no_cut][0], "no_cut_lost": at_cut[no_cut][1]} if no_cut else {})}
    print(f"requests it never saw: agrees {agree}/{n}; sure {sure}/{n}, right {sure_right}/{sure}; "
          f"sure it doesn't fit but the LLM kept it: {no_but_fit} of {kept} kept")
    print(f"leaves out below {no_cut}" if no_cut else "too unsure to leave any candidate out")
    w = fit(data)
    w["_cv"] = cv
    w["_no_cut"] = no_cut
    with open(judgemodel.WEIGHTS_FILE, "w", encoding="utf-8") as f:
        json.dump(w, f, separators=(",", ":"), sort_keys=True)
    print("wrote", judgemodel.WEIGHTS_FILE)


if __name__ == "__main__":
    main()
