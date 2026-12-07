"""Render the Agent Ref support form and email only the fields entered here."""

import hashlib
import json
import re
from collections.abc import Mapping
from time import monotonic
from uuid import uuid4

import httpx
import streamlit as st

_FORM = "agent_ref_feedback"
_MESSAGE = f"{_FORM}_message"
_EMAIL = f"{_FORM}_email"
_STATUS = f"{_FORM}_status"
_LAST_ATTEMPT = f"{_FORM}_last_attempt"
_REQUEST_SEED = f"{_FORM}_request_seed"
_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_MAX_MESSAGE = 3000
_MAX_EMAIL = 254
_RETRY_DELAY = 10


def _send_feedback(settings, message, reply_email, request_seed):
    payload = {
        "from": settings["from_email"],
        "to": [settings["to_email"]],
        "subject": "Agent Ref Beta feedback",
        "text": message,
    }
    if reply_email:
        payload["reply_to"] = reply_email

    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    response = httpx.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {settings['api_key']}",
            "Idempotency-Key": f"agent-ref-beta/{request_seed}/{digest}",
        },
        json=payload,
        timeout=8.0,
    )
    response.raise_for_status()
    receipt = response.json()
    return isinstance(receipt, dict) and bool(receipt.get("id"))


def _submit_feedback(settings):
    state = st.session_state
    message = state[_MESSAGE].strip()
    reply_email = state[_EMAIL].strip()
    if not message or len(message) > _MAX_MESSAGE:
        state[_STATUS] = ("error", f"Enter a message of up to {_MAX_MESSAGE:,} characters.")
        return
    if reply_email and (
        len(reply_email) > _MAX_EMAIL or not _EMAIL_PATTERN.fullmatch(reply_email)
    ):
        state[_STATUS] = ("error", "Enter a valid reply email or leave it blank.")
        return

    now = monotonic()
    if now - state.get(_LAST_ATTEMPT, float("-inf")) < _RETRY_DELAY:
        state[_STATUS] = ("info", "Please wait a few seconds before sending again.")
        return

    state[_LAST_ATTEMPT] = now
    if _REQUEST_SEED not in state:
        state[_REQUEST_SEED] = uuid4().hex
    try:
        accepted = _send_feedback(settings, message, reply_email, state[_REQUEST_SEED])
    except (httpx.HTTPError, ValueError):
        accepted = False

    if not accepted:
        state[_STATUS] = ("error", "We couldn’t confirm your message was sent. Please try again.")
        return

    state[_MESSAGE] = ""
    state[_EMAIL] = ""
    state.pop(_REQUEST_SEED, None)
    state[_STATUS] = ("success", "Thanks for sending feedback.")


def render_feedback(*, enabled=True):
    if not enabled:
        return
    try:
        settings = st.secrets["agent_ref_feedback"]
    except (KeyError, FileNotFoundError):
        return
    if not isinstance(settings, Mapping) or not all(
        isinstance(settings.get(key), str) and settings[key].strip()
        for key in ("api_key", "from_email", "to_email")
    ):
        return

    with st.expander("Send feedback"):
        st.caption(
            "Your feedback is emailed to the Agent Ref team via Resend. "
            "Please leave out student names, IDs and excerpts from student work."
        )
        with st.form(_FORM):
            st.text_area("Your message", key=_MESSAGE, max_chars=_MAX_MESSAGE)
            st.text_input(
                "Your email (optional, if you’d like a reply)", key=_EMAIL, max_chars=_MAX_EMAIL
            )
            st.form_submit_button(
                "Send message", on_click=_submit_feedback, args=(settings,)
            )

        status = st.session_state.get(_STATUS)
        if status:
            level, message = status
            getattr(st, level)(message)
