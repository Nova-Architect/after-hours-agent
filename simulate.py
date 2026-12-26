"""Local test harness -- pretends to be Twilio so you can run the whole flow
without a phone number, a paid account, or carrier approval.

Twilio webhooks are just form-encoded HTTP POSTs with known field names and a
signature header. Nothing magic. This script builds those requests, signs them
the same way Twilio does, and sends them at your local server.

Usage:
    python simulate.py                      # full flow: call, then chat
    python simulate.py --skip-call          # inbound message only
    python simulate.py --from +15551234567  # pretend to be another caller

Inside the chat loop:
    /retry    resend the last message with the SAME MessageSid (tests dedup)
    /quit     exit
"""
import argparse
import sys
import uuid

import requests
from twilio.request_validator import RequestValidator

import config


def make_sid(prefix: str) -> str:
    """Twilio SIDs are a 2-letter prefix plus 32 hex characters.

    Each new message gets a fresh one. A *retry* of the same message reuses
    it -- which is exactly the condition the dedup logic in /sms exists to
    handle, so the harness needs to be able to reproduce both cases.
    """
    return f"{prefix}{uuid.uuid4().hex}"


def post(path: str, params: dict) -> requests.Response:
    """Send a signed, form-encoded POST the way Twilio would."""
    url = f"{config.PUBLIC_BASE_URL}{path}"
    headers = {}
    if config.TWILIO_AUTH_TOKEN:
        validator = RequestValidator(config.TWILIO_AUTH_TOKEN)
        headers["X-Twilio-Signature"] = validator.compute_signature(url, params)
    return requests.post(url, data=params, headers=headers, timeout=15)


def simulate_call(caller: str, business: str) -> None:
    print(f"\n--- calling {business} from {caller} ---")
    r = post("/voice", {
        "From": caller,
        "To": business,
        "CallSid": make_sid("CA"),
        "CallStatus": "ringing",
        "Direction": "inbound",
    })
    print(f"[{r.status_code}] TwiML returned:\n{r.text}\n")
    if r.status_code != 200:
        sys.exit("Voice webhook failed -- fix that before continuing.")


def chat_loop(caller: str, business: str) -> None:
    print("Type a message (or /retry to resend the last one, /quit to exit)")
    last: tuple[str, str] | None = None

    while True:
        try:
            text = input("you > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return

        if not text:
            continue
        if text == "/quit":
            return

        if text == "/retry":
            if last is None:
                print("nothing to retry yet")
                continue
            body, sid = last
            print(f"(resending with same sid {sid[:10]}...)")
        else:
            body, sid = text, make_sid("SM")
            last = (body, sid)

        r = post("/sms", {
            "From": caller,
            "To": business,
            "Body": body,
            "MessageSid": sid,
            "NumMedia": "0",
        })
        if r.status_code != 200:
            print(f"[{r.status_code}] {r.text}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--from", dest="caller", default="+15551234567",
                        help="the number placing the call / sending messages")
    parser.add_argument("--to", dest="business",
                        default=config.TWILIO_PHONE_NUMBER or "+15550000000",
                        help="your Twilio number")
    parser.add_argument("--skip-call", action="store_true",
                        help="go straight to messaging without a call first")
    args = parser.parse_args()

    print(f"target: {config.PUBLIC_BASE_URL}   channel: {config.MESSAGING_CHANNEL}")

    try:
        health = requests.get(f"{config.PUBLIC_BASE_URL}/health", timeout=10)
        print(f"health: {health.json()}")
    except requests.RequestException as exc:
        sys.exit(f"Can't reach the server at {config.PUBLIC_BASE_URL}: {exc}")

    if not args.skip_call:
        simulate_call(args.caller, args.business)
    chat_loop(args.caller, args.business)


if __name__ == "__main__":
    main()
