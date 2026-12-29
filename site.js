const langSwitch = document.querySelector('.lang-switch');
const comparison = document.querySelector('.comparison');
const before = document.querySelector('#before');
const after = document.querySelector('#after');
const range = comparison.querySelector('input');
const examples = document.querySelector('.examples');
const scene = document.querySelector('#scene');
const menu = document.querySelector('.menu');
const nav = document.querySelector('#nav');
const screenButton = document.querySelector('.screen');
const screenshot = screenButton.querySelector('img');
const preview = document.querySelector('#screenshot');

const assetBase = document.documentElement.dataset.assetBase || '';
const defaultLang = document.documentElement.dataset.defaultLang || 'en';
let currentLang = defaultLang === 'uk' ? 'uk' : 'en';
const descriptions = {
  portrait: {
    en: 'The face and landscape turn black and white while the flowing fabric stays red.',
    uk: 'Обличчя та пейзаж стають чорно-білими, а тканина зберігає червоний колір.'
  },
  cabin: {
    en: 'A winter evening at a lakeside cabin becomes a summer day.',
    uk: 'Зимовий вечір біля будинку на озері змінюється на літній день.'
  },
  car: {
    en: 'A sports car changes from bright yellow to graphite gray.',
    uk: 'Колір спорткара змінюється з яскраво-жовтого на графітово-сірий.'
  }
};

function updateDescription() {
  const selected = examples.querySelector('[aria-pressed="true"]');
  scene.textContent = descriptions[selected.dataset.scene][currentLang];
}

const translations = [...document.querySelectorAll('[data-uk]')].map(element => ({
  element, en: element.dataset.en || element.textContent, uk: element.dataset.uk
}));
const labels = [...document.querySelectorAll('[data-label]')].map(element => ({
  element, en: element.dataset.labelEn || element.getAttribute('aria-label'), uk: element.dataset.label
}));
const englishTitle = document.documentElement.dataset.titleEn || document.title;
const metaDescription = document.querySelector('meta[name="description"]');
const englishDescription = metaDescription.dataset.en || metaDescription.content;

function changeLanguage(lang) {
  currentLang = lang;
  document.documentElement.lang = lang;
  if (langSwitch) {
    for (const link of langSwitch.querySelectorAll('a[data-lang]')) {
      if (link.dataset.lang === lang) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
  }
  document.title = lang === 'uk' ? 'NoFrame Studio — Генерація та редагування зображень на ПК' : englishTitle;
  for (const item of translations) item.element.textContent = item[lang];
  for (const item of labels) item.element.setAttribute('aria-label', item[lang]);
  metaDescription.content = local(englishDescription, 'Створюй і редагуй зображення локально у NoFrame Studio для Windows. Переглянь приклади з промптами й підбери профіль для своєї відеокарти NVIDIA.');
  showProfile();
  renderGallery();
  updateDescription();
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
    if (isHttp) {
      if (location.hash) {
        event.preventDefault();
        location.href = link.getAttribute('href') + location.hash;
      }
      return;
    }
    event.preventDefault();
    changeLanguage(targetLang);
  });
}

function updateSplit() {
  comparison.style.setProperty('--split', range.value + '%');
  const leftWidth = comparison.clientWidth * range.valueAsNumber / 100;
  comparison.querySelector('.left').hidden = leftWidth < 105;
  comparison.querySelector('.right').hidden = comparison.clientWidth - leftWidth < (comparison.clientWidth < 500 ? 128 : 158);
}

range.addEventListener('input', updateSplit);
new ResizeObserver(updateSplit).observe(comparison);
let requestedScene;
examples.addEventListener('click', async event => {
  const button = event.target.closest('button');
  if (!button) return;
  const name = button.dataset.scene;
  requestedScene = name;
  // Thumbnails use the full originals that were passed to NoFrame.
  const original = button.querySelector('img');
  const edited = new Image();
  edited.src = assetBase + 'assets/' + name + '-noframe.webp';
  try {
    await Promise.all([original.decode(), edited.decode()]);
  } catch {
    if (requestedScene !== name) return;
    scene.textContent = currentLang === 'uk' ? 'Не вдалося відкрити приклад.' : 'Could not load this example.';
    return;
  }
  if (requestedScene !== name) return;
  before.src = original.src;
  after.src = edited.src;
  for (const item of examples.children) item.setAttribute('aria-pressed', String(item === button));
  range.value = name === 'portrait' ? range.defaultValue : 50;
  updateSplit();
  updateDescription();
});

function showMenu(open) {
  menu.setAttribute('aria-expanded', String(open));
  nav.classList.toggle('open', open);
}
document.addEventListener('click', event => {
  showMenu(menu.contains(event.target) && !nav.classList.contains('open'));
});
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape') return;
  if (nav.classList.contains('open')) menu.focus();
  showMenu(false);
});

const choices = document.querySelector('.choices');
document.querySelector('#about a').addEventListener('click', () => {
  choices.querySelector('[data-screen="qwen-edit"]').click();
});
choices.addEventListener('click', event => {
  const button = event.target.closest('button');
  if (!button) return;
  for (const item of choices.children) item.setAttribute('aria-pressed', String(item === button));
  screenshot.src = assetBase + 'assets/' + button.dataset.screen + '.png';
  screenshot.alt = 'NoFrame Studio — ' + button.querySelector('strong').textContent;
});
screenButton.addEventListener('click', () => {
  const full = preview.querySelector('img');
  full.src = screenshot.src;
  full.alt = screenshot.alt;
  preview.showModal();
});

// Prompts are verbatim from the isolated Beta 3 runs. Only public render settings are included.
const artworks = [
  {
    en: 'Mountain air', uk: 'Гірське повітря', seed: 625055, preset: 768,
    image: 'gallery/wind',
    prompt: "Cinematic fashion portrait of an adult woman with a short black bob and freckles in a vivid orange high collar technical windbreaker. Looking over her shoulder, close profile, windswept hair, misty blue mountains behind her, soft side light, 85mm film photography."
  },
  {
    en: 'Golden jellyfish', uk: 'Золоті медузи', seed: 625049, preset: 768,
    image: 'gallery/jellyfish',
    prompt: "Close up of two luminous translucent golden jellyfish with long delicate filament tentacles floating through a deep navy blue sea. Underwater macro photography, ethereal glow, rich shadows."
  },
  {
    en: 'Martian dunes', uk: 'Марсіанські дюни', seed: 625052, preset: 768,
    image: 'gallery/mars',
    prompt: "A solitary astronaut in a white spacesuit on a vivid orange Martian dune, seen from behind, huge pale planet in a deep navy sky. Cinematic sci-fi still, minimalist, powerful graphic shapes."
  },
  {
    en: 'Arctic fox', uk: 'Песець', seed: 625051, preset: 768,
    image: 'gallery/fox',
    prompt: "Extreme close-up of a white arctic fox with amber eyes against snow, cold pale blue shadows, wind blowing through its thick white fur, wildlife photography, soft film grain."
  },
  {
    en: 'Coastal drive', uk: 'Узбережжя', seed: 625048, preset: 768,
    image: 'gallery/coast',
    prompt: "An editorial photograph of a glossy persimmon orange 1970s sports coupe on a winding cliff road high above the cobalt Mediterranean, close rear three quarter view, late afternoon sun, dynamic composition, rich shadows, silver rims, vintage film grain."
  },
  {
    en: 'Forest retreat', uk: 'Будинок у лісі', seed: 625050, preset: 768,
    image: 'gallery/retreat',
    prompt: "A minimalist forest retreat with a glass facade, warm lit interiors and dark timber, nestled under giant green pine trees. Foggy morning in the Pacific Northwest, architectural photography, moody contrast."
  },
  {
    en: 'Scarlet poppy', uk: 'Червоний мак', seed: 625053, preset: 768,
    image: 'gallery/poppy',
    prompt: "Macro photograph of a single vivid scarlet poppy in bloom, backlit translucent ruffled petals, dark background, dew, dramatic side light, delicate natural texture."
  },
  {
    en: 'Alpine sunrise', uk: 'Світанок в Альпах', seed: 625054, preset: 768,
    image: 'gallery/alps',
    prompt: "A sharp snowcapped Alpine peak towering over a turquoise glacial lake, reflected in the water, pink sunrise illuminating the mountain tip, dark foreground pines. Fine art landscape photograph."
  },
  {
    en: 'Turquoise paint', uk: 'Бірюзове купе', seed: 2236918854, preset: 768,
    image: 'gallery/turquoise', source: 'gallery/coast',
    prompt: "Change only the orange paint of the car to glossy turquoise blue. Preserve the chrome, wheels, reflections and coastal landscape."
  },
  {
    en: 'Selective color', uk: 'Вибірковий колір', seed: 820716, preset: 1024,
    image: 'portrait-noframe', source: 'portrait-after',
    prompt: "Convert the entire photograph to pure black and white, including all the flowing cloth. Deep black silk blowing in the wind, silver sky, luminous skin, rich contrast, fine grain of a classic monochrome fashion photograph. Keep the exact facial features, expression, pose, hair and composition."
  },
  {
    en: 'Summer at the lake', uk: 'Літо біля озера', seed: 820714, preset: 1024,
    image: 'cabin-noframe', source: 'cabin-after',
    prompt: "Change this winter evening into a clear midsummer day. Replace snow on the shore and roof with lush green grass and bare roof tiles, turn the snowy trees into green pines. Clear blue sky, sunlit mountains, turquoise water. Turn off the cabin lights. Keep the exact A-frame cabin, window frames, reflections, mountains and camera position."
  },
  {
    en: 'Matte graphite', uk: 'Матовий графіт', seed: 820715, preset: 1024,
    image: 'car-noframe', source: 'car-after',
    prompt: "Change only the yellow paint of the sports car to matte graphite gray. Preserve the car shape, chrome trim, lights, wheels, desert landscape, colors of the sky, sunlight and framing."
  }
];

const profiles = [
  {
    name: 'Max RAM Offload',
    en: 'Start at 768 px or below. Model data moves to system RAM, so 32 GB of RAM is recommended. The optional Enhancer runs on CPU.',
    uk: 'Почни з 768 пікселів або менше. Частина моделі завантажується в оперативну пам’ять, тому бажано мати 32 ГБ RAM. Enhancer працюватиме на процесорі.'
  },
  {
    name: 'Balanced Offload',
    en: 'Try 768–1024 px. This profile splits the workload between VRAM and system RAM to leave space on your GPU.',
    uk: 'Спробуй 768–1024 пікселі. Цей профіль використовує і відеопам’ять, і оперативну пам’ять, щоб залишити вільне місце на відеокарті.'
  },
  {
    name: 'VRAM Cached',
    en: 'Try 1024–1280 px. Keeping models in VRAM can speed up repeat generations.',
    uk: 'Спробуй 1024–1280 пікселів. Моделі залишаються у відеопам’яті, що може прискорити повторні генерації.'
  },
  {
    name: 'Full GPU Speed',
    en: 'Try 1280–1536 px. This profile uses the GPU for both generation and the optional Enhancer.',
    uk: 'Спробуй 1280–1536 пікселів. Цей профіль використовує відеокарту і для генерації, і для додаткового інструмента Enhancer.'
  }
];

const grid = document.querySelector('#artworks');
const art = document.querySelector('#art');
const artImage = art.querySelector('img');
const promptText = document.querySelector('#prompt');
const copyStatus = document.querySelector('#copy-status');
const filters = document.querySelector('.filters');
const versions = document.querySelector('.versions');
const gpu = document.querySelector('.profiles');
let visibleArt = [];
let current = 0;

function local(en, uk) {
  return currentLang === 'uk' ? uk : en;
}

function selectOption(group, index) {
  [...group.children].forEach((button, i) => button.setAttribute('aria-pressed', String(i === index)));
}

function showProfile() {
  const index = [...gpu.children].findIndex(button => button.getAttribute('aria-pressed') === 'true');
  document.querySelector('#profile').textContent = profiles[index].name;
  document.querySelector('#advice').textContent = profiles[index][currentLang];
}

function renderGallery() {
  const edits = filters.querySelector('[aria-pressed="true"]').dataset.kind === 'edit';
  visibleArt = artworks.filter(item => Boolean(item.source) === edits);
  grid.replaceChildren(...visibleArt.map((item, index) => {
    const button = document.createElement('button');
    button.setAttribute('aria-haspopup', 'dialog');
    const image = new Image();
    image.loading = 'lazy';
    image.src = assetBase + 'assets/' + item.image + '.webp';
    image.alt = '';
    const title = document.createElement('span');
    title.textContent = item[currentLang];
    button.append(image, title);
    button.addEventListener('click', () => {
      showArt(index);
      art.showModal();
    });
    return button;
  }));
}

function setVersion(index) {
  const item = visibleArt[current];
  selectOption(versions, index);
  artImage.src = assetBase + 'assets/' + (index ? item.image : item.source) + '.webp';
  artImage.alt = item[currentLang] + (item.source ? ' · ' + versions.children[index].textContent : '');
}

function showArt(index) {
  current = (index + visibleArt.length) % visibleArt.length;
  const item = visibleArt[current];
  document.querySelector('#art-title').textContent = item[currentLang];
  document.querySelector('#position').textContent = (current + 1) + ' / ' + visibleArt.length;
  versions.hidden = !item.source;
  setVersion(1);
  const origin = art.querySelector('.origin');
  origin.hidden = !item.source;
  origin.textContent = item.source === 'gallery/coast'
    ? local('Original and edit made in NoFrame.', 'Оригінал і редагування створено в NoFrame.')
    : local('Sample AI original edited in NoFrame.', 'Вихідне ШІ-зображення відредаговано в NoFrame.');
  if (item.image === 'portrait-noframe') {
    origin.textContent += ' ' + local('Some fabric stayed red despite the monochrome prompt.', 'Попри запит на чорно-біле фото, частина тканини залишилася червоною.');
  }
  if (item.image === 'cabin-noframe') {
    origin.textContent += ' ' + local('The cabin lights stayed on.', 'Світло в будинку залишилося увімкненим.');
  }
  promptText.textContent = item.prompt;
  copyStatus.textContent = '';
  document.querySelector('#params').textContent = 'Qwen Image 2.1 UC · INT8 · ' + local('Preset ', 'Пресет ') + item.preset
    + local(' · 25 steps', ' · 25 кроків') + ' · CFG 1 · Denoise ' + (item.source ? '0.9' : '1') + ' · Seed ' + item.seed;
  art.scrollTop = 0;
}

for (const [group, action] of [[filters, renderGallery], [versions, setVersion], [gpu, showProfile]]) {
  [...group.children].forEach((button, i) => button.addEventListener('click', () => {
    selectOption(group, i);
    action(i);
  }));
}
document.querySelector('#start a[href="#gallery"]').addEventListener('click', () => filters.firstElementChild.click());
document.querySelector('#prev').addEventListener('click', () => showArt(current - 1));
document.querySelector('#next').addEventListener('click', () => showArt(current + 1));
art.addEventListener('keydown', event => {
  if (event.key === 'ArrowLeft') showArt(current - 1);
  if (event.key === 'ArrowRight') showArt(current + 1);
});
document.querySelector('#copy-prompt').addEventListener('click', async () => {
  const value = promptText.textContent;
  try {
    await navigator.clipboard.writeText(value);
    if (value === promptText.textContent) copyStatus.textContent = local('Copied', 'Скопійовано');
  } catch {
    if (value !== promptText.textContent) return;
    const selection = window.getSelection();
    selection.selectAllChildren(promptText);
    copyStatus.textContent = local('Select Copy or press Ctrl+C', 'Вибери «Копіювати» або натисни Ctrl+C');
  }
});

const film = document.querySelector('#film');
const player = film.querySelector('video');
document.querySelector('.watch').addEventListener('click', () => {
  player.src = assetBase + 'assets/demo-' + currentLang + '.mp4?v=15';
  film.showModal();
  player.play().catch(() => { /* Native controls remain available. */ });
});
film.addEventListener('close', () => player.pause());
for (const dialog of document.querySelectorAll('dialog')) {
  dialog.addEventListener('click', event => {
    if (event.target === dialog) dialog.close();
  });
}

changeLanguage(currentLang);
