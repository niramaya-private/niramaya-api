"""Hindi and Hinglish into the English words the rule reader knows (extract.py), with no network. A doctor says "dawa din mein teen
baar, paanch din tak, khane ke baad" or writes it in Devanagari; this turns the parts it knows into "three times a day, for 5 days,
after food". What it does not know is left as it was, and the translator (Sarvam) gets a go at the rest. Drug names, doses and numbers
are converted by tables, never guessed."""
import re

END = r"(?![\w\u0900-\u097F])"  # \b does not work after a Devanagari mark
DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
NUM = {"एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "पाच": 5, "छह": 6, "छः": 6, "छे": 6, "सात": 7, "आठ": 8, "नौ": 9, "दस": 10, "बारह": 12, "पंद्रह": 15, "पन्द्रह": 15, "बीस": 20, "तीस": 30,
       "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "chhe": 6, "chhah": 6, "saat": 7, "aath": 8, "nau": 9, "das": 10, "barah": 12, "pandrah": 15, "bees": 20, "tees": 30}
_NUMW = "|".join(sorted(NUM, key=len, reverse=True))
# the generic drug names the safety catalog knows, spelled the way Hindi speech is written
DRUGS = {
    "paracetamol": ["पैरासिटामोल", "पेरासिटामोल", "पैरासीटामोल", "पैरासिटामॉल", "क्रोसिन", "डोलो", "कालपोल", "parasitamol", "crocin", "dolo", "calpol"],
    "amoxicillin": ["एमोक्सिसिलिन", "अमोक्सिसिलिन", "एमोक्सीसिलिन", "एमॉक्सिसिलिन", "amoxycillin"],
    "ibuprofen": ["आइबुप्रोफेन", "इबुप्रोफेन", "ब्रूफेन", "brufen"],
    "diclofenac": ["डाइक्लोफेनेक", "डिक्लोफेनाक", "वोवेरान", "voveran"],
    "cetirizine": ["सेटिरिज़िन", "सेटिरिजिन", "सिट्रीजिन", "सेट्रिज़िन", "सिट्रिजिन", "cetrizine"],
    "azithromycin": ["एज़िथ्रोमाइसिन", "एजिथ्रोमाइसिन", "अज़िथ्रोमाइसिन", "अजिथ्रोमाइसिन", "azithral"],
    "omeprazole": ["ओमेप्राज़ोल", "ओमेप्राजोल", "ओमेज़"],
    "pantoprazole": ["पैंटोप्राज़ोल", "पैंटोप्राजोल", "पेंटोप्राजोल", "पैन्टोप्राजोल", "pan 40"],
    "metformin": ["मेटफॉर्मिन", "मेटफोर्मिन", "मैटफॉर्मिन"],
    "warfarin": ["वारफेरिन", "वारफरिन", "वारफारिन"],
    "aspirin": ["एस्पिरिन", "ऐस्पिरिन", "ऐस्प्रिन"],
    "ciprofloxacin": ["सिप्रोफ्लॉक्सासिन", "सिप्रोफ्लोक्सासिन", "सिप्रो"],
    "metronidazole": ["मेट्रोनिडाज़ोल", "मेट्रोनिडाजोल", "फ्लैजिल"],
    "ondansetron": ["ओन्डेनसेट्रॉन", "ऑनडेनसेट्रोन", "ओंडेन"],
    "domperidone": ["डोमपेरिडोन", "डॉम्पेरिडोन"],
    "salbutamol": ["सैल्बुटामोल", "सालबुटामोल", "वेंटोलिन"],
    "montelukast": ["मॉन्टेलुकास्ट", "मोंटेलुकास्ट"],
    "amlodipine": ["एम्लोडिपिन", "अम्लोडिपिन", "एमलोडिपिन"],
    "atorvastatin": ["एटोरवास्टेटिन", "एटोरवास्टैटिन"],
    "levothyroxine": ["लेवोथायरोक्सिन", "थायरोक्सिन"],
    "folic acid": ["फोलिक एसिड"],
}
SYMPTOM_WORDS = {  # words inside a diagnosis or complaint, Hindi to English; anything unknown is left in Hindi
    "वायरल": "viral", "बुखार": "fever", "बुख़ार": "fever", "खांसी": "cough", "खाँसी": "cough", "जुकाम": "cold", "सर्दी": "cold", "बवासीर": "piles", "कब्ज": "constipation", "कब्ज़": "constipation",
    "दस्त": "diarrhoea", "उल्टी": "vomiting", "चक्कर": "dizziness", "कमज़ोरी": "weakness", "कमजोरी": "weakness", "संक्रमण": "infection", "बैक्टीरियल": "bacterial", "एलर्जी": "allergy",
    "शुगर": "diabetes", "मधुमेह": "diabetes", "डायबिटीज": "diabetes", "ब्लड प्रेशर": "blood pressure", "उच्च रक्तचाप": "hypertension", "अम्लता": "acidity", "एसिडिटी": "acidity",
}
HINGLISH = [  # Latin spelling of Hindi, whole words
    (r"\b(?:bukhar|bukhaar)\b", "fever"), (r"\bkhansi\b", "cough"), (r"\bjukam\b", "cold"), (r"\bsir ?dard\b", "headache"), (r"\bpet ?dard\b", "stomach pain"),
    (r"\bgale (?:me|mein) dard\b", "sore throat"), (r"\bsine (?:me|mein) dard\b", "chest pain"), (r"\bulti\b", "vomiting"), (r"\bdast\b", "diarrhoea"), (r"\bkabz\b", "constipation"),
    (r"\bchakkar\b", "dizziness"), (r"\bkamzori\b", "weakness"), (r"\bdawa(?:i)?\b", "tablet"), (r"\bgoli\b", "tablet"), (r"\bsyrup\b", "syrup"),
    (r"\bkhane ke baad\b", "after food"), (r"\bkhane se pehle\b", "before food"), (r"\bkhali pet\b", "empty stomach"),
    (r"\bdin (?:me|mein) (?:(" + _NUMW + r")) baar\b", lambda m: _times(NUM[m.group(1).lower()])), (r"\b(" + _NUMW + r") din (?:tak|ke liye)\b", lambda m: f"for {NUM[m.group(1).lower()]} days"),
    (r"\b(" + _NUMW + r") (?:hafte|hafta|week)\b", lambda m: f"{NUM[m.group(1).lower()]} weeks"), (r"\bsubah\b", "morning"), (r"\bshaam\b", "evening"), (r"\braat (?:ko|me|mein)\b", "at night"),
    (r"\b(?:dobara|wapas|phir) (?:aana|aaiye|aaiyega|dikhana|dikhaiye)\b", "come back"), (r"\bpaani\b", "water"), (r"\baaram\b", "rest"),
]


def _times(n: int) -> str:
    return {1: "once a day", 2: "twice a day", 3: "three times a day", 4: "four times a day"}.get(n, f"{n} times a day")


def _devanagari_numbers(t: str) -> str:
    t = t.translate(DIGITS)
    t = re.sub(r"(?<![\w])(" + _NUMW + r")\s+सौ" + END, lambda m: str(NUM[m.group(1)] * 100), t)  # "पांच सौ" is 500
    t = re.sub(r"(?<![\w])(\d+)\s+सौ" + END, lambda m: str(int(m.group(1)) * 100), t)
    t = re.sub(r"(?<![\wऀ-ॿ])(" + "|".join(k for k in sorted(NUM, key=len, reverse=True) if ord(k[0]) > 0x900) + r")(?![\wऀ-ॿ])", lambda m: str(NUM[m.group(1)]), t)
    return t


def has_devanagari(t: str) -> bool:
    return any(0x0900 <= ord(c) <= 0x097F for c in t)


def normalize(text: str) -> str:
    """The same sentence with what the tables know in English. Idempotent, and a pure English line comes back unchanged."""
    t = text
    for generic, names in DRUGS.items():
        for n in sorted(names, key=len, reverse=True):
            t = re.sub(r"(?<![\wऀ-ॿ])" + re.escape(n) + r"(?![\wऀ-ॿ])", generic, t, flags=re.I)
    if not has_devanagari(t) and not re.search(r"\b(?:dawa|goli|din|baar|khane|subah|shaam|raat|bukhar|khansi)\b", t, re.I):
        return t
    t = _devanagari_numbers(t)
    t = re.sub(r"(मिलीग्राम|मिली ग्राम|मि\.ग्रा\.|एमजी)", "mg", t)
    t = re.sub(r"माइक्रोग्राम" + END, "mcg", t)
    t = re.sub(r"(?<![\w\u0900-\u097F])ग्राम" + END, "g", t)
    t = re.sub(r"(?:मिलीलीटर|एमएल)" + END, "ml", t)
    t = re.sub(r"(\d+)\s*(mg|mcg|g|ml)\b", r"\1 \2", t)
    # how often
    t = re.sub(r"दिन\s*(?:में|मे)\s*(\d+)\s*बार", lambda m: _times(int(m.group(1))), t)
    t = re.sub(r"(\d+)\s*बार\s*(?:रोज़|रोज|प्रतिदिन|दिन में)?", lambda m: _times(int(m.group(1))), t)
    t = re.sub(r"सुबह\s*(?:और|व|-)?\s*शाम", "twice a day, morning and evening", t)
    t = re.sub(r"रात\s*(?:को|में|मे)?\s*(?:सोने से पहले)?", "at night ", t) if "रात" in t else t
    t = re.sub(r"\bरोज़?\s*(?:एक बार|1 बार)", "once a day", t)
    # for how long, and when to come back
    t = re.sub(r"(\d+)\s*(?:दिन|दिनों)\s*(?:तक|के लिए|के लिये)", r"for \1 days", t)
    t = re.sub(r"(\d+)\s*(?:हफ्ते|हफ़्ते|सप्ताह|हफ्ता)\s*(?:तक|के लिए)", r"for \1 weeks", t)
    t = re.sub(r"(\d+)\s*(?:महीने|माह)\s*(?:तक|के लिए)", r"for \1 months", t)
    t = re.sub(r"(\d+)\s*(दिन|हफ्ते|हफ़्ते|सप्ताह|महीने)\s*(?:बाद|में)\s*(?:दोबारा|फिर|वापस)?\s*(?:दिखाइए|दिखाइये|आइए|आइये|मिलिए|आना|दिखाना|दिखाएं|दिखाइएगा)",
               lambda m: f"come back after {m.group(1)} {'days' if m.group(2) == 'दिन' else 'months' if m.group(2) == 'महीने' else 'weeks'}", t)
    t = re.sub(r"एक\s*(?:हफ्ते|हफ़्ते|सप्ताह)\s*बाद\s*(?:दोबारा|फिर|वापस)?\s*(?:दिखाइए|आइए|मिलिए|आना|दिखाना)", "come back after 1 week", t)
    t = re.sub(r"(\d+)\s*(?:दिन|दिनों)\s*से", r"for \1 days", t)
    # food
    t = re.sub(r"खाने\s*के\s*बाद|भोजन\s*के\s*बाद", "after food", t)
    t = re.sub(r"खाने\s*से\s*पहले|भोजन\s*से\s*पहले", "before food", t)
    t = re.sub(r"खाने\s*के\s*साथ", "with food", t)
    t = re.sub(r"खाली\s*पेट", "empty stomach", t)
    # what the doctor does and advises
    t = re.sub(r"(?:लिख\s*रहा\s*हूँ|लिख\s*रहा\s*हूं|लिखता\s*हूँ|लिखता\s*हूं|दे\s*रहा\s*हूँ|दे\s*रहा\s*हूं|देता\s*हूँ|देता\s*हूं|दूंगा|दूँगा)", "prescribe", t)
    t = re.sub(r"(?:लीजिए|लीजिये|लें|लेनी है|लेना है|खाइए|खाइये)", "take", t)
    t = re.sub(r"(?:गोली|टैबलेट|दवा|दवाई)", "tablet", t)
    t = re.sub(r"(?:खूब|ज्यादा|ज़्यादा|काफी)\s*पानी\s*(?:पीजिए|पीजिये|पिएं|पियें|पीना)", "drink plenty of water", t)
    t = re.sub(r"आराम\s*(?:कीजिए|कीजिये|करें|करना)", "rest", t)
    t = re.sub(r"परहेज़?\s*(?:कीजिए|करें|करना)", "avoid", t)
    t = re.sub(r"सलाह", "advise", t)
    t = re.sub(r"(?:जांच|जाँच)\s*(?:करवाइए|करवाइये|करवाएं|करा\s*लीजिए|कराएं)", "get a test done", t)
    # a plain statement from the doctor: "आपको वायरल बुखार है." is a diagnosis
    t = re.sub(r"आपको\s+([^?।.,]{3,40}?)\s+(?:है|हुआ है|हो गया है)\s*(?=[।.,;]|$)",
               lambda m: "diagnosis is " + " ".join(SYMPTOM_WORDS.get(w, w) for w in m.group(1).split()) if "क्या" not in m.group(0) else m.group(0), t)
    for pat, rep in HINGLISH:
        t = re.sub(pat, rep, t, flags=re.I)
    for hi, en in sorted(SYMPTOM_WORDS.items(), key=lambda kv: -len(kv[0])):
        t = re.sub(r"(?<![\wऀ-ॿ])" + re.escape(hi) + r"(?![\wऀ-ॿ])", en, t)
    return re.sub(r"[ \t]+", " ", t).strip()
