'use strict';

const $ = id => document.getElementById(id);
const wsUrl = new URL('/ws', location.href);
wsUrl.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
wsUrl.searchParams.set('motion', 'true');
let positionSequence = -1;

const defaults = {
  operator: 'Guest', serialPort: '', baudRate: '', printerName: 'Anycubic Kobra Neo',
  printerId: 'kobra-neo', connectionId: 'usb-serial',
  volX: 220, volY: 220, volZ: 250, maxNozzle: 260, maxBed: 110,
};
const state = {
  activeView: 'dashboard', theme: 'dark', visualizerTab: '3d', bedMesh: null, jogStep: 10,
  fileFilter: 'ALL', fileViewMode: 'grid', historyFilter: 'ALL', dragJob: null,
  settings: { ...defaults },
  printer: {
    status: 'Disconnected', hotendActual: 0, hotendTarget: 0, bedActual: 0, bedTarget: 0,
    x: 0, y: 0, z: 0, zOffset: 0, fanSpeed: 0, speedOverride: 100, flowOverride: 100,
    toolpathPoints: [],
  },
  thermalHistory: { hotendActual: [], hotendTarget: [], bedActual: [], bedTarget: [] },
  activeJob: null, queue: [], files: [], history: [],
  queueSettings: { autoStart: false, requireBedClear: true, cooldownBeforeNext: false, recalibrateG29: false, paused: false },
  consoleLogs: [], serverLogs: [], commandHistory: [], commandHistoryIdx: -1,
};
let socket;
let snapshot;
let liveConnected = false;
let httpAvailable = false;
let refreshPending = false;
let filesPending = false;
let manualPending = false;
let lastLogsKey = '';
let clearedLogs = new Set();
let lastError = '';
let queueKey = '';
let filesKey = '';
let historyKey = '';
let previewRequest = 0;
let modalReturnFocus = null;
const pendingControls = new Set();
const dirtyInputs = new Set();

function escapeHTML(value) {
  return String(value ?? '').replace(/[&<>"']/g, char => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[char]);
}

function showToast(message, type = 'info') {
  const toast = document.createElement('div');
  toast.className = 'pointer-events-auto card px-4 py-3 text-xs font-medium flex items-center justify-between gap-3 border';
  if (type === 'error') toast.classList.add('border-red-500/40');
  if (type === 'success') toast.classList.add('border-emerald-500/40');
  const text = document.createElement('span');
  text.textContent = message;
  const dismiss = document.createElement('button');
  dismiss.type = 'button';
  dismiss.textContent = '×';
  dismiss.setAttribute('aria-label', 'Dismiss message');
  dismiss.addEventListener('click', () => toast.remove());
  toast.append(text, dismiss);
  $('toastContainer').append(toast);
  while ($('toastContainer').children.length > 2) $('toastContainer').firstElementChild.remove();
  setTimeout(() => toast.remove(), type === 'error' ? 8500 : 3600);
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 1024) return `${Math.max(0, bytes || 0)} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function openConfirmModal(title, message, label, callback) {
  modalReturnFocus ??= document.activeElement;
  $('modalTitle').textContent = title;
  $('modalMessage').textContent = message;
  $('modalConfirmBtn').textContent = label;
  $('modalConfirmBtn').onclick = () => {
    closeConfirmModal();
    callback();
  };
  $('confirmModal').classList.remove('hidden');
  $('confirmModal').querySelector('button').focus();
}

function closeConfirmModal() {
  $('confirmModal').classList.add('hidden');
  modalReturnFocus?.focus();
  modalReturnFocus = null;
}

function logConsole(type, text, isTempPoll = false) {
  state.consoleLogs.push({ ts: new Date().toTimeString().slice(0, 8), type, text, isTempPoll });
  if (state.consoleLogs.length > 150) state.consoleLogs.shift();
  renderConsole();
}

async function request(path, method = 'GET', body, quiet = false) {
  const options = { method, cache: 'no-store' };
  if (body instanceof FormData) options.body = body;
  else if (body !== undefined) {
    options.headers = { 'Content-Type': 'application/json' };
    options.body = JSON.stringify(body);
  }
  try {
    const response = await fetch('/api' + path, options);
    const data = await response.json();
    if (!response.ok) {
      const detail = Array.isArray(data.detail) ? data.detail.map(problem => problem.msg).join('. ') : data.detail;
      throw new Error(detail || response.statusText);
    }
    return { ...data, ok: true };
  } catch (error) {
    if (!quiet) {
      logConsole('ERR', error.message);
      showToast(error.message, 'error');
    }
    return { ok: false };
  }
}

async function refreshState() {
  if (refreshPending) return;
  refreshPending = true;
  try {
    const result = await request('/state', 'GET', undefined, true);
    httpAvailable = result.ok;
    if (result.ok) applyBackendSnapshot(result);
    else if (!liveConnected) updateAvailability();
  } finally {
    refreshPending = false;
  }
}

async function action(path, { method = 'POST', body, success, control } = {}) {
  if (control && pendingControls.has(control)) return { ok: false };
  const manual = /^\/(?:calibrate\/|printer\/(?:gcode|tune|jog|mesh|autolevel|filament|pid|dry-sweep)\b)/.test(path);
  if (manual && manualPending) {
    showToast('Wait for the current printer command.', 'warn');
    return { ok: false };
  }
  if (manual) {
    manualPending = true;
    updateAvailability();
  }
  if (control) {
    pendingControls.add(control);
    control.disabled = true;
  }
  try {
    const result = await request(path, method, body);
    if (result.ok) {
      if (success) showToast(success, 'success');
      await refreshState();
    }
    return result;
  } finally {
    pendingControls.delete(control);
    if (control) control.disabled = false;
    if (manual) manualPending = false;
    updateAvailability();
  }
}

function connectWebSocket() {
  if (socket && socket.readyState < WebSocket.CLOSING) return;
  wsUrl.searchParams.set('user', state.settings.operator);
  const connection = new WebSocket(wsUrl);
  socket = connection;
  connection.onopen = () => {
    if (connection !== socket) return;
    liveConnected = true;
    updateAvailability();
    refreshBackendFiles();
  };
  connection.onmessage = event => {
    if (connection !== socket) return;
    try {
      const update = JSON.parse(event.data);
      if (update.type === 'position') {
        if (snapshot?.studio_id === update.studio_id && applyPosition(update) && state.activeView === 'dashboard') {
          renderPosition();
          if (state.visualizerTab === '3d') drawLiveNozzle3D();
          else drawBuildPlate();
        }
      } else {
        applyBackendSnapshot(update);
      }
    } catch (error) {
      console.error('Unable to render printer state', error);
    }
  };
  connection.onclose = () => {
    if (connection !== socket) return;
    liveConnected = false;
    updateAvailability();
    refreshState();
    setTimeout(connectWebSocket, 1500);
  };
}

function updateAvailability() {
  const phase = snapshot?.state || 'disconnected';
  const online = httpAvailable || liveConnected;
  const idle = online && !manualPending && phase === 'idle' && !snapshot?.paper_test_active && !snapshot?.worker_running;
  const paper = online && !manualPending && phase === 'idle' && snapshot?.paper_test_active;
  const live = online && !manualPending && (idle || ['printing', 'paused', 'sd_external'].includes(phase));
  const paused = phase === 'paused' || snapshot?.sd_external?.paused;
  const port = snapshot?.port;
  const canStart = snapshot?.print_mode !== 'sd' || snapshot?.sd_card === 'ready';
  const disconnect = ['idle', 'awaiting_clear', 'stopped', 'error'].includes(phase) && !snapshot?.worker_running && !paper;
  const setDisabled = (id, disabled) => { if ($(id)) $(id).disabled = Boolean(disabled || pendingControls.has($(id))); };
  $('headerConnTag').textContent = !online ? 'Host offline' : snapshot?.simulated ? 'Simulator' : 'Local host';
  $('headerConnectBtn').textContent = snapshot?.reconnecting
    ? 'Retrying…'
    : ({ disconnected: 'Connect', connecting: 'Connecting…', disconnecting: 'Disconnecting…' })[phase] || 'Disconnect';
  $('headerConnectBtn').title = port ? `Serial port: ${port}` : 'Connect to the configured serial port';
  setDisabled('headerConnectBtn', !online || (!disconnect && !snapshot?.can_detach && phase !== 'disconnected'));
  setDisabled('emergencyStop', !online || (!port && phase !== 'connecting') || ['stopping', 'stopped', 'disconnecting'].includes(phase));
  setDisabled('recoverBtn', !online || !disconnect);
  setDisabled('btnStartResume', !online || !(paused || (idle && canStart && state.queue.length)));
  setDisabled('btnPause', !online || paused || !['printing', 'sd_external'].includes(phase));
  setDisabled('btnCancel', !online || !snapshot?.can_cancel);
  $('btnCancel').hidden = phase === 'uploading';
  setDisabled('cancelUploadBtn', !online || phase !== 'uploading' || !snapshot?.can_cancel);
  setDisabled('printMode', !online || !snapshot?.can_change_print_mode);
  setDisabled('cancelOperationBtn', !online || !snapshot?.can_cancel_operation);
  setDisabled('btnSkipCooldown', !online || phase !== 'cooldown');
  setDisabled('bedClearBtn', !online || phase !== 'awaiting_clear');
  setDisabled('demoJobBtn', !online);
  $('demoJobBtn').hidden = !snapshot?.simulated;
  for (const control of document.querySelectorAll('[data-availability]')) {
    const enabled = { idle, live, paper, online }[control.dataset.availability];
    control.disabled = !enabled || pendingControls.has(control);
  }
}

function setToggle(id, value) {
  $(id).dataset.checked = String(value);
  $(id).setAttribute('aria-checked', String(value));
}

async function refreshBackendFiles() {
  if (filesPending) return;
  filesPending = true;
  try {
    const response = await request('/files', 'GET', undefined, true);
    if (!response.ok) return;
    state.files = response.files.map((file, index) => ({
      id: `file-${index}`, name: file.name, sizeMb: file.size_mb, material: inferMaterial(file.name),
    }));
    if (state.activeView === 'files') renderFileLibrary();
  } finally {
    filesPending = false;
  }
}

function setField(id, value) {
  const field = $(id);
  if (field && document.activeElement !== field && !dirtyInputs.has(id)) field.value = value;
}

async function refreshSerialPorts() {
  const select = $('setSerialPort');
  if (!select) return;
  const preferred = select.value || state.settings.serialPort;
  const printerSelect = $('setPrinterExtension');
  const connectionSelect = $('setConnectionExtension');
  const result = await request('/printer/ports', 'GET', undefined, true);
  if (!result.ok) {
    $('serialPortsStatus').textContent = 'Serial scan unavailable';
    return;
  }

  if (printerSelect) {
    const preferredPrinter = printerSelect.value || state.settings.printerId || result.selected_printer;
    printerSelect.innerHTML = '';
    for (const profile of result.printers) {
      const option = document.createElement('option');
      option.value = profile.id;
      const path = profile.hierarchy?.length
        ? profile.hierarchy.join(' / ')
        : profile.name;
      option.textContent = path;
      printerSelect.append(option);
    }
    printerSelect.value = preferredPrinter;
    if (printerSelect.value) {
      state.settings.printerId = printerSelect.value;
    }
  }

  if (connectionSelect) {
    const preferredConnection = connectionSelect.value || state.settings.connectionId || result.selected_connection;
    const printerId = printerSelect?.value || state.settings.printerId || result.selected_printer;
    const printerProfile = result.printers.find(profile => profile.id === printerId);
    connectionSelect.innerHTML = '';
    for (const connection of result.connections) {
      if (printerProfile?.connection_ids?.length
        && !printerProfile.connection_ids.includes(connection.id)) continue;
      const option = document.createElement('option');
      option.value = connection.id;
      const path = connection.hierarchy?.length
        ? connection.hierarchy.join(' / ')
        : connection.name;
      option.textContent = path;
      connectionSelect.append(option);
    }
    connectionSelect.value = preferredConnection;
    if (connectionSelect.value) {
      state.settings.connectionId = connectionSelect.value;
    }
  }

  select.innerHTML = '<option value="">Auto-detect connection</option>';
  let savedFound = false;
  let printerCount = 0;
  for (const port of result.ports) {
    if (port.printer) printerCount += 1;
    const suffix = port.description && port.description !== port.device
      ? ` — ${port.description}`
      : '';
    const option = document.createElement('option');
    option.value = port.device;
    option.textContent = `${port.device}${suffix}${port.printer ? ' · Printer' : ''}`;
    select.append(option);
    if (port.device === preferred) savedFound = true;
  }
  if (preferred && !savedFound) {
    const option = document.createElement('option');
    option.value = preferred;
    option.textContent = `${preferred} — Saved`;
    select.append(option);
  }
  select.value = preferred;

  const count = result.ports.length;
  $('serialPortsStatus').textContent = printerCount
    ? `${printerCount} printer${printerCount === 1 ? '' : 's'} detected · ${count} serial device${count === 1 ? '' : 's'}`
    : count
      ? `${count} serial device${count === 1 ? '' : 's'} · No printer detected`
      : 'No serial devices detected';
}

function onPrinterExtensionChange() {
  state.settings.printerId = $('setPrinterExtension').value;
  refreshSerialPorts();
}

function onConnectionExtensionChange() {
  state.settings.connectionId = $('setConnectionExtension').value;
  refreshSerialPorts();
}

function mapBackendStatus(phase) {
  return {
    disconnected: 'Disconnected', connecting: 'Connecting', disconnecting: 'Disconnecting',
    idle: 'Idle', starting: 'Starting', uploading: 'Uploading to SD', printing: 'Printing',
    sd_external: 'Printing', paused: 'Paused', cancelling: 'Cancelling',
    finishing: 'Finishing', cooldown: 'Cooling', ejecting: 'Ejecting',
    awaiting_clear: 'Waiting for Bed Clear', calibrating: 'Calibrating',
    cancelling_operation: 'Cancelling', working: 'Working',
    error: 'Halted', stopped: 'Halted', stopping: 'Stopping',
  }[phase] || 'Unknown';
}

function inferMaterial(name) {
  return (name.match(/petg|abs|tpu|pla/i)?.[0] || 'PLA').toUpperCase();
}

function applyPosition(update) {
  if (update.sequence < positionSequence) return false;
  positionSequence = update.sequence;
  Object.assign(state.printer, update.pos);
  return true;
}

function applyBackendSnapshot(snap) {
  if (snapshot?.studio_id === snap.studio_id && snap.sequence < snapshot.sequence) return;
  if (snapshot && snapshot.studio_id !== snap.studio_id) {
    clearedLogs.clear();
    lastLogsKey = '';
    lastError = '';
    state.activeJob = null;
    positionSequence = -1;
  }
  const previous = snapshot;
  snapshot = snap;
  const p = state.printer;
  p.status = snap.sd_external?.paused ? 'Paused' : mapBackendStatus(snap.state);
  $('printMode').value = snap.print_mode;
  if (snap.reconnecting) p.status = 'Reconnecting';
  const sdLabel = { ready: 'SD ready', missing: 'Insert SD card', unsupported: 'SD unavailable' }[snap.sd_card];
  $('hdrSdStatus').textContent = sdLabel && snap.port ? ` · ${sdLabel}` : '';
  p.hotendActual = snap.temps.hotend;
  p.hotendTarget = snap.temps.hotend_target;
  p.bedActual = snap.temps.bed;
  p.bedTarget = snap.temps.bed_target;
  applyPosition(snap);
  p.zOffset = snap.z_offset;
  const z = `${p.zOffset >= 0 ? '+' : ''}${p.zOffset.toFixed(3)} mm`;
  $('zOffsetDisplay').textContent = z;
  $('wizardZVal').textContent = z;
  p.speedOverride = snap.tune.speed_pct;
  p.flowOverride = snap.tune.flow_pct;
  p.fanSpeed = snap.tune.fan_pct;
  for (const [name, value] of [['speed', p.speedOverride], ['flow', p.flowOverride], ['fan', p.fanSpeed]]) {
    setField(`${name}Slider`, value);
    if (document.activeElement?.id !== `${name}Slider`) showOverride(name, value);
  }
  setField('speedInput', p.speedOverride);
  setField('inputHotendTarget', p.hotendTarget);
  setField('inputBedTarget', p.bedTarget);
  setField('linearAdvanceInput', snap.tune.linear_advance_k.toFixed(3));
  setField('ejectTempInput', snap.sweep.eject_temp);
  setField('sweepZInput', snap.sweep.sweep_z);

  const history = snap.temp_history.slice(-60);
  const temperatureStatus = $('temperatureStatus');
  const age = snap.temp_age_s;
  const status = !snap.port || age === null ? 'No live readings'
    : age >= 7 ? `Last reading ${Math.floor(age)}s ago` : '';
  temperatureStatus.hidden = !status;
  if (temperatureStatus.textContent !== status) temperatureStatus.textContent = status;
  for (const [field, key] of Object.entries({ hotendActual: 'h', hotendTarget: 'ht', bedActual: 'b', bedTarget: 'bt' })) {
    state.thermalHistory[field] = history.map(point => point[key]);
  }

  state.queueSettings = {
    requireBedClear: !snap.options.auto_push, paused: snap.options.pause_after_job,
    recalibrateG29: snap.options.recalibrate_g29, autoStart: snap.options.auto_start,
    cooldownBeforeNext: snap.options.cooldown_before_manual_clear,
  };
  for (const [id, value] of Object.entries({
    toggleBedClear: state.queueSettings.requireBedClear, toggleRecalG29: state.queueSettings.recalibrateG29,
    toggleAutoStart: state.queueSettings.autoStart, toggleCooldown: state.queueSettings.cooldownBeforeNext,
  })) setToggle(id, value);
  $('toggleSimMode').textContent = snap.simulated ? 'Virtual printer active' : 'How to run';
  const usb = snap.usb_stats;
  $('hdrUsbText').textContent = `${usb.in_flight}q · ${usb.cmds_per_sec.toFixed(0)}/s${usb.resends ? ` · ${usb.resends}r` : ''}`;
  $('btnSkipCooldown').classList.toggle('hidden', snap.state !== 'cooldown');
  $('btnSkipCooldown').classList.toggle('flex', snap.state === 'cooldown');
  $('bedClearBanner').classList.toggle('hidden', snap.state !== 'awaiting_clear');
  $('bedClearSubtitle').textContent = snap.clear_prompt;
  $('estopBanner').classList.toggle('hidden', !['error', 'stopped'].includes(snap.state));
  const cancellingOperation = snap.state === 'cancelling_operation';
  $('operationBanner').classList.toggle('hidden', !snap.can_cancel_operation && !cancellingOperation);
  const operationStatus = cancellingOperation ? 'Cancelling after the current command'
    : snap.state === 'idle' ? 'Paper test active' : 'Calibration or maintenance in progress';
  if ($('operationStatus').textContent !== operationStatus) $('operationStatus').textContent = operationStatus;
  if (snap.printer) {
    if ([
      defaults.printerName,
      'ForgeQueue Printer',
      'Generic FDM Printer',
    ].includes(state.settings.printerName)) {
      state.settings.printerName = snap.printer.name;
      setField('setPrinterName', snap.printer.name);
    }
    state.settings.printerId = snap.printer.id;
    state.settings.connectionId = snap.connection?.id || state.settings.connectionId;
    setField('setPrinterExtension', snap.printer.id);
    if (snap.connection) setField('setConnectionExtension', snap.connection.id);
  }
  $('headerPrinterName').textContent = state.settings.printerName;
  $('headerPrinterName').title = snap.firmware || state.settings.printerName;

  if (previous?.active_job?.id !== snap.active_job?.id || previous?.active_copy !== snap.active_copy) p.toolpathPoints.length = 0;
  if (snap.print_mode !== 'sd' && snap.active_job && snap.sent_cmds !== previous?.sent_cmds) {
    p.toolpathPoints.push({ x: snap.pos.x, y: snap.pos.y });
    if (p.toolpathPoints.length > 180) p.toolpathPoints.shift();
  }
  const job = snap.active_job;
  const external = snap.sd_external;
  state.activeJob = job ? {
    id: job.id, name: job.filename, material: inferMaterial(job.filename),
    currentLayer: snap.current_layer, totalLayers: snap.total_layers,
    progressPct: snap.progress_pct, elapsedSec: snap.elapsed_s, remainingSec: snap.eta_s,
    totalFilamentG: Number((job.filament_mm * 0.00298).toFixed(1)), copy: snap.active_copy, copies: job.repeat_count,
    uploadProgress: snap.state === 'uploading' ? snap.upload_progress : null,
  } : external ? {
    id: external.id, name: external.filename || 'SD print', material: inferMaterial(external.filename),
    currentLayer: external.current_layer, totalLayers: external.total_layers,
    progressPct: external.size ? snap.progress_pct : null, elapsedSec: null, remainingSec: null,
    totalFilamentG: external.filament_mm == null ? null : Number((external.filament_mm * 0.00298).toFixed(1)),
    copy: 1, copies: 1,
  } : null;
  state.queue = snap.queue.map(item => ({
    id: item.id, name: item.filename, material: inferMaterial(item.filename),
    filamentG: Number((item.filament_mm * 0.00298).toFixed(1)),
    copies: item.repeat_count, completedCopies: item.completed_copies, status: item.status,
    active: item.id === job?.id, user: item.submitted_by,
  }));
  const statuses = { done: 'Completed', failed: 'Failed', cancelled: 'Cancelled', unverified: 'Outcome unverified' };
  state.history = snap.history.map(item => ({
    id: item.id, name: item.filename, material: inferMaterial(item.filename),
    status: statuses[item.status] || item.status, durationSec: item.elapsed_seconds,
    filamentG: Number((item.filament_mm * 0.00298 * item.completed_copies).toFixed(1)),
    date: (item.completed_at || item.created_at).replace('T', ' '),
  }));
  state.bedMesh = snap.bed_mesh;
  if (state.activeView === 'calibration') renderBedMesh(state.bedMesh);
  const logsKey = JSON.stringify(snap.logs);
  if (logsKey !== lastLogsKey) {
    lastLogsKey = logsKey;
    state.serverLogs = snap.logs.filter(line => !clearedLogs.has(line.id)).map(line => ({
      ts: line.ts, type: line.level === 'ERROR' ? 'ERR' : 'RX', text: line.msg,
      isTempPoll: /^M105\b/.test(line.msg),
    }));
    if (state.activeView === 'console') renderConsole();
  }
  if (snap.last_error && snap.last_error !== lastError) showToast(snap.last_error, 'error');
  lastError = snap.last_error;
  updateUI();
  updateAvailability();
  renderQueue();
  if (state.activeView === 'history') renderHistory();
  if (state.activeView === 'files') renderFileLibrary();
  if (state.activeView === 'dashboard') {
    drawThermalChart();
    if (state.visualizerTab === 'plate') drawBuildPlate();
    if (state.visualizerTab === '3d') requestDraw3D();
  }
  if ($('followLive').checked) followLiveLayer();
}

function formatDuration(sec) {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function switchView(viewId) {
  state.activeView = viewId;
  document.querySelectorAll('[data-nav], [data-mnav]').forEach(button => {
    if ((button.dataset.nav || button.dataset.mnav) === viewId) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  });
  ['dashboard', 'queue', 'files', 'console', 'calibration', 'history', 'settings'].forEach(v => {
    const el = document.getElementById(`view-${v}`);
    if (el) el.classList.toggle('hidden', v !== viewId);
  });

  $('viewTitle').textContent = document.querySelector(`[data-nav="${viewId}"] .nav-label`).textContent;
  $('phoneMore').open = false;
  window.scrollTo(0, 0);

  if (viewId === 'dashboard') {
    setTimeout(() => { drawThermalChart(); drawBuildPlate(); resize3DCanvas(); requestDraw3D(); }, 30);
  } else if (viewId === 'queue') {
    renderQueue();
  } else if (viewId === 'files') {
    renderFileLibrary();
    refreshBackendFiles();
  } else if (viewId === 'console') {
    renderConsole();
  } else if (viewId === 'calibration') {
    renderBedMesh(state.bedMesh);
  } else if (viewId === 'history') {
    renderHistory();
  }
}

const _sysDarkMQ = window.matchMedia('(prefers-color-scheme: dark)');
function applyThemeMode(mode) {
  state.themeMode = mode; // 'system' | 'dark' | 'light'
  localStorage.setItem('fq_theme_mode', mode);
  const resolved = mode === 'system' ? (_sysDarkMQ.matches ? 'dark' : 'light') : mode;
  state.theme = resolved;
  document.documentElement.setAttribute('data-theme', resolved);
  document.getElementById('themeIconSun').classList.toggle('hidden', resolved === 'dark');
  document.getElementById('themeIconMoon').classList.toggle('hidden', resolved === 'light');
  const themeName = { system: 'System', dark: 'Dark', light: 'Light' }[mode];
  const themeLabel = `Theme: ${themeName}. Click to switch theme.`;
  $('themeToggleBtn').title = themeLabel;
  $('themeToggleBtn').setAttribute('aria-label', themeLabel);
  drawThermalChart();
  drawBuildPlate();
  requestDraw3D();
  if (state.bedMesh) renderBedMesh(state.bedMesh, true);
}

function toggleTheme() {
  const order = ['system', 'dark', 'light'];
  const next = order[(order.indexOf(state.themeMode || 'system') + 1) % order.length];
  applyThemeMode(next);
}

_sysDarkMQ.addEventListener('change', () => {
  if ((state.themeMode || 'system') === 'system') applyThemeMode('system');
});
function setVisualizerTab(tab) {
  state.visualizerTab = tab;
  document.getElementById('visTab3D').classList.toggle('hidden', tab !== '3d');
  document.getElementById('visTabPlate').classList.toggle('hidden', tab !== 'plate');
  const activeCls = 'px-3 py-1.5 rounded-md text-xs font-semibold bg-cyan-500/15 text-cyan-400 transition-colors';
  const idleCls = 'px-3 py-1.5 rounded-md text-xs font-semibold transition-colors';
  document.getElementById('tabBtn3D').className = tab === '3d' ? activeCls : idleCls;
  document.getElementById('tabBtnPlate').className = tab === 'plate' ? activeCls : idleCls;
  if (tab === '3d') setTimeout(() => { resize3DCanvas(); requestDraw3D(); }, 20);
  if (tab === 'plate') setTimeout(drawBuildPlate, 20);
}

function setJogStep(step) {
  state.jogStep = step;
  document.querySelectorAll('.step-btn').forEach(btn => {
    const active = Number(btn.dataset.step) === step;
    btn.className = active
      ? 'step-btn px-2 py-1 rounded bg-cyan-500/20 text-cyan-400 font-semibold transition-colors'
      : 'step-btn px-2 py-1 rounded transition-colors';
  });
}

function renderQueue() {
  const container = document.getElementById('queueListContainer');
  const activeId = snapshot?.active_job?.id;
  const ready = snapshot?.state === 'idle' && !snapshot?.paper_test_active && !snapshot?.worker_running
    && (snapshot?.print_mode !== 'sd' || snapshot?.sd_card === 'ready');
  const key = JSON.stringify([state.queue, state.queueSettings, ready, snapshot?.worker_running]);
  if (key === queueKey || state.dragJob) return;
  queueKey = key;
  const remaining = item => item.copies - item.completedCopies;
  const totalJobs = state.queue.reduce((sum, item) => sum + remaining(item), 0);
  const totalFil = state.queue.reduce((sum, item) => sum + item.filamentG * remaining(item), 0);
  $('qStatCount').textContent = totalJobs;
  $('sidebarQueueBadge').textContent = totalJobs;
  $('sidebarQueueBadge').hidden = !totalJobs;
  $('qStatTime').textContent = '—';
  $('qStatFilament').textContent = `${totalFil.toFixed(1)} g`;
  $('qStatStatus').textContent = state.queueSettings.paused ? 'Stop after copy' : (snapshot?.worker_running ? 'Running' : 'Ready');
  $('btnQueuePauseResume').textContent = state.queueSettings.paused ? 'Keep Queue Running' : 'Stop After Copy';

  if (state.queue.length === 0) {
    container.innerHTML = `<div class="p-8 text-center text-xs" style="color: var(--text-muted);">Queue is empty.</div>`;
    return;
  }

  container.innerHTML = state.queue.map((job, idx) => `
    <div class="queue-item surface p-3.5 flex flex-col sm:flex-row sm:items-center justify-between gap-3 cursor-grab active:cursor-grabbing"
         draggable="${!job.active}"
         ondragstart="handleQueueDragStart(event, ${idx})"
         ondragover="handleQueueDragOver(event)"
         ondragleave="handleQueueDragLeave(event)"
         ondrop="handleQueueDrop(event, ${idx})"
         ondragend="handleQueueDragEnd(event)">
      <div class="flex items-start sm:items-center gap-3 min-w-0">
        <div class="font-mono text-xs font-bold px-2 py-1 rounded bg-cyan-500/15 text-cyan-400 shrink-0">#${idx + 1}</div>
        <div class="min-w-0">
          <div class="flex items-center gap-2 flex-wrap">
            <button type="button" onclick="previewQueueItem(${idx})" class="file-name truncate hover:underline text-left" title="Inspect in 3D Toolpath Visualizer">${escapeHTML(job.name)}</button>
            <span class="text-[10px] font-mono px-1.5 py-0.5 rounded bg-white/10">${job.material}</span>
          </div>
          <div class="text-[11px] font-mono tabular-nums mt-1 flex flex-wrap gap-x-3 gap-y-0.5" style="color: var(--text-muted);">
            <span>${job.filamentG} g</span>
            <span>${job.completedCopies}/${job.copies} copies · ${escapeHTML(job.user)}</span>
            ${job.active ? '<span>Active</span>' : ''}
          </div>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-1.5 shrink-0">
        <!-- Copies Stepper -->
        <div class="flex items-center border rounded-md overflow-hidden font-mono text-xs" style="border-color: var(--border-subtle);">
          <button onclick="updateQueueCopies(${idx}, -1)" aria-label="Remove one copy" ${job.active ? 'disabled' : ''} class="px-2 py-1 hover:bg-white/5">-</button>
          <span class="px-2 py-1 font-semibold">x${job.copies}</span>
          <button onclick="updateQueueCopies(${idx}, 1)" aria-label="Add one copy" ${job.active ? 'disabled' : ''} class="px-2 py-1 hover:bg-white/5">+</button>
        </div>
        <button onclick="moveQueueItem(${idx}, -1)" ${job.active || idx === (activeId ? 1 : 0) ? 'disabled' : ''} title="Move Up" class="surface-btn p-1.5 text-xs">↑</button>
        <button onclick="moveQueueItem(${idx}, 1)" ${job.active || idx === state.queue.length - 1 ? 'disabled' : ''} title="Move Down" class="surface-btn p-1.5 text-xs">↓</button>
        <button onclick="moveQueueToTop(${idx})" ${job.active || idx === (activeId ? 1 : 0) ? 'disabled' : ''} title="Print Next" class="surface-btn px-2 py-1.5 text-[11px] font-medium">Next</button>
        <button onclick="startQueueItemNow(${idx})" ${job.active || !ready ? 'disabled' : ''} class="px-2.5 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white text-[11px] font-semibold">Start</button>
        <button onclick="removeQueueItem(${idx})" ${job.active ? 'disabled' : ''} title="Remove" class="surface-btn p-1.5 text-red-400 hover:border-red-500/40">&times;</button>
      </div>
    </div>
  `).join('');
}
function setFileFilter(mat) {
  state.fileFilter = mat;
  document.querySelectorAll('.mat-pill').forEach(btn => {
    const active = btn.dataset.mat === mat;
    btn.className = active ? 'mat-pill px-2.5 py-1 rounded bg-cyan-500/20 text-cyan-400 font-semibold' : 'mat-pill px-2.5 py-1 rounded';
  });
  renderFileLibrary();
}

function setFileViewMode(mode) {
  state.fileViewMode = mode;
  document.getElementById('btnViewGrid').className = mode === 'grid' ? 'p-1.5 rounded bg-cyan-500/20 text-cyan-400' : 'p-1.5 rounded';
  document.getElementById('btnViewList').className = mode === 'list' ? 'p-1.5 rounded bg-cyan-500/20 text-cyan-400' : 'p-1.5 rounded';
  renderFileLibrary();
}

function renderFileLibrary() {
  const q = (document.getElementById('fileSearchInput').value || '').toLowerCase();
  const filtered = state.files.filter(f =>
    (state.fileFilter === 'ALL' || f.material === state.fileFilter) &&
    f.name.toLowerCase().includes(q)
  );

  const ready = snapshot?.state === 'idle' && !snapshot?.paper_test_active && !snapshot?.worker_running
    && (snapshot?.print_mode !== 'sd' || snapshot?.sd_card === 'ready');
  const key = JSON.stringify([filtered, state.fileViewMode, ready]);
  if (key === filesKey) return;
  filesKey = key;
  const container = document.getElementById('fileLibraryContainer');
  container.className = state.fileViewMode === 'grid'
    ? 'grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4'
    : 'flex flex-col gap-2.5';

  container.innerHTML = filtered.map(f => `
    <div class="card file-item flex ${state.fileViewMode === 'list' ? 'flex-col sm:flex-row sm:items-center justify-between' : 'flex-col justify-between'} gap-3">
      <div class="min-w-0">
        <div class="flex items-center gap-2">
          <button type="button" onclick="previewLibraryFile('${f.id}')" class="file-name truncate hover:underline text-left" title="Inspect in 3D Toolpath Visualizer">${escapeHTML(f.name)}</button>
          <span class="text-[10px] font-mono px-1.5 py-0.5 rounded bg-cyan-500/15 text-cyan-400 shrink-0">${f.material}</span>
        </div>
        <div class="text-[11px] font-mono tabular-nums mt-1.5 flex flex-wrap gap-x-3 gap-y-1" style="color: var(--text-muted);">
          <span>${f.sizeMb} MB</span>
        </div>
      </div>
      <div class="flex items-center gap-2 shrink-0">
        <button onclick="previewLibraryFile('${f.id}')" class="surface-btn px-2.5 py-1.5 text-xs font-mono font-semibold" title="Preview 3D Toolpath">3D</button>
        <button onclick="queueFileById('${f.id}')" class="surface-btn px-3 py-1.5 text-xs font-semibold text-cyan-400">+ Queue</button>
        <button onclick="printFileNowById('${f.id}')" ${ready ? '' : 'disabled'} class="px-3 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-semibold">Print Now</button>
        <button onclick="deleteFileById('${f.id}')" aria-label="Delete file" class="surface-btn px-2.5 py-1.5 text-xs text-red-400 hover:border-red-500/40">&times;</button>
      </div>
    </div>
  `).join('') || '<p class="p-4 text-xs">No matching G-code files.</p>';
}
function renderConsole() {
  const hidePoll = document.getElementById('filterTempPoll').checked;
  const out = document.getElementById('consoleOutput');
  const colors = { TX: 'text-cyan-400', RX: 'text-slate-300', OK: 'text-emerald-400', ERR: 'text-red-400' };
  const atEnd = out.scrollHeight - out.clientHeight - out.scrollTop < 24;
  out.innerHTML = [...state.serverLogs, ...state.consoleLogs]
    .filter(l => !hidePoll || !l.isTempPoll)
    .map(l => `<div><span class="text-slate-500">[${escapeHTML(l.ts)}]</span> <span class="font-bold ${colors[l.type] || ''}">${l.type}</span> <span class="${l.type === 'ERR' ? 'text-red-300' : ''}">${escapeHTML(l.text)}</span></div>`)
    .join('');
  if (atEnd) out.scrollTop = out.scrollHeight;
}
function handleConsoleKeydown(e) {
  if (e.key === 'ArrowUp') {
    e.preventDefault();
    if (state.commandHistoryIdx < state.commandHistory.length - 1) {
      state.commandHistoryIdx++;
      e.target.value = state.commandHistory[state.commandHistoryIdx];
    }
  } else if (e.key === 'ArrowDown') {
    e.preventDefault();
    if (state.commandHistoryIdx > 0) {
      state.commandHistoryIdx--;
      e.target.value = state.commandHistory[state.commandHistoryIdx];
    } else {
      state.commandHistoryIdx = -1;
      e.target.value = '';
    }
  }
}

function setHistoryFilter(f) {
  state.historyFilter = f;
  document.querySelectorAll('.hfilter-btn').forEach(btn => {
    const active = btn.dataset.hfilter === f;
    btn.className = active ? 'hfilter-btn px-2.5 py-1 rounded bg-cyan-500/20 text-cyan-400 font-semibold' : 'hfilter-btn px-2.5 py-1 rounded';
  });
  renderHistory();
}

function renderHistory() {
  const rows = state.history.filter(h => state.historyFilter === 'ALL' || h.status === state.historyFilter);
  const badgeMap = {
    Completed: 'bg-emerald-500/15 text-emerald-400',
    Failed: 'bg-red-500/15 text-red-400',
    Cancelled: 'bg-amber-500/15 text-amber-400',
    'Outcome unverified': 'bg-amber-500/15 text-amber-400',
  };
  const key = JSON.stringify(rows);
  if (key === historyKey) return;
  historyKey = key;
  $('historyTableBody').innerHTML = rows.map(h => `
    <tr class="hover:bg-white/[0.02]" role="row">
      <td role="cell" class="py-2.5 px-3"><span class="px-2 py-0.5 rounded text-[11px] font-semibold ${badgeMap[h.status]}">${escapeHTML(h.status)}</span></td>
      <td role="cell" class="py-2.5 px-3 font-semibold">${escapeHTML(h.name)}</td>
      <td role="cell" class="py-2.5 px-3">${h.material}</td>
      <td role="cell" class="py-2.5 px-3">${formatDuration(h.durationSec)}</td>
      <td role="cell" class="py-2.5 px-3">${h.filamentG} g</td>
      <td role="cell" class="py-2.5 px-3" style="color: var(--text-muted);">${escapeHTML(h.date)}</td>
      <td role="cell" class="py-2.5 px-3 text-right">
        <button onclick="requeueHistoryItem('${h.id}')" class="surface-btn px-2.5 py-1 text-[11px] text-cyan-400 font-sans font-semibold">Re-queue</button>
      </td>
    </tr>
  `).join('') || '<tr><td class="py-4 px-3" colspan="7">No matching prints.</td></tr>';
}
function drawThermalChart() {
  const canvas = document.getElementById('thermalCanvas');
  if (!canvas) return;
  const rect = canvas.getBoundingClientRect();
  if (rect.width === 0 || rect.height === 0) return;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = rect.width * dpr;
  canvas.height = rect.height * dpr;
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);

  const w = rect.width, h = rect.height;
  const padL = 32, padR = 8, padT = 10, padB = 16;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;
  const maxTemp = 280;

  ctx.clearRect(0, 0, w, h);

  // Horizontal Gridlines
  ctx.font = '10px JetBrains Mono, monospace';
  ctx.fillStyle = getComputedStyle(document.documentElement).getPropertyValue('--text-muted');
  ctx.strokeStyle = getComputedStyle(document.documentElement).getPropertyValue('--grid-line');
  ctx.lineWidth = 1;
  [0, 70, 140, 210, 280].forEach(t => {
    const y = padT + plotH - (t / maxTemp) * plotH;
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
    ctx.fillText(`${t}°`, 4, y + 3);
  });

  const drawSeries = (data, color, dashed = false) => {
    if (data.length < 2) return;
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = dashed ? 1.25 : 2;
    if (dashed) ctx.setLineDash([4, 4]);
    ctx.beginPath();
    data.forEach((val, i) => {
      const x = padL + (i / 59) * plotW;
      const y = padT + plotH - (Math.min(maxTemp, val) / maxTemp) * plotH;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.stroke();
    ctx.restore();
  };

  const cs = getComputedStyle(document.documentElement);
  const hotend = cs.getPropertyValue('--trace-hotend').trim();
  const bed = cs.getPropertyValue('--trace-bed').trim();
  ctx.globalAlpha = 0.5;
  drawSeries(state.thermalHistory.hotendTarget, hotend, true);
  drawSeries(state.thermalHistory.bedTarget, bed, true);
  ctx.globalAlpha = 1;
  drawSeries(state.thermalHistory.hotendActual, hotend);
  drawSeries(state.thermalHistory.bedActual, bed);
}

function drawBuildPlate() {
  const canvas = document.getElementById('plateCanvas');
  if (!canvas) return;
  const rect = canvas.getBoundingClientRect();
  if (rect.width === 0 || rect.height === 0) return;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = rect.width * dpr;
  canvas.height = rect.height * dpr;
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);

  const w = rect.width, h = rect.height;
  const size = Math.min(w, h) - 24;
  const ox = (w - size) / 2;
  const oy = (h - size) / 2;

  ctx.clearRect(0, 0, w, h);

  // Build plate border
  ctx.strokeStyle = getComputedStyle(document.documentElement).getPropertyValue('--grid-major');
  ctx.lineWidth = 1.5;
  ctx.strokeRect(ox, oy, size, size);

  // 10x10 Grid
  ctx.strokeStyle = getComputedStyle(document.documentElement).getPropertyValue('--grid-line');
  ctx.lineWidth = 1;
  for (let i = 1; i < 10; i++) {
    const pos = (size / 10) * i;
    ctx.beginPath(); ctx.moveTo(ox + pos, oy); ctx.lineTo(ox + pos, oy + size); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(ox, oy + pos); ctx.lineTo(ox + size, oy + pos); ctx.stroke();
  }

  const cs = getComputedStyle(document.documentElement);
  const fg = cs.getPropertyValue('--text-primary').trim() || '#ffffff';
  const muted = cs.getPropertyValue('--text-muted').trim() || '#737373';

  // Extruded Toolpath
  const pts = state.printer.toolpathPoints;
  if (pts.length > 1) {
    ctx.beginPath();
    ctx.strokeStyle = fg;
    ctx.lineWidth = 2;
    pts.forEach((p, idx) => {
      const px = ox + (p.x / state.settings.volX) * size;
      const py = oy + size - (p.y / state.settings.volY) * size;
      if (idx === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
    });
    ctx.stroke();
  }

  // Nozzle Crosshair
  const nx = ox + (state.printer.x / state.settings.volX) * size;
  const ny = oy + size - (state.printer.y / state.settings.volY) * size;
  ctx.strokeStyle = muted;
  ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(nx - 10, ny); ctx.lineTo(nx + 10, ny); ctx.stroke();
  ctx.beginPath(); ctx.moveTo(nx, ny - 10); ctx.lineTo(nx, ny + 10); ctx.stroke();

  ctx.fillStyle = fg;
  ctx.beginPath(); ctx.arc(nx, ny, 4.5, 0, Math.PI * 2); ctx.fill();
}

/* =========================================================================
   10B. INTERACTIVE 3D G-CODE TOOLPATH RENDERER & BED MESH HEATMAP
   ========================================================================= */
let preview3DData = null;
let loadedPreviewFile = null;
let raf3DPending = false;
let lastMeshSig = '';
const cam3D = { yaw: -0.68, pitch: 0.56, zoom: 1.1, panX: 0, panY: 0, tx: 110, ty: 110, tz: 0 };
const pointers3D = new Map();
let lastPinchDist3D = 0;
let lastPinchMid3D = null;
let lastDragPt3D = null;

function requestDraw3D() {
  if (raf3DPending) return;
  raf3DPending = true;
  requestAnimationFrame(() => { raf3DPending = false; draw3D(); });
}

function resize3DCanvas() {
  const c = document.getElementById('view3d');
  if (!c) return;
  const rect = c.getBoundingClientRect();
  if (rect.width === 0 || rect.height === 0) return;
  const dpr = window.devicePixelRatio || 1;
  const nw = Math.round(rect.width * dpr);
  const nh = Math.round(rect.height * dpr);
  if (c.width !== nw || c.height !== nh) {
    c.width = nw;
    c.height = nh;
  }
}

function setActiveCamBtn3D(id) {
  ['camIso', 'camTop', 'camFront', 'camFit'].forEach(k => {
    const el = document.getElementById(k);
    if (el) el.classList.toggle('active', k === id);
  });
}

function resetCamera3D(mode) {
  cam3D.panX = 0; cam3D.panY = 0;
  const vx = state.settings.volX || 220;
  const vy = state.settings.volY || 220;
  cam3D.tx = vx / 2; cam3D.ty = vy / 2; cam3D.tz = 0;
  if (mode === 'top') { cam3D.yaw = 0; cam3D.pitch = 1.54; cam3D.zoom = 1.03; setActiveCamBtn3D('camTop'); }
  else if (mode === 'front') { cam3D.yaw = 0; cam3D.pitch = 0.08; cam3D.zoom = 1.13; setActiveCamBtn3D('camFront'); }
  else { cam3D.yaw = -0.68; cam3D.pitch = 0.56; cam3D.zoom = 1.1; setActiveCamBtn3D('camIso'); }
  requestDraw3D();
}

function fitModel3D() {
  if (!preview3DData || !preview3DData.layers || !preview3DData.layers.length) return resetCamera3D('iso');
  const b = preview3DData.bounds;
  cam3D.tx = (b.min_x + b.max_x) / 2;
  cam3D.ty = (b.min_y + b.max_y) / 2;
  cam3D.tz = (b.min_z + b.max_z) / 2;
  cam3D.panX = 0; cam3D.panY = 0;
  const span = Math.max(25, b.max_x - b.min_x, b.max_y - b.min_y, b.max_z - b.min_z);
  cam3D.zoom = Math.max(0.8, Math.min(8.0, 210 / span));
  cam3D.yaw = -0.68; cam3D.pitch = 0.52;
  setActiveCamBtn3D('camFit');
  requestDraw3D();
}

function zoom3D(factor) {
  cam3D.zoom = Math.max(0.45, Math.min(12.0, cam3D.zoom * factor));
  requestDraw3D();
}

function project3D(x, y, z, w, h) {
  const dx = x - cam3D.tx, dy = y - cam3D.ty, dz = z - cam3D.tz;
  const cy = Math.cos(cam3D.yaw), sy = Math.sin(cam3D.yaw);
  const rx = dx * cy - dy * sy;
  const ry = dx * sy + dy * cy;
  const cp = Math.cos(cam3D.pitch), sp = Math.sin(cam3D.pitch);
  const rz = ry * cp + dz * sp;
  const py = -ry * sp + dz * cp;
  const dist = 480;
  const scale = (Math.min(w, h) * 0.0042 * cam3D.zoom * dist) / Math.max(60, dist - rz);
  return [w / 2 + cam3D.panX + rx * scale, h / 2 + cam3D.panY - py * scale, rz];
}

const nozzleMesh = (() => {
  const brass = [37, 78, 56];
  const steel = [210, 14, 63];
  // Each ring defines height above the tip, radius, and material of the face below it.
  const profile = [
    [0, 0.9, brass], [1.2, 1.45, brass], [7, 4.25, brass],
    [8, 5.5, brass], [11.1, 5.5, brass], [12, 4.5, brass],
    [12, 3.55, brass], [13.1, 3.55, steel], [13.5, 3.1, steel],
    [13.9, 3.55, steel], [15.6, 3.55, steel], [16.2, 3.05, steel],
  ];
  const sides = 6;
  const step = 2 * Math.PI / sides;
  const rings = profile.map(([z, radius]) => Array.from({ length: sides }, (_, i) =>
    [radius * Math.cos(i * step), radius * Math.sin(i * step), z]));
  const faces = [
    { points: [...rings[0]].reverse(), color: '#674018' },
    { points: rings.at(-1), color: '#d3dae0' },
  ];
  for (let ring = 1; ring < rings.length; ring++) {
    const [z, radius, [hue, saturation, base]] = profile[ring];
    const [lowerZ, lowerRadius] = profile[ring - 1];
    const rise = z - lowerZ;
    const slope = (lowerRadius - radius) * Math.cos(step / 2);
    const length = Math.hypot(rise, slope);
    for (let side = 0; side < sides; side++) {
      const next = (side + 1) % sides;
      const angle = (side + 0.5) * step;
      const light = (rise * (0.50 * Math.cos(angle) + 0.45 * Math.sin(angle)) + 0.74 * slope) / length;
      faces.push({
        points: [rings[ring - 1][side], rings[ring - 1][next], rings[ring][next], rings[ring][side]],
        color: `hsl(${hue}, ${saturation}%, ${base + 34 * light}%)`,
      });
    }
  }
  return faces;
})();

function drawNozzle3D(ctx, position, w, h, isLight) {
  const { x, y, z } = position;
  const [tipX, tipY] = project3D(x, y, z, w, h);
  const [bedX, bedY] = project3D(x, y, 0, w, h);
  ctx.save();
  ctx.strokeStyle = isLight ? '#97601e' : '#f4bf72';
  ctx.lineWidth = 1;
  ctx.globalAlpha = 0.65;
  ctx.setLineDash([3, 3]);
  ctx.beginPath();
  ctx.moveTo(tipX, tipY);
  ctx.lineTo(bedX, bedY);
  ctx.stroke();
  ctx.setLineDash([]);
  ctx.beginPath();
  ctx.arc(bedX, bedY, 2.5, 0, 2 * Math.PI);
  ctx.stroke();
  ctx.globalAlpha = 1;

  // Shrink the marker at high zoom so it does not cover the toolpath.
  const scale = Math.min(1, 2.5 / cam3D.zoom);
  const visible = [];
  for (const { points, color } of nozzleMesh) {
    const screen = points.map(([dx, dy, dz]) => project3D(x + dx * scale, y + dy * scale, z + dz * scale, w, h));
    const [a, b] = screen;
    const c = screen.at(-1);
    if ((b[0] - a[0]) * (c[1] - a[1]) <= (b[1] - a[1]) * (c[0] - a[0])) continue;
    const depth = screen.reduce((sum, point) => sum + point[2], 0) / screen.length;
    visible.push({ screen, color, depth });
  }
  visible.sort((a, b) => a.depth - b.depth);
  ctx.lineJoin = 'round';
  ctx.strokeStyle = 'rgba(40, 26, 13, 0.42)';
  ctx.lineWidth = 0.65;
  for (const { screen, color } of visible) {
    ctx.beginPath();
    screen.forEach(([px, py], i) => i ? ctx.lineTo(px, py) : ctx.moveTo(px, py));
    ctx.closePath();
    ctx.fillStyle = color;
    ctx.fill();
    ctx.stroke();
  }
  ctx.restore();
}

function draw3D() {
  const c = document.getElementById('view3d');
  if (!c) return;
  resize3DCanvas();
  if (!c.width || !c.height) return;
  const ctx = c.getContext('2d');
  const dpr = window.devicePixelRatio || 1;
  const w = c.width / dpr;
  const h = c.height / dpr;
  ctx.save();
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);

  const isLight = state.theme === 'light';
  const vx = state.settings.volX || 220;
  const vy = state.settings.volY || 220;

  // 1. Build plate grid (20mm cells)
  ctx.lineWidth = 1;
  for (let i = 0; i <= vx; i += 20) {
    const major = i === 0 || i === vx || i === Math.round(vx / 2);
    ctx.strokeStyle = major
      ? (isLight ? 'rgba(0,0,0,0.22)' : 'rgba(255,255,255,0.20)')
      : (isLight ? 'rgba(0,0,0,0.07)' : 'rgba(255,255,255,0.06)');
    const a = project3D(i, 0, 0, w, h), b = project3D(i, vy, 0, w, h);
    ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
  }
  for (let j = 0; j <= vy; j += 20) {
    const major = j === 0 || j === vy || j === Math.round(vy / 2);
    ctx.strokeStyle = major
      ? (isLight ? 'rgba(0,0,0,0.22)' : 'rgba(255,255,255,0.20)')
      : (isLight ? 'rgba(0,0,0,0.07)' : 'rgba(255,255,255,0.06)');
    const a = project3D(0, j, 0, w, h), b = project3D(vx, j, 0, w, h);
    ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
  }

  // Origin axes (X, Y, Z) in crisp monochrome
  const o = project3D(0, 0, 0, w, h);
  const ax = project3D(28, 0, 0, w, h);
  const ay = project3D(0, 28, 0, w, h);
  const az = project3D(0, 0, 28, w, h);
  ctx.strokeStyle = isLight ? 'rgba(0,0,0,0.55)' : 'rgba(255,255,255,0.55)';
  ctx.lineWidth = 1.5;
  ctx.beginPath();
  ctx.moveTo(o[0], o[1]); ctx.lineTo(ax[0], ax[1]);
  ctx.moveTo(o[0], o[1]); ctx.lineTo(ay[0], ay[1]);
  ctx.moveTo(o[0], o[1]); ctx.lineTo(az[0], az[1]);
  ctx.stroke();
  ctx.font = '10px JetBrains Mono, monospace';
  ctx.fillStyle = isLight ? '#000000' : '#ffffff';
  ctx.fillText('X', ax[0] + 3, ax[1] + 3);
  ctx.fillText('Y', ay[0] + 3, ay[1] + 3);
  ctx.fillText('Z', az[0] + 3, az[1] - 2);

  // 2. Extrusion layers
  if (preview3DData && preview3DData.layers && preview3DData.layers.length) {
    const layers = preview3DData.layers;
    const slider = document.getElementById('layerSlider');
    const showIdx = slider ? Math.min(layers.length - 1, Number(slider.value) - 1) : layers.length - 1;
    const total = layers.length;

    // Faint ghost of remaining upper layers
    if (showIdx < total - 1) {
      ctx.strokeStyle = isLight ? 'rgba(0,0,0,0.08)' : 'rgba(255,255,255,0.08)';
      ctx.lineWidth = 0.75;
      ctx.beginPath();
      const step = Math.max(1, Math.floor((total - showIdx) / 28));
      for (let li = showIdx + 1; li < total; li += step) {
        const L = layers[li];
        const segs = L.segments;
        for (let s = 0; s < segs.length; s += 4) {
          const p1 = project3D(segs[s], segs[s + 1], L.z, w, h);
          const p2 = project3D(segs[s + 2], segs[s + 3], L.z, w, h);
          ctx.moveTo(p1[0], p1[1]); ctx.lineTo(p2[0], p2[1]);
        }
      }
      ctx.stroke();
    }

    // Printed / scrubbed layers up to showIdx (monochrome depth shading)
    for (let li = 0; li <= showIdx; li++) {
      const L = layers[li];
      const segs = L.segments;
      if (!segs.length) continue;
      const isTop = li === showIdx;
      const frac = total > 1 ? li / (total - 1) : 1;
      if (isTop) {
        ctx.strokeStyle = isLight ? '#000000' : '#ffffff';
        ctx.lineWidth = 1.9;
      } else {
        const alpha = (0.28 + 0.52 * frac).toFixed(2);
        ctx.strokeStyle = isLight ? `rgba(0,0,0,${alpha})` : `rgba(255,255,255,${alpha})`;
        ctx.lineWidth = 1.05;
      }
      ctx.beginPath();
      for (let s = 0; s < segs.length; s += 4) {
        const p1 = project3D(segs[s], segs[s + 1], L.z, w, h);
        const p2 = project3D(segs[s + 2], segs[s + 3], L.z, w, h);
        ctx.moveTo(p1[0], p1[1]); ctx.lineTo(p2[0], p2[1]);
      }
      ctx.stroke();
    }
  }

  ctx.restore();
  drawLiveNozzle3D();
}

function drawLiveNozzle3D() {
  const toolpath = $('view3d');
  const overlay = $('nozzleCanvas');
  if (!toolpath.width || !toolpath.height) return;
  if (overlay.width !== toolpath.width) overlay.width = toolpath.width;
  if (overlay.height !== toolpath.height) overlay.height = toolpath.height;
  const ctx = overlay.getContext('2d');
  ctx.clearRect(0, 0, overlay.width, overlay.height);
  const followsJob = $('followLive').checked && state.activeJob?.name === preview3DData?.filename;
  if (!snapshot?.port || (preview3DData && !followsJob)) return;
  const dpr = window.devicePixelRatio || 1;
  ctx.save();
  ctx.scale(dpr, dpr);
  drawNozzle3D(ctx, state.printer, overlay.width / dpr, overlay.height / dpr, state.theme === 'light');
  ctx.restore();
}

async function loadPreview3D(filename) {
  if (!filename || loadedPreviewFile === filename) return;
  const id = ++previewRequest;
  loadedPreviewFile = filename;
  preview3DData = null;
  $('layerSlider').disabled = true;
  $('preview3dInfo').textContent = `Loading ${filename}…`;
  requestDraw3D();
  const result = await request(`/gcode/${encodeURIComponent(filename)}/preview`, 'GET', undefined, true);
  if (id !== previewRequest) return;
  if (!result.ok || !Array.isArray(result.layers)) {
    $('preview3dInfo').textContent = `Preview unavailable: ${filename}`;
    onScrubLayer(false);
    return;
  }
  preview3DData = result;
  preview3DData.layers.sort((a, b) => a.cmd_end - b.cmd_end);
  const slider = $('layerSlider');
  slider.min = 0;
  slider.max = result.layers.length;
  slider.disabled = !result.layers.length;
  const live = state.activeJob?.name === filename && $('followLive').checked;
  slider.value = live ? state.activeJob.currentLayer : result.layers.length;
  const b = result.bounds;
  const size = [b.max_x - b.min_x, b.max_y - b.min_y, b.max_z - b.min_z].map(n => n.toFixed(1)).join('×');
  $('preview3dInfo').textContent = `${filename} · ${size} mm · ${(result.estimated_filament_mm / 1000).toFixed(2)} m`;
  onScrubLayer(false);
  fitModel3D();
}

function previewFileIn3D(filename) {
  $('followLive').checked = false;
  loadedPreviewFile = null;
  switchView('dashboard');
  setVisualizerTab('3d');
  return loadPreview3D(filename);
}

function onToggleFollow() {
  if ($('followLive').checked) followLiveLayer();
}

function followLiveLayer() {
  const job = state.activeJob;
  if (job && job.totalLayers == null) {
    if (loadedPreviewFile) previewRequest++;
    loadedPreviewFile = null;
    preview3DData = null;
    $('layerSlider').disabled = true;
    $('preview3dInfo').textContent = job.name;
    $('live3dLayerHud').textContent = 'LIVE XYZ';
    $('layerZLabel').textContent = `Z ${state.printer.z.toFixed(2)} mm`;
    requestDraw3D();
    return;
  }
  if (job && loadedPreviewFile !== job.name) {
    loadPreview3D(job.name);
    return;
  }
  if (!job && !loadedPreviewFile && state.queue.length) {
    loadPreview3D(state.queue[0].name);
    return;
  }
  $('layerSlider').value = job?.currentLayer ?? $('layerSlider').max;
  onScrubLayer(false);
}

function onScrubLayer(fromUser) {
  if (fromUser) $('followLive').checked = false;
  const layers = preview3DData?.layers || [];
  const count = Math.min(layers.length, Number($('layerSlider').value));
  const layer = layers[count - 1];
  $('layerZLabel').textContent = `Z ${(layer?.z || 0).toFixed(2)} mm`;
  const live = $('followLive').checked && state.activeJob?.name === loadedPreviewFile;
  $('live3dLayerHud').textContent = `${live ? 'LIVE ' : ''}L ${count} / ${layers.length}`;
  requestDraw3D();
}

function init3DInteractions() {
  const c = document.getElementById('view3d');
  if (!c) return;
  c.addEventListener('pointerdown', (e) => {
    c.setPointerCapture(e.pointerId);
    pointers3D.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pointers3D.size === 1) {
      lastDragPt3D = { x: e.clientX, y: e.clientY };
    } else if (pointers3D.size === 2) {
      const pts = [...pointers3D.values()];
      lastPinchDist3D = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y);
      lastPinchMid3D = { x: (pts[0].x + pts[1].x) / 2, y: (pts[0].y + pts[1].y) / 2 };
    }
  });
  c.addEventListener('pointermove', (e) => {
    if (!pointers3D.has(e.pointerId)) return;
    pointers3D.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pointers3D.size === 1 && lastDragPt3D) {
      const dx = e.clientX - lastDragPt3D.x;
      const dy = e.clientY - lastDragPt3D.y;
      lastDragPt3D = { x: e.clientX, y: e.clientY };
      if (e.buttons === 2 || e.shiftKey) {
        cam3D.panX += dx; cam3D.panY += dy;
      } else {
        cam3D.yaw += dx * 0.008;
        cam3D.pitch = Math.max(-0.25, Math.min(1.55, cam3D.pitch + dy * 0.008));
      }
      setActiveCamBtn3D('');
      requestDraw3D();
    } else if (pointers3D.size === 2) {
      const pts = [...pointers3D.values()];
      const dist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y);
      const mid = { x: (pts[0].x + pts[1].x) / 2, y: (pts[0].y + pts[1].y) / 2 };
      if (lastPinchDist3D > 0) {
        cam3D.zoom = Math.max(0.45, Math.min(12.0, cam3D.zoom * (dist / lastPinchDist3D)));
      }
      if (lastPinchMid3D) {
        cam3D.panX += mid.x - lastPinchMid3D.x;
        cam3D.panY += mid.y - lastPinchMid3D.y;
      }
      lastPinchDist3D = dist;
      lastPinchMid3D = mid;
      setActiveCamBtn3D('');
      requestDraw3D();
    }
  });
  const release = (e) => {
    pointers3D.delete(e.pointerId);
    if (pointers3D.size === 1) {
      lastDragPt3D = { ...[...pointers3D.values()][0] };
    } else {
      lastDragPt3D = null;
      lastPinchDist3D = 0;
      lastPinchMid3D = null;
    }
  };
  c.addEventListener('pointerup', release);
  c.addEventListener('pointercancel', release);
  c.addEventListener('lostpointercapture', release);
  c.addEventListener('wheel', (e) => {
    e.preventDefault();
    zoom3D(e.deltaY < 0 ? 1.12 : 0.89);
  }, { passive: false });
  c.addEventListener('contextmenu', (e) => e.preventDefault());
}

function renderBedMesh(mesh, force = false) {
  const gridEl = document.getElementById('meshGrid');
  const statsEl = document.getElementById('meshStats');
  if (!gridEl || !statsEl) return;
  if (!mesh || !Array.isArray(mesh.grid) || !mesh.grid.length) {
    if (lastMeshSig) {
      gridEl.replaceChildren();
      statsEl.textContent = 'No bed mesh available.';
      lastMeshSig = '';
    }
    return;
  }
  const sig = JSON.stringify(mesh) + '|' + state.theme;
  if (!force && sig === lastMeshSig) return;
  lastMeshSig = sig;

  const cols = mesh.cols || mesh.grid[0].length || 5;
  gridEl.style.gridTemplateColumns = `repeat(${cols}, minmax(0, 1fr))`;
  statsEl.textContent = `Min ${mesh.min.toFixed(3)} mm • Max ${mesh.max.toFixed(3)} mm • Range ${mesh.range.toFixed(3)} mm • ${mesh.enabled ? 'M420 ON' : 'M420 OFF'}`;

  const maxAbs = Math.max(0.05, Math.abs(mesh.min), Math.abs(mesh.max));
  const isLight = state.theme === 'light';
  const rows = [...mesh.grid].reverse(); // Top row = back of bed (Y max)
  gridEl.innerHTML = rows.flatMap(row => row.map(v => {
    const norm = Math.min(1, Math.abs(v) / maxAbs);
    const alpha = (0.06 + norm * 0.42).toFixed(2);
    const bg = isLight ? `rgba(0,0,0,${alpha})` : `rgba(255,255,255,${alpha})`;
    const fg = norm > 0.65 ? (isLight ? '#ffffff' : '#000000') : 'var(--text-primary)';
    return `<div class="mesh-cell" style="background:${bg};color:${fg};">${v >= 0 ? '+' : ''}${v.toFixed(3)}</div>`;
  })).join('');
}

/* =========================================================================
   11. UI SYNCHRONIZATION & 1-SECOND SIMULATION TICK
   ========================================================================= */
function renderPosition() {
  const { x, y, z } = state.printer;
  $('coordX').textContent = x.toFixed(1);
  $('coordY').textContent = y.toFixed(1);
  $('coordZ').textContent = z.toFixed(2);
}

function renderUploadBanner(snap) {
  const uploading = snap?.state === 'uploading';
  const progress = snap?.upload_progress;
  const banner = $('uploadBanner');
  banner.classList.toggle('hidden', !uploading);
  if (!uploading) return;

  const job = snap.active_job;
  const pct = progress?.active
    ? Math.max(0, Math.min(100, Math.floor(progress.percent)))
    : 0;
  const sent = progress?.sent || 0;
  const total = progress?.total || 0;
  $('uploadBannerFile').textContent = job?.filename || 'G-code file';
  $('uploadBannerFile').title = job?.filename || 'G-code file';
  $('uploadBannerPct').textContent = `${pct}%`;
  $('uploadBannerBar').style.width = `${pct}%`;
  $('uploadBannerTrack').setAttribute('aria-valuenow', String(pct));
  const sentBytes = formatBytes(progress?.sent_bytes || 0);
  const totalBytes = formatBytes(progress?.total_bytes || 0);
  $('uploadBannerDetail').textContent = `${sent.toLocaleString()} / ${total.toLocaleString()} commands · ${sentBytes} / ${totalBytes}`;
}

function updateUI() {
  const p = state.printer;
  const job = state.activeJob;
  const external = snapshot?.sd_external;
  renderUploadBanner(snapshot);

  if ($('hdrStatePill').textContent !== p.status) $('hdrStatePill').textContent = p.status;
  $('headerStatusDot').dataset.state = p.status === 'Halted' ? 'error' : snapshot?.port ? 'connected' : 'offline';

  // Dashboard temps & coords
  document.getElementById('dashHotendActual').textContent = `${p.hotendActual.toFixed(1)}°C`;
  document.getElementById('dashBedActual').textContent = `${p.bedActual.toFixed(1)}°C`;
  document.getElementById('coldExtrudeWarn').classList.toggle('hidden', p.hotendActual >= 170);
  renderPosition();

  document.getElementById('btnStartResumeLabel').textContent = p.status === 'Paused' ? 'Resume' : 'Start';

  const uploading = snapshot?.state === 'uploading';
  $('jobActions').hidden = uploading;
  $('jobProgress').hidden = uploading;
  if (uploading) {
    document.getElementById('jobFileName').textContent = 'No active print';
    $('jobMaterialBadge').hidden = true;
    $('jobFileName').removeAttribute('title');
    $('jobProgressPct').textContent = '0%';
    $('jobLayerLabel').textContent = 'Layer';
    $('jobLayerFull').textContent = '—';
    $('jobElapsedLabel').textContent = 'Elapsed';
    $('jobElapsed').textContent = '—';
    $('jobRemainingLabel').textContent = 'Remaining';
    $('jobRemaining').textContent = '—';
    $('jobFilamentLabel').textContent = 'Filament';
    $('jobFilament').textContent = '—';
    $('jobLinearBar').style.width = '0%';
    $('jobProgress').setAttribute('aria-valuenow', 0);
  } else if (job) {
    const pct = typeof job.progressPct === 'number'
      ? Math.min(100, (external || snapshot?.print_mode === 'sd') ? Math.floor(job.progressPct) : Math.round(job.progressPct))
      : 0;
    const usedFil = job.totalFilamentG == null
      ? null
      : ((pct / 100) * job.totalFilamentG).toFixed(1);
    $('jobFileName').textContent = job.copies > 1 ? `${job.name} · ${job.copy}/${job.copies}` : job.name;
    $('jobMaterialBadge').textContent = job.material;
    $('jobMaterialBadge').hidden = !job.material || job.material === 'Unknown';
    $('jobFileName').title = job.name;
    $('jobProgressPct').textContent = job.progressPct == null ? '—' : `${pct}%`;
    $('jobLayerLabel').textContent = 'Layer';
    $('jobElapsedLabel').textContent = 'Elapsed';
    $('jobRemainingLabel').textContent = 'Remaining';
    $('jobFilamentLabel').textContent = 'Filament';
    $('jobLayerFull').textContent = job.totalLayers == null ? '—' : `${job.currentLayer} / ${job.totalLayers}`;
    $('jobFilament').textContent = job.totalFilamentG == null || usedFil == null
      ? '—'
      : `${usedFil} / ${job.totalFilamentG} g`;
    $('jobElapsed').textContent = job.elapsedSec == null ? '—' : formatDuration(job.elapsedSec);
    $('jobRemaining').textContent = job.remainingSec == null ? '—' : formatDuration(job.remainingSec);
    $('jobLinearBar').style.width = `${pct}%`;
    $('jobProgress').setAttribute('aria-valuenow', pct);
  } else {
    document.getElementById('jobFileName').textContent = 'No active print';
    $('jobLayerLabel').textContent = 'Layer';
    $('jobElapsedLabel').textContent = 'Elapsed';
    $('jobRemainingLabel').textContent = 'Remaining';
    $('jobFilamentLabel').textContent = 'Filament';
    $('jobMaterialBadge').hidden = true;
    $('jobFileName').removeAttribute('title');
    document.getElementById('jobProgressPct').textContent = '0%';
    document.getElementById('jobLayerFull').textContent = '—';
    document.getElementById('jobFilament').textContent = '—';
    document.getElementById('jobElapsed').textContent = '—';
    document.getElementById('jobRemaining').textContent = '—';
    document.getElementById('jobLinearBar').style.width = '0%';
    $('jobProgress').setAttribute('aria-valuenow', 0);
  }
}
async function togglePrinterConnection() {
  if (snapshot?.state !== 'disconnected') {
    const success = snapshot.can_detach ? 'Disconnected. The printer keeps control of the SD job.' : 'Printer disconnected.';
    await action('/printer/disconnect', { success, control: $('headerConnectBtn') });
    return;
  }
  const query = new URLSearchParams();
  if (state.settings.serialPort) query.set('port', state.settings.serialPort);
  if (state.settings.baudRate) query.set('baud', state.settings.baudRate);
  if (state.settings.printerId) query.set('printer_id', state.settings.printerId);
  if (state.settings.connectionId) query.set('connection_id', state.settings.connectionId);
  await action(`/printer/connect?${query}`, { success: 'Printer connected.', control: $('headerConnectBtn') });
}

function requestEmergencyStop() {
  return executeEmergencyStop();
}

function executeEmergencyStop() {
  return action('/printer/estop', { success: 'Emergency stop sent. Reset the printer before reconnecting.', control: $('emergencyStop') });
}

function requestCancelJob() {
  const job = state.activeJob;
  if (!job || !snapshot?.can_cancel) return;
  const uploading = snapshot?.state === 'uploading';
  openConfirmModal(uploading ? 'Cancel SD upload?' : 'Cancel active print?',
    uploading ? `Stop uploading ${job.name}?` : `Stop ${job.name} after buffered moves finish?`,
    uploading ? 'Cancel upload' : 'Cancel print', () =>
    action(`/queue/${job.id}/cancel`, {
      success: 'Cancel requested.',
      control: uploading ? $('cancelUploadBtn') : $('btnCancel'),
    }));
}

function cancelOperation() {
  return action('/printer/cancel-operation', { control: $('cancelOperationBtn') });
}

async function recoverFromEstop() {
  const result = await action('/printer/disconnect', { control: $('recoverBtn') });
  if (result.ok) showToast('Reset the printer at its controls, then click Connect.', 'warn');
}

function requestPrinterReset() {
  openConfirmModal('Reset printer connection?', 'Disconnect the studio, then reset the printer at its controls before reconnecting.', 'Disconnect', recoverFromEstop);
}

function handleStartResume() {
  const paused = snapshot?.state === 'paused' || snapshot?.sd_external?.paused;
  return action(paused ? '/printer/resume' : '/queue/start', {
    success: paused ? 'Print resumed.' : 'Queue started.', control: $('btnStartResume'),
  });
}

async function setPrintMode(mode) {
  await action(`/settings/print-mode?mode=${encodeURIComponent(mode)}`, { control: $('printMode') });
  $('printMode').value = snapshot?.print_mode || 'usb';
}

function handlePause() {
  return action('/printer/pause', { success: 'Pause requested. Buffered moves may finish.', control: $('btnPause') });
}

function confirmBedClear() {
  return action('/queue/bed-clear', { body: { clear_id: snapshot?.clear_id }, success: 'Bed clearance confirmed.', control: $('bedClearBtn') });
}

function handleSkipCooldown() {
  openConfirmModal('Skip cooldown?', 'Continue with the current bed temperature. Automatic push-off will eject the part.', 'Skip cooldown', () => {
    action('/printer/skip-cooldown', { control: $('btnSkipCooldown') });
  });
}

function showOverride(name, value) {
  $(`${name === 'fan' ? 'fanSpeed' : `${name}Override`}Val`).textContent = `${value}%`;
}

function tune(body, control) {
  return action('/printer/tune', { body, control });
}

function setSpeedOverride(value) { return tune({ speed_pct: Number(value) }); }
function setFlowOverride(value) { return tune({ flow_pct: Number(value) }); }
function setFanSpeed(value) { return tune({ fan_pct: Number(value) }); }

function setTempTarget(heater, value) {
  const maximum = heater === 'hotend' ? state.settings.maxNozzle : state.settings.maxBed;
  if (value === '' || !Number.isFinite(Number(value))) {
    showToast('Enter a temperature in degrees Celsius.', 'error');
    return;
  }
  return tune({ [`${heater}_target`]: Math.max(0, Math.min(maximum, Number(value))) });
}

function nudgeTemp(heater, delta) {
  const field = $(heater === 'hotend' ? 'inputHotendTarget' : 'inputBedTarget');
  const target = state.printer[heater === 'hotend' ? 'hotendTarget' : 'bedTarget'];
  return setTempTarget(heater, Number(field.value || target) + delta);
}

function applyTempPreset(hotend, bed, label) {
  return action('/printer/tune', { body: {
    hotend_target: Math.min(hotend, state.settings.maxNozzle),
    bed_target: Math.min(bed, state.settings.maxBed),
  }, success: `${label} preset sent.` });
}

function jogAxis(axis, direction) {
  return action('/printer/jog', { body: { axis, delta: state.jogStep * direction, feed: axis === 'Z' ? 600 : 1800 } });
}

function homeAxes(axes) {
  return sendGcodeCommand(axes === 'ALL' ? 'G28' : `G28 ${axes.split('').join(' ')}`);
}

function nudgeZOffset(delta) { return tune({ babystep_z: delta }); }
function saveEeprom() { return sendGcodeCommand('M500'); }

async function setLinearAdvance() {
  const field = $('linearAdvanceInput');
  if (field.value === '' || !field.checkValidity()) return field.reportValidity();
  const result = await tune({ linear_advance_k: Number(field.value) });
  if (result.ok) dirtyInputs.delete(field.id);
}

function extrudeFilament(direction) {
  if (state.printer.hotendActual < 170) {
    showToast('Heat the hotend to at least 170°C before moving filament.', 'warn');
    return;
  }
  const length = $('extrudeLen');
  const rate = $('extrudeRate');
  if (!length.value || !rate.value || !length.reportValidity() || !rate.reportValidity()) return;
  return action('/printer/jog', { body: { axis: 'E', delta: direction * Number(length.value), feed: Number(rate.value) * 60 } });
}

function runDrySweep() {
  openConfirmModal('Test push-off?', 'Clear the bed and verify nozzle clearance before starting the cold sweep.', 'Run dry sweep', () => {
    action('/printer/dry-sweep', { success: 'Dry sweep started.' });
  });
}

async function saveSweepSettings() {
  const fields = [$('ejectTempInput'), $('sweepZInput')];
  if (!fields.every(field => field.value && field.reportValidity())) return;
  const result = await action('/settings/sweep', {
    body: { eject_temp: Number(fields[0].value), sweep_z: Number(fields[1].value) },
    success: 'Sweep settings saved.',
  });
  if (result.ok) fields.forEach(field => dirtyInputs.delete(field.id));
}

async function refreshBedMesh() {
  const result = await action('/printer/mesh');
  if (result.ok) {
    state.bedMesh = result.mesh;
    renderBedMesh(result.mesh, true);
    if (!result.mesh) showToast('Firmware returned no bed mesh.', 'warn');
  }
}

function runAutoLevel() {
  return action('/printer/autolevel', { success: 'Auto-level started.' });
}

function paperStart() { return action('/calibrate/paper/start', { success: 'Paper test started.' }); }
function paperStep(delta) { return action('/calibrate/paper/step', { body: { delta } }); }
function paperFinish() { return action('/calibrate/paper/finish', { success: 'Saving Z offset and lifting the nozzle.' }); }
function filamentAction(operation) { return action(`/printer/filament/${operation}`, { success: `Filament ${operation} started.` }); }

function handleQueueDragStart(event, index) {
  const job = state.queue[index];
  if (!job || job.active) return event.preventDefault();
  state.dragJob = job.id;
  event.currentTarget.classList.add('dragging');
  event.dataTransfer.setData('text/plain', job.id);
  event.dataTransfer.effectAllowed = 'move';
}

function handleQueueDragOver(event) {
  if (!state.dragJob) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = 'move';
  event.currentTarget.classList.add('drag-over');
}

function handleQueueDragLeave(event) { event.currentTarget.classList.remove('drag-over'); }

async function handleQueueDrop(event, index) {
  event.preventDefault();
  handleQueueDragLeave(event);
  const target = state.queue[index];
  const source = state.dragJob;
  state.dragJob = null;
  if (!source || !target || target.active || source === target.id) return;
  const order = state.queue.filter(job => !job.active).map(job => job.id);
  const from = order.indexOf(source);
  const to = order.indexOf(target.id);
  if (from < 0 || to < 0) return;
  order.splice(to, 0, order.splice(from, 1)[0]);
  await action('/queue/reorder', { method: 'PUT', body: { order } });
}

function handleQueueDragEnd(event) {
  state.dragJob = null;
  event.currentTarget.classList.remove('dragging');
  renderQueue();
}

function queueAction(index, suffix, options) {
  const job = state.queue[index];
  if (!job || job.active) return;
  return action(`/queue/${job.id}${suffix}`, options);
}

function moveQueueItem(index, direction) { return queueAction(index, `/move/${direction}`); }
function moveQueueToTop(index) { return queueAction(index, '/top', { success: 'Moved to the next queue position.' }); }
function updateQueueCopies(index, delta) { return queueAction(index, '/qty', { body: { delta } }); }
function removeQueueItem(index) { return queueAction(index, '', { method: 'DELETE' }); }

async function startQueueItemNow(index) {
  const result = await queueAction(index, '/start', { success: 'Queue started.' });
  if (result?.ok) switchView('dashboard');
}

async function startNextFromQueue() {
  const result = await action('/queue/start', { success: 'Queue started.' });
  if (result.ok) switchView('dashboard');
}

function clearCompletedQueue() {
  openConfirmModal('Clear completed prints?', 'Completed entries will be removed from print history.', 'Clear completed', () => {
    action('/history?completed_only=true', { method: 'DELETE' });
  });
}

function toggleQueueSetting(key) {
  const current = state.queueSettings[key];
  const apiKey = { autoStart: 'auto_start', requireBedClear: 'auto_push',
    cooldownBeforeNext: 'cooldown_before_manual_clear', recalibrateG29: 'recalibrate_g29' }[key];
  if (key === 'requireBedClear' && current) {
    openConfirmModal('Enable automatic push-off?', 'Test the cold sweep with the actual printer and plate before enabling automatic push-off.', 'Enable push-off', () => {
      action('/settings/options', { body: { auto_push: true } });
    });
    return;
  }
  return action('/settings/options', { body: { [apiKey]: key === 'requireBedClear' ? current : !current } });
}

function toggleQueuePaused() {
  return action('/settings/options', {
    body: { pause_after_job: !state.queueSettings.paused },
    success: state.queueSettings.paused ? 'Stop-after-copy cleared.' : 'Queue will stop after the current copy.',
  });
}

async function handleGcodeFiles(files) {
  const selection = Array.from(files);
  $('gcodeFileInput').value = '';
  for (const file of selection) {
    const data = new FormData();
    data.append('file', file);
    data.append('submitted_by', state.settings.operator);
    const response = await request('/upload', 'POST', data);
    if (!response.ok) continue;
    if (response.start_error) showToast(`Queued ${response.job.filename}. ${response.start_error}`, 'warn');
    else showToast(`Queued ${response.job.filename}`, 'success');
  }
  await Promise.all([refreshState(), refreshBackendFiles()]);
}

function addDemoJobToQueue() {
  if (!snapshot?.simulated) return;
  const commands = ['G28', 'G90', 'M83', 'G1 X60 Y60'];
  for (let layer = 1; layer <= 30; layer++) {
    commands.push(`G1 Z${(layer * 0.2).toFixed(2)}`, 'G1 X155 E2', 'G1 Y145 E2', 'G1 X60 E2', 'G1 Y60 E2');
  }
  return handleGcodeFiles([new File([commands.join('\n')], 'demo-plate-PLA.gcode', { type: 'text/plain' })]);
}

function previewQueueItem(index) { if (state.queue[index]) previewFileIn3D(state.queue[index].name); }
function previewLibraryFile(id) {
  const file = state.files.find(item => item.id === id);
  if (file) previewFileIn3D(file.name);
}

async function queueFileById(id, printNow = false) {
  const file = state.files.find(item => item.id === id);
  if (!file) return;
  const result = await action('/queue', {
    body: { filename: file.name, repeat_count: 1, submitted_by: state.settings.operator, start_now: printNow },
    success: printNow ? 'Queue started.' : `Queued ${file.name}.`,
  });
  if (printNow && result.ok) switchView('dashboard');
}

function printFileNowById(id) { return queueFileById(id, true); }

function deleteFileById(id) {
  const file = state.files.find(item => item.id === id);
  if (!file) return;
  openConfirmModal('Delete G-code file?', file.name, 'Delete file', async () => {
    const result = await action(`/files/${encodeURIComponent(file.name)}`, { method: 'DELETE' });
    if (result.ok) await refreshBackendFiles();
  });
}

function clearConsole() {
  state.consoleLogs.length = 0;
  state.serverLogs.length = 0;
  clearedLogs = new Set(snapshot?.logs.map(entry => entry.id) || []);
  renderConsole();
}

async function sendGcodeCommand(raw) {
  const command = raw.trim();
  if (!command) return;
  const word = command.match(/^[GMT]\s*\d+/i)?.[0].replace(/\s/g, '').toUpperCase();
  if (word === 'M112') return requestEmergencyStop();
  if (word === 'M999') return requestPrinterReset();
  logConsole('TX', command);
  const result = await action('/printer/gcode', { body: { command } });
  if (result.ok) {
    for (const line of result.lines) logConsole(/^ok\b/i.test(line) ? 'OK' : 'RX', line);
  }
  return result;
}

async function handleConsoleSubmit(event) {
  event.preventDefault();
  const field = $('consoleInput');
  const command = field.value.trim();
  if (!command) return;
  state.commandHistory.unshift(command);
  state.commandHistory.length = Math.min(100, state.commandHistory.length);
  state.commandHistoryIdx = -1;
  field.value = '';
  const result = await sendGcodeCommand(command);
  if (result?.ok === false && !field.value) field.value = command;
}

function runMacro(label, command) {
  const word = command.split(' ')[0];
  if (word === 'G29') return runAutoLevel();
  if (word === 'M701' || word === 'M702') return filamentAction(word === 'M701' ? 'load' : 'unload');
  if (word === 'M303') return action(`/printer/pid/${command.includes('E-1') ? 'bed' : 'hotend'}`, { success: `${label} started.` });
  return sendGcodeCommand(command);
}

function requeueHistoryItem(id) {
  return action(`/history/${id}/requeue?submitted_by=${encodeURIComponent(state.settings.operator)}`, { success: 'Job requeued.' });
}

function toggleSimulationMode() {
  showToast(snapshot?.simulated ? 'This studio uses a virtual printer. Run make web for hardware.' : 'Run make simulate to open a separate virtual printer studio.', 'info');
}

const settingFields = {
  operator: 'setOperator', serialPort: 'setSerialPort', baudRate: 'setBaudRate',
  printerId: 'setPrinterExtension', connectionId: 'setConnectionExtension',
  printerName: 'setPrinterName', volX: 'setVolX', volY: 'setVolY', volZ: 'setVolZ',
  maxNozzle: 'setMaxNozzle', maxBed: 'setMaxBed',
};

function updatePreferences() {
  $('headerPrinterName').textContent = state.settings.printerName;
  $('plateVolumeLabel').textContent = `${state.settings.volX} × ${state.settings.volY} mm`;
  $('inputHotendTarget').max = state.settings.maxNozzle;
  $('inputBedTarget').max = state.settings.maxBed;
  drawBuildPlate();
  requestDraw3D();
}

function saveSettings() {
  const values = {};
  for (const [key, id] of Object.entries(settingFields)) {
    const field = $(id);
    if (!field.reportValidity()) return;
    if (field.type === 'number' && field.value === '') {
      showToast('Enter each build dimension and temperature limit.', 'error');
      field.focus();
      return;
    }
    values[key] = field.type === 'number' ? field.valueAsNumber : field.value.trim();
  }
  values.printerName ||= defaults.printerName;
  values.operator ||= defaults.operator;
  const nameChanged = values.operator !== state.settings.operator;
  const printerChanged = values.printerId !== state.settings.printerId
    || values.connectionId !== state.settings.connectionId;
  state.settings = values;
  localStorage.setItem('fq_preferences', JSON.stringify(values));
  if (printerChanged) {
    void action('/printer/select', {
      body: {
        printer_id: values.printerId,
        connection_id: values.connectionId,
      },
    });
  }
  updatePreferences();
  if (nameChanged) {
    const previous = socket;
    socket = null;
    previous?.close();
    connectWebSocket();
  }
  showToast('Configuration saved.', 'success');
}

function initialize() {
  try {
    const stored = JSON.parse(localStorage.getItem('fq_preferences') || '{}');
    for (const [key, fallback] of Object.entries(defaults)) {
      if (typeof stored[key] === typeof fallback) state.settings[key] = stored[key];
    }
  } catch (error) {
    console.warn('Unable to load studio preferences', error);
  }
  for (const [key, id] of Object.entries(settingFields)) $(id).value = state.settings[key];
  $('setApiUrl').value = location.origin + '/api';
  $('setWsUrl').value = wsUrl.href;
  for (const id of ['ejectTempInput', 'sweepZInput', 'linearAdvanceInput']) {
    $(id).addEventListener('input', () => dirtyInputs.add(id));
  }
  const shortcuts = [
    ['idle', 'jogAxis,homeAxes,extrudeFilament,runDrySweep,refreshBedMesh,runAutoLevel,filamentAction,paperStart'],
    ['paper', 'paperStep,paperFinish'],
    ['live', 'setSpeedOverride,setFlowOverride,setFanSpeed,setTempTarget,nudgeTemp,applyTempPreset,nudgeZOffset,setLinearAdvance,saveEeprom,sendGcodeCommand'],
    ['online', 'toggleQueueSetting,toggleQueuePaused,saveSweepSettings,clearCompletedQueue'],
  ];
  for (const [availability, commands] of shortcuts) {
    for (const command of commands.split(',')) {
      const selector = ['onclick', 'onchange'].map(attr => `[${attr}^="${command}("]`).join(',');
      for (const control of document.querySelectorAll(selector)) control.dataset.availability = availability;
    }
  }
  $('consoleInput').dataset.availability = 'live';
  $('view-console').querySelector('button[type="submit"]').dataset.availability = 'live';
  for (const button of document.querySelectorAll('[onclick^="runMacro("], [onclick^="requestPrinterReset("]')) button.dataset.availability = 'idle';
  for (const button of document.querySelectorAll('[onclick^="startNextFromQueue("]')) button.dataset.availability = 'idle';
  const dropZone = $('gcodeDropZone');
  dropZone.addEventListener('keydown', event => {
    if (event.target !== dropZone || !['Enter', ' '].includes(event.key)) return;
    event.preventDefault();
    $('gcodeFileInput').click();
  });
  dropZone.addEventListener('dragover', event => {
    if (!event.dataTransfer.types.includes('Files')) return;
    event.preventDefault();
    dropZone.classList.add('drag-active');
  });
  dropZone.addEventListener('dragleave', event => {
    if (!dropZone.contains(event.relatedTarget)) dropZone.classList.remove('drag-active');
  });
  dropZone.addEventListener('drop', event => {
    event.preventDefault();
    dropZone.classList.remove('drag-active');
    if (event.dataTransfer.files.length) handleGcodeFiles(event.dataTransfer.files);
  });
  $('confirmModal').addEventListener('keydown', event => {
    if (event.key === 'Escape') closeConfirmModal();
    if (event.key !== 'Tab') return;
    const controls = [...$('confirmModal').querySelectorAll('button')];
    const end = event.shiftKey ? controls[0] : controls.at(-1);
    if (document.activeElement === end) {
      event.preventDefault();
      (event.shiftKey ? controls.at(-1) : controls[0]).focus();
    }
  });
  const canvas = $('view3d');
  new ResizeObserver(() => {
    resize3DCanvas();
    requestDraw3D();
  }).observe(canvas);
  window.addEventListener('resize', () => {
    drawThermalChart();
    if (state.visualizerTab === 'plate') drawBuildPlate();
  });
  init3DInteractions();
  const theme = localStorage.getItem('fq_theme_mode');
  applyThemeMode(['system', 'dark', 'light'].includes(theme) ? theme : 'system');
  updatePreferences();
  updateUI();
  updateAvailability();
  renderQueue();
  renderFileLibrary();
  renderHistory();
  setVisualizerTab('3d');
  switchView('dashboard');
  refreshSerialPorts();
  refreshState();
  connectWebSocket();
  setInterval(() => { if (!liveConnected) refreshState(); }, 1800);
  setInterval(refreshSerialPorts, 5000);
  setInterval(() => { if (state.activeView === 'files') refreshBackendFiles(); }, 3500);
}

document.addEventListener('DOMContentLoaded', initialize);
