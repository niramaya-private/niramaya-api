"""Words for the history: transcripts, patient questions, reminders. Patient lines are in the patient's language with the English next to them."""
import random

HI = dict(
    c=lambda cs, sex: (f"डॉक्टर साहब, मुझे {cs} की तकलीफ़ है।", f"Doctor, I have {cs}."),
    adh=lambda cs, sex: ("दवाइयाँ ज़्यादातर रोज़ लेता हूँ, कभी कभी भूल जाता हूँ।" if sex == "male" else "दवाइयाँ ज़्यादातर रोज़ लेती हूँ, कभी कभी भूल जाती हूँ।", "I take my medicines most days, sometimes I forget."),
    ok=lambda cs, sex: ("ठीक है डॉक्टर साहब, धन्यवाद।", "Okay doctor, thank you."),
)
ML = dict(
    c=lambda cs, sex: (f"ഡോക്ടർ, എനിക്ക് {cs} ഉണ്ട്.", f"Doctor, I have {cs}."),
    adh=lambda cs, sex: ("മരുന്ന് മിക്കവാറും സമയത്ത് കഴിക്കാറുണ്ട്, ചിലപ്പോൾ മറന്നുപോകും.", "I take my medicines mostly on time, sometimes I forget."),
    ok=lambda cs, sex: ("ശരി ഡോക്ടർ, നന്ദി.", "Okay doctor, thank you."),
)
EN_OPEN = ["What brings you in today?", "How have you been since the last visit?", "Tell me what has been troubling you.", "Good morning. What is the problem today?"]
EN_C = ["I have had {cs}.", "Mostly {cs}, doctor.", "It is the {cs} again.", "Since a few days there is {cs}."]
EN_ADH = ["I take them regularly, I miss one now and then.", "Mostly on time. Weekends are harder.", "Yes, every day, except when I travelled.", "I forgot a few evening doses this month."]
EN_OK = ["Okay, I will follow that. Thank you, doctor.", "Understood. I will come back as advised.", "Alright, thank you."]


def transcript(c: dict, lang: str, sex: str, vit_line: str, rng: random.Random) -> list[tuple]:
    """[(speaker, text, lang, text_en or None)] for one consult, 9 to 11 lines."""
    cs = " and ".join(c["cs"][:2]).lower()
    loc = {"hi": HI, "ml": ML}.get(lang)
    plan = ", ".join(m["name"] for m in c["meds"] if m["action"] == "start") or "no new medicine"
    stops = [m["name"] for m in c["meds"] if m["action"] == "stop"]
    lines = [("doctor", rng.choice(EN_OPEN), "en", None)]
    if loc:
        t, en = loc["c"](cs, sex)
        lines.append(("patient", t, lang if lang != "ml" else "ml", en))
    else:
        lines.append(("patient", rng.choice(EN_C).format(cs=cs), "en", None))
    lines.append(("doctor", "Any other symptoms? Have you been taking your medicines regularly?", "en", None))
    if loc:
        t, en = loc["adh"](cs, sex)
        lines.append(("patient", t, lang, en))
    else:
        lines.append(("patient", rng.choice(EN_ADH), "en", None))
    if vit_line:
        lines.append(("doctor", vit_line, "en", None))
    lines.append(("doctor", f"This looks like {c['dx'][0].lower()}.", "en", None))
    if c["meds"]:
        lines.append(("doctor", f"I will prescribe {plan}." + (f" Stop {', '.join(stops)}." if stops else ""), "en", None))
    else:
        lines.append(("doctor", "No change in your medicines for now.", "en", None))
    if c["tests"]:
        lines.append(("doctor", f"Please get these tests done: {', '.join(c['tests'])}.", "en", None))
    if c["adv"]:
        lines.append(("doctor", c["adv"][0] + ".", "en", None))
    if c["fu"]:
        lines.append(("doctor", f"Come back in about {c['fu']} days, or earlier if it gets worse.", "en", None))
    if loc:
        t, en = loc["ok"](cs, sex)
        lines.append(("patient", t, lang, en))
    else:
        lines.append(("patient", rng.choice(EN_OK), "en", None))
    return lines


REMINDERS = [
    ("Upload your latest report", "Please upload your most recent lab report in the app before your next visit.", "reminder"),
    ("A gentle note on your readings", "Your readings were a little above range this week. Please keep up the daily walk and bring your log.", "note"),
    ("Follow up reminder", "Your follow up is due soon. Please book a slot in the app.", "followup"),
    ("Medicine reminder", "Please take your evening tablet every day. Set an alarm if it helps.", "reminder"),
]
