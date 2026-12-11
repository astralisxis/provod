(() => {
  'use strict';
  const dataNode = document.getElementById('ai-test-data');
  if (!dataNode) return;
  const initial = JSON.parse(dataNode.textContent);
  const byId = id => document.getElementById(id);
  const log = byId('ai-test-log');
  const createForm = byId('ai-test-create-form');
  const messageForm = byId('ai-test-message-form');
  const message = byId('ai-test-message');
  const setup = byId('ai-test-setup');
  const errorBox = byId('ai-test-error');
  const templates = initial.templates || [];
  const drafts = new Map();
  const retries = new Map();
  const uncertain = new Set();
  let chats = initial.chats || [];
  let current = initial.selected || null;
  let busy = false;
  let loading = false;
  let pollTimer = null;
  let pollController = null;
  let pollEpoch = 0;
  let pollPaused = false;
  const waiting = () => Boolean(current && (current.busy || uncertain.has(String(current.id))));
  const terminal = () => current && ['operator', 'skipped'].includes(current.stage);
  const make = (tag, className, content) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (content !== undefined) node.textContent = content;
    return node;
  };
  const showError = text => {
    errorBox.textContent = text || '';
    errorBox.hidden = !text;
    if (text?.startsWith('Сессия панели')) {
      const login = make('a', '', 'Открыть вход');
      login.href = '/login';
      login.target = '_blank';
      login.rel = 'noopener';
      errorBox.append(document.createTextNode(' '), login);
    }
  };
  const requestId = () => {
    if (globalThis.crypto?.randomUUID) return crypto.randomUUID();
    const bytes = new Uint8Array(16);
    if (globalThis.crypto?.getRandomValues) crypto.getRandomValues(bytes);
    else bytes.forEach((_, index) => { bytes[index] = Math.floor(Math.random() * 256); });
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('');
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  };
  const request = async (url, values, signal) => {
    let response;
    try {
      response = await fetch(url, {
        method: values === undefined ? 'GET' : 'POST',
        credentials: 'same-origin',
        signal,
        headers: { 'Accept': 'application/json' },
        body: values === undefined ? undefined : new URLSearchParams(values),
      });
    } catch (error) {
      if (signal?.aborted) throw error;
      throw new Error('Не удалось получить ответ. Проверьте соединение и попробуйте отправить ещё раз.');
    }
    if (!response.headers.get('content-type')?.includes('application/json')) {
      throw new Error(response.redirected || response.status === 401
        ? 'Сессия панели завершилась. Откройте вход в новой вкладке, затем повторите отправку.'
        : 'Сервер вернул неожиданный ответ. Попробуйте ещё раз.');
    }
    let result;
    try { result = await response.json(); }
    catch { throw new Error('Не удалось прочитать ответ сервера. Попробуйте ещё раз.'); }
    if (!response.ok) {
      const failure = new Error(result.error || 'Не удалось выполнить запрос.');
      failure.chat = result.chat;
      throw failure;
    }
    return result;
  };
  const syncControls = () => {
    const interacting = busy || loading;
    const pending = interacting || waiting();
    message.disabled = pending || !current || terminal() || !initial.keyOk;
    byId('ai-test-send').disabled = message.disabled || !message.value.trim();
    byId('ai-test-reset').disabled = pending;
    byId('ai-test-new').disabled = interacting;
    [...createForm.elements].forEach(field => { field.disabled = interacting; });
    document.querySelectorAll('[data-test-chat]').forEach(link => link.setAttribute('aria-disabled', String(interacting)));
    log.setAttribute('aria-busy', String(pending));
    byId('ai-test-reply-status').textContent = busy || current?.busy ? 'ИИ готовит ответ…' : loading ? 'Загружаем диалог…' : waiting() ? 'Проверяем ответ…' : '';
  };
  const addMessage = (item, pending = false) => {
    const role = ['offer', 'client', 'ai'].includes(item.role) ? item.role : 'ai';
    const row = make('div', `ai-test-message ${role}${pending ? ' pending' : ''}`);
    row.append(make('span', 'ai-test-message-label', role === 'offer' ? 'Объявление для теста' : role === 'client' ? 'Вы · клиент' : 'ИИ · помощник'));
    row.append(make('div', 'ai-test-bubble', item.text));
    log.append(row);
  };
  const scrollBottom = () => { log.scrollTop = log.scrollHeight; };
  const addTyping = () => {
    const typing = make('div', 'ai-test-message ai ai-test-typing');
    typing.setAttribute('aria-label', 'ИИ готовит ответ');
    typing.append(make('span', 'ai-test-message-label', 'ИИ · помощник'));
    const bubble = make('div', 'ai-test-bubble');
    for (let index = 0; index < 3; index += 1) bubble.append(make('i'));
    typing.append(bubble);
    log.append(typing);
  };
  const showTyping = text => {
    addMessage({ role: 'client', text }, true);
    addTyping();
    scrollBottom();
  };
  const renderHistory = () => {
    const history = byId('ai-test-history');
    history.replaceChildren();
    byId('ai-test-history-count').textContent = chats.length;
    if (!chats.length) history.append(make('p', 'muted small', 'Здесь появятся ваши тестовые диалоги.'));
    chats.forEach(chat => {
      const link = make('a', `ai-test-session${String(chat.id) === String(current?.id) ? ' selected' : ''}`);
      link.href = `/ai/test?chat_id=${encodeURIComponent(chat.id)}`;
      link.dataset.testChat = chat.id;
      if (String(chat.id) === String(current?.id)) link.setAttribute('aria-current', 'page');
      link.append(make('span', '', chat.title));
      link.append(make('small', '', chat.stage === 'operator' ? 'У оператора' : 'Тестовый диалог'));
      history.append(link);
    });
  };
  const remember = chat => {
    chats = [chat, ...chats.filter(item => String(item.id) !== String(chat.id))];
    renderHistory();
  };
  const render = () => {
    log.replaceChildren();
    if (!current) {
      const empty = make('div', 'ai-test-empty');
      empty.append(make('span', 'ai-test-empty-icon', '↗'));
      empty.append(make('h3', '', 'Проверьте диалог до рассылки'));
      empty.append(make('p', '', 'Добавьте объявление слева, а затем напишите так, как написал бы клиент.'));
      empty.append(make('p', 'small muted', 'Ответы используют текущие инструкции ИИ и контекст выбранного объявления.'));
      log.append(empty);
    } else {
      (current.messages || []).forEach(item => addMessage(item));
      if (waiting()) addTyping();
    }
    byId('ai-test-chat-title').textContent = current?.title || 'Помощник по объявлению';
    byId('ai-test-chat-status').textContent = current?.stage_label || 'Выберите объявление и начните новый тест';
    byId('ai-test-reset').hidden = !current;
    byId('ai-test-handoff').hidden = !terminal();
    byId('ai-test-handoff').querySelector('strong').textContent = current?.stage === 'skipped' ? 'Сценарий завершён' : 'Диалог передан оператору';
    byId('ai-test-handoff-reason').textContent = current?.handoff_reason || '';
    message.placeholder = terminal() ? 'Начните тест заново, чтобы продолжить проверку' : 'Например: Здравствуйте, курс актуален?';
    syncControls();
    scrollBottom();
  };
  const fillSetup = chat => {
    byId('ai-test-template').value = chat.template_id || '';
    byId('ai-test-body').value = chat.body || '';
    byId('ai-test-context').value = chat.ai_context || '';
    byId('ai-test-lang').value = chat.lang || '';
    byId('ai-test-mode').value = chat.dialog_mode || 'group_seller';
  };
  const saveDraft = () => { if (current) drafts.set(String(current.id), message.value); };
  const acknowledge = chat => {
    const chatId = String(chat.id);
    const retry = retries.get(chatId);
    if (!chat.busy) uncertain.delete(chatId);
    if (!retry || chat.busy) return;
    if (chat.last_request_id === retry.id || (
      Array.isArray(chat.completed_request_ids) && chat.completed_request_ids.includes(retry.id)
    )) {
      retries.delete(chatId);
      drafts.delete(chatId);
      if (String(current?.id) === chatId && message.value.trim() === retry.text) message.value = '';
    } else {
      // The server confirmed that this attempt is not running. Retain its
      // idempotency key, even if another tab advanced the conversation.
      retry.revision = chat.revision;
    }
  };
  const stopPolling = () => {
    pollEpoch += 1;
    window.clearTimeout(pollTimer);
    pollTimer = null;
    pollController?.abort();
    pollController = null;
    pollPaused = false;
  };
  const schedulePolling = (delay = 1000) => {
    if (!current || !waiting() || busy || loading || pollPaused || pollTimer || pollController) return;
    const chatId = String(current.id);
    const epoch = pollEpoch;
    pollTimer = window.setTimeout(async () => {
      pollTimer = null;
      if (epoch !== pollEpoch || String(current?.id) !== chatId) return;
      const controller = new AbortController();
      pollController = controller;
      try {
        const chat = await request(`/ai/test/chats/${encodeURIComponent(chatId)}`, undefined, controller.signal);
        if (epoch !== pollEpoch || String(current?.id) !== chatId) return;
        const changed = chat.revision !== current.revision || Boolean(chat.busy) !== Boolean(current.busy) || chat.stage !== current.stage;
        acknowledge(chat);
        current = chat;
        showError('');
        if (changed || !waiting()) { remember(chat); render(); }
        else syncControls();
      } catch (error) {
        if (controller.signal.aborted || epoch !== pollEpoch || String(current?.id) !== chatId) return;
        pollPaused = true;
        showError(error.message);
        const check = make('button', 'btn ghost sm', 'Проверить ответ');
        check.type = 'button';
        check.addEventListener('click', () => {
          pollPaused = false;
          showError('');
          schedulePolling(0);
        });
        errorBox.append(document.createTextNode(' '), check);
        syncControls();
      } finally {
        if (epoch === pollEpoch) {
          pollController = null;
          schedulePolling();
        }
      }
    }, delay);
  };
  const activate = (chat, clearDraft = false) => {
    stopPolling();
    saveDraft();
    current = chat;
    if (clearDraft) { drafts.delete(String(chat.id)); retries.delete(String(chat.id)); uncertain.delete(String(chat.id)); }
    else acknowledge(chat);
    message.value = drafts.get(String(chat.id)) || '';
    fillSetup(chat);
    setup.open = false;
    remember(chat);
    render();
    const url = new URL(window.location.href);
    url.searchParams.delete('ok');
    url.searchParams.delete('err');
    url.searchParams.set('chat_id', chat.id);
    window.history.replaceState(null, '', url);
  };
  byId('ai-test-template').addEventListener('change', event => {
    const template = templates.find(item => String(item.id) === event.target.value);
    if (!template) return;
    byId('ai-test-body').value = template.body || '';
    byId('ai-test-context').value = template.ai_context || '';
    byId('ai-test-lang').value = template.lang || '';
  });
  byId('ai-test-new').addEventListener('click', () => {
    if (busy || loading) return;
    setup.open = true;
    setup.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    byId('ai-test-template').focus();
  });
  createForm.addEventListener('submit', async event => {
    event.preventDefault();
    if (busy || loading) return;
    const values = Object.fromEntries(new FormData(createForm));
    stopPolling();
    busy = true;
    showError('');
    syncControls();
    byId('ai-test-reply-status').textContent = 'Создаём тест…';
    try {
      activate(await request('/ai/test/chats', values), true);
    } catch (error) {
      showError(error.message);
    } finally {
      busy = false;
      syncControls();
      schedulePolling();
      if (current && !terminal() && initial.keyOk) message.focus();
    }
  });
  messageForm.addEventListener('submit', async event => {
    event.preventDefault();
    const text = message.value.trim();
    if (busy || loading || waiting() || !current || terminal() || !initial.keyOk || !text) return;
    const chatId = String(current.id);
    let retry = retries.get(chatId);
    if (!retry || retry.text !== text) {
      retry = { text, revision: current.revision, id: requestId() };
      retries.set(chatId, retry);
    }
    const values = { text, request_id: retry.id, revision: String(retry.revision) };
    busy = true;
    showError('');
    syncControls();
    showTyping(text);
    try {
      const chat = await request(`/ai/test/chats/${encodeURIComponent(chatId)}/messages`, values);
      acknowledge(chat);
      current = chat;
      remember(chat);
    } catch (error) {
      if (error.chat) { acknowledge(error.chat); current = error.chat; remember(current); }
      else uncertain.add(chatId);
      showError(error.message);
    } finally {
      busy = false;
      render();
      schedulePolling();
      if (!terminal()) message.focus();
    }
  });
  message.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      if (!byId('ai-test-send').disabled) messageForm.requestSubmit();
    }
  });
  message.addEventListener('input', syncControls);
  byId('ai-test-reset').addEventListener('click', async () => {
    if (busy || loading || waiting() || !current) return;
    busy = true;
    showError('');
    syncControls();
    byId('ai-test-reply-status').textContent = 'Начинаем заново…';
    try {
      activate(await request(`/ai/test/chats/${encodeURIComponent(current.id)}/reset`, { revision: String(current.revision) }), true);
    } catch (error) {
      if (error.chat) { acknowledge(error.chat); current = error.chat; remember(current); }
      showError(error.message);
    } finally {
      busy = false;
      render();
      schedulePolling();
      if (!terminal() && initial.keyOk) message.focus();
    }
  });
  byId('ai-test-history').addEventListener('click', async event => {
    const link = event.target.closest('[data-test-chat]');
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (busy || loading) return;
    stopPolling();
    loading = true;
    showError('');
    syncControls();
    try {
      activate(await request(`/ai/test/chats/${encodeURIComponent(link.dataset.testChat)}`));
    } catch (error) {
      showError(error.message);
    } finally {
      loading = false;
      syncControls();
      schedulePolling();
    }
  });
  if (current) fillSetup(current);
  renderHistory();
  render();
  schedulePolling();
  window.addEventListener('pagehide', stopPolling);
  window.addEventListener('pageshow', () => schedulePolling());
})();
