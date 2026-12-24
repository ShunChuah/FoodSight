import { fetchNarration } from "../api/chatApi";
import { createAnswerSpeech } from "./answerSpeech";
import { createVoice } from "./voice";

// The one voice the app shares: a new tour line or answer read aloud always silences the last one.
export const narrator = createVoice({ fetchLine: fetchNarration });
export const answerSpeech = createAnswerSpeech(narrator);

if (import.meta.hot) import.meta.hot.dispose(() => narrator.stop());