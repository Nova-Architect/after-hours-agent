# After-Hours Enquiry Agent

Small businesses miss calls after closing. This answers those calls, moves the
caller to a text conversation, finds out what they need, and emails the owner a
digest in the morning.

**Stack:** Python, FastAPI, PostgreSQL, SQLAlchemy, Twilio webhooks, an LLM
through the OpenAI SDK (Groq by default), Resend for email.

**Status:** runs end to end locally against a simulated phone provider. It has
not been run with real customers. See [Why there's a mock provider](#why-theres-a-mock-provider).

## How it works

```
missed call -> /voice -> opening text
                            |
caller replies -> /sms -> LLM pulls out name, reason, callback time
                            |
              code checks what's still missing
                 |                       |
          ask one more question     close the thread
                                         |
                              digest.py -> morning email
```

## Design choices

- **The code decides when a conversation is done, not the model.** The LLM reads
  messy text and phrases the next question. Whether anything is still missing is
  a plain function over the stored fields (`is_complete` in `agent.py`), with a
  hard turn limit.
- **Later messages can't erase earlier answers.** Each extraction is merged into
  what's stored, so a name given in message two survives message four.
- **Retries don't cause duplicate texts.** Twilio resends webhooks that fail or
  time out. Inbound messages are unique on `MessageSid`.
- **Webhooks are signature checked.** Otherwise anyone with the URL could make
  the app send texts.
- **If the LLM fails, the caller still gets a reply** and their message is saved.
- **The digest tracks what was sent, not a time window.** If the job misses a
  morning, those enquiries go out with the next one.

## Run it locally

You need Python 3.10+, a Postgres database (Neon's free tier works) and a Groq
API key. No Twilio account needed.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp env.example .env    # fill in DATABASE_URL and GROQ_API_KEY
uvicorn main:app --reload --port 8000
```

In a second terminal:

```bash
python simulate.py
```

It places a fake call, then lets you text back as the caller. The replies print
in the server terminal. `/retry` resends your last message with the same
MessageSid, which should not produce a second reply.

Set `TWILIO_AUTH_TOKEN` to any made-up value to have the simulator sign its
requests and the server verify them.

See the digest:

```bash
python digest.py --dry-run
```

## Why there's a mock provider

Texting US numbers from an app needs carrier registration (A2P 10DLC), and
WhatsApp needs approved templates to message someone first. Instead of waiting on
that, sending sits behind one function in `messaging.py` and `simulate.py` stands
in for Twilio. `MESSAGING_CHANNEL` in `.env` switches between `mock`, `sms` and
`whatsapp`. The last two need a Twilio account, a number and those approvals.

## Files

| File | What it does |
|---|---|
| `main.py` | Twilio webhooks |
| `agent.py` | LLM turn and the completion check |
| `messaging.py` | sending, with the provider hidden behind one function |
| `db.py` | tables and queries |
| `digest.py` | morning email |
| `simulate.py` | pretends to be Twilio |
| `config.py` | settings from the environment |
