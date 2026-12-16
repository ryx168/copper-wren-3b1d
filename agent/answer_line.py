"""Always-on answering line (owner 12-15: "setup a waiting call, answer by you" - anyone who calls; phone
notification + recording). Runs on nas1. Calls to the Twilio number are answered by the same assistant as the
outbound calls (agent/call.py, brief inbound/answer.json); when a call ends the owner gets an SMS with who called and
what they said, and the recording is kept ENCRYPTED (agent/recording.pub) under recordings/.

    python3 agent/answer_line.py            # needs /root/.secrets/twilio.env (KEY=value):
        TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_PHONE_NUMBER, OWNER_PHONE
    plus CF_AI_TOKEN / CF_ACCOUNT_ID (or another brain key) for the assistant.

A cloudflared quick tunnel gives the public URL; whenever it changes, the Twilio number's Voice URL is pointed at it.
"""
import json, os, re, subprocess, sys, threading, time, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
ENV = Path(os.environ.get("TWILIO_ENV", "/root/.secrets/twilio.env"))
for line in ENV.read_text().splitlines() if ENV.exists() else []:
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"'))
import call as C  # noqa: E402

PORT = int(os.environ.get("ANSWER_PORT", "8791"))
BRIEF = json.loads((HERE.parent / "inbound" / "answer.json").read_text(encoding="utf-8"))
BRIEF["record"] = True
DAILY_CAP = int(os.environ.get("ANSWER_DAILY_CAP", "20"))
MST = timezone(timedelta(hours=-7))
SID, TOKEN = os.environ.get("TWILIO_ACCOUNT_SID", ""), os.environ.get("TWILIO_AUTH_TOKEN", "")
NUMBER, OWNER = C.e164(os.environ.get("TWILIO_PHONE_NUMBER", "")), C.e164(os.environ.get("OWNER_PHONE", ""))
CALLS, LOCK, TODAY = {}, threading.Lock(), {"day": "", "n": 0}
LOG = Path("answer-line.log")


def note(msg):
    line = f"{datetime.now(MST):%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def masked(num):
    return ("***" + num[-4:]) if len(num) > 4 else (num or "unknown")


class Answer(C.Handler):
    def do_GET(self):
        if self.path == "/health":
            return self._reply(200, "ok", "text/plain")
        return self._reply(404, "not found", "text/plain")

    def do_POST(self):
        params = self._form()
        if not self._twilio_signed(params):
            return self._reply(403, "bad signature", "text/plain")
        path, sid = self.path.split("?")[0], params.get("CallSid", "")
        if path == "/voice":
            return self._reply(200, start_call(sid, params))
        call = CALLS.get(sid)
        if call is None:
            return self._reply(200, C.Call.twiml("<Hangup/>") if path == "/turn" else "")
        self.call = call
        if path == "/turn":
            return self._reply(200, call.next_turn(params.get("SpeechResult", "").strip()))
        if path == "/status":
            st = params.get("CallStatus", "")
            if st in C.TERMINAL and not call.ended.is_set():
                call.status = st
                call.duration = int(params.get("CallDuration") or 0)
                call.ended.set()
                threading.Thread(target=finish_call, args=(call,), daemon=True).start()
            return self._reply(200, "")
        return self._reply(404, "not found", "text/plain")


ALLOW_AREAS = [a.strip() for a in os.environ.get("ANSWER_ALLOW_AREAS", "604,778,236,800,833,844,855,866,877,888").split(",") if a.strip()]


def local_caller(frm):
    """Owner 12-15 「如果是長途，拒絕接電話」: answer only Lower Mainland numbers (+1 604/778/236) and toll-free callbacks from businesses (800/833/844/855/866/877/888). Anything else -
    other area codes, other countries, hidden numbers - is rejected before it is answered, so nobody is billed."""
    d = re.sub(r"\D", "", frm or "")
    return len(d) == 11 and d[0] == "1" and d[1:4] in ALLOW_AREAS


def start_call(sid, params):
    frm = params.get("From", "")
    if not local_caller(frm):
        note(f"call {sid} from {masked(frm)} rejected: not a local (604/778/236) number")
        return C.Call.twiml('<Reject reason="busy"/>')
    day = datetime.now(MST).strftime("%Y-%m-%d")
    with LOCK:
        if TODAY["day"] != day:
            TODAY.update(day=day, n=0)
        TODAY["n"] += 1
        over = TODAY["n"] > DAILY_CAP
    if over:
        note(f"call {sid} from {masked(frm)} refused: over the daily cap of {DAILY_CAP}")
        return C.Call.twiml('<Say language="cmn-CN" voice="Polly.Zhiyu-Neural">您好，Harry 现在不方便接听，请稍后再打。</Say><Hangup/>')
    call = C.Call(BRIEF, True)
    call.sid, call.answered, call.answered_by, call.outcome = sid, True, "human", "spoke_with_person"
    call.public_url, call.brief_id, call._tw, call.caller = Answer.public_url, "answer", (SID, TOKEN, NUMBER), frm
    CALLS[sid] = call
    note(f"call {sid} from {masked(frm)} answered")
    threading.Thread(target=record_and_limit, args=(call,), daemon=True).start()
    with call.lock:
        return call._first_line()


def record_and_limit(call):
    time.sleep(1.5)
    try:
        C.twilio("POST", f"/Calls/{call.sid}/Recordings.json", SID, TOKEN, {"RecordingChannels": "dual"})
    except Exception as e:
        note(f"call {call.sid}: recording not started ({type(e).__name__})")
    if not call.ended.wait(float(BRIEF.get("max_minutes", 8)) * 60):
        note(f"call {call.sid}: time limit, hanging up")
        C.hang_up(call)


def finish_call(call):
    started = datetime.fromtimestamp(call.started, MST)
    them = [t for w, t in call.transcript if w == "them"]
    note(f"call {call.sid} ended {call.status} {call.duration} s, {len(them)} things said")
    try:
        saved = C.save_recordings(call, f"answer-{started:%Y%m%d-%H%M}")
    except Exception as e:
        saved = []
        note(f"call {call.sid}: recording not saved ({type(e).__name__})")
    out = Path("calls"); out.mkdir(exist_ok=True)
    (out / f"answer-{started:%Y%m%d-%H%M%S}-{call.sid}.json").write_text(json.dumps(
        {"call_sid": call.sid, "from": call.caller, "started": started.isoformat(), "status": call.status,
         "seconds": call.duration, "transcript": call.transcript, "recordings": saved}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    said = "；".join(them) or "（沒有說話）"
    body = f"AI 接聽來電 {call.caller or '不明號碼'}，{started:%m-%d %H:%M}，{call.duration or 0} 秒。對方說：{said}"
    notify(call, started, said, body)
    CALLS.pop(call.sid, None)


NOTIFY_TO = os.environ.get("ANSWER_NOTIFY_TO", "harry@superesolutions.com")


def notify(call, started, said, body):
    """Owner 12-15 「not let Twilio send message to my phone, find a free way」: an email to his own mailbox on mail9,
    handed to mail9's local sendmail over ssh - no SMS cost. (ANSWER_NOTIFY=sms brings the paid SMS back.)"""
    if os.environ.get("ANSWER_NOTIFY") == "sms" and OWNER and NUMBER:
        try:
            C.twilio("POST", "/Messages.json", SID, TOKEN, {"From": NUMBER, "To": OWNER, "Body": body[:1400]})
            note(f"call {call.sid}: SMS sent to the owner")
        except Exception as e:
            note(f"call {call.sid}: SMS failed ({type(e).__name__})")
        return
    from email.message import EmailMessage
    from email.utils import formatdate, make_msgid
    m = EmailMessage()
    m["From"] = "AI 電話專線 <ai-line@superesolutions.com>"
    m["To"] = NOTIFY_TO
    m["Subject"] = f"AI 接聽來電 {call.caller or '不明號碼'} {started:%m-%d %H:%M}（{call.duration or 0} 秒）"
    m["Date"] = formatdate(localtime=True)
    m["Message-ID"] = make_msgid(domain="superesolutions.com")
    lines = [f"{'AI' if w == 'bot' else '對方'}：{t}" for w, t in call.transcript]
    m.set_content(f"來電號碼：{call.caller or '不明'}\n時間：{started:%Y-%m-%d %H:%M} MST\n長度：{call.duration or 0} 秒\n\n"
                  f"對方說：{said}\n\n完整對話：\n" + "\n".join(lines) +
                  "\n\n錄音已加密保存在 nas1 /root/call-line/recordings/（請 Claude 整理成錄音網頁）。\n")
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "mail9", "/usr/sbin/sendmail", "-t", "-oi"],
                           input=m.as_bytes(), capture_output=True, timeout=60)
        note(f"call {call.sid}: email to the owner {'sent' if r.returncode == 0 else 'FAILED rc=' + str(r.returncode)}")
    except Exception as e:
        note(f"call {call.sid}: email failed ({type(e).__name__})")


def tunnel():
    exe = os.environ.get("CLOUDFLARED", "cloudflared")
    p = subprocess.Popen([exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{PORT}"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    deadline = time.time() + 60
    seen = []
    for line in p.stdout:
        seen = (seen + [line.strip()[-160:]])[-4:]
        m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
        if m:
            threading.Thread(target=lambda: [None for _ in p.stdout], daemon=True).start()   # keep draining
            return p, m.group(0)
        if time.time() > deadline:
            break
    p.kill()
    raise RuntimeError("no tunnel URL; cloudflared said: " + " | ".join(seen))


def point_number(url):
    nums = C.twilio("GET", "/IncomingPhoneNumbers.json?PhoneNumber=" + urllib.parse.quote(NUMBER), SID, TOKEN)
    pn = (nums.get("incoming_phone_numbers") or [None])[0]
    if not pn:
        raise RuntimeError("the Twilio number was not found in this account")
    C.twilio("POST", f"/IncomingPhoneNumbers/{pn['sid']}.json", SID, TOKEN,
             {"VoiceUrl": url + "/voice", "VoiceMethod": "POST",
              "StatusCallback": url + "/status", "StatusCallbackMethod": "POST"})
    note(f"number {masked(NUMBER)} now answers at {url}")


def healthy(url):
    try:
        with urllib.request.urlopen(url + "/health", timeout=10) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    if not (SID and TOKEN and NUMBER):
        raise SystemExit(f"missing Twilio settings - put TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_PHONE_NUMBER "
                         f"and OWNER_PHONE in {ENV} (KEY=value, chmod 600)")
    Answer.auth_token = TOKEN
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Answer)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    note(f"answering line up on port {PORT}, brain {C.Call(BRIEF, False).brain.provider}")
    proc = url = None
    fails = 0
    while True:
        if proc is None or proc.poll() is not None or fails >= 3:
            if proc and proc.poll() is None:
                proc.kill()
            try:
                proc, url = tunnel()
                time.sleep(8)
                Answer.public_url = url
                point_number(url)
                fails = 0
            except Exception as e:
                note(f"tunnel/number setup failed: {e}")
                proc = None
                time.sleep(60)
                continue
        time.sleep(60)
        fails = 0 if healthy(url) else fails + 1
        if fails:
            note(f"health check through the tunnel failed ({fails})")


if __name__ == "__main__":
    main()
