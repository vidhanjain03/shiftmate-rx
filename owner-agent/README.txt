SHIFTMATE RX OWNER AGENT (ADK + Agent Engine + Gemini Enterprise)
==================================================================

What it is
----------
A small, separate agent for the shop owner, built with Google's Agent Development Kit (ADK), hosted on
Agent Engine (Agent Runtime) and added to the Gemini Enterprise app. The owner asks in plain language,
in any language:

   "What expires this month?"            "Insulin kitna bacha hai?"
   "Today's sales and returns?"          "Show Ravi's bills"
   "What is waiting for the pharmacist?" "Give me the shift summary"

It is READ-ONLY. It reads the Shiftmate Rx app's records over the app's existing GET endpoints and can
never pick, bill, approve or change stock. Those stay in the app, behind the pharmacist and the safety rules.

It does not change the Shiftmate Rx app in any way: no code, no settings, no redeploy. The voice agent on
the pickers' phones keeps running exactly as before. Each owner question costs the app a few
milliseconds of reads (measured 1-9 ms per call).

   Owner (Gemini Enterprise) -> Owner agent (ADK, Gemini 3.5 Flash, Agent Engine, Mumbai)
                              -> Shiftmate Rx app on Cloud Run (read-only GETs, counter token from Secret Manager)

Files
-----
shiftmate_owner/agent.py      the ADK agent (instructions + 7 tools)
shiftmate_owner/tools.py      the 7 read-only tools: search_stock, expiring_medicines, find_bills, bill_details,
                              sales_report, shift_summary, open_work
shiftmate_owner/.agent_engine_config.json   scales to zero when idle (min 0, max 1 instance, 1 CPU, 1 GiB)
deploy_owner_agent.sh         deploys it (Cloud Shell)
register_in_gemini_enterprise.sh   optional command-line registration (the console way is below)

Step 1: Deploy the agent (Cloud Shell, ~5-10 minutes)
-----------------------------------------------------
Upload shiftmate-owner-agent.zip to Cloud Shell, then:

   cd ~ && rm -rf shiftmate-owner-agent && unzip -o shiftmate-owner-agent.zip && cd shiftmate-owner-agent
   bash deploy_owner_agent.sh

It finds the app's address itself, makes a service account that can read only the counter-token secret,
and prints the Agent Runtime resource path at the end (projects/.../locations/asia-south1/reasoningEngines/...).
Copy that path.

Step 2: Start Gemini Enterprise and make an app (console, ~10 minutes)
----------------------------------------------------------------------
1. Start the 30-day trial (Business edition, or Plus if Business doesn't offer custom agents).
   The trial turns into a paid plan at the end: cancel before day 30 if you don't want it.
2. Google Cloud console > Gemini Enterprise > create an app. Location: global.
3. Re-run step 1's script once after creating the app, so the Gemini Enterprise service account
   gets permission to call the agent (it is safe to re-run; it updates in place).

Step 3: Add the agent to Gemini Enterprise (console, ~2 minutes)
----------------------------------------------------------------
Gemini Enterprise > your app > Agents > Add agent > "Custom agent via Agent Runtime" > Add
   Authorizations: skip (Next)
   Agent name:     Shiftmate Rx
   Description:    Ask about your pharmacy: medicine stock and racks, medicines expiring soon, bills and
                   returns, day's sales, the shift summary and what is waiting at the counter. Read-only.
   Agent Runtime resource path: the path from step 1
   Create.

Open the Gemini Enterprise web app, pick "Shiftmate Rx" from the agents, and ask.

Cost
----
Agent Engine charges only while it runs (it scales to zero when idle) plus Gemini 3.5 Flash tokens for each
question: a few dollars at most for the hackathon. After judging:
   Delete it: in the Google Cloud console search bar type "Agent Engine", open "Shiftmate Rx Owner", Delete.
   Cancel the Gemini Enterprise trial if you don't want the paid plan.

Demo tip
--------
Ask one question a minute before recording, so the agent is warm (the first answer after it has been
idle takes a few seconds longer).
