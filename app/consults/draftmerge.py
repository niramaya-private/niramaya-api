"""Keeps the doctor's work when the machine re-reads the transcript.
Every item has a key. Items the doctor added or changed are `owned` and survive a refresh as they are. Items the doctor removed are
`dismissed` and do not come back. Everything else follows the machine. Reasons for safety flags (`acks`) are carried over untouched."""
import copy

TEXT = ("complaints", "history", "examination", "diagnosis", "advice", "tests")
MED_FIELDS = ("name", "dose_text", "times", "duration_days", "food", "action", "instructions", "route")


def _k(s: str) -> str:
    return " ".join((s or "").strip().lower().split())


def key_of(section: str, item) -> str:
    if section == "medicines":
        return _k(item.get("generic") or item["name"])
    if section == "procedures":
        return item.get("procedure_id") or _k(item["name"])
    return _k(item)


def _index(data: dict, section: str) -> dict:
    return {key_of(section, x): x for x in data.get(section) or []}


def _med_changed(a: dict, b: dict) -> bool:
    return any((a.get(f) or None) != (b.get(f) or None) for f in MED_FIELDS)


def after_edit(old: dict | None, new: dict) -> dict:
    """The doctor saved `new`. Work out what they added, changed and removed, and keep the server owned parts of `old`."""
    old = old or {}
    owned, dismissed = set(old.get("owned") or []), set(old.get("dismissed") or [])
    for sec in (*TEXT, "medicines", "procedures"):
        o, n = _index(old, sec), _index(new, sec)
        for k, item in n.items():
            ref = f"{sec}:{k}"
            if k not in o or (sec == "medicines" and _med_changed(o[k], item)):
                owned.add(ref)
            dismissed.discard(ref)
        for k in o:
            if k not in n:
                dismissed.add(f"{sec}:{k}")
                owned.discard(f"{sec}:{k}")
    if new.get("follow_up_days") != old.get("follow_up_days"):
        (owned if new.get("follow_up_days") else dismissed).add("follow_up:follow_up")
        (dismissed if new.get("follow_up_days") else owned).discard("follow_up:follow_up")
    out = {**new, "owned": sorted(owned), "dismissed": sorted(dismissed), "sources": old.get("sources") or {}, "acks": old.get("acks") or {}}
    out["engine"] = old.get("engine") or "doctor"
    return out


def merge(current: dict | None, machine: dict) -> dict:
    """The machine re-read the transcript. Keep what the doctor owns, hide what they removed, take the rest from the machine."""
    cur = current or {}
    owned, dismissed = set(cur.get("owned") or []), set(cur.get("dismissed") or [])
    out = copy.deepcopy(machine)
    out["sources"] = copy.deepcopy(machine.get("sources") or {})
    for sec in (*TEXT, "medicines", "procedures"):
        mine = _index(cur, sec)
        keep = [x for x in machine.get(sec) or [] if f"{sec}:{key_of(sec, x)}" not in dismissed and f"{sec}:{key_of(sec, x)}" not in owned]
        keep += [x for k, x in mine.items() if f"{sec}:{k}" in owned]
        out[sec] = keep
        for k in mine:
            if f"{sec}:{k}" in owned:
                srcs = (cur.get("sources") or {}).get(sec, {})
                if k in srcs:
                    out["sources"].setdefault(sec, {})[k] = srcs[k]
    fu = "follow_up:follow_up"
    if fu in dismissed:
        out["follow_up_days"] = None
    elif fu in owned:
        out["follow_up_days"] = cur.get("follow_up_days")
    out["owned"], out["dismissed"], out["acks"] = sorted(owned), sorted(dismissed), cur.get("acks") or {}
    return out
