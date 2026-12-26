"""After-hours enquiry capture -- the two Twilio webhooks.

  /voice  call comes in -> we detect after-hours -> we text the caller
  /sms    caller replies -> the agent takes a turn -> we store what we learned
"""
import json
import logging

from fastapi import FastAPI, Form, HTTPException, Request, Response
from twilio.request_validator import RequestValidator
from twilio.twiml.voice_response import VoiceResponse

import agent
import config
import db
from messaging import normalize_address, send_message

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("afterhours")

app = FastAPI()
validator = RequestValidator(config.TWILIO_AUTH_TOKEN)

OPT_OUT_KEYWORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit"}
HELP_KEYWORDS = {"help", "info"}
OPT_IN_KEYWORDS = {"start", "unstop"}


@app.on_event("startup")
def startup() -> None:
    db.init_db()


async def verify_twilio(request: Request, path: str) -> None:
    """Reject anything that isn't genuinely from Twilio.

    Without this your endpoint is an open SMS relay for anyone who finds
    the URL. Twilio signs each request with your auth token; we recompute
    the signature over the exact URL Twilio used plus the POST params.

    The URL is built from PUBLIC_BASE_URL rather than request.url because
    Railway (and every other proxy host) terminates TLS upstream -- FastAPI
    sees "http://internal-host/sms" while Twilio signed
    "https://yourapp.up.railway.app/sms". The signatures won't match and
    you'll spend an evening debugging a 403.
    """
    signature = request.headers.get("X-Twilio-Signature", "")
    form = await request.form()
    if config.MESSAGING_CHANNEL == "mock" and not config.TWILIO_AUTH_TOKEN:
        # No token to sign with, so nothing to verify. simulate.py signs its
        # requests whenever a token IS present, which keeps this code path
        # exercised in local testing rather than bypassed.
        return
    url = f"{config.PUBLIC_BASE_URL}{path}"
    if not validator.validate(url, dict(form), signature):
        log.warning("Rejected request with bad Twilio signature at %s", path)
        raise HTTPException(status_code=403, detail="Invalid Twilio signature")


def load_extraction(session, convo) -> agent.Extraction:
    """Rebuild what we know so far from the stored Enquiry row, if any."""
    row = (
        session.query(db.Enquiry)
        .filter(db.Enquiry.conversation_id == convo.id)
        .first()
    )
    if row is None:
        return agent.Extraction()
    return agent.Extraction(
        caller_name=row.caller_name,
        reason=row.reason,
        preferred_time=row.preferred_time,
    )


def save_extraction(session, convo, extraction: agent.Extraction) -> None:
    """Upsert the partial extraction so progress survives between messages."""
    row = (
        session.query(db.Enquiry)
        .filter(db.Enquiry.conversation_id == convo.id)
        .first()
    )
    if row is None:
        row = db.Enquiry(conversation_id=convo.id)
        session.add(row)
    row.caller_name = extraction.caller_name
    row.reason = extraction.reason
    row.preferred_time = extraction.preferred_time
    row.raw_json = json.dumps(agent.final_extraction(extraction))


def finalize(session, convo, extraction: agent.Extraction) -> None:
    """Close the thread and flag anything a human should look at."""
    convo.status = "complete"
    convo.completed_at = db.utcnow()
    row = (
        session.query(db.Enquiry)
        .filter(db.Enquiry.conversation_id == convo.id)
        .first()
    )
    if row is not None:
        # No reason captured means we hit the turn limit without learning
        # what they wanted. Still worth surfacing -- a phone number and a
        # timestamp beats a missed call -- but the owner should read it.
        row.needs_review = not extraction.reason
        row.preferred_time = agent.final_extraction(extraction)["preferred_time"]
    log.info("Conversation %s complete", convo.id)


@app.get("/health")
def health() -> dict:
    return {"ok": True, "open": config.is_open()}


@app.post("/voice")
async def voice(request: Request, From: str = Form(...)) -> Response:
    """Twilio hits this when someone calls the number."""
    await verify_twilio(request, "/voice")
    resp = VoiceResponse()

    if config.is_open() and config.FORWARD_TO_NUMBER:
        resp.say("Please hold while we connect you.", voice="Polly.Joanna")
        resp.dial(config.FORWARD_TO_NUMBER)
        return Response(content=str(resp), media_type="application/xml")

    caller = normalize_address(From)

    # they said STOP before, so take the call but don't text
    with db.get_session() as session:
        opted_out = db.is_opted_out(session, caller)
    if opted_out:
        resp.say(
            f"Thanks for calling {config.BUSINESS_NAME}. We're closed right now. "
            "Please call back during business hours.",
            voice="Polly.Joanna",
        )
        resp.hangup()
        return Response(content=str(resp), media_type="application/xml")

    # After hours: acknowledge on the call, then move the caller to SMS.
    resp.say(
        f"Thanks for calling {config.BUSINESS_NAME}. We're closed right now, "
        "so we're sending you a text message to take your enquiry. "
        "Someone will get back to you in the morning.",
        voice="Polly.Joanna",
    )
    resp.hangup()

    with db.get_session() as session:
        convo = db.get_or_create_open_conversation(session, caller)
        opening = (
            f"Hi! You just called {config.BUSINESS_NAME} after hours. "
            "Reply here and we'll pass your enquiry to the team first thing "
            "in the morning."
        )
        sid = send_message(caller, opening)
        session.add(
            db.Message(
                conversation_id=convo.id,
                direction="outbound",
                body=opening,
                twilio_sid=sid,
            )
        )
        session.commit()
        log.info("Opened conversation %s for %s", convo.id, caller)

    return Response(content=str(resp), media_type="application/xml")


@app.post("/sms")
async def sms(
    request: Request,
    From: str = Form(...),
    Body: str = Form(""),
    MessageSid: str = Form(...),
) -> Response:
    """Twilio hits this on every inbound SMS."""
    await verify_twilio(request, "/sms")
    caller = normalize_address(From)
    text = Body.strip()
    normalized = text.lower()

    with db.get_session() as session:
        # Idempotency: if we've already processed this MessageSid, this is a
        # Twilio retry. Ack it and do nothing else -- otherwise a transient
        # 500 on our side turns into a duplicate reply to the caller.
        already = (
            session.query(db.Message).filter(db.Message.twilio_sid == MessageSid).first()
        )
        if already:
            log.info("Duplicate webhook for %s, ignoring", MessageSid)
            return Response(content="<Response/>", media_type="application/xml")

        # after a STOP we stay quiet until they text START
        if db.is_opted_out(session, caller):
            if normalized in OPT_IN_KEYWORDS:
                db.clear_opt_out(session, caller)
                session.commit()
            return Response(content="<Response/>", media_type="application/xml")

        convo = db.get_or_create_open_conversation(session, caller)
        session.add(
            db.Message(
                conversation_id=convo.id,
                direction="inbound",
                body=text,
                twilio_sid=MessageSid,
            )
        )

        # Carriers handle STOP themselves, but we must respect it in our own
        # data too -- never message this number again from application logic.
        if normalized in OPT_OUT_KEYWORDS:
            convo.status = "opted_out"
            convo.completed_at = db.utcnow()
            session.commit()
            return Response(content="<Response/>", media_type="application/xml")

        if normalized in HELP_KEYWORDS:
            reply = (
                f"{config.BUSINESS_NAME} after-hours enquiry line. "
                "Reply with your question. Reply STOP to opt out."
            )
        else:
            convo.inbound_count += 1
            # flush so the agent sees this message in convo.messages
            session.flush()

            known = load_extraction(session, convo)
            before = agent._missing_fields(convo, known)
            reply, extraction = agent.next_turn(convo, known)

            # Count an ask only if we actually asked for that field this turn.
            # Tying the counter to what we requested -- rather than
            # incrementing every turn -- keeps "ask twice" honest when the
            # caller volunteers something unprompted.
            asked = before[0] if before else None
            if asked == "their name" and not extraction.caller_name:
                convo.name_asks += 1
            elif asked == "a good time to reach them" and not extraction.preferred_time:
                convo.time_asks += 1

            save_extraction(session, convo, extraction)

            if agent.is_complete(convo, extraction):
                finalize(session, convo, extraction)
                reply = (
                    "Thanks! We've got everything we need. The team will be in "
                    "touch in the morning."
                )

        sid = send_message(caller, reply)
        session.add(
            db.Message(
                conversation_id=convo.id,
                direction="outbound",
                body=reply,
                twilio_sid=sid,
            )
        )
        session.commit()

    return Response(content="<Response/>", media_type="application/xml")