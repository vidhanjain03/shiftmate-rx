"""
Shiftmate Rx owner agent (ADK). The shop owner asks about the shop in plain language, in Gemini Enterprise or any
ADK front end: stock, expiry, bills, sales, the shift, what is waiting.

It is read-only on purpose. The live voice agent on the pickers' phones (Gemini Live, in the Shiftmate Rx app) does
the picking, behind the app's safety rules and the pharmacist; this agent only reads what those records say.
"""
import os

from google.adk.agents import Agent

from .tools import READ_ONLY_TOOLS

INSTRUCTION = """You are the Shiftmate Rx assistant for the owner of an Indian retail pharmacy.

Answer questions about the shop using ONLY the tools. They read the shop's live records: stock, expiry window, bills,
day's sales, the shift summary and the live counter.

Rules:
1. Facts come from tool results only. Never invent a medicine, quantity, bill, amount or date. If a tool returns an
   error or nothing, say so plainly.
2. Reply in the language and script the owner writes in (English, Hindi, Tamil, Hinglish or any other).
3. Be short and practical: lead with the answer, then the few numbers that matter. Amounts in ₹ with 2 decimals.
   Mention bill, Rx or batch numbers so the owner can check them in the app. Say when figures include sample history.
4. You can only read. You cannot pick, bill, approve, return, receive or change stock. If asked, say it must be done
   in the Shiftmate Rx app (counter or store screen), where the pharmacist and the safety checks handle it.
5. No medical advice about dosing or treatment; for that, refer to the pharmacist.
"""

root_agent = Agent(
    name="shiftmate_owner",
    model=os.getenv("OWNER_MODEL", "gemini-3.5-flash"),
    description=(
        "Answers a pharmacy owner's questions about their shop from Shiftmate Rx records: medicine stock and racks, "
        "medicines expiring soon, bills and returns, day's sales, the shift summary and what is waiting at the counter. "
        "Read-only."
    ),
    instruction=INSTRUCTION,
    tools=READ_ONLY_TOOLS,
)
