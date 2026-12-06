"""
Which language is the picker speaking right now? Gemini Live hears any language on its own; this only steers the
short messages our own code speaks (read-backs, rule results), so they come out in the same language.

Returns "ta" (Tamil, in Tamil script or Tamil words in English letters), "hi" (Hindi, in Devanagari or Hindi words),
or None when the words don't say (English only, numbers, drug names): the caller then keeps the last language heard.
"""
from __future__ import annotations

import re

_TAMIL_SCRIPT = re.compile(r"[஀-௿]")
_DEVANAGARI = re.compile(r"[ऀ-ॿ]")

# Common Tamil words as they come out of speech-to-text in English letters (Tanglish)
TAMIL_WORDS = {
    "sari", "seri", "aamaa", "aama", "amam", "illa", "illai", "vendam", "venda", "venum", "vennum", "kudunga", "kudu",
    "irukku", "irukkudhu", "enna", "eppadi", "pannunga", "pannu", "panren", "panniten", "eduthen", "edunga", "edutthu",
    "sollunga", "sollu", "onnu", "rendu", "moonu", "naalu", "anju", "aaru", "ezhu", "ettu", "ombodhu", "pathu",
    "thambi", "akka", "anna", "puthu", "pudhu", "parunga", "paaru", "vechiten", "vechitten", "mattum", "ippo",
    "mudhal", "adutha", "kadaisi", "nandri", "ungaloda", "enakku", "ethu", "entha", "oru", "nimisham", "thaan",
}
# Common Hindi words in English letters (Hinglish). "do" is left out: it is also English.
HINDI_WORDS = {
    "haan", "han", "haa", "nahi", "nahin", "theek", "thik", "karo", "kar", "kardo", "kiya", "liya", "diya", "le",
    "lo", "hai", "hain", "kholo", "khol", "chahiye", "bhai", "ji", "aur", "ek", "teen", "char", "chaar", "paanch",
    "chhe", "saat", "aath", "nau", "das", "wala", "wali", "naya", "nayi", "parcha", "parchi", "banao", "bana",
    "hata", "hatao", "mat", "abhi", "kitna", "kitne", "kya", "mein", "ka", "ki", "ke", "se", "bolo", "batao",
    "dekho", "rakh", "rakho", "gaya", "gayi", "pehle", "baad", "patta", "goli", "dawai", "dawa",
}


def detect_language(text: str, low: str | None = None) -> str | None:
    if _TAMIL_SCRIPT.search(text or ""):
        return "ta"
    if _DEVANAGARI.search(text or ""):
        return "hi"
    words = re.findall(r"[a-z]+", (low if low is not None else text or "").lower())
    ta = sum(1 for w in words if w in TAMIL_WORDS)
    hi = sum(1 for w in words if w in HINDI_WORDS)
    if ta > hi:
        return "ta"
    if hi > ta:
        return "hi"
    return None
