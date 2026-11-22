/**
 * NoFrame Studio — main entry point (Stage 0 shell: tabs, guide modal, queue pill, SSE).
 */
import { state, setState } from './state.js';
import { closeAllDropdowns, toggleDropdown, toggleSection } from './dom.js';
import { connectSSE } from './api.js';
import { t } from './i18n.js';
import { initSettings, loadSettingsData, renderSystemStats, handleSettingsAction } from './settings.js';
import { initStudio, loadStudioData, handleStudioAction, switchStudioSubtab } from './studio.js';
import { initLibrary, loadLibraryData, handleLibraryAction, handleLibraryKey } from './library.js';
import { initViewer, handleViewerAction, handleViewerKey, isViewerOpen } from './viewer.js';
import { initCanvas, handleCanvasAction, handleCanvasKey, isCanvasFullscreen } from './canvas.js';

const TAB_PAGES = {
  qwen: { pageId: 'page-qwen', btnId: 'tab-btn-qwen', display: 'grid' },
  library: { pageId: 'page-library', btnId: 'tab-btn-library', display: 'grid' },
  studio: { pageId: 'page-studio', btnId: 'tab-btn-studio', display: 'block' },
  settings: { pageId: 'page-settings', btnId: 'tab-btn-settings', display: 'grid' },
};

function updateTabSlider(btnEl) {
  const slider = document.getElementById('fs-tab-slider');
  if (!slider || !btnEl) return;
  slider.style.left = `${btnEl.offsetLeft}px`;
  slider.style.width = `${btnEl.offsetWidth}px`;
}

export function switchTab(tabKey) {
  if (!TAB_PAGES[tabKey]) return;
  closeAllDropdowns();

  for (const [key, cfg] of Object.entries(TAB_PAGES)) {
    const page = document.getElementById(cfg.pageId);
    const btn = document.getElementById(cfg.btnId);
    const active = key === tabKey;
    if (page) {
      page.style.display = active ? cfg.display : 'none';
      page.classList.toggle('tab-active', active);
    }
    if (btn) {
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      if (active) updateTabSlider(btn);
    }
  }
  setState({ activeTab: tabKey });
  if (tabKey === 'settings') {
    loadSettingsData();
  } else if (tabKey === 'studio') {
    loadStudioData();
  } else if (tabKey === 'library') {
    loadLibraryData();
  }
}

function openGuideModal() {
  const modal = document.getElementById('guide-modal');
  if (!modal) return;
  modal.classList.add('is-open');
  setState({ guideOpen: true });
}

function closeGuideModal() {
  const modal = document.getElementById('guide-modal');
  if (!modal) return;
  modal.classList.remove('is-open');
  setState({ guideOpen: false });
}

function switchGuideTab(tabName) {
  const tabs = ['workflow', 'recipes', 'shortcuts'];
  for (const name of tabs) {
    const btn = document.getElementById(`guide-tab-${name}`);
    const sec = document.getElementById(`guide-sec-${name}`);
    const active = name === tabName;
    if (sec) sec.style.display = active ? (name === 'workflow' ? 'block' : 'grid') : 'none';
    if (btn) {
      btn.className = active
        ? 'flex-1 py-1.5 px-2.5 rounded-md text-xs font-medium transition-colors flex items-center justify-center gap-1.5 bg-[var(--fs-card-2)] text-[var(--fs-acc)] shadow-sm border border-[rgba(163,179,80,0.3)]'
        : 'flex-1 py-1.5 px-2.5 rounded-md text-xs font-medium transition-colors flex items-center justify-center gap-1.5 text-[var(--fs-mut)] hover:text-[var(--fs-text)] border border-transparent';
    }
  }
  setState({ guideTab: tabName });
}

function setQueueExpanded(expanded) {
  const wrap = document.getElementById('qv3-stack-wrapper');
  if (!wrap) return;
  wrap.classList.toggle('expanded', expanded);
  setState({ queueExpanded: expanded });
}

function renderQueueShell(q) {
  const wrap = document.getElementById('qv3-stack-wrapper');
  if (!wrap) return;
  const active = Boolean(q && (q.running || (q.items && q.items.length > 0)));
  wrap.classList.toggle('is-idle', !active);

  const emptyState = document.getElementById('qv3-reel-empty-state');
  const activeCard = document.getElementById('qv3-reel-active-card');
  const controlRow = document.getElementById('qv3-reel-control-row');
  const badge = document.getElementById('film-reel-badge');

  const count = (q?.items?.length || 0) + (q?.current_job ? 1 : 0);
  if (badge) badge.textContent = `${count} in queue`;
  if (emptyState) emptyState.style.display = active ? 'none' : 'block';
  if (activeCard) activeCard.style.display = q?.current_job ? 'block' : 'none';
  if (controlRow) controlRow.style.display = active ? 'grid' : 'none';

  const pillCount = document.getElementById('qv3-pill-count');
  const pillPct = document.getElementById('qv3-pill-pct');
  const pillTitle = document.getElementById('qv3-pill-title');
  if (pillCount) pillCount.textContent = String(count);
  if (pillPct) pillPct.textContent = `${Math.round(q?.progress_pct || 0)}%`;
  if (pillTitle) {
    pillTitle.textContent = q?.finishing_current
      ? t('queue.finishing')
      : q?.paused
        ? t('queue.paused')
        : t('queue.in_process');
  }
}

function bindDelegatedActions() {
  document.addEventListener('click', (ev) => {
    const actionEl = ev.target.closest('[data-action]');
    if (!actionEl) {
      if (!ev.target.closest('.custom-select')) {
        closeAllDropdowns();
      }
      return;
    }

    const action = actionEl.dataset.action;
    switch (action) {
      case 'switch-tab':
        switchTab(actionEl.dataset.tab);
        break;
      case 'open-guide':
        openGuideModal();
        break;
      case 'close-guide':
        closeGuideModal();
        break;
      case 'close-guide-backdrop':
        if (ev.target === actionEl) closeGuideModal();
        break;
      case 'switch-guide-tab':
        switchGuideTab(actionEl.dataset.guideTab);
        break;
      case 'guide-goto-studio-pills':
        closeGuideModal();
        switchTab('studio');
        switchStudioSubtab('pills');
        break;
      case 'toggle-section':
        toggleSection(actionEl.dataset.target, actionEl);
        break;
      case 'toggle-dropdown':
        ev.stopPropagation();
        toggleDropdown(actionEl.dataset.menu);
        break;
      case 'queue-expand':
        setQueueExpanded(true);
        break;
      case 'queue-collapse':
        setQueueExpanded(false);
        break;
      case 'reload-page':
        window.location.reload();
        break;
      case 'svc-action':
      case 'svc-toggle':
      case 'free-vram':
      case 'open-folder':
      case 'browse-output-dir':
      case 'config-test':
      case 'config-save':
      case 'select-retention':
      case 'select-format':
      case 'reset-ui-defaults':
      case 'orphans-scan':
      case 'orphans-import':
        handleSettingsAction(action, actionEl);
        break;
      case 'studio-subtab':
      case 'pill-sort':
      case 'pill-cat-filter':
      case 'pill-select-row':
      case 'pill-toggle-vis':
      case 'pill-new':
      case 'pill-reset':
      case 'pill-save':
      case 'pill-autocomplete':
      case 'pills-bulk-vis':
      case 'pills-bulk-del':
      case 'slider-sort':
      case 'slider-select-row':
      case 'slider-toggle-vis':
      case 'slider-new':
      case 'slider-reset':
      case 'slider-save':
      case 'slider-autocomplete':
      case 'slider-toggle-drift':
      case 'sliders-bulk-vis':
      case 'sliders-bulk-del':
      case 'pack-copy':
      case 'pack-download':
      case 'pack-import-mode':
      case 'pack-import-clear':
      case 'pack-import-apply':
        handleStudioAction(action, actionEl, ev);
        break;
      case 'lib-refresh':
      case 'lib-density':
      case 'lib-filter-all':
      case 'lib-filter-fav':
      case 'lib-filter-model':
      case 'lib-filter-lora':
      case 'lib-reset-filters':
      case 'lib-card-fav':
      case 'lib-card-click':
      case 'lib-toggle-select':
      case 'lib-toggle-cmp2':
      case 'lib-cancel-cmp2':
      case 'lib-delete-open':
      case 'lib-delete-backdrop':
      case 'lib-delete-cancel':
      case 'lib-delete-confirm':
      case 'lib-toggle-current-fav':
      case 'lib-stage':
      case 'lib-open-viewer':
      case 'lib-open-compare':
      case 'lib-toggle-hud':
      case 'lib-copy-seed':
      case 'lib-prompt-mode':
      case 'lib-copy-prompt':
      case 'lib-send-ref':
      case 'lib-send-out':
      case 'lib-load-editor':
      case 'lib-regenerate':
        handleLibraryAction(action, actionEl, ev);
        break;
      case 'viewer-close':
      case 'viewer-backdrop':
      case 'viewer-mode':
      case 'viewer-stage':
      case 'viewer-prev':
      case 'viewer-next':
        handleViewerAction(action, actionEl, ev);
        break;
      case 'mc-open':
      case 'mc-tool':
      case 'mc-invert':
      case 'mc-clear':
      case 'mc-undo':
      case 'mc-redo':
      case 'mc-zoom-one':
      case 'mc-zoom-fit':
      case 'mc-zoom-in':
      case 'mc-zoom-out':
      case 'mc-fullscreen':
        handleCanvasAction(action, actionEl, ev);
        break;
      default:
        break;
    }
  });

  document.addEventListener('keydown', (ev) => {
    const tag = (ev.target?.tagName || '').toLowerCase();
    const inInput = tag === 'input' || tag === 'textarea' || ev.target?.isContentEditable;

    if (isViewerOpen() && handleViewerKey(ev)) {
      return;
    }

    if (isCanvasFullscreen() && handleCanvasKey(ev)) {
      return;
    }

    if (ev.key === 'Escape') {
      closeAllDropdowns();
      if (state.guideOpen) {
        closeGuideModal();
      } else if (state.queueExpanded) {
        setQueueExpanded(false);
      } else if (state.activeTab === 'library') {
        handleLibraryKey(ev);
      }
      return;
    }

    if (!inInput && ev.key === '?') {
      ev.preventDefault();
      if (state.guideOpen) closeGuideModal();
      else openGuideModal();
      return;
    }

    if (!state.guideOpen && state.activeTab === 'qwen' && handleCanvasKey(ev)) {
      return;
    }

    if (!inInput && state.activeTab === 'library') {
      handleLibraryKey(ev);
    }
  });

  window.addEventListener('resize', () => {
    const activeBtn = document.getElementById(TAB_PAGES[state.activeTab]?.btnId);
    if (activeBtn) updateTabSlider(activeBtn);
  });
}

function init() {
  bindDelegatedActions();
  switchTab('qwen');
  renderQueueShell(state.queue);
  initSettings();
  initStudio();
  initLibrary();
  initViewer();
  initCanvas();
  connectSSE({
    onQueueState: renderQueueShell,
    onSystemStats: renderSystemStats,
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init);
} else {
  init();
}
