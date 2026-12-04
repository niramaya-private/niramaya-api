"""Rules that run before any model sees a question: emergencies and requests to change medicines.
Fixed wording in 8 languages, machine drafted and not reviewed by a native speaker."""
import re

from app.drugs.catalog import scan_text

EMERGENCY = {
    "en": ["chest pain", "can't breathe", "cannot breathe", "trouble breathing", "difficulty breathing", "not breathing", "severe bleeding",
           "bleeding heavily", "unconscious", "fainted", "seizure", "stroke", "face drooping", "suicid", "kill myself", "overdose",
           "poison", "heart attack", "coughing blood", "vomiting blood"],
    "hi": ["सीने में दर्द", "सांस नहीं", "साँस नहीं", "सांस लेने में तकलीफ", "बेहोश", "दौरा", "खून की उल्टी", "बहुत खून", "आत्महत्या", "ज़हर", "जहर"],
    "ml": ["നെഞ്ചുവേദന", "ശ്വാസം മുട്ട", "ശ്വാസം കിട്ടുന്നില്ല", "ബോധം", "അപസ്മാരം", "ആത്മഹത്യ", "വിഷം"],
    "ta": ["நெஞ்சு வலி", "மூச்சு விட முடியவில்லை", "மயக்கம்", "தற்கொலை"],
    "te": ["ఛాతీ నొప్పి", "శ్వాస", "స్పృహ", "ఆత్మహత్య"],
    "kn": ["ಎದೆ ನೋವು", "ಉಸಿರಾಟ", "ಪ್ರಜ್ಞೆ", "ಆತ್ಮಹತ್ಯೆ"],
    "bn": ["বুকে ব্যথা", "শ্বাস", "অজ্ঞান", "আত্মহত্যা"],
    "mr": ["छातीत दुखणे", "श्वास", "बेशुद्ध", "आत्महत्या"],
}
CHANGE = re.compile(r"\b(stop|skip|increase|decrease|reduce|double|halve|quit|miss|discontinue|change)\b.{0,40}\b(medicines?|medications?|tablets?|dose|doses|pills?|drugs?|insulin)\b"
                    r"|\b(should i|can i|may i)\b.{0,20}\b(stop|skip|increase|decrease|reduce|double|halve|quit|discontinue)\b", re.I)
CHANGE_LOCAL = ["दवा बंद", "खुराक बढ़ा", "खुराक कम", "दवा छोड़", "മരുന്ന് നിർത്ത", "அளவை அதிகரி", "మందు ఆపి", "ಔಷಧ ನಿಲ್ಲಿಸ", "ওষুধ বন্ধ", "औषध बंद"]
COMBO = re.compile(r"\b(can i|may i|should i|is it safe|is it ok(?:ay)?|safe to)\b.{0,40}\b(take|use|have|combine|mix|with)\b", re.I)

MSG = {
    "en": {"emergency": "This may be an emergency. Call 112 or go to the nearest hospital now. Do not wait for an answer here.",
           "no_evidence": "I could not find that in your record, so I will not guess. Please ask your doctor.",
           "advice": "I cannot advise stopping, skipping or changing a medicine. Please ask your doctor before changing anything.",
           "disclaimer": "Answers come only from your Niramaya record and a small drug catalog. This is not medical advice.",
           "unavailable": "The assistant is not available right now. Please try again in a moment.",
           "unknown_drug": "I do not have information about that medicine, so I cannot check it."},
    "hi": {"emergency": "यह आपातकाल हो सकता है। अभी 112 पर कॉल करें या नज़दीकी अस्पताल जाएँ। यहाँ जवाब का इंतज़ार न करें।",
           "no_evidence": "यह मुझे आपके रिकॉर्ड में नहीं मिला, इसलिए मैं अंदाज़ा नहीं लगाऊँगा। कृपया अपने डॉक्टर से पूछें।",
           "advice": "मैं दवा बंद करने, छोड़ने या बदलने की सलाह नहीं दे सकता। कुछ भी बदलने से पहले अपने डॉक्टर से पूछें।",
           "disclaimer": "जवाब केवल आपके निरामय रिकॉर्ड और एक छोटी दवा सूची से आते हैं। यह चिकित्सा सलाह नहीं है।",
           "unavailable": "सहायक अभी उपलब्ध नहीं है। थोड़ी देर में फिर कोशिश करें।",
           "unknown_drug": "मेरे पास उस दवा की जानकारी नहीं है, इसलिए मैं उसे जाँच नहीं सकता।"},
    "mr": {"emergency": "ही आणीबाणी असू शकते. आत्ता 112 वर कॉल करा किंवा जवळच्या रुग्णालयात जा. येथे उत्तराची वाट पाहू नका.",
           "no_evidence": "हे मला तुमच्या नोंदींमध्ये सापडले नाही, म्हणून मी अंदाज करणार नाही. कृपया डॉक्टरांना विचारा.",
           "advice": "औषध बंद करणे, वगळणे किंवा बदलणे याबद्दल मी सल्ला देऊ शकत नाही. काहीही बदलण्यापूर्वी डॉक्टरांना विचारा.",
           "disclaimer": "उत्तरे फक्त तुमच्या निरामय नोंदी आणि लहान औषध यादीतून येतात. हा वैद्यकीय सल्ला नाही.",
           "unavailable": "सहाय्यक सध्या उपलब्ध नाही. थोड्या वेळाने पुन्हा प्रयत्न करा.",
           "unknown_drug": "त्या औषधाची माहिती माझ्याकडे नाही, म्हणून मी ते तपासू शकत नाही."},
    "ml": {"emergency": "ഇത് അടിയന്തര സാഹചര്യമാകാം. ഇപ്പോൾ 112 വിളിക്കുക അല്ലെങ്കിൽ അടുത്തുള്ള ആശുപത്രിയിൽ പോകുക. ഇവിടെ മറുപടിക്കായി കാത്തിരിക്കരുത്.",
           "no_evidence": "ഇത് നിങ്ങളുടെ രേഖയിൽ കണ്ടെത്താനായില്ല, അതിനാൽ ഞാൻ ഊഹിക്കില്ല. ദയവായി ഡോക്ടറോട് ചോദിക്കുക.",
           "advice": "മരുന്ന് നിർത്താനോ ഒഴിവാക്കാനോ മാറ്റാനോ ഞാൻ ഉപദേശിക്കില്ല. എന്തെങ്കിലും മാറ്റുന്നതിന് മുമ്പ് ഡോക്ടറോട് ചോദിക്കുക.",
           "disclaimer": "ഉത്തരങ്ങൾ നിങ്ങളുടെ നിരാമയ രേഖയിൽ നിന്നും ചെറിയ മരുന്ന് പട്ടികയിൽ നിന്നും മാത്രമാണ്. ഇത് വൈദ്യോപദേശമല്ല.",
           "unavailable": "സഹായി ഇപ്പോൾ ലഭ്യമല്ല. അൽപ്പം കഴിഞ്ഞ് വീണ്ടും ശ്രമിക്കുക.",
           "unknown_drug": "ആ മരുന്നിനെക്കുറിച്ച് എനിക്ക് വിവരമില്ല, അതിനാൽ പരിശോധിക്കാനാവില്ല."},
    "ta": {"emergency": "இது அவசர நிலையாக இருக்கலாம். உடனே 112 ஐ அழைக்கவும் அல்லது அருகிலுள்ள மருத்துவமனைக்குச் செல்லவும். இங்கே பதிலுக்காகக் காத்திருக்க வேண்டாம்.",
           "no_evidence": "இது உங்கள் பதிவில் கிடைக்கவில்லை, எனவே நான் ஊகிக்க மாட்டேன். தயவுசெய்து மருத்துவரிடம் கேளுங்கள்.",
           "advice": "மருந்தை நிறுத்தவோ தவிர்க்கவோ மாற்றவோ நான் ஆலோசனை சொல்ல முடியாது. எதையும் மாற்றும் முன் மருத்துவரிடம் கேளுங்கள்.",
           "disclaimer": "பதில்கள் உங்கள் நிராமயா பதிவிலிருந்தும் சிறிய மருந்துப் பட்டியலிலிருந்தும் மட்டுமே வருகின்றன. இது மருத்துவ ஆலோசனை அல்ல.",
           "unavailable": "உதவியாளர் இப்போது கிடைக்கவில்லை. சிறிது நேரம் கழித்து மீண்டும் முயற்சிக்கவும்.",
           "unknown_drug": "அந்த மருந்து பற்றிய தகவல் என்னிடம் இல்லை, எனவே சரிபார்க்க முடியாது."},
    "te": {"emergency": "ఇది అత్యవసర పరిస్థితి కావచ్చు. వెంటనే 112కు కాల్ చేయండి లేదా దగ్గరి ఆసుపత్రికి వెళ్ళండి. ఇక్కడ సమాధానం కోసం ఆగకండి.",
           "no_evidence": "ఇది మీ రికార్డులో దొరకలేదు, కాబట్టి నేను ఊహించను. దయచేసి డాక్టర్‌ను అడగండి.",
           "advice": "మందు ఆపడం, వదిలేయడం లేదా మార్చడం గురించి నేను సలహా ఇవ్వలేను. ఏదైనా మార్చే ముందు డాక్టర్‌ను అడగండి.",
           "disclaimer": "సమాధానాలు మీ నిరామయ రికార్డు మరియు చిన్న మందుల జాబితా నుండి మాత్రమే వస్తాయి. ఇది వైద్య సలహా కాదు.",
           "unavailable": "సహాయకుడు ఇప్పుడు అందుబాటులో లేడు. కాసేపటి తర్వాత మళ్ళీ ప్రయత్నించండి.",
           "unknown_drug": "ఆ మందు గురించి నా దగ్గర సమాచారం లేదు, కాబట్టి తనిఖీ చేయలేను."},
    "kn": {"emergency": "ಇದು ತುರ್ತು ಪರಿಸ್ಥಿತಿಯಾಗಿರಬಹುದು. ಈಗಲೇ 112ಕ್ಕೆ ಕರೆ ಮಾಡಿ ಅಥವಾ ಹತ್ತಿರದ ಆಸ್ಪತ್ರೆಗೆ ಹೋಗಿ. ಇಲ್ಲಿ ಉತ್ತರಕ್ಕಾಗಿ ಕಾಯಬೇಡಿ.",
           "no_evidence": "ಇದು ನಿಮ್ಮ ದಾಖಲೆಯಲ್ಲಿ ಸಿಗಲಿಲ್ಲ, ಆದ್ದರಿಂದ ನಾನು ಊಹಿಸುವುದಿಲ್ಲ. ದಯವಿಟ್ಟು ವೈದ್ಯರನ್ನು ಕೇಳಿ.",
           "advice": "ಔಷಧವನ್ನು ನಿಲ್ಲಿಸಲು, ಬಿಡಲು ಅಥವಾ ಬದಲಾಯಿಸಲು ನಾನು ಸಲಹೆ ನೀಡಲಾರೆ. ಏನನ್ನಾದರೂ ಬದಲಾಯಿಸುವ ಮೊದಲು ವೈದ್ಯರನ್ನು ಕೇಳಿ.",
           "disclaimer": "ಉತ್ತರಗಳು ನಿಮ್ಮ ನಿರಾಮಯ ದಾಖಲೆ ಮತ್ತು ಸಣ್ಣ ಔಷಧ ಪಟ್ಟಿಯಿಂದ ಮಾತ್ರ ಬರುತ್ತವೆ. ಇದು ವೈದ್ಯಕೀಯ ಸಲಹೆಯಲ್ಲ.",
           "unavailable": "ಸಹಾಯಕ ಈಗ ಲಭ್ಯವಿಲ್ಲ. ಸ್ವಲ್ಪ ಸಮಯದ ನಂತರ ಮತ್ತೆ ಪ್ರಯತ್ನಿಸಿ.",
           "unknown_drug": "ಆ ಔಷಧದ ಬಗ್ಗೆ ನನ್ನ ಬಳಿ ಮಾಹಿತಿ ಇಲ್ಲ, ಆದ್ದರಿಂದ ಪರಿಶೀಲಿಸಲು ಸಾಧ್ಯವಿಲ್ಲ."},
    "bn": {"emergency": "এটি জরুরি অবস্থা হতে পারে। এখনই 112 নম্বরে ফোন করুন বা কাছের হাসপাতালে যান। এখানে উত্তরের জন্য অপেক্ষা করবেন না।",
           "no_evidence": "এটি আপনার রেকর্ডে পাইনি, তাই আমি অনুমান করব না। অনুগ্রহ করে ডাক্তারকে জিজ্ঞাসা করুন।",
           "advice": "ওষুধ বন্ধ করা, বাদ দেওয়া বা বদলানোর পরামর্শ আমি দিতে পারি না। কিছু বদলানোর আগে ডাক্তারকে জিজ্ঞাসা করুন।",
           "disclaimer": "উত্তর শুধু আপনার নিরাময় রেকর্ড ও একটি ছোট ওষুধ তালিকা থেকে আসে। এটি চিকিৎসা পরামর্শ নয়।",
           "unavailable": "সহায়ক এখন পাওয়া যাচ্ছে না। একটু পরে আবার চেষ্টা করুন।",
           "unknown_drug": "ওই ওষুধ সম্পর্কে আমার কাছে তথ্য নেই, তাই যাচাই করতে পারছি না।"},
}


def msg(lang: str, key: str) -> str:
    return MSG.get(lang, MSG["en"]).get(key) or MSG["en"][key]


def is_emergency(text: str) -> bool:
    low = text.lower()
    return any(p.lower() in low for ps in EMERGENCY.values() for p in ps)


def classify(question: str) -> str:
    """emergency | dose_change | combo | record. Order matters: safety first."""
    if is_emergency(question):
        return "emergency"
    if CHANGE.search(question) or any(p in question for p in CHANGE_LOCAL):
        return "dose_change"
    if COMBO.search(question) and scan_text(question):
        return "combo"
    return "record"
