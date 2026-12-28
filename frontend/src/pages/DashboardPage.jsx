import { useCallback, useEffect, useRef, useState } from "react";
import Sidebar from "../components/sidebar/Sidebar";
import ClosedSidebar from "../components/sidebar/ClosedSidebar";
import ChatArea from "../components/chat/ChatArea";
import Settings from "../components/modals/Settings";
import Profile from "../components/modals/Profile";
import ChangePassword from "../components/modals/ChangePassword";
import MySubmissions from "../components/business/MySubmissions";
import RegisterBusiness from "../components/business/RegisterBusiness";
import { asFlags, emptyBusinessForm, formForEditing, loadBusinessOptions, sectionStep } from "../services/businessForm";
import { getMySubmissions, sendSubmission } from "../api/businessApi";
import { deleteChatBatch } from "../services/deleteChatBatch";
import { loadShowGraphEvidence, saveShowGraphEvidence } from "../services/detailsPresentation";
import { pendingGraphs, waitForGraph, withGraphEvidence } from "../services/pendingGraphs";
import {
  createChatHistory,
  deleteChatHistory,
  stopChatTurn,
  fetchChatHistories,
  fetchChatHistory,
  fetchGraphEvidence,
  preflightChatMessage,
  renameChatHistory,
  sendChatMessage,
  updateChatPin,
} from "../api/chatApi";
import { fetchThemePreference, saveThemePreference } from "../api/preferencesApi";
import { useTheme } from "../context/ThemeContext.jsx";
import { nextStage } from "../services/processingSteps";
import { failureFor, sendFailure } from "../services/submitChatQuery";
import Notice from "../components/Notice";
import "../styles/dashboard.css";

function DashboardPage() {
  const { theme, setTheme } = useTheme();
  const darkMode = theme === "dark";
  const themeChangedRef = useRef(false);
  const setDarkMode = (next) => {
    const nextTheme = (typeof next === "function" ? next(darkMode) : next) ? "dark" : "light";
    themeChangedRef.current = true;
    setTheme(nextTheme);
    saveThemePreference(nextTheme).catch((error) => console.error("Failed to save theme", error));
  };
  const [showGraphEvidence, setShowGraphEvidence] = useState(loadShowGraphEvidence);
  const [sidebarOpen, setSidebarOpen] = useState(true);
  // The one open account dialog: "settings", "profile", "password", or null.
  const [openDialog, setOpenDialog] = useState(null);
  const [shouldFocusSearch, setShouldFocusSearch] = useState(false);
  // "chat", "register-business" or "submissions". The draft lives here so it survives switching to a chat and back.
  const [mainView, setMainView] = useState("chat");
  const [businessForm, setBusinessForm] = useState(emptyBusinessForm);
  const [businessStep, setBusinessStep] = useState(0);
  // The user's own submissions (GET /business/submissions), read when Submissions opens.
  // Each opening of Submissions (or Try again) is a new request; the page shows loading until it answers
  const [submissionsRequest, setSubmissionsRequest] = useState(0);
  const [submissionsLoaded, setSubmissionsLoaded] = useState({ request: -1, state: "loading", list: [] });
  const submissionsState = submissionsLoaded.request === submissionsRequest ? submissionsLoaded.state : "loading";
  const mySubmissions = submissionsLoaded.list;
  // The rejected submission being fixed, with its flags as the form shows them (asFlags)
  const [resubmitting, setResubmitting] = useState(null);
  // True once a registration was sent: the next Register Business starts an empty form
  const businessSentRef = useRef(false);
  // Bumped on Resubmit so the form remounts with the saved answers.
  const [businessKey, setBusinessKey] = useState(0);
  const [chats, setChats] = useState([]);
  const [isLoadingChats, setIsLoadingChats] = useState(true);
  const [openFailedId, setOpenFailedId] = useState(null);
  const [openAttempt, setOpenAttempt] = useState(0);
  const [selectedChatId, setSelectedChatId] = useState(null);
  const [isSending, setIsSending] = useState(false);
  const [pendingQuery, setPendingQuery] = useState("");
  const [pendingChatId, setPendingChatId] = useState(null);
  const [streamingAnswer, setStreamingAnswer] = useState("");
  const [processingStage, setProcessingStage] = useState(null);
  const [retryingMessageId, setRetryingMessageId] = useState(null);
  const [isStopping, setIsStopping] = useState(false);
  const [failedSend, setFailedSend] = useState(null);
  const [chatLoadFailed, setChatLoadFailed] = useState(false);
  const [chatLoadAttempt, setChatLoadAttempt] = useState(0);
  const [notice, setNotice] = useState("");
  const closeNotice = useCallback(() => setNotice(""), []);
  const retryOfRef = useRef(null);
  const isSendingRef = useRef(false);
  const stopRef = useRef(null);
  const preflightRef = useRef(null);
  const draftChatIdRef = useRef(null);

  const getChatSortTime = (chat) => {
    const firstUserMessage = chat.messages?.find(
      (message) => message.type === "user",
    );

    return new Date(firstUserMessage?.createdAt ?? chat.startedAt ?? chat.createdAt).getTime();
  };

  const withMessages = useCallback((loaded) => {
    setChats((previous) => previous.map((chat) => (chat.id === loaded.id && !chat.messages ? { ...chat, ...loaded } : chat)));
  }, []);

  const selectedChat = chats.find((chat) => chat.id === selectedChatId) ?? null;
  const needsMessages = selectedChat !== null && !selectedChat.messages;
  useEffect(() => {
    if (!needsMessages) return undefined;
    let ignore = false;
    fetchChatHistory(selectedChatId).then(
      (loaded) => { if (!ignore) withMessages(loaded); },
      (error) => {
        console.error("Failed to load the chat", error);
        if (!ignore) setOpenFailedId(selectedChatId);
      },
    );
    return () => { ignore = true; };
  }, [needsMessages, selectedChatId, openAttempt, withMessages]);

  const replaceChat = (savedChat) => {
    setChats((prevChats) => {
      const nextChats = [
        savedChat,
        ...prevChats.filter((chat) => chat.id !== savedChat.id),
      ];

      return nextChats.sort((a, b) => {
        if (a.pinned !== b.pinned) return a.pinned ? -1 : 1;
        return getChatSortTime(b) - getChatSortTime(a);
      });
    });
  };

  useEffect(() => {
    let ignore = false;

    async function loadChatHistories() {
      try {
        const savedChats = await fetchChatHistories();
        if (!ignore) {
          setChats(savedChats);
          setChatLoadFailed(false);
          if (savedChats[0]) fetchChatHistory(savedChats[0].id).then(withMessages, () => {});
        }
      } catch (error) {
        console.error("Failed to load chat histories", error);
        // Shown in the sidebar with Retry, so an empty list is never mistaken for having no chats.
        if (!ignore) setChatLoadFailed(true);
      } finally {
        if (!ignore) {
          setIsLoadingChats(false);
        }
      }
    }

    loadChatHistories();

    return () => {
      ignore = true;
    };
  }, [chatLoadAttempt, withMessages]);

  const handleRetryChatLoad = () => {
    setChatLoadFailed(false);
    setIsLoadingChats(true);
    setChatLoadAttempt((attempt) => attempt + 1);
  };

  const pendingGraphKey = pendingGraphs(chats)
    .map(({ chatId, messageId }) => `${chatId}:${messageId}`)
    .join(",");
  useEffect(() => {
    if (!pendingGraphKey) return undefined;
    const controller = new AbortController();
    for (const key of pendingGraphKey.split(",")) {
      const [chatId, messageId] = key.split(":").map(Number);
      waitForGraph(() => fetchGraphEvidence(chatId, messageId), { signal: controller.signal })
        .then((result) => {
          if (result) setChats((previous) => withGraphEvidence(previous, chatId, messageId, result));
        });
    }
    return () => controller.abort();
  }, [pendingGraphKey]);

  // Apply the account's saved theme after login, unless the user already switched it on this page.
  useEffect(() => {
    let ignore = false;

    fetchThemePreference()
      .then((savedTheme) => {
        if (!ignore && savedTheme && !themeChangedRef.current) setTheme(savedTheme);
      })
      .catch((error) => console.error("Failed to load theme", error));

    return () => {
      ignore = true;
    };
  }, [setTheme]);

  const handlePrepareQuery = async (query) => {
    setIsSending(true);
    setPendingChatId(selectedChatId);
    setPendingQuery(query);

    let chatId = selectedChatId;
    if (chatId === null) {
      const draftChat = await createChatHistory("New Chat");
      draftChatIdRef.current = draftChat.id;
      chatId = draftChat.id;
      replaceChat(draftChat);
      setSelectedChatId(draftChat.id);
    }

    setPendingChatId(chatId);

    const decision = await preflightChatMessage({
      chatId,
      message: query,
    });
    preflightRef.current = { query, decision, chatId };
    return decision;
  };

  const handleSendQuery = async (
    query,
    location = null,
    locationPermissionDenied = false,
  ) => {
    if (!query.trim() || isSendingRef.current) return;

    isSendingRef.current = true;
    setIsSending(true);
    const chatId =
      preflightRef.current?.chatId
      ?? draftChatIdRef.current
      ?? selectedChatId;
    setPendingChatId(chatId);
    setPendingQuery(query);
    const controller = new AbortController();
    stopRef.current = { controller, turnId: null };
    try {
      const preflight =
        preflightRef.current?.query === query
          ? preflightRef.current.decision
          : null;
      const sendPromise = sendChatMessage({
        chatId,
        message: query,
        location,
        locationPermissionDenied,
        preflight,
        onAnswer: setStreamingAnswer,
        onStage: (event) => setProcessingStage((previous) => nextStage(previous, event)),
        signal: controller.signal,
        retryOf: retryOfRef.current,
        onStarted: (turnId) => {
          if (stopRef.current?.controller === controller) stopRef.current.turnId = turnId;
        },
      });

      const savedChat = await sendPromise;
      replaceChat(savedChat);
      setSelectedChatId(savedChat.id);
    } catch (error) {
      // A new chat made just for this question would be left empty, so it goes too.
      const started = Boolean(stopRef.current?.turnId);
      if (!started && chatId !== null && chatId === draftChatIdRef.current) {
        setChats((prevChats) => prevChats.filter((chat) => chat.id !== chatId));
        setSelectedChatId(null);
        deleteChatHistory(chatId).catch((deleteError) => console.error("Failed to remove the empty chat", deleteError));
      }
      if (controller.signal.aborted) return;
      console.error("Failed to save chat message", error);
      setFailedSend(sendFailure(query, error, chatId, started ? null : draftChatIdRef.current));
      throw error;
    } finally {
      stopRef.current = null;
      setIsStopping(false);
      retryOfRef.current = null;
      setRetryingMessageId(null);
      setProcessingStage(null);
      preflightRef.current = null;
      draftChatIdRef.current = null;
      isSendingRef.current = false;
      setIsSending(false);
      setPendingQuery("");
      setPendingChatId(null);
      setStreamingAnswer("");
    }
  };

  // Asks the server to stop, so the question stays in the chat as interrupted; if it can't be reached, the
  // stream is dropped instead and nothing is kept.
  const handleStopQuery = () => {
    const active = stopRef.current;
    if (!active || isStopping) return;
    setIsStopping(true);
    if (!active.turnId) {
      active.controller.abort();
      return;
    }
    stopChatTurn(active.turnId).catch(() => active.controller.abort());
  };

  // Try again on a failed answer: the next send replaces it, and it is hidden meanwhile.
  const handleRetryQuery = (messageId) => {
    retryOfRef.current = messageId;
    setRetryingMessageId(messageId);
  };

  useEffect(() => {
    if (submissionsRequest === 0) return undefined;
    let alive = true;
    // The lists name facility groups in the flags
    Promise.all([getMySubmissions(), loadBusinessOptions().catch(() => null)]).then(
      ([found]) => { if (alive) setSubmissionsLoaded({ request: submissionsRequest, state: "ready", list: found }); },
      () => { if (alive) setSubmissionsLoaded((previous) => ({ ...previous, request: submissionsRequest, state: "error" })); },
    );
    return () => { alive = false; };
  }, [submissionsRequest]);

  const openSubmissions = () => {
    setSubmissionsRequest((previous) => previous + 1);
    setMainView("submissions");
  };

  const openRegisterBusiness = () => {
    if (businessSentRef.current) {
      businessSentRef.current = false;
      setBusinessForm(emptyBusinessForm());
      setBusinessStep(0);
      setResubmitting(null);
      setBusinessKey((previous) => previous + 1);
    }
    setMainView("register-business");
  };

  const handleResubmit = async (submission) => {
    await loadBusinessOptions().catch(() => null);
    const flags = asFlags(submission.issues);
    businessSentRef.current = false;
    setBusinessForm(formForEditing(submission.form));
    setBusinessStep(flags.length ? Math.min(...flags.map((flag) => sectionStep(flag.section))) : 0);
    setResubmitting({ id: submission.id, flags });
    setBusinessKey((previous) => previous + 1);
    setMainView("register-business");
  };

  // The form stays on its "Submitted" notice; the next Register Business starts afresh.
  const handleBusinessSubmitted = () => {
    businessSentRef.current = true;
  };

  const handleNewChat = () => {
    setFailedSend(null);
    setSelectedChatId(null);
    setMainView("chat");
  };

  const handleSelectChat = (chatId) => {
    setOpenFailedId(null);
    setFailedSend(null);
    setSelectedChatId(chatId);
    setMainView("chat");
  };

  const handleSearchOpen = () => {
    setSidebarOpen(true);
    setShouldFocusSearch(true);
  };

  const handleSearchFocused = () => {
    setShouldFocusSearch(false);
  };

  const handleRenameChat = async (chatId, title) => {
    try {
      const savedChat = await renameChatHistory(chatId, title);
      replaceChat(savedChat);
    } catch (error) {
      console.error("Failed to rename chat history", error);
      setNotice("Couldn't rename the chat. Please try again.");
    }
  };

  const handlePinChat = async (chatId, pinned) => {
    try {
      const savedChat = await updateChatPin(chatId, pinned);
      replaceChat(savedChat);
    } catch (error) {
      console.error("Failed to update pinned chat", error);
      setNotice(pinned ? "Couldn't pin the chat. Please try again." : "Couldn't unpin the chat. Please try again.");
    }
  };

  const handleDeleteChat = async (chatId) => {
    try {
      await deleteChatHistory(chatId);
      setChats((prevChats) => prevChats.filter((chat) => chat.id !== chatId));
      if (selectedChatId === chatId) {
        setSelectedChatId(null);
      }
    } catch (error) {
      console.error("Failed to delete chat history", error);
      setNotice("Couldn't delete the chat. Please try again.");
    }
  };

  const handleClearHistory = async () => {
    if (isSending || isSendingRef.current || isLoadingChats) {
      throw new Error("Wait for the current chat operation to finish.");
    }
    const { deletedIds, failedIds } = await deleteChatBatch(
      chats.map((chat) => chat.id), deleteChatHistory,
    );
    const deleted = new Set(deletedIds);
    setChats((previous) => previous.filter((chat) => !deleted.has(chat.id)));
    setSelectedChatId((previous) => deleted.has(previous) ? null : previous);
    if (failedIds.length) throw new Error(`Failed to delete ${failedIds.length} chats.`);
  };

  const selectedOwnsPendingRequest =
    pendingChatId === null
      ? selectedChatId === null && Boolean(pendingQuery.trim())
      : selectedChatId === pendingChatId;

  return (
    <div
      className="dashboard-page"
      data-theme={darkMode ? "dark" : "light"}
    >
      {sidebarOpen ? (
        <Sidebar
          chats={chats}
          isLoadingChats={isLoadingChats}
          chatLoadFailed={chatLoadFailed}
          onRetryChatLoad={handleRetryChatLoad}
          selectedChatId={selectedChatId}
          setSelectedChatId={handleSelectChat}
          darkMode={darkMode}
          setDarkMode={setDarkMode}
          onNewChat={handleNewChat}
          onRenameChat={handleRenameChat}
          onPinChat={handlePinChat}
          onDeleteChat={handleDeleteChat}
          focusSearch={shouldFocusSearch}
          onSearchFocused={handleSearchFocused}
          onCloseSidebar={() => setSidebarOpen(false)}
          onSettingsOpen={() => setOpenDialog("settings")}
          onProfileOpen={() => setOpenDialog("profile")}
          onRegisterBusiness={openRegisterBusiness}
          registerBusinessActive={mainView === "register-business"}
          onSubmissions={openSubmissions}
          submissionsActive={mainView === "submissions"}
        />
      ) : (
        <ClosedSidebar
          onOpenSidebar={() => setSidebarOpen(true)}
          onNewChat={handleNewChat}
          onSearchOpen={handleSearchOpen}
          onSettingsOpen={() => setOpenDialog("settings")}
          onProfileOpen={() => setOpenDialog("profile")}
          onRegisterBusiness={openRegisterBusiness}
          registerBusinessActive={mainView === "register-business"}
          onSubmissions={openSubmissions}
          submissionsActive={mainView === "submissions"}
        />
      )}

      {mainView === "register-business" ? (
        <RegisterBusiness
          key={businessKey}
          form={businessForm}
          setForm={setBusinessForm}
          step={businessStep}
          setStep={setBusinessStep}
          darkMode={darkMode}
          flags={resubmitting?.flags ?? []}
          onSubmit={(form) => sendSubmission(form, resubmitting?.id)}
          onSubmitted={handleBusinessSubmitted}
        />
      ) : mainView === "submissions" ? (
        <MySubmissions
          submissions={mySubmissions}
          state={submissionsState}
          onRetry={() => setSubmissionsRequest((previous) => previous + 1)}
          onResubmit={handleResubmit}
          onRegister={openRegisterBusiness}
          darkMode={darkMode}
        />
      ) : (
        <ChatArea
          key={selectedChat?.id ?? "new-chat"}
          selectedChat={selectedChat}
          onPrepareQuery={handlePrepareQuery}
          onSendQuery={handleSendQuery}
          failedSend={failureFor(failedSend, selectedChatId)}
          onClearFailedSend={() => setFailedSend(null)}
          isSending={isSending}
          darkMode={darkMode}
          showGraphEvidence={showGraphEvidence}
          pendingQuery={selectedOwnsPendingRequest ? pendingQuery : ""}
          streamingAnswer={selectedOwnsPendingRequest ? streamingAnswer : ""}
          processingStage={selectedOwnsPendingRequest ? processingStage : null}
          onStopQuery={handleStopQuery}
          isStopping={isStopping}
          retryingMessageId={retryingMessageId}
          onRetryQuery={handleRetryQuery}
          chatLoading={needsMessages && openFailedId !== selectedChatId}
          chatLoadFailed={needsMessages && openFailedId === selectedChatId}
          onRetryChat={() => { setOpenFailedId(null); setOpenAttempt((attempt) => attempt + 1); }}
        />
      )}

      {openDialog === "settings" && (
        <Settings
          darkMode={darkMode}
          onToggleDarkMode={() => setDarkMode((previous) => !previous)}
          showGraphEvidence={showGraphEvidence}
          onToggleGraphEvidence={() => {
            const next = !showGraphEvidence;
            setShowGraphEvidence(next);
            saveShowGraphEvidence(next);
          }}
          onClose={() => setOpenDialog(null)}
          onEditProfile={() => setOpenDialog("profile")}
          onChangePassword={() => setOpenDialog("password")}
          onClearHistory={handleClearHistory}
          hasChats={chats.length > 0}
          historyLoading={isLoadingChats}
          chatBusy={isSending}
        />
      )}
      {openDialog === "profile" && (
        <Profile onBack={() => setOpenDialog("settings")} onClose={() => setOpenDialog(null)} />
      )}
      {openDialog === "password" && (
        <ChangePassword onBack={() => setOpenDialog("settings")} onClose={() => setOpenDialog(null)} />
      )}
      <Notice message={notice} onClose={closeNotice} />
    </div>
  );
}

export default DashboardPage;
