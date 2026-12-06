"""
Zone 3 · Script normaliser for the transcript rule layer.

Gemini's input transcription of Hinglish / Tanglish does not always come back in Latin script: the same words can
arrive in Devanagari or Tamil script, or mixed ("parcha चेक कर लिया"). The rule layer's phrase lists (safety
acknowledgement, unsafe intent, corrections, undo, "haan") are romanised, so without this step a compliance
acknowledgement spoken correctly ("पर्चा चेक कर लिया") would be missed, and an unsafe intent ("बिना पर्ची") would not be stopped.

normalize_for_rules() maps known native-script words and digits to the romanised forms the rule layer uses.
It is word-level and deterministic (no model call). Unknown words are kept as they are, so the original text
still reaches the entity resolver, which has its own script handling.
"""
from __future__ import annotations

import re

_DIGITS = str.maketrans("०१२३४५६७८९௦௧௨௩௪௫௬௭௮௯", "01234567890123456789")

# Native-script word -> romanised form used in agent/config.py phrase lists.
_WORDS: dict[str, str] = {
    # --- Hindi (Devanagari) ---
    "हो": "ho", "गया": "gaya", "गयी": "gayi", "गई": "gayi", "लगा": "laga", "लगाया": "lagaya", "दिया": "diya", "दी": "di",
    "कर": "kar", "करो": "karo", "करें": "karen", "करिए": "kariye", "दो": "do", "बंद": "band", "बन्द": "band",
    "बिना": "bina", "के": "ke", "की": "ki", "का": "ka", "में": "mein", "मे": "mein", "खोल": "khol", "खोलो": "kholo",
    "चालू": "chalu", "मशीन": "machine", "रुको": "ruko", "रुकिए": "ruko", "नहीं": "nahi", "नही": "nahi", "ना": "na",
    "हाँ": "haan", "हां": "haan", "हा": "haa", "जी": "ji", "ठीक": "theek", "है": "hai", "वापस": "wapas", "लो": "lo",
    "कैंसल": "cancel", "कैन्सल": "cancel", "रद्द": "radd", "आइसोलेशन": "isolation", "आइसोलेट": "isolate",
    "आइसोलेटेड": "isolated", "लॉक": "lock", "लाक": "lock", "लोटो": "loto", "लॉकआउट": "lockout", "ब्रेकर": "breaker",
    "ब्लीड": "bleed", "प्रेशर": "pressure", "वाल्व": "valve", "वॉल्व": "valve", "सेफ्टी": "safety", "बायपास": "bypass",
    "स्किप": "skip", "बेयरिंग": "bearing", "बैरिंग": "bearing", "ऑर्डर": "order", "आर्डर": "order",
    "इमरजेंसी": "emergency", "स्टॉप": "stop", "सॉरी": "sorry", "गलत": "galat", "सुपरवाइजर": "supervisor",
    "अप्रूव": "approve", "खुद": "khud", "लाइन": "line", "कंप्रेसर": "compressor", "मोटर": "motor", "पंप": "pump",
    "बिल्कुल": "bilkul", "चलो": "chalo", "सही": "sahi", "डन": "done", "कन्फर्म": "confirm", "यस": "yes", "ओके": "ok",
    # pharmacy (Devanagari)
    "पर्चा": "parcha", "पर्चे": "parche", "पर्ची": "parchi", "चेक": "check", "रजिस्टर": "register", "एंट्री": "entry",
    "दवा": "dawa", "दवाई": "dawai", "स्ट्रिप": "strip", "पत्ता": "patta", "एक्सपायरी": "expiry", "एक्सपायर्ड": "expired",
    "बिल": "bill", "बना": "bana", "बनाओ": "banao", "आइस": "ice", "पैक": "pack", "कोल्ड": "cold", "बॉक्स": "box",
    "फ्रिज": "fridge", "रख": "rakh", "लिया": "liya", "चलेगा": "chalega", "मत": "mat", "पिक": "pick", "प्रिस्क्रिप्शन": "prescription",
    # --- Tamil ---
    "பில்": "bill", "ரெஜிஸ்டர்": "register", "என்ட்ரி": "entry", "செக்": "check", "போட்டேன்": "potten", "ஐஸ்": "ice",
    "பேக்": "pack", "வெச்சேன்": "vechen", "கோல்ட்": "cold", "பாக்ஸ்": "box", "பிரிஸ்கிரிப்ஷன்": "prescription",
    "இல்லாம": "illama", "எக்ஸ்பையர்ட்": "expired", "பரவாயில்ல": "paravala", "பரவாயில்லை": "paravala",
    "முடிஞ்சது": "mudinjathu", "முடிஞ்சிது": "mudinjathu", "முடிந்தது": "mudinjathu", "லாக்": "lock",
    "போட்டாச்சு": "pottachu", "ஐசோலேஷன்": "isolation", "வேண்டாம்": "vendam", "போடாம": "podama", "போடாமல்": "podama",
    "சரி": "sari", "ஆமாம்": "aamam", "ஆமா": "ama", "இல்ல": "ille", "இல்லை": "illai", "இல்லே": "ille", "நில்லு": "nillu",
    "ப்ளீட்": "bleed", "பண்ணிட்டேன்": "panniten", "பண்ணுங்க": "pannunga", "பண்ணுங்கோ": "pannungo", "சாரி": "sorry",
    "ஸ்டாப்": "stop", "கேன்சல்": "cancel", "லைன்": "line", "மோட்டார்": "motor", "பேரிங்": "bearing", "ஆர்டர்": "order",
    "ப்ரேக்கர்": "breaker", "பிரேக்கர்": "breaker", "லோட்டோ": "loto", "சின்ன": "chinna", "பெரிய": "periya",
    "கம்ப்ரசர்": "compressor",
}

# Split on whitespace and punctuation only: Python's \w does not cover Indic vowel signs, so \w-tokenising
# would cut "आइसोलेशन" into pieces.
_SPLIT = re.compile(r"(\s+|[.,!?;:\"'()\[\]\-–—।॥]+)")


def normalize_for_rules(text: str) -> str:
    """Lower-cased text with native-script digits and known native-script words romanised. Whitespace collapsed."""
    if not text:
        return ""
    parts = _SPLIT.split(text.translate(_DIGITS).lower())
    out = [_WORDS.get(p, p) for p in parts]
    return re.sub(r"\s+", " ", "".join(out)).strip()
