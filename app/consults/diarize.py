"""Who spoke a line. Three methods, and each line says which one labelled it (speaker_by):
  voice    the clip's voice matches the doctor's enrolled voiceprint (voice.py). Real, as good as the model.
  cluster  no voiceprint: the voices in this consult are split into two groups by sound (real), and the group that sounds like it
           is giving the orders is called the doctor (the role is a guess from the words).
  guess    too little audio, no model, or a typed line: the words alone, which is weak. A line with no cue keeps the speaker before it.
The screen marks guesses and lets the doctor flip any line. A flipped line is final and is never used to train anything."""
import re

DOCTOR = re.compile(
    r"\b(prescrib|diagnos|i will (?:give|start|write|advise)|i'll (?:give|start|write)|let me (?:check|examine|see)|take (?:this|one|two|the)|"
    r"tablet|capsule|syrup|injection|twice a day|thrice|three times|once a day|after food|before food|for \d+ days|"
    r"come back|follow[- ]?up|review (?:after|in)|get (?:a |the )?(?:test|scan|x-?ray|blood)|do you have|are you|have you|any (?:pain|allerg|fever)|"
    r"how long|since when|open your mouth|breathe|your (?:bp|blood pressure|pulse|report|sugar)|it is (?:a )?(?:viral|bacterial)|"
    r"looks like|nothing to worry|avoid|drink plenty|rest)\b|\?\s*$|"
    r"(?:दवा|गोली|दिन तक|दिन के लिए|दिन में|जांच|जाँच|खाने के बाद|आपको|आप को|लिख|लीजिए|कीजिए|दीजिए|खाइए|पीजिए|दिखाइए|बताइए|सलाह|निदान|कितने दिन|कब से|क्या आप)", re.I)
PATIENT = re.compile(
    r"\b(i have|i am|i'm|i feel|i got|my (?:head|chest|stomach|throat|body|leg|back|child|son|daughter)|since (?:yesterday|last|\d)|"
    r"for (?:the last )?\d+ days? now|it hurts|it started|not able to|can't|cannot|doctor,|thank you|yes|no,? doctor|i was|i take|i am taking|i'm taking|"
    r"hurts|pain in|feeling)\b|(?:मुझे|मेरे|मेरी|मेरा|मैं |दर्द है|बुखार है|खांसी है|नहीं डॉक्टर|जी हां|हां डॉक्टर|डॉक्टर साहब|हमें|रहा है|रही है)", re.I)


def cue(text: str) -> int:
    """Positive when the words sound like a doctor, negative when they sound like a patient."""
    return len(DOCTOR.findall(text)) - len(PATIENT.findall(text))


def guess(text: str, prev: str | None) -> str:
    """doctor or patient from the words. A line with no cue keeps the speaker before it: clips are cut every few seconds, so the next
    clip is usually the same person finishing the sentence, and taking turns would be wrong more often than right."""
    c = cue(text)
    if c > 0:
        return "doctor"
    if c < 0:
        return "patient"
    return prev if prev in ("doctor", "patient") else "doctor"


DOCTOR_MATCH = 0.40     # cosine similarity to the enrolled voice at or above which a clip is the doctor. Same voice scored 0.50 to 0.80 and
                        # different voices 0.0 to 0.28 on synthetic speech, so this sits between them. Real rooms are noisier.
SINGLE_SPEAKER = 0.55   # two voice groups whose centres are this alike are one person


def _unit(v):
    import numpy as np
    v = np.asarray(v, dtype=np.float64)
    return v / (np.linalg.norm(v) or 1.0)


def assign(segs: list[dict], enrolled: list[float] | None) -> dict[int, tuple[str, str]]:
    """segs: audio lines in order, [{seq, text, emb, by}]. Returns {seq: (speaker, method)} for lines whose label should change to
    a voice based one. Lines the doctor labelled by hand or typed (by manual or typed) are never touched."""
    import numpy as np
    live = [x for x in segs if x["by"] not in ("manual", "typed") and x.get("emb")]
    if not live:
        return {}
    if enrolled:
        d = _unit(enrolled)
        return {x["seq"]: (("doctor" if float(_unit(x["emb"]) @ d) >= DOCTOR_MATCH else "patient"), "voice") for x in live}
    E = np.stack([_unit(x["emb"]) for x in live])
    if len(live) < 2:
        return {}
    sims = E @ E.T
    i, j = np.unravel_index(np.argmin(sims), sims.shape)
    c = np.stack([E[i], E[j]])
    for _ in range(8):
        lab = np.argmax(E @ c.T, axis=1)
        if len(set(lab)) < 2:
            return {}
        c = np.stack([_unit(E[lab == k].mean(axis=0)) for k in (0, 1)])
    if float(c[0] @ c[1]) >= SINGLE_SPEAKER:
        return {}
    score = [sum(cue(live[n]["text"]) for n in range(len(live)) if lab[n] == k) for k in (0, 1)]
    if score[0] == score[1]:
        return {}  # two voices, but nothing to say which one is the doctor: keep the word guess
    doc = 0 if score[0] > score[1] else 1
    return {live[n]["seq"]: ("doctor" if lab[n] == doc else "patient", "cluster") for n in range(len(live))}
