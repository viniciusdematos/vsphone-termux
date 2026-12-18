const $ = (id) => document.getElementById(id);
let latestState = null;

function setMsg(text, isErr = false) {
  const el = $('msg');
  el.textContent = text || '';
  el.className = 'msg' + (isErr ? ' err' : '');
}

function renderAutopilot(state) {
  latestState = state || null;
  const ap = (state && state.autopilot) || {};
  const enabled = Boolean(ap.enabled);
  const apBox = $('apBox');
  const btnAp = $('btnAutopilot');
  const btnSkip = $('btnSkipEmail');

  if (state) {
    apBox.style.display = 'block';
    apBox.classList.toggle('ap-on', enabled);
    const queueTxt = `Fila: ${state.queue_available || 0} · Feitas: ${ap.completed_in_run || 0}`;
    const detail = ap.detail || (enabled ? 'Piloto ativo' : 'Piloto parado');
    apBox.innerHTML = `<strong>${enabled ? 'Piloto Auto ATIVO' : 'Piloto Auto parado'}</strong> (${queueTxt})<br/>${detail}`;
  } else {
    apBox.style.display = 'none';
  }

  if (enabled) {
    btnAp.textContent = 'Parar Piloto Auto';
    btnAp.className = 'btn b-red';
  } else {
    btnAp.textContent = 'Iniciar Piloto Auto';
    btnAp.className = 'btn b-green';
  }

  const canSkip =
    enabled &&
    Boolean(state && state.has_fresh_cookie) &&
    ['adding_email', 'waiting_imap', 'verifying_email', 'paused_error'].includes(ap.phase);
  btnSkip.style.display = canSkip ? 'block' : 'none';
}

function refreshStatus() {
  chrome.runtime.sendMessage({ action: 'get_status' }, (res) => {
    if (!res) return;
    $('dot').classList.toggle('ok', Boolean(res.connected));
    const connTxt = res.connected
      ? `<strong>Conectado</strong> (${res.panelUrl || '127.0.0.1:8788'})`
      : `<strong>Desconectado</strong>${res.error ? ` — ${res.error}` : ''}`;
    const ckTxt = res.hasCookie
      ? `Cookie .ROBLOSECURITY ativo (${res.cookieLength} chars)`
      : 'Sem cookie .ROBLOSECURITY no Chrome';
    $('infoBox').innerHTML = `${connTxt}<br/>${ckTxt}`;
    renderAutopilot(res.state || null);
  });
}

$('btnAutopilot').onclick = () => {
  const isRunning = Boolean(latestState && latestState.autopilot && latestState.autopilot.enabled);
  const payload = isRunning
    ? { event: 'autopilot_stop' }
    : {
        event: 'autopilot_start',
        verify_email: $('chkVerifyEmail').checked,
        auto_continue: true,
        clear_first: true,
      };
  setMsg(isRunning ? 'Parando Piloto Auto...' : 'Iniciando Piloto Auto...');
  chrome.runtime.sendMessage({ action: 'bridge_event', payload }, (res) => {
    if (res && res.ok) {
      renderAutopilot(res.state || null);
      setMsg(isRunning ? 'Piloto parado.' : 'Piloto iniciado! Resolva o desafio se aparecer na aba.');
    } else {
      setMsg((res && res.error) || 'Falha ao acionar Piloto Auto.', true);
    }
    refreshStatus();
  });
};

$('btnSkipEmail').onclick = () => {
  setMsg('Salvando conta no ESTOQUE sem aguardar e-mail...');
  chrome.runtime.sendMessage({ action: 'bridge_event', payload: { event: 'autopilot_skip_email' } }, (res) => {
    if (res && res.ok) {
      renderAutopilot(res.state || null);
      setMsg('Salvando conta e seguindo para a próxima!');
    } else {
      setMsg((res && res.error) || 'Falha ao pular etapa de e-mail.', true);
    }
    refreshStatus();
  });
};

$('btnPull').onclick = () => {
  setMsg('Puxando cookie...');
  chrome.runtime.sendMessage({ action: 'pull_cookie' }, (res) => {
    if (res && res.ok) {
      setMsg(res.hasCookie ? `Cookie enviado ao Painel (${res.cookieLength} chars)!` : 'Nenhum .ROBLOSECURITY encontrado no Chrome.', !res.hasCookie);
    } else {
      setMsg((res && res.error) || 'Erro ao enviar ao Painel.', true);
    }
    refreshStatus();
  });
};

$('btnClear').onclick = () => {
  setMsg('Apagando cookies Roblox sem logout...');
  chrome.runtime.sendMessage({ action: 'clear_cookies' }, (res) => {
    if (res && res.ok) {
      setMsg(`${res.removed_cookies || 0} cookie(s) apagado(s) sem logout! Cadastro aberto.`);
    } else {
      setMsg((res && res.error) || 'Falha ao apagar cookies.', true);
    }
    refreshStatus();
  });
};

refreshStatus();
