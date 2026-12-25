import sys, tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from usage_history import History

with tempfile.TemporaryDirectory() as tmp:
    p = Path(tmp) / "test.sqlite3"
    h = History(p)
    for t, v in [(58, 0), (59, 100), (60, 96), (61, 30), (110, 100), (111, 90)]:
        h.add(
            dict(
                online=True,
                session=1,
                at=t,
                profile="E75",
                cpu=v,
                active=t < 61,
                gpu=100,
                watts=90,
                ram=8,
                rmax=32,
            )
        )
    h.flush()
    h.db.close()
    h = History(p)
    a = h.query("all", "all", "all")
    assert (
        a["seconds"] == 4
        and a["cpu"]["full"] == 1
        and a["cpu"]["high"] == 2
        and a["cpu"]["mean"] == 79
        and a["ram"]["mean"] == 25
        and a["gpu"]["full"] == 4
        and a["wh"] == 0.1
    ), a
    assert h.query("all", "active", "E")["seconds"] == 2
    assert h.query("all", "idle", "F")["seconds"] == 0
    assert len(h.query("all", "all", "all", True).splitlines()) == 3
    h.db.close()
    print("PASS: 100% for 1 of 4 seconds, gaps ignored, restart and CSV OK")
