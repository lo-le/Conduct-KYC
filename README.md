# Conduct KYB Agent

Local hackathon prototype for an event-triggered KYB agent.

## Scenario

GoCardless is onboarding **Barclays Bank UK PLC** for **Direct Debit collection of SME loan repayments**.

The app has three surfaces:

- Internal compliance console: case queue, checklist, evidence graph, timeline, audit verification and case chat.
- Client inbox: simulated mailbox for the company being onboarded.
- Client portal: tokenized intake form opened from the simulated inbox link.

## Agent shape

The agent is not a freeform chatbot. It runs when the compliance UI or client portal triggers an event:

1. Compliance creates case and sends invite.
2. Client submits the portal form.
3. Agent gathers evidence records.
4. Agent fills checklist items with evidence IDs.
5. Deterministic validator blocks unsupported checklist claims.
6. OpenAI writes an internal analyst memo if `OPENAI_API_KEY` is set.
7. The app routes missing neutral information back to the client or sends regulated-risk items to human review.

## Run

```powershell
python -m pip install -r requirements.txt
$env:OPENAI_API_KEY="your_key_here"
python app.py
```

Open:

```text
http://127.0.0.1:8081
```

Client inbox:

```text
http://127.0.0.1:8081/inbox
```

If you do not set `OPENAI_API_KEY`, the app still runs with deterministic local memos and chat fallback.

## Demo Path

1. Click **Start Barclays case** or **Create case and send invite**.
2. Open **Client inbox**.
3. Click **Open client portal**.
4. Submit the pre-filled Barclays intake.
5. Return to the compliance console.
6. Review the updated checklist, evidence graph, timeline, memo and recommendation.
7. Click **Verify audit chain**.
8. Ask the case chat: `Why is this high risk?`

## Important Controls

- The agent cannot mark a checklist item as satisfied without evidence IDs.
- Sanctions/suspicion-related issues are internal-only and never exposed in client outreach.
- Regulated financial-services use cases require human approval.
- Final approval or rejection is never delegated to the agent.
- Local evidence and audit data is stored in `data/state.json`.
