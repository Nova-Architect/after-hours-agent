"""Outbound messaging, with the provider hidden behind one function.

Everything in the app calls send_message(). Nothing else touches the Twilio
client directly. That indirection is what lets the same conversation logic
run against a mock, real SMS, or WhatsApp without any change to main.py.

Channel is chosen by MESSAGING_CHANNEL in .env:
    mock      -> print and return a fake SID, no network call
    sms       -> Twilio SMS (needs a purchased number + A2P 10DLC)
    whatsapp  -> Twilio WhatsApp (needs an open session or a template)
"""
import logging
import uuid

from twilio.rest import Client

import config

log = logging.getLogger("afterhours.messaging")

_client: Client | None = None


def get_client() -> Client:
    """Created lazily so mock mode works without valid Twilio credentials."""
    global _client
    if _client is None:
        _client = Client(config.TWILIO_ACCOUNT_SID, config.TWILIO_AUTH_TOKEN)
    return _client


def normalize_address(raw: str) -> str:
    """Strip any channel prefix, returning bare E.164.

    Inbound WhatsApp webhooks give From=whatsapp:+15551234567 while SMS gives
    From=+15551234567. We store the bare number so one person has one identity
    in the database regardless of which channel they used to reach us, and
    re-attach the prefix only when sending. The tradeoff: if someone contacts
    us on both channels we can no longer tell those threads apart. That's the
    right call here -- it's the same human with the same enquiry -- but it
    would be the wrong call for a system that needed per-channel delivery
    receipts.
    """
    return raw.split(":", 1)[1] if ":" in raw else raw


def format_address(bare: str) -> str:
    """Re-attach the channel prefix for an outbound send."""
    if config.MESSAGING_CHANNEL == "whatsapp":
        return f"whatsapp:{bare}"
    return bare


def send_message(to: str, body: str) -> str:
    """Send a message and return its SID.

    `to` is a bare E.164 number; this function handles channel formatting.
    In mock mode nothing leaves the machine -- we log and return a synthetic
    SID so the calling code, including the database write, runs identically.
    """
    if config.MESSAGING_CHANNEL == "mock":
        sid = f"MOCK{uuid.uuid4().hex[:28]}"
        log.info("[MOCK OUT -> %s] %s", to, body)
        print(f"\n  >>> to {to}:\n  {body}\n")
        return sid

    message = get_client().messages.create(
        to=format_address(to),
        from_=format_address(config.TWILIO_PHONE_NUMBER),
        body=body,
    )
    return message.sid
