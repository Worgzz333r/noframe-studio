// NoFrame Studio — Official Website (v0.2 Beta)
// Supports Graphite (dark) and Paper (warm light) surfaces, EN/UK languages,
// Hero before/after comparison, 4-tab Workspace tour, multi-model Gallery with
// verbatim prompts & exact parameters, and interactive GPU/VRAM profile calculator.

const htmlEl = document.documentElement;
const themeMeta = document.querySelector('meta[name="theme-color"]');
const langSwitch = document.querySelector('.lang-switch');
const surfaceSwitch = document.querySelector('.surface-switch');
const comparison = document.querySelector('.comparison');
const beforeImg = document.querySelector('#before');
const afterImg = document.querySelector('#after');
const rangeInput = comparison.querySelector('input');
const examples = document.querySelector('.examples');
const sceneLive = document.querySelector('#scene');
const demoModelLabel = document.querySelector('#demo-model');
const demoTaskLabel = document.querySelector('#demo-task');
const menuBtn = document.querySelector('.menu');
const nav = document.querySelector('#nav');
const screenButton = document.querySelector('.screen');
const screenshot = screenButton.querySelector('img');
const screenLabel = document.querySelector('#screen-label');
const previewDialog = document.querySelector('#screenshot');

const assetBase = htmlEl.dataset.assetBase || '';
const defaultLang = htmlEl.dataset.defaultLang || 'en';
let currentLang = defaultLang === 'uk' ? 'uk' : 'en';

const ASSET_VER = '16';
const SURFACE_KEY = 'nf-site-surface';
let currentSurface = htmlEl.dataset.surface === 'paper' ? 'paper' : 'graphite';
let requestedScreenToken = 0;

function screenUrl(screenKey, surface = currentSurface) {
  const suffix = surface === 'paper' ? '-paper' : '';
  return assetBase + 'assets/' + screenKey + suffix + '.webp?v=' + ASSET_VER;
}

async function swapScreenshot(screenKey, altText) {
  const token = ++requestedScreenToken;
  const nextSrc = screenUrl(screenKey);
  if (screenshot.getAttribute('src') === nextSrc) {
    if (altText) screenshot.alt = altText;
    return;
  }
  const preloader = new Image();
  preloader.src = nextSrc;
  try {
    await preloader.decode();
  } catch { /* fallback to direct assignment */ }
  if (token !== requestedScreenToken) return;
  screenshot.classList.add('is-swapping');
  await new Promise(resolve => setTimeout(resolve, 110));
  if (token !== requestedScreenToken) return;
  screenshot.src = nextSrc;
  if (altText) screenshot.alt = altText;
  screenshot.classList.remove('is-swapping');
}

function applySurface(surface) {
  const s = surface === 'paper' ? 'paper' : 'graphite';
  currentSurface = s;
  htmlEl.dataset.surface = s;
  htmlEl.dataset.theme = s === 'paper' ? 'light' : 'dark';
  if (themeMeta) {
    themeMeta.setAttribute('content', s === 'paper' ? '#f4f1ea' : '#0f1014');
  }
  if (surfaceSwitch) {
    surfaceSwitch.querySelectorAll('button[data-surface]').forEach(btn => {
      btn.setAttribute('aria-pressed', String(btn.dataset.surface === s));
    });
  }
  const activeScreenBtn = document.querySelector('.choices [aria-pressed="true"]');
  if (activeScreenBtn && activeScreenBtn.dataset.screen) {
    swapScreenshot(activeScreenBtn.dataset.screen);
  }
  try {
    localStorage.setItem(SURFACE_KEY, s);
  } catch { /* ignore storage errors */ }
}

if (surfaceSwitch) {
  surfaceSwitch.addEventListener('click', event => {
    const btn = event.target.closest('button[data-surface]');
    if (!btn) return;
    applySurface(btn.dataset.surface);
  });
}

// Initialize button pressed state to match <head> pre-paint theme
applySurface(htmlEl.dataset.surface || 'graphite');

const heroScenes = {
  cliff: {
    model: 'Qwen Image 2.1',
    task: { en: 'Sunset & Atmosphere Edit', uk: 'Захід сонця та атмосфера' },
    desc: {
      en: 'A misty overcast brutalist pavilion on basalt cliffs transforms into a fiery golden sunset with warm architectural interior lighting.',
      uk: 'Похмурий бруталістичний павільйон на базальтовій скелі перетворюється на вогняний золотий захід сонця з теплим світлом усередині.'
    }
  },
  bust: {
    model: 'Qwen Image 2.1 · SAM 2.1',
    task: { en: 'Masked Material Swap', uk: 'Маскована заміна матеріалу' },
    desc: {
      en: 'A masked Qwen 2.1 edit turns the white marble bust into luminous translucent emerald-and-amber blown glass while keeping the concrete plinth and wall untouched.',
      uk: 'Масковане редагування Qwen 2.1 перетворює білий мармуровий бюст на прозоре смарагдово-бурштинове скло зі збереженням постаменту та стіни.'
    }
  },
  room: {
    model: 'FLUX.2 Klein 4B',
    task: { en: 'Interior Style Redesign', uk: 'Редизайн інтер’єру' },
    desc: {
      en: 'A bright Scandinavian living room transforms into a dark moody Japandi lounge with charcoal microcement, smoked oak, and espresso bouclé while preserving the exact room layout and windows.',
      uk: 'Світла скандинавська вітальня перетворюється на темний Japandi-лаунж із графітовим мікроцементом, копченим дубом і темним диваном зі збереженням планування та вікон.'
    }
  }
};

function updateDemoCaption() {
  const selected = examples.querySelector('[aria-pressed="true"]');
  if (!selected) return;
  const info = heroScenes[selected.dataset.scene];
  if (!info) return;
  if (demoModelLabel) demoModelLabel.textContent = info.model;
  if (demoTaskLabel) demoTaskLabel.textContent = info.task[currentLang];
  if (sceneLive) sceneLive.textContent = info.desc[currentLang];
}

const translations = [...document.querySelectorAll('[data-uk]')].map(element => ({
  element, en: element.dataset.en || element.textContent, uk: element.dataset.uk
}));
const labels = [...document.querySelectorAll('[data-label]')].map(element => ({
  element, en: element.dataset.labelEn || element.getAttribute('aria-label'), uk: element.dataset.label
}));
const englishTitle = htmlEl.dataset.titleEn || document.title;
const metaDescription = document.querySelector('meta[name="description"]');
const englishDescription = metaDescription.dataset.en || metaDescription.content;

function local(en, uk) {
  return currentLang === 'uk' ? uk : en;
}

function changeLanguage(lang) {
  currentLang = lang;
  htmlEl.lang = lang;
  if (langSwitch) {
    for (const link of langSwitch.querySelectorAll('a[data-lang]')) {
      if (link.dataset.lang === lang) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
  }
  document.title = lang === 'uk' ? 'NoFrame Studio — Генерація та редагування зображень на ПК' : englishTitle;
  for (const item of translations) item.element.textContent = item[lang];
  for (const item of labels) item.element.setAttribute('aria-label', item[lang]);
  metaDescription.content = local(
    englishDescription,
    'Локальна ШІ-студія для генерації та редагування зображень на Windows. Qwen Image 2.1, FLUX.2 Klein 4B, Z-Image-Turbo, SAM 2.1 на CPU та Qwen3-VL.'
  );
  if (shaStatus) shaStatus.textContent = '';
  showProfile();
  renderGpuDetectMessage();
  renderGallery();
  updateDemoCaption();
  updateWorkspaceCaption();
}

if (langSwitch) {
  langSwitch.addEventListener('click', event => {
    const link = event.target.closest('a[data-lang]');
    if (!link) return;
    const targetLang = link.dataset.lang;
    if (targetLang === currentLang) {
      event.preventDefault();
      return;
    }
    const isHttp = location.protocol === 'http:' || location.protocol === 'https:';
    if (isHttp) return;
    event.preventDefault();
    changeLanguage(targetLang);
  });
}

function updateSplit() {
  comparison.style.setProperty('--split', rangeInput.value + '%');
  const leftWidth = comparison.clientWidth * rangeInput.valueAsNumber / 100;
  comparison.querySelector('.left').hidden = leftWidth < 96;
  comparison.querySelector('.right').hidden = comparison.clientWidth - leftWidth < (comparison.clientWidth < 500 ? 116 : 142);
}

rangeInput.addEventListener('input', updateSplit);
new ResizeObserver(updateSplit).observe(comparison);

let requestedScene;
examples.addEventListener('click', async event => {
  const button = event.target.closest('button[data-scene]');
  if (!button) return;
  const name = button.dataset.scene;
  requestedScene = name;
  const origSrc = assetBase + 'assets/showcase/hero-' + name + '-orig.webp?v=' + ASSET_VER;
  const editSrc = assetBase + 'assets/showcase/hero-' + name + '-edit.webp?v=' + ASSET_VER;
  const origImg = new Image();
  const editImg = new Image();
  origImg.src = origSrc;
  editImg.src = editSrc;
  try {
    await Promise.all([origImg.decode(), editImg.decode()]);
  } catch {
    if (requestedScene !== name) return;
    if (sceneLive) sceneLive.textContent = local('Could not load this example.', 'Не вдалося відкрити приклад.');
    return;
  }
  if (requestedScene !== name) return;
  comparison.classList.add('is-swapping');
  await new Promise(resolve => setTimeout(resolve, 90));
  if (requestedScene !== name) return;
  beforeImg.src = origSrc;
  afterImg.src = editSrc;
  comparison.classList.remove('is-swapping');
  for (const item of examples.children) item.setAttribute('aria-pressed', String(item === button));
  rangeInput.value = name === 'cliff' ? rangeInput.defaultValue : 50;
  updateSplit();
  updateDemoCaption();
});

function showMenu(open) {
  menuBtn.setAttribute('aria-expanded', String(open));
  nav.classList.toggle('open', open);
}
document.addEventListener('click', event => {
  showMenu(menuBtn.contains(event.target) && !nav.classList.contains('open'));
});
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape') return;
  if (nav.classList.contains('open')) menuBtn.focus();
  showMenu(false);
});

// ==================== WORKSPACE 4-TAB TOUR ====================
const choices = document.querySelector('.choices');
const workspaceMeta = {
  'screen-edit': { en: 'Edit tab · Live SAM 2.1 mask · 1920×1080', uk: 'Вкладка Edit · Жива маска SAM 2.1 · 1920×1080' },
  'screen-library': { en: 'Library tab · Zen 44/56 · 1920×1080', uk: 'Вкладка Library · Zen 44/56 · 1920×1080' },
  'screen-models': { en: 'Settings → Models & Downloads · 1920×1080', uk: 'Settings → Models & Downloads · 1920×1080' },
  'screen-studio': { en: 'Prompt Studio · Experimental · 1920×1080', uk: 'Prompt Studio · Експериментально · 1920×1080' },
  'screen-settings': { en: 'Settings → Appearance & Themes · 1920×1080', uk: 'Settings → Зовнішній вигляд і теми · 1920×1080' }
};

function updateWorkspaceCaption() {
  const active = choices.querySelector('[aria-pressed="true"]');
  if (!active || !screenLabel) return;
  const info = workspaceMeta[active.dataset.screen];
  if (info) screenLabel.textContent = info[currentLang];
}

choices.addEventListener('click', event => {
  const button = event.target.closest('button[data-screen]');
  if (!button) return;
  for (const item of choices.children) item.setAttribute('aria-pressed', String(item === button));
  swapScreenshot(button.dataset.screen, 'NoFrame Studio — ' + button.querySelector('strong').textContent);
  updateWorkspaceCaption();
});

screenButton.addEventListener('click', () => {
  const full = previewDialog.querySelector('img');
  full.src = screenshot.src;
  full.alt = screenshot.alt;
  previewDialog.showModal();
});

// ==================== GALLERY (100% REAL LOCAL RUNS) ====================
const artworks = [
  {
    en: 'Kyoto coffee shop', uk: 'Кав’ярня в Кіото',
    model: 'Z-Image-Turbo INT8', modelShort: 'Z-Image-Turbo',
    size: '1376×768', aspect: '16:9', steps: 8, cfg: 1.0, denoise: 1.0, seed: 630101,
    image: 'showcase/gal-zimg-cafe',
    prompt: "Atmospheric twilight street photograph of a quiet Kyoto-inspired coffee shop storefront with a clean illuminated wooden sign reading 'NOFRAME COFFEE', warm interior glow reflecting on rain-slicked cobblestones, moody cinematic color grading."
  },
  {
    en: 'Obsidian monolith', uk: 'Обсидіановий моноліт',
    model: 'Qwen Image 2.1 Uncensored', modelShort: 'Qwen 2.1',
    size: '896×1184', aspect: '3:4', steps: 25, cfg: 1.0, denoise: 1.0, seed: 410801,
    image: 'showcase/gal-qwen-monolith',
    prompt: 'Minimalist sci-fi editorial photograph of a towering matte-black obsidian monolith rising from a mirror-still shallow volcanic salt flat at blue hour twilight, a razor-thin vertical seam of warm amber light glowing along its edge, low mist drifting across the reflection, monumental scale, clean medium-format digital photography.'
  },
  {
    en: 'Chrome sphere atrium', uk: 'Хромова сфера в атріумі',
    model: 'Qwen Image 2.1 Uncensored', modelShort: 'Qwen 2.1',
    size: '1568×672', aspect: '21:9', steps: 25, cfg: 1.0, denoise: 1.0, seed: 410922,
    image: 'showcase/gal-qwen-atrium-edit', source: 'showcase/gal-qwen-atrium-orig',
    prompt: 'Place a monumental hovering mirror-polished liquid chrome sphere suspended above the center of the reflecting pool, casting crisp realistic reflections of the concrete walls and skylight across its curved metallic surface and shimmering ripples on the water below. Keep the exact concrete atrium architecture, skylight beams, walls, and camera angle unchanged.'
  },
  {
    en: 'NOFRAME 02 poster', uk: 'Постер NOFRAME 02',
    model: 'Z-Image-Turbo INT8', modelShort: 'Z-Image-Turbo',
    size: '768×1376', aspect: '9:16', steps: 8, cfg: 1.0, denoise: 1.0, seed: 630501,
    image: 'showcase/gal-zimg-poster',
    prompt: "Cinematic modern exhibition poster design in deep midnight indigo and warm molten amber. Centerpiece is a luminous glowing amber light portal framing a translucent frosted glass monolith in soft atmospheric mist. Bold clean Swiss sans-serif typography at the top reading 'NOFRAME' and crisp '02' in the top right corner, subtle fine print grain, dramatic volumetric light, gallery graphic design aesthetic."
  },
  {
    en: 'Cliffside sunset', uk: 'Павільйон на скелі',
    model: 'Qwen Image 2.1 Uncensored', modelShort: 'Qwen 2.1',
    size: '1168×880', aspect: '4:3', steps: 25, cfg: 1.0, denoise: 1.0, seed: 410702,
    image: 'showcase/hero-cliff-edit', source: 'showcase/hero-cliff-orig',
    prompt: 'Transform the cool overcast morning into a dramatic fiery golden sunset. Paint the sky with rich amber, deep orange, and violet clouds, cast warm golden sunset light across the basalt cliffs and shimmering ocean surface, and illuminate the pavilion interior with warm architectural amber lighting. Keep the exact brutalist concrete pavilion architecture, cliff silhouette, horizon, and camera angle unchanged.'
  },
  {
    en: 'Emerald glass bust', uk: 'Смарагдова скульптура',
    model: 'Qwen Image 2.1 Uncensored · SAM 2.1', modelShort: 'Qwen 2.1',
    size: '1184×896', aspect: '4:3', steps: 25, cfg: 1.0, denoise: 1.0, seed: 410751,
    image: 'showcase/hero-bust-edit', source: 'showcase/hero-bust-orig',
    prompt: 'Transform the white marble bust sculpture into luminous translucent deep emerald-green and warm amber blown glass with internal light refraction, polished glassy highlights, and sculpted translucent depth. Keep the exact silhouette, facial proportions, dark concrete plinth, shadows, and matte charcoal gallery wall completely unchanged.'
  },
  {
    en: 'Luminous glass lotus', uk: 'Сяючий лотос',
    model: 'FLUX.2 Klein 4B NVFP4', modelShort: 'FLUX.2 Klein',
    size: '1024×1024', aspect: '1:1', steps: 4, cfg: 1.0, denoise: 1.0, seed: 520981,
    image: 'showcase/gal-flux-lotus',
    prompt: 'Fine art editorial photograph of a single complete blooming translucent lotus flower floating on mirror-still black water, viewed from a clear three-quarter overhead angle showing every delicate glass-like petal, glowing softly from within with warm golden amber bioluminescence, crisp water ripples and dark reflections, dramatic moody studio lighting.'
  },
  {
    en: 'Golden jellyfish', uk: 'Золоті медузи',
    model: 'Z-Image-Turbo INT8', modelShort: 'Z-Image-Turbo',
    size: '1024×1024', aspect: '1:1', steps: 8, cfg: 1.0, denoise: 1.0, seed: 630301,
    image: 'showcase/gal-zimg-jellyfish',
    prompt: 'Underwater macro photograph of two luminous golden jellyfish drifting in deep midnight-blue ocean water, delicate glowing tentacles, subtle caustic light rays from above.'
  },
  {
    en: 'Anime Kyoto café', uk: 'Кав’ярня в стилі аніме',
    model: 'FLUX.2 Klein 4B NVFP4', modelShort: 'FLUX.2 Klein',
    size: '1376×768', aspect: '16:9', steps: 4, cfg: 1.0, denoise: 1.0, seed: 520951,
    image: 'showcase/gal-flux-cafe-anime', source: 'showcase/gal-zimg-cafe',
    prompt: "Transform this photograph into a richly detailed hand-painted Japanese anime background illustration in the style of Makoto Shinkai. Keep the exact Kyoto coffee shop storefront, illuminated wooden sign reading 'NOFRAME COFFEE', warm golden interior glow, rain-slicked cobblestones, and street perspective, rendered with luminous painterly brushwork, crisp ink linework, and glowing twilight reflections."
  },
  {
    en: 'Basalt sea stacks', uk: 'Базальтові скелі',
    model: 'Qwen Image 2.1 Uncensored', modelShort: 'Qwen 2.1',
    size: '1376×768', aspect: '16:9', steps: 25, cfg: 1.0, denoise: 1.0, seed: 410401,
    image: 'showcase/gal-qwen-coast',
    prompt: 'Wide cinematic landscape photograph of basalt sea stacks rising from misty North Atlantic waves at sunrise, pale peach and slate-blue sky, wet black volcanic sand foreground, dramatic natural light, medium format film.'
  },
  {
    en: 'Amber crystal glass', uk: 'Кришталь і бурштин',
    model: 'Qwen Image 2.1 Uncensored', modelShort: 'Qwen 2.1',
    size: '1024×1024', aspect: '1:1', steps: 25, cfg: 1.0, denoise: 1.0, seed: 410951,
    image: 'showcase/gal-qwen-crystal',
    prompt: 'Ultra-sharp luxury studio product macro photograph of a heavy faceted crystal rocks glass holding glowing amber whiskey and a single clear hand-carved ice cube on wet matte black volcanic slate, intense prismatic golden caustic light rays refracting across the dark stone surface, crisp condensation droplets, clean medium-format digital optics.'
  },
  {
    en: 'Japandi room redesign', uk: 'Редизайн у стилі Japandi',
    model: 'FLUX.2 Klein 4B NVFP4', modelShort: 'FLUX.2 Klein',
    size: '1184×896', aspect: '4:3', steps: 4, cfg: 1.0, denoise: 1.0, seed: 520901,
    image: 'showcase/hero-room-edit', source: 'showcase/hero-room-orig',
    prompt: 'Redesign this bright Scandinavian living room into a dark moody Japandi architectural lounge. Replace the white walls with smooth matte charcoal microcement and dark smoked-oak wall slats, transform the beige sofa into a low dark espresso bouclé sofa, turn the oak dining table into a matte black charred-wood table, and add a sculptural smoked-glass pendant lamp casting soft warm accent light. Keep the exact room geometry, floor-to-ceiling windows, rainy overcast cityscape outside, olive tree position, and camera angle unchanged.'
  },
  {
    en: 'Matte chronograph', uk: 'Матовий хронограф',
    model: 'Z-Image-Turbo INT8', modelShort: 'Z-Image-Turbo',
    size: '896×1184', aspect: '3:4', steps: 8, cfg: 1.0, denoise: 1.0, seed: 630201,
    image: 'showcase/gal-zimg-watch',
    prompt: 'Studio product photograph of a sleek matte-black mechanical chronograph watch resting on dark volcanic rock with water droplets, sharp metallic reflections, dramatic low-key lighting.'
  },
  {
    en: 'Molten basalt coast', uk: 'Лава в океані',
    model: 'FLUX.2 Klein 4B NVFP4', modelShort: 'FLUX.2 Klein',
    size: '896×1184', aspect: '3:4', steps: 4, cfg: 1.0, denoise: 1.0, seed: 520801,
    image: 'showcase/gal-flux-lava',
    prompt: 'Dramatic twilight photograph of glowing molten orange lava cascading over fractured wet black basalt cliffs into dark ocean waves, towering clouds of luminous steam backlit by crimson embers under a deep indigo twilight sky, sharp editorial nature photography.'
  },
  {
    en: 'Desert observatory', uk: 'Обсерваторія в пустелі',
    model: 'FLUX.2 Klein 4B NVFP4', modelShort: 'FLUX.2 Klein',
    size: '1376×768', aspect: '16:9', steps: 4, cfg: 1.0, denoise: 1.0, seed: 520201,
    image: 'showcase/gal-flux-observatory',
    prompt: 'Wide architectural photograph of a serene brutalist concrete observatory built into red desert sandstone cliffs at twilight, warm amber light glowing from narrow slit windows, vast starry indigo sky above, crisp cinematic photography.'
  },
  {
    en: 'Arctic aurora observatory', uk: 'Арктична обсерваторія',
    model: 'Qwen Image 2.1 Uncensored', modelShort: 'Qwen 2.1',
    size: '1376×768', aspect: '16:9', steps: 25, cfg: 1.0, denoise: 1.0, seed: 410901,
    image: 'showcase/gal-qwen-obs-winter', source: 'showcase/gal-flux-observatory',
    prompt: 'Transform this red desert canyon into a frozen Arctic winter landscape at polar twilight. Cover the sandstone cliffs and observatory roof in thick windblown snow and glacial blue ice, add a glowing emerald aurora borealis sweeping across the starry night sky, and keep the exact brutalist concrete observatory architecture, warm glowing slit windows, cliff silhouette, and camera angle unchanged.'
  }
];

const grid = document.querySelector('#artworks');
const artDialog = document.querySelector('#art');
const artImage = artDialog.querySelector('img');
const promptText = document.querySelector('#prompt');
const copyStatus = document.querySelector('#copy-status');
const filters = document.querySelector('.filters');
const versions = document.querySelector('.versions');
let visibleArt = [];
let current = 0;

function selectOption(group, index) {
  [...group.children].forEach((button, i) => button.setAttribute('aria-pressed', String(i === index)));
}

const mobileMasonryQuery = window.matchMedia('(max-width: 980px)');

function renderGallery() {
  const activeFilter = filters.querySelector('[aria-pressed="true"]').dataset.kind;
  visibleArt = artworks.filter(item => {
    if (activeFilter === 'edit') return Boolean(item.source);
    if (activeFilter === 'generate') return !item.source;
    return true;
  });
  const colCount = mobileMasonryQuery.matches
    ? Math.max(1, Math.min(2, visibleArt.length))
    : (visibleArt.length <= 3 ? Math.max(1, visibleArt.length) : (visibleArt.length === 6 ? 3 : 4));
  const cols = Array.from({ length: colCount }, () => {
    const col = document.createElement('div');
    col.className = 'masonry-col';
    return col;
  });
  const heights = Array(colCount).fill(0);

  visibleArt.forEach((item, index) => {
    const button = document.createElement('button');
    button.setAttribute('aria-haspopup', 'dialog');
    const [rawW, rawH] = String(item.size || '').split(/[×x]/i).map(Number);
    const w = rawW > 0 ? rawW : 4;
    const h = rawH > 0 ? rawH : 3;
    button.style.aspectRatio = w + ' / ' + h;
    const image = new Image();
    image.loading = 'lazy';
    image.src = assetBase + 'assets/' + item.image + '.webp?v=' + ASSET_VER;
    image.alt = item[currentLang];
    const badge = document.createElement('span');
    badge.className = 'card-model';
    badge.textContent = item.modelShort + (item.source ? ' · Edit' : '');
    const title = document.createElement('span');
    title.className = 'card-label';
    title.textContent = item[currentLang];
    button.append(image, badge, title);
    button.addEventListener('click', () => {
      showArt(index);
      artDialog.showModal();
    });
    const bestCol = heights.indexOf(Math.min(...heights));
    cols[bestCol].append(button);
    heights[bestCol] += h / w + 0.06;
  });

  grid.replaceChildren(...cols);
}

mobileMasonryQuery.addEventListener('change', renderGallery);

function setVersion(index) {
  const item = visibleArt[current];
  selectOption(versions, index);
  const srcKey = (index || !item.source) ? item.image : item.source;
  artImage.src = assetBase + 'assets/' + srcKey + '.webp?v=' + ASSET_VER;
  artImage.alt = item[currentLang] + (item.source ? ' · ' + versions.children[index].textContent : '');
}

function showArt(index) {
  current = (index + visibleArt.length) % visibleArt.length;
  const item = visibleArt[current];
  document.querySelector('#art-title').textContent = item[currentLang];
  document.querySelector('#position').textContent = (current + 1) + ' / ' + visibleArt.length;
  versions.hidden = !item.source;
  setVersion(1);
  const origin = artDialog.querySelector('.origin');
  origin.hidden = false;
  origin.textContent = item.source
    ? local('Original and edit both generated locally in NoFrame Studio.', 'І оригінал, і редагування створені локально в NoFrame Studio.')
    : local('Generated locally in NoFrame Studio with zero external edits.', 'Згенеровано локально в NoFrame Studio без зовнішньої обробки.');
  promptText.textContent = item.prompt;
  copyStatus.textContent = '';
  document.querySelector('#params').textContent =
    item.model + ' · ' + item.size + ' (' + item.aspect + ') · '
    + item.steps + local(' steps', ' кроків')
    + ' · CFG ' + item.cfg
    + ' · Denoise ' + item.denoise
    + ' · Seed ' + item.seed;
  artDialog.scrollTop = 0;
}

// ==================== GPU / VRAM PROFILE CALCULATOR ====================
const profiles = [
  {
    name: '4–6 GB · Max RAM Offload',
    en: 'Start at 768 px or below. Model weights offload to system RAM, so 32 GB RAM is recommended. The optional Qwen3-VL Enhancer runs CPU-only.',
    uk: 'Почни з 768 пікселів або менше. Частина моделі вивантажується в оперативну пам’ять, тому бажано 32 ГБ RAM. Qwen3-VL Enhancer працює на CPU.',
    res: { en: '≤768 px', uk: 'до 768 пікс.' },
    ram: { en: '32 GB recommended', uk: 'Бажано 32 ГБ' },
    llm: { en: 'CPU-only (auto-start off <6.5 GB)', uk: 'Лише CPU (автостарт вимк. <6.5 ГБ)' },
    sam: { en: 'CPU · 0 MB VRAM', uk: 'CPU · 0 МБ VRAM' }
  },
  {
    name: '8 GB · Balanced Offload',
    en: 'Great for 768–1024 px. Balances VRAM and system RAM cleanly while keeping headroom for Windows and browser tabs.',
    uk: 'Оптимально для 768–1024 пікс. Збалансовано ділить навантаження між відеопам’яттю та RAM, лишаючи запас для системи.',
    res: { en: '768–1024 px', uk: '768–1024 пікс.' },
    ram: { en: '16 GB+ (32 GB helpful)', uk: '16 ГБ+ (32 ГБ комфортно)' },
    llm: { en: 'Hybrid GPU + RAM', uk: 'Гібрид GPU + RAM' },
    sam: { en: 'CPU · 0 MB VRAM', uk: 'CPU · 0 МБ VRAM' }
  },
  {
    name: '12 GB · VRAM Cached',
    en: 'Comfortable at 1024–1280 px. Keeping model layers cached in VRAM significantly speeds up repeat generations.',
    uk: 'Комфортно на 1024–1280 пікс. Кешування шарів у відеопам’яті помітно прискорює повторні генерації.',
    res: { en: '1024–1280 px', uk: '1024–1280 пікс.' },
    ram: { en: '16 GB+', uk: 'Від 16 ГБ' },
    llm: { en: 'Mostly GPU (fast)', uk: 'Переважно GPU (швидко)' },
    sam: { en: 'CPU · 0 MB VRAM', uk: 'CPU · 0 МБ VRAM' }
  },
  {
    name: '16+ GB · Full GPU Speed',
    en: 'Runs 1280–1536 px with no VRAM cap flags, keeping both the image model and Qwen3-VL Enhancer fully on GPU.',
    uk: 'Працює на 1280–1536 пікс. без обмежень VRAM: і модель зображень, і Qwen3-VL Enhancer повністю на GPU.',
    res: { en: '1280–1536 px', uk: '1280–1536 пікс.' },
    ram: { en: '16 GB+', uk: 'Від 16 ГБ' },
    llm: { en: '100% GPU (fastest)', uk: '100% GPU (максимум)' },
    sam: { en: 'CPU · 0 MB VRAM', uk: 'CPU · 0 МБ VRAM' }
  }
];

const gpu = document.querySelector('.profiles');
const detectGpuBtn = document.querySelector('#detect-gpu');
const gpuDetectMsg = document.querySelector('#gpu-detect-msg');
let lastGpuDetectState = null;

function showProfile() {
  const index = [...gpu.children].findIndex(button => button.getAttribute('aria-pressed') === 'true');
  const suggestion = document.querySelector('.suggestion');
  const specList = document.querySelector('#gpu-specs');
  const gpuPath = document.querySelector('#gpu-path');
  if (index < 0) {
    if (suggestion) suggestion.classList.add('is-empty');
    if (specList) specList.hidden = true;
    if (gpuPath) gpuPath.hidden = true;
    document.querySelector('#profile').textContent = local('Pick your VRAM or detect GPU', 'Вибери VRAM або визнач GPU');
    document.querySelector('#advice').textContent = local(
      'Select your GPU memory on the left—or click Detect my GPU—to see the recommended profile, resolution, and Prompt Enhancer mode.',
      'Вибери обсяг відеопам’яті зліва або натисни «Визначити мою відеокарту», щоб побачити рекомендований профіль, роздільність і режим Prompt Enhancer.'
    );
    return;
  }
  if (suggestion) suggestion.classList.remove('is-empty');
  if (specList) specList.hidden = false;
  if (gpuPath) gpuPath.hidden = false;
  const p = profiles[index];
  document.querySelector('#profile').textContent = p.name;
  document.querySelector('#advice').textContent = p[currentLang];
  document.querySelector('#spec-res').textContent = p.res[currentLang];
  document.querySelector('#spec-ram').textContent = p.ram[currentLang];
  document.querySelector('#spec-llm').textContent = p.llm[currentLang];
  document.querySelector('#spec-sam').textContent = p.sam[currentLang];
}

function setGpuDetectMessage(text, tone) {
  if (!gpuDetectMsg) return;
  gpuDetectMsg.textContent = text;
  gpuDetectMsg.className = 'detect-msg' + (tone ? ' ' + tone : '');
}

function getWebGLRenderer() {
  try {
    const canvas = document.createElement('canvas');
    const gl = canvas.getContext('webgl2') || canvas.getContext('webgl');
    if (!gl) return '';
    const ext = gl.getExtension('WEBGL_debug_renderer_info');
    if (!ext) return '';
    return String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) || '');
  } catch {
    return '';
  }
}

function cleanGpuName(raw) {
  const angle = raw.match(/ANGLE\s*\((?:[^,]*,\s*)?([^,(]+)/i);
  let name = angle ? angle[1] : raw;
  return name.replace(/\s+Direct3D.*$/i, '').replace(/\s+vs_\d.*$/i, '').replace(/\s+OpenGL.*$/i, '').trim();
}

function classifyGpu(raw) {
  const name = cleanGpuName(raw);
  const low = raw.toLowerCase();
  if (!raw || /swiftshader|llvmpipe|microsoft basic|subzero|generic/.test(low)) {
    return { status: 'unknown', name };
  }
  if (!/nvidia|geforce|\brtx\b|\bgtx\b|quadro/.test(low)) {
    return { status: 'non_nvidia', name };
  }
  const isLaptop = /laptop|max-q|\bmobile\b/.test(low);
  if (
    /rtx\s*5090|rtx\s*5080|rtx\s*4090|rtx\s*3090|rtx\s*a[456]000|rtx\s*[45]060\s*ti\s*16\s*gb/.test(low) ||
    (!isLaptop && /rtx\s*5070\s*ti|rtx\s*4080|rtx\s*4070\s*ti\s*super/.test(low))
  ) {
    return { status: 'ok', index: 3, name };
  }
  if (
    /rtx\s*3060\s*12\s*gb|rtx\s*3080\s*12\s*gb|rtx\s*3080\s*ti/.test(low) ||
    (isLaptop && /rtx\s*5070\s*ti|rtx\s*4080/.test(low)) ||
    (!isLaptop && /rtx\s*5070(?!\s*ti)|rtx\s*4070\s*ti(?!\s*super)|rtx\s*4070(?!\s*ti)/.test(low))
  ) {
    return { status: 'ok', index: 2, name };
  }
  if (/rtx\s*5060\s*ti|rtx\s*4060\s*ti|rtx\s*3060(?!\s*ti)/.test(low)) {
    return { status: 'ambiguous', index: 1, name };
  }
  if (/rtx\s*3080(?!\s*ti)/.test(low)) {
    return { status: 'ambiguous', index: 2, name };
  }
  if (
    /rtx\s*5060(?!\s*ti)|rtx\s*5050|rtx\s*4060(?!\s*ti)|rtx\s*3070|rtx\s*3060\s*ti|rtx\s*3050\s*8\s*gb|rtx\s*2080|rtx\s*2070|rtx\s*2060\s*super|gtx\s*1080|gtx\s*1070/.test(low) ||
    (isLaptop && /rtx\s*(?:4070|5070)(?!\s*ti)/.test(low))
  ) {
    return { status: 'ok', index: 1, name };
  }
  if (!isLaptop && /rtx\s*3050(?!\s*ti)/.test(low)) {
    return { status: 'ambiguous', index: 0, name };
  }
  if (/rtx\s*4050|rtx\s*3050|rtx\s*2050|rtx\s*2060|gtx\s*1650|gtx\s*1660|gtx\s*1060/.test(low)) {
    return { status: 'ok', index: 0, name };
  }
  return { status: 'unknown', name };
}

function renderGpuDetectMessage() {
  if (!lastGpuDetectState) return;
  const { status, name } = lastGpuDetectState;
  if (status === 'ok') {
    setGpuDetectMessage(local(`Detected: ${name}`, `Виявлено: ${name}`), 'is-ok');
  } else if (status === 'ambiguous') {
    setGpuDetectMessage(
      local(`Detected: ${name} — multiple VRAM editions exist, please verify.`, `Виявлено: ${name} — є кілька версій VRAM, перевір у Диспетчері завдань.`),
      'is-warn'
    );
  } else if (status === 'non_nvidia') {
    setGpuDetectMessage(
      local(`Detected: ${name}. NoFrame Studio currently requires NVIDIA CUDA.`, `Виявлено: ${name}. Наразі потрібна відеокарта NVIDIA CUDA.`),
      'is-warn'
    );
  } else {
    setGpuDetectMessage(
      local('Browser did not expose the GPU model — check Task Manager → GPU.', 'Браузер не передав модель GPU — перевір у Диспетчері завдань → GPU.'),
      ''
    );
  }
}

if (detectGpuBtn) {
  detectGpuBtn.addEventListener('click', () => {
    const res = classifyGpu(getWebGLRenderer());
    lastGpuDetectState = res;
    if (typeof res.index === 'number') {
      selectOption(gpu, res.index);
      showProfile();
    }
    renderGpuDetectMessage();
  });
}

for (const [group, action] of [[filters, renderGallery], [versions, setVersion], [gpu, showProfile]]) {
  [...group.children].forEach((button, i) => button.addEventListener('click', () => {
    selectOption(group, i);
    action(i);
  }));
}

const pickPromptLink = document.querySelector('#start a[href="#gallery"]');
if (pickPromptLink) {
  pickPromptLink.addEventListener('click', () => filters.firstElementChild.click());
}
document.querySelector('#prev').addEventListener('click', () => showArt(current - 1));
document.querySelector('#next').addEventListener('click', () => showArt(current + 1));
artDialog.addEventListener('keydown', event => {
  if (event.key === 'ArrowLeft') showArt(current - 1);
  if (event.key === 'ArrowRight') showArt(current + 1);
});
const copyShaBtn = document.querySelector('#copy-sha');
const shaCmd = document.querySelector('#sha-cmd');
const shaStatus = document.querySelector('#sha-status');

if (copyShaBtn && shaCmd) {
  copyShaBtn.addEventListener('click', async () => {
    const value = shaCmd.textContent;
    try {
      await navigator.clipboard.writeText(value);
      if (shaStatus) shaStatus.textContent = local('Copied', 'Скопійовано');
    } catch {
      window.getSelection().selectAllChildren(shaCmd);
      if (shaStatus) shaStatus.textContent = local('Press Ctrl+C', 'Натисни Ctrl+C');
    }
  });
}

document.querySelector('#copy-prompt').addEventListener('click', async () => {
  const value = promptText.textContent;
  try {
    await navigator.clipboard.writeText(value);
    if (value === promptText.textContent) copyStatus.textContent = local('Copied', 'Скопійовано');
  } catch {
    if (value !== promptText.textContent) return;
    window.getSelection().selectAllChildren(promptText);
    copyStatus.textContent = local('Select Copy or press Ctrl+C', 'Вибери «Копіювати» або натисни Ctrl+C');
  }
});

for (const dialog of document.querySelectorAll('dialog')) {
  dialog.addEventListener('click', event => {
    if (event.target === dialog) dialog.close();
  });
}

changeLanguage(currentLang);
updateSplit();

// Subtle one-time scroll reveal for below-the-fold sections
if (
  'IntersectionObserver' in window &&
  !window.matchMedia('(prefers-reduced-motion: reduce)').matches
) {
  const revealObserver = new IntersectionObserver((entries, obs) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      entry.target.classList.add('is-visible');
      obs.unobserve(entry.target);
    }
  }, { rootMargin: '0px 0px -8% 0px', threshold: 0.08 });

  document.querySelectorAll('main > section:not(.hero)').forEach(sec => {
    sec.classList.add('reveal');
    revealObserver.observe(sec);
  });
}
