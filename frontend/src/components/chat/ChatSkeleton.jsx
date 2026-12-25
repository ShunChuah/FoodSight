import "../../styles/chat.css";

function ChatSkeleton() {
  return (
    <div className="chat-skeleton" role="status" aria-label="Loading this chat">
      <div className="chat-skeleton-question">
        <div className="skeleton-line skeleton-line-long" />
      </div>
      <div className="ai-response-card ai-response-skeleton">
        <div className="skeleton-line skeleton-line-long" />
        <div className="skeleton-line skeleton-line-long" />
        <div className="skeleton-line chat-skeleton-short" />
      </div>
    </div>
  );
}

export default ChatSkeleton;
