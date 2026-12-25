"""One-minute, duration-weighted resource counters. No prompt data."""

import csv, io, sqlite3, time, math
from datetime import datetime
from pathlib import Path

FIELDS = ("cpu", "llmcpu", "gpu", "ram", "vram")
STATS = ("seconds", "weighted", "peak", "high", "full")
COLS = ["observed", "energy", "power_seconds"] + [
    f + "_" + s for f in FIELDS for s in STATS
]
keys = "minute,profile,active"
cols = ",".join(COLS)
updates = ",".join(
    f"{c}=max({c},excluded.{c})" if c.endswith("_peak") else f"{c}={c}+excluded.{c}"
    for c in COLS
)
sql = f"INSERT INTO usage({keys},{cols}) VALUES ({','.join(['?'] * (len(COLS) + 3))}) ON CONFLICT({keys}) DO UPDATE SET {updates}"


class History:
    def __init__(self, path):
        Path(path).parent.mkdir(exist_ok=True, parents=True)
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=2)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute(
            f"CREATE TABLE IF NOT EXISTS usage(minute INTEGER, profile TEXT, active INTEGER,{','.join(c + ' REAL' for c in COLS)}, PRIMARY KEY({keys})) WITHOUT ROWID"
        )
        self.prev = None
        self.pending = {}
        self.saved = time.monotonic()

    def add(self, x):
        old, self.prev = self.prev, x
        if not old or not x.get("online") or old.get("session") != x.get("session"):
            return
        dt = x["at"] - old["at"]
        if dt <= 0 or dt > 2.5:
            return
        active = int(
            bool(
                x.get("active")
                or x.get("current")
                or x.get("done", 0) > old.get("done", 0)
            )
        )
        start = old["at"]
        while start < x["at"]:
            minute = int(start // 60) * 60
            end = min(x["at"], minute + 60)
            seconds = end - start
            r = self.pending.setdefault(
                (minute, x["profile"], active), dict.fromkeys(COLS, 0.0)
            )
            r["observed"] += seconds
            if x.get("watts") is not None:
                r["energy"] += x["watts"] * seconds / 3600
                r["power_seconds"] += seconds
            for f in FIELDS:
                v = x.get(f)
                if v is None or not math.isfinite(v):
                    continue
                if f in ("ram", "vram"):
                    capacity = x.get("rmax" if f == "ram" else "vmax")
                    if not capacity:
                        continue
                    v = v * 100 / capacity
                v = min(max(v, 0), 100)
                r[f + "_seconds"] += seconds
                r[f + "_weighted"] += seconds * v
                r[f + "_peak"] = max(r[f + "_peak"], v)
                if v >= 95:
                    r[f + "_high"] += seconds
                if v >= 100:
                    r[f + "_full"] += seconds
            start = end

    def flush(self):
        if not self.pending:
            return
        with self.db:
            self.db.executemany(
                sql, [(*k, *(r[c] for c in COLS)) for k, r in self.pending.items()]
            )
        self.pending.clear()
        self.saved = time.monotonic()

    def query(self, period, scope, profile, export=False):
        self.flush()
        now = time.time()
        dt = datetime.fromtimestamp(now)
        since = {
            "today": dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp(),
            "hour": now - 3600,
            "day": now - 86400,
            "week": now - 604800,
            "all": 0,
        }[period]
        where = "minute>=?"
        args = [int(since // 60) * 60]
        if scope != "all":
            where += " AND active=?"
            args.append({"active": 1, "idle": 0}[scope])
        if profile != "all":
            where += " AND profile LIKE ?"
            args.append({"E": "E75%", "F": "F75%"}[profile])
        if export:
            out = io.StringIO()
            wr = csv.writer(out)
            wr.writerow(
                [
                    "local_minute",
                    "profile",
                    "active",
                    "observed_s",
                    "gpu_wh",
                    "power_sample_s",
                ]
                + [
                    f + "_" + key
                    for f in FIELDS
                    for key in ("seconds", "avg_pct", "peak_pct", "ge95_s", "at100_s")
                ]
            )
            for minute, model, active, *values in self.db.execute(
                f"SELECT {keys},{cols} FROM usage WHERE {where} ORDER BY minute", args
            ):
                row = [
                    datetime.fromtimestamp(minute).isoformat(" "),
                    model,
                    active,
                    *values[:3],
                ]
                for j in range(3, len(values), 5):
                    d, w, p, h, t = values[j : j + 5]
                    row.extend([d, w / d if d else "", p if d else "", h, t])
                wr.writerow([round(x, 5) if isinstance(x, float) else x for x in row])
            return out.getvalue().encode("utf-8-sig")
        parts = ",".join(
            ("max" if c.endswith("_peak") else "sum") + "(" + c + ")" for c in COLS
        )
        first, last, *values = self.db.execute(
            f"SELECT min(minute),max(minute),{parts} FROM usage WHERE {where}", args
        ).fetchone()
        r = dict(zip(COLS, values))
        out = dict(
            first=first,
            last=last,
            seconds=r["observed"] or 0,
            wh=r["energy"] if r["power_seconds"] else None,
        )
        for f in FIELDS:
            d = r[f + "_seconds"]
            if d:
                out[f] = dict(
                    seconds=d,
                    mean=r[f + "_weighted"] / d,
                    peak=r[f + "_peak"],
                    high=r[f + "_high"],
                    full=r[f + "_full"],
                )
        return out
