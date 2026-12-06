"""
Zone 2 · Context Composer.
Builds short, job-scoped context (the picker's Rx queue), locks the reply language per session, and generates
custom_vocabulary (<100 terms: this store's drug names, strengths, Rx IDs) for Gemini Live input transcription.
"""
from typing import Any

from agent import config


class ContextComposer:
    def __init__(self):
        self.last_sent_rx_by_session: dict[str, str | None] = {}

    def build_system_instruction(
        self,
        picker: dict[str, Any],
        nicknames: dict[str, str],
        corrections: list[dict[str, Any]],
        rx_queue: list[str] | None = None,
    ) -> str:
        """
        Session-start context. `rx_queue` summarises the picker's assigned prescriptions (ID, token, patient label,
        line count, compliance flags): stable facts given up front so Gemini does not need a tool call to know them.
        Volatile facts (stock, approvals) are never preloaded as authority.
        """
        # Style examples only: the reply language follows whatever the picker speaks (no fixed language per person)
        examples = "\n".join(f'  - "{ex}"' for ex in picker.get("language_examples", []))
        base = config.SYSTEM_PROMPT_TEMPLATE.format(language_examples=examples)
        nick_lines = [f'"{k}"={v}' for k, v in list(nicknames.items())[:8]]
        corr_lines = [f'"{c["heard"]}"->{c["meant"]}' for c in corrections[:8]]

        profile_block = (
            f"\nSESSION PROFILE (LOCKED):\n"
            f"- Picker: {picker['name']} ({picker['id']}), Store: {picker['site']}, Area: {picker['zone']}\n"
            f"- Known drug nicknames: {', '.join(nick_lines) if nick_lines else 'None'}\n"
            f"- Pronunciation corrections: {', '.join(corr_lines) if corr_lines else 'None'}\n"
        )
        if rx_queue:
            profile_block += "ASSIGNED PRESCRIPTIONS (as of session start; call open_rx for the live Rx pack):\n"
            profile_block += "".join(f"- {line}\n" for line in rx_queue[:6])
        return base + profile_block

    def build_custom_vocabulary(
        self,
        picker: dict[str, Any],
        drugs: dict[str, dict[str, Any]],
        prescriptions: dict[str, dict[str, Any]],
    ) -> list[str]:
        """Builds <100 store-scoped terms for Gemini Live input_audio_transcription.custom_vocabulary."""
        vocab: list[str] = []
        for rid in picker.get("assigned_rx", []):
            rx = prescriptions.get(rid)
            if rx:
                vocab.append(rid)
                vocab.extend(rx.get("variants", [])[:2])
        for did, d in drugs.items():
            vocab.append(did)
            vocab.append(d["name"])
            vocab.extend(d.get("variants", [])[:2])
        vocab.extend(["strip", "expiry", "batch", "Schedule H1", "register", "cold box", "ice pack"])

        seen: set[str] = set()
        result: list[str] = []
        for term in vocab:
            if term not in seen:
                seen.add(term)
                result.append(term)
            if len(result) >= 80:
                break
        return result
