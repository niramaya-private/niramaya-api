"""Who spoke a line. HONEST: this is a guess from the words, not voice recognition.
Sarvam diarises batch recordings, but the live clips from the browser microphone are transcribed one by one, so there is no
speaker information in them. The guess uses what each side typically says and falls back to taking turns. The screen marks
every guessed line and lets the doctor flip it with one tap. A flipped line is never guessed again."""
import re

DOCTOR = re.compile(
    r"\b(prescrib|diagnos|i will (?:give|start|write|advise)|i'll (?:give|start|write)|let me (?:check|examine|see)|take (?:this|one|two|the)|"
    r"tablet|capsule|syrup|injection|twice a day|thrice|three times|once a day|after food|before food|for \d+ days|"
    r"come back|follow[- ]?up|review (?:after|in)|get (?:a |the )?(?:test|scan|x-?ray|blood)|do you have|are you|have you|any (?:pain|allerg|fever)|"
    r"how long|since when|open your mouth|breathe|your (?:bp|blood pressure|pulse|report|sugar)|it is (?:a )?(?:viral|bacterial)|"
    r"looks like|nothing to worry|avoid|drink plenty|rest)\b|\?\s*$|"
    r"(?:डॉक्टर|दवा|गोली|दिन तक|दिन के लिए|दिन में|जांच|खाने के बाद|आपको)", re.I)
PATIENT = re.compile(
    r"\b(i have|i am|i'm|i feel|i got|my (?:head|chest|stomach|throat|body|leg|back|child|son|daughter)|since (?:yesterday|last|\d)|"
    r"for (?:the last )?\d+ days? now|it hurts|it started|not able to|can't|cannot|doctor,|thank you|yes|no,? doctor|i was|i take|i am taking|i'm taking|"
    r"hurts|pain in|feeling)\b|(?:मुझे|मेरे|मेरी|मैं|दर्द है|बुखार है|खांसी है|नहीं डॉक्टर|जी हां)", re.I)


def guess(text: str, prev: str | None) -> str:
    """doctor or patient. prev is the speaker of the line before, or None."""
    d, p = len(DOCTOR.findall(text)), len(PATIENT.findall(text))
    if d > p:
        return "doctor"
    if p > d:
        return "patient"
    # no cue either way: the other person usually answers
    return "patient" if prev == "doctor" else "doctor" if prev == "patient" else "doctor"
