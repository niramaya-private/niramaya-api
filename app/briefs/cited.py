"""Draft text that must cite its facts. A bullet with no valid citation is dropped, never shown (cite or refuse).

Facts go in numbered. With no model key the offline fake keeps each fact as its own bullet, in the record's own words. With a
key the language model may only reorder and rephrase, and each line must end with the numbers of the facts it uses [F1]."""
import logging
import re
from dataclasses import dataclass

from app.providers import llm

log = logging.getLogger("niramaya.cited")
CITE = re.compile(r"\[F(\d+)\]")
SYSTEM = ("You write a short factual brief for a doctor. Use ONLY the numbered facts. One bullet per line. End every bullet with the "
          "fact numbers it relies on, like [F1][F3]. Never add a fact, a diagnosis or advice that is not in the list. If the facts are "
          "empty answer with nothing.")


@dataclass
class Fact:
    group: str       # section heading
    text: str
    source: str      # patient_answer | chart
    ref: str         # where it came from, e.g. symptoms[0] or lab:<uuid>
    label: str       # short human label for the citation


async def compose(facts: list[Fact]) -> tuple[list[tuple[str, dict]], str]:
    """Returns ([(group, {text, cite})], engine). Engine is the provider that wrote it, or 'rules' for the offline path."""
    if not facts:
        return [], "rules"
    if llm.provider_name() != "fake":
        try:
            numbered = "\n".join(f"[F{i + 1}] ({f.group}) {f.text}" for i, f in enumerate(facts))
            res = await llm.chat([{"role": "user", "content": numbered}], system=SYSTEM)
            out = []
            for line in res.text.splitlines():
                nums = [int(n) for n in CITE.findall(line)]
                body = CITE.sub("", line).strip(" -*\t")
                if not body or not nums or any(n < 1 or n > len(facts) for n in nums):
                    continue  # no citation or an invented one: dropped
                f = facts[nums[0] - 1]
                out.append((f.group, {"text": body, "cite": _cite(f)}))
            if out:
                return out, res.provider
        except llm.LLMUnavailable as exc:
            log.warning("brief model unavailable (%s), using rules", exc.code)
    return [(f.group, {"text": f.text, "cite": _cite(f)}) for f in facts], "rules"


def _cite(f: Fact) -> dict:
    return {"source": f.source, "ref": f.ref, "label": f.label}


def sections(rows: list[tuple[str, dict]]) -> list[dict]:
    order: dict[str, list[dict]] = {}
    for g, b in rows:
        order.setdefault(g, []).append(b)
    return [{"heading": g, "bullets": b} for g, b in order.items()]
