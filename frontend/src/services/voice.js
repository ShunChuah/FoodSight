// The app's one voice, shared by the Cinematic AI tour and answers read aloud, so the two sound the same and never
// talk over each other. Each line is spoken by OpenAI's voice (gpt-4o-mini-tts, made and saved by the backend); if
// that fails, the browser's own voice reads it instead. A line that never reports its end still ends after a safe wait.
const STORAGE_KEY = "foodsight.tourVoice";
const MS_PER_WORD = 520;
const EXTRA_MS = 3000;
const FETCH_ALLOWANCE_MS = 15000;
const SILENT_LINE_MS = 4200;
// Some browsers cut a long utterance short, so the browser voice reads a line in pieces this long.
const BROWSER_PIECE = 220;

function browserSpeech() {
  if (typeof window === "undefined" || !window.speechSynthesis || typeof window.SpeechSynthesisUtterance !== "function") return null;
  return { synthesis: window.speechSynthesis, Utterance: window.SpeechSynthesisUtterance, language: document.documentElement.lang || "en-US" };
}

export function longestLineMs(text) {
  return text.trim().split(/\s+/).length * MS_PER_WORD + EXTRA_MS;
}

// Text in pieces of at most `maximum` characters, cut at a sentence end where one is not too early, else a space.
export function speechChunks(text, maximum) {
  const chunks = [];
  let remaining = text.trim();
  while (remaining.length > maximum) {
    const candidate = remaining.slice(0, maximum + 1);
    const sentenceEnd = [...candidate.matchAll(/[.!?](?=\s)/g)].at(-1)?.index;
    const wordEnd = candidate.lastIndexOf(" ");
    const end = sentenceEnd >= maximum / 3 ? sentenceEnd + 1 : wordEnd > 0 ? wordEnd : maximum;
    chunks.push(remaining.slice(0, end).trim());
    remaining = remaining.slice(end).trim();
  }
  if (remaining) chunks.push(remaining);
  return chunks;
}

// purpose: "tour" or "answer"; the backend reads each with its own context and limit.
export function createVoice({
  getEnvironment = browserSpeech,
  fetchLine = null,
  makeAudio = (url) => new Audio(url),
  audioUrl = (blob) => URL.createObjectURL(blob),
  wait = setTimeout,
  clear = clearTimeout,
} = {}) {
  let current = null;
  const failed = new Set();
  const lines = new Map();
  const cloudless = (purpose) => !fetchLine || failed.has(purpose);

  const browser = () => {
    try {
      return getEnvironment();
    } catch {
      return null;
    }
  };

  const silenceBrowser = () => {
    try {
      browser()?.synthesis.cancel();
    } catch {
      // The browser has already dropped its speech engine.
    }
  };

  const begin = (line) => {
    if (current !== line || line.started) return;
    line.started = true;
    line.onStart?.();
  };

  const arm = (line) => {
    clear(line.timer);
    line.timer = wait(line.finish, longestLineMs(line.text) + (line.ready ? 0 : FETCH_ALLOWANCE_MS));
  };

  // Stops the line playing, or only one of this purpose; a line stopped this way never calls its onEnd.
  const stop = (purpose) => {
    const line = current;
    if (!line || (purpose && line.purpose !== purpose)) return;
    current = null;
    clear(line.timer);
    if (line.audio) {
      line.audio.onended = null;
      line.audio.onerror = null;
      line.audio.onpause = null;
      line.audio.pause();
    }
    if (line.utterances.length) silenceBrowser();
  };

  // Something else needs quiet (another line, a new question, the mic, or the browser cutting the sound): the line
  // stops and its owner is told through onStop, so the tour pauses and an answer read aloud can resume later.
  const interrupt = () => {
    const line = current;
    stop();
    line?.onStop?.();
  };

  // The saved recording of a line, fetched once; null when the cloud voice can't be used. After one failure the
  // rest of the session reads that purpose in the browser voice, so a missing key or a limit never slows every line.
  const prepare = (text, purpose = "tour") => {
    if (cloudless(purpose) || !text) return Promise.resolve(null);
    const key = `${purpose}\n${text}`;
    if (!lines.has(key)) {
      lines.set(key, fetchLine(text, purpose).then(audioUrl).catch(() => {
        failed.add(purpose);
        lines.delete(key);
        return null;
      }));
    }
    return lines.get(key);
  };

  const speakInBrowser = (line) => {
    const environment = browser();
    if (!environment) {
      clear(line.timer);
      line.timer = wait(line.finish, SILENT_LINE_MS);
      return;
    }
    try {
      const pieces = speechChunks(line.text, BROWSER_PIECE);
      line.utterances = pieces.map((piece, index) => {
        const utterance = new environment.Utterance(piece);
        if (environment.language) utterance.lang = environment.language;
        utterance.onend = index === pieces.length - 1 ? line.finish : null;
        // Cancelled by something other than this app (which only cancels lines it has let go): an interruption.
        utterance.onerror = (event) => {
          if (!["interrupted", "canceled"].includes(event?.error)) line.finish();
          else if (current === line) interrupt();
        };
        return utterance;  // kept on the line: some browsers drop an unreferenced utterance before it ends
      });
      environment.synthesis.cancel();
      line.utterances.forEach((utterance) => environment.synthesis.speak(utterance));
      begin(line);
    } catch {
      line.finish();
    }
  };

  const playRecording = (line) => {
    const fallBack = () => {
      if (current !== line) return;
      line.audio = null;
      speakInBrowser(line);
    };
    try {
      const audio = makeAudio(line.url);
      line.audio = audio;
      audio.onended = line.finish;
      audio.onerror = fallBack;
      // The browser or the system pausing the sound (headphones out, a media key) is an interruption.
      audio.onpause = () => {
        if (current === line && !line.paused && !audio.ended) interrupt();
      };
      silenceBrowser();
      const playing = audio.play();
      if (playing?.then) playing.then(() => begin(line), fallBack);
      else begin(line);
    } catch {
      fallBack();
    }
  };

  const start = (line) => (line.url ? playRecording(line) : speakInBrowser(line));

  // onEnd runs once, when the line finishes or fails; onStart once, when its sound begins. onStop runs when the line
  // is interrupted; a line its owner stops calls neither.
  const speak = (text, onEnd, { purpose = "tour", onStart, onStop } = {}) => {
    interrupt();
    if (!text || (cloudless(purpose) && !browser())) return false;
    const line = { text, purpose, onStart, onStop, timer: null, audio: null, utterances: [], url: null, paused: false,
      ready: cloudless(purpose) };
    line.finish = () => {
      if (current !== line) return;
      current = null;
      clear(line.timer);
      onEnd();
    };
    current = line;
    arm(line);
    if (line.ready) {
      start(line);
    } else {
      prepare(text, purpose).then((url) => {
        if (current !== line) return;
        Object.assign(line, { url, ready: true });
        if (!line.paused) start(line);
      });
    }
    return true;
  };

  const pause = (purpose) => {
    const line = current;
    if (!line || line.paused || (purpose && line.purpose !== purpose)) return;
    line.paused = true;
    clear(line.timer);
    try {
      if (line.audio) line.audio.pause();
      else if (line.utterances.length) browser()?.synthesis.pause();
    } catch {
      // A broken speech engine leaves the line silent; stop or a new line still works.
    }
  };

  const resume = (purpose) => {
    const line = current;
    if (!line || !line.paused || (purpose && line.purpose !== purpose)) return;
    line.paused = false;
    arm(line);
    try {
      if (line.audio) line.audio.play()?.catch?.(line.finish);
      else if (line.utterances.length) browser()?.synthesis.resume();
      else if (line.ready) start(line);  // the recording arrived while paused
    } catch {
      line.finish();
    }
  };

  return {
    speak,
    stop,
    interrupt,
    pause,
    resume,
    prepare,
    isSupported: (purpose = "tour") => !cloudless(purpose) || Boolean(browser()),
    usesCloud: (purpose = "tour") => !cloudless(purpose),
  };
}

// The tour's narrator starts on; muting it is remembered in this browser.
export function voicePreference() {
  try {
    return window.localStorage.getItem(STORAGE_KEY) !== "off";
  } catch {
    return true;
  }
}

export function saveVoicePreference(on) {
  try {
    window.localStorage.setItem(STORAGE_KEY, on ? "on" : "off");
  } catch {
    // Private windows may block storage; the choice then lasts only for this tour.
  }
}
