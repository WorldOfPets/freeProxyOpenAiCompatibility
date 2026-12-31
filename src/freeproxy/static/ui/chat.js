import { apiGet, consumeSse, mapStreamError, testChatRequest } from "./api.js";
import { renderMarkdown } from "./chat-format.js";
import { gatewayState, subscribeGateway, updateGateway } from "./state.js";
import {
  CHAT_STORAGE_PREFIX,
  clearChatStorage,
  sessionGet,
  sessionRemove,
  sessionSet,
} from "./storage.js";
import {
  clear,
  closeDialog,
  copyText,
  el,
  formatNumber,
  iconNode,
  makeCopyButton,
  openDialog,
  prefersReducedMotion,
  qs,
} from "./ui.js";

const MESSAGE_LIMIT = 32000;
// Keep these in sync with UI_TEST_CHAT_MAX_* in ui/router.py. Count Unicode
// code points like Python's len(), rather than UTF-16 code units.
const HISTORY_MESSAGE_LIMIT = 100;
const HISTORY_CHAR_LIMIT = 256000;

export function chatHistoryLimitError(messages) {
  let total = 0;
  for (const [index, message] of messages.entries()) {
    const length = Array.from(message.content).length;
    if (length > MESSAGE_LIMIT) {
      return index === messages.length - 1 && message.role === "user" ? "message" : "history";
    }
    total += length;
  }
  return messages.length > HISTORY_MESSAGE_LIMIT || total > HISTORY_CHAR_LIMIT ? "history" : null;
}

const CONVERSATION_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const KEYS = {
  conversation: `${CHAT_STORAGE_PREFIX}conversation`,
  history: `${CHAT_STORAGE_PREFIX}history`,
  model: `${CHAT_STORAGE_PREFIX}model`,
  draft: `${CHAT_STORAGE_PREFIX}draft`,
};

function newConversationId() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return `ui-${window.crypto.randomUUID()}`;
  }
  if (window.crypto && typeof window.crypto.getRandomValues === "function") {
    const bytes = new Uint8Array(16);
    window.crypto.getRandomValues(bytes);
    const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
    return `ui-${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  return `ui-${Date.now().toString(16)}-${Math.floor(Math.random() * 1e9).toString(16)}`;
}

function readStoredHistory() {
  const raw = sessionGet(KEYS.history);
  if (!raw) {
    return [];
  }
  try {
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) {
      sessionRemove(KEYS.history);
      return [];
    }
    const clean = [];
    for (const item of parsed) {
      if (!item || typeof item !== "object") {
        continue;
      }
      if (item.role !== "user" && item.role !== "assistant") {
        continue;
      }
      if (typeof item.content !== "string") {
        continue;
      }
      clean.push({ role: item.role, content: item.content });
    }
    return clean;
  } catch (error) {
    sessionRemove(KEYS.history);
    return [];
  }
}

export function resolveChatModel(ids, saved, preferred, defaultAlias, firstAlias) {
  return [saved, preferred, "deepseek/deepseek-chat", defaultAlias, firstAlias]
    .find((candidate) => ids.has(candidate)) || ids.values().next().value || "";
}

export function initChat() {
  const screen = qs("[data-chat-screen]");
  if (!screen) {
    return;
  }
  const select = qs("[data-chat-model]", screen);
  const newButton = qs("[data-chat-new]", screen);
  const stickyHint = qs("[data-chat-sticky-hint]", screen);
  const transcript = qs("[data-chat-transcript]", screen);
  const emptyNode = qs("[data-chat-empty]", screen);
  const jumpButton = qs("[data-chat-jump]", screen);
  const errorBox = qs("[data-chat-error]", screen);
  const errorText = qs("[data-chat-error-text]", screen);
  const retryButton = qs("[data-chat-retry]", screen);
  const form = qs("[data-chat-form]", screen);
  const input = qs("[data-chat-input]", screen);
  const countNode = qs("[data-chat-count]", screen);
  const statusNode = qs("[data-chat-status]", screen);
  const actionButton = qs("[data-chat-send]", screen);
  const sendLabel = qs("[data-chat-send-label]", screen);
  const iconSend = qs("[data-chat-icon-send]", screen);
  const iconStop = qs("[data-chat-icon-stop]", screen);
  const dialog = qs("[data-chat-dialog]", screen);
  const dialogCancel = qs("[data-chat-dialog-cancel]", screen);
  const dialogConfirm = qs("[data-chat-dialog-confirm]", screen);
  const dialogNote = qs("[data-chat-dialog-note]", screen);

  if (
    !select ||
    !transcript ||
    !emptyNode ||
    !form ||
    !input ||
    !actionButton ||
    !sendLabel ||
    !errorBox ||
    !errorText
  ) {
    return;
  }

  const endpoint = screen.dataset.endpoint || "/ui/api/test-chat";
  const defaultMaxTokens = Number(screen.dataset.defaultMaxTokens || 0);
  const maxTokensCap = Number(screen.dataset.maxTokens || 0);
  let preferredModel = "";
  let defaultAlias = screen.dataset.defaultAlias || "";

  let models = [];
  let aliases = [];
  let modelsState = "loading";
  let selectedModel = "";
  let history = [];
  let conversationId = "";
  let streaming = false;
  let requestSeq = 0;
  let abortController = null;
  let currentTurn = null;
  let lastStatusText = "";
  let lastErrorKind = null;
  let pinned = true;
  let dialogAction = null;
  let pendingModel = "";
  const rawAnswers = new WeakMap();
  const copyStatusTimers = new WeakMap();

  const storedConversation = sessionGet(KEYS.conversation) || "";
  conversationId = CONVERSATION_RE.test(storedConversation)
    ? storedConversation
    : newConversationId();
  sessionSet(KEYS.conversation, conversationId);

  history = readStoredHistory();
  input.value = sessionGet(KEYS.draft) || "";

  const pauseMessage = "Шлюз на паузе. Нажмите Продолжить в боковой панели.";
  const offlineMessage = "Нет связи со шлюзом. Проверьте, что он запущен.";

  const isPaused = () =>
    gatewayState.status === "paused" || (gatewayState.online && gatewayState.paused);
  const isOffline = () => gatewayState.status === "offline";

  const saveHistory = () => {
    if (!history.length) {
      sessionRemove(KEYS.history);
    } else {
      sessionSet(KEYS.history, JSON.stringify(history));
    }
  };

  const updateCount = () => {
    if (countNode) {
      countNode.textContent = `${formatNumber(input.value.length)} / ${formatNumber(MESSAGE_LIMIT)}`;
    }
  };

  const nearBottom = () =>
    transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight <= 80;

  const scrollToBottom = (behavior) => {
    if (behavior === "smooth" && !prefersReducedMotion()) {
      transcript.scrollTo({ top: transcript.scrollHeight, behavior: "smooth" });
    } else {
      transcript.scrollTop = transcript.scrollHeight;
    }
  };

  const refreshStatus = () => {
    if (!statusNode) {
      return;
    }
    if (streaming) {
      statusNode.textContent = "Ответ печатается…";
      return;
    }
    if (isPaused()) {
      statusNode.textContent = pauseMessage;
      return;
    }
    if (isOffline()) {
      statusNode.textContent = offlineMessage;
      return;
    }
    if (modelsState === "error" || modelsState === "empty") {
      statusNode.textContent = "Модели недоступны. Проверьте раздел Сервисы.";
      return;
    }
    statusNode.textContent = lastStatusText;
  };

  const updateComposerState = () => {
    const modelsLoading = modelsState === "loading";
    const modelsUnavailable = modelsState === "error" || modelsState === "empty";
    const paused = isPaused();
    const offline = isOffline();
    const blocked = modelsLoading || modelsUnavailable || paused || offline;
    select.disabled = modelsLoading || modelsUnavailable || paused || offline || streaming;
    if (newButton) {
      newButton.disabled = streaming || modelsState === "loading";
    }
    if (streaming) {
      actionButton.type = "button";
      actionButton.className = "button button--stop chat-send";
      actionButton.disabled = false;
      sendLabel.textContent = "Остановить ответ";
      if (iconSend) {
        iconSend.hidden = true;
      }
      if (iconStop) {
        iconStop.hidden = false;
      }
    } else {
      actionButton.type = "submit";
      actionButton.className = "button button--primary chat-send";
      actionButton.disabled = input.value.trim().length === 0 || blocked;
      sendLabel.textContent = "Отправить";
      if (iconSend) {
        iconSend.hidden = false;
      }
      if (iconStop) {
        iconStop.hidden = true;
      }
    }
    refreshStatus();
    updateCount();
  };

  const updateStickyHint = () => {
    if (!stickyHint) {
      return;
    }
    if (modelsState === "loading") {
      stickyHint.textContent = "Загружаем список моделей…";
      return;
    }
    if (modelsState === "error") {
      stickyHint.textContent = "Список моделей не загрузился.";
      return;
    }
    if (modelsState === "empty") {
      stickyHint.textContent = "Доступных моделей нет.";
      return;
    }
    const entry = models.find((item) => item.id === selectedModel);
    if (!entry) {
      stickyHint.textContent = "";
      return;
    }
    const reuse = entry.chat_reuse === true || aliases.some(
      (alias) => alias.name === selectedModel && alias.chat_reuse === true,
    );
    let text = reuse
      ? "Сервис продолжает диалог на своей стороне. История передаётся целиком."
      : "Продолжение на стороне сервиса не используется. История передаётся целиком.";
    const alias = aliases.find((item) => item.name === selectedModel);
    if (alias && Array.isArray(alias.targets) && alias.targets.length > 1) {
      text += " Алиас может переключиться на запасной сервис.";
    }
    stickyHint.textContent = text;
  };

  const hideError = () => {
    errorBox.hidden = true;
    errorText.textContent = "";
    lastErrorKind = null;
    if (retryButton) {
      retryButton.hidden = true;
    }
  };

  const showError = (message, retryKind) => {
    errorText.textContent = message;
    lastErrorKind = retryKind || null;
    if (retryButton) {
      retryButton.hidden = !retryKind;
      retryButton.disabled = false;
      const label = retryButton.querySelector("[data-chat-retry-label]");
      if (label) {
        label.textContent = retryKind === "new" ? "Новый диалог" : "Повторить";
      }
    }
    errorBox.hidden = false;
  };

  const modelsErrorMessage = () => {
    if (modelsState === "error") {
      return "Не удалось загрузить модели. Проверьте связь со шлюзом и повторите.";
    }
    if (modelsState === "empty") {
      return "Нет доступных моделей. Проверьте раздел Сервисы.";
    }
    return "";
  };

  const setTurnCopyStatus = (status, message) => {
    if (!status) {
      return;
    }
    const previous = copyStatusTimers.get(status);
    if (previous) {
      window.clearTimeout(previous);
      copyStatusTimers.delete(status);
    }
    status.textContent = message;
    if (message === "Скопировано") {
      const timer = window.setTimeout(() => {
        if (status.textContent === message) {
          status.textContent = "";
        }
        copyStatusTimers.delete(status);
      }, 2000);
      copyStatusTimers.set(status, timer);
    }
  };

  const makeAssistantTurn = (content, options = {}) => {
    const article = el("article", { className: "chat-turn chat-turn--assistant" });
    const gutter = el("span", { className: "chat-turn__gutter", text: "Ответ" });
    const body = el("div", { className: "chat-turn__body" });
    const reasoningDetails = el("details", { className: "chat-reasoning" });
    reasoningDetails.hidden = true;
    const reasoningSummary = el("summary", { text: "Размышления" });
    const reasoningPre = el("pre", { className: "chat-reasoning__text" });
    reasoningDetails.append(reasoningSummary, reasoningPre);
    const textEl = el("div", { className: "chat-turn__text" });
    if (content !== null && content !== undefined) {
      renderMarkdown(textEl, content);
    }
    const foot = el("div", { className: "chat-turn__foot" });
    const copyButton = makeCopyButton("Скопировать ответ");
    copyButton.dataset.chatCopyAnswer = "true";
    const copyStatus = el("span", {
      className: "inline-status copy-status",
      attrs: { role: "status", "data-copy-status": true },
    });
    foot.append(el("span", { className: "copy-control" }, [copyButton, copyStatus]));
    if (options.streaming) {
      foot.hidden = true;
    }
    body.append(reasoningDetails, textEl, foot);
    article.append(gutter, body);
    return { article, textEl, reasoningDetails, reasoningPre, foot, copyButton, copyStatus };
  };

  const makeUserTurn = (content) => {
    const article = el("article", { className: "chat-turn chat-turn--user" });
    const gutter = el("span", { className: "chat-turn__gutter", text: "Вы" });
    const body = el("div", { className: "chat-turn__body" });
    const textEl = el("div", { className: "chat-turn__text", text: content });
    body.append(textEl);
    article.append(gutter, body);
    return article;
  };

  const setEmptyVisible = (visible) => {
    if (visible) {
      if (!transcript.contains(emptyNode)) {
        transcript.append(emptyNode);
      }
      emptyNode.hidden = false;
    } else {
      emptyNode.hidden = true;
    }
  };

  const renderHistory = () => {
    clear(transcript);
    if (!history.length) {
      setEmptyVisible(true);
      pinned = true;
      if (jumpButton) {
        jumpButton.hidden = true;
      }
      return;
    }
    for (const message of history) {
      if (message.role === "user") {
        transcript.append(makeUserTurn(message.content));
      } else {
        const turn = makeAssistantTurn(message.content, { streaming: false });
        rawAnswers.set(turn.article, message.content);
        transcript.append(turn.article);
      }
    }
    setEmptyVisible(false);
    pinned = true;
    if (jumpButton) {
      jumpButton.hidden = true;
    }
    scrollToBottom("auto");
  };

  const ensureEmptyInitial = () => {
    if (!history.length) {
      setEmptyVisible(true);
    } else {
      renderHistory();
    }
  };

  const clearSessionState = () => {
    requestSeq += 1;
    if (abortController) {
      try {
        abortController.abort();
      } catch (error) {
        // Abort may fail if the request already finished.
      }
      abortController = null;
    }
    clearChatStorage();
    history = [];
    input.value = "";
    conversationId = newConversationId();
    if (currentTurn) {
      if (currentTurn.frame !== null) {
        window.cancelAnimationFrame(currentTurn.frame);
        currentTurn.frame = null;
      }
      currentTurn.article.remove();
      currentTurn = null;
    }
    streaming = false;
    clear(transcript);
    setEmptyVisible(true);
    pinned = true;
    if (jumpButton) {
      jumpButton.hidden = true;
    }
    lastStatusText = "";
    updateComposerState();
  };

  const handleSessionExpired = () => {
    clearSessionState();
    showError("Сессия истекла. Обновите страницу.", "session");
  };

  const resetConversation = () => {
    hideError();
    history = [];
    sessionRemove(KEYS.history);
    // Keep an unsent draft when starting a new conversation.
    sessionSet(KEYS.draft, input.value);
    conversationId = newConversationId();
    sessionSet(KEYS.conversation, conversationId);
    clear(transcript);
    setEmptyVisible(true);
    pinned = true;
    if (jumpButton) {
      jumpButton.hidden = true;
    }
    lastStatusText = "";
    updateComposerState();
    const modelError = modelsErrorMessage();
    if (modelError) {
      showError(modelError, "models");
    }
  };

  const dialogNoteFor = (text) => {
    if (!dialogNote) {
      return;
    }
    if (text) {
      dialogNote.textContent = text;
      dialogNote.hidden = false;
    } else {
      dialogNote.textContent = "";
      dialogNote.hidden = true;
    }
  };

  const openConfirm = (action, trigger, note) => {
    if (!dialog) {
      return;
    }
    dialogAction = action;
    dialogNoteFor(note || "");
    openDialog(dialog, trigger);
  };

  const populateModels = () => {
    clear(select);
    const aliasNames = new Set(aliases.map((alias) => alias.name));
    const aliasModels = models.filter((model) => aliasNames.has(model.id));
    const otherModels = models.filter((model) => !aliasNames.has(model.id));
    const addGroup = (label, items) => {
      if (!items.length) {
        return;
      }
      const group = document.createElement("optgroup");
      group.label = label;
      for (const model of items) {
        const option = document.createElement("option");
        option.value = model.id;
        option.textContent = model.id;
        group.append(option);
      }
      select.append(group);
    };
    addGroup("Алиасы", aliasModels);
    addGroup("Модели", otherModels);
    if (!aliasModels.length && !otherModels.length) {
      for (const model of models) {
        const option = document.createElement("option");
        option.value = model.id;
        option.textContent = model.id;
        select.append(option);
      }
    }
    const ids = new Set(models.map((model) => model.id));
    const saved = sessionGet(KEYS.model) || "";
    selectedModel = resolveChatModel(ids, saved, preferredModel, defaultAlias, aliases[0]?.name);
    if (saved && !ids.has(saved)) {
      sessionRemove(KEYS.model);
    }
    select.value = selectedModel;
    updateStickyHint();
  };

  const populateModelsEmpty = (label) => {
    clear(select);
    const option = document.createElement("option");
    option.value = "";
    option.textContent = label;
    select.append(option);
    selectedModel = "";
  };

  const loadModels = async () => {
    modelsState = "loading";
    models = [];
    aliases = [];
    populateModelsEmpty("Загрузка…");
    hideError();
    updateStickyHint();
    updateComposerState();
    try {
      const data = await apiGet("/ui/api/models");
      preferredModel = typeof data?.preferred_model === "string" ? data.preferred_model : "";
      if (data && data.default_alias) {
        defaultAlias = String(data.default_alias);
      }
      models = Array.isArray(data && data.models) ? data.models : [];
      aliases = Array.isArray(data && data.aliases) ? data.aliases : [];
      if (!models.length) {
        modelsState = "empty";
        populateModelsEmpty("Модели не найдены");
        updateStickyHint();
        updateComposerState();
        showError(modelsErrorMessage(), "models");
        return;
      }
      modelsState = "ready";
      populateModels();
      updateStickyHint();
      updateComposerState();
    } catch (error) {
      modelsState = "error";
      populateModelsEmpty("Модели недоступны");
      if (error && (error.status === 401 || error.kind === "session")) {
        handleSessionExpired();
        return;
      }
      updateStickyHint();
      updateComposerState();
      showError(modelsErrorMessage(), "models");
    }
  };

  const scheduleTurnRender = (turn) => {
    if (turn.frame !== null) {
      return;
    }
    turn.frame = window.requestAnimationFrame(() => {
      turn.frame = null;
      if (turn !== currentTurn) {
        return;
      }
      renderMarkdown(turn.textEl, turn.rawContent);
      if (pinned) {
        transcript.scrollTop = transcript.scrollHeight;
      }
    });
  };

  const finishTurn = (turn) => {
    if (turn.frame !== null) {
      window.cancelAnimationFrame(turn.frame);
      turn.frame = null;
    }
    renderMarkdown(turn.textEl, turn.rawContent);
  };

  const completeStream = (turn, data) => {
    void data;
    finishTurn(turn);
    rawAnswers.set(turn.article, turn.rawContent);
    turn.foot.hidden = false;
    history.push({ role: "assistant", content: turn.rawContent });
    saveHistory();
    streaming = false;
    currentTurn = null;
    abortController = null;
    lastStatusText = "Ответ готов";
    updateComposerState();
    if (pinned) {
      scrollToBottom("auto");
    }
  };

  const failStream = (turn, message) => {
    if (turn) {
      finishTurn(turn);
      turn.article.remove();
    }
    currentTurn = null;
    abortController = null;
    streaming = false;
    lastStatusText = "";
    updateComposerState();
    showError(message || "Не удалось получить ответ. Проверьте соединение и попробуйте снова.", "send");
  };

  const startStream = async (options = {}) => {
    if (streaming) {
      return;
    }
    const text = input.value.trim();
    const candidate = options.retry ? history : [...history, { role: "user", content: text }];
    const limitError = chatHistoryLimitError(candidate);
    if (limitError) {
      showError(
        limitError === "message"
          ? "Сообщение слишком длинное. Сократите его перед отправкой."
          : "История достигла лимита. Начните новый диалог: черновик сохранится.",
        limitError === "history" ? "new" : null,
      );
      return;
    }
    if (!options.retry) {
      if (modelsState !== "ready" || !selectedModel || isPaused() || isOffline()) {
        return;
      }
      if (!text) {
        return;
      }
      hideError();
      sessionSet(KEYS.model, selectedModel);
      history.push({ role: "user", content: text });
      saveHistory();
      input.value = "";
      sessionSet(KEYS.draft, "");
      updateCount();
      setEmptyVisible(false);
      transcript.append(makeUserTurn(text));
    } else {
      if (!history.length || history[history.length - 1].role !== "user") {
        return;
      }
      hideError();
    }

    streaming = true;
    requestSeq += 1;
    const requestId = requestSeq;
    abortController = new AbortController();
    pinned = true;
    if (jumpButton) {
      jumpButton.hidden = true;
    }
    updateComposerState();
    scrollToBottom("auto");

    const turn = makeAssistantTurn(null, { streaming: true });
    turn.rawContent = "";
    turn.rawReasoning = "";
    turn.frame = null;
    currentTurn = turn;
    transcript.append(turn.article);

    const messages = history.map((item) => ({ role: item.role, content: item.content }));
    const payload = {
      model: selectedModel,
      messages,
      conversation_id: conversationId,
    };
    if (Number.isFinite(defaultMaxTokens) && defaultMaxTokens > 0) {
      payload.max_tokens = Math.min(
        defaultMaxTokens,
        Number.isFinite(maxTokensCap) && maxTokensCap > 0 ? maxTokensCap : defaultMaxTokens,
      );
    }

    let terminalSeen = false;
    const handleEvent = (eventName, data) => {
      if (requestId !== requestSeq || turn !== currentTurn || terminalSeen) {
        return;
      }
      const payloadData = data && typeof data === "object" ? data : {};
      if (eventName === "meta" || eventName === "usage") {
        return;
      }
      if (eventName === "delta") {
        const chunk = typeof payloadData.content === "string" ? payloadData.content : "";
        if (!chunk) {
          return;
        }
        const shouldPin = nearBottom();
        if (shouldPin) {
          pinned = true;
        }
        turn.rawContent += chunk;
        if (!pinned && jumpButton) {
          jumpButton.hidden = false;
        }
        scheduleTurnRender(turn);
        return;
      }
      if (eventName === "reasoning") {
        const chunk = typeof payloadData.content === "string" ? payloadData.content : "";
        if (!chunk) {
          return;
        }
        const shouldPin = nearBottom();
        if (shouldPin) {
          pinned = true;
        }
        turn.rawReasoning += chunk;
        turn.reasoningDetails.hidden = false;
        turn.reasoningPre.textContent = turn.rawReasoning;
        if (pinned) {
          transcript.scrollTop = transcript.scrollHeight;
        } else if (jumpButton) {
          jumpButton.hidden = false;
        }
        return;
      }
      if (eventName === "done") {
        terminalSeen = true;
        completeStream(turn, payloadData);
        return;
      }
      if (eventName === "error") {
        terminalSeen = true;
        const code = typeof payloadData.code === "string" ? payloadData.code : "";
        if (code === "gateway_paused") {
          updateGateway({ online: true, paused: true, status: "paused" });
        }
        failStream(turn, mapStreamError(code));
      }
    };

    try {
      const response = await testChatRequest(payload, {
        endpoint,
        signal: abortController ? abortController.signal : undefined,
      });
      await consumeSse(response, handleEvent, abortController ? abortController.signal : undefined);
      if (requestId !== requestSeq) {
        return;
      }
      if (!terminalSeen) {
        failStream(turn, "Не удалось получить ответ. Проверьте соединение и попробуйте снова.");
      }
    } catch (error) {
      if (requestId !== requestSeq) {
        return;
      }
      if (error && error.name === "AbortError") {
        return;
      }
      if (error && (error.status === 401 || error.kind === "session")) {
        handleSessionExpired();
        return;
      }
      let message = "Не удалось получить ответ. Проверьте соединение и попробуйте снова.";
      if (error && error.message) {
        message = error.message;
      }
      if (error && error.code === "gateway_paused") {
        updateGateway({ online: true, paused: true, status: "paused" });
      }
      failStream(turn, message);
    }
  };

  const stopStream = () => {
    if (!streaming) {
      return;
    }
    requestSeq += 1;
    const turn = currentTurn;
    if (abortController) {
      try {
        abortController.abort();
      } catch (error) {
        // Abort may fail if the request already finished.
      }
    }
    abortController = null;
    let restored = "";
    // If the composer already contains a new draft, keep the stopped
    // question in the transcript instead of losing both ways to recover it.
    const hasNewDraft = input.value.length > 0;
    if (!hasNewDraft && history.length && history[history.length - 1].role === "user") {
      const last = history.pop();
      restored = last.content;
      const userTurns = transcript.querySelectorAll(".chat-turn--user");
      if (userTurns.length) {
        userTurns[userTurns.length - 1].remove();
      }
    }
    if (turn) {
      if (turn.frame !== null) {
        window.cancelAnimationFrame(turn.frame);
        turn.frame = null;
      }
      turn.article.remove();
    }
    currentTurn = null;
    streaming = false;
    saveHistory();
    // The composer remains editable while a response streams. Never replace a
    // newer draft with the question that was just stopped.
    if (restored && !hasNewDraft) {
      input.value = restored;
      sessionSet(KEYS.draft, restored);
    }
    setEmptyVisible(history.length === 0);
    lastStatusText = hasNewDraft
      ? "Ответ остановлен. Новый черновик сохранён."
      : "Ответ остановлен. Вопрос вернулся в поле ввода.";
    updateComposerState();
    input.focus();
    try {
      input.setSelectionRange(input.value.length, input.value.length);
    } catch (error) {
      // Selection is not critical.
    }
  };

  const submitSend = () => {
    if (streaming) {
      return;
    }
    startStream();
  };

  const retryAction = async () => {
    const kind = lastErrorKind;
    if (!kind) {
      return;
    }
    if (kind === "session") {
      window.location.reload();
      return;
    }
    if (kind === "models") {
      await loadModels();
      return;
    }
    if (kind === "new") {
      requestNewDialog();
      return;
    }
    if (kind === "send") {
      if (streaming) {
        return;
      }
      startStream({ retry: true });
    }
  };

  const requestNewDialog = () => {
    if (streaming) {
      return;
    }
    const hasContent = history.length > 0 || input.value.trim().length > 0;
    if (!hasContent) {
      resetConversation();
      input.focus();
      return;
    }
    openConfirm("new", newButton, "");
  };

  select.addEventListener("change", () => {
    if (streaming) {
      select.value = selectedModel;
      return;
    }
    const nextModel = select.value;
    if (!nextModel || nextModel === selectedModel) {
      select.value = selectedModel;
      return;
    }
    if (history.length > 0) {
      pendingModel = nextModel;
      openConfirm("model", select, `Модель изменится на ${nextModel}.`);
      return;
    }
    selectedModel = nextModel;
    sessionSet(KEYS.model, selectedModel);
    updateStickyHint();
    updateComposerState();
  });

  if (newButton) {
    newButton.addEventListener("click", requestNewDialog);
  }

  if (dialogCancel) {
    dialogCancel.addEventListener("click", () => {
      if (dialog) {
        closeDialog(dialog);
      }
    });
  }

  if (dialogConfirm) {
    dialogConfirm.addEventListener("click", () => {
      const action = dialogAction;
      const nextModel = pendingModel;
      if (dialog) {
        closeDialog(dialog, { restoreFocus: false });
      }
      if (action === "model" && nextModel) {
        selectedModel = nextModel;
        sessionSet(KEYS.model, selectedModel);
        select.value = selectedModel;
        updateStickyHint();
        resetConversation();
      } else if (action === "new") {
        resetConversation();
      }
      input.focus();
    });
  }

  if (dialog) {
    dialog.addEventListener("close", () => {
      if (select.value !== selectedModel && modelsState === "ready") {
        select.value = selectedModel;
      }
      dialogAction = null;
      pendingModel = "";
      dialogNoteFor("");
    });
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submitSend();
  });

  actionButton.addEventListener("click", (event) => {
    if (streaming) {
      event.preventDefault();
      stopStream();
    }
  });

  if (retryButton) {
    retryButton.addEventListener("click", () => {
      retryAction();
    });
  }

  input.addEventListener("input", () => {
    sessionSet(KEYS.draft, input.value);
    updateComposerState();
  });

  input.addEventListener("keydown", (event) => {
    if (event.isComposing || event.keyCode === 229) {
      return;
    }
    if (event.key !== "Enter") {
      return;
    }
    if (event.shiftKey || event.altKey) {
      return;
    }
    event.preventDefault();
    if (streaming) {
      return;
    }
    submitSend();
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented) {
      return;
    }
    if (document.querySelector("dialog[open]")) {
      return;
    }
    if (streaming) {
      event.preventDefault();
      stopStream();
    }
  });

  transcript.addEventListener("scroll", () => {
    const atBottom = nearBottom();
    if (atBottom) {
      pinned = true;
      if (jumpButton) {
        jumpButton.hidden = true;
      }
    } else {
      pinned = false;
      if (jumpButton) {
        jumpButton.hidden = false;
      }
    }
  }, { passive: true });

  if (jumpButton) {
    jumpButton.addEventListener("click", () => {
      pinned = true;
      jumpButton.hidden = true;
      scrollToBottom(prefersReducedMotion() ? "auto" : "smooth");
    });
  }

  transcript.addEventListener("click", async (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) {
      return;
    }
    const button = target.closest("[data-chat-copy-answer]");
    if (!button) {
      return;
    }
    const article = button.closest(".chat-turn");
    if (!article) {
      return;
    }
    const raw = rawAnswers.get(article);
    if (raw === undefined) {
      return;
    }
    const status = article.querySelector("[data-copy-status]");
    try {
      await copyText(raw);
      setTurnCopyStatus(status, "Скопировано");
    } catch (error) {
      setTurnCopyStatus(status, "Не удалось скопировать. Выделите текст вручную.");
    }
  });

  window.addEventListener("fp-session-expired", handleSessionExpired);

  subscribeGateway(() => {
    updateComposerState();
  });

  ensureEmptyInitial();
  updateCount();
  updateComposerState();
  updateStickyHint();
  loadModels();
}
