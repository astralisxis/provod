/* Shared controls. No external dependencies; form submissions remain native. */
(() => {
  'use strict';
  const body = document.body;
  const one = (selector, scope = document) => scope.querySelector(selector);
  const all = (selector, scope = document) => [...scope.querySelectorAll(selector)];
  const storage = {
    get(key) { try { return localStorage.getItem(key); } catch { return null; } },
    set(key, value) { try { localStorage.setItem(key, value); } catch { /* Private mode. */ } }
  };
  const toast = (message) => {
    one('.toast')?.remove();
    const node = document.createElement('div');
    node.className = 'toast';
    node.setAttribute('role', 'status');
    node.textContent = message;
    body.append(node);
    window.setTimeout(() => node.remove(), 3000);
  };

  // Persist a user preference without depending on storage availability.
  const density = one('#density-toggle');
  const setDensity = (value) => {
    body.dataset.density = value === 'compact' ? 'compact' : 'comfortable';
    density?.setAttribute('aria-pressed', String(body.dataset.density === 'compact'));
    if (density) density.title = body.dataset.density === 'compact' ? 'Обычная плотность' : 'Плотный режим';
  };
  setDensity(storage.get('provod-density'));
  density?.addEventListener('click', () => {
    setDensity(body.dataset.density === 'compact' ? 'comfortable' : 'compact');
    storage.set('provod-density', body.dataset.density);
  });

  const menu = one('#menu-btn');
  const sidebar = one('#sidebar');
  const mobileQuery = window.matchMedia('(max-width: 880px)');
  const setMenu = (open, restoreFocus = false) => {
    body.classList.toggle('nav-open', open);
    menu?.setAttribute('aria-expanded', String(open));
    if (menu) menu.setAttribute('aria-label', open ? 'Закрыть меню' : 'Открыть меню');
    if (sidebar) sidebar.inert = mobileQuery.matches && !open;
    if (open && mobileQuery.matches) one('.side-nav a.active', sidebar)?.focus();
    if (!open && restoreFocus && mobileQuery.matches) menu?.focus();
  };
  setMenu(false);
  menu?.addEventListener('click', () => setMenu(!body.classList.contains('nav-open'), true));
  one('#sidebar-close')?.addEventListener('click', () => setMenu(false, true));
  one('#nav-backdrop')?.addEventListener('click', () => setMenu(false, true));
  all('.side-nav a').forEach(link => {
    if (link.classList.contains('active')) link.setAttribute('aria-current', 'page');
    link.addEventListener('click', () => setMenu(false));
  });
  mobileQuery.addEventListener('change', () => setMenu(false));
  sidebar?.addEventListener('keydown', event => {
    if (event.key !== 'Tab' || !mobileQuery.matches || !body.classList.contains('nav-open')) return;
    const links = all('a, button', sidebar).filter(node => !node.disabled && node.getClientRects().length);
    const first = links[0], last = links[links.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
  });

  // Searchable command navigation, including keyboard-only operation.
  const dialog = one('#command-dialog');
  const search = one('#command-search');
  const commands = all('[data-command]');
  let selection = 0;
  const visibleCommands = () => commands.filter(link => !link.hidden);
  const selectCommand = (index) => {
    const visible = visibleCommands();
    selection = visible.length ? (index + visible.length) % visible.length : 0;
    commands.forEach(link => link.classList.remove('selected'));
    visible[selection]?.classList.add('selected');
    visible[selection]?.scrollIntoView({ block: 'nearest' });
  };
  const filterCommands = () => {
    const query = search.value.trim().toLocaleLowerCase();
    commands.forEach(link => { link.hidden = !link.textContent.toLocaleLowerCase().includes(query); });
    const empty = one('#command-empty');
    if (empty) empty.hidden = visibleCommands().length !== 0;
    selectCommand(0);
  };
  const openCommand = () => {
    if (!dialog || dialog.open) return;
    setMenu(false);
    dialog.showModal();
    search.value = '';
    filterCommands();
    search.focus();
  };
  one('#command-trigger')?.addEventListener('click', openCommand);
  one('#command-close')?.addEventListener('click', () => dialog.close());
  search?.addEventListener('input', filterCommands);
  dialog?.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
  dialog?.addEventListener('keydown', event => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      selectCommand(selection + (event.key === 'ArrowDown' ? 1 : -1));
      if (event.target !== search) visibleCommands()[selection]?.focus();
    } else if (event.key === 'Enter' && event.target === search) {
      event.preventDefault();
      visibleCommands()[selection]?.click();
    }
  });
  document.addEventListener('keydown', event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault();
      openCommand();
    }
    if (event.key === 'Escape' && body.classList.contains('nav-open')) setMenu(false, true);
  });

  // Refresh never discards edits, checkbox selections or an open modal.
  const seconds = Number.parseInt(body.dataset.autoRefresh || '0', 10);
  let dirty = false;
  let paused = false;
  let lastRefresh = Date.now();
  const refreshControl = one('#refresh-control');
  const updateRefreshControl = () => {
    if (!refreshControl || seconds < 3 || !Number.isFinite(seconds)) return;
    refreshControl.hidden = false;
    refreshControl.dataset.state = paused || dirty ? 'paused' : 'active';
    refreshControl.textContent = dirty ? 'Изменения в форме · обновление на паузе' : paused ? 'Автообновление на паузе' : 'Автообновление · ' + seconds + ' с';
    refreshControl.title = dirty ? 'Автообновление продолжится после отправки формы или перехода на другую страницу' : 'Приостановить или продолжить автообновление';
    refreshControl.disabled = dirty;
    refreshControl.setAttribute('aria-pressed', String(paused || dirty));
  };
  const markDirty = event => {
    if (!event.target.closest('form')) return;
    dirty = true;
    updateRefreshControl();
  };
  document.addEventListener('input', markDirty);
  document.addEventListener('change', markDirty);
  refreshControl?.addEventListener('click', () => { paused = !paused; updateRefreshControl(); });
  const maybeReload = () => {
    if (document.hidden || dirty || paused || dialog?.open || body.classList.contains('nav-open')) return;
    const active = document.activeElement;
    if (active?.matches('input, textarea, select, [contenteditable=true]')) return;
    lastRefresh = Date.now();
    window.location.reload();
    return true;
  };
  let changeNoticeShown = false;
  window.provodPanel = {
    requestRefresh() {
      const reloading = maybeReload();
      if (!reloading && dirty && !changeNoticeShown) {
        changeNoticeShown = true;
        toast('Статус изменился. Обновите страницу после сохранения формы.');
      }
      return Boolean(reloading);
    }
  };
  updateRefreshControl();
  if (Number.isFinite(seconds) && seconds >= 3) {
    window.setInterval(maybeReload, seconds * 1000);
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && Date.now() - lastRefresh > seconds * 1000) maybeReload();
    });
  }

  // Bulk selection is scoped to the owning form and excludes disabled rows.
  all('[data-select-all]').forEach(master => {
    const scope = master.form || master.closest('section') || document;
    const name = master.dataset.selectAll;
    const boxes = all('input[type=checkbox]', scope).filter(box => box.name === name && !box.disabled && box !== master);
    const counters = all('[data-selection-count]', scope).filter(node => node.dataset.selectionCount === name);
    const update = () => {
      const checked = boxes.filter(box => box.checked).length;
      master.checked = boxes.length > 0 && checked === boxes.length;
      master.indeterminate = checked > 0 && checked < boxes.length;
      master.disabled = boxes.length === 0;
      counters.forEach(node => { node.textContent = checked + ' выбрано'; });
    };
    master.addEventListener('change', () => {
      boxes.forEach(box => { box.checked = master.checked; });
      dirty = true;
      updateRefreshControl();
      update();
    });
    boxes.forEach(box => box.addEventListener('change', update));
    update();
  });

  all('[data-copy]').forEach(button => button.addEventListener('click', async () => {
    const value = button.dataset.copy || '';
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(value);
      else {
        const field = document.createElement('textarea');
        field.value = value;
        field.style.cssText = 'position:fixed;opacity:0;pointer-events:none';
        body.append(field);
        field.select();
        const copied = document.execCommand('copy');
        field.remove();
        if (!copied) throw new Error('clipboard unavailable');
        button.focus();
      }
      toast('Скопировано в буфер обмена');
    } catch { toast('Не удалось скопировать. Выделите текст и нажмите Ctrl+C.'); }
  }));

  all('[data-char-count]').forEach(node => {
    let field;
    let counter = node;
    if (node.matches('textarea, input')) {
      field = node;
      counter = document.createElement('span');
      counter.className = 'field-meta';
      node.after(counter);
    } else {
      try { field = one(node.dataset.charCount); } catch { return; }
    }
    if (!field) return;
    const update = () => { counter.textContent = field.value.length + ' символов'; };
    field.addEventListener('input', update);
    update();
  });

  all('input[type=password][data-password-toggle]').forEach(input => {
    const wrapper = document.createElement('div');
    wrapper.className = 'password-field';
    input.before(wrapper);
    wrapper.append(input);
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'password-toggle';
    toggle.textContent = 'Показать';
    toggle.setAttribute('aria-pressed', 'false');
    toggle.addEventListener('click', () => {
      input.type = input.type === 'password' ? 'text' : 'password';
      toggle.textContent = input.type === 'password' ? 'Показать' : 'Скрыть';
      toggle.setAttribute('aria-pressed', String(input.type === 'text'));
    });
    wrapper.append(toggle);
  });
  all('form[data-require-selection]').forEach(form => {
    form.addEventListener('submit', event => {
      const name = form.dataset.requireSelection;
      const selected = all('input[type=checkbox]', form).some(input => input.name === name && input.checked && !input.disabled);
      if (selected) return;
      event.preventDefault();
      toast('Выберите хотя бы один доступный аккаунт');
      all('input[type=checkbox]', form).find(input => input.name === name && !input.disabled)?.focus();
    });
  });
})();
