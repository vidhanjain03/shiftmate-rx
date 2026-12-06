# Shiftmate Rx

**A voice-first dispensing system for India's neighbourhood chemists.**
The picker talks, the bill writes itself, and every strip that leaves the shelf has a name, a batch and a bill on it.

Built by team 10Xsynapse for Google's *Build with Gemini* hackathon, on Gemini Live (Vertex AI), Cloud Run,
ADK, Agent Engine and Gemini Enterprise.

---

## The app

![Shiftmate Rx: the picker's phone and the live counter screen, with the bill naming who picked it](docs/app.png)

## One shop, one moment

![One owner at the counter, three pickers, four customers: how a shop runs with Shiftmate Rx](docs/shop.png)

## How a shop runs with it

1. **The customer hands the parchi to a picker.** The picker reads it aloud into earphones ("naya parcha, Verma ji:
   metformin 500 teen strip aur paracetamol 650 ek strip"). Shiftmate reads it back; "haan" creates it.
   Nobody types the prescription.
2. **The picker picks by talking**, phone in pocket, in Hindi, Tamil, English or a mix. Each pick is read back
   from the shop's own records (batch, expiry, oldest batch first) and saved only on the picker's own "haan".
3. **The counter screen fills in live**: every medicine, quantity, batch, expiry and who picked it.
4. **The owner glances** at the strips and the paper parchi against the screen and taps **Verify and bill**.
   The bill is built only from what was picked, priced from MRP and GST, with the picker's name on it.

The owner can also ask about the shop by voice at the counter ("aaj ki sale kitni hui?", "Ramesh ne kya pick
kiya?"), or from anywhere in **Gemini Enterprise**. Both are read-only.

## Gemini talks; the code dispenses

Gemini Live understands speech and talks back. It never writes stock or makes bills. Every write goes through
deterministic rules first:

- Look-alike medicines (Metformin / Metronidazole) are never guessed; the read-back names the drug it is *not*.
- Schedule H1 steps can't be skipped; the step comes back even after an interruption.
- Expired batches are blocked. More than the parchi says goes to the pharmacist to approve or reject.
- Only the picker's own "haan" counts; a customer's voice can't confirm anything.
- A double tap never makes two bills. If the stock system goes down, picks queue safely and are saved exactly once.
- Owner-only information (sales, "who sold how much") is refused on the picker's phone.

**28 safety scenarios, each run 3 times and required to pass all 3** (`python eval_runner.py`).

## What's in this repo

| Path | What it is |
|---|---|
| `main.py` | FastAPI app: picker WebSocket (`/ws/{sid}`), counter WebSocket (`/ws-counter`), owner voice (`/ws-owner`), REST API |
| `agent/voice_gateway.py` | Gemini Live session bridge (native audio, interruptions, tool calls) and the offline simulator |
| `agent/orchestrator.py` | Workflow, transcript rules, tool router, billing |
| `agent/trust_layer.py` | Policy rules R1–R17, read-back token and undo, speaker gate, pharmacist approvals |
| `agent/pharmacy_systems.py`, `agent/shop_ops.py` | Stock, batches (FEFO), picks, bills, returns, counter sales, expiry, day report (mock store behind an adapter) |
| `agent/owner_tools.py`, `agent/owner_voice.py` | The owner's read-only voice assistant on the counter |
| `static/` | The picker phone screen and the counter / store / insights screens |
| `eval_runner.py` | The 28 safety scenarios |
| `deploy/` | Cloud Run deploy, budget alert and stop scripts |
| `owner-agent/` | Owner agent for Gemini Enterprise: ADK, hosted on Agent Engine, read-only tools |
| `ARCHITECTURE.md`, `PHARMACY_PLAN.md`, `CAPABILITIES.md` | Design, reasons and the tool list |

## Run it locally

```bash
pip install -r requirements.txt
cp .env.example .env        # optional: add GEMINI_API_KEY for live voice; blank = offline simulator
python main.py              # open http://localhost:8000
```

Without a key the app runs in **Interactive Simulator Mode**: the same orchestrator, rules, stock and billing code,
with typed lines or browser speech in place of Gemini Live. The console prints a counter token for the Counter tab.

**Reviewers:** the Counter, Store and owner screens need the counter token. In this demo the Counter sign-in screen
shows it in a box marked "For hackathon reviewers", with *Copy* and *Sign in with it*. In a real shop the token lives
only in Secret Manager: set `SHIFTMATE_SHOW_REVIEWER_TOKEN=0` (or `SHIFTMATE_DEMO_MODE=0`) and it is never shown or served.

```bash
python eval_runner.py       # the 28 safety scenarios, 3 runs each
```

## Deploy on Google Cloud

```bash
bash deploy/deploy.sh YOUR_PROJECT_ID      # Cloud Run, Vertex AI (asia-south1), counter token in Secret Manager
```

The owner agent for Gemini Enterprise: see `owner-agent/README.txt`.

## Secrets

No keys or tokens are stored in this repository. On Cloud Run the app uses its service account for Vertex AI;
the counter token lives in Secret Manager. Locally, keys go in `.env`, which is git-ignored.
The picker PINs in `data/pharmacy_data.json` are demo values.
