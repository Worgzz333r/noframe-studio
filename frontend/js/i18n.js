import en from './locales/en.js';
import uk from './locales/uk.js';

const LOCALES = { en, uk };
let currentLocale = 'en';

export function setLocale(lang) {
  if (LOCALES[lang]) currentLocale = lang;
}

export function getLocale() {
  return currentLocale;
}

export function t(key, vars = null) {
  const dict = LOCALES[currentLocale] || LOCALES.en;
  let str = dict[key] ?? LOCALES.en[key] ?? key;
  if (vars) {
    for (const [k, v] of Object.entries(vars)) {
      str = str.replaceAll(`{${k}}`, String(v));
    }
  }
  return str;
}
