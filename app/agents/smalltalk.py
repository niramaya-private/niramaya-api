"""Intent gate before retrieval: greetings, thanks, goodbyes and capability questions get a fixed friendly reply.
No tools, no knowledge base, no model call, no sources. Deterministic word lists in English, Hindi, Hinglish (Hindi in Roman letters)
and the greetings of the other supported scripts. Anything with a real topic in it is not small talk and goes on to the normal path."""
import re
import unicodedata

# Filler words that carry no topic. Used here and by retrieval, so a Hinglish sentence never "matches" a rule on a stray word.
FILLER_ROMAN = {"hai", "hain", "ho", "hoon", "hun", "tha", "thi", "the", "kya", "ke", "ka", "ki", "ko", "se", "me", "mein", "main", "mai", "par", "pe", "ne", "bhai", "bhaiya", "yaar", "dost",
                "ji", "sahab", "sahib", "sir", "madam", "bro", "nahi", "nahin", "na", "aap", "aapka", "aapki", "tum", "tumhara", "tumhari", "mujhe", "mera", "meri", "hum", "humein", "batao", "bataiye",
                "bataye", "bata", "dijiye", "do", "kaise", "kaisa", "kaisi", "kab", "kitna", "kitne", "kitni", "kahan", "kyun", "kyon", "ye", "yeh", "wo", "woh", "aur", "toh", "to", "bhi", "hi", "abhi",
                "wala", "wale", "wali", "karo", "kijiye", "kar", "karna", "chahiye", "sakta", "sakte", "sakti", "raha", "rahi", "rahe", "koi", "kuch", "iska", "uska", "isme", "usme", "liye", "lie", "doctor", "dr"}
FILLER_DEVANAGARI = {"है", "हैं", "हो", "हूँ", "हूं", "था", "थी", "थे", "क्या", "के", "का", "की", "को", "से", "में", "मैं", "पर", "ने", "भाई", "यार", "जी", "साहब", "सर", "नहीं", "न", "आप", "आपका", "तुम",
                     "मुझे", "मेरा", "बताओ", "बताइए", "कैसे", "कैसा", "कब", "कितना", "ये", "यह", "वो", "वह", "और", "तो", "भी", "ही", "वाला", "वाले", "करो", "कुछ", "डॉक्टर"}
FILLER_EN = {"is", "are", "am", "the", "a", "an", "of", "to", "in", "on", "at", "it", "this", "that", "there", "please", "pls", "just", "some", "any", "tell", "me", "you", "your", "my", "i", "we", "us"}
FILLER = FILLER_ROMAN | FILLER_DEVANAGARI | FILLER_EN

_NAMES = r"(?:bhai(?:ya)?|ji|sir|madam|yaar|dost|bro|buddy|friend|assistant|niramaya|nirmaya|doctor|dr|भाई|जी|यार|सर|साहब|sahab|sahib)"
_P = {
    "capability": [r"who are you", r"what are you", r"who r u", r"what(?:s| is) your name", r"what can you do", r"what do you do", r"how can you help(?: me)?", r"can you help(?: me)?", r"help(?: me)?", r"what are your features",
                   r"(?:tum|aap) kaun (?:ho|hain|hai)", r"(?:tum|aap) kya (?:ho|hain)", r"(?:tumhara|aapka) naam kya (?:hai|hain)", r"(?:tum|aap) kya (?:kar|karte)(?: sakte| sakti)?(?: ho| hain| hai)?", r"madad(?: karo| kijiye| chahiye)?",
                   r"मदद(?: करो| कीजिए| चाहिए)?", r"आप कौन हैं", r"तुम कौन हो", r"आप क्या (?:कर सकते हैं|करते हैं)", r"तुम क्या (?:कर सकते हो|करते हो)", r"आपका नाम क्या है", r"तुम्हारा नाम क्या है"],
    "thanks": [r"thanks?(?: a lot| so much| again)?", r"thank you(?: so much| very much)?", r"thankyou", r"thx", r"ty", r"much appreciated", r"(?:bahut |bohot )?(?:shukriya|shukria|dhanyavad|dhanyawad)", r"धन्यवाद", r"(?:बहुत )?शुक्रिया", r"आभार",
               r"நன்றி", r"ధన్యవాదాలు", r"ಧನ್ಯವಾದಗಳು|ಧನ್ಯವಾದ", r"നന്ദി", r"ধন্যবাদ"],
    "bye": [r"bye(?: bye)?", r"good ?bye", r"see you(?: later| soon)?", r"take care", r"alvida", r"phir milenge", r"अलविदा", r"फिर मिलेंगे"],
    "greet": [r"hel+o+", r"hi+", r"hey+(?: there)?", r"heya", r"hola", r"yo", r"namaste", r"namaskar", r"namaskaram", r"pranam", r"sat sri akal", r"good (?:morning|afternoon|evening|day)", r"नमस्ते", r"नमस्कार", r"हेलो", r"हैलो", r"हाय", r"सुप्रभात",
              r"வணக்கம்", r"నమస్కారం|నమస్తే", r"ನಮಸ್ಕಾರ", r"നമസ്കാരം|ഹലോ", r"নমস্কার|নমস্তে", r"प्रणाम"],
    "howru": [r"how are you(?: doing| today)?", r"how r u", r"how do you do", r"how(?:s| is) it going", r"how are things", r"what(?:s| is) up", r"wass?up", r"sup", r"you ok(?:ay)?", r"are you (?:ok|okay|there|alive)",
              r"kya haal(?: hai| hain| chaal)?", r"(?:aap |tum )?kaise (?:ho|hain|hai)", r"(?:aap |tum )?kaisa? (?:ho|hai)", r"sab (?:theek|thik)(?: hai)?", r"kya chal raha(?: hai)?", r"kya khabar", r"kaisa chal raha(?: hai)?",
              r"(?:आप |तुम )?कैसे (?:हैं|हो|है)", r"क्या हाल(?: है| चाल)?", r"सब ठीक(?: है)?", r"क्या चल रहा है"],
    "ack": [r"ok(?:ay)?", r"cool", r"great", r"nice", r"fine", r"alright", r"good", r"accha|achha|acha", r"theek(?: hai)?|thik(?: hai)?", r"sahi(?: hai)?", r"ठीक है", r"अच्छा"],
}
_ALL = {k: re.compile(r"(?:" + "|".join(v) + r")") for k, v in _P.items()}
_ANY = re.compile(r"(?:" + "|".join(p for v in _P.values() for p in v) + r"|" + _NAMES + r"|ke|ka|ki|hai|ho|toh|to|aap|tum|आप|तुम|के|है|हो|तो)(?:\s+(?:" + "|".join(p for v in _P.values() for p in v) + r"|" + _NAMES + r"|ke|ka|ki|hai|ho|toh|to|aap|tum|आप|तुम|के|है|हो|तो))*")
PRIORITY = ["capability", "thanks", "bye", "howru", "greet", "ack"]
HINGLISH_MARKERS = {"kya", "hai", "hain", "kaise", "kaisa", "kaun", "tum", "aap", "bhai", "namaste", "namaskar", "shukriya", "shukria", "dhanyavad", "dhanyawad", "madad", "karo", "sakte", "naam", "theek", "thik", "accha", "haal", "chal", "raha", "yaar", "alvida", "pranam", "khabar"}


def _norm(text: str) -> str:
    t = unicodedata.normalize("NFC", text).lower()
    t = re.sub(r"[^\wऀ-෿\s]", " ", t)  # punctuation out, every Indic block stays (matras are not \w)
    return re.sub(r"\s+", " ", t.replace("_", " ")).strip()


def classify(text: str) -> str | None:
    """greet, howru, thanks, bye, ack or capability when the whole message is small talk, else None. A message with a topic in it is None."""
    t = _norm(text)
    if not t or len(t) > 80:
        return None
    if not _ANY.fullmatch(t):
        return None
    for kind in PRIORITY:
        if _ALL[kind].search(t):
            return kind
    return None


def style(text: str, language: str | None) -> str:
    """The reply style: en, hinglish, hi (Devanagari) or another language code (translated). Follows the script the doctor typed, then the language field."""
    if re.search(r"[ऀ-ॿ]", text):
        return "hi"
    for code, rng in (("ta", r"[஀-௿]"), ("te", r"[ఀ-౿]"), ("kn", r"[ಀ-೿]"), ("ml", r"[ഀ-ൿ]"), ("bn", r"[ঀ-৿]")):
        if re.search(rng, text):
            return code
    if set(_norm(text).split()) & HINGLISH_MARKERS:
        return "hinglish"
    if language and language not in ("en", "hi"):
        return language  # English typed in Roman letters stays English for Hindi (the typed words decide), other languages are translated
    return "en"


CAP = {
    "en": "I can look up a patient's record, check procedures and medicines for safety findings, search your own rules and earlier consults, and draft messages for you to review. What would you like to do?",
    "hinglish": "Main kisi patient ka record dekh sakta hoon, procedure aur medicines ki safety check kar sakta hoon, aapke apne rules aur pichhle consults mein search kar sakta hoon, aur messages ka draft bana sakta hoon. Bataiye, kya karna hai?",
    "hi": "मैं किसी मरीज़ का रिकॉर्ड देख सकता हूँ, प्रक्रियाओं और दवाओं की सुरक्षा जाँच कर सकता हूँ, आपके अपने नियमों और पिछले परामर्शों में खोज सकता हूँ, और संदेशों का मसौदा बना सकता हूँ। बताइए, क्या करना है?",
}
REPLY = {
    "howru": {"en": "I'm doing well, thank you. ", "hinglish": "Main theek hoon, shukriya. ", "hi": "मैं ठीक हूँ, धन्यवाद। "},
    "greet": {"en": "Hello, doctor. ", "hinglish": "Namaste, doctor. ", "hi": "नमस्ते डॉक्टर। "},
    "capability": {"en": "I'm Niramaya's assistant for doctors. ", "hinglish": "Main doctors ke liye Niramaya ka assistant hoon. ", "hi": "मैं डॉक्टरों के लिए निरामया का सहायक हूँ। "},
    "thanks": {"en": "You're welcome. Ask me anything else about your patients or your own rules whenever you need.", "hinglish": "Koi baat nahi. Apne patients ya apne rules ke baare mein jab chahein poochh sakte hain.", "hi": "कोई बात नहीं। अपने मरीज़ों या अपने नियमों के बारे में जब चाहें पूछिए।"},
    "bye": {"en": "Goodbye, doctor. I'm here whenever you need me.", "hinglish": "Alvida, doctor. Jab zaroorat ho, main yahin hoon.", "hi": "अलविदा डॉक्टर। ज़रूरत हो तो मैं यहीं हूँ।"},
    "ack": {"en": "Okay. Let me know what you would like to look up.", "hinglish": "Theek hai. Bataiye, kya dekhna hai.", "hi": "ठीक है। बताइए, क्या देखना है।"},
}


def reply(kind: str, st: str) -> str:
    """The English reply when st is another language (the caller translates it), else the reply in that style."""
    key = st if st in ("hinglish", "hi") else "en"
    head = REPLY[kind][key]
    return head if kind in ("thanks", "bye", "ack") else head + CAP[key]
