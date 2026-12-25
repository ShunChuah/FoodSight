import { useEffect, useMemo, useRef, useState } from "react";
import { CircleStop, ExternalLink, Mic, Send } from "lucide-react";
import "../../styles/chat.css";
import { narrator } from "../../services/narrator";
import { QUICK_QUERY_COUNT, quickQueries } from "../../../data/quickQueriesTemplate";

const MAX_MESSAGE_CHARACTERS = 1000;
const MIC_DENIED = "Please allow microphone access to use voice input.";
const VOICE_ERRORS = {
  "not-allowed": MIC_DENIED,
  "service-not-allowed": MIC_DENIED,
  "audio-capture": "No microphone was found. Check that one is connected and allowed in your system settings.",
  network: "Voice input couldn't reach this browser's speech service. Check your connection, or try Chrome or Edge.",
  "no-speech": "I didn't hear anything. Tap the mic and speak again.",
  "language-not-supported": "Voice input in English isn't available in this browser.",
};
const VOICE_FAILED = "Voice input stopped. Please try again.";
const MESSAGE_LIMIT_NOTICE = `Your message is too long. Please keep it under ${MAX_MESSAGE_CHARACTERS.toLocaleString("en-US")} characters.`;

function pickQuickQueries(list) {
  const shuffled = [...list];
  for (let i = shuffled.length - 1; i > 0; i -= 1) {
    const j = Math.floor(Math.random() * (i + 1));
    [shuffled[i], shuffled[j]] = [shuffled[j], shuffled[i]];
  }
  return shuffled.slice(0, QUICK_QUERY_COUNT);
}

function ChatInput({
  onSendQuery,
  quickReplies = [],
  showSuggestions,
  role = "diner",
  disabled = false,
}) {
  const queries = useMemo(() => pickQuickQueries(quickQueries[role]), [role]);
  const [input, setInput] = useState("");
  const [isRecording, setIsRecording] = useState(false);
  const [micPermissionTooltip, setMicPermissionTooltip] = useState("");
  const textareaRef = useRef(null);
  const recognitionRef = useRef(null);
  const isMessageEmpty = !input.trim();
  const isMessageTooLong = input.length > MAX_MESSAGE_CHARACTERS;
  const sendDisabled =
    disabled
    || isRecording
    || isMessageEmpty
    || isMessageTooLong;

  useEffect(() => {
    const textarea = textareaRef.current;
    if (!textarea) return;

    textarea.style.height = "auto";
    textarea.style.height = `${textarea.scrollHeight}px`;
  }, [input]);

  useEffect(
    () => () => {
      recognitionRef.current?.stop();
    },
    [],
  );

  const stopRecording = () => {
    recognitionRef.current?.stop();
    setIsRecording(false);
  };

  const handleSpeechToText = () => {
    if (isRecording) {
      stopRecording();
      return;
    }

    const SpeechRecognition =
      window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SpeechRecognition) {
      setMicPermissionTooltip(
        "Speech recognition is not supported in this browser.",
      );
      return;
    }

    const recognition = new SpeechRecognition();
    recognition.lang = "en-US";
    recognition.continuous = true;
    recognition.interimResults = false;
    recognition.maxAlternatives = 1;

    recognition.onresult = (event) => {
      const transcript = Array.from(event.results)
        .slice(event.resultIndex)
        .map((result) => result[0]?.transcript ?? "")
        .join(" ")
        .trim();

      if (!transcript) return;
      setInput((currentInput) =>
        [currentInput.trim(), transcript].filter(Boolean).join(" "),
      );
    };
    recognition.onerror = (event) => {
      console.error("Speech recognition failed", event.error);
      if (event.error !== "aborted") setMicPermissionTooltip(VOICE_ERRORS[event.error] ?? VOICE_FAILED);
      setIsRecording(false);
    };
    recognition.onend = () => {
      setIsRecording(false);
      recognitionRef.current = null;
    };

    try {
      narrator.interrupt();  // the mic must not hear the app's own voice
      recognition.start();
      recognitionRef.current = recognition;
      setMicPermissionTooltip("");
      setIsRecording(true);
    } catch (error) {
      console.error("Failed to start speech recognition", error);
      setMicPermissionTooltip(MIC_DENIED);
      recognitionRef.current = null;
      setIsRecording(false);
    }
  };

  const handleSuggestionClick = (query) => {
    stopRecording();
    setInput(query);
  };

  const handleSend = async () => {
    if (sendDisabled) return;
    const query = input.trim();
    setInput("");
    const sent = await onSendQuery(query);
    if (sent === false) setInput(query);
  };

  return (
    <div className="chat-bottom-section">
      {showSuggestions && (
        <div className="suggestion-box">
          <p>You might want to ask ...</p>

          <div className="suggestion-list">
            {queries.map((query, index) => (
              <button
                key={index}
                className="suggestion-btn"
                type="button"
                disabled={disabled}
                onClick={() => handleSuggestionClick(query)}
              >
                <span>{query}</span>
                <ExternalLink />
              </button>
            ))}
          </div>
        </div>
      )}

      {/* Open options sit above the input; a picked one stays in the answer card. */}
      {quickReplies.length > 0 && (
        <div className="quick-reply-actions is-open" role="group" aria-label="Suggested replies">
          {quickReplies.map((reply) => (
            <button className="quick-reply-button" key={reply} type="button" disabled={disabled}
              onClick={() => onSendQuery(reply)}>
              {reply}
            </button>
          ))}
        </div>
      )}

      <div className="chat-input-box">
        <textarea
          ref={textareaRef}
          rows={1}
          placeholder={
            isRecording ? "Listening..." : "Ask me about F&B related questions..."
          }
          value={input}
          onChange={(event) => setInput(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              handleSend();
            }
          }}
        />

        <div className="chat-input-actions">
          <span
            className={`voice-btn-wrapper ${
              micPermissionTooltip ? "has-tooltip" : ""
            }`}
            data-tooltip={micPermissionTooltip}
          >
            <button
              className={`voice-btn ${isRecording ? "recording" : ""}`}
              type="button"
              title={isRecording ? "Stop recording" : "Speech to text"}
              disabled={disabled && !isRecording}
              onClick={handleSpeechToText}
            >
              {isRecording ? <CircleStop /> : <Mic />}
            </button>
          </span>

          <span
            className={`send-btn-wrapper ${
              isMessageEmpty || isMessageTooLong ? "has-tooltip" : ""
            }`}
            data-tooltip={
              isMessageTooLong ? MESSAGE_LIMIT_NOTICE : "Please enter a message."
            }
          >
            <button
              className="send-btn"
              type="button"
              title={
                isMessageTooLong
                  ? MESSAGE_LIMIT_NOTICE
                  : isMessageEmpty
                    ? ""
                    : "Send"
              }
              onClick={handleSend}
              disabled={sendDisabled}
            >
              <Send />
            </button>
          </span>
        </div>
      </div>
    </div>
  );
}

export default ChatInput;
