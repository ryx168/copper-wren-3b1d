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


# --- live monitor (owner 12-14: "我可以在旁邊監聽整個過程嗎" -> "可以改，直接做監聽") ---------------------------------
# Twilio forks the call audio to /stream/<random> (<Start><Stream>); every listener on /listen?k=<token> gets the same
# frames and the transcript lines as they happen. Listen only: nothing a listener sends reaches the call.
# The repo and its logs are public, so the brief holds only sha256(token) ("monitor_sha256"); the token itself never
# appears here. Stdlib only - a minimal RFC 6455 server on the same port the tunnel already exposes.
import queue
import secrets
import struct

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def e164(num):
    """Phone number -> E.164. 10 digits = North America (+1); 11 digits starting with 1 likewise. Until 12-15 a bare
    10-digit number only got a "+" in front, which turns 778-xxx-xxxx into +7 78x... - a number in Kazakhstan."""
    n = str(num or "").strip()
    d = re.sub(r"\D", "", n)
    if n.startswith("+"):
        return "+" + d
    if len(d) == 10:
        return "+1" + d
    if len(d) == 11 and d.startswith("1"):
        return "+" + d
    return "+" + d if d else ""


def secret_to(spec, key):
    """brief "to": "enc:<hex>" - the number is encrypted with the monitor key, so this public repo never holds it
    in clear; the runner learns it only when the owner's monitor page connects with that key."""
    raw = bytes.fromhex(spec[4:])
    stream = b""
    i = 0
    while len(stream) < len(raw):
        stream += hashlib.sha256(f"call-to:{key}:{i}".encode()).digest()
        i += 1
    return bytes(a ^ b for a, b in zip(raw, stream)).decode("utf-8", "replace")


def media_xor(data, key):
    """brief media "*.enc": the owner's own copies of recordings that must not sit readable in this public repo
    (12-15: 「我們是自己放」). Same idea as secret_to: decrypted only after the monitor page connects with its key."""
    out = bytearray(len(data))
    for i in range(0, len(data), 32):
        blk = hashlib.sha256(f"call-media:{key}:{i // 32}".encode()).digest()
        for j, b in enumerate(data[i:i + 32]):
            out[i + j] = b ^ blk[j]
    return bytes(out)


class Monitor:
    stream_path = "/stream/" + secrets.token_urlsafe(18)
    listeners = []
    lock = threading.Lock()
    connected = threading.Event()
    frames = 0
    key = ""


class Talk:
    """Owner 12-15 "轉接電話失敗, 看來需要 mic to answer": take over by speaking through the monitor page's microphone.
    The call's TwiML becomes <Connect><Stream> to /talk/<random>: Twilio sends the other side's audio there and plays
    whatever we send back - the owner's microphone, relayed from /listen."""
    path = "/talk/" + secrets.token_urlsafe(18)
    lock = threading.Lock()
    wfile = None
    sid = ""
    sent = 0


def ws_handshake(h):
    key = h.headers.get("Sec-WebSocket-Key", "")
    if "websocket" not in h.headers.get("Upgrade", "").lower() or not key:
        return False
    acc = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
    h.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Accept: {acc}\r\n\r\n").encode())
    h.wfile.flush()
    h.close_connection = True
    return True


def ws_frame(payload, opcode=1):
    n = len(payload)
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack(">H", n)
    else:
        head += bytes([127]) + struct.pack(">Q", n)
    return head + payload


def ws_read(rfile):
    """One frame from a client -> (opcode, payload), or None when the socket is gone."""
    try:
        b = rfile.read(2)
        if len(b) < 2:
            return None
        op, n = b[0] & 0x0F, b[1] & 0x7F
        masked = b[1] & 0x80
        if n == 126:
            n = struct.unpack(">H", rfile.read(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", rfile.read(8))[0]
        if n > 1 << 20:
            return None
        mask = rfile.read(4) if masked else b""
        data = rfile.read(n) if n else b""
        if len(data) < n:
            return None
        if masked:
            data = bytes(c ^ mask[i & 3] for i, c in enumerate(data))
        return op, data
    except (OSError, ValueError, struct.error):
        return None


def mon_send(obj):
    """Never blocks: each listener has its own queue and writer thread (nas-176 review 12-14 - a stalled phone
    browser must not be able to hold up /turn or the audio stream). A full queue drops frames for that listener."""
    if not Monitor.listeners:
        return
    frame = ws_frame(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode())
    for q in list(Monitor.listeners):
        try:
            q.put_nowait(frame)
        except queue.Full:
            pass


def mon_writer(q, wfile):
    while True:
        frame = q.get()
        if frame is None:
            return
        try:
            wfile.write(frame)
            wfile.flush()
        except (OSError, ValueError):
            return


MONITOR_PAGE = """<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>通話監聽</title><style>body{font:17px/1.5 system-ui,sans-serif;margin:0;padding:18px;background:#111;color:#eee}
button{font-size:22px;padding:16px 26px;border:0;border-radius:12px;background:#2e7d32;color:#fff;width:100%}
#st{margin:14px 0;padding:10px;border-radius:8px;background:#222}#log div{padding:6px 0;border-bottom:1px solid #333}
.b{color:#8ab4f8}.t{color:#ffd54f}small{color:#999}</style>
<h2>通話監聽（對方聽不到你，除非你按接手）</h2><button id="ts" style="background:#1565c0;font-size:19px">測試麥克風和喇叭（錄 3 秒再播給你聽）</button><div id="lv" style="height:12px;margin:8px 0 14px;background:#333;border-radius:6px;overflow:hidden"><div id="lvb" style="height:100%;width:0;background:#66bb6a"></div></div><button id="go">開始撥號</button><button id="mc" style="display:none;margin-top:12px;background:#c62828">我來接手（用這個網頁的麥克風講）</button><button id="hu" style="display:none;margin-top:12px;background:#424242;border:2px solid #ef5350">掛斷電話（隨時可按）</button><button id="tk" style="display:none;margin-top:12px;background:#6d4c41;font-size:17px">改用我的手機接手（撥我的手機）</button><div style="color:#999;font-size:14px;margin-top:6px">用麥克風接手時請戴耳機，避免回音。</div><div id="inf" style="margin:14px 0;padding:10px;border-radius:8px;background:#1b2a3a;font-size:19px">正在讀取要撥打的號碼…</div><div id="st">先按藍色按鈕測試麥克風和喇叭（可略過），再按綠色的「開始撥號」。按了電話才會撥出。</div><div id="log"></div>
<script>
const st=document.getElementById('st'),lg=document.getElementById('log'),tk=document.getElementById('tk'),mc=document.getElementById('mc'),hu=document.getElementById('hu');let ctx,next={},n=0,mute=0,ws,talking=0,micbuf=[],cap=null;
function lin2mu(f){let x=Math.max(-1,Math.min(1,f))*32767|0;const sg=x<0?128:0;if(x<0)x=-x;x=Math.min(x,32635)+132;let e=7;for(let m=0x4000;(x&m)==0&&e>0;m>>=1)e--;return ~(sg|(e<<4)|((x>>(e+3))&15))&255}
let micStream=null,micOn=0;
function ac(){if(!ctx)ctx=new (window.AudioContext||window.webkitAudioContext)();ctx.resume();return ctx}
function getMic(){return micStream?Promise.resolve(micStream):navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true,noiseSuppression:true,autoGainControl:true}}).then(s=>micStream=s)}
document.getElementById('ts').onclick=function(){const b=this;b.disabled=true;ac();st.textContent='請允許使用麥克風，然後對著它說幾句話（3 秒）…';
 getMic().then(s=>{const src=ctx.createMediaStreamSource(s),pr=ctx.createScriptProcessor(2048,1,1),rec=[],lvb=document.getElementById('lvb');let t0=ctx.currentTime;
  st.textContent='錄音中，請說話…（綠色條會跟著你的聲音動）';
  pr.onaudioprocess=e=>{const d=e.inputBuffer.getChannelData(0);let pk=0;for(let i=0;i<d.length;i++)pk=Math.max(pk,Math.abs(d[i]));lvb.style.width=Math.min(100,pk*220)+'%';
   if(ctx.currentTime-t0<3){rec.push(new Float32Array(d))}else if(pr.onaudioprocess){pr.onaudioprocess=null;src.disconnect();pr.disconnect();lvb.style.width='0';
    const len=rec.reduce((a,x)=>a+x.length,0),buf=ctx.createBuffer(1,len,ctx.sampleRate),o=buf.getChannelData(0);let k=0;for(const x of rec){o.set(x,k);k+=x.length}
    let pk2=0;for(let i=0;i<len;i++)pk2=Math.max(pk2,Math.abs(o[i]));
    st.textContent=pk2<0.02?'幾乎沒錄到聲音：請檢查麥克風有沒有選對、有沒有靜音。正在播放錄音…':'正在播放剛才的錄音。聽得到就代表喇叭／耳機正常。';
    const p=ctx.createBufferSource();p.buffer=buf;p.connect(ctx.destination);p.onended=()=>{b.disabled=false;st.textContent=(pk2<0.02?'麥克風好像沒聲音。':'麥克風和喇叭都正常。')+'準備好就按綠色的「開始撥號」。'};p.start()}};
  src.connect(pr);pr.connect(ctx.destination)})
 .catch(()=>{b.disabled=false;st.textContent='開不了麥克風（沒有允許，或這個瀏覽器不支援）。仍然可以按「開始撥號」只聽不講。'})};
function startMic(){if(micOn)return Promise.resolve();return getMic().then(s=>{micOn=1;
 const src=ctx.createMediaStreamSource(s),pr=ctx.createScriptProcessor(2048,1,1),r=ctx.sampleRate/8000;let acc=0,cnt=0,pos=0;
 pr.onaudioprocess=e=>{if(!talking||!ws||ws.readyState!=1)return;const d=e.inputBuffer.getChannelData(0);
  for(let i=0;i<d.length;i++){acc+=d[i];cnt++;pos++;if(pos>=r){pos-=r;micbuf.push(lin2mu(acc/cnt));acc=0;cnt=0}}
  if(micbuf.length>=160){let b='';for(const v of micbuf)b+=String.fromCharCode(v);micbuf=[];ws.send(JSON.stringify({mic:btoa(b)}))}};
 src.connect(pr);pr.connect(ctx.destination)})}
const MU=new Float32Array(256);for(let i=0;i<256;i++){let u=~i&255,s=u&128,e=(u>>4)&7,m=u&15,v=((m<<3)+132<<e)-132;MU[i]=(s?-v:v)/32768}
function play(t,b64){const r=atob(b64),buf=ctx.createBuffer(1,r.length,8000),d=buf.getChannelData(0);
 for(let i=0;i<r.length;i++)d[i]=MU[r.charCodeAt(i)];const src=ctx.createBufferSource();src.buffer=buf;src.connect(ctx.destination);
 const now=ctx.currentTime;if(!next[t]||next[t]<now+0.05)next[t]=now+0.25;src.start(next[t]);next[t]+=buf.duration}
fetch('/info?k='+encodeURIComponent(location.hash.replace(/^#k=/,''))).then(r=>r.ok?r.json():Promise.reject()).then(j=>{
 const f=x=>{x=String(x||'');const m=x.replace(/\D/g,'').match(/^1?(\d{3})(\d{3})(\d{4})$/);return m?m[1]+'-'+m[2]+'-'+m[3]:x};
 document.getElementById('inf').innerHTML='';const a=(t,v)=>{const d=document.createElement('div');d.textContent=t+v;document.getElementById('inf').appendChild(d)};
 a('準備撥給：',j.name||'');a('對方號碼：',f(j.to));a('對方會看到的來電號碼：',f(j.from));if(j.takeover)a('接手：','已啟用（會撥您的手機）');
 if(j.open_until)a('頁面開放到：',new Date(j.open_until*1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'})+'（之前按按鈕都可以）')
}).catch(()=>{document.getElementById('inf').textContent='讀不到撥號資料（連結的金鑰不對，或通話工作還沒啟動）。'});
let rb=null;function ring(on){if(!on){if(rb){rb.forEach(o=>{try{o.stop()}catch(e){}});rb=null}return}if(rb)return;
 const g=ctx.createGain();g.gain.value=0;g.connect(ctx.destination);rb=[440,480].map(f=>{const o=ctx.createOscillator();o.frequency.value=f;o.connect(g);o.start();return o});
 const t=ctx.currentTime;for(let i=0;i<20;i++){g.gain.setValueAtTime(0.08,t+i*6);g.gain.setValueAtTime(0,t+i*6+2)}}
document.getElementById('go').onclick=function(){this.disabled=true;this.textContent='撥號中…';document.getElementById('ts').disabled=true;
 ac();ring(1);
 const k=location.hash.replace(/^#k=/,'');ws=new WebSocket((location.protocol=='https:'?'wss://':'ws://')+location.host+'/listen?k='+encodeURIComponent(k));
 ws.onopen=()=>{hu.style.display='block';st.textContent='已連線。正在撥號，對方電話響鈴中…（對方接起來後才會出現接手按鈕）'};
 ws.onclose=()=>{ring(0);st.textContent='連線已結束（通話結束或連結失效）。聲音片段共 '+n+' 個。'};
 ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.cap=='takeover'){cap=m}
  if(m.answered===1&&cap&&!talking&&!mute){if(cap.phone)tk.style.display='block';mc.style.display='block'}
  if(m.taken===1){mute=1;tk.style.display='none';mc.style.display='none'}
  if(m.taken===2){talking=1;next={};tk.style.display='none';mc.style.display='none'}
  if(m.taken===0){mute=0;talking=0;tk.disabled=false;mc.disabled=false;tk.style.display='block';mc.style.display='block'}
  if(m.p){n++;if(n==1){ring(0);document.getElementById('go').textContent='通話中';st.textContent='通話中，正在播放聲音…'}if(!mute)play(m.t,m.p)}
  else if(m.log){const d=document.createElement('div');d.className=m.who=='bot'?'b':'t';d.textContent=(m.who=='bot'?'我方：':'對方（機器轉文字，可能不準）：')+m.log;lg.appendChild(d);scrollTo(0,document.body.scrollHeight)}
  else if(m.status){st.textContent=m.status}}};
mc.onclick=function(){if(!ws||ws.readyState!=1)return;mc.disabled=true;st.textContent='正在開啟麥克風…（瀏覽器會問是否允許，請按允許）';
 startMic().then(()=>{st.textContent='麥克風已開啟，正在接手…';ws.send(JSON.stringify({cmd:'talk'}))})
 .catch(()=>{mc.disabled=false;st.textContent='開不了麥克風（沒有允許，或這個瀏覽器不支援）。AI 繼續通話；也可以改用手機接手。'})};
hu.onclick=function(){if(ws&&ws.readyState==1&&confirm('要掛斷電話嗎？')){ws.send(JSON.stringify({cmd:'hangup'}));hu.disabled=true;ring(0);st.textContent='正在掛斷…'}};
tk.onclick=function(){if(!ws||ws.readyState!=1)return;if(!confirm('要接手嗎？AI 會停止，系統會撥您的手機，接起來就是您和對方直接講。'))return;
 tk.disabled=true;st.textContent='正在接手…';ws.send(JSON.stringify({cmd:'takeover'}))};
</script></html>"""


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
        mon_send({"log": text, "who": who})

    # --- TwiML -------------------------------------------------------------
    def say(self, text):
        return f'<Say voice="{self.voice}" language="{self.language}">{escape(text)}</Say>'

    def gather(self, inner):
        wait = self.brief.get("turn_timeout")       # 12-14: seconds of silence to sit through before the turn counts as empty
        t = f'timeout="{int(wait)}" ' if wait else ""
        # owner 12-15 「要等她說完，不能插話」: "auto" ends her turn at the first short pause; a brief can ask for more
        st = self.brief.get("speech_timeout", "auto")
        return (f'<Gather input="speech" action="/turn" method="POST" language="{self.language}" {t}'
                f'speechTimeout="{st}" actionOnEmptyResult="true">{inner}</Gather>')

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
            hello = self.brief.get("answer_hello", "")
            if hello:
                self.transcript.append(("bot", hello))
                self.log("bot", hello)
            return self.twiml(self._stream() + self.listen(self.say(hello) if hello else ""))

    def _stream(self):
        pu = getattr(self, "public_url", "")
        if not (self.live and pu and self.brief.get("monitor_sha256")):
            return ""
        return f'<Start><Stream url="{escape("wss://" + pu.split("://", 1)[1] + Monitor.stream_path)}" track="both_tracks"/></Start>'

    # --- prepared clips instead of one long message (owner 12-14: "1 min voice is too long ... if he asks detail, then
    # the preset voice"). brief["clip_flow"] = {"clips": {"open","detail","have","none","bye": path}, "texts": {...},
    # "have_words": [...], "none_words": [...]}. No model: what the other side says picks the next clip by keyword.
    def _clip(self, name, final=False, intro=""):
        cf = self.brief["clip_flow"]
        self.last_clip = name
        note = (intro + " " if intro else "") + f"(played clip '{name}': {(cf.get('texts') or {}).get(name, '')})"
        self.transcript.append(("bot", note))
        self.log("bot", note)
        url = (getattr(self, "public_url", "") or "") + "/audio/" + urllib.parse.quote(os.path.basename(cf["clips"][name]))
        body = (self.say(intro) if intro else "") + f"<Play>{escape(url)}</Play>"
        return self.twiml(body + "<Hangup/>") if final else self.twiml(self.gather(body))

    def _clip_turn(self, heard):
        cf = self.brief["clip_flow"]
        with self.lock:
            if not heard:
                self.empty_turns += 1
                if self.empty_turns >= int(self.brief.get("max_empty_turns", 3)):
                    return self._clip("bye", final=True)
                return self._clip(getattr(self, "last_clip", "open"))      # silence: say the same thing once more
            self.empty_turns = 0
            self.transcript.append(("them", heard))
            self.log("them", heard)
            if getattr(self, "clip_asked", False):          # they answered the follow-up question: thank them and go
                return self._clip("bye", final=True)
            t = re.sub(r"[\s，。！？、,.!?~～]", "", heard.lower())
            none = any(w in t for w in cf.get("none_words") or ["没有", "沒有", "没卖", "沒賣", "不卖", "不賣", "卖完", "賣完", "没货", "沒貨", "缺货", "缺貨", "没得", "没了", "沒了"])
            # nas-176 review 12-14: a bare 有 also matched "喂，有什么事？" - only phrases that mean "we have it" count
            asking = any(w in t for w in cf.get("ask_words") or ["有什么", "有什麼", "有事", "有啥", "什么事", "什麼事", "哪位", "哪里", "哪裡", "什么尺", "什麼尺", "什么东西", "什麼東西"])
            have = not none and not asking and (t in ("有", "有有", "有有有", "有吧") or any(w in t for w in cf.get("have_words") or [
                "有卖", "有賣", "有的", "有啊", "有呀", "有哦", "有喔", "有货", "有貨", "有现货", "有現貨", "我们有", "我們有", "有这个", "有這個", "有文公尺", "有鲁班尺", "有魯班尺", "yes", "yeah"]))
            if none or have:
                self.clip_asked = True
                return self._clip("none" if none else "have")
            if not getattr(self, "clip_detailed", False):   # "what kind?" / not understood: describe it once
                self.clip_detailed = True
                return self._clip("detail")
            return self._clip("bye", final=True)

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
        if self._clips_on() and not getattr(self, "played_first", False):
            self.played_first = True
            return self._clip("open", intro=self.brief.get("intro_say", ""))
        pf = self.brief.get("play_first")
        if pf and not getattr(self, "played_first", False):
            # owner 12-14: "發語音" - play the prepared recording, then wait for the other side to answer
            self.played_first = True
            intro = self.brief.get("intro_say", "")
            note = (intro + " " if intro else "") + f"(played recording {os.path.basename(pf)}: {self.brief.get('play_first_text', '')})"
            self.transcript.append(("bot", note))
            self.log("bot", note)
            url = (getattr(self, "public_url", "") or "") + "/audio/" + urllib.parse.quote(os.path.basename(pf))
            return self.twiml(self.gather((self.say(intro) if intro else "") + f"<Play>{escape(url)}</Play>"))
        line, done = strip_marker(self._think())
        intro = self.brief.get("intro_say", "")
        if intro and not getattr(self, "intro_said", False):
            # 12-15: with a model the intro (apology + "this call is recorded") was never spoken - always say it first
            self.intro_said = True
            if intro.strip("。. ")[:6] not in line:        # the model sometimes says it itself - never twice
                line = intro + " " + line
        return self._speak(line, done)

    @staticmethod
    def twiml(body):
        return '<?xml version="1.0" encoding="UTF-8"?><Response>' + body + "</Response>"

    def _voice(self, line):
        """Text with optional <PLAY:name> markers (brief["media"], owner 12-15: play a recording mid-call) -> TwiML."""
        media = self.brief.get("media") or {}
        out = ""
        for i, part in enumerate(re.split(r"<PLAY:([A-Za-z0-9_-]+)>", line)):
            if i % 2:
                if part in media:
                    url = (getattr(self, "public_url", "") or "") + "/audio/" + urllib.parse.quote(os.path.basename(media[part]))
                    out += f"<Play>{escape(url)}</Play>"
                    print(f"[media] playing {part}", flush=True)
            elif part.strip():
                out += self.say(part.strip())
        return out

    def _speak(self, line, done):
        shown = re.sub(r"<PLAY:([A-Za-z0-9_-]+)>", lambda m: f"(播放錄音：{m.group(1)})", line)
        self.transcript.append(("bot", shown))
        self.log("bot", shown)
        if self.brief.get("no_barge_in"):
            v = self._voice(line)
            if done:
                wait = '<Pause length="5"/>' if (Monitor.listeners and self.brief.get("takeover")) else ""
                return self.twiml(v + wait + "<Hangup/>")
            return self.twiml(v + self.gather(""))
        if self.brief.get("media"):
            v = self._voice(line)
            if done:
                wait = '<Pause length="5"/>' if (Monitor.listeners and self.brief.get("takeover")) else ""
                return self.twiml(v + wait + "<Hangup/>")
            if "<Play>" in v:
                # 12-15 test: her answer during the 40 s melody barged in and cut it off after 18 s. A recording
                # plays to the end OUTSIDE the <Gather>; only the words after it wait for the answer.
                head, _, tail = v.rpartition("</Play>")
                return self.twiml(head + "</Play>" + self.gather(tail))
            return self.twiml(self.gather(v))
        if done:
            wait = '<Pause length="5"/>' if (Monitor.listeners and self.brief.get("takeover")) else ""
            return self.twiml(self.say(line) + wait + "<Hangup/>")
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

    def _clips_on(self):
        """Prepared clips answer by keyword and cannot understand anything (12-15 test: they played all three clips
        to a voicemail). They are the fallback for a run with no model key; with a model, the model speaks.
        brief["clip_flow_always"] = true keeps the clips even then."""
        return bool(self.brief.get("clip_flow")) and (self.brain.provider == "scripted" or bool(self.brief.get("clip_flow_always")))

    def next_turn(self, heard):
        # 12-15 test: Twilio said "machine" 30 s in, yet the assistant kept talking to the voicemail for 70 s.
        if (self.answered_by or "").startswith("machine") and not getattr(self, "vm_hangup", False):
            self.vm_hangup = True
            print("[route] AMD says machine mid-call: leaving the voicemail line and hanging up", flush=True)
            if self.outcome in (None, "spoke_with_person"):
                self.outcome = "voicemail"
            return self._speak(self.brief.get("voicemail_message") or self.brief.get("goodbye", "Goodbye."), True)
        if self._clips_on():
            return self._clip_turn(heard)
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
                if self.empty_turns >= int(self.brief.get("max_empty_turns", 3)):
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
# --- owner takes the call over (owner 12-15: "continue to build monitoring the voice call, and I can continue the
# call, anytime"). brief["takeover"] = true and the OWNER_PHONE secret: a listener presses the button on the monitor
# page, the other side hears one short hold line, Twilio rings the owner's phone and bridges the two. The far end
# only ever sees the Twilio number (callerId), never the owner's. The number is read from the environment and goes
# nowhere but Twilio's API over HTTPS - never a log line, the brief or the repo (both are public).
def takeover(call, public_url):
    owner = os.environ.get("OWNER_PHONE", "").strip().replace(" ", "").replace("-", "")
    tw = getattr(call, "_tw", None)
    if not (call.brief.get("takeover") and owner and call.sid and tw) or call.ended.is_set():
        mon_send({"status": "現在無法接手（電話還沒接通、已結束，或沒有設定接手的手機號碼）。"})
        return False
    with call.lock:
        if getattr(call, "taken", False):
            return False
        call.taken = True
    if not getattr(call, "answered", False):
        mon_send({"status": "對方還沒接聽，現在不能接手。等對方接起來再按。"})
        return False
    owner = e164(owner)
    sid, token, frm = tw
    mins = float(call.brief.get("takeover_max_minutes", 20))
    hold = call.brief.get("takeover_say", "请稍等一下，马上有人跟您通话。")
    doc = (f'<Response>{call.say(hold)}<Dial callerId="{escape(frm)}" timeout="25" timeLimit="{int(mins * 60)}" '
           f'action="{escape(public_url)}/takeover-done" method="POST"><Number>{escape(owner)}</Number></Dial></Response>')
    call.transcript.append(("bot", "(owner pressed take-over: hold line said, ringing the owner's phone)"))
    call.log("bot", "(接手：已請對方稍等，正在撥您的手機)")
    try:
        twilio("POST", f"/Calls/{call.sid}.json", sid, token, {"Twiml": doc})
    except Exception as e:                       # never print the request: it holds the number
        call.taken = False
        print(f"[takeover] Twilio refused the hand-over ({type(e).__name__})", flush=True)
        mon_send({"status": "接手失敗，AI 繼續通話。"})
        return False
    call.taken_at = time.time()
    print("[takeover] hand-over started", flush=True)
    mon_send({"taken": 1, "status": "正在撥您的手機，請接聽。接通後就是您和對方直接通話；您掛斷，通話就結束。網頁聲音已關閉以免回音。"})
    return True


def takeover_mic(call, public_url):
    tw = getattr(call, "_tw", None)
    if not (call.brief.get("takeover") and call.sid and tw) or call.ended.is_set():
        mon_send({"status": "現在無法接手（電話還沒接通或已經結束）。"})
        return False
    with call.lock:
        if getattr(call, "taken", False):
            return False
        call.taken = True
    if not getattr(call, "answered", False):
        with call.lock:
            call.taken = False
        mon_send({"taken": 0, "status": "對方還沒接聽，現在不能接手。等對方接起來再按。"})
        return False
    sid, token, _ = tw
    hold = call.brief.get("takeover_mic_say", "好的，请稍等，我请本人跟您说。")
    url = "wss://" + public_url.split("://", 1)[1] + Talk.path
    doc = f'<Response>{call.say(hold)}<Connect><Stream url="{escape(url)}"/></Connect></Response>'
    call.transcript.append(("bot", "(owner took over through the monitor page's microphone)"))
    call.log("bot", "(接手：您用網頁麥克風直接跟對方講)")
    try:
        twilio("POST", f"/Calls/{call.sid}.json", sid, token, {"Twiml": doc})
    except Exception as e:
        call.taken = False
        print(f"[takeover] Twilio refused the microphone hand-over ({type(e).__name__})", flush=True)
        mon_send({"taken": 0, "status": "接手失敗，AI 繼續通話。"})
        return False
    call.taken_at = time.time()
    call.outcome = "owner_took_over"
    print("[takeover] microphone hand-over started", flush=True)
    mon_send({"taken": 2, "status": "接手中：對方正在聽一句「請稍等」，幾秒後就是您直接講話。"})
    return True


def hang_up(call):
    tw = getattr(call, "_tw", None)
    if not (tw and call.sid):
        mon_send({"status": "電話還沒撥出，沒有東西可以掛。"})
        return
    # an answered call ends with "completed"; one still ringing only with "canceled"
    for status in (("completed", "canceled") if getattr(call, "answered", False) else ("canceled", "completed")):
        try:
            twilio("POST", f"/Calls/{call.sid}.json", tw[0], tw[1], {"Status": status})
            print(f"[hangup] owner hung up from the page ({status})", flush=True)
            if not getattr(call, "taken", False):
                call.outcome = "owner_hung_up"
            mon_send({"status": "已掛斷。"})
            return
        except Exception as e:
            print(f"[hangup] Twilio refused {status} ({type(e).__name__})", flush=True)
    mon_send({"status": "掛斷失敗，請再按一次。"})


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
        path = self.path.split("?")[0]
        brief = self.call.brief if self.call else {}
        files = ([brief.get("play_first")] + list(((brief.get("clip_flow") or {}).get("clips") or {}).values())
                 + list((brief.get("media") or {}).values()))
        for pf in [f for f in files if f]:
            if path == "/audio/" + urllib.parse.quote(os.path.basename(pf)):
                data = Path(pf).read_bytes()          # only files the brief names are ever served
                if pf.endswith(".enc"):
                    if not Monitor.key:
                        return self._reply(404, "no", "text/plain")
                    data = media_xor(data, Monitor.key)
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
        want = brief.get("monitor_sha256")
        if want and path == "/monitor":
            print("[monitor] page opened", flush=True)      # 12-15: tells a run nobody listened to apart from a page that never loaded
            return self._reply(200, MONITOR_PAGE, "text/html")
        if want and path == "/info":
            # owner 12-15: "show the phone, you will prepare to call". Shown BEFORE the button is pressed, only to
            # the holder of the monitor key; the numbers are never printed or stored.
            k = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("k", [""])[0]
            if not hmac.compare_digest(hashlib.sha256(k.encode()).hexdigest(), want):
                return self._reply(403, "no", "text/plain")
            to = str(brief.get("to", ""))
            if to.startswith("enc:"):
                to = e164(secret_to(to, k))
            elif to.startswith("env:"):
                to = e164(os.environ.get(to[4:], "").strip())
            return self._reply(200, json.dumps({"name": brief.get("to_name", ""), "to": to,
                                                "from": e164(brief.get("from") or os.environ.get("CALLER_ID") or os.environ.get("TWILIO_PHONE_NUMBER", "")),
                                                "takeover": bool(brief.get("takeover") and os.environ.get("OWNER_PHONE")),
                                                "open_until": int(getattr(Monitor, "open_until", 0) or 0)}),
                               "application/json")
        if want and path == Monitor.stream_path:           # Twilio's audio; the random path is its credential
            if not ws_handshake(self):
                return self._reply(400, "websocket only", "text/plain")
            while True:
                fr = ws_read(self.rfile)
                if fr is None or fr[0] == 8:
                    break
                if fr[0] == 9:
                    self.wfile.write(ws_frame(fr[1], 10)); self.wfile.flush(); continue
                if fr[0] != 1:
                    continue
                try:
                    m = json.loads(fr[1])
                except ValueError:
                    continue
                if m.get("event") == "media":
                    Monitor.frames += 1
                    if Talk.wfile is None:                 # while the owner talks, /talk carries the audio
                        mon_send({"t": m["media"].get("track", "inbound")[0], "p": m["media"]["payload"]})
                elif m.get("event") == "stop":
                    break
            return
        if want and path == Talk.path:                     # Twilio's two-way stream; the random path is its credential
            if not ws_handshake(self):
                return self._reply(400, "websocket only", "text/plain")
            with Talk.lock:
                Talk.wfile = self.wfile
            print("[talk] two-way stream connected", flush=True)
            while True:
                fr = ws_read(self.rfile)
                if fr is None or fr[0] == 8:
                    break
                if fr[0] == 9:
                    with Talk.lock:
                        self.wfile.write(ws_frame(fr[1], 10)); self.wfile.flush()
                    continue
                if fr[0] != 1:
                    continue
                try:
                    m = json.loads(fr[1])
                except ValueError:
                    continue
                ev = m.get("event")
                if ev == "start":
                    Talk.sid = m.get("start", {}).get("streamSid", "") or m.get("streamSid", "")
                    mon_send({"status": "已接通：現在是您直接跟對方講話（對方聽到的是您的麥克風）。"})
                elif ev == "media":
                    mon_send({"t": "i", "p": m["media"]["payload"]})
                elif ev == "stop":
                    break
            with Talk.lock:
                Talk.wfile = None
            print(f"[talk] two-way stream ended ({Talk.sent} microphone chunks sent)", flush=True)
            return
        if want and path == "/listen":
            k = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("k", [""])[0]
            if not hmac.compare_digest(hashlib.sha256(k.encode()).hexdigest(), want):
                print(f"[monitor] listen refused: wrong or missing key ({len(k)} chars)", flush=True)
                return self._reply(403, "no", "text/plain")
            if not ws_handshake(self):
                print("[monitor] listen refused: not a websocket request", flush=True)
                return self._reply(400, "websocket only", "text/plain")
            Monitor.key = k
            q = queue.Queue(maxsize=600)                   # ~6 s of both tracks
            threading.Thread(target=mon_writer, args=(q, self.wfile), daemon=True).start()
            with Monitor.lock:
                Monitor.listeners.append(q)
            Monitor.connected.set()
            print(f"[monitor] listener connected ({len(Monitor.listeners)})", flush=True)
            if brief.get("takeover"):                      # microphone take-over needs no phone number
                try:
                    q.put_nowait(ws_frame(json.dumps({"cap": "takeover", "phone": bool(os.environ.get("OWNER_PHONE"))}).encode()))
                except queue.Full:
                    pass
            while True:                                    # the only thing a listener can send is the take-over command
                fr = ws_read(self.rfile)
                if fr is None or fr[0] == 8:
                    break
                if fr[0] == 1 and brief.get("takeover"):
                    try:
                        msg = json.loads(fr[1])
                        cmd = msg.get("cmd")
                    except (ValueError, AttributeError):
                        msg, cmd = {}, None
                    if msg.get("mic"):                     # owner's microphone, 8 kHz mu-law, base64
                        with Talk.lock:
                            if Talk.wfile is not None and Talk.sid:
                                try:
                                    Talk.wfile.write(ws_frame(json.dumps({"event": "media", "streamSid": Talk.sid,
                                                                          "media": {"payload": msg["mic"]}}).encode()))
                                    Talk.wfile.flush()
                                    Talk.sent += 1
                                except (OSError, ValueError):
                                    pass
                    elif cmd == "takeover":
                        threading.Thread(target=takeover, args=(self.call, self.public_url), daemon=True).start()
                    elif cmd == "talk":
                        threading.Thread(target=takeover_mic, args=(self.call, self.public_url), daemon=True).start()
                    elif cmd == "hangup":
                        threading.Thread(target=hang_up, args=(self.call,), daemon=True).start()
            with Monitor.lock:
                if q in Monitor.listeners:
                    Monitor.listeners.remove(q)
            try:
                q.put_nowait(None)
            except queue.Full:
                pass
            print("[monitor] listener left", flush=True)
            return
        self._reply(404, "not found", "text/plain")

    def do_POST(self):
        params = self._form()
        if not self._twilio_signed(params):
            return self._reply(403, "bad signature", "text/plain")
        path = self.path.split("?")[0]
        if path == "/voice":
            self.call.answered = True
            mon_send({"answered": 1, "status": "對方已接聽。"})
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
        if path == "/takeover-done":
            ds = params.get("DialCallStatus", "")
            secs = params.get("DialCallDuration", "")
            print(f"[takeover] owner leg ended: {ds} {secs}".rstrip(), flush=True)
            if ds == "completed":                      # the owner talked and hung up: the call is over
                self.call.outcome = "owner_took_over"
                self.call.transcript.append(("bot", f"(owner spoke with them directly for {secs or '?'} s - see the recording)"))
                mon_send({"status": "您已掛斷，通話結束。"})
                return self._reply(200, self.call.twiml("<Hangup/>"))
            self.call.taken = False                    # no answer / busy: the assistant carries on
            self.call.transcript.append(("bot", f"(take-over not answered: {ds}; assistant resumed)"))
            mon_send({"taken": 0, "status": "您的手機沒有接通，AI 繼續通話。"})
            sorry = self.call.brief.get("takeover_resume_say", "不好意思，让您久等了。")
            self.call.log("bot", sorry)
            return self._reply(200, self.call.twiml(self.call.gather(self.call.say(sorry))))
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
def _edge_health(url):
    """True when the tunnel answers /health. 12-15: three runs in a row failed although tunnels were created - the
    runner's resolver had cached "no such host" for the brand-new hostname. So ask Cloudflare's DNS over HTTPS for the
    address and connect to it directly (curl --resolve); fall back to the ordinary lookup."""
    host = url.split("://", 1)[1]
    try:
        req = urllib.request.Request(f"https://1.1.1.1/dns-query?name={host}&type=A", headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            ips = [a["data"] for a in json.load(r).get("Answer", []) if a.get("type") == 1]
    except Exception:
        ips = []
    for ip in ips[:2]:
        try:
            out = subprocess.run(["curl", "-s", "-m", "6", "-w", "\n%{http_code}", "--resolve", f"{host}:443:{ip}", url + "/health"],
                                 capture_output=True, text=True, timeout=10).stdout
            if out.strip().startswith("ok"):
                return True
            _edge_health.last = "edge said " + out.strip().replace("\n", " ")[-60:]
        except Exception:
            pass
    try:
        with urllib.request.urlopen(url + "/health", timeout=5) as r:
            return r.status == 200
    except Exception as e:
        if not ips:
            _edge_health.last = f"no address yet ({type(e).__name__})"
        return False


_edge_health.last = ""


def _tunnel_once(protocol):
    proc = subprocess.Popen(
        ["cloudflared", "tunnel", "--url", f"http://127.0.0.1:{PORT}", "--no-autoupdate", "--protocol", protocol],   # not "localhost": the server listens on IPv4 only
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    url = None
    tail = []
    deadline = time.time() + 60
    while time.time() < deadline and url is None:
        line = proc.stdout.readline()
        if not line:
            break
        tail = (tail + [line.strip()])[-4:]
        m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
        if m:
            url = m.group(0)
    if not url:
        proc.kill()
        why = "cloudflared exited" if proc.poll() is not None or time.time() < deadline else "60 s passed"
        print(f"[tunnel] {protocol}: no trycloudflare.com URL ({why}); last lines: {' | '.join(t[-160:] for t in tail)}", flush=True)
        return None, None
    # keep draining its output so the process never blocks on a full pipe
    threading.Thread(target=lambda: [None for _ in iter(proc.stdout.readline, "")], daemon=True).start()
    # the edge needs a few seconds before the hostname exists; do not look it up through the runner's resolver too early
    time.sleep(8)
    for _ in range(30):
        if _edge_health(url):
            return proc, url
        time.sleep(3)
    proc.kill()
    print(f"[tunnel] {protocol}: {url} never answered /health ({_edge_health.last})", flush=True)
    return None, None


def _named_tunnel():
    """Owner 12-15 ("use call.findbest.me"): a fixed tunnel on his own Cloudflare account instead of the free quick
    tunnels, which failed five runs in a row that day (429s, hostnames that never resolved). Needs the secret
    CF_TUNNEL_TOKEN and the host name in CALL_PUBLIC_HOST; the tunnel's public hostname must point at
    http://127.0.0.1:<PORT>. The monitor link is then always https://<host>/monitor#k=<token>."""
    tok, host = os.environ.get("CF_TUNNEL_TOKEN", "").strip(), os.environ.get("CALL_PUBLIC_HOST", "").strip()
    if not (tok and host):
        return None, None
    url = "https://" + host
    proc = subprocess.Popen(["cloudflared", "tunnel", "--no-autoupdate", "run"], env=dict(os.environ, TUNNEL_TOKEN=tok),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)   # token via env, never argv
    threading.Thread(target=lambda: [None for _ in iter(proc.stdout.readline, "")], daemon=True).start()
    for _ in range(40):
        if proc.poll() is not None:
            break
        if _edge_health(url):
            return proc, url
        time.sleep(3)
    proc.kill()
    print(f"[tunnel] named tunnel {host} did not answer /health ({_edge_health.last}); falling back to a quick tunnel", flush=True)
    return None, None


def open_tunnel():
    proc, url = _named_tunnel()
    if url:
        print("[tunnel] up via the named tunnel", flush=True)
        return proc, url
    # 12-10: two quick tunnels in a row failed on Actions (no URL / no /health); http2 is steadier there than QUIC.
    # 12-15: five tries with a pause - the quick-tunnel service refuses some requests outright.
    # Nothing is dialled until a tunnel answers, so trying again here never makes a second call.
    for i, protocol in enumerate(("http2", "http2", "quic", "http2", "quic")):
        if i:
            time.sleep(30)          # the provisioning API answers 429 when asked again too soon
        proc, url = _tunnel_once(protocol)
        if url:
            print(f"[tunnel] up via {protocol}", flush=True)
            return proc, url
    raise SystemExit("no cloudflared quick tunnel came up after 5 tries")


def publish_monitor_url(call, public_url):
    """The quick tunnel's hostname is random, so the person who will listen has to be told it: commit it as
    calls/<id>/monitor-url.txt. It is useless without the token (only its sha256 is in the brief)."""
    bid = getattr(call, "brief_id", "call")
    f = Path("calls") / bid / "monitor-url.txt"
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(public_url + "/monitor\n", encoding="utf-8")
        g = ["git", "-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com"]
        subprocess.run(g + ["add", "-f", str(f)], check=True)
        subprocess.run(g + ["commit", "-q", "-m", f"call: monitor URL for {bid}"], check=True)
        for i in range(3):
            if subprocess.run(g + ["pull", "-q", "--rebase", "--autostash", "origin", "main"]).returncode == 0 and \
               subprocess.run(g + ["push", "-q", "origin", "HEAD:main"]).returncode == 0:
                print("[monitor] URL published", flush=True)
                return
            time.sleep(3)
        print("[monitor] could not publish the URL", flush=True)
    except Exception as e:
        print(f"[monitor] publish failed: {e}", flush=True)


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
    # owner 12-15 「做第 2 點」: calls show the AI line (a Twilio-owned number, CALLER_ID in the workflow), not his own
    # cell; a brief may still name its own "from"
    frm = call.brief.get("from") or os.environ.get("CALLER_ID") or frm
    if not (sid and token and frm):
        raise SystemExit("live mode needs TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_PHONE_NUMBER")
    frm = e164(frm)          # Twilio wants E.164
    limit = int(float(call.brief.get("max_minutes", 5)) * 60)
    if call.brief.get("takeover") and os.environ.get("OWNER_PHONE"):
        # the owner's own conversation must not be cut at the assistant's limit; max_turns still bounds the assistant
        limit += int(float(call.brief.get("takeover_max_minutes", 20)) * 60)
    call._tw = (sid, token, frm)
    if call.brief.get("monitor_sha256"):
        publish_monitor_url(call, public_url)
        # owner 12-15: "the git actions should active 6 hours" - the page stays up until the listener comes. GitHub ends
        # any job at 6 h, so the wait is capped to leave room for the call and a take-over inside that limit.
        wait = min(int(call.brief.get("monitor_wait_seconds", 300)), 19200)
        Monitor.open_until = time.time() + wait
        print(f"[monitor] waiting up to {wait} s for the listener before dialling", flush=True)
        if not Monitor.connected.wait(wait):
            print("[monitor] nobody is listening - NOT dialling", flush=True)
            call.status = "no-listener"
            call.outcome = "no_listener_not_dialled"
            return
        # owner 12-15: "you need show which number is calling". Shown only to the listener (token-gated), never printed.
        mon_send({"status": "已連線，現在撥號給 " + call.brief.get("to_name", "") + "。來電顯示的號碼會是 " + call.brief.get("from", frm)})
        mon_send({"log": "來電顯示的號碼：" + call.brief.get("from", frm), "who": "bot"})
        time.sleep(4)
    # "to": "env:NAME" keeps a private number out of this public repo: it is read from that secret at run time and
    # is never written back to the brief, the transcript or a log line (owner 12-15: test call to his own phone).
    to = call.brief["to"]
    private = to.startswith("env:") or to.startswith("enc:")
    if to.startswith("enc:"):
        if not Monitor.key:
            raise SystemExit("brief 'to' is encrypted but no monitor key arrived")
        to = e164(secret_to(to, Monitor.key))
    elif private:
        to = os.environ.get(to[4:], "").strip()
        if not to:
            raise SystemExit(f"brief 'to' is {call.brief['to']} but that secret is not set for this job")
        to = e164(to)
    else:
        to = e164(to)
    res = twilio("POST", "/Calls.json", sid, token, {
        "To": to, "From": call.brief.get("from", frm),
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
        **({"Record": "true", "RecordingChannels": "dual"} if call.brief.get("record") else {}),
    })
    call.sid = res["sid"]
    print(f"[twilio] call {call.sid} -> {'(private number)' if private else to} (status {res['status']})", flush=True)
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


def save_recordings(call, brief_id):
    """brief["record"]: fetch the call's audio from Twilio and keep it ENCRYPTED under recordings/ (owner 12-14: "最好要
    錄下來 ... 轉音不一定對"). The repo is public and the audio holds a third party's voice, so the mp3 never touches
    git or an artifact in the clear: a random key encrypts it (AES-256), agent/recording.pub (RSA) encrypts the key,
    and only the holder of the private key can open it. The workflow uploads recordings/ as an artifact."""
    sid, token = os.environ.get("TWILIO_ACCOUNT_SID", ""), os.environ.get("TWILIO_AUTH_TOKEN", "")
    pub = Path(__file__).parent / "recording.pub"
    if not (call.brief.get("record") and call.sid and sid and token):
        return []
    if not pub.exists():
        print("[rec] agent/recording.pub is missing - recording left on Twilio only", flush=True)
        return []
    recs = []
    for _ in range(18):                       # the recording appears a few seconds after the call ends
        try:
            recs = twilio("GET", f"/Calls/{call.sid}/Recordings.json", sid, token).get("recordings") or []
        except Exception as e:
            print(f"[rec] list failed: {e}", flush=True)
        if recs and all(r.get("status") == "completed" for r in recs):
            break
        time.sleep(5)
    out = Path("recordings"); out.mkdir(exist_ok=True)
    saved = []
    for r in recs:
        try:
            req = urllib.request.Request(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Recordings/{r['sid']}.mp3")
            req.add_header("Authorization", "Basic " + base64.b64encode(f"{sid}:{token}".encode()).decode())
            with urllib.request.urlopen(req, timeout=120) as resp:
                audio = resp.read()
            key = out / "k.tmp"; key.write_bytes(base64.b64encode(os.urandom(32)))
            raw = out / "a.tmp"; raw.write_bytes(audio)
            name = f"{brief_id}-{r['sid']}"
            subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt", "-pass", f"file:{key}",
                            "-in", str(raw), "-out", str(out / f"{name}.mp3.enc")], check=True)
            subprocess.run(["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", str(pub), "-pkeyopt", "rsa_padding_mode:oaep",
                            "-in", str(key), "-out", str(out / f"{name}.key.enc")], check=True)
            key.unlink(); raw.unlink()
            saved.append({"recording_sid": r["sid"], "seconds": r.get("duration"), "bytes": len(audio), "file": f"{name}.mp3.enc"})
            print(f"[rec] {r['sid']} {r.get('duration')} s, {len(audio)} bytes -> recordings/{name}.mp3.enc (encrypted)", flush=True)
        except Exception as e:
            print(f"[rec] {r.get('sid')} failed: {e}", flush=True)
    for f in out.glob("*.tmp"):
        f.unlink()
    return saved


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
        call.public_url = public_url
        call.brief_id = brief_path.stem
        try:
            live_call(call, public_url)
        finally:
            tunnel.kill()
        try:
            call.recordings = save_recordings(call, brief_path.stem)
        except Exception as e:
            print(f"[rec] not saved: {e}", flush=True)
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
