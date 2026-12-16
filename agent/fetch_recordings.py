"""Fetch every recording still held by Twilio and keep it ENCRYPTED under recordings/ (owner 12-15: "could replay all
recordings, and show script"). Same scheme as call.save_recordings: AES-256 with a random key, the key RSA-encrypted
to agent/recording.pub. Writes recordings/index.json (call sid, recording sid, start time, seconds - no phone numbers).
Already-fetched recordings are skipped."""
import base64, json, os, subprocess, sys, urllib.request
from pathlib import Path

SID, TOKEN = os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"]
PUB = Path(__file__).parent / "recording.pub"
OUT = Path("recordings"); OUT.mkdir(exist_ok=True)


def get(url):
    req = urllib.request.Request(url if url.startswith("http") else "https://api.twilio.com" + url)
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{SID}:{TOKEN}".encode()).decode())
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


idx_path = OUT / "index.json"
index = json.loads(idx_path.read_text()) if idx_path.exists() else []
have = {x["recording_sid"] for x in index}
url = f"/2010-04-01/Accounts/{SID}/Recordings.json?PageSize=100"
recs = []
while url:
    page = json.loads(get(url))
    recs += page.get("recordings") or []
    url = page.get("next_page_uri")
print(f"Twilio holds {len(recs)} recordings, {len(have)} already fetched")
for r in recs:
    if r["sid"] in have or r.get("status") != "completed":
        continue
    try:
        audio = get(f"/2010-04-01/Accounts/{SID}/Recordings/{r['sid']}.mp3")
        name = f"{r['call_sid']}-{r['sid']}"
        key = OUT / "k.tmp"; key.write_bytes(base64.b64encode(os.urandom(32)))
        raw = OUT / "a.tmp"; raw.write_bytes(audio)
        subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt", "-pass", f"file:{key}",
                        "-in", str(raw), "-out", str(OUT / f"{name}.mp3.enc")], check=True)
        subprocess.run(["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", str(PUB), "-pkeyopt", "rsa_padding_mode:oaep",
                        "-in", str(key), "-out", str(OUT / f"{name}.key.enc")], check=True)
        key.unlink(); raw.unlink()
        index.append({"call_sid": r["call_sid"], "recording_sid": r["sid"], "start": r.get("start_time"),
                      "seconds": r.get("duration"), "file": f"{name}.mp3.enc"})
        print(f"  {r['sid']} {r.get('start_time')} {r.get('duration')} s -> {name}.mp3.enc", flush=True)
    except Exception as e:
        print(f"  {r['sid']} failed: {type(e).__name__}", flush=True)
for f in OUT.glob("*.tmp"):
    f.unlink()
index.sort(key=lambda x: x.get("start") or "")
idx_path.write_text(json.dumps(index, indent=1))
print(f"index: {len(index)} recordings")
