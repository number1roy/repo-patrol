"""One-time V2.3 repair. Caller supplies a read-only snapshot and owns the transaction."""

import json
import patrol as v


def recover(db, previous):
    repaired = []
    for n, raw in db.execute("select num,data from work where kind='pulls'").fetchall():
        source = previous.execute(
            "select data from work where kind='pulls' and num=?", (n,)
        ).fetchone()
        if not source:
            continue
        before = json.loads(source[0]).get("versions", {})
        data = json.loads(raw)
        changed = False
        for sha, current in data.get("versions", {}).items():
            old = before.get(sha, {})
            if (
                not old.get("assessed")
                or not old.get("signature")
                or not old.get("summary")
                or old["signature"] != current.get("cache_signature")
                or any(
                    old.get(k) != current.get(k)
                    for k in ("assessed", "evidence", "quality", "report")
                )
                or current.get("robot_text") is not None
                or old["summary"] == current.get("summary")
                or v.h.BOT not in (current.get("summary") or "")
            ):
                continue
            current["robot_text"] = current["summary"]
            current["summary"] = old["summary"]
            changed = True
            repaired.append((n, sha))
        if changed:
            db.execute(
                "update work set data=? where kind='pulls' and num=?", (v.dump(data), n)
            )
    return repaired
