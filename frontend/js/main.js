/**
 * NoFrame Studio — main entry point (tabs, guide modal, SSE, delegated actions & shortcuts).
 */
import { state, setState } from './state.js';
import {
  closeAllDropdowns,
  toggleDropdown,
  toggleSection,
  showToast,
  isConfirmModalOpen,
  handleConfirmModalKey,
  trapModalTabKey,
  initTooltips,
  lockPageScroll,
  unlockPageScroll,
} from './dom.js';
import { apiFetch, connectSSE } from './api.js';
import {
  initSettings, SETTINGS_SECTIONS,
  registerSettingsNavCallbacks,
  setInitialUrlHadHash,
  loadSettingsData,
  loadPreflight,
  dismissOnboardingBanner,
  refreshOnboardingBannerVisibility,
  renderSystemStats,
  renderHeaderBusyDots,
  handleSettingsAction,
  getActiveSettingsSection,
  switchSettingsSection,
  onModelDownloadEvent,
  onEnvInstallEvent,
  isTransferPopoverOpen,
  closeTransferPopover,
  isStatusPopoverOpen,
  closeStatusPopover,
  onSseReconnected as onSettingsSseReconnected,
} from './settings.js';
import { initTheme, handleThemeAction } from './theme.js';
import { initStudio, loadStudioData, handleStudioAction, switchStudioSubtab, syncStudioSubtabSlider, flushStudioDrafts } from './studio.js';
import { initLibrary, loadLibraryData, handleLibraryAction, handleLibraryKey, isDeleteModalOpen, onLeaveLibraryTab } from './library.js';
import { initViewer, handleViewerAction, handleViewerKey, isViewerOpen } from './viewer.js';
import {
  initCanvas,
  handleCanvasAction,
  handleCanvasKey,
  isCanvasFullscreen,
  getCanvasState,
  sessionIdbClearAll,
  restoreCanvasSession,
} from './canvas.js';
import {
  initEdit,
  refreshEditCatalogs,
  flushEditSettingsIfNeeded,
  handleEditAction,
  handleEditKey,
  closeOutputPopover,
  isOutputPopoverOpen,
  onEditQueueState,
  onEditJobDone,
  onEditJobError,
  onEditJobPreview,
  onEditSseReconnected,
  registerEditNavCallbacks,
  restoreEditSession,
  openModelInEditor,
  syncObservedOverflow,
} from './edit.js';
import { initQueue, renderQueue, setQueueExpanded, handleQueueAction, markQueueLiveUpdate } from './queue.js';

const TAB_PAGES = {
  qwen: { pageId: 'page-qwen', btnId: 'tab-btn-qwen', display: 'grid' },
  library: { pageId: 'page-library', btnId: 'tab-btn-library', display: 'grid' },
  studio: { pageId: 'page-studio', btnId: 'tab-btn-studio', display: 'block' },
  settings: { pageId: 'page-settings', btnId: 'tab-btn-settings', display: 'block' },
};

function updateTabSlider(btnEl) {
  const slider = document.getElementById('fs-tab-slider');
  if (!slider || !btnEl) return;
  slider.style.left = `${btnEl.offsetLeft}px`;
  slider.style.width = `${btnEl.offsetWidth}px`;
}

export function switchTab(tabKey, { animate = true, skipSettingsReload = false, skipCatalogRefresh = false } = {}) {
  if (!TAB_PAGES[tabKey]) return;
  closeAllDropdowns();
  delete document.documentElement.dataset.initTab;

  const prevTab = state.activeTab;
  let flushPromise = Promise.resolve();
  if (prevTab === 'qwen' && tabKey !== 'qwen') {
    flushPromise = Promise.resolve(flushEditSettingsIfNeeded());
  }
  if (prevTab === 'studio' && tabKey !== 'studio') {
    flushPromise = Promise.resolve(flushStudioDrafts({ notify: true }));
  }
  if (prevTab === 'library' && tabKey !== 'library') {
    onLeaveLibraryTab();
  }

  for (const [key, cfg] of Object.entries(TAB_PAGES)) {
    const page = document.getElementById(cfg.pageId);
    const btn = document.getElementById(cfg.btnId);
    const active = key === tabKey;
    if (page) {
      page.style.display = active ? cfg.display : 'none';
      page.classList.toggle('tab-active', active);
      if (active && animate && prevTab !== tabKey) {
        page.classList.remove('fs-tab-fade');
        void page.offsetWidth;
        page.classList.add('fs-tab-fade');
      }
    }
    if (btn) {
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      if (active) updateTabSlider(btn);
    }
  }
  document.getElementById('edit-model-bar')?.classList.toggle('hidden', tabKey !== 'qwen');
  closeTransferPopover();
  closeStatusPopover();
  setState({ activeTab: tabKey });
  const titleMap = { qwen: 'Edit', library: 'Library', studio: 'Studio', settings: 'Settings' };
  document.title = `NoFrame Studio — ${titleMap[tabKey] || 'Edit'}`;
  try {
    const curHash = (location.hash || '').replace(/^#/, '');
    if (tabKey === 'qwen') {
      if (curHash) history.replaceState(null, '', location.pathname + location.search);
    } else if (tabKey === 'studio') {
      const sub = curHash.startsWith('studio/') ? curHash.split('/')[1] : '';
      const nextHash = sub && ['pills', 'sliders', 'export'].includes(sub) ? `#studio/${sub}` : '#studio';
      if (location.hash !== nextHash) history.replaceState(null, '', nextHash);
    } else if (tabKey === 'settings') {
      const rawSec = curHash.startsWith('settings/') ? curHash.split('/')[1] : '';
      const validSecs = SETTINGS_SECTIONS;
      const sec = validSecs.includes(rawSec) ? rawSec : getActiveSettingsSection();
      const nextHash = sec && sec !== 'services' && validSecs.includes(sec) ? `#settings/${sec}` : '#settings';
      if (location.hash !== nextHash) history.replaceState(null, '', nextHash);
    } else {
      const nextHash = `#${tabKey}`;
      if (location.hash !== nextHash) history.replaceState(null, '', nextHash);
    }
  } catch (_) {}
  if (tabKey === 'qwen' && prevTab !== 'qwen') {
    if (!skipCatalogRefresh) {
      const shouldReloadSettings = !skipSettingsReload && (prevTab === 'settings' || state.settingsResetPending);
      if (state.settingsResetPending && !skipSettingsReload) setState({ settingsResetPending: false });
      flushPromise
        .catch(() => {})
        .then(() => refreshEditCatalogs({ reloadSettings: shouldReloadSettings }));
    }
    requestAnimationFrame(() => syncObservedOverflow());
  } else if (tabKey === 'settings') {
    const curHash = (location.hash || '').replace(/^#/, '');
    const sec = curHash.startsWith('settings/') ? curHash.split('/')[1] : '';
    if (sec && SETTINGS_SECTIONS.includes(sec)) {
      switchSettingsSection(sec, { updateHash: false });
    }
    loadSettingsData();
  } else if (tabKey === 'studio') {
    loadStudioData();
    syncStudioSubtabSlider();
  } else if (tabKey === 'library') {
    loadLibraryData();
  }
  refreshOnboardingBannerVisibility();
}

let guidePrevFocus = null;

function openGuideModal() {
  const modal = document.getElementById('guide-modal');
  if (!modal) return;
  const wasOpen = Boolean(state.guideOpen);
  guidePrevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  modal.removeAttribute('aria-hidden');
  modal.classList.add('is-open');
  setState({ guideOpen: true });
  if (!wasOpen) lockPageScroll();
  modal.querySelector('[data-action="close-guide"]')?.focus?.({ preventScroll: true });
}

function closeGuideModal() {
  const modal = document.getElementById('guide-modal');
  if (!modal) return;
  const wasOpen = Boolean(state.guideOpen);
  modal.classList.remove('is-open');
  modal.setAttribute('aria-hidden', 'true');
  setState({ guideOpen: false });
  if (wasOpen) unlockPageScroll();
  if (guidePrevFocus?.isConnected) {
    guidePrevFocus.focus?.({ preventScroll: true });
  }
  guidePrevFocus = null;
}

function switchGuideTab(tabName) {
  const prev = state.guideTab;
  const tabs = ['workflow', 'recipes', 'shortcuts'];
  for (const name of tabs) {
    const btn = document.getElementById(`guide-tab-${name}`);
    const sec = document.getElementById(`guide-sec-${name}`);
    const active = name === tabName;
    if (sec) {
      sec.style.display = active ? (name === 'workflow' ? 'block' : 'grid') : 'none';
      if (active && prev !== tabName) {
        sec.classList.remove('studio-anim-in');
        void sec.offsetWidth;
        sec.classList.add('studio-anim-in');
      }
    }
    if (btn) {
      btn.classList.toggle('active', active);
    }
  }
  setState({ guideTab: tabName });
}

function runSafeAction(promiseOrVal) {
  Promise.resolve(promiseOrVal).catch((err) => {
    console.error('[Action error]', err);
    showToast(`Action failed: ${err?.message || err}`, 'err', 3500);
  });
}

function bindDelegatedActions() {
  document.addEventListener(
    'click',
    (ev) => {
      if (
        state.queueExpanded &&
        !ev.target.closest('#qv3-stack-wrapper') &&
        !ev.target.closest('#hdr-queue-btn') &&
        !ev.target.closest('#fs-confirm-modal')
      ) {
        setQueueExpanded(false);
      }
    },
    true,
  );

  document.addEventListener('click', (ev) => {
    const actionEl = ev.target.closest('[data-action]');
    if (!actionEl) {
      if (!ev.target.closest('.custom-select')) {
        closeAllDropdowns();
      }
      if (!ev.target.closest('#output-dock')) {
        closeOutputPopover();
      }
      return;
    }

    const action = actionEl.dataset.action;
    if (action !== 'toggle-dropdown' && !ev.target.closest('.custom-select')) {
      closeAllDropdowns();
    }
    if (!ev.target.closest('#output-dock')) {
      closeOutputPopover();
    }
    switch (action) {
      case 'switch-tab':
        switchTab(actionEl.dataset.tab);
        break;
      case 'onboarding-goto-setup':
        switchTab('settings');
        switchSettingsSection('services');
        break;
      case 'onboarding-goto-models':
        switchTab('settings');
        switchSettingsSection('models');
        break;
      case 'onboarding-goto-services':
        switchTab('settings');
        switchSettingsSection('services');
        break;
      case 'onboarding-dismiss':
        dismissOnboardingBanner();
        break;
      case 'welcome-open':
      case 'tour-open':
        closeGuideModal();
        // fall through
      case 'welcome-close':
      case 'welcome-back':
      case 'welcome-folder':
      case 'welcome-models':
      case 'welcome-browse':
      case 'welcome-apply':
      case 'tour-next':
      case 'tour-back':
        runSafeAction(handleSettingsAction(action, actionEl, ev));
        return;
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
      case 'guide-goto-settings':
        closeGuideModal();
        switchTab('settings');
        switchSettingsSection('services');
        break;
      case 'guide-goto-performance':
        closeGuideModal();
        switchTab('settings');
        switchSettingsSection('performance');
        break;
      case 'guide-goto-models':
        closeGuideModal();
        switchTab('settings');
        switchSettingsSection('models');
        break;
      case 'toggle-section':
        if (actionEl.getAttribute('aria-disabled') === 'true') break;
        toggleSection(actionEl.dataset.target, actionEl);
        break;
      case 'toggle-dropdown':
        if (actionEl.disabled || actionEl.getAttribute('aria-disabled') === 'true') break;
        ev.stopPropagation();
        toggleDropdown(actionEl.dataset.menu);
        break;
      case 'reload-page':
        window.location.reload();
        break;

      // Queue Pill & Drawer
      case 'queue-toggle':
        closeTransferPopover();
        closeStatusPopover();
        runSafeAction(handleQueueAction(action, actionEl, ev));
        break;
      case 'queue-expand':
      case 'queue-collapse':
      case 'queue-pause':
      case 'queue-stop-current':
      case 'queue-stop-all':
      case 'queue-move':
      case 'queue-cancel':
      case 'queue-dismiss-error':
      case 'queue-load-job':
        runSafeAction(handleQueueAction(action, actionEl, ev));
        break;

      // Qwen Edit tab
      case 'edit-clear-prompt':
      case 'edit-clear-final-prompt':
      case 'edit-enable-auto-enhance':
      case 'edit-enhance-final-en':
      case 'edit-toggle-observed':
      case 'edit-clear-workspace':
      case 'edit-toggle-canvas':
      case 'edit-insert-ref':
      case 'edit-toggle-pill':
      case 'edit-reset-pills':
      case 'edit-goto-pills':
      case 'edit-reset-sliders':
      case 'edit-goto-sliders':
      case 'edit-load-demo-pack':
      case 'edit-select-opt':
      case 'edit-apply-guardrail':
      case 'ref-upload':
      case 'ref-clear':
      case 'ref-paste':
      case 'edit-enhance':
      case 'edit-generate':
      case 'edit-output-toggle':
      case 'edit-aspect-ratio':
      case 'edit-aspect-swap':
      case 'edit-batch-count':
      case 'edit-result-to-canvas':
      case 'edit-result-compare':
      case 'edit-result-copy-img':
      case 'edit-result-reveal':
      case 'edit-result-clear':
      case 'edit-result-view':
      case 'edit-copy-seed':
      case 'edit-reuse-seed':
      case 'edit-random-seed':
      case 'edit-copy-last-prompt':
      case 'edit-last-prompt-to-final':
        runSafeAction(handleEditAction(action, actionEl, ev));
        break;

      // Settings tab
      case 'settings-nav':
      case 'settings-jump':
      case 'models-filter':
      case 'svc-action':
      case 'svc-toggle':
      case 'free-vram':
      case 'open-folder':
      case 'browse-dir':
      case 'config-save':
      case 'config-discard':
      case 'select-retention':
      case 'select-format':
      case 'select-vram-profile':
      case 'save-custom-extra-args':
      case 'perf-restart-engines':
      case 'preflight-toggle':
      case 'preflight-run':
      case 'preflight-dismiss-item':
      case 'preflight-restore-item':
      case 'copy-diagnostics':
      case 'reset-ui-defaults':
      case 'orphans-scan':
      case 'orphans-import':
      case 'models-refresh':
      case 'model-select-local':
      case 'model-download':
      case 'model-download-pack':
      case 'model-download-pause':
      case 'model-download-cancel':
      case 'model-partial-discard':
      case 'model-download-resume':
      case 'model-downloads-toggle':
      case 'model-downloads-show':
      case 'model-downloads-clear':
      case 'model-toggle-catalog':
      case 'model-download-sam':
      case 'model-select-sam':
      case 'model-delete-sam':
      case 'model-delete-local':
      case 'env-install-comfy':
      case 'env-install-llm':
      case 'env-cancel-install':
      case 'env-browse-comfy':
      case 'env-browse-llm':
      case 'setup-install-llm-bundle':
      case 'setup-base':
      case 'status-toggle':
      case 'transfer-toggle':
      case 'models-view':
      case 'model-add-toggle':
      case 'model-add-open':
      case 'model-open-in-edit':
      case 'model-add-mode':
      case 'model-import-mode':
      case 'model-custom-download':
      case 'model-import-browse':
      case 'model-import-submit':
        runSafeAction(handleSettingsAction(action, actionEl, ev));
        break;

      // Studio tab
      case 'studio-subtab':
      case 'pill-sort':
      case 'pill-cat-filter':
      case 'pill-select-row':
      case 'pill-toggle-vis':
      case 'pill-new':
      case 'pill-reset':
      case 'pill-save':
      case 'pill-delete-one':
      case 'pill-autocomplete':
      case 'pill-toggle-lock':
      case 'pills-bulk-vis':
      case 'pills-bulk-del':
      case 'slider-sort':
      case 'slider-select-row':
      case 'slider-toggle-vis':
      case 'slider-new':
      case 'slider-reset':
      case 'slider-save':
      case 'slider-delete-one':
      case 'slider-autocomplete':
      case 'slider-toggle-lock':
      case 'slider-toggle-drift':
      case 'sliders-bulk-vis':
      case 'sliders-bulk-del':
      case 'pack-copy':
      case 'pack-download':
      case 'pack-load-demo':
      case 'pack-import-mode':
      case 'pack-import-clear':
      case 'pack-import-apply':
        runSafeAction(handleStudioAction(action, actionEl, ev));
        break;

      // Library tab
      case 'lib-refresh':
      case 'lib-density':
      case 'lib-view-mode':
      case 'lib-fit-mode':
      case 'lib-toggle-hud':
      case 'lib-filter-all':
      case 'lib-filter-fav':
      case 'lib-filter-model':
      case 'lib-filter-lora':
      case 'lib-reset-filters':
      case 'lib-card-fav':
      case 'lib-card-click':
      case 'lib-toggle-select':
      case 'lib-select-all':
      case 'lib-select-invert':
      case 'lib-batch-bookmark':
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
      case 'lib-jump-gen':
      case 'lib-copy-seed':
      case 'lib-prompt-mode':
      case 'lib-copy-prompt':
      case 'lib-send-ref':
      case 'lib-send-out':
      case 'lib-send-mask':
      case 'lib-send-prompt':
      case 'lib-send-ref2':
      case 'lib-download':
      case 'lib-load-editor':
      case 'lib-regenerate':
      case 'lib-copy-img':
      case 'lib-reveal':
        runSafeAction(handleLibraryAction(action, actionEl, ev));
        break;

      // Viewer / Lightbox
      case 'viewer-close':
      case 'viewer-backdrop':
      case 'viewer-mode':
      case 'viewer-stage':
      case 'viewer-cmp-source':
      case 'viewer-pair-swap':
      case 'viewer-fav':
      case 'viewer-copy-img':
      case 'viewer-load-editor':
      case 'viewer-delete':
      case 'viewer-diff-toggle':
      case 'viewer-zoom-in':
      case 'viewer-zoom-out':
      case 'viewer-zoom-reset':
      case 'viewer-prev':
      case 'viewer-next':
        runSafeAction(handleViewerAction(action, actionEl, ev));
        break;

      // Mask Canvas Editor
      case 'mc-open':
      case 'mc-paste':
      case 'mc-tool':
      case 'mc-wand-mode':
      case 'mc-wand-op':
      case 'mc-wand-level':
      case 'mc-wand-edge':
      case 'mc-wand-edge-reset':
      case 'mc-wand-apply':
      case 'mc-wand-cancel':
      case 'mc-grow':
      case 'mc-shrink':
      case 'mc-invert':
      case 'mc-clear':
      case 'mc-undo':
      case 'mc-redo':
      case 'mc-zoom-one':
      case 'mc-zoom-fit':
      case 'mc-zoom-in':
      case 'mc-zoom-out':
      case 'mc-fullscreen':
        runSafeAction(handleCanvasAction(action, actionEl, ev));
        break;

      case 'theme-surface':
      case 'theme-accent':
      case 'theme-header':
      case 'theme-reset':
        handleThemeAction(action, actionEl, ev);
        break;

      default:
        break;
    }
  });

  document.addEventListener('keydown', (ev) => {
    if (document.getElementById('setup-dialog')?.open) return;
    // 1. Highest priority: Reusable Confirm Modal
    if (isConfirmModalOpen()) {
      handleConfirmModalKey(ev);
      return;
    }

    // 2. Library Delete Confirmation Modal
    if (isDeleteModalOpen()) {
      handleLibraryKey(ev);
      return;
    }

    // 3. Guide / Help Modal
    if (state.guideOpen) {
      if (ev.key === 'Escape' || ev.key === '?') {
        ev.preventDefault();
        closeGuideModal();
        return;
      }
      const gModal = document.getElementById('guide-modal');
      if (ev.key === 'Tab' && gModal) {
        trapModalTabKey(ev, gModal);
        return;
      }
      if ((ev.key === 'Enter' || ev.key === ' ') && gModal && !gModal.contains(document.activeElement)) {
        ev.preventDefault();
      }
      return;
    }

    // 4. Fullscreen Lightbox / Compare Viewer (isolate all background keys)
    if (isViewerOpen()) {
      handleViewerKey(ev);
      return;
    }

    // 5. Native / CSS Canvas Fullscreen
    if (isCanvasFullscreen()) {
      if (ev.key === '?') {
        ev.preventDefault();
        return;
      }
      handleCanvasKey(ev);
      return;
    }

    const tag = (ev.target?.tagName || '').toLowerCase();
    const type = (ev.target?.type || '').toLowerCase();
    const inTextInput =
      (tag === 'input' && type !== 'range' && type !== 'checkbox' && type !== 'button' && type !== 'color' && type !== 'radio') ||
      tag === 'textarea' ||
      ev.target?.isContentEditable;

    // Keyboard activation (Enter / Space) for role="button" elements with data-action
    if (!inTextInput && (ev.key === 'Enter' || ev.key === ' ')) {
      const roleBtn = ev.target?.closest?.('[role="button"][data-action]');
      if (roleBtn && ev.target === roleBtn) {
        ev.preventDefault();
        roleBtn.click();
        return;
      }
    }

    if (ev.key === 'Escape') {
      closeAllDropdowns();
      if (isOutputPopoverOpen()) {
        closeOutputPopover();
        return;
      }
      if (isStatusPopoverOpen()) {
        closeStatusPopover();
        return;
      }
      if (isTransferPopoverOpen()) {
        closeTransferPopover();
        return;
      }
      if (state.queueExpanded) {
        setQueueExpanded(false);
      } else if (state.activeTab === 'qwen' && handleCanvasKey(ev)) {
        return;
      } else if (state.activeTab === 'library') {
        handleLibraryKey(ev);
      }
      return;
    }

    if (!inTextInput && ev.key === '?') {
      ev.preventDefault();
      openGuideModal();
      return;
    }

    if (state.activeTab === 'qwen') {
      if (handleEditKey(ev)) return;
      if (handleCanvasKey(ev)) return;
    }

    if (!inTextInput && state.activeTab === 'library') {
      handleLibraryKey(ev);
    }
  });

  window.addEventListener('resize', () => {
    const activeBtn = document.getElementById(TAB_PAGES[state.activeTab]?.btnId);
    if (activeBtn) updateTabSlider(activeBtn);
    if (state.activeTab === 'studio') syncStudioSubtabSlider();
  });

  document.fonts?.ready?.then(() => {
    const activeBtn = document.getElementById(TAB_PAGES[state.activeTab]?.btnId);
    if (activeBtn) updateTabSlider(activeBtn);
  });
}

const SESSION_BUILD_KEY = 'fs_session_build_id';

async function syncSessionAndRestore() {
  let serverBuildId = null;
  try {
    const health = await apiFetch('/api/health');
    if (health?.build_id) serverBuildId = String(health.build_id);
    if (health?.dev_tools === true) {
      import('./dev_panel.js')
        .then((m) => m.initDevPanel?.())
        .catch((err) => console.warn('[dev_panel]', err));
    }
  } catch {
    /* backend unreachable — keep existing local session */
  }

  let prevBuildId = null;
  try {
    prevBuildId = localStorage.getItem(SESSION_BUILD_KEY);
  } catch {
    /* ignore storage errors */
  }

  const isNewServerSession = Boolean(serverBuildId && prevBuildId !== serverBuildId);
  if (serverBuildId) {
    try {
      localStorage.setItem(SESSION_BUILD_KEY, serverBuildId);
    } catch {
      /* ignore */
    }
  }

  if (isNewServerSession) {
    const hasCanvas = getCanvasState().hasImage;
    const pVal = (document.getElementById('prompt-input')?.value || '').trim();
    const fVal = (document.getElementById('final-prompt')?.value || '').trim();
    if (!hasCanvas && !pVal && !fVal) {
      await sessionIdbClearAll();
    }
    return;
  }

  await Promise.all([restoreCanvasSession(), restoreEditSession()]);
}

function init() {
  registerEditNavCallbacks({
    onSwitchTab: switchTab,
    onStudioSubtab: switchStudioSubtab,
  });
  registerSettingsNavCallbacks({
    onEditor: () => switchTab("qwen"),
    onOpenModelInEdit: (modelId) => {
      switchTab('qwen', { skipSettingsReload: true, skipCatalogRefresh: true });
      openModelInEditor(modelId);
    },
    onRefreshEditorModels: refreshEditCatalogs,
    onNavigateSettings: (sec) => {
      switchTab('settings');
      switchSettingsSection(sec || 'services');
    },
  });
  initTheme();
  initTooltips();
  bindDelegatedActions();
  initSettings();
  initStudio();
  initLibrary();
  initViewer();
  initCanvas({ autoRestore: false });
  initEdit({ autoRestore: false });
  initQueue((q) => {
    onEditQueueState(q);
    renderHeaderBusyDots();
  });
  syncSessionAndRestore().catch((err) => console.warn('[session sync]', err));

  const rawHash = (location.hash || '').replace(/^#/, '').trim();
  setInitialUrlHadHash(Boolean(rawHash));
  const hashTab = rawHash.split('/')[0];
  const initialTab = TAB_PAGES[hashTab] ? hashTab : 'qwen';
  switchTab(initialTab, { animate: false });
  if (initialTab !== 'settings') {
    loadPreflight({ autoExpandOnIssue: false }).catch(() => {});
  }

  connectSSE({
    onHello: (info) => {
      if (info?.reconnected) {
        onSettingsSseReconnected();
        onEditSseReconnected();
        if (state.activeTab === 'library') {
          loadLibraryData({ background: true });
        }
      }
    },
    onQueueState: (q) => {
      markQueueLiveUpdate();
      renderQueue(q);
      onEditQueueState(q);
      renderHeaderBusyDots();
    },
    onJobDone: (ev) => {
      onEditJobDone(ev);
      if (state.activeTab === 'library') {
        loadLibraryData({ background: true });
      }
    },
    onJobError: (ev) => {
      onEditJobError(ev);
    },
    onJobPreview: (ev) => {
      onEditJobPreview(ev);
    },
    onSystemStats: renderSystemStats,
    onModelDownload: onModelDownloadEvent,
    onEnvInstall: onEnvInstallEvent,
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init);
} else {
  init();
}
