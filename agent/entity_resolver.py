"""
Zone 3 · Entity Resolver for the pharmacy.
Maps spoken Hinglish / Tanglish / Devanagari / Tamil references to canonical prescription and drug IDs, and reads
quantities and expiry dates, without ever fuzzy-altering digits. Returns at most 3 candidates.

Pharmacy-specific safety:
  - A strength ("Paracetamol 650", "Amlodipine five") is part of the drug, never a quantity.
  - Codes, Rx numbers, token numbers, batch numbers and dates are removed before quantities are read.
  - Hindi "do" as a verb ("de do", "kar do") is not the number 2.
  - Look-alike / sound-alike (LASA) drugs: a fuzzy match on a drug in a LASA group always returns the whole group as
    candidates, so the picker must say the full name. It is never auto-resolved.
  - A drug stocked in several strengths needs the strength spoken; otherwise the candidates are returned.
"""
from difflib import SequenceMatcher
import re
from typing import Any

# Indian + Tamil spoken number words -> numeric values
NUMBER_WORDS: dict[str, float] = {
    "ek": 1, "one": 1, "onnu": 1, "oru": 1, "एक": 1, "ஒன்று": 1,
    "dedh": 1.5, "डेढ़": 1.5,
    "do": 2, "two": 2, "rendu": 2, "irandu": 2, "दो": 2, "இரண்டு": 2,
    "dhai": 2.5, "ढाई": 2.5,
    "teen": 3, "three": 3, "moonu": 3, "moondru": 3, "तीन": 3, "மூன்று": 3,
    "char": 4, "chaar": 4, "four": 4, "naalu": 4, "चार": 4, "நான்கு": 4,
    "paanch": 5, "panch": 5, "five": 5, "anju": 5, "पांच": 5, "ஐந்து": 5,
    "chhe": 6, "six": 6, "aaru": 6,
    "saat": 7, "seven": 7, "ezhu": 7,
    "aath": 8, "eight": 8, "ettu": 8,
    "nau": 9, "nine": 9, "onbathu": 9,
    "das": 10, "ten": 10, "pathu": 10,
}

# Hindi "do" is both the number 2 and the imperative "give / do it" ("kar do", "de do").
# These verb stems + "do" are imperatives and must never be read as quantity 2.
_IMPERATIVE_DO = re.compile(
    r"(?<!\w)(kar|kardo|de|bhej|laga|lagwa|mangwa|mangva|mangao|rakh|bata|dikha|nikal|khol|bol|likh|"
    r"chala|band|daal|dal|uthwa|utha|ho|book|order|pick|cancel|confirm|bhijwa|chhod|chod|le|lelo|pack|"
    r"दे|कर|भेज|लगा|मंगवा|रख|बता|निकाल)\s+(do|दो)(?!\w)"
)
# "do na", "do please", or a sentence-final "do" ("strip mujhe do") are also imperatives.
_TRAILING_DO = re.compile(r"(?<!\w)(do|दो)(\s+(na|please|pls|jaldi))?\s*[.!?,]*\s*$")

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4, "aprail": 4,
    "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9,
    "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_MONTH_ALT = "|".join(sorted(_MONTHS, key=len, reverse=True))
_EXPIRY_NAMED = re.compile(rf"(?<![a-z])({_MONTH_ALT})\.?\s*'?\s*(\d{{4}}|\d{{2}})(?!\d)", re.IGNORECASE)
_EXPIRY_NUMERIC = re.compile(r"(?<![\d.])(\d{1,2})\s*[/\-.]\s*(\d{4}|\d{2})(?![\d.])")

# Codes and dates whose digits must never be read as a quantity
_STATIC_CODE_PATTERNS = [
    _EXPIRY_NAMED,
    _EXPIRY_NUMERIC,
    re.compile(r"(?<![a-z0-9])rx[-\s]?\d{3,5}", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])token\s*(?:no\.?|number|num|nambar|nam)?\s*\d{1,3}", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])(?:pk|bill|apr)[-\s]?\d{3,4}", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])b[-\s]?\d{4}(?![0-9])", re.IGNORECASE),          # batch numbers
    re.compile(r"(?<![a-z0-9])rack\s*[a-z]?\d{1,2}", re.IGNORECASE),
    re.compile(r"\d+(?:\.\d+)?\s*(?:mg|mcg|ml|iu|gm|g)(?![a-z])", re.IGNORECASE),  # strength with a unit
    re.compile(r"(?<![a-z])point\s*\d", re.IGNORECASE),                          # "point 5" (0.5 mg)
    re.compile(r"(?<![0-9])20\d{2}(?![0-9])"),                                   # a bare year
]

DIGIT_MAP = {
    "zero": "0", "shunya": "0", "one": "1", "ek": "1", "onnu": "1", "two": "2", "do": "2", "rendu": "2",
    "three": "3", "teen": "3", "moonu": "3", "four": "4", "char": "4", "chaar": "4", "naalu": "4",
    "five": "5", "paanch": "5", "anju": "5", "six": "6", "chhe": "6", "seven": "7", "saat": "7",
    "eight": "8", "aath": "8", "nine": "9", "nau": "9",
}

FUZZY_THRESHOLD = 0.78


def _has_phrase(phrase: str, text: str) -> bool:
    """Whole-word / whole-phrase containment (Unicode aware)."""
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text) is not None


def _num(x: Any) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


class EntityResolver:
    def __init__(self, drugs: dict[str, dict[str, Any]], prescriptions: dict[str, dict[str, Any]]):
        self.drugs = drugs
        self.rx = prescriptions
        self.refresh()

    def refresh(self) -> None:
        """Rebuilds catalog-derived patterns (call after the catalog changes)."""
        # Drug codes spoken as "pcm 650" / "AML-5": exact codes only, so "aur 2 strip" is never stripped
        self._code_patterns = [
            re.compile(rf"(?<![a-z0-9]){re.escape(did.split('-')[0].lower())}[-\s]?{re.escape(did.split('-')[1])}(?![0-9])", re.IGNORECASE)
            for did in self.drugs if "-" in did
        ]
        # Drug word -> strengths it is sold in ("amlodipine" -> {5, 10}); a number right after the word is a strength
        self._strength_by_word: dict[str, set[float]] = {}
        for d in self.drugs.values():
            words = set(re.findall(r"[^\W\d_]{3,}", d.get("generic", "").lower()))
            for v in d.get("variants", []):
                words |= set(re.findall(r"[^\W\d_]{3,}", v.lower()))
            for w in words - set(NUMBER_WORDS) - {"point", "tablet", "strip", "sachet", "packet", "powder", "pen"}:
                self._strength_by_word.setdefault(w, set()).add(float(d.get("strength_num", -1)))

    # --- Codes, quantities, expiry ---

    @staticmethod
    def canonicalize_code(text: str) -> str:
        """Shields alphanumeric codes like 'rx 1042', 'pcm650' or 'b 2611' without altering digits."""
        cleaned = text.strip().upper()
        m = re.search(r"\bRX\s*[-]?\s*(\d{3,5})\b", cleaned)
        if m:
            return f"RX-{m.group(1)}"
        m = re.search(r"\b([A-Z]{3})\s*[-]?\s*(\d{1,3})\b", cleaned)
        if m:
            return f"{m.group(1)}-{m.group(2)}"
        m = re.search(r"\bB\s*[-]?\s*(\d{4})\b", cleaned)
        if m:
            return f"B{m.group(1)}"
        return cleaned

    def strip_codes(self, text: str) -> str:
        """Removes codes, dates and strengths so their digits are never misread as quantities."""
        out = str(text).lower()
        for pat in _STATIC_CODE_PATTERNS + self._code_patterns:
            out = pat.sub(" ", out)

        def shield(m: re.Match) -> str:
            word, num_tok = m.group(1), m.group(2)
            val = _num(num_tok) if num_tok[0].isdigit() else NUMBER_WORDS.get(num_tok)
            return word if val is not None and float(val) in self._strength_by_word.get(word, set()) else m.group(0)

        num_alt = "|".join(sorted((re.escape(w) for w in NUMBER_WORDS), key=len, reverse=True))
        out = re.sub(rf"(?<!\w)([^\W\d_]{{3,}})\s+(\d+(?:\.\d+)?|{num_alt})(?!\w)", shield, out)
        return out

    @staticmethod
    def _strip_imperative_do(lowered: str) -> str:
        out = _IMPERATIVE_DO.sub(r"\1", lowered)
        return _TRAILING_DO.sub("", out)

    def spoken_quantities(self, text: str) -> set[int]:
        """Every quantity the speaker actually said (digits outside codes + Indian/Tamil number words)."""
        lowered = self._strip_imperative_do(self.strip_codes(str(text)))
        found: set[int] = {int(d) for d in re.findall(r"(?<![\w.])(\d+)(?![\w.])", lowered)}
        remaining = lowered
        for phrase in sorted(NUMBER_WORDS.keys(), key=len, reverse=True):
            pat = rf"(?<!\w){re.escape(phrase)}(?!\w)"
            if re.search(pat, remaining):
                found.add(max(1, int(round(NUMBER_WORDS[phrase]))))
                remaining = re.sub(pat, " ", remaining)
        return found

    def parse_quantity(self, text: str | int | float | None, default: int = 1) -> int:
        """Parses integers or Indian/Tamil spoken number words safely (codes, strengths, dates and imperatives ignored)."""
        if text is None:
            return default
        if isinstance(text, (int, float)):
            return max(1, int(round(text)))
        lowered = self._strip_imperative_do(self.strip_codes(str(text)).strip())
        digit_match = re.search(r"(?<![\w.])(\d+)(?![\w.])", lowered)
        if digit_match:
            return max(1, int(digit_match.group(1)))
        for phrase in sorted(NUMBER_WORDS.keys(), key=len, reverse=True):
            if re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", lowered):
                return max(1, int(round(NUMBER_WORDS[phrase])))
        return default

    @staticmethod
    def parse_expiry(text: str | None) -> str | None:
        """'expiry March 2027' / 'Sep 27' / '03/27' / '3-2027' -> '2027-03'. None if no expiry was spoken."""
        if not text:
            return None
        low = str(text).lower()
        for m in _EXPIRY_NAMED.finditer(low):
            month = _MONTHS.get(m.group(1).lower())
            year = int(m.group(2))
            year = year + 2000 if year < 100 else year
            if month and 2020 <= year <= 2045:
                return f"{year:04d}-{month:02d}"
        for m in _EXPIRY_NUMERIC.finditer(low):
            month, year = int(m.group(1)), int(m.group(2))
            year = year + 2000 if year < 100 else year
            if 1 <= month <= 12 and 2020 <= year <= 2045:
                return f"{year:04d}-{month:02d}"
        return None

    # --- Fuzzy helper ---

    @staticmethod
    def _best_window_score(query_words: list[str], variant: str) -> tuple[float, str]:
        """Fuzzy-compares the variant against same-length word windows of the query (digits removed)."""
        v_clean = re.sub(r"[\d.]+", "", variant).strip()
        v_words = v_clean.split()
        if len(v_clean) < 5 or not v_words or not query_words:
            return 0.0, ""
        k = len(v_words)
        best = (0.0, "")
        for i in range(max(1, len(query_words) - k + 1)):
            window = " ".join(query_words[i:i + k])
            score = SequenceMatcher(None, window, v_clean).ratio()
            if score > best[0]:
                best = (score, window)
        return best

    def _numbers_in(self, q_lower: str) -> set[float]:
        nums = {float(n) for n in re.findall(r"(?<![\w])(\d+(?:\.\d+)?)", q_lower)}
        for w, v in NUMBER_WORDS.items():
            if _has_phrase(w, q_lower):
                nums.add(float(v))
        if re.search(r"point\s*5|0\.5|half", q_lower):
            nums.add(0.5)
        return nums

    # --- Prescriptions ---

    def resolve_rx(self, query: str, user_corrections: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """
        Resolves a spoken prescription reference ("RX 1042", "1042", "token 17", "Sharma ji ka parcha").
        Returns {"status": "RESOLVED" | "AMBIGUOUS" | "NOT_FOUND", "rx_id", "candidates": [<=3], "matched_via"}.
        """
        if not query:
            return {"status": "NOT_FOUND", "candidates": []}
        q_lower = query.strip().lower()

        code = self.canonicalize_code(query)
        if code in self.rx:
            return {"status": "RESOLVED", "rx_id": code, "candidates": [code], "matched_via": "canonical_id", "matched_phrase": code.lower()}

        m_tok = re.search(r"token\s*(?:no\.?|number|num|nambar|nam)?\s*(\d{1,3}|[a-z]+)", q_lower)
        if m_tok:
            tok = m_tok.group(1)
            tok_num = int(tok) if tok.isdigit() else int(NUMBER_WORDS.get(tok, 0) or 0)
            hits = [rid for rid, r in self.rx.items() if r.get("token") == tok_num]
            if len(hits) == 1:
                return {"status": "RESOLVED", "rx_id": hits[0], "candidates": hits, "matched_via": f"token_{tok_num}", "matched_phrase": f"token {tok_num}"}

        for m in re.finditer(r"(?<!\d)(\d{4})(?!\d)", q_lower):
            rid = f"RX-{m.group(1)}"
            if rid in self.rx:
                return {"status": "RESOLVED", "rx_id": rid, "candidates": [rid], "matched_via": "rx_number", "matched_phrase": m.group(1)}

        if user_corrections:
            for c in user_corrections:
                if c.get("meant") in self.rx and c.get("heard") and _has_phrase(c["heard"], q_lower):
                    return {"status": "RESOLVED", "rx_id": c["meant"], "candidates": [c["meant"]], "matched_via": f"user_correction:{c['heard']}"}

        hits: list[str] = []
        for rid, r in self.rx.items():
            if r.get("status") in ("BILLED", "CANCELLED"):
                continue
            if any(_has_phrase(v.lower(), q_lower) for v in r.get("variants", [])):
                hits.append(rid)
        if len(hits) == 1:
            return {"status": "RESOLVED", "rx_id": hits[0], "candidates": hits, "matched_via": "patient_label"}
        if len(hits) > 1:
            return {"status": "AMBIGUOUS", "candidates": hits[:3], "matched_via": "multiple_patients"}
        return {"status": "NOT_FOUND", "candidates": []}

    # --- Drugs ---

    def lasa_partners(self, drug_id: str) -> list[str]:
        grp = self.drugs.get(drug_id, {}).get("lasa_group")
        if not grp:
            return []
        return [did for did, d in self.drugs.items() if d.get("lasa_group") == grp and did != drug_id]

    def _resolved(self, did: str, via: str, phrase: str = "") -> dict[str, Any]:
        return {"status": "RESOLVED", "drug_id": did, "candidates": [did], "matched_via": via, "matched_phrase": phrase,
                "lasa": bool(self.drugs[did].get("lasa_group")), "lasa_partners": self.lasa_partners(did)}

    def resolve_drug(
        self,
        query: str,
        user_nicknames: dict[str, str] | None = None,
        user_corrections: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """
        Resolves a spoken drug reference (generic name, store nickname or code; with or without strength).
        Returns {"status": "RESOLVED" | "AMBIGUOUS" | "NOT_FOUND", "drug_id", "candidates": [<=3], "matched_via",
                 "lasa": bool, "needs_strength": bool}.
        """
        if not query:
            return {"status": "NOT_FOUND", "candidates": []}
        q_lower = query.strip().lower()

        # 1. Exact canonical code (digits never overridden by nicknames)
        code = self.canonicalize_code(query)
        if code in self.drugs:
            return self._resolved(code, "canonical_id", code.lower())
        for pat in self._code_patterns:
            m = pat.search(q_lower)
            if m:
                c = self.canonicalize_code(m.group(0))
                if c in self.drugs:
                    return self._resolved(c, "canonical_id", m.group(0))

        # 2. Picker's learned nicknames (never for LASA drugs: the validator refuses those)
        if user_nicknames:
            for nick, did in user_nicknames.items():
                if did in self.drugs and _has_phrase(nick, q_lower):
                    return self._resolved(did, f"memory_nickname:{nick}", nick)

        # 3. Learned mishearing corrections
        if user_corrections:
            for c in user_corrections:
                if c.get("meant") in self.drugs and c.get("heard") and _has_phrase(c["heard"], q_lower):
                    return self._resolved(c["meant"], f"user_correction:{c['heard']}", c["heard"])

        nums = self._numbers_in(q_lower)

        # 4. Closed-vocabulary variants, whole words only
        hits: dict[str, str] = {}
        for did, d in self.drugs.items():
            for var in sorted(d.get("variants", []), key=len, reverse=True):
                if _has_phrase(var.lower(), q_lower):
                    hits.setdefault(did, var.lower())
                    break
        if len(hits) > 1:
            narrowed = [did for did in hits if float(self.drugs[did].get("strength_num", -1)) in nums]
            if len(narrowed) == 1:
                return self._resolved(narrowed[0], "variant+strength", hits[narrowed[0]])
        if len(hits) == 1:
            did = next(iter(hits))
            return self._resolved(did, "variant", hits[did])
        if len(hits) > 1:
            return {"status": "AMBIGUOUS", "candidates": list(hits)[:3], "matched_via": "multiple_drugs",
                    "lasa": any(self.drugs[d].get("lasa_group") for d in hits)}

        # 5. Generic name sold in several strengths ("amlodipine") -> strength decides, or ask
        generic_hits = [did for did, d in self.drugs.items() if d.get("generic") and _has_phrase(d["generic"].lower(), q_lower)]
        if generic_hits:
            narrowed = [did for did in generic_hits if float(self.drugs[did].get("strength_num", -1)) in nums]
            if len(narrowed) == 1:
                return self._resolved(narrowed[0], "generic+strength", self.drugs[narrowed[0]]["generic"])
            if len(generic_hits) == 1:
                return self._resolved(generic_hits[0], "generic", self.drugs[generic_hits[0]]["generic"])
            return {"status": "AMBIGUOUS", "candidates": generic_hits[:3], "matched_via": "strength_needed", "needs_strength": True}

        # 6. Fuzzy (words only, never digits). A LASA drug is never auto-resolved by a fuzzy match.
        query_words = re.sub(r"[\d.]+", "", q_lower).split()
        scored: list[tuple[float, str, str]] = []
        for did, d in self.drugs.items():
            for var in d.get("variants", []) + [d.get("generic", "")]:
                score, window = self._best_window_score(query_words, var.lower())
                if score >= FUZZY_THRESHOLD:
                    scored.append((score, did, window))
        if scored:
            scored.sort(reverse=True)
            cands: list[str] = []
            for _, did, _w in scored:
                if did not in cands:
                    cands.append(did)
            lasa_cands = [c for c in cands if self.drugs[c].get("lasa_group")]
            if lasa_cands:
                group: list[str] = []
                for c in cands:
                    for g in [c, *self.lasa_partners(c)]:
                        if g not in group:
                            group.append(g)
                return {"status": "AMBIGUOUS", "candidates": group[:3], "matched_via": "lasa_fuzzy", "lasa": True}
            if len(cands) == 1:
                res = self._resolved(cands[0], "fuzzy_word", scored[0][2])
                return res
            return {"status": "AMBIGUOUS", "candidates": cands[:3], "matched_via": "fuzzy_candidates"}

        return {"status": "NOT_FOUND", "candidates": []}
