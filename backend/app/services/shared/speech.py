# Spoken lines for the Cinematic AI map tour and for answers read aloud, from OpenAI's text-to-speech (gpt-4o-mini-tts).
# Each line is made once and kept in the database, so replaying it costs nothing.

import hashlib
import json
import os
import re
import socket
import urllib.error
import urllib.request

from .llm import SSL_CONTEXT

SPEECH_URL = "https://api.openai.com/v1/audio/speech"
DEFAULT_MODEL = "gpt-4o-mini-tts"
DEFAULT_VOICE = "marin"
DEFAULT_TIMEOUT_SECONDS = 20.0
# The voice ignores pace in its style text (about 150 words a minute either way); 1.15 measured 180, normal talk.
SPEED = 1.15
MAX_NARRATION_CHARACTERS = 600
# Both are spoken by the same person in the same way; only what is being read differs.
CONTEXTS = {
    "tour": "Context: This is one line from a continuous narrated map tour of food places in Petaling Jaya, Malaysia. "
            "Every line must sound like the same take by the same person.",
    "answer": "Context: This is one part of a chatbot's answer about food places in Petaling Jaya, Malaysia, read aloud to "
              "the person who asked. Every part must sound like the same take by the same person.",
}
STYLE = """Voice: A friendly local guide talking to a friend. Warm, relaxed and natural, like everyday conversation, not like reading aloud.
Tone: The same warm tone on every line. Do not act out the content. Words like lively, quiet or top pick do not change the energy.
Pacing: Keep it flowing at the same pace on every line, and do not slow down at names or numbers.
Intonation: Natural rise and fall as in everyday speech, with no dramatic emphasis.
Pauses: Brief pauses at full stops only. Carry on through commas without stopping.
Language: Speak English with the same accent on every line. Pronounce Malaysian place and restaurant names naturally, as a local would."""

ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
        "seventeen eighteen nineteen").split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
NUMBER = re.compile(r"(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(?![\w])")
CLOCK = re.compile(r"\b(\d{1,2}):(\d{2})\b")
AMOUNT = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
RINGGIT = re.compile(rf"\bRM\s?({AMOUNT})(?:\s?[–-]\s?(?:RM\s?)?({AMOUNT}))?")
UNIT = re.compile(rf"(?<![\w.])({AMOUNT})\s?(km|m)\b")
PERCENT = re.compile(rf"(?<![\w.])({AMOUNT})\s?%")
UNITS = {"km": ("kilometre", "kilometres"), "m": ("metre", "metres")}


class SpeechError(Exception):
    pass


def _words(number: int) -> str:
    if number < 20:
        return ONES[number]
    if number < 100:
        return TENS[number // 10] + ("" if number % 10 == 0 else "-" + ONES[number % 10])
    for size, name in ((1_000_000, "million"), (1000, "thousand"), (100, "hundred")):
        if number >= size:
            rest = number % size
            return f"{_words(number // size)} {name}" + (f" {_words(rest)}" if rest else "")
    return str(number)


def _number(match: re.Match) -> str:
    whole = int(match.group(1).replace(",", ""))
    if whole >= 1_000_000_000:
        return match.group(0)
    decimals = match.group(2)
    return _words(whole) + (" point " + " ".join(ONES[int(digit)] for digit in decimals) if decimals else "")


def _clock(match: re.Match) -> str:
    hour, minute = int(match.group(1)), int(match.group(2))
    return _words(hour) + ("" if minute == 0 else f" oh {_words(minute)}" if minute < 10 else f" {_words(minute)}")


# "16.40" is 16 and 40 sen; "16.0" is 16.
def _whole_or_cents(amount: str) -> tuple[str, int]:
    whole, _, cents = amount.partition(".")
    return whole, int((cents + "0")[:2]) if cents else 0


def _ringgit(match: re.Match) -> str:
    low, high = match.group(1), match.group(2)
    whole, cents = _whole_or_cents(high or low)
    money = f"{whole} ringgit" + (f" {cents} sen" if cents else "")
    return f"{_whole_or_cents(low)[0]} to {money}" if high else money


def _unit(match: re.Match) -> str:
    amount = re.sub(r"\.0+$", "", match.group(1))
    return f"{amount} {UNITS[match.group(2)][amount != '1']}"


# Numbers as English words, so "Seksyen 14" is never read in Malay, "RM15.50" is "fifteen ringgit fifty sen" and
# "700 m" is "seven hundred metres".
def spoken(text: str) -> str:
    text = RINGGIT.sub(_ringgit, text)
    text = UNIT.sub(_unit, text)
    text = PERCENT.sub(r"\1 percent", text)
    text = re.sub(r"(?<=[A-Za-z])(?=\d)", " ", text)
    text = CLOCK.sub(_clock, text)
    return NUMBER.sub(_number, text)


def _setting(name: str, default: str) -> str:
    return os.getenv(name, "").strip() or default


# purpose: tour or answer (one of CONTEXTS).
def speech_settings(purpose: str = "tour") -> dict:
    return {"model": _setting("NARRATION_MODEL", DEFAULT_MODEL), "voice": _setting("NARRATION_VOICE", DEFAULT_VOICE),
            "instructions": f"{CONTEXTS[purpose]}\n{_setting('NARRATION_STYLE', STYLE)}", "speed": SPEED}


# The same words in the same voice, style and speed always give the same audio, so this names its saved copy.
def narration_key(text: str, settings: dict | None = None) -> str:
    settings = settings or speech_settings()
    source = json.dumps([settings["model"], settings["voice"], settings["instructions"], settings.get("speed"), spoken(text)],
                        ensure_ascii=False)
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def synthesise(text: str, settings: dict | None = None) -> bytes:
    settings = settings or speech_settings()
    api_key = _setting("NARRATION_API_KEY", os.getenv("LLM_API_KEY", "").strip())
    if not api_key:
        raise SpeechError("The speech service is not configured.")
    try:
        timeout = max(2.0, min(float(_setting("NARRATION_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS))), 60.0))
    except ValueError:
        timeout = DEFAULT_TIMEOUT_SECONDS
    payload = {**settings, "input": spoken(text), "response_format": "mp3"}
    request = urllib.request.Request(
        _setting("NARRATION_API_URL", SPEECH_URL), data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=SSL_CONTEXT) as response:
            audio = response.read()
    except urllib.error.HTTPError as exc:
        print(f"Speech HTTP error {exc.code}: {exc.read().decode('utf-8', errors='replace')[:300]}", flush=True)
        raise SpeechError(f"The speech service returned HTTP error {exc.code}.") from exc
    except (TimeoutError, socket.timeout, urllib.error.URLError, ConnectionError) as exc:
        print(f"Speech call failed: {exc}", flush=True)
        raise SpeechError("The speech service could not be reached.") from exc
    if not audio:
        raise SpeechError("The speech service returned no audio.")
    print(f"Speech made: {len(text)} characters, {len(audio):,} bytes, {settings['model']}/{settings['voice']}", flush=True)
    return audio
