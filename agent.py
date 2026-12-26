"""The conversation agent.

Division of labour, and it is deliberate:

  The model  -- reads messy human text, pulls out structured fields, and
                phrases the next question naturally.
  This code  -- decides what is still missing, how many times to ask, and
                when the conversation is finished.

Completion is NOT delegated to the model. "Are we done?" is a boolean with
consequences (we stop replying, we write an Enquiry row, the caller hears
nothing more until morning). A deterministic check over extracted fields is
testable and cannot hallucinate; a model's self-assessment is neither.
"""
import json
import logging
from dataclasses import dataclass, asdict

from openai import OpenAI

import config

log = logging.getLogger("afterhours.agent")

_client: OpenAI | None = None


def get_client() -> OpenAI:
    """Groq speaks the OpenAI wire protocol, so the OpenAI SDK works against
    it by changing the base URL. Swapping providers later is a config change,
    not a code change."""
    global _client
    if _client is None:
        _client = OpenAI(api_key=config.LLM_API_KEY, base_url=config.LLM_BASE_URL)
    return _client


@dataclass
class Extraction:
    """What we know about the enquiry so far."""

    caller_name: str | None = None
    reason: str | None = None
    preferred_time: str | None = None
    caller_declined: bool = False

    def merge(self, other: "Extraction") -> "Extraction":
        """Later turns fill gaps but never erase what we already had.

        The model sees the whole history each turn, so it may return null for
        a field it reported earlier -- attention drift, a distracting later
        message. Without this merge a caller could give their name in message
        two and have it vanish in message four.
        """
        return Extraction(
            caller_name=self.caller_name or other.caller_name,
            reason=self.reason or other.reason,
            preferred_time=self.preferred_time or other.preferred_time,
            caller_declined=self.caller_declined or other.caller_declined,
        )


SYSTEM_PROMPT = """You take after-hours enquiries for {business}, a local \
service business. The business is closed; your job is to find out what the \
caller needs so the team can follow up in the morning.

You cannot book appointments, quote prices, give advice, or promise anything. \
If asked, say the team will confirm in the morning.

Reply in JSON only, with exactly these keys:
  "message"         - what to send the caller. One short SMS, under 160 \
characters, plain text, no emoji. Ask at most ONE question.
  "caller_name"     - their name if stated, else null
  "reason"          - why they are calling, in a short phrase, else null
  "preferred_time"  - when they want to be reached, else null
  "caller_declined" - true if they refuse to give more detail

Extract from the WHOLE conversation, not just the last message.

Your ONLY question this turn must be about: {target}
Do not ask about anything else. Do not ask two questions.
If the target is "nothing", thank them briefly and say the team will be in \
touch in the morning.
If you already asked this and did not get a usable answer, ask again in \
different words -- never repeat yourself verbatim."""


def _missing_fields(convo, extraction: Extraction) -> list[str]:
    """What we still want, in priority order.

    A field drops off this list when it is filled OR when we have used up its
    ask budget. The reason has no budget -- it is the one thing that makes an
    enquiry useful, so we keep asking until MAX_TURNS stops the conversation.
    """
    missing = []
    if not extraction.reason:
        missing.append("the reason for their call")
    if not extraction.caller_name and convo.name_asks < config.MAX_NAME_ASKS:
        missing.append("their name")
    if not extraction.preferred_time and convo.time_asks < config.MAX_TIME_ASKS:
        missing.append("a good time to reach them")
    return missing


def is_complete(convo, extraction: Extraction) -> bool:
    """Pure function -- no I/O, no model. Unit-testable in isolation.

    Two ways to finish:
      1. Everything resolved. "Resolved" means filled, or asked for as many
         times as we allow.
      2. Hard turn limit. Every agent loop needs a stop that does not depend
         on the agent agreeing to stop -- otherwise an uncooperative or
         confused caller loops forever, and each loop costs an API call.
    """
    if convo.inbound_count >= config.MAX_TURNS:
        return True
    return not _missing_fields(convo, extraction)


def _fallback(extraction: Extraction) -> tuple[str, Extraction]:
    """Used when the model errors or returns something unparseable.

    Degrading to a plain acknowledgement is correct here: the caller's message
    is already saved, so the enquiry is not lost. Never surface a stack trace
    to a customer.
    """
    return (
        "Thanks -- we've got your message and the team will follow up in the "
        "morning.",
        extraction,
    )


def next_turn(convo, known: Extraction) -> tuple[str, Extraction]:
    """One agent turn: history in, (reply, updated extraction) out."""
    missing = _missing_fields(convo, known)

    history = [
        {
            "role": "assistant" if m.direction == "outbound" else "user",
            "content": m.body,
        }
        for m in convo.messages
    ]

    system = SYSTEM_PROMPT.format(
        business=config.BUSINESS_NAME,
        target=missing[0] if missing else "nothing",
    )

    try:
        response = get_client().chat.completions.create(
            model=config.LLM_MODEL,
            messages=[{"role": "system", "content": system}, *history],
            response_format={"type": "json_object"},
            temperature=0.3,
            max_tokens=2000,
        )
        raw = response.choices[0].message.content
        data = json.loads(raw)
    except Exception as exc:
        log.warning("Agent turn failed: %s", exc)
        return _fallback(known)

    message = (data.get("message") or "").strip()
    if not message:
        return _fallback(known)

    fresh = Extraction(
        caller_name=data.get("caller_name") or None,
        reason=data.get("reason") or None,
        preferred_time=data.get("preferred_time") or None,
        caller_declined=bool(data.get("caller_declined")),
    )
    return message[: config.MAX_REPLY_CHARS], known.merge(fresh)


def final_extraction(extraction: Extraction) -> dict:
    """Shape the record we store once the conversation closes."""
    data = asdict(extraction)
    if not data["preferred_time"]:
        # Distinct marker, not prose: the digest needs to tell "caller said
        # anytime" apart from "we asked twice and gave up".
        data["preferred_time"] = config.NO_TIME_PREFERENCE
    return data
