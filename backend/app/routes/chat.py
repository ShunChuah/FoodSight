import asyncio
from uuid import uuid4
import json
import queue
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from time import perf_counter

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from ..auth.backend import current_user
from ..auth.models import User
from ..rate_limit import chat_limiter, limit_chat
from ..services.insight_generation.tour_script import script_version, tour_kind, tour_steps, write_tour_script
from ..database import get_db
from ..model import (
    ChatHistory,
    ChatMessage,
    ChatMessageFailure,
    ChatMessageGraphJob,
    ChatMessageMap,
    ChatMessageQuickReplies,
    ChatMessageTour,
    ChatQueryState,
)
from ..schemas import (
    ChatCreate,
    ChatListResponse,
    ChatPinRequest,
    ChatPreflightRequest,
    ChatPreflightResponse,
    ChatRead,
    ChatSummary,
    ChatRenameRequest,
    ChatSendRequest,
    ChatSendResponse,
    DeleteChatResponse,
    GraphEvidenceRead,
    TourScriptRead,
    TourScriptRequest,
)
from ..services.shared.progress import TurnCancelled, check_cancelled, tracking
from ..services.chatbot.graph_jobs import graph_status, start_graph_job
from ..services.chatbot.pipeline import (
    NOT_RECORDED,
    AssistantTurn,
    assess_query_guardrails,
    format_conversation_context,
    generate_assistant_response,
    get_response_budget_seconds,
)
from ..services.chatbot.preflight_token import (
    create_guardrail_token,
    verify_guardrail_token,
)
from ..services.chatbot.titles import (
    GENERIC_TITLES,
    create_temporary_chat_title,
    generated_title,
)
from ..services.shared.diagnostics import (
    log_request_summary,
    log_timing,
    timing_token_fields,
    trace_request,
)
from ..services.shared.config import app_timezone
from ..services.shared.messages import response as user_response

# Every route needs a verified user and only sees that user's chats.
router = APIRouter(prefix="/chats", tags=["chats"])


# One streamed turn the user can stop: whichever of its answer and its stop claims it first is saved.
class ActiveTurn:
    def __init__(self, user_id: int):
        self.user_id = user_id
        self.cancel = threading.Event()
        self.stopped = threading.Event()
        self._owner: str | None = None
        self._lock = threading.Lock()

    def claim(self, who: str) -> bool:
        with self._lock:
            self._owner = self._owner or who
            return self._owner == who


ACTIVE_TURNS: dict[str, ActiveTurn] = {}
STREAM_POLL_SECONDS = 0.5
TITLE_GENERATED = "title_generated"
SEARCH_STATE = "search"
PENDING_QUESTION = "pending_question"


def get_display_timezone():
    return app_timezone()


def to_display_time(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(get_display_timezone())


def format_date(value: datetime) -> str:
    return to_display_time(value).strftime("%d %b %Y")


def format_time(value: datetime) -> str:
    return to_display_time(value).strftime("%I:%M %p").lstrip("0")


def serialize_message(message: ChatMessage):
    base = {
        "id": message.id,
        "type": message.role,
        "createdAt": message.created_at,
    }

    if message.role == "user":
        return {**base, "text": message.content}

    return {
        **base,
        "answer": message.content,
        "mapImage": message.map_image,
        "mapData": message.map_snapshot.data if message.map_snapshot else None,
        "graphData": message.graph_snapshot.data if message.graph_snapshot else None,
        "graphStatus": graph_status(message),
        "quickReplies": message.quick_replies.replies if message.quick_replies else [],
        "failure": message.failure.reason if message.failure else None,
    }


def get_ordered_messages(chat: ChatHistory) -> list[ChatMessage]:
    # Older user/assistant pairs can share a timestamp; ids keep insertion order, so they break ties everywhere.
    return sorted(
        chat.messages,
        key=lambda message: (message.created_at, message.id),
    )


def get_session_timestamp(chat: ChatHistory) -> datetime:
    first_user_message = next(
        (
            message
            for message in get_ordered_messages(chat)
            if message.role == "user"
        ),
        None,
    )
    if first_user_message:
        return first_user_message.created_at

    ordered_messages = get_ordered_messages(chat)
    first_message = ordered_messages[0] if ordered_messages else None
    return first_message.created_at if first_message else chat.created_at


def _summary(chat: ChatHistory, started_at: datetime) -> ChatSummary:
    return ChatSummary(id=chat.id, title=chat.title, date=format_date(started_at), time=format_time(started_at),
                       pinned=chat.pinned, createdAt=chat.created_at, updatedAt=chat.updated_at or chat.created_at,
                       startedAt=started_at)


def serialize_chat(chat: ChatHistory) -> ChatRead:
    session_timestamp = get_session_timestamp(chat)
    return ChatRead(
        **_summary(chat, session_timestamp).model_dump(),
        messages=[
            serialize_message(message)
            for message in get_ordered_messages(chat)
        ],
    )


def get_chat_or_404(db: Session, chat_id: int, user_id: int) -> ChatHistory:
    # Another user's chat is reported as not found, so chat ids reveal nothing.
    chat = db.scalar(
        select(ChatHistory)
        .where(ChatHistory.id == chat_id, ChatHistory.user_id == user_id)
        .options(
            selectinload(ChatHistory.messages).selectinload(ChatMessage.map_snapshot),
            selectinload(ChatHistory.messages).selectinload(ChatMessage.quick_replies),
            selectinload(ChatHistory.messages).selectinload(ChatMessage.failure),
            selectinload(ChatHistory.messages).selectinload(ChatMessage.graph_snapshot),
            selectinload(ChatHistory.messages).selectinload(ChatMessage.graph_job),
            selectinload(ChatHistory.query_state),
        )
    )
    if not chat:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=user_response("interface.chat_not_found"),
        )
    return chat


def title_generated(chat: ChatHistory | None) -> bool:
    return bool(chat and chat.query_state and chat.query_state.state.get(TITLE_GENERATED))


def title_needed(chat: ChatHistory, first_turn: bool) -> bool:
    if title_generated(chat):
        return False
    if first_turn:
        return True
    first_question = next((m.content for m in get_ordered_messages(chat) if m.role == "user"), "")
    return chat.title == create_temporary_chat_title(first_question) or chat.title in GENERIC_TITLES


def build_llm_messages(
    chat: ChatHistory,
    user_text: str | None = None,
) -> list[dict[str, str]]:
    messages = []
    failed = {message.id for pair in _failed_pairs(chat) for message in pair}

    for message in get_ordered_messages(chat):
        # A failed answer and its question say nothing about what the user wants next.
        if message.id in failed:
            continue
        messages.append(
            {
                "role": "assistant" if message.role == "assistant" else "user",
                "content": message.content,
            }
        )

    if user_text is not None:
        messages.append({"role": "user", "content": user_text})
    return messages


# Each failed answer with the question it answered.
def _failed_pairs(chat: ChatHistory) -> list[tuple[ChatMessage, ...]]:
    ordered = get_ordered_messages(chat)
    pairs = []
    for index, message in enumerate(ordered):
        if message.role == "assistant" and message.failure:
            question = ordered[index - 1] if index and ordered[index - 1].role == "user" else None
            pairs.append((question, message) if question else (message,))
    return pairs


def build_location_context(payload: ChatSendRequest) -> str:
    if payload.location_name:
        return f"User location area: {payload.location_name.strip()}"
    if payload.latitude is not None and payload.longitude is not None:
        return (
            "User browser coordinates: "
            f"latitude {payload.latitude:.6f}, longitude {payload.longitude:.6f}"
        )
    return "No location context provided."


@router.get("", response_model=ChatListResponse)
def list_chat_histories(
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> ChatListResponse:
    def first(*conditions):
        return (select(func.min(ChatMessage.created_at)).where(ChatMessage.chat_id == ChatHistory.id, *conditions)
                .scalar_subquery())

    first_question = first(ChatMessage.role == "user")
    started = func.coalesce(first_question, first(), ChatHistory.created_at, type_=ChatHistory.created_at.type)
    rows = db.execute(
        select(ChatHistory, started)
        .where(ChatHistory.user_id == user.id)
        .order_by(
            ChatHistory.pinned.desc(),
            first_question.desc().nullslast(),
            ChatHistory.created_at.desc(),
            ChatHistory.id.desc(),
        )
    ).all()
    return ChatListResponse(chats=[_summary(chat, started_at) for chat, started_at in rows])


@router.post("", response_model=ChatRead, status_code=status.HTTP_201_CREATED)
def create_chat_history(
    payload: ChatCreate,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> ChatRead:
    title = payload.title.strip() if payload.title else "New Chat"
    chat = ChatHistory(title=title, user_id=user.id)

    db.add(chat)
    db.commit()
    db.refresh(chat)

    return serialize_chat(chat)


# Rule-based screen; its decisionToken lets /messages skip screening again.
@router.post("/preflight", response_model=ChatPreflightResponse)
@trace_request
def preflight_message(
    payload: ChatPreflightRequest,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> ChatPreflightResponse:
    user_text = payload.message.strip()
    if not user_text:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=user_response("interface.empty_message"),
        )

    chat = get_chat_or_404(db, payload.chat_id, user.id) if payload.chat_id else None
    prior_messages = build_llm_messages(chat) if chat else []
    decision = assess_query_guardrails(user_text, format_conversation_context(prior_messages))
    response = ChatPreflightResponse(
        status=decision.status,
        isFnb=decision.scope == "fnb",
        scope=decision.scope,
        message=decision.message,
        locationRequired=decision.location_required,
        detectedLocation=decision.detected_location,
        traceId=timing_token_fields()["trace_id"],
        decisionToken=create_guardrail_token(user_text, payload.chat_id, decision),
    )
    return response


@router.get("/{chat_id}", response_model=ChatRead)
def get_chat_history(
    chat_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> ChatRead:
    return serialize_chat(get_chat_or_404(db, chat_id, user.id))


@router.post("/messages", response_model=ChatSendResponse, dependencies=[Depends(limit_chat)])
@trace_request
def send_message(
    payload: ChatSendRequest,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> ChatSendResponse:
    return _send_message(payload, db, user)


@router.post("/messages/stream", dependencies=[Depends(limit_chat)])
def stream_message(
    request: Request,
    payload: ChatSendRequest,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> StreamingResponse:
    if not payload.message.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=user_response("interface.empty_message"),
        )
    if payload.chat_id:
        get_chat_or_404(db, payload.chat_id, user.id)
    events: queue.Queue = queue.Queue()
    owner, bind = SimpleNamespace(id=user.id), db.get_bind()
    turn = ActiveTurn(user.id)
    turn_id = uuid4().hex
    ACTIVE_TURNS[turn_id] = turn

    @trace_request
    def work() -> None:
        try:
            # Own session: the request's session can close before the stream ends.
            with Session(bind=bind) as session, tracking(
                    lambda stage, detail: events.put({"type": "stage", "stage": stage, "detail": detail}), turn.cancel):
                sent = _send_message(payload, session, owner,
                                     on_answer=lambda text: events.put({"type": "answer", "text": text}),
                                     claim=lambda: turn.claim("answer"))
            events.put({"type": "done", **jsonable_encoder(sent)})
        except TurnCancelled:
            print("Chat message stopped; the answer was not saved.", flush=True)
        except HTTPException as exc:
            events.put({"type": "error", "status": exc.status_code, "detail": exc.detail})
        except Exception as exc:
            print(f"Streamed chat message failed: {exc}", flush=True)
            events.put({"type": "error", "status": 500, "detail": user_response("errors.unexpected")})
        finally:
            events.put(None)

    threading.Thread(target=work, name="chat-send", daemon=True).start()

    def save_stopped() -> dict:
        with Session(bind=bind) as session:
            stopped = AssistantTurn(user_response("errors.stopped"), failure="stopped")
            return {"type": "done", **jsonable_encoder(_send_message(payload, session, owner, fixed_turn=stopped))}

    async def lines():
        try:
            yield json.dumps({"type": "started", "turn": turn_id}) + "\n"
            while True:
                # Stop: the question is kept with an interrupted answer, sent now rather than after the model.
                if turn.stopped.is_set() and turn.claim("stopped"):
                    yield json.dumps(await asyncio.to_thread(save_stopped), ensure_ascii=False, default=str) + "\n"
                    return
                try:
                    event = await asyncio.to_thread(events.get, True, STREAM_POLL_SECONDS)
                except queue.Empty:
                    if await request.is_disconnected():
                        return
                    continue
                if event is None:
                    # A stop that came as the answer finished: the answer was dropped, so the stop is saved.
                    if turn.stopped.is_set() and turn.claim("stopped"):
                        yield json.dumps(await asyncio.to_thread(save_stopped), ensure_ascii=False, default=str) + "\n"
                    return
                yield json.dumps(event, ensure_ascii=False, default=str) + "\n"
        finally:
            # Stopped, or the browser stopped reading: no more model calls are made for this turn.
            turn.cancel.set()
            ACTIVE_TURNS.pop(turn_id, None)

    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/turns/{turn_id}/stop", status_code=status.HTTP_204_NO_CONTENT)
def stop_turn(turn_id: str, user: User = Depends(current_user)) -> None:
    turn = ACTIVE_TURNS.get(turn_id)
    if turn is None or turn.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=user_response("interface.turn_not_found"))
    turn.stopped.set()
    turn.cancel.set()


# fixed_turn saves that reply without generating one (a stopped answer); claim is asked before saving, so a stopped
# turn and its late answer are never both saved.
def _send_message(payload: ChatSendRequest, db: Session, user, on_answer=None,
                  fixed_turn: AssistantTurn | None = None, claim=None) -> ChatSendResponse:
    send_started_at = perf_counter()
    user_text = payload.message.strip()
    if not user_text:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=user_response("interface.empty_message"),
        )

    guardrail_started_at = perf_counter()
    prior_chat = get_chat_or_404(db, payload.chat_id, user.id) if payload.chat_id else None
    preflight_decision = verify_guardrail_token(payload.preflight_token, user_text, payload.chat_id)
    guardrail_source = "token"
    if not preflight_decision and fixed_turn is None:
        guardrail_source = "reassessed"
        prior_messages = build_llm_messages(prior_chat) if prior_chat else []
        preflight_decision = assess_query_guardrails(user_text, format_conversation_context(prior_messages))
    log_timing("chat.send.guardrails", guardrail_started_at, source=guardrail_source)

    session_title = create_temporary_chat_title(user_text)
    first_turn = not payload.chat_id or not prior_chat.messages
    if payload.chat_id:
        chat = prior_chat
        if not chat.messages:
            chat.title = session_title
    else:
        chat = ChatHistory(title=session_title, user_id=user.id)
    wants_title = title_needed(chat, first_turn)

    llm_messages = build_llm_messages(chat, user_text)
    saved_state = chat.query_state.state if chat.query_state else {}
    now = datetime.now(timezone.utc)

    try:
        turn = fixed_turn or generate_assistant_response(
            llm_messages,
            build_location_context(payload),
            payload.location_permission_denied,
            preflight_decision,
            deadline=send_started_at + get_response_budget_seconds(),
            title_needed=wants_title,
            chat_state=saved_state.get(SEARCH_STATE),
            on_answer=on_answer,
            pending_question=saved_state.get(PENDING_QUESTION, NOT_RECORDED),
        )
    except TurnCancelled:
        raise
    except Exception as exc:
        print(f"Assistant response generation failed: {exc}", flush=True)
        turn = AssistantTurn(user_response("errors.unexpected"), failure="unexpected")
    # Stopped while the answer was being written: the stop saves the turn instead.
    if fixed_turn is None:
        check_cancelled()
    if claim is not None and not claim():
        raise TurnCancelled()
    title = generated_title(turn.chat_title, user_text) if wants_title else None
    if title:
        chat.title = title

    assistant_created_at = max(
        datetime.now(timezone.utc),
        now + timedelta(microseconds=1),
    )

    persist_started_at = perf_counter()
    if not payload.chat_id:
        db.add(chat)
        db.flush()

    user_message = ChatMessage(
        chat_id=chat.id,
        role="user",
        content=user_text,
        created_at=now,
    )
    assistant_message = ChatMessage(
        chat_id=chat.id,
        role="assistant",
        content=turn.answer,
        map_snapshot=ChatMessageMap(data=turn.map_data) if turn.map_data is not None else None,
        graph_job=ChatMessageGraphJob(status="pending") if turn.build_graph else None,
        quick_replies=ChatMessageQuickReplies(replies=turn.quick_replies) if turn.quick_replies else None,
        failure=ChatMessageFailure(reason=turn.failure) if turn.failure else None,
        created_at=assistant_created_at,
    )
    # Try again replaces the failed answer and its question, in the same commit as the new turn.
    if payload.retry_of is not None and payload.chat_id:
        for pair in _failed_pairs(chat):
            if pair[-1].id == payload.retry_of:
                for message in pair:
                    db.delete(message)

    # Saved every turn, so the next turn knows if a question is pending.
    updates = {**({TITLE_GENERATED: True} if title else {}),
               **({SEARCH_STATE: turn.state} if turn.state is not None else {}),
               PENDING_QUESTION: turn.pending}
    if updates:
        if chat.query_state:
            chat.query_state.state = {**chat.query_state.state, **updates}
        else:
            chat.query_state = ChatQueryState(state=updates)

    chat.updated_at = assistant_created_at
    db.add(user_message)
    db.add(assistant_message)
    db.commit()
    db.refresh(chat)
    db.refresh(user_message)
    db.refresh(assistant_message)

    chat = get_chat_or_404(db, chat.id, user.id)
    response = ChatSendResponse(
        chat=serialize_chat(chat),
        userMessage=serialize_message(user_message),
        assistantMessage=serialize_message(assistant_message),
    )
    if turn.build_graph:
        start_graph_job(assistant_message.id, turn.build_graph)
    log_timing("chat.send.persist", persist_started_at)
    log_request_summary(user_text)
    return response


@router.get("/{chat_id}/messages/{message_id}/graph", response_model=GraphEvidenceRead)
def get_graph_evidence(
    chat_id: int,
    message_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> GraphEvidenceRead:
    message = db.scalar(
        select(ChatMessage)
        .join(ChatHistory)
        .where(ChatMessage.id == message_id, ChatMessage.chat_id == chat_id, ChatHistory.user_id == user.id)
        .options(selectinload(ChatMessage.graph_snapshot), selectinload(ChatMessage.graph_job))
    )
    if not message:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=user_response("interface.chat_not_found"),
        )
    return GraphEvidenceRead(
        graphStatus=graph_status(message),
        graphData=message.graph_snapshot.data if message.graph_snapshot else None,
    )



# The Cinematic AI tour's words for one answer, tied to the question. Written by the model the first time Play is
# pressed and kept, so replays are free. Steps the model can't cover keep the app's own wording.
@router.post("/{chat_id}/messages/{message_id}/tour", response_model=TourScriptRead)
def get_tour_script(
    chat_id: int,
    message_id: int,
    payload: TourScriptRequest,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> TourScriptRead:
    message = db.scalar(
        select(ChatMessage)
        .join(ChatHistory)
        .where(ChatMessage.id == message_id, ChatMessage.chat_id == chat_id, ChatHistory.user_id == user.id,
               ChatMessage.role == "assistant")
        .options(selectinload(ChatMessage.map_snapshot))
    )
    if not message:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=user_response("interface.chat_not_found"))
    saved = db.get(ChatMessageTour, message_id)
    version = script_version()
    if saved and saved.data.get("version") == version and set(payload.steps) <= set(saved.data.get("requested", [])):
        return TourScriptRead(steps=saved.data.get("steps", {}), source="saved")
    # Each new script is one model call, so it counts towards the chat limit.
    if chat_limiter.hit(f"user:{user.id}"):
        return TourScriptRead(source="limited")

    map_data = message.map_snapshot.data if message.map_snapshot else None
    steps = tour_steps(map_data, payload.steps)
    questions = db.scalars(
        select(ChatMessage.content)
        .where(ChatMessage.chat_id == chat_id, ChatMessage.role == "user", ChatMessage.id < message_id)
        .order_by(ChatMessage.id.desc())
        .limit(3)
    ).all()[::-1]
    script = write_tour_script(list(questions), message.content, steps, tour=tour_kind(map_data) or "picks")
    if not script:
        return TourScriptRead(source="none")
    data = {"requested": list(dict.fromkeys(payload.steps)), "steps": script, "version": version}
    if saved:
        saved.data = data
    else:
        db.add(ChatMessageTour(message_id=message_id, data=data))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()  # Another request saved this answer's tour first.
    return TourScriptRead(steps=script, source="model")


@router.patch("/{chat_id}/title", response_model=ChatRead)
def rename_chat_history(
    chat_id: int,
    payload: ChatRenameRequest,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> ChatRead:
    title = payload.title.strip()
    if not title:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=user_response("interface.empty_title"),
        )

    chat = get_chat_or_404(db, chat_id, user.id)
    chat.title = title
    chat.updated_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(chat)

    return serialize_chat(chat)


@router.patch("/{chat_id}/pin", response_model=ChatRead)
def update_chat_pin(
    chat_id: int,
    payload: ChatPinRequest,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> ChatRead:
    chat = get_chat_or_404(db, chat_id, user.id)
    chat.pinned = payload.pinned
    chat.updated_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(chat)

    return serialize_chat(chat)


@router.delete("/{chat_id}", response_model=DeleteChatResponse)
def delete_chat_history(
    chat_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> DeleteChatResponse:
    chat = get_chat_or_404(db, chat_id, user.id)

    db.delete(chat)
    db.commit()

    return DeleteChatResponse(deleted=True, chatId=chat_id)
