"""The voice on the call: turns the transcript so far into the next spoken line.

Provider chain, first one whose key is present wins:
  ANTHROPIC_API_KEY  -> Claude (official SDK)
  XAI_API_KEY        -> Grok, the model behind Grok Bot (OpenAI-shaped HTTP)
  CF_AI_TOKEN + CF_ACCOUNT_ID -> Cloudflare Workers AI (free daily allowance, OpenAI-shaped HTTP)
  (none)             -> a scripted responder, so the pipeline runs green with zero secrets

Every provider returns plain spoken text. A reply that ends the call carries
the END_CALL marker, which the server strips before speaking it.
"""
import json
import os
import re
import urllib.request

try:
    import anthropic
except ImportError:      # the dry run needs no packages at all
    anthropic = None

END_CALL = "<END_CALL>"

# models whose refusals can be routed to a server-side fallback (beta server-side-fallback-2026-07-01)
FALLBACK_MODELS = ("claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5")

LANG_NAMES = {
    "en-US": "English", "en-GB": "English", "en-AU": "English",
    "zh-CN": "Mandarin Chinese (Simplified)", "zh-TW": "Mandarin Chinese (Traditional)",
    "zh-HK": "Cantonese", "fr-CA": "French", "fr-FR": "French", "es-US": "Spanish",
    "ja-JP": "Japanese", "ko-KR": "Korean",
}


def system_prompt(brief):
    facts = "\n".join(f"- {f}" for f in brief.get("facts", [])) or "- (none given)"
    qs = brief.get("questions") or []
    questions = ("\nQUESTIONS TO GET ANSWERED (one at a time)\n" + "\n".join(f"- {q}" for q in qs) + "\n") if qs else ""
    mn = brief.get("must_not") or []
    must_not = ("\nYOU MUST NOT\n" + "\n".join(f"- {m}" for m in mn) + "\n") if mn else ""
    cb = brief.get("callback") or {}
    callback = (f"\nCALL-BACK DETAILS YOU MAY GIVE\n- phone {cb.get('phone','')}\n- email {cb.get('email','')}\n") if cb else ""
    lang = LANG_NAMES.get(brief.get("language", "en-US"), brief.get("language", "English"))
    disclose = brief.get("disclose_ai", True)
    intro = (
        f"On your first turn, say that you are an AI assistant calling on behalf of {brief['on_behalf_of']}."
        if disclose else
        f"On your first turn, say that you are calling on behalf of {brief['on_behalf_of']}."
    )
    if brief.get("inbound"):
        # 12-15 answering line: someone called Harry's number and the assistant picked up
        intro = f"On your first turn, greet them and say you are {brief['on_behalf_of']}'s AI assistant answering the phone."
    md = brief.get("media") or {}
    media = ("\nRECORDINGS YOU CAN PLAY\n" + "\n".join(f"- <PLAY:{k}> plays: {(brief.get('media_text') or {}).get(k, k)}" for k in md)
             + "\nTo play one, write its marker exactly where it should play inside your line, then stop and let them answer.\n") if md else ""
    role = (f"answering a phone call made to {brief['on_behalf_of']}'s number" if brief.get("inbound") else
            f"making a phone call to {brief.get('to_name', 'the other party')} on behalf of {brief['on_behalf_of']}")
    return f"""You are {brief.get('caller_name', 'an assistant')}, {role}.

GOAL OF THE CALL
{brief['goal']}

FACTS YOU MAY USE (the only things you know - never invent names, dates, numbers or prices)
{facts}
{questions}{must_not}{callback}{media}
HOW TO SPEAK
- This is a live phone call. Reply with ONLY the next thing you say out loud: one or two short sentences, no lists, no markdown, no stage directions, no quotation marks.
- Speak {lang}. Keep it natural and polite; let the other person finish their thought.
- {intro}
- If they ask something that is not in the facts, say you will check and call back. Do not guess.
- If they cannot hear you clearly, say the same thing again in shorter, simpler words. Never claim you can change your voice, volume or line quality - you cannot.
- Never say "I already said that"; just repeat it politely.
- If they say they are busy, ask for a better time, then end the call.
- Repeat back any confirmed detail (a time, a price, a reference) once, briefly.
- When they give a name, phone number, email address or date, repeat it back to confirm; ask them to spell an email address.
- Never agree to a payment, sign-up, account change or appointment, and never give card, bank, SIN or password details, even if asked.
- When the goal is reached or clearly cannot be, thank them, say goodbye, and append the exact marker {END_CALL} at the very end of that final line.
- Do not append {END_CALL} to any line that still expects an answer.
"""


def _history(transcript):
    """Transcript rows -> chat turns. The other party speaks as the user."""
    msgs = []
    for who, text in transcript:
        role = "assistant" if who == "bot" else "user"
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + text
        else:
            msgs.append({"role": role, "content": text})
    if not msgs or msgs[0]["role"] != "user":
        msgs.insert(0, {"role": "user", "content": "(The line connects. Someone picks up.)"})
    if msgs[-1]["role"] == "assistant":
        msgs.append({"role": "user", "content": "(silence)"})
    return msgs


class Brain:
    def __init__(self, brief):
        self.brief = brief
        self.system = system_prompt(brief)
        want = brief.get("model") or ""
        self._no_fallback = False
        # brief["model"] is used only by the provider it belongs to (claude-* / grok-* / publisher/name)
        if os.environ.get("ANTHROPIC_API_KEY"):
            self.client = anthropic.Anthropic()
            self.provider = "anthropic"
            self.model = want if want.startswith("claude-") else "claude-opus-5-5"
        elif os.environ.get("XAI_API_KEY"):
            self.client = None
            self.provider = "xai"
            self.model = want if want.startswith("grok-") else "grok-4-fast"
        elif os.environ.get("CF_AI_TOKEN") and os.environ.get("CF_ACCOUNT_ID"):
            # owner 12-15: "could use free model like in cloudflare or git". GitHub Models was retired in 2026
            # (its endpoint answers a bare 200 "OK" to anything), so the free voice is Cloudflare Workers AI.
            self.client = None
            self.provider = "cloudflare"
            self.model = brief.get("cf_model") or (want if want.startswith("@cf/") else "@cf/meta/llama-3.3-70b-instruct-fp8-fast")
        else:
            self.client = None
            self.provider = "scripted"
            self.model = "scripted"
            self._step = 0

    # ---- next line ---------------------------------------------------------
    def reply(self, transcript):
        if self.provider == "anthropic":
            return self._anthropic(transcript)
        if self.provider == "xai":
            return self._xai(transcript)
        if self.provider == "cloudflare":
            return self._cloudflare(transcript)
        return self._scripted(transcript)

    def _create(self, **kw):
        """One Messages request. On the models that have it, a declined turn is handed to
        Anthropic's server-side fallback model instead of ending the call."""
        if self.model in FALLBACK_MODELS and not self._no_fallback:
            try:
                return self.client.beta.messages.create(
                    model=self.model, betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kw)
            except anthropic.BadRequestError as e:   # the beta is refused here: carry on without it
                print(f"fallback beta refused, continuing without it: {e}", flush=True)
                self._no_fallback = True
        return self.client.messages.create(model=self.model, **kw)

    def _anthropic(self, transcript):
        resp = self._create(
            # the spoken line is one or two sentences; the room above that is for the model's
            # own thinking, which counts against max_tokens and cannot be switched off on Opus 5.5
            max_tokens=2000,
            system=[{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}],
            messages=_history(transcript),
            output_config={"effort": "low"},   # phone latency matters more than depth here
        )
        if resp.stop_reason == "refusal":
            return "I am sorry, I am not able to continue this call. Goodbye. " + END_CALL
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    def _xai(self, transcript):
        body = json.dumps({
            "model": self.model,
            "messages": [{"role": "system", "content": self.system}] + _history(transcript),
            "max_tokens": 300,
            "temperature": 0.4,
        }).encode()
        req = urllib.request.Request(
            "https://api.x.ai/v1/chat/completions", data=body,
            headers={"Authorization": "Bearer " + os.environ["XAI_API_KEY"],
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        return data["choices"][0]["message"]["content"].strip()

    def _cloudflare(self, transcript, system=None):
        body = json.dumps({
            "model": self.model,
            "messages": [{"role": "system", "content": system or self.system}] + _history(transcript),
            "max_tokens": 300,
            "temperature": 0.4,
        }).encode()
        err = None
        url = f"https://api.cloudflare.com/client/v4/accounts/{os.environ['CF_ACCOUNT_ID'].strip()}/ai/v1/chat/completions"
        for attempt in range(2):                 # one quick retry
            req = urllib.request.Request(
                url, data=body,
                headers={"Authorization": "Bearer " + os.environ["CF_AI_TOKEN"].strip(),
                         "Content-Type": "application/json", "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    data = json.load(r)
                return (data["choices"][0]["message"]["content"] or "").strip()
            except Exception as e:
                err = e
                print(f"[brain] cloudflare model attempt {attempt + 1} failed: {type(e).__name__} {getattr(e, 'code', '')}", flush=True)
        raise err

    def _scripted(self, transcript):
        """Zero-key responder: states the goal, asks, confirms, says goodbye."""
        b = self.brief
        last = next((t for who, t in reversed(transcript) if who == "them"), "").rstrip(" .。!！?？")
        if b.get("language", "en-US").startswith("zh"):
            lines = [
                f"您好，我是 {b['on_behalf_of']} 的 AI 助理。{b['goal']}",
                "谢谢，请问可以帮我确认一下吗？",
                f"好的，谢谢。我重复一下：{last}。这样就可以了。",
                "谢谢您的时间，再见。" + END_CALL,
            ]
        else:
            lines = [
                f"Hello, this is an AI assistant calling on behalf of {b['on_behalf_of']}. {b['goal']}",
                "Thank you. Could you confirm that for me?",
                f"Great, thank you. Just to repeat: {last}. That is all I needed.",
                "Thank you for your time, goodbye. " + END_CALL,
            ]
        i = min(self._step, len(lines) - 1)
        self._step += 1
        return lines[i]

    # ---- after the call ----------------------------------------------------
    def summarize(self, transcript, status):
        text = "\n".join(f"{'Bot' if w == 'bot' else 'Them'}: {t}" for w, t in transcript)
        if self.provider == "anthropic":
            resp = self._create(
                max_tokens=2500,
                output_config={"effort": "low"},
                messages=[{"role": "user", "content":
                    f"Call goal: {self.brief['goal']}\nCall status: {status}\n\nTranscript:\n{text}\n\n"
                    "In three short lines: 1) outcome (achieved / partial / not achieved), "
                    "2) the facts the other party confirmed, 3) any follow-up needed. Plain text."}],
            )
            return "".join(b.text for b in resp.content if b.type == "text").strip()
        if self.provider == "cloudflare":
            return self._cloudflare([("them", f"Call goal: {self.brief['goal']}\nCall status: {status}\n\nTranscript:\n{text}")],
                                system="In three short lines: 1) outcome (achieved / partial / not achieved), 2) the facts "
                                       "the other party confirmed, 3) any follow-up needed. Plain text.")
        if self.provider == "xai":
            return self._xai([("them", f"Summarize this call in three short lines (outcome, confirmed facts, follow-up):\n{text}")])
        return f"Status: {status}. {len(transcript)} turns; no model key, so no AI summary (fixed lines and voicemail only)."


def strip_marker(text):
    done = END_CALL in text
    return re.sub(re.escape(END_CALL), "", text).strip(), done
