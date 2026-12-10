"""Place one phone call from a GitHub Actions runner and write the transcript back.

    python agent/call.py calls/<id>.json            # dry run: a simulated counterpart, no Twilio
    python agent/call.py calls/<id>.json --live     # real call, needs the Twilio secrets

The runner hosts a tiny webhook server. In live mode a cloudflared quick tunnel
gives it a public https URL; Twilio dials the number and drives the conversation
turn by turn: <Gather input="speech"> hears the other party, the Brain writes the
next line, <Say> speaks it. Every turn is printed as it happens, so the Actions
log is the live transcript. When the call ends, calls/<id>/transcript.md and
result.json are written for the workflow to commit.
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).parent))
from brain import Brain, strip_marker  # noqa: E402
import router  # noqa: E402

PORT = int(os.environ.get("PORT", "8080"))

# A non-UTF-8 console (Windows cp1252) would make the first Chinese line raise
# inside a webhook thread and drop the connection mid-call. Never let that happen.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Twilio <Say> voices that fit each <Gather> speech language. Override with "voice" in the brief.
DEFAULT_VOICE = {
    "en-US": "Polly.Joanna-Neural", "en-GB": "Polly.Amy-Neural", "en-AU": "Polly.Olivia-Neural",
    "zh-CN": "Polly.Zhiyu-Neural", "zh-TW": "Google.cmn-TW-Standard-A", "zh-HK": "Google.yue-HK-Standard-A",
    "fr-CA": "Polly.Gabrielle-Neural", "fr-FR": "Polly.Lea-Neural", "es-US": "Polly.Lupe-Neural",
    "ja-JP": "Polly.Takumi-Neural", "ko-KR": "Polly.Seoyeon-Neural",
}
TERMINAL = ("completed", "busy", "no-answer", "failed", "canceled")


class Call:
    """One call's state, shared between the webhook threads and the main thread."""

    def __init__(self, brief, live):
        self.brief = brief
        self.live = live
        self.brain = Brain(brief)
        self.transcript = []          # [("bot"|"them", text)]
        self.started = time.time()
        self.ended = threading.Event()
        self.status = "pending"
        self.sid = None
        self.duration = None
        self.empty_turns = 0
        self.lock = threading.Lock()
        self.language = brief.get("language", "en-US")
        self.voice = brief.get("voice") or DEFAULT_VOICE.get(self.language, "Polly.Joanna-Neural")
        self.max_turns = int(brief.get("max_turns", 30))
        # who answered, and where we are: listen (first seconds) -> menu / vm-wait / talk -> done
        self.answered_by = ""
        self.phase = "listen"
        self.menu_steps = 0
        self.listen_rounds = 0
        self.reroutes = 0
        self.pressed_on_answer = None
        self.rules_done = set()
        self.vm_wait_started = None
        self.outcome = None
        self.keys = []                # digits pressed, in order
        self.max_menu_steps = int((brief.get("menu") or {}).get("max_steps", 4))
        self.hold_since = None
        self.script_i = 0             # no-AI script position (live call to a person with no model key)

    def log(self, who, text):
        stamp = f"{time.time() - self.started:6.1f}s"
        print(f"[{stamp}] {'BOT ' if who == 'bot' else 'THEM'}: {text}", flush=True)

    # --- TwiML -------------------------------------------------------------
    def say(self, text):
        return f'<Say voice="{self.voice}" language="{self.language}">{escape(text)}</Say>'

    def gather(self, inner):
        return (f'<Gather input="speech" action="/turn" method="POST" language="{self.language}" '
                f'speechTimeout="auto" actionOnEmptyResult="true">{inner}</Gather>')

    def listen(self, inner=""):
        """Hear what answered: a greeting, a phone menu or a voicemail greeting."""
        return (f'<Gather input="speech" action="/listen" method="POST" language="{self.language}" '
                f'timeout="6" speechTimeout="auto" actionOnEmptyResult="true">{inner}</Gather>')

    # --- the first seconds: who answered? --------------------------------------
    def opening(self):
        """brief["press_on_answer"] = {"digit": "1", "after_seconds": 6}: press a key by itself once the line answers
        (owner 12-10 for Costco: "press one"), then listen as usual."""
        with self.lock:
            p = self.brief.get("press_on_answer") or {}
            d = str(p.get("digit", "")).strip()
            if d and not self.keys:
                w = "w" * max(0, int(float(p.get("after_seconds", 6)) * 2))   # each w = 0.5 s
                self.keys.append(d)
                self.pressed_on_answer = d
                self.transcript.append(("bot", f"(pressed {d} on answer)"))
                self.log("bot", f"(pressed {d} on answer)")
                return self.twiml(f'<Play digits="{w}{d}"/>' + self.listen())
            return self.twiml(self.listen())

    def _key_rule(self, text):
        t = router._norm(text)
        for i, r in enumerate(self.brief.get("key_rules") or []):
            if i not in self.rules_done and r["when"].lower() in t:
                self.rules_done.add(i)
                k = str(r.get("keys", ""))
                if k:
                    self.keys.append(k)
                self.transcript.append(("them", text))
                self.log("them", text)
                if k:
                    self.transcript.append(("bot", f"(pressed {k})"))
                    self.log("bot", f"(pressed {k})")
                if r.get("then") == "hangup":
                    self.phase = "done"
                    self.outcome = r.get("outcome", "done")
                    return self.twiml("<Hangup/>")
                if r.get("then") == "voicemail":
                    return self._voicemail(r.get("outcome", "message_left"), wait=False)
                self.phase = "listen"
                if self.outcome == "spoke_with_person":
                    self.outcome = None
                return self.twiml(f'<Play digits="w{k}"/>' + self.listen())
        return None

    def heard_answer(self, text):
        with self.lock:
            if text:
                kr = self._key_rule(text)
                if kr:
                    return kr
                self.transcript.append(("them", text))
                self.log("them", text)
            # Twilio's AMD judges only the first greeting; after a menu or a queue its verdict is stale
            amd = "" if (self.menu_steps or self.hold_since) else self.answered_by
            kind = router.classify(text, amd)
            print(f"[route] heard as {kind} (amd {self.answered_by or '-'}, menu steps {self.menu_steps}, rounds {self.listen_rounds})", flush=True)
            if self.menu_steps + self.listen_rounds >= self.max_menu_steps + 4:
                return self._voicemail("menu_fallback_voicemail", wait=False)
            if kind == "voicemail":
                self.phase = "vm-wait"
                self.vm_wait_started = time.time()
                return self.twiml('<Pause length="1"/><Redirect method="POST">/vmwait</Redirect>')
            if kind == "hold":
                self.hold_since = self.hold_since or time.time()
                if time.time() - self.hold_since > int(self.brief.get("max_hold_seconds", 150)):
                    return self._voicemail("hold_timeout_message", wait=False)
                return self.twiml(self.listen())   # a queue: keep listening, do not count as a menu step
            if kind == "menu":
                if self.menu_steps >= self.max_menu_steps:
                    return self._voicemail("menu_fallback_voicemail", wait=False)
                d = router.pick_digit(text, self.brief)
                if d and d == self.pressed_on_answer and self.menu_steps == 0 and "english" in text.lower():
                    self.pressed_on_answer = None      # already pressed the language key on answer; wait for the next menu
                    self.listen_rounds += 1
                    return self.twiml(self.listen())
                if d:
                    self.menu_steps += 1
                    self.keys.append(d)
                    self.transcript.append(("bot", f"(pressed {d})"))
                    self.log("bot", f"(pressed {d})")
                    return self.twiml(f'<Play digits="w{d}"/>' + self.listen())
                self.listen_rounds += 1       # no matching option: many menus go to an operator on no input
                return self.twiml(self.listen())
            if kind == "human":
                self.phase = "talk"
                return self._first_line()
            if self.hold_since:               # hold music / silence in a queue: keep waiting, never talk into the queue
                if time.time() - self.hold_since > int(self.brief.get("max_hold_seconds", 150)):
                    return self._voicemail("hold_timeout_message", wait=False)
                return self.twiml(self.listen())
            self.listen_rounds += 1
            if self.listen_rounds >= int(self.brief.get("max_listen_rounds", 5)):
                if self.answered_by.startswith("machine"):
                    return self._voicemail("voicemail_left", wait=False)
                self.phase = "talk"
                return self._first_line()
            return self.twiml(self.listen())

    def vm_wait(self):
        """Wait for the beep (Twilio's AMD says machine_end_*), at most 25 s, then leave the message."""
        with self.lock:
            waited = time.time() - (self.vm_wait_started or time.time())
            if self.answered_by.startswith("machine_end") or self.answered_by == "unknown" or waited >= 25:
                return self._voicemail("voicemail_left", wait=False)
            return self.twiml('<Pause length="1"/><Redirect method="POST">/vmwait</Redirect>')

    def _voicemail(self, outcome, wait):
        msg = self.brief.get("voicemail_message") or (
            f"Hello, this is an automated message on behalf of {self.brief['on_behalf_of']}. {self.brief['goal']}")
        self.phase = "done"
        self.outcome = outcome
        times = max(1, int(self.brief.get("voicemail_times", 2)))
        self.transcript.append(("bot", f"(voicemail, said {times}x) {msg}"))
        self.log("bot", f"(voicemail x{times}) {msg}")
        return self.twiml("".join('<Pause length="2"/>' + self.say(msg) for _ in range(times)) + "<Hangup/>")

    def _first_line(self):
        if self.outcome is None:
            self.outcome = "spoke_with_person"
        line, done = strip_marker(self._think())
        return self._speak(line, done)

    @staticmethod
    def twiml(body):
        return '<?xml version="1.0" encoding="UTF-8"?><Response>' + body + "</Response>"

    def _speak(self, line, done):
        self.transcript.append(("bot", line))
        self.log("bot", line)
        if done:
            return self.twiml(self.say(line) + "<Hangup/>")
        return self.twiml(self.gather(self.say(line)))

    def first_turn(self):
        with self.lock:
            line, done = strip_marker(self._think())
            return self._speak(line, done)

    def _think(self):
        script = self.brief.get("no_ai_script")
        if self.brain.provider == "scripted" and script:
            line = script[min(self.script_i, len(script) - 1)]
            self.script_i += 1
            return line + (" <END_CALL>" if self.script_i >= len(script) else "")
        try:
            return self.brain.reply(self.transcript)
        except Exception as e:  # a model error must not strand a live call
            print(f"brain error: {e}", flush=True)
            return self.brief.get("goodbye", "I am sorry, something went wrong on my side. I will call back. Goodbye.") + " <END_CALL>"

    def next_turn(self, heard):
        if heard:
            with self.lock:
                kr = self._key_rule(heard)
            if kr:
                return kr
        # A menu, queue or mailbox greeting can start after we began talking (we took a recording for a person):
        # go back to the menu/voicemail path instead of reading the script over it.
        if heard and self.reroutes < 3:
            k = router.classify(heard, "")
            strong_vm = any(c in router._norm(heard) for c in ("after the tone", "after the beep", "leave a message",
                                                               "leave your message", "record your message", "mailbox"))
            if k in ("menu", "hold") or (k == "voicemail" and strong_vm):
                self.reroutes += 1
                if self.outcome == "spoke_with_person":
                    self.outcome = None
                print(f"[route] mid-call {k}: back to listening", flush=True)
                return self.heard_answer(heard)
        with self.lock:
            if not heard:
                self.empty_turns += 1
                if self.empty_turns >= 3:
                    return self._speak(self.brief.get("goodbye", "I could not hear you. I will try again later, goodbye."), True)
                return self._speak(self.brief.get("reprompt", "Sorry, I did not catch that. Could you say it again?"), False)
            self.empty_turns = 0
            self.transcript.append(("them", heard))
            self.log("them", heard)
            bot_turns = sum(1 for w, _ in self.transcript if w == "bot")
            line, done = strip_marker(self._think())
            if bot_turns + 1 >= self.max_turns and not done:
                line += " " + self.brief.get("goodbye", "I have taken enough of your time, thank you and goodbye.")
                done = True
            return self._speak(line, done)


# --- webhook server ---------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    call: Call = None
    public_url: str = ""
    auth_token: str = ""

    def log_message(self, *a):  # keep the Actions log to the transcript
        pass

    def _form(self):
        n = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(n).decode() if n else ""
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

    def _twilio_signed(self, params):
        """Twilio signs every webhook: base64(HMAC-SHA1(token, url + sorted k+v)).

        The tunnel URL is public, so without this anyone who found it could
        inject turns into a live call. In a dry run there is no token and the
        simulator posts straight to localhost.
        """
        if not self.auth_token:
            return True
        url = self.public_url + self.path
        payload = url + "".join(k + params[k] for k in sorted(params))
        want = base64.b64encode(hmac.new(self.auth_token.encode(), payload.encode(), hashlib.sha1).digest()).decode()
        got = self.headers.get("X-Twilio-Signature", "")
        return hmac.compare_digest(want, got)

    def _reply(self, code, body, ctype="text/xml"):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            return self._reply(200, "ok", "text/plain")
        self._reply(404, "not found", "text/plain")

    def do_POST(self):
        params = self._form()
        if not self._twilio_signed(params):
            return self._reply(403, "bad signature", "text/plain")
        path = self.path.split("?")[0]
        if path == "/voice":
            return self._reply(200, self.call.opening())
        if path == "/listen":
            return self._reply(200, self.call.heard_answer(params.get("SpeechResult", "").strip()))
        if path == "/vmwait":
            return self._reply(200, self.call.vm_wait())
        if path == "/amd":
            self.call.answered_by = params.get("AnsweredBy", "")
            print(f"[amd] answered by {self.call.answered_by} after {params.get('MachineDetectionDuration', '?')} ms", flush=True)
            return self._reply(200, "")
        if path == "/turn":
            return self._reply(200, self.call.next_turn(params.get("SpeechResult", "").strip()))
        if path == "/status":
            st = params.get("CallStatus", "")
            print(f"[status] {st}", flush=True)
            if st in TERMINAL:
                self.call.status = st
                if params.get("CallDuration"):
                    self.call.duration = int(params["CallDuration"])
                self.call.ended.set()
            return self._reply(200, "")
        self._reply(404, "not found", "text/plain")


def serve(call):
    Handler.call = call
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# --- cloudflared quick tunnel ---------------------------------------------
def _tunnel_once(protocol):
    proc = subprocess.Popen(
        ["cloudflared", "tunnel", "--url", f"http://localhost:{PORT}", "--no-autoupdate", "--protocol", protocol],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    url = None
    deadline = time.time() + 60
    while time.time() < deadline and url is None:
        line = proc.stdout.readline()
        if not line:
            break
        m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
        if m:
            url = m.group(0)
    if not url:
        proc.kill()
        print(f"[tunnel] {protocol}: no trycloudflare.com URL within 60 s", flush=True)
        return None, None
    # keep draining its output so the process never blocks on a full pipe
    threading.Thread(target=lambda: [None for _ in iter(proc.stdout.readline, "")], daemon=True).start()
    # the edge needs a few seconds before the hostname resolves everywhere
    for _ in range(45):
        try:
            with urllib.request.urlopen(url + "/health", timeout=5) as r:
                if r.status == 200:
                    return proc, url
        except Exception:
            pass
        time.sleep(2)
    proc.kill()
    print(f"[tunnel] {protocol}: {url} never answered /health", flush=True)
    return None, None


def open_tunnel():
    # 12-10: two quick tunnels in a row failed on Actions (no URL / no /health); http2 is steadier there than QUIC.
    # Nothing is dialled until a tunnel answers, so trying again here never makes a second call.
    for protocol in ("http2", "http2", "quic"):
        proc, url = _tunnel_once(protocol)
        if url:
            print(f"[tunnel] up via {protocol}", flush=True)
            return proc, url
    raise SystemExit("no cloudflared quick tunnel came up after 3 tries")


# --- Twilio REST -------------------------------------------------------------
def twilio(method, path, sid, token, data=None):
    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}{path}"
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{sid}:{token}".encode()).decode())
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def live_call(call, public_url):
    sid, token, frm = (os.environ.get(k, "") for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_PHONE_NUMBER"))
    if not (sid and token and frm):
        raise SystemExit("live mode needs TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_PHONE_NUMBER")
    if frm.isdigit():        # stored without the plus sign; Twilio wants E.164
        frm = "+" + frm
    limit = int(float(call.brief.get("max_minutes", 5)) * 60)
    res = twilio("POST", "/Calls.json", sid, token, {
        "To": call.brief["to"], "From": call.brief.get("from", frm),
        "Url": public_url + "/voice", "Method": "POST",
        "StatusCallback": public_url + "/status", "StatusCallbackMethod": "POST",
        "StatusCallbackEvent": "completed",
        "Timeout": str(int(call.brief.get("ring_seconds", 30))),
        "TimeLimit": str(limit),
        # answering machine detection runs alongside the call; /amd hears the verdict,
        # DetectMessageEnd waits for the end of a voicemail greeting (the beep)
        "MachineDetection": "DetectMessageEnd", "AsyncAmd": "true",
        "AsyncAmdStatusCallback": public_url + "/amd", "AsyncAmdStatusCallbackMethod": "POST",
        "MachineDetectionTimeout": "30",
    })
    call.sid = res["sid"]
    print(f"[twilio] call {call.sid} -> {call.brief['to']} (status {res['status']})", flush=True)
    # the status callback normally ends the wait; polling covers a lost webhook
    deadline = time.time() + limit + 120
    while not call.ended.wait(5) and time.time() < deadline:
        info = twilio("GET", f"/Calls/{call.sid}.json", sid, token)
        if info["status"] in TERMINAL:
            call.status = info["status"]
            call.duration = int(info.get("duration") or 0)
            call.answered_by = call.answered_by or (info.get("answered_by") or "")
            call.ended.set()
    if not call.ended.is_set():
        call.status = "timeout"
        try:
            twilio("POST", f"/Calls/{call.sid}.json", sid, token, {"Status": "completed"})
        except Exception as e:
            print(f"hangup failed: {e}", flush=True)


# --- dry run: a simulated counterpart drives the same webhooks ------------------
DEFAULT_SCENARIO = {"name": "person", "amd": "human", "answer": ["Hello, how can I help you?"],
                    "script": ["Sure, let me check. Yes, that works.", "That's right.", "You're welcome, goodbye."]}


def simulate(call, sc):
    """Play one scenario against the real webhook code. Nothing is dialled.

    sc = {"name", "amd": what Twilio's AMD would report ("human", "machine_end_beep", ...),
          "answer": [what is heard at each /listen step: greeting, menu prompts, voicemail greeting],
          "script": [what a person says on each /turn]}
    """
    answers, script = list(sc.get("answer") or []), list(sc.get("script") or [])
    base = f"http://127.0.0.1:{PORT}"

    def post(path, form):
        req = urllib.request.Request(base + path, data=urllib.parse.urlencode(form).encode(), method="POST")
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read().decode()

    xml = post("/voice", {"CallSid": "SIMULATED", "CallStatus": "in-progress"})
    amd_sent = False
    for _ in range(80):
        root = ET.fromstring(xml)
        if root.find("Hangup") is not None:
            call.status = "completed"
            break
        g = root.find("Gather")
        red = root.find("Redirect")
        if g is not None and g.get("action") == "/listen":
            heard = answers.pop(0) if answers else ""
            if not amd_sent and sc.get("amd"):        # AMD's verdict lands while the greeting plays
                post("/amd", {"CallSid": "SIMULATED", "AnsweredBy": sc["amd"], "MachineDetectionDuration": "3100"})
                amd_sent = True
            xml = post("/listen", {"CallSid": "SIMULATED", "SpeechResult": heard, "Confidence": "0.9"})
        elif g is not None:
            heard = script.pop(0) if script else "Okay, thank you, bye."
            xml = post("/turn", {"CallSid": "SIMULATED", "SpeechResult": heard, "Confidence": "0.9"})
        elif red is not None:
            time.sleep(0.05)
            if call.vm_wait_started:                      # pretend the beep came after a few redirects
                call.vm_wait_started -= 6
            xml = post(red.text, {"CallSid": "SIMULATED"})
        else:
            call.status = "simulator-ended"
            break
    else:
        call.status = "simulator-loop"
    if not call.answered_by:
        call.answered_by = sc.get("amd", "")
    call.duration = int(time.time() - call.started)
    call.ended.set()


# --- output -----------------------------------------------------------------------
def outcome_of(call):
    if call.status in ("busy", "no-answer", "failed", "canceled", "timeout"):
        return call.status.replace("-", "_")
    return call.outcome or ("spoke_with_person" if any(w == "them" for w, _ in call.transcript) else "no_conversation")


def call_record(call, label):
    try:
        summary = call.brain.summarize(call.transcript, call.status)
    except Exception as e:
        summary = f"(summary failed: {e})"
    them = [t for w, t in call.transcript if w == "them"]
    return {
        "scenario": label, "status": call.status, "answered_by": call.answered_by or None,
        "duration_s": call.duration, "call_sid": call.sid, "outcome": outcome_of(call),
        "keys_pressed": call.keys, "facts_heard": router.extract(them),
        "summary": summary,
        "follow_ups": (["Check the transcript for names and numbers they gave; watch the call-back email for the documents"]
                       if outcome_of(call) == "spoke_with_person" else
                       [f"Watch {call.brief['callback'].get('email', '')} and {call.brief['callback'].get('phone', '')} for a reply"]
                       if call.brief.get("callback") else []),
        "transcript": [{"who": w, "text": t} for w, t in call.transcript],
    }


def write_outputs(runs, brief_path, live):
    """runs = [(label, call)]. One transcript.md + result.json per brief (all dry-run scenarios together)."""
    out = brief_path.parent / brief_path.stem
    out.mkdir(parents=True, exist_ok=True)
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    first = runs[0][1]
    recs = [call_record(c, label) for label, c in runs]
    md = [f"# Call: {brief_path.stem}", "",
          f"- **To:** {first.brief.get('to_name', '')} {first.brief['to'] if live else '(dry run, no number dialled)'}",
          f"- **Goal:** {first.brief['goal']}",
          f"- **When:** {when}",
          f"- **Mode:** {'live' if live else 'dry run'} · brain: {first.brain.provider}/{first.brain.model}", ""]
    for (label, c), r in zip(runs, recs):
        md += [f"## {'Call' if live else 'Scenario: ' + label}", "",
               f"- **Status:** {r['status']}" + (f", {r['duration_s']}s" if r['duration_s'] is not None else ""),
               f"- **Answered by:** {r['answered_by'] or '-'} · **Outcome:** {r['outcome']}"
               + (f" · **Keys:** {' '.join(r['keys_pressed'])}" if r['keys_pressed'] else ""),
               f"- **Call SID:** {r['call_sid'] or '-'}", "", r["summary"], ""]
        fh = r["facts_heard"]
        if any(fh.values()):
            md += [f"Heard: emails {fh['emails']} · phones {fh['phones']} · dates {fh['dates']}", ""]
        md += [f"**{'Bot' if w == 'bot' else 'Them'}:** {t}  " for w, t in c.transcript] + [""]
    (out / "transcript.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    result = {"id": brief_path.stem, "live": live, "finished_at": when,
              "provider": first.brain.provider, "model": first.brain.model}
    result.update(recs[0] if live else {"scenarios": recs})
    (out / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nwrote {out / 'transcript.md'} and result.json", flush=True)
    step = os.environ.get("GITHUB_STEP_SUMMARY")
    if step:
        with open(step, "a", encoding="utf-8") as f:
            f.write("\n".join(md) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("brief")
    ap.add_argument("--live", action="store_true", help="really dial the number (needs Twilio secrets)")
    a = ap.parse_args()
    brief_path = Path(a.brief)
    brief = json.loads(brief_path.read_text(encoding="utf-8"))
    for k in ("to", "goal", "on_behalf_of"):
        if k not in brief:
            raise SystemExit(f"brief is missing '{k}'")
    live = a.live and bool(brief.get("live"))
    if a.live and not brief.get("live"):
        print('--live given but the brief has no "live": true; running a dry run instead', flush=True)

    runs = []
    if live:
        call = Call(brief, True)
        print(f"mode: LIVE · brain: {call.brain.provider}/{call.brain.model} · language {call.language} · voice {call.voice}", flush=True)
        srv = serve(call)
        tunnel, public_url = open_tunnel()
        Handler.public_url = public_url
        Handler.auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "")
        print(f"[tunnel] {public_url}", flush=True)
        try:
            live_call(call, public_url)
        finally:
            tunnel.kill()
        srv.shutdown()
        runs.append(("live", call))
    else:
        sim = brief.get("simulate", {})
        scenarios = sim.get("scenarios") or [dict(DEFAULT_SCENARIO, script=sim.get("script") or DEFAULT_SCENARIO["script"])]
        srv = None
        for sc in scenarios:
            call = Call(brief, False)
            print(f"\n=== dry run: {sc.get('name', '?')} · brain: {call.brain.provider}/{call.brain.model} ===", flush=True)
            if srv is None:
                srv = serve(call)
            Handler.call = call
            simulate(call, sc)
            runs.append((sc.get("name", "scenario"), call))
        srv.shutdown()
    write_outputs(runs, brief_path, live)
    print("done: " + ", ".join(f"{l}={outcome_of(c)}" for l, c in runs), flush=True)


if __name__ == "__main__":
    main()
