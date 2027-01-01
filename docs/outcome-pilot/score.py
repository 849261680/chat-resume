"""Summarize locked, complete triplets offline. Never print input rows."""
import csv
import math
import sys
from pathlib import Path
from statistics import mean, median

ARMS = ("original", "single", "agent")
DIMS = ("match", "clarity", "fit")


def require(ok):
    """Fail closed even under python -O."""
    if not ok:
        raise ValueError


def rows(folder, name):
    """Require the template columns and reject extra cells."""
    with (Path(__file__).parent / "blank" / name).open() as template:
        header = next(csv.reader(template))
    with (folder / name).open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        require(reader.fieldnames == header)
        for row in reader:
            require(None not in row and None not in row.values())
            yield row


def load(folder):
    """Join by case and blind code, requiring one key and two ballots."""
    cases = {}
    for row in rows(folder, "key.csv"):
        group = cases.setdefault(row["case"], {})
        require(row["case"].strip() and row["blind"].strip() and row["blind"] not in group)
        group[row["blind"]] = (row, {})
    for row in rows(folder, "ratings.csv"):
        ballots = cases[row["case"]][row["blind"]][1]
        require(row["reviewer"] in ("R1", "R2") and row["reviewer"] not in ballots)
        require(row["truth"] in ("0", "1") and row["evidence"].strip())
        require(all(row[d] in list("12345") for d in DIMS))
        ballots[row["reviewer"]] = row
    require(cases)
    return list(cases.values())


def validate(group):
    """Check arm coverage, presentation order and process measures."""
    require(sorted(key["arm"] for key, _ in group.values()) == sorted(ARMS))
    for r in ("R1", "R2"):
        require(sorted(b[r]["position"] for _, b in group.values()) == ["1", "2", "3"])
    for key, _ in group.values():
        for field in ("seconds", "usd"):
            require(key[field] == "" or 0 <= float(key[field]) < math.inf)
        if key["arm"] == "original":
            require(key["offered"] == key["kept"] == "")
        elif key["offered"] or key["kept"]:
            require(0 <= int(key["kept"]) <= int(key["offered"]))


def score(ballots):
    """Either truth veto overrides all quality points."""
    if any(row["truth"] == "0" for row in ballots.values()):
        return 0
    return mean(int(row[d]) for row in ballots.values() for d in DIMS)


def report(groups):
    """Report complete-case descriptive statistics only."""
    for group in groups:
        validate(group)
    pairs = [b for group in groups for _, b in group.values()]
    print("complete", len(groups))
    for field in ("truth", *DIMS):
        print(field, "agree", sum(b["R1"][field] == b["R2"][field] for b in pairs), "/", len(pairs))
    scores = {}
    for arm in ARMS:
        items = [(k, b) for g in groups for k, b in g.values() if k["arm"] == arm]
        values = scores[arm] = [score(b) for _, b in items]
        rates = [int(k["kept"]) / int(k["offered"]) for k, _ in items if k["offered"] and int(k["offered"])]
        print(arm, "veto", values.count(0), "mean", round(mean(values), 3),
              "adoption", round(mean(rates), 3) if rates else "NA", "n", len(rates))
        for field in ("seconds", "usd"):
            data = [float(k[field]) for k, _ in items if k[field]]
            print(field, "median", median(data) if data else "NA", "n", len(data))
    for arm in ("single", "original"):
        delta = [x - y for x, y in zip(scores["agent"], scores[arm])]
        print("agent minus", arm, round(mean(delta), 3), "W/T/L",
              sum(d > 0 for d in delta), delta.count(0), sum(d < 0 for d in delta))


if __name__ == "__main__":
    try:
        require(len(sys.argv) == 2)
        report(load(Path(sys.argv[1])))
    except (OSError, KeyError, ValueError, csv.Error, OverflowError):
        sys.exit("Invalid input: check template, triplets, ballots, order and ranges.")
