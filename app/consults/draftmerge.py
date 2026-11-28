"""Keeps the doctor's work when the machine re-reads the transcript.
Every item has a key. Items the doctor added or changed are `owned` and survive a refresh as they are. Items the doctor removed are
`dismissed` and do not come back. Everything else follows the machine. Reasons for safety flags (`acks`) are carried over untouched."""
import copy

TEXT = ("complaints", "history", "examination", "diagnosis", "advice", "tests")
MED_FIELDS = ("name", "dose_text", "times", "duration_days", "food", "action", "instructions", "route", "prn", "ongoing")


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


def review(m: dict) -> list[str]:
    """What is still missing on a medicine, from what is stored (the one rule the screen and the send both use). Order: dose, frequency."""
    if m.get("action", "start") == "stop":
        return []
    out = []
    if not (m.get("dose_text") or "").strip():
        out.append("dose")
    if not m.get("times") and not m.get("prn"):
        out.append("frequency")
    if m.get("matched") is False:
        out.append("unknown drug")
    return out


def _refresh_review(d: dict) -> dict:
    for m in d.get("medicines") or []:
        m["needs_review"] = review(m)
    return d


def refs(d: dict) -> set[str]:
    return {f"{sec}:{key_of(sec, x)}" for sec in (*TEXT, "medicines", "procedures") for x in d.get(sec) or []}


def after_edit(old: dict | None, new: dict, touched: list[str] | None = None) -> dict:
    """The doctor saved `new`. `touched` lists what the editor changed since its last sync (section:key, both the old and the new key when
    a line was rewritten). Only those are taken from the editor; everything else keeps the server's version, so a machine refresh that
    landed while the doctor was typing is never overwritten by the editor's older copy. Without `touched` the whole body wins."""
    old = old or {}
    owned, dismissed = set(old.get("owned") or []), set(old.get("dismissed") or [])
    t = None if touched is None else set(touched)
    new = {**new}
    for sec in (*TEXT, "medicines", "procedures"):
        o, n = _index(old, sec), _index(new, sec)
        if t is not None:
            merged = []
            for k, item in n.items():
                merged.append(item if (f"{sec}:{k}" in t or k not in o) else o[k])
            merged += [x for k, x in o.items() if k not in n and f"{sec}:{k}" not in t]
            new[sec] = merged
            n = _index(new, sec)
        for k, item in n.items():
            ref = f"{sec}:{k}"
            if k not in o or (sec == "medicines" and _med_changed(o[k], item)):
                owned.add(ref)
            dismissed.discard(ref)
        for k in o:
            if k not in n:
                dismissed.add(f"{sec}:{k}")
                owned.discard(f"{sec}:{k}")
    if t is not None and "follow_up:follow_up" not in t:
        new["follow_up_days"] = old.get("follow_up_days")
    if new.get("follow_up_days") != old.get("follow_up_days"):
        (owned if new.get("follow_up_days") else dismissed).add("follow_up:follow_up")
        (dismissed if new.get("follow_up_days") else owned).discard("follow_up:follow_up")
    out = {**new, "owned": sorted(owned), "dismissed": sorted(dismissed), "sources": old.get("sources") or {}, "acks": old.get("acks") or {}}
    out["engine"] = old.get("engine") or "doctor"
    out["notices"] = old.get("notices") or []
    return _refresh_review(out)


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
    return _refresh_review(out)
