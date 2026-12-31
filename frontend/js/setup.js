import { apiFetch } from './api.js';
import { esc } from './dom.js';

const key = 'nf_welcome_v1';
const byId = id => document.getElementById(id);
const modal = () => byId('setup-dialog');
let navigate, applyFolder, page, folder, firstCheck = true, step = 0, inspecting, pending = false;
let fromWelcome = false;
const steps = [
  ['transfer-button', 'Downloads', 'Check progress and pause or resume files here. You can keep exploring while Studio downloads.'],
  ['btn-svc-comfy-toggle', 'Start ComfyUI', 'Once the engine and required models are ready, start ComfyUI here or from the editor. Use the Auto-start switch to launch it automatically.'],
  ['prompt-input', 'Describe your image', 'Write in everyday language. Include the subject, light, and setting.'],
  ['mc-stage', 'Create or edit', 'Leave the canvas empty for Text-to-Image (set aspect ratio in Output Dock). Drop a photo onto the canvas to edit with masks or references.'],
  ['auto-enhance-wrap', 'Optional AI Enhancer', 'Enhance expands your prompt locally. Auto-enhance starts off. Switch models/LoRAs in the top bar and track jobs in Queue.'],
  ['btn-generate', 'Generate', 'This button shows what you need next. When ready, click Generate or use Ctrl + Enter.'],
  ['tab-btn-library', 'Find your results', 'Open Library to revisit images, compare versions, and reuse prompts. Replay this tour anytime from Guide.'],
];
export const button = (action, text, primary = false) =>
  `<button type="button" class="btn btn-sm btn-${primary ? 'primary' : 'secondary'}" data-action="${action}">${text}</button>`;

function remember() {
  firstCheck = false;
  try { localStorage.setItem(key, '1'); } catch {}
}

export function firstVisit(configured, path, deepLink) {
  if (!firstCheck) return;
  firstCheck = false;
  if (configured) return remember();
  if (deepLink) return;
  try { if (localStorage.getItem(key)) return; } catch {}
  welcome(path);
}

function setCheckStatus(text, tone = '') {
  const el = byId('welcome-check');
  if (!el) return;
  el.textContent = text;
  el.classList.remove('is-ok', 'is-warn', 'is-err');
  if (tone) el.classList.add('is-' + tone);
}

function display(name, title, content, actions) {
  page = name;
  const d = modal();
  d.style.cssText = '';
  d.classList.toggle('is-tour', name === 'tour');
  d.innerHTML = `<button type="button" aria-label="Close" class="fs-setup-close" data-action="welcome-close">×</button>
    ${name === 'tour' ? '<div id="tour-highlight"></div><div class="fs-sec">Editor tour · ' + (step + 1) + ' / ' + steps.length + '</div>' : '<img src="/assets/logo_header.png" alt="NoFrame Studio">'}
    <h2 id="setup-title">${title}</h2>${content}
    <div class="fs-setup-actions">${actions}</div>`;
  if (!d.open) d.showModal();
  d.querySelector('.btn-primary')?.focus({preventScroll:true});
}

function welcome(path) {
  fromWelcome = true;
  folder = path;
  display('welcome', 'Welcome to NoFrame Studio',
    '<p>Create and edit images locally. First, install ComfyUI or connect an existing copy. Next, choose which models to download or use supported files you already have.</p><p>You can skip setup and return anytime from Guide.</p>',
    button('welcome-close','Skip setup') + button('welcome-folder','Choose ComfyUI folder →',true));
}

function folderPage() {
  display('folder','Where should Studio run ComfyUI?',
    `<p>Choose an empty folder for a new install or the ComfyUI folder containing main.py. Existing files stay in place.</p>
    <label for="welcome-path">ComfyUI folder</label><div class="fs-setup-actions"><input id="welcome-path" value="${esc(folder)}" spellcheck="false">${button('welcome-browse','Browse…')}</div>
    <p id="welcome-check" role="status"></p><p>Only the engine installs now. You choose models on the next screen.</p>`,
    button('welcome-back','← Back') + button('welcome-apply','Continue',true));
  byId('welcome-path').oninput = () => {
    folder = byId('welcome-path').value;
    clearTimeout(inspecting);
    modal().querySelector('.btn-primary').disabled = true;
    inspecting = setTimeout(inspect, 350);
  };
  byId('welcome-path').onkeydown = (e) => {
    if (e.key === 'Enter' && !modal().querySelector('.btn-primary')?.disabled) {
      e.preventDefault();
      welcomeAction('welcome-apply');
    }
  };
  inspect();
}

async function inspect() {
  const input = byId('welcome-path');
  if (!input) return;
  const submit = modal().querySelector('.btn-primary');
  const path = input.value.trim();
  submit.disabled = true;
  setCheckStatus('Checking folder…');
  try {
    if (!path) throw Error('Enter a folder path.');
    const info = await apiFetch('/api/env/inspect/comfy', {method:'POST',json:{target_dir:path}});
    if (!input.isConnected || input.value.trim() !== path) return;
    if (!info.in_progress && info.installed && (!info.python_ok || !info.has_nodes)) throw Error('This installation needs ' + (!info.python_ok ? 'a working Python environment.' : 'native Qwen 2.1 nodes.') + ' Choose another folder or update it in Engines.');
    if (!info.installed && info.occupied && !info.in_progress) throw Error('Choose an empty folder or a working ComfyUI installation.');
    const lowSpace = info.free_gb < 30;
    setCheckStatus(
      (info.in_progress ? 'Installation in progress' : info.installed ? 'Compatible ComfyUI found' : 'New installation') +
        ' · ' + info.free_gb + ' GB free' +
        (lowSpace ? ' · Low space. Check model sizes before downloading.' : ''),
      lowSpace ? 'warn' : 'ok',
    );
    submit.textContent = info.in_progress ? 'Continue to Models' : info.installed ? 'Connect existing →' : 'Install ComfyUI →';
    submit.disabled = false;
    return info;
  } catch (e) {
    if (input.isConnected && input.value.trim() === path) setCheckStatus(e.message, 'err');
  }
}

export function inviteTour() {
  if (!fromWelcome || modal().open) return;
  fromWelcome = false;
  display('invite','Take a quick tour?', '<p>See where to track downloads, start ComfyUI and generate your first image. Downloads continue in the background.</p>',
    button('welcome-models','← Models') + button('welcome-close','Maybe later') + button('tour-open','Take tour',true));
}

function positionTour(scrollTarget = false) {
  if (page !== 'tour') return;
  const d = modal();
  const targetId = steps[step][0];
  let target = byId(targetId);
  if (targetId === 'mc-stage' && !target?.offsetWidth) {
    target = byId('mc-collapsed-bar')?.offsetWidth ? byId('mc-collapsed-bar') : byId('mc-card');
  }
  if (!target?.offsetWidth && targetId === 'btn-svc-comfy-toggle') {
    target = byId('set-sec-services')?.querySelector('[data-svc="comfy"]') || byId('set-nav-services');
  }
  const hl = byId('tour-highlight');
  if (!target || !target.offsetWidth) {
    if (hl) hl.style.display = 'none';
    d.style.left = Math.max(12, Math.round((innerWidth - d.offsetWidth) / 2)) + 'px';
    d.style.top = Math.max(12, Math.round((innerHeight - d.offsetHeight) / 2)) + 'px';
    return;
  }
  if (hl) hl.style.display = '';
  if (scrollTarget) {
    target.scrollIntoView({block:'nearest',behavior:'instant'});
  }
  const r = target.getBoundingClientRect();
  Object.assign(hl.style, {left:r.left-4+'px', top:r.top-4+'px', width:r.width+8+'px', height:r.height+8+'px'});
  const clamp = (n,max) => Math.max(12,Math.min(n,max-12));
  const x = innerWidth - d.offsetWidth, y = innerHeight - d.offsetHeight;
  const side = r.right + 28 < x ? r.right+16 : r.left>d.offsetWidth+28 ? r.left-d.offsetWidth-16 : null;
  const rawTop = side !== null ? r.top : r.bottom + 28 < y ? r.bottom + 16 : r.top > d.offsetHeight + 28 ? r.top - d.offsetHeight - 16 : 12;
  d.style.left = clamp(side ?? r.left, x) + 'px';
  d.style.top = clamp(rawTop, y) + 'px';
}

function tour(i) {
  step = i;
  navigate(i === 1 ? 'services' : 'qwen');
  let desc = steps[i][2];
  if (i === 3 && byId('mc-card')?.classList.contains('is-locked')) {
    desc = 'The active model is Text-to-Image only, so canvas editing is locked. Switch to an Edit + T2I model in the top bar to edit photos with masks.';
  }
  display('tour', steps[i][1], '<p>'+desc+'</p>', button('welcome-close','Skip tour') +
    (i ? button('tour-back','← Back') : '') + button('tour-next',i === steps.length-1 ? 'Finish' : 'Next →',true));
  positionTour(true);
}

function closeDialog() {
  const d = modal();
  const host = document.fullscreenElement || document.body;
  for (const id of ['fs-toast-stack', 'fs-confirm-modal', 'fs-tooltip']) {
    const el = byId(id);
    if (el && d?.contains(el)) {
      host.appendChild(el);
    }
  }
  d?.close();
}

function close() {
  if (pending) return;
  if (page === 'tour') navigate('qwen');
  remember();
  fromWelcome = false;
  page = '';
  closeDialog();
}

export function initWelcome(nav, apply) {
  navigate = nav;
  applyFolder = apply;
  modal().oncancel = e => {e.preventDefault();close();};
  window.addEventListener('resize', () => positionTour(false));
  window.addEventListener('scroll', () => positionTour(false), true);
}

export async function welcomeAction(action, path) {
  if (pending) return;
  switch (action) {
    case 'welcome-open': return welcome(path);
    case 'welcome-back': return welcome(folder);
    case 'welcome-folder': return folderPage();
    case 'welcome-close': return close();
    case 'welcome-models':
      remember();
      page = '';
      closeDialog();
      navigate('models');
      return;
    case 'tour-open': return tour(0);
    case 'tour-back': return tour(step-1);
    case 'tour-next': return step+1 === steps.length ? close() : tour(step+1);
  }
  pending = true;
  const input = byId('welcome-path');
  const submit = modal().querySelector('.btn-primary');
  const prevSubmitText = submit ? submit.textContent : '';
  if (input) input.readOnly = true;
  try {
    if (action === 'welcome-browse') {
      const res = await apiFetch('/api/system/browse-dir',{method:'POST',json:{initial_dir:folder}});
      if (res?.path) { folder = res.path; folderPage(); }
      return;
    }
    clearTimeout(inspecting);
    const info = await inspect();
    if (!info) return;
    if (submit) {
      submit.disabled = true;
      submit.textContent = info.installed ? 'Connecting…' : 'Starting…';
    }
    const ready = await applyFolder(info);
    remember();
    page = '';
    closeDialog();
    navigate('models');
    if (ready) inviteTour();
  } catch (e) {
    setCheckStatus(e.message, 'err');
    if (submit) {
      submit.disabled = false;
      if (prevSubmitText) submit.textContent = prevSubmitText;
    }
  } finally { pending = false; if (input) input.readOnly = false; }
}
