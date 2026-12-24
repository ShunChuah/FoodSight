import { speechChunks } from "./voice.js";

const IDLE = Object.freeze({ answerId: null, status: "idle", error: "" });
export const UNSUPPORTED_SPEECH = "Read aloud isn’t supported in this browser.";
const TABLE_NOTE = "The table is on screen.";
// The first part is short so speech starts soon; the rest fill the speech service's lines (its 600-character limit).
const FIRST_PART = 200;
const PART = 600;

export function answerToSpeechText(answer = "") {
  if (typeof answer !== "string") return "";
  return answer
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/!?\[([^\]]+)\]\([^\n)]+\)/g, "$1")
    .replace(/\[R\d+\]/g, "")
    // A table is read as one short note; the text around it already says what it shows.
    .replace(/(?:^[ \t]*\|.*\|[ \t]*(?:\n|$))+/gm, `${TABLE_NOTE}\n`)
    // A heading set as a whole bold line ends like a sentence, so the voice pauses after it.
    .replace(/^[ \t]*\*\*[ \t]*([^*\n]*[^*\s])[ \t]*\*\*[ \t]*$/gm, (_, heading) => (/[.!?:]$/.test(heading) ? heading : `${heading}.`))
    .replace(/^\s*(?:#{1,6}\s+|[-*+]\s+|>\s*)/gm, "")
    .replace(/[*_`~]/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

export function answerParts(text) {
  const [first = ""] = speechChunks(text, FIRST_PART);
  const rest = text.slice(first.length).trim();
  return [first, ...(rest ? speechChunks(rest, PART) : [])].filter(Boolean);
}

// Reads one answer at a time through the app's shared voice (voice.js), part by part, fetching the next part while
// one plays. It is preparing until the first sound. The tour taking the voice pauses the reading where it was.
export function createAnswerSpeech(voice) {
  let snapshot = IDLE;
  let active = null;
  const listeners = new Set();
  const publish = (next) => {
    snapshot = next;
    listeners.forEach((listener) => listener());
  };

  const end = (session) => {
    if (active !== session) return;
    active = null;
    publish(IDLE);
  };

  // The tour took the voice: the part it cut off is read again from its start on resume.
  const cutOff = (session) => {
    if (active !== session) return;
    session.cut = true;
    if (snapshot.status !== "paused") publish({ ...snapshot, status: "paused" });
  };

  const stop = (answerId) => {
    if (answerId !== undefined && snapshot.answerId !== answerId) return;
    const session = active;
    active = null;
    if (session) voice.stop("answer");
    publish(IDLE);
  };

  const speakPart = (session) => {
    if (active !== session) return;
    if (session.index === session.parts.length) {
      end(session);
      return;
    }
    const next = () => {
      session.index += 1;
      speakPart(session);
    };
    Object.assign(session, { cut: false, sounding: false });
    const started = () => {
      if (active !== session) return;
      session.sounding = true;
      if (snapshot.status === "preparing") publish({ ...snapshot, status: "speaking" });
    };
    const options = { purpose: "answer", onStart: started, onStop: () => cutOff(session) };
    if (!voice.speak(session.parts[session.index], next, options)) {
      active = null;
      publish({ answerId: session.answerId, status: "idle", error: UNSUPPORTED_SPEECH });
      return;
    }
    voice.prepare(session.parts[session.index + 1], "answer");
  };

  const pause = () => {
    if (!active || snapshot.status === "paused") return;
    publish({ ...snapshot, status: "paused" });
    voice.pause("answer");
  };

  const resume = () => {
    const session = active;
    if (!session || snapshot.status !== "paused") return;
    publish({ ...snapshot, status: session.sounding && !session.cut ? "speaking" : "preparing" });
    if (session.cut) speakPart(session);
    else voice.resume("answer");
  };

  return {
    getSnapshot: () => snapshot,
    isSupported: () => voice.isSupported("answer"),
    subscribe: (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    stop,
    pause,
    toggle: (answerId, answer) => {
      if (active?.answerId === answerId) {
        // A click while the voice is still being prepared cancels it.
        if (snapshot.status === "preparing") stop(answerId);
        else if (snapshot.status === "paused") resume();
        else pause();
        return;
      }
      const text = answerToSpeechText(answer);
      if (!text) return;
      if (!voice.isSupported("answer")) {
        publish({ answerId, status: "idle", error: UNSUPPORTED_SPEECH });
        return;
      }
      stop();
      const session = { answerId, parts: answerParts(text), index: 0 };
      active = session;
      publish({ answerId, status: "preparing", error: "" });
      speakPart(session);
    },
  };
}
