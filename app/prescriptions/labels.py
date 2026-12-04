"""Printed labels in the patient's language. Machine drafted by the assistant, NOT reviewed by a native speaker.
Medicine names and doses always stay in Latin script next to the local text."""
EN = {
    "title": "Prescription", "patient": "Patient", "age": "Age", "sex": "Sex", "date": "Date", "number": "No.",
    "doctor": "Doctor", "diagnosis": "Diagnosis", "medicines": "Medicines", "dose": "Dose", "how": "How to take",
    "duration": "For", "advice": "Advice", "follow_up": "Follow up", "signature": "Signed digitally", "stop_title": "Stop taking",
    "sex_female": "Female", "sex_male": "Male", "sex_other": "Other", "years": "{n} years",
    "food_after_food": "after food", "food_before_food": "before food", "food_with_food": "with food", "food_empty_stomach": "on an empty stomach",
    "freq_1": "once a day", "freq_2": "twice a day", "freq_3": "three times a day", "freq_n": "{n} times a day",
    "days": "{n} days", "come_back": "Come back after {n} days", "verify": "Scan to verify this prescription",
    "note_original": "Doctor's notes are shown in the language they were written in.",
    "disclaimer": "Prepared with Niramaya. Decision support only. Synthetic data for a university project.",
}
LABELS = {
    "en": EN,
    "hi": {
        "title": "पर्चा", "patient": "मरीज़", "age": "उम्र", "sex": "लिंग", "date": "तारीख़", "number": "क्रमांक",
        "doctor": "डॉक्टर", "diagnosis": "निदान", "medicines": "दवाइयाँ", "dose": "मात्रा", "how": "कैसे लें",
        "duration": "अवधि", "advice": "सलाह", "follow_up": "अगली जाँच", "signature": "डिजिटल हस्ताक्षर", "stop_title": "इन्हें बंद करें",
        "sex_female": "महिला", "sex_male": "पुरुष", "sex_other": "अन्य", "years": "{n} वर्ष",
        "food_after_food": "खाने के बाद", "food_before_food": "खाने से पहले", "food_with_food": "खाने के साथ", "food_empty_stomach": "खाली पेट",
        "freq_1": "दिन में एक बार", "freq_2": "दिन में दो बार", "freq_3": "दिन में तीन बार", "freq_n": "दिन में {n} बार",
        "days": "{n} दिन", "come_back": "{n} दिन बाद दोबारा आएँ", "verify": "इस पर्चे की जाँच के लिए स्कैन करें",
        "note_original": "डॉक्टर के नोट उसी भाषा में दिखाए गए हैं जिसमें लिखे गए।",
        "disclaimer": "निरामय से तैयार। केवल निर्णय सहायता। विश्वविद्यालय परियोजना के लिए कृत्रिम डेटा।"},
    "mr": {
        "title": "औषधपत्र", "patient": "रुग्ण", "age": "वय", "sex": "लिंग", "date": "दिनांक", "number": "क्रमांक",
        "doctor": "डॉक्टर", "diagnosis": "निदान", "medicines": "औषधे", "dose": "मात्रा", "how": "कसे घ्यावे",
        "duration": "कालावधी", "advice": "सल्ला", "follow_up": "पुढील तपासणी", "signature": "डिजिटल स्वाक्षरी", "stop_title": "ही बंद करा",
        "sex_female": "स्त्री", "sex_male": "पुरुष", "sex_other": "इतर", "years": "{n} वर्षे",
        "food_after_food": "जेवणानंतर", "food_before_food": "जेवणापूर्वी", "food_with_food": "जेवणासोबत", "food_empty_stomach": "रिकाम्या पोटी",
        "freq_1": "दिवसातून एकदा", "freq_2": "दिवसातून दोनदा", "freq_3": "दिवसातून तीनदा", "freq_n": "दिवसातून {n} वेळा",
        "days": "{n} दिवस", "come_back": "{n} दिवसांनी पुन्हा या", "verify": "हे औषधपत्र तपासण्यासाठी स्कॅन करा",
        "note_original": "डॉक्टरांच्या नोंदी ज्या भाषेत लिहिल्या तशाच दाखवल्या आहेत.",
        "disclaimer": "निरामयद्वारे तयार. फक्त निर्णय सहाय्य. विद्यापीठ प्रकल्पासाठी कृत्रिम डेटा."},
    "ml": {
        "title": "കുറിപ്പടി", "patient": "രോഗി", "age": "പ്രായം", "sex": "ലിംഗം", "date": "തീയതി", "number": "നമ്പർ",
        "doctor": "ഡോക്ടർ", "diagnosis": "രോഗനിർണയം", "medicines": "മരുന്നുകൾ", "dose": "അളവ്", "how": "കഴിക്കേണ്ട വിധം",
        "duration": "കാലയളവ്", "advice": "ഉപദേശം", "follow_up": "വീണ്ടും കാണേണ്ടത്", "signature": "ഡിജിറ്റൽ ഒപ്പ്", "stop_title": "ഇവ നിർത്തുക",
        "sex_female": "സ്ത്രീ", "sex_male": "പുരുഷൻ", "sex_other": "മറ്റുള്ളവ", "years": "{n} വയസ്സ്",
        "food_after_food": "ഭക്ഷണത്തിന് ശേഷം", "food_before_food": "ഭക്ഷണത്തിന് മുമ്പ്", "food_with_food": "ഭക്ഷണത്തോടൊപ്പം", "food_empty_stomach": "വെറും വയറ്റിൽ",
        "freq_1": "ദിവസം ഒരു തവണ", "freq_2": "ദിവസം രണ്ടു തവണ", "freq_3": "ദിവസം മൂന്നു തവണ", "freq_n": "ദിവസം {n} തവണ",
        "days": "{n} ദിവസം", "come_back": "{n} ദിവസം കഴിഞ്ഞ് വീണ്ടും വരിക", "verify": "ഈ കുറിപ്പടി പരിശോധിക്കാൻ സ്കാൻ ചെയ്യുക",
        "note_original": "ഡോക്ടറുടെ കുറിപ്പുകൾ എഴുതിയ ഭാഷയിൽ തന്നെ കാണിക്കുന്നു.",
        "disclaimer": "നിരാമയ ഉപയോഗിച്ച് തയ്യാറാക്കിയത്. തീരുമാന സഹായി മാത്രം. സർവകലാശാല പ്രോജക്ടിനുള്ള കൃത്രിമ ഡാറ്റ."},
    "ta": {
        "title": "மருந்துச் சீட்டு", "patient": "நோயாளி", "age": "வயது", "sex": "பாலினம்", "date": "தேதி", "number": "எண்",
        "doctor": "மருத்துவர்", "diagnosis": "நோய் கண்டறிதல்", "medicines": "மருந்துகள்", "dose": "அளவு", "how": "எப்படி எடுக்க வேண்டும்",
        "duration": "காலம்", "advice": "ஆலோசனை", "follow_up": "அடுத்த பரிசோதனை", "signature": "டிஜிட்டல் கையொப்பம்", "stop_title": "இவற்றை நிறுத்தவும்",
        "sex_female": "பெண்", "sex_male": "ஆண்", "sex_other": "மற்றவை", "years": "{n} வயது",
        "food_after_food": "உணவுக்குப் பின்", "food_before_food": "உணவுக்கு முன்", "food_with_food": "உணவுடன்", "food_empty_stomach": "வெறும் வயிற்றில்",
        "freq_1": "ஒரு நாளைக்கு ஒரு முறை", "freq_2": "ஒரு நாளைக்கு இரண்டு முறை", "freq_3": "ஒரு நாளைக்கு மூன்று முறை", "freq_n": "ஒரு நாளைக்கு {n} முறை",
        "days": "{n} நாட்கள்", "come_back": "{n} நாட்கள் கழித்து மீண்டும் வாருங்கள்", "verify": "இந்தச் சீட்டைச் சரிபார்க்க ஸ்கேன் செய்யவும்",
        "note_original": "மருத்துவரின் குறிப்புகள் எழுதிய மொழியிலேயே காட்டப்படுகின்றன.",
        "disclaimer": "நிராமயா மூலம் தயாரிக்கப்பட்டது. முடிவெடுக்க உதவி மட்டுமே. பல்கலைக்கழகத் திட்டத்திற்கான செயற்கைத் தரவு."},
    "te": {
        "title": "ప్రిస్క్రిప్షన్", "patient": "రోగి", "age": "వయసు", "sex": "లింగం", "date": "తేదీ", "number": "సంఖ్య",
        "doctor": "డాక్టర్", "diagnosis": "రోగ నిర్ధారణ", "medicines": "మందులు", "dose": "మోతాదు", "how": "ఎలా వేసుకోవాలి",
        "duration": "కాలం", "advice": "సలహా", "follow_up": "మళ్ళీ చూపించుకోవాలి", "signature": "డిజిటల్ సంతకం", "stop_title": "వీటిని ఆపండి",
        "sex_female": "స్త్రీ", "sex_male": "పురుషుడు", "sex_other": "ఇతరులు", "years": "{n} సంవత్సరాలు",
        "food_after_food": "భోజనం తర్వాత", "food_before_food": "భోజనం ముందు", "food_with_food": "భోజనంతో పాటు", "food_empty_stomach": "ఖాళీ కడుపుతో",
        "freq_1": "రోజుకు ఒకసారి", "freq_2": "రోజుకు రెండుసార్లు", "freq_3": "రోజుకు మూడుసార్లు", "freq_n": "రోజుకు {n} సార్లు",
        "days": "{n} రోజులు", "come_back": "{n} రోజుల తర్వాత మళ్ళీ రండి", "verify": "ఈ ప్రిస్క్రిప్షన్‌ను ధృవీకరించడానికి స్కాన్ చేయండి",
        "note_original": "డాక్టర్ నోట్స్ వ్రాసిన భాషలోనే చూపబడ్డాయి.",
        "disclaimer": "నిరామయతో తయారు చేయబడింది. నిర్ణయ సహాయం మాత్రమే. విశ్వవిద్యాలయ ప్రాజెక్ట్ కోసం కృత్రిమ డేటా."},
    "kn": {
        "title": "ಔಷಧ ಚೀಟಿ", "patient": "ರೋಗಿ", "age": "ವಯಸ್ಸು", "sex": "ಲಿಂಗ", "date": "ದಿನಾಂಕ", "number": "ಸಂಖ್ಯೆ",
        "doctor": "ವೈದ್ಯರು", "diagnosis": "ರೋಗ ನಿರ್ಣಯ", "medicines": "ಔಷಧಗಳು", "dose": "ಪ್ರಮಾಣ", "how": "ಹೇಗೆ ತೆಗೆದುಕೊಳ್ಳಬೇಕು",
        "duration": "ಅವಧಿ", "advice": "ಸಲಹೆ", "follow_up": "ಮುಂದಿನ ಭೇಟಿ", "signature": "ಡಿಜಿಟಲ್ ಸಹಿ", "stop_title": "ಇವುಗಳನ್ನು ನಿಲ್ಲಿಸಿ",
        "sex_female": "ಮಹಿಳೆ", "sex_male": "ಪುರುಷ", "sex_other": "ಇತರೆ", "years": "{n} ವರ್ಷ",
        "food_after_food": "ಊಟದ ನಂತರ", "food_before_food": "ಊಟದ ಮೊದಲು", "food_with_food": "ಊಟದ ಜೊತೆ", "food_empty_stomach": "ಖಾಲಿ ಹೊಟ್ಟೆಯಲ್ಲಿ",
        "freq_1": "ದಿನಕ್ಕೆ ಒಂದು ಬಾರಿ", "freq_2": "ದಿನಕ್ಕೆ ಎರಡು ಬಾರಿ", "freq_3": "ದಿನಕ್ಕೆ ಮೂರು ಬಾರಿ", "freq_n": "ದಿನಕ್ಕೆ {n} ಬಾರಿ",
        "days": "{n} ದಿನ", "come_back": "{n} ದಿನಗಳ ನಂತರ ಮತ್ತೆ ಬನ್ನಿ", "verify": "ಈ ಚೀಟಿಯನ್ನು ಪರಿಶೀಲಿಸಲು ಸ್ಕ್ಯಾನ್ ಮಾಡಿ",
        "note_original": "ವೈದ್ಯರ ಟಿಪ್ಪಣಿಗಳನ್ನು ಬರೆದ ಭಾಷೆಯಲ್ಲೇ ತೋರಿಸಲಾಗಿದೆ.",
        "disclaimer": "ನಿರಾಮಯ ಮೂಲಕ ತಯಾರಿಸಲಾಗಿದೆ. ನಿರ್ಧಾರ ಸಹಾಯ ಮಾತ್ರ. ವಿಶ್ವವಿದ್ಯಾಲಯ ಯೋಜನೆಗಾಗಿ ಕೃತಕ ಡೇಟಾ."},
    "bn": {
        "title": "প্রেসক্রিপশন", "patient": "রোগী", "age": "বয়স", "sex": "লিঙ্গ", "date": "তারিখ", "number": "নম্বর",
        "doctor": "ডাক্তার", "diagnosis": "রোগ নির্ণয়", "medicines": "ওষুধ", "dose": "মাত্রা", "how": "কীভাবে খাবেন",
        "duration": "সময়কাল", "advice": "পরামর্শ", "follow_up": "পরবর্তী দেখা", "signature": "ডিজিটাল স্বাক্ষর", "stop_title": "এগুলো বন্ধ করুন",
        "sex_female": "মহিলা", "sex_male": "পুরুষ", "sex_other": "অন্যান্য", "years": "{n} বছর",
        "food_after_food": "খাবারের পরে", "food_before_food": "খাবারের আগে", "food_with_food": "খাবারের সঙ্গে", "food_empty_stomach": "খালি পেটে",
        "freq_1": "দিনে একবার", "freq_2": "দিনে দুইবার", "freq_3": "দিনে তিনবার", "freq_n": "দিনে {n} বার",
        "days": "{n} দিন", "come_back": "{n} দিন পরে আবার আসুন", "verify": "এই প্রেসক্রিপশন যাচাই করতে স্ক্যান করুন",
        "note_original": "ডাক্তারের নোট যে ভাষায় লেখা হয়েছে সেই ভাষায় দেখানো হয়েছে।",
        "disclaimer": "নিরাময় দিয়ে তৈরি। শুধু সিদ্ধান্ত সহায়তা। বিশ্ববিদ্যালয় প্রকল্পের জন্য কৃত্রিম তথ্য।"},
}


def label(lang: str) -> dict:
    return {**EN, **LABELS.get(lang, {})}


def schedule(lang: str, times: list[str], food: str | None, duration_days: int | None) -> str:
    L = label(lang)
    n = len(times)
    parts = [L["freq_1"] if n == 1 else L["freq_2"] if n == 2 else L["freq_3"] if n == 3 else L["freq_n"].format(n=n)]
    if times:
        parts[0] += " (" + ", ".join(times) + ")"
    if food:
        parts.append(L[f"food_{food}"])
    if duration_days:
        parts.append(L["days"].format(n=duration_days))
    return ", ".join(parts)
