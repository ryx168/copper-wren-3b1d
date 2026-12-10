"""What answered the phone, and what to press.

Pure functions, no network and no model: the voicemail and phone-menu paths
must work with no AI key at all.

  classify(text, answered_by) -> "menu" | "voicemail" | "hold" | "human" | "unclear"
  pick_digit(text, brief)     -> "1".."9", "0", "#", "*" or None (wait / no match)
  extract(lines)              -> {"emails": [...], "phones": [...], "dates": [...]}
"""
import re

NUM_WORDS = {"zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
             "six": "6", "seven": "7", "eight": "8", "nine": "9", "pound": "#", "hash": "#", "star": "*"}

MENU_CUES = ("press", "dial", "extension", "option", "menu", "for english", "para español", "pour le français",
             "directory", "if you know your party")
VOICEMAIL_CUES = ("leave a message", "leave your message", "after the tone", "after the beep", "at the tone",
                  "not available", "unavailable", "voicemail", "voice mail", "mailbox", "record your message",
                  "please leave", "can't take your call", "cannot take your call", "away from")
HOLD_CUES = ("please hold", "please stay on the line", "remain on the line", "next available", "your call is important",
             "in the queue", "in queue", "all of our agents", "all agents are", "all our representatives", "transferring",
             "will be with you", "estimated wait")
# a recorded greeting, not a person: keep listening (Costco 12-10: "For calling Costco installation services" was taken as a person)
RECORDING_CUES = ("thank you for calling", "thanks for calling", "for calling", "welcome to", "you have reached", "you've reached",
                  "office hours", "our hours", "business hours", "please listen", "options have changed", "may be recorded",
                  "may be monitored", "is being recorded", "visit our website", "visit us at", "currently closed", "para español",
                  "in english", "for service in", "please visit", "community", "free user", "listen carefully")
STRONG_HUMAN_CUES = ("how can i help", "how may i help", "can i help", "may i help", "speaking", "what can i do for you")
HUMAN_CUES = ("how can i help", "how may i help", "speaking", "this is", "hello", "good morning", "good afternoon",
              "can i help", "may i help")


def _norm(text):
    t = " " + (text or "").lower() + " "
    for w, d in NUM_WORDS.items():
        t = re.sub(rf"\b{w}\b", d, t)
    return re.sub(r"\s+", " ", t)


def classify(text, answered_by=""):
    """Decide from what we heard after the line connected (plus Twilio's AMD guess, if any)."""
    t = _norm(text)
    ab = (answered_by or "").lower()
    menu_like = any(c in t for c in MENU_CUES) and re.search(
        r"(press|dial|option)\s*[0-9#*]|[0-9]\s*(for|to)\b|\bfor\b.{0,40}\bpress\b", t)
    beep = any(c in t for c in ("after the tone", "after the beep", "at the tone", "at the beep", "record your message"))
    # "press 0 or hold the line to be connected to our voicemail" is still the menu, not the mailbox
    if any(c in t for c in VOICEMAIL_CUES) and not (menu_like and not beep):
        return "voicemail"
    if any(c in t for c in HOLD_CUES):
        return "hold"
    if any(c in t for c in MENU_CUES) and re.search(r"(press|dial|option)\s*[0-9#*]|[0-9]\s*(for|to)\b|\bfor\b.{0,40}\bpress\b", t):
        return "menu"
    if any(c in t for c in RECORDING_CUES) and not any(c in t for c in STRONG_HUMAN_CUES):
        return "unclear"
    if ab == "human":
        return "human"
    if ab.startswith("machine") or ab == "fax":
        return "voicemail" if t.strip() else "unclear"
    words = len(t.split())
    if words <= 2 and not any(c in t for c in HUMAN_CUES):   # "Foreign." = the recogniser hearing music
        return "unclear"
    if t.strip() and (words <= 14 or any(c in t for c in HUMAN_CUES)):
        return "human"
    return "unclear"


def menu_options(text):
    """[(digit, label)] from 'press 1 for sales', 'for sales press 1', 'to reach sales, press 1'."""
    t = _norm(text)
    out = []
    for m in re.finditer(r"(?:press|dial|option)\s*([0-9#*])\s*(?:for|to)?\s*([a-z0-9 ,'&-]{2,120}?)(?=[.;]| press| dial| option|$)", t):
        out.append((m.group(1), m.group(2).strip(" ,")))
    for m in re.finditer(r"(?:for|to reach|to speak (?:to|with)|if you (?:are|have|want|would like)[a-z ]{0,20}?)\s*([a-z ,'&-]{2,60}?)[, ]*(?:please )?(?:press|dial)\s*([0-9#*])", t):
        out.append((m.group(2), m.group(1).strip(" ,")))
    # "subscription renewals or accounting related questions, please press 4" (no "for" in front): label = the sentence
    for sent in re.split(r"[.;?!]", t):
        m = re.search(r"([a-z0-9 ,'&-]{4,160}?)[, ]*(?:please )?(?:press|dial)\s*([0-9#*])\s*$", sent.strip())
        if m and not re.search(r"(?:press|dial)\s*[0-9#*]", m.group(1)):
            out.append((m.group(2), m.group(1).strip(" ,")))
    seen, uniq = set(), []
    for d, label in out:
        if (d, label) not in seen:
            seen.add((d, label))
            uniq.append((d, label))
    return uniq


def pick_digit(text, brief):
    """Choose the option whose label best matches the brief's menu keywords (in order of preference).

    brief["menu"] = {"prefer": ["strata", "property manag", "manager", "operator", "reception", "other"],
                     "avoid": ["rent", "leasing", "emergency"], "fallback": "0"}
    Returns None when nothing matches and no fallback digit is offered in the menu.
    """
    menu = brief.get("menu") or {}
    prefer = [p.lower() for p in menu.get("prefer", ["operator", "reception", "other", "general"])]
    avoid = [a.lower() for a in menu.get("avoid", [])]
    t0 = _norm(text)
    force = str(menu.get("force") or "")       # a known menu: press this key as soon as it is offered
    if force and re.search(rf"(press|dial)\s*{re.escape(force)}\b", t0):
        return force
    if menu.get("language", "en") == "en":   # "for service in English, please press 1" comes before the real menu
        m = re.search(r"english.{0,30}?(?:press|dial)\s*([0-9])|(?:press|dial)\s*([0-9])\s*(?:for\s*)?english", t0)
        if m:
            return m.group(1) or m.group(2)
    opts = [(d, l) for d, l in menu_options(text) if not any(a in l for a in avoid)]
    for p in prefer:
        for d, label in opts:
            if p in label:
                return d
    fb = str(menu.get("fallback", "0"))
    t = _norm(text)
    if fb and (any(d == fb for d, _ in opts) or re.search(rf"(press|dial)\s*{re.escape(fb)}\b", t)):
        return fb
    return None


EMAIL = re.compile(r"[a-z0-9._%+-]+\s*(?:@|\bat\b)\s*[a-z0-9-]+(?:\s*(?:\.|\bdot\b)\s*[a-z]{2,})+", re.I)
PHONE = re.compile(r"(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?:\s*(?:ext|extension|x)\.?\s*\d{1,5})?", re.I)
DATE = re.compile(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?\b"
                  r"|\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|today|tomorrow)\b", re.I)


def extract(lines):
    """Emails, phone numbers and dates the other party said (speech-to-text, so read them as hints)."""
    text = " ".join(lines)
    emails = [re.sub(r"\s*\bdot\b\s*", ".", re.sub(r"\s*\bat\b\s*", "@", e, flags=re.I), flags=re.I).replace(" ", "")
              for e in EMAIL.findall(text)]
    return {"emails": sorted(set(emails)), "phones": sorted(set(p.strip() for p in PHONE.findall(text))),
            "dates": sorted(set(d.strip() for d in DATE.findall(text)))}
