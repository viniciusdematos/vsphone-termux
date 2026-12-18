/* Content Script — Piloto Semi-Automático Roblox (VSPhone :8788)
 *
 * Automatiza preenchimento de cadastro, retry de usuário ocupado, vinculação e
 * verificação de e-mail via IMAP no próprio Chrome do usuário.
 *
 * Limite estrito: NUNCA interage com CAPTCHA / FunCaptcha / Arkose ou desafios
 * anti-bot — apenas pausa e avisa no banner para o usuário concluir na aba.
 */
(() => {
  if (window.top !== window) return;

  const POLL_MS = 1100;
  const BANNER_ID = 'vsphone-autopilot-banner';

  const MONTHS_EN = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
  const MONTHS_PT = ['jan', 'fev', 'mar', 'abr', 'mai', 'jun', 'jul', 'ago', 'set', 'out', 'nov', 'dez'];

  let currentState = null;
  let busy = false;
  let lastSignupKey = '';
  let lastStep1Key = '';
  let lastChallengeNotifiedKey = '';
  let lastEmailOpenClickAt = 0;
  let lastEmailSubmitKey = '';
  let lastVerifyClickKey = '';
  let lastCodeSubmitKey = '';
  let lastVerifyDoneKey = '';
  let lastRateLimitKey = '';

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function sendRuntimeMessage(msg) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage(msg, (res) => {
          if (chrome.runtime.lastError) {
            resolve({ ok: false, error: chrome.runtime.lastError.message });
            return;
          }
          resolve(res || { ok: false });
        });
      } catch (err) {
        resolve({ ok: false, error: err && err.message ? err.message : String(err) });
      }
    });
  }

  async function reportEvent(event, extra = {}) {
    const draftId = currentState && currentState.draft_id ? currentState.draft_id : '';
    const res = await sendRuntimeMessage({
      action: 'bridge_event',
      payload: Object.assign({ event, draft_id: draftId }, extra),
    });
    if (res && res.ok && res.state) {
      currentState = res.state;
      renderBanner(currentState);
    }
    return res;
  }

  function isVisible(el) {
    if (!el || !(el instanceof Element)) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function setNativeValue(el, value) {
    if (!el) return false;
    const strVal = String(value == null ? '' : value);
    const proto = el.tagName === 'SELECT'
      ? window.HTMLSelectElement.prototype
      : (el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype);
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    try {
      el.focus();
    } catch (_) {}
    if (desc && typeof desc.set === 'function') {
      desc.set.call(el, strVal);
    } else {
      el.value = strVal;
    }
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    el.dispatchEvent(new Event('blur', { bubbles: true }));
    return true;
  }

  function parseBirthDate(birthStr) {
    const m = /^(\d{1,2})\/(\d{1,2})\/(\d{4})$/.exec(String(birthStr || '').trim());
    if (!m) return null;
    return {
      day: parseInt(m[1], 10),
      month: parseInt(m[2], 10),
      year: parseInt(m[3], 10),
    };
  }

  function selectDropdownValue(selectEl, kind, targetNum) {
    if (!selectEl || selectEl.tagName !== 'SELECT') return false;
    const opts = Array.from(selectEl.options || []);
    if (!opts.length) return false;

    const padded = String(targetNum).padStart(2, '0');
    const plain = String(targetNum);
    let chosen = null;

    if (kind === 'month') {
      const en = MONTHS_EN[targetNum - 1] || '';
      const pt = MONTHS_PT[targetNum - 1] || '';
      chosen = opts.find((o) => {
        const v = String(o.value || '').trim().toLowerCase();
        const t = String(o.textContent || '').trim().toLowerCase();
        return v === padded || v === plain || v.startsWith(en) || t.startsWith(en) || t.startsWith(pt);
      });
      if (!chosen && opts.length >= 13 && targetNum >= 1 && targetNum <= 12) {
        chosen = opts[targetNum];
      }
    } else if (kind === 'day') {
      chosen = opts.find((o) => {
        const v = String(o.value || '').trim();
        const t = String(o.textContent || '').trim();
        return v === padded || v === plain || parseInt(t, 10) === targetNum;
      });
    } else if (kind === 'year') {
      chosen = opts.find((o) => {
        const v = String(o.value || '').trim();
        const t = String(o.textContent || '').trim();
        return v === plain || t === plain || t.includes(plain);
      });
    }

    if (!chosen) return false;
    if (selectEl.value !== chosen.value) {
      setNativeValue(selectEl, chosen.value);
    }
    return selectEl.value === chosen.value;
  }

  function isChallengeVisible() {
    const challengeSelectors = [
      'iframe[src*="arkose" i]',
      'iframe[src*="funcaptcha" i]',
      'iframe[src*="captcha" i]',
      'iframe[title*="verification" i]',
      'iframe[title*="challenge" i]',
      '[id*="arkose" i]',
      '[id*="funcaptcha" i]',
      '[id*="challenge-modal" i]',
      '[data-testid*="challenge" i]',
      '.challenge-container',
    ];
    for (const sel of challengeSelectors) {
      const nodes = document.querySelectorAll(sel);
      for (const n of nodes) {
        if (isVisible(n)) return true;
      }
    }
    const dialogs = document.querySelectorAll('[role="dialog"], .modal-dialog, .modal-content');
    for (const d of dialogs) {
      if (!isVisible(d)) continue;
      const txt = (d.textContent || '').toLowerCase();
      if (
        (txt.includes('verification') || txt.includes('verificação') || txt.includes('verify')) &&
        (txt.includes('puzzle') || txt.includes('human') || txt.includes('robot') || txt.includes('challenge') || txt.includes('desafio') || txt.includes('quebra-cabeça'))
      ) {
        return true;
      }
    }
    return false;
  }

  function detectRateLimitText() {
    const selectors = [
      '#signup-GeneralError',
      '[id*="GeneralError" i]',
      '[role="alert"]',
      '.text-error',
      '.alert-warning',
      '.alert-danger',
    ];
    for (const sel of selectors) {
      const nodes = document.querySelectorAll(sel);
      for (const n of nodes) {
        if (!isVisible(n)) continue;
        const txt = (n.textContent || '').trim();
        const low = txt.toLowerCase();
        if (
          low.includes('too many') ||
          low.includes('muitas tentativas') ||
          low.includes('rate limit') ||
          low.includes('try again later') ||
          low.includes('tente novamente mais tarde')
        ) {
          return txt;
        }
      }
    }
    return '';
  }

  function firePointerClick(el) {
    if (!el) return;
    try {
      el.scrollIntoView({ block: 'nearest' });
    } catch (_) {}
    try {
      el.focus();
    } catch (_) {}
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : { left: 0, top: 0, width: 0, height: 0 };
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const ptrOpts = {
      bubbles: true,
      cancelable: true,
      composed: true,
      view: window,
      clientX: cx,
      clientY: cy,
      button: 0,
      buttons: 1,
      pointerId: 1,
      pointerType: 'mouse',
      isPrimary: true,
    };
    const mouseOpts = {
      bubbles: true,
      cancelable: true,
      composed: true,
      view: window,
      clientX: cx,
      clientY: cy,
      button: 0,
      buttons: 1,
    };
    try {
      if (typeof window.PointerEvent === 'function') {
        el.dispatchEvent(new PointerEvent('pointerdown', ptrOpts));
      }
      el.dispatchEvent(new MouseEvent('mousedown', mouseOpts));
      if (typeof window.PointerEvent === 'function') {
        el.dispatchEvent(new PointerEvent('pointerup', Object.assign({}, ptrOpts, { buttons: 0 })));
      }
      el.dispatchEvent(new MouseEvent('mouseup', Object.assign({}, mouseOpts, { buttons: 0 })));
      el.click();
    } catch (_) {
      try {
        el.click();
      } catch (_e) {}
    }
  }

  async function selectCustomDropdown(triggerEl, kind, targetNum) {
    if (!triggerEl) return false;
    const enFull = ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december'];
    const ptFull = ['janeiro', 'fevereiro', 'março', 'abril', 'maio', 'junho', 'julho', 'agosto', 'setembro', 'outubro', 'novembro', 'dezembro'];
    const enShort = MONTHS_EN[targetNum - 1] || '';
    const ptShort = MONTHS_PT[targetNum - 1] || '';
    const padded = String(targetNum).padStart(2, '0');
    const plain = String(targetNum);

    const matchesTarget = (rawTxt) => {
      const t = String(rawTxt || '').replace(/[▼▾⌄▲▴]/g, '').trim().toLowerCase();
      if (!t || t === 'month' || t === 'day' || t === 'year' || t === 'mês' || t === 'mes' || t === 'dia' || t === 'ano') {
        return false;
      }
      if (kind === 'month') {
        return (
          t === padded ||
          t === plain ||
          t === enFull[targetNum - 1] ||
          t === ptFull[targetNum - 1] ||
          t.startsWith(enShort) ||
          t.startsWith(ptShort)
        );
      }
      if (kind === 'day') {
        return t === padded || t === plain || parseInt(t, 10) === targetNum;
      }
      if (kind === 'year') {
        return t === plain || t.includes(plain);
      }
      return false;
    };

    // Já selecionado? (No Radix Select, enquanto vazio existe data-placeholder="")
    if (!triggerEl.hasAttribute('data-placeholder') && matchesTarget(triggerEl.textContent || '')) {
      return true;
    }

    const optionSelectors = '[role="option"], [role="menuitem"], [data-radix-collection-item], [role="listbox"] li, [role="listbox"] button, [role="listbox"] div, [data-radix-popper-content-wrapper] button, [data-radix-popper-content-wrapper] div[role], ul[role="listbox"] > *';

    const findMatchingOption = (beforeNodes) => {
      const controlsId = triggerEl.getAttribute('aria-controls');
      if (controlsId) {
        const portal = document.getElementById(controlsId);
        if (portal) {
          const portalOpts = Array.from(portal.querySelectorAll('[role="option"], [data-radix-collection-item], div, li, button')).filter(
            (el) => isVisible(el) && (!el.children || el.children.length <= 2),
          );
          const foundInPortal = portalOpts.find((opt) => matchesTarget(opt.textContent || opt.getAttribute('data-value') || ''));
          if (foundInPortal) return foundInPortal;
        }
      }

      const options = Array.from(document.querySelectorAll(optionSelectors)).filter((el) => el !== triggerEl && !triggerEl.contains(el) && isVisible(el));
      const direct = options.find((opt) => matchesTarget(opt.textContent || opt.getAttribute('data-value') || ''));
      if (direct) return direct;

      // Fallback universal: elementos recém-renderizados (portal/popover sem role="option")
      if (beforeNodes) {
        const allNow = Array.from(document.querySelectorAll('li, button, div, span, a, p'));
        const freshLeaves = allNow.filter((el) => {
          if (beforeNodes.has(el) || el === triggerEl || triggerEl.contains(el)) return false;
          if (!isVisible(el)) return false;
          if (el.children && el.children.length > 2) return false;
          return matchesTarget(el.textContent || '');
        });
        if (freshLeaves.length) return freshLeaves[0];
      }
      return null;
    };

    const beforeNodes = new Set(document.querySelectorAll('li, button, div, span, a, p'));

    // Tentativa 1: PointerDown + MouseDown + Click (Radix UI Select abre no pointerdown do button[role="combobox"])
    firePointerClick(triggerEl);
    await sleep(320);
    let chosen = findMatchingOption(beforeNodes);

    // Tentativa 2: Keyboard ArrowDown / Space / Enter se o menu não abriu no pointer
    if (!chosen) {
      try {
        triggerEl.focus();
        triggerEl.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', code: 'ArrowDown', bubbles: true, cancelable: true }));
      } catch (_) {}
      await sleep(280);
      chosen = findMatchingOption(beforeNodes);
    }

    if (!chosen) {
      try {
        triggerEl.focus();
        triggerEl.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true, cancelable: true }));
      } catch (_) {}
      await sleep(280);
      chosen = findMatchingOption(beforeNodes);
    }

    if (chosen) {
      firePointerClick(chosen);
      await sleep(260);
      return !triggerEl.hasAttribute('data-placeholder') || matchesTarget(triggerEl.textContent || '');
    }

    // Fecha menu se não achou
    try {
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true }));
    } catch (_) {}
    await sleep(120);
    return false;
  }

  function findSignupElements() {
    // Inclui <select> estilizados (ex.: opacity: 0 sobreposto ou aria-hidden do Radix)
    const allSelects = Array.from(document.querySelectorAll('select'));
    const allTriggers = Array.from(
      document.querySelectorAll('button, [role="combobox"], [role="button"], [aria-haspopup="listbox"], [aria-haspopup="menu"], [tabindex="0"]'),
    ).filter(isVisible);

    const findSelectOrCombo = (idSel, keywords) => {
      const direct = document.querySelector(idSel);
      if (direct) {
        if (direct.tagName === 'SELECT' && (isVisible(direct) || (direct.options && direct.options.length > 5))) {
          return { el: direct, isNative: true };
        }
        // No layout novo Radix UI, #MonthDropdown/#DayDropdown/#YearDropdown são <div> wrappers
        // contendo <button role="combobox"> + <select aria-hidden="true"> dentro!
        const innerCombo = direct.querySelector('button[role="combobox"], [role="combobox"], button');
        const innerSel = direct.querySelector('select');
        if (innerCombo && isVisible(innerCombo)) {
          return { el: innerCombo, isNative: false, hiddenSelect: innerSel || null };
        }
        if (innerSel && innerSel.options && innerSel.options.length > 5) {
          return { el: innerSel, isNative: true };
        }
      }

      const nativeSel = allSelects.find((s) => {
        if (!s.options || s.options.length < 5) return false;
        const meta = `${s.id} ${s.name} ${s.getAttribute('aria-label') || ''} ${(s.options[0] && s.options[0].textContent) || ''}`.toLowerCase();
        return keywords.some((k) => meta.includes(k));
      });
      if (nativeSel && isVisible(nativeSel)) return { el: nativeSel, isNative: true };

      const combo = allTriggers.find((b) => {
        const txt = (b.textContent || '').trim().toLowerCase();
        const aria = (b.getAttribute('aria-label') || '').trim().toLowerCase();
        const meta = `${b.id} ${b.getAttribute('name') || ''} ${aria} ${txt}`.toLowerCase();
        if (keywords.some((k) => txt === k || aria === k)) return true;
        const looksLikePicker =
          b.getAttribute('role') === 'combobox' ||
          b.getAttribute('aria-haspopup') === 'listbox' ||
          b.getAttribute('aria-haspopup') === 'menu' ||
          Boolean(b.querySelector('svg'));
        return looksLikePicker && keywords.some((k) => meta.includes(k));
      });
      if (combo) return { el: combo, isNative: false, hiddenSelect: nativeSel || null };

      // Fallback: div/span clicável com texto exato "Month"/"Day"/"Year"
      const exactDiv = Array.from(document.querySelectorAll('div, span')).find((el) => {
        if (!isVisible(el)) return false;
        if (el.children && el.children.length > 3) return false;
        const txt = (el.textContent || '').trim().toLowerCase();
        return keywords.some((k) => txt === k);
      });
      if (exactDiv) {
        const clickable = exactDiv.closest('button, [role="combobox"], [role="button"], [tabindex]') || exactDiv;
        return { el: clickable, isNative: false, hiddenSelect: nativeSel || null };
      }

      if (nativeSel) return { el: nativeSel, isNative: true };
      return null;
    };

    let monthCtrl = findSelectOrCombo('#MonthDropdown', ['month', 'mês', 'mes']);
    let dayCtrl = findSelectOrCombo('#DayDropdown', ['day', 'dia']);
    let yearCtrl = findSelectOrCombo('#YearDropdown', ['year', 'ano']);

    // Fallback posicional: se o label "Birthday" tem 3 pickers lado a lado (ex.: após já selecionar 1 deles)
    if (!monthCtrl || !dayCtrl || !yearCtrl) {
      const bdayLabel = Array.from(document.querySelectorAll('label, span, div, p')).find((el) => {
        if (!isVisible(el)) return false;
        const t = (el.textContent || '').trim().toLowerCase();
        return t === 'birthday' || t === 'birthday *' || t === 'data de nascimento' || t === 'data de nascimento *';
      });
      if (bdayLabel) {
        let container = bdayLabel.parentElement;
        for (let depth = 0; depth < 3 && container; depth += 1) {
          const pickers = Array.from(
            container.querySelectorAll('select, button[role="combobox"], [role="combobox"], button[aria-haspopup], button, [tabindex="0"]'),
          ).filter((el) => {
            if (!isVisible(el)) return false;
            const t = (el.textContent || '').trim().toLowerCase();
            return t !== 'male' && t !== 'female' && t !== 'continue' && t !== 'sign up' && t !== 'google' && t !== 'apple';
          });
          if (pickers.length === 3) {
            if (!monthCtrl) monthCtrl = { el: pickers[0], isNative: pickers[0].tagName === 'SELECT' };
            if (!dayCtrl) dayCtrl = { el: pickers[1], isNative: pickers[1].tagName === 'SELECT' };
            if (!yearCtrl) yearCtrl = { el: pickers[2], isNative: pickers[2].tagName === 'SELECT' };
            break;
          }
          container = container.parentElement;
        }
      }
    }

    const inputs = Array.from(document.querySelectorAll('input')).filter(isVisible);
    const usernameEl =
      [
        document.querySelector('#signup-username'),
        document.querySelector('input[name="signupUsername"]'),
        document.querySelector('input[name="username"]'),
        document.querySelector('input[autocomplete="username"]'),
      ].find((el) => el && isVisible(el)) ||
      inputs.find((el) => {
        const t = (el.type || 'text').toLowerCase();
        if (t === 'password' || t === 'hidden' || t === 'checkbox' || t === 'radio') return false;
        const meta = `${el.id} ${el.name} ${el.placeholder || ''} ${el.getAttribute('aria-label') || ''}`.toLowerCase();
        return meta.includes('username') || meta.includes('usuário') || meta.includes('usuario') || meta.includes('real name') || meta.includes('nome real');
      }) ||
      null;

    const passwordEl =
      [
        document.querySelector('#signup-v2-password'),
        document.querySelector('#signup-password'),
        document.querySelector('input[name="signupPassword"]'),
        document.querySelector('input[name="password"]'),
        document.querySelector('input[autocomplete="new-password"]'),
      ].find((el) => el && isVisible(el)) ||
      inputs.find((el) => (el.type || '').toLowerCase() === 'password') ||
      null;

    const buttons = Array.from(document.querySelectorAll('button, input[type="submit"]')).filter(isVisible);
    const continueBtn = buttons.find((b) => {
      const txt = (b.textContent || b.value || b.getAttribute('aria-label') || '').trim().toLowerCase();
      return txt === 'continue' || txt === 'continuar' || txt === 'next' || txt === 'próximo' || txt === 'proximo';
    }) || null;

    const submitBtn =
      [
        document.querySelector('#signup-button'),
        document.querySelector('button[data-testid="signup-button"]'),
      ].find((el) => el && isVisible(el)) ||
      buttons.find((b) => {
        const txt = (b.textContent || b.value || b.getAttribute('aria-label') || '').trim().toLowerCase();
        return (
          txt === 'sign up' ||
          txt === 'cadastrar-se' ||
          txt === 'cadastrar' ||
          txt === 'create account' ||
          txt === 'criar conta' ||
          txt === 'add password' ||
          txt === 'adicionar senha' ||
          txt.includes('sign up') ||
          txt.includes('create account') ||
          txt.includes('add password')
        );
      }) ||
      (passwordEl ? (passwordEl.closest('form') || document).querySelector('button[type="submit"]') : null) ||
      null;

    let genderBtns = [
      document.querySelector('#MaleButton'),
      document.querySelector('#FemaleButton'),
    ].filter((el) => el && isVisible(el));
    if (!genderBtns.length) {
      genderBtns = buttons.filter((b) => {
        const txt = (b.textContent || '').trim().toLowerCase();
        return txt === 'male' || txt === 'female' || txt === 'masculino' || txt === 'feminino';
      });
    }

    return { monthCtrl, dayCtrl, yearCtrl, usernameEl, passwordEl, continueBtn, submitBtn, genderBtns };
  }

  function getUsernameValidationError(usernameEl) {
    const candidates = [
      document.querySelector('#signup-usernameInputValidation'),
      document.querySelector('[id*="username"][id*="Validation" i]'),
    ].filter(Boolean);

    if (usernameEl && usernameEl.parentElement) {
      const parent = usernameEl.closest('.form-group, div') || usernameEl.parentElement;
      parent.querySelectorAll('.text-error, [role="alert"], p, span').forEach((el) => {
        if (el !== usernameEl && !candidates.includes(el)) candidates.push(el);
      });
    }

    const ignoreChecklistPatterns = [
      'not already in use',
      'não está em uso',
      'nao esta em uso',
      'between 3 and 20',
      'contains only letters',
      'does not start or end',
      'birthday must be set',
    ];

    const badPatterns = [
      'already in use',
      'already taken',
      'já está em uso',
      'ja esta em uso',
      'not appropriate',
      'não é apropriado',
      'nao e apropriado',
      'try another',
      'tente outro',
      'not available',
      'indisponível',
      'indisponivel',
      'invalid username',
      'nome de usuário inválido',
    ];

    for (const el of candidates) {
      if (!isVisible(el)) continue;
      const txt = (el.textContent || '').trim();
      const low = txt.toLowerCase();
      if (!low) continue;
      if (ignoreChecklistPatterns.some((p) => low.includes(p))) {
        continue;
      }
      if (badPatterns.some((p) => low.includes(p))) {
        return txt;
      }
    }
    return '';
  }

  async function handleSignupPhase(st) {
    const path = (window.location.pathname || '').toLowerCase();
    const isSignupRoute =
      path === '/' ||
      path.includes('createaccount') ||
      path.includes('signup') ||
      Boolean(document.querySelector('#signup-username'));

    if (!isSignupRoute) return;

    if (isChallengeVisible()) {
      const cKey = `signup:${st.draft_id}:${st.revision}`;
      if (lastChallengeNotifiedKey !== cKey) {
        lastChallengeNotifiedKey = cKey;
        await reportEvent('challenge_visible', {
          detail: 'Desafio detectado no cadastro — resolva na aba do Chrome e o piloto continua sozinho.',
        });
      }
      return;
    }

    const rateErr = detectRateLimitText();
    if (rateErr) {
      const rKey = `rl:${st.draft_id}:${rateErr}`;
      if (lastRateLimitKey !== rKey) {
        lastRateLimitKey = rKey;
        await reportEvent('rate_limited', { detail: `Rate limit Roblox: ${rateErr}` });
      }
      return;
    }

    const attemptKey = `${st.draft_id}:${st.revision}`;
    if (lastSignupKey === attemptKey) return;

    const els = findSignupElements();

    // Fluxo em 2 etapas — Etapa 1: Birthday + Username + Gender + botão Continue (sem campo de senha ainda)
    if (els.usernameEl && !els.passwordEl && els.continueBtn) {
      if (lastStep1Key === attemptKey) return;
      const birth = parseBirthDate(st.birth_date);
      let bdayOk = true;
      if (birth) {
        const hasBirthdaySection = (document.body && document.body.innerText || '').toLowerCase().includes('birthday')
          || (document.body && document.body.innerText || '').toLowerCase().includes('nascimento');
        if (hasBirthdaySection && (!els.monthCtrl || !els.dayCtrl || !els.yearCtrl)) {
          bdayOk = false;
        }
        if (els.monthCtrl) {
          let okM = els.monthCtrl.isNative
            ? selectDropdownValue(els.monthCtrl.el, 'month', birth.month)
            : await selectCustomDropdown(els.monthCtrl.el, 'month', birth.month);
          if (!okM && els.monthCtrl.hiddenSelect) {
            okM = selectDropdownValue(els.monthCtrl.hiddenSelect, 'month', birth.month);
          }
          bdayOk = bdayOk && okM;
        }
        if (els.dayCtrl) {
          let okD = els.dayCtrl.isNative
            ? selectDropdownValue(els.dayCtrl.el, 'day', birth.day)
            : await selectCustomDropdown(els.dayCtrl.el, 'day', birth.day);
          if (!okD && els.dayCtrl.hiddenSelect) {
            okD = selectDropdownValue(els.dayCtrl.hiddenSelect, 'day', birth.day);
          }
          bdayOk = bdayOk && okD;
        }
        if (els.yearCtrl) {
          let okY = els.yearCtrl.isNative
            ? selectDropdownValue(els.yearCtrl.el, 'year', birth.year)
            : await selectCustomDropdown(els.yearCtrl.el, 'year', birth.year);
          if (!okY && els.yearCtrl.hiddenSelect) {
            okY = selectDropdownValue(els.yearCtrl.hiddenSelect, 'year', birth.year);
          }
          bdayOk = bdayOk && okY;
        }
      }

      if (!bdayOk) {
        // Re-tenta no próximo tick antes de preencher username para evitar "Birthday must be set first"
        return;
      }

      if (els.usernameEl.value !== st.username) {
        setNativeValue(els.usernameEl, st.username);
      } else {
        // Revalida username caso já estivesse preenchido antes da data ser setada
        setNativeValue(els.usernameEl, st.username);
      }

      if (els.genderBtns.length) {
        const anySelected = els.genderBtns.some(
          (b) =>
            b.getAttribute('aria-checked') === 'true' ||
            b.getAttribute('aria-pressed') === 'true' ||
            b.classList.contains('selected') ||
            b.classList.contains('active'),
        );
        if (!anySelected) {
          const pick = els.genderBtns[Math.floor(Math.random() * els.genderBtns.length)];
          try {
            pick.click();
          } catch (_) {}
        }
      }

      await sleep(1150);
      if (isChallengeVisible()) {
        await reportEvent('challenge_visible');
        return;
      }

      const userErr = getUsernameValidationError(els.usernameEl);
      if (userErr) {
        await reportEvent('username_taken', { detail: userErr });
        return;
      }

      if (els.continueBtn.disabled || els.continueBtn.getAttribute('aria-disabled') === 'true') {
        await sleep(700);
        const userErr2 = getUsernameValidationError(els.usernameEl);
        if (userErr2) {
          await reportEvent('username_taken', { detail: userErr2 });
          return;
        }
        if (els.continueBtn.disabled || els.continueBtn.getAttribute('aria-disabled') === 'true') {
          return;
        }
      }

      lastStep1Key = attemptKey;
      els.continueBtn.click();
      await reportEvent('signup_filling', {
        detail: `Etapa 1 enviada (${st.username}) — aguardando tela de senha...`,
      });
      return;
    }

    // Fluxo em 2 etapas — Etapa 2: somente campo de senha visível + botão Sign Up / Create Account / Continue
    if (els.passwordEl && !els.usernameEl) {
      const step2Btn = els.submitBtn || els.continueBtn;
      if (!step2Btn) return;
      if (els.passwordEl.value !== st.password) {
        setNativeValue(els.passwordEl, st.password);
      }
      await sleep(600);
      if (isChallengeVisible()) {
        await reportEvent('challenge_visible');
        return;
      }
      if (step2Btn.disabled || step2Btn.getAttribute('aria-disabled') === 'true') {
        return;
      }
      lastSignupKey = attemptKey;
      step2Btn.click();
      await sleep(600);
      await reportEvent('signup_submitted', {
        detail: `Cadastro enviado (${st.username}). Resolva o desafio na aba se aparecer — o piloto continua sozinho após o login.`,
      });
      return;
    }

    // Fluxo clássico em 1 etapa: Birthday + Username + Password + Sign Up juntos
    if (!els.usernameEl || !els.passwordEl || !els.submitBtn) {
      return;
    }

    const birth = parseBirthDate(st.birth_date);
    if (birth) {
      if (els.monthCtrl) {
        if (els.monthCtrl.isNative) selectDropdownValue(els.monthCtrl.el, 'month', birth.month);
        else await selectCustomDropdown(els.monthCtrl.el, 'month', birth.month);
      }
      if (els.dayCtrl) {
        if (els.dayCtrl.isNative) selectDropdownValue(els.dayCtrl.el, 'day', birth.day);
        else await selectCustomDropdown(els.dayCtrl.el, 'day', birth.day);
      }
      if (els.yearCtrl) {
        if (els.yearCtrl.isNative) selectDropdownValue(els.yearCtrl.el, 'year', birth.year);
        else await selectCustomDropdown(els.yearCtrl.el, 'year', birth.year);
      }
    }

    if (els.usernameEl.value !== st.username) {
      setNativeValue(els.usernameEl, st.username);
    }
    if (els.passwordEl.value !== st.password) {
      setNativeValue(els.passwordEl, st.password);
    }

    if (els.genderBtns.length) {
      const anySelected = els.genderBtns.some(
        (b) =>
          b.getAttribute('aria-checked') === 'true' ||
          b.getAttribute('aria-pressed') === 'true' ||
          b.classList.contains('selected') ||
          b.classList.contains('active'),
      );
      if (!anySelected) {
        const pick = els.genderBtns[Math.floor(Math.random() * els.genderBtns.length)];
        try {
          pick.click();
        } catch (_) {}
      }
    }

    // Aguarda a validação assíncrona do username pelo Roblox
    await sleep(1150);

    if (isChallengeVisible()) {
      await reportEvent('challenge_visible');
      return;
    }

    const userErr = getUsernameValidationError(els.usernameEl);
    if (userErr) {
      await reportEvent('username_taken', { detail: userErr });
      return;
    }

    if (els.submitBtn.disabled || els.submitBtn.getAttribute('aria-disabled') === 'true') {
      await sleep(700);
      const userErr2 = getUsernameValidationError(els.usernameEl);
      if (userErr2) {
        await reportEvent('username_taken', { detail: userErr2 });
        return;
      }
      if (els.submitBtn.disabled || els.submitBtn.getAttribute('aria-disabled') === 'true') {
        return;
      }
    }

    lastSignupKey = attemptKey;
    els.submitBtn.click();
    await sleep(600);
    await reportEvent('signup_submitted', {
      detail: `Cadastro enviado (${st.username}). Resolva o desafio na aba se aparecer — o piloto continua sozinho após o login.`,
    });
  }

  async function handleWaitingChallengePhase(st) {
    if (isChallengeVisible()) {
      const cKey = `wait:${st.draft_id}`;
      if (lastChallengeNotifiedKey !== cKey) {
        lastChallengeNotifiedKey = cKey;
        await reportEvent('challenge_visible', {
          detail: 'Desafio na tela — conclua na aba do Chrome e o piloto continua automaticamente após o login.',
        });
      }
      return;
    }
    const rateErr = detectRateLimitText();
    if (rateErr) {
      const rKey = `rl:${st.draft_id}:${rateErr}`;
      if (lastRateLimitKey !== rKey) {
        lastRateLimitKey = rKey;
        await reportEvent('rate_limited', { detail: `Rate limit Roblox: ${rateErr}` });
      }
    }
  }

  function findEmailDialogElements() {
    const dialogs = Array.from(document.querySelectorAll('[role="dialog"], .modal-dialog, .modal-content, form')).filter(isVisible);
    for (const box of dialogs) {
      const emailInput = Array.from(box.querySelectorAll('input')).find((inp) => {
        if (!isVisible(inp)) return false;
        const type = (inp.type || 'text').toLowerCase();
        if (type === 'password' || type === 'hidden' || type === 'checkbox' || type === 'radio') return false;
        const meta = `${type} ${inp.id} ${inp.name} ${inp.placeholder || ''} ${inp.getAttribute('aria-label') || ''}`.toLowerCase();
        return type === 'email' || meta.includes('email') || meta.includes('e-mail');
      });
      if (!emailInput) continue;

      const pwdInput = Array.from(box.querySelectorAll('input[type="password"]')).find(isVisible) || null;
      const submitBtn = Array.from(box.querySelectorAll('button, input[type="submit"]')).find((b) => {
        if (!isVisible(b)) return false;
        const txt = (b.textContent || b.value || '').trim().toLowerCase();
        if (!txt) return false;
        if (txt.includes('cancel') || txt.includes('close') || txt.includes('fechar') || txt.includes('voltar')) return false;
        return (
          txt.includes('add email') ||
          txt.includes('adicionar e-mail') ||
          txt.includes('adicionar email') ||
          txt === 'add' ||
          txt === 'adicionar' ||
          txt === 'save' ||
          txt === 'salvar' ||
          txt === 'continue' ||
          txt === 'continuar' ||
          txt === 'verify' ||
          txt === 'verificar' ||
          txt.includes('send') ||
          txt.includes('enviar')
        );
      }) || null;

      return { box, emailInput, pwdInput, submitBtn };
    }
    return null;
  }

  function findAddEmailTriggerButton() {
    const direct = [
      document.querySelector('#email-address-button'),
      document.querySelector('button[data-testid*="add-email" i]'),
      document.querySelector('button[data-testid*="email" i]'),
    ].find((el) => el && isVisible(el));
    if (direct) return direct;

    const buttons = Array.from(document.querySelectorAll('button, a[role="button"], [role="button"]')).filter(isVisible);
    const byText = buttons.find((b) => {
      const txt = (b.textContent || b.getAttribute('aria-label') || '').trim().toLowerCase();
      return (
        txt === 'add email' ||
        txt === 'adicionar e-mail' ||
        txt === 'adicionar email' ||
        txt.includes('add email') ||
        txt.includes('adicionar e-mail') ||
        txt.includes('adicionar endereço de e-mail')
      );
    });
    if (byText) return byText;

    // Fallback: ícone de edição na linha "Email Address" / "Endereço de e-mail"
    const labels = Array.from(document.querySelectorAll('div, span, label, h3, h4, dt')).filter(isVisible);
    for (const lbl of labels) {
      const txt = (lbl.textContent || '').trim().toLowerCase();
      if (txt === 'email address' || txt === 'endereço de e-mail' || txt === 'endereco de e-mail' || txt === 'e-mail') {
        const row = lbl.closest('.form-group, .setting-row, .account-info-row, tr, section, div');
        if (!row) continue;
        const editBtn = row.querySelector('button, .icon-edit, [role="button"]');
        if (editBtn && isVisible(editBtn)) return editBtn;
      }
    }
    return null;
  }

  async function handleAddingEmailPhase(st) {
    if (isChallengeVisible()) {
      const cKey = `email-ch:${st.draft_id}`;
      if (lastChallengeNotifiedKey !== cKey) {
        lastChallengeNotifiedKey = cKey;
        await reportEvent('challenge_visible', {
          detail: 'Desafio detectado ao adicionar e-mail — conclua na aba do Chrome para o piloto continuar.',
        });
      }
      return;
    }

    const path = (window.location.pathname || '').toLowerCase();
    if (!path.includes('/my/account')) return;

    const bodyText = (document.body && document.body.innerText ? document.body.innerText : '').toLowerCase();
    const targetEmailLow = String(st.email || '').trim().toLowerCase();

    // Já está verificado?
    if (
      targetEmailLow &&
      bodyText.includes(targetEmailLow) &&
      (bodyText.includes('verified') || bodyText.includes('verificado')) &&
      !bodyText.includes('unverified') &&
      !bodyText.includes('não verificado') &&
      !bodyText.includes('pending verification') &&
      !bodyText.includes('verificação pendente')
    ) {
      const vKey = `verified:${st.draft_id}`;
      if (lastVerifyDoneKey !== vKey) {
        lastVerifyDoneKey = vKey;
        await reportEvent('email_verified');
      }
      return;
    }

    // Já submetido e aguardando verificação?
    if (
      lastEmailSubmitKey === st.draft_id &&
      (bodyText.includes('pending verification') ||
        bodyText.includes('verificação pendente') ||
        bodyText.includes('verificacao pendente') ||
        bodyText.includes('check your email') ||
        bodyText.includes('verifique seu e-mail') ||
        bodyText.includes('email has been sent') ||
        bodyText.includes('e-mail enviado'))
    ) {
      await reportEvent('email_submitted');
      return;
    }

    const dialog = findEmailDialogElements();
    if (dialog) {
      if (lastEmailSubmitKey === st.draft_id) return;
      setNativeValue(dialog.emailInput, st.email || '');
      if (dialog.pwdInput && st.password) {
        setNativeValue(dialog.pwdInput, st.password);
      }
      await sleep(350);
      if (dialog.submitBtn && !dialog.submitBtn.disabled) {
        lastEmailSubmitKey = st.draft_id;
        dialog.submitBtn.click();
        await sleep(1400);
        if (isChallengeVisible()) {
          lastEmailSubmitKey = '';
          await reportEvent('challenge_visible', {
            detail: 'Desafio detectado ao salvar e-mail — conclua na aba do Chrome para o piloto continuar.',
          });
          return;
        }
        await reportEvent('email_submitted');
      }
      return;
    }

    // Abre o modal de adicionar e-mail (com throttle)
    const now = Date.now();
    if (now - lastEmailOpenClickAt < 3200) return;
    const triggerBtn = findAddEmailTriggerButton();
    if (triggerBtn) {
      lastEmailOpenClickAt = now;
      triggerBtn.click();
    }
  }

  async function handleVerifyingEmailPhase(st) {
    if (isChallengeVisible()) {
      await reportEvent('challenge_visible', {
        detail: 'Desafio detectado na verificação de e-mail — conclua na aba do Chrome.',
      });
      return;
    }

    const path = (window.location.pathname || '').toLowerCase();
    const bodyText = (document.body && document.body.innerText ? document.body.innerText : '').toLowerCase();

    // 1) Fluxo via link /account/settings/verify-email?ticket=...
    if (path.includes('verify-email')) {
      const donePatterns = [
        'email verified',
        'has been verified',
        'e-mail verificado',
        'email verificado',
        'foi verificado',
        'thank you for verifying',
        'obrigado por verificar',
        'congratulations',
        'parabéns',
      ];
      if (donePatterns.some((p) => bodyText.includes(p))) {
        const vKey = `verified:${st.draft_id}`;
        if (lastVerifyDoneKey !== vKey) {
          lastVerifyDoneKey = vKey;
          await sleep(700);
          await reportEvent('email_verified');
        }
        return;
      }

      const errPatterns = ['expired', 'expirado', 'invalid ticket', 'link inválido', 'link invalido'];
      if (errPatterns.some((p) => bodyText.includes(p))) {
        await reportEvent('page_error', {
          detail: 'Link de verificação de e-mail expirado ou inválido. Clique em Pular E-mail para salvar a conta no ESTOQUE.',
        });
        return;
      }

      // Algumas telas pedem clique em botão "Verify" / "Confirmar"
      const clickKey = `vclick:${st.draft_id}`;
      if (lastVerifyClickKey !== clickKey) {
        const btn = Array.from(document.querySelectorAll('button, a[role="button"]')).find((b) => {
          if (!isVisible(b)) return false;
          const txt = (b.textContent || '').trim().toLowerCase();
          return txt === 'verify' || txt === 'verify email' || txt === 'verificar' || txt === 'confirmar' || txt === 'confirm';
        });
        if (btn) {
          lastVerifyClickKey = clickKey;
          btn.click();
          await sleep(1200);
        }
      }
      return;
    }

    // Se redirecionou para /my/account ou /home após abrir verify-email com sucesso
    if (st.verify_url && (path.includes('/my/account') || path.includes('/home'))) {
      if (
        (bodyText.includes('verified') || bodyText.includes('verificado')) &&
        !bodyText.includes('pending verification') &&
        !bodyText.includes('verificação pendente')
      ) {
        const vKey = `verified:${st.draft_id}`;
        if (lastVerifyDoneKey !== vKey) {
          lastVerifyDoneKey = vKey;
          await reportEvent('email_verified');
        }
        return;
      }
    }

    // 2) Fluxo via código de 6 dígitos (caso Roblox peça OTP na tela)
    if (st.code && lastCodeSubmitKey !== `${st.draft_id}:${st.code}`) {
      const codeInput = Array.from(document.querySelectorAll('input')).find((inp) => {
        if (!isVisible(inp)) return false;
        const meta = `${inp.id} ${inp.name} ${inp.autocomplete || ''} ${inp.placeholder || ''} ${inp.getAttribute('aria-label') || ''}`.toLowerCase();
        return (
          inp.autocomplete === 'one-time-code' ||
          inp.maxLength === 6 ||
          meta.includes('code') ||
          meta.includes('código') ||
          meta.includes('codigo') ||
          meta.includes('otp')
        );
      });
      if (codeInput) {
        setNativeValue(codeInput, st.code);
        await sleep(300);
        const scope = codeInput.closest('[role="dialog"], .modal-dialog, form') || document;
        const submitBtn = Array.from(scope.querySelectorAll('button, input[type="submit"]')).find((b) => {
          if (!isVisible(b) || b.disabled) return false;
          const txt = (b.textContent || b.value || '').trim().toLowerCase();
          return txt.includes('verify') || txt.includes('verificar') || txt.includes('confirm') || txt.includes('submit') || txt.includes('enviar');
        });
        if (submitBtn) {
          lastCodeSubmitKey = `${st.draft_id}:${st.code}`;
          submitBtn.click();
          await sleep(1500);
          await reportEvent('email_verified');
        }
      }
    }
  }

  function removeBanner() {
    const existing = document.getElementById(BANNER_ID);
    if (existing) existing.remove();
  }

  function phaseStyle(phase) {
    if (phase === 'waiting_challenge') {
      return { bg: '#451a03', border: '#f59e0b', dot: '#fbbf24', label: 'Aguardando você resolver o desafio' };
    }
    if (phase === 'paused_error') {
      return { bg: '#450a0a', border: '#ef4444', dot: '#f87171', label: 'Pausado (atenção necessária)' };
    }
    if (phase === 'finalizing') {
      return { bg: '#064e3b', border: '#10b981', dot: '#34d399', label: 'Salvando no ESTOQUE' };
    }
    return { bg: '#0f172a', border: '#38bdf8', dot: '#38bdf8', label: 'Piloto Auto ativo' };
  }

  function renderBanner(st) {
    const ap = st && st.autopilot;
    if (!ap || !ap.enabled) {
      removeBanner();
      return;
    }

    let box = document.getElementById(BANNER_ID);
    if (!box) {
      box = document.createElement('div');
      box.id = BANNER_ID;
      box.style.cssText = [
        'position:fixed',
        'right:14px',
        'bottom:14px',
        'z-index:2147483647',
        'width:315px',
        'max-width:calc(100vw - 28px)',
        'border-radius:10px',
        'padding:10px 12px',
        'color:#f8fafc',
        'font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",sans-serif',
        'font-size:12px',
        'line-height:1.35',
        'box-shadow:0 10px 28px rgba(0,0,0,0.48)',
      ].join(';');
      document.documentElement.appendChild(box);
    }

    const stStyle = phaseStyle(ap.phase);
    box.style.background = stStyle.bg;
    box.style.border = `1.5px solid ${stStyle.border}`;

    const accountTag = st.has_draft
      ? `${st.email_id === 'avulsa' ? 'Avulsa' : `#${st.email_id}`} · ${st.username || ''}`
      : 'Sem rascunho';

    const canSkipEmail =
      Boolean(st.has_fresh_cookie) &&
      ['adding_email', 'waiting_imap', 'verifying_email', 'paused_error'].includes(ap.phase);
    const canRetry = ap.phase === 'paused_error';

    box.innerHTML = '';

    const hdr = document.createElement('div');
    hdr.style.cssText = 'display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:5px;';

    const left = document.createElement('div');
    left.style.cssText = 'display:flex;align-items:center;gap:6px;font-weight:700;font-size:12px;';
    const dot = document.createElement('span');
    dot.style.cssText = `width:8px;height:8px;border-radius:50%;background:${stStyle.dot};box-shadow:0 0 8px ${stStyle.dot};flex-shrink:0;`;
    const title = document.createElement('span');
    title.textContent = `VSPhone · ${stStyle.label}`;
    left.appendChild(dot);
    left.appendChild(title);

    const cnt = document.createElement('span');
    cnt.style.cssText = 'font-size:10.5px;opacity:0.85;white-space:nowrap;';
    cnt.textContent = `Feitas: ${ap.completed_in_run || 0}`;

    hdr.appendChild(left);
    hdr.appendChild(cnt);
    box.appendChild(hdr);

    const acc = document.createElement('div');
    acc.style.cssText = 'font-family:ui-monospace,Menlo,monospace;font-size:11px;color:#cbd5e1;margin-bottom:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
    acc.textContent = accountTag;
    box.appendChild(acc);

    const msg = document.createElement('div');
    msg.style.cssText = 'font-size:11.5px;color:#f1f5f9;margin-bottom:8px;word-break:break-word;';
    msg.textContent = ap.detail || st.status || 'Executando...';
    box.appendChild(msg);

    const actions = document.createElement('div');
    actions.style.cssText = 'display:flex;gap:6px;flex-wrap:wrap;';

    const makeBtn = (label, bg, onClick) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.textContent = label;
      btn.style.cssText = `border:none;border-radius:6px;padding:5px 9px;font-size:11px;font-weight:700;color:#fff;background:${bg};cursor:pointer;`;
      btn.onclick = onClick;
      return btn;
    };

    if (canRetry) {
      actions.appendChild(makeBtn('Retomar', '#0284c7', () => reportEvent('autopilot_retry')));
    }
    if (canSkipEmail) {
      actions.appendChild(makeBtn('Salvar sem E-mail', '#059669', () => reportEvent('autopilot_skip_email')));
    }
    actions.appendChild(makeBtn('Parar Piloto', '#b91c1c', () => reportEvent('autopilot_stop')));
    box.appendChild(actions);
  }

  async function tick() {
    if (busy) return;
    busy = true;
    try {
      const res = await sendRuntimeMessage({ action: 'get_autopilot_state' });
      if (!res || !res.ok || !res.state) {
        removeBanner();
        return;
      }
      currentState = res.state;
      const ap = currentState.autopilot || {};
      renderBanner(currentState);

      if (!ap.enabled || !currentState.has_draft) {
        return;
      }

      if (ap.phase === 'filling_signup') {
        await handleSignupPhase(currentState);
      } else if (ap.phase === 'waiting_challenge') {
        await handleWaitingChallengePhase(currentState);
      } else if (ap.phase === 'adding_email') {
        await handleAddingEmailPhase(currentState);
      } else if (ap.phase === 'verifying_email') {
        await handleVerifyingEmailPhase(currentState);
      }
    } catch (_) {
      // Silencioso para não interferir na página
    } finally {
      busy = false;
    }
  }

  function summarizeEl(el) {
    if (!el) return null;
    return {
      tag: el.tagName,
      id: el.id || '',
      name: el.getAttribute('name') || '',
      type: el.getAttribute('type') || '',
      role: el.getAttribute('role') || '',
      ariaLabel: el.getAttribute('aria-label') || '',
      ariaHaspopup: el.getAttribute('aria-haspopup') || '',
      placeholder: el.getAttribute('placeholder') || '',
      classes: String(el.className || '').slice(0, 100),
      text: String(el.textContent || '').trim().slice(0, 60),
      visible: isVisible(el),
      disabled: Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true',
      outerSnippet: String(el.outerHTML || '').slice(0, 220),
    };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!msg || msg.action !== 'inspect_dom') return;
    try {
      const els = findSignupElements();
      const selects = Array.from(document.querySelectorAll('select')).slice(0, 10).map((s) => ({
        ...summarizeEl(s),
        optionsCount: s.options ? s.options.length : 0,
        firstOptions: Array.from(s.options || []).slice(0, 4).map((o) => ({ v: o.value, t: o.textContent })),
      }));
      const inputs = Array.from(document.querySelectorAll('input')).filter(isVisible).slice(0, 12).map(summarizeEl);
      const buttons = Array.from(document.querySelectorAll('button, [role="combobox"], [role="button"]')).filter(isVisible).slice(0, 20).map(summarizeEl);
      sendResponse({
        ok: true,
        url: window.location.href,
        challengeVisible: isChallengeVisible(),
        detected: {
          monthCtrl: els.monthCtrl ? { isNative: els.monthCtrl.isNative, el: summarizeEl(els.monthCtrl.el), hasHiddenSelect: Boolean(els.monthCtrl.hiddenSelect) } : null,
          dayCtrl: els.dayCtrl ? { isNative: els.dayCtrl.isNative, el: summarizeEl(els.dayCtrl.el), hasHiddenSelect: Boolean(els.dayCtrl.hiddenSelect) } : null,
          yearCtrl: els.yearCtrl ? { isNative: els.yearCtrl.isNative, el: summarizeEl(els.yearCtrl.el), hasHiddenSelect: Boolean(els.yearCtrl.hiddenSelect) } : null,
          usernameEl: summarizeEl(els.usernameEl),
          passwordEl: summarizeEl(els.passwordEl),
          continueBtn: summarizeEl(els.continueBtn),
          submitBtn: summarizeEl(els.submitBtn),
          genderCount: els.genderBtns.length,
        },
        selects,
        inputs,
        buttons,
      });
    } catch (err) {
      sendResponse({ ok: false, error: err && err.message ? err.message : String(err) });
    }
    return true;
  });

  tick();
  setInterval(tick, POLL_MS);
})();
