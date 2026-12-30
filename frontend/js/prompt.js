export function sliderKey(v) {
  const f = Number(v);
  return Math.abs(f - Math.round(f)) < 1e-6 ? String(Math.round(f)) : String(Number(f.toFixed(4)));
}

// Only detach text that this editor appended. Catalog entries can also be user prose.
export function promptBase(value, previous) {
  const text = value.trim();
  if (!previous || text === previous.rendered) return previous?.base ?? text;
  const prefix = previous.base.replace(/[\s,.]+$/g, '');
  const suffix = previous.rendered.slice(prefix.length);
  if (prefix && suffix.startsWith(', ') && previous.rendered.startsWith(prefix) && text.endsWith(suffix)) {
    return text.slice(0, -suffix.length).trim();
  }
  return text;
}

// A manual change to generated wording takes ownership of that modifier.
// Only consider phrases known to have been appended to the previous base.
export function editComposition(value, previous, pills, activeIds, sliders, values) {
  const rendered = value.trim();
  if (!rendered) {
    if (previous) {
      const composed = composePrompt(previous.base, pills, activeIds, sliders, values);
      const additions = previous.additions ?? (composed.rendered === previous.rendered ? composed.additions : []);
      const hasAdded = (phrase) => {
        const text = String(phrase || '').replace(/^[\s,.]+|[\s,.]+$/g, '');
        return Boolean(text && additions.includes(text));
      };
      for (const pill of pills) {
        if (activeIds.has(pill.id) && hasAdded(pill.text)) activeIds.delete(pill.id);
      }
      for (const slider of sliders) {
        const step = values[slider.id];
        if (step != null && (hasAdded(slider.steps?.[sliderKey(step)]) || hasAdded(slider.lock))) {
          delete values[slider.id];
        }
      }
    }
    return null;
  }
  if (!previous) return { base: rendered, rendered, additions: [] };
  if (rendered === previous.rendered) return previous;

  const composed = composePrompt(previous.base, pills, activeIds, sliders, values);
  const additions = previous.additions ?? (composed.rendered === previous.rendered ? composed.additions : []);
  const base = promptBase(rendered, previous);
  if (base !== rendered) {
    return { base, rendered, additions };
  }

  const framed = `, ${rendered}, `;
  const removed = (phrase) => {
    const text = String(phrase || '').replace(/^[\s,.]+|[\s,.]+$/g, '');
    return additions.includes(text) && !framed.includes(`, ${text}, `);
  };
  for (const pill of pills) {
    if (activeIds.has(pill.id) && removed(pill.text)) activeIds.delete(pill.id);
  }
  for (const slider of sliders) {
    const step = values[slider.id];
    if (step != null && (removed(slider.steps?.[sliderKey(step)]) || removed(slider.lock))) {
      delete values[slider.id];
    }
  }
  const remaining = composePrompt(previous.base, pills, activeIds, sliders, values);
  let authorText = framed;
  const retained = [];
  // An edited clause can split the generated suffix. Detach the generated
  // clauses that still have a unique match and leave ambiguous wording alone.
  for (const text of remaining.additions) {
    if (!additions.includes(text)) continue;
    const clause = `, ${text}, `;
    const start = authorText.indexOf(clause);
    if (start < 0 || framed.indexOf(clause) !== framed.lastIndexOf(clause)) continue;
    authorText = authorText.slice(0, start) + authorText.slice(start + clause.length - 2);
    retained.push(text);
  }
  return { base: authorText.slice(2, -2), rendered, additions: retained };
}

export function restoreComposition(base, rendered, pills, activeIds, sliders, values) {
  const text = String(rendered || '').trim();
  if (!text || typeof base !== 'string') return null;
  const composed = composePrompt(base, pills, activeIds, sliders, values);
  if (composed.rendered === text) return composed;
  const framed = `, ${text}, `;
  let authorText = framed;
  const retained = [];
  for (const phrase of composed.additions) {
    const clause = `, ${phrase}, `;
    const start = authorText.indexOf(clause);
    if (start < 0 || framed.indexOf(clause) !== framed.lastIndexOf(clause)) continue;
    authorText = authorText.slice(0, start) + authorText.slice(start + clause.length - 2);
    retained.push(phrase);
  }
  return { base: authorText.slice(2, -2), rendered: text, additions: retained };
}

export function composePrompt(base, pills, activeIds, sliders, values) {
  let rendered = base.trim();
  const additions = [];
  function append(phrases) {
    const parts = [];
    const seen = new Set();
    for (const phrase of phrases) {
      const text = String(phrase || '').replace(/^[\s,.]+|[\s,.]+$/g, '');
      const key = text.toLowerCase();
      if (!text || seen.has(key)) continue;
      const escaped = text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const pattern = new RegExp(`(?:^|[\\s,;.(])${escaped}(?=$|[\\s,;.)])`, 'i');
      if (pattern.test(rendered)) continue;
      seen.add(key);
      parts.push(text);
    }
    if (parts.length) {
      rendered = [rendered.replace(/[\s,.]+$/g, ''), ...parts].filter(Boolean).join(', ');
      additions.push(...parts);
    }
  }

  append(pills.filter(p => !p.hidden && activeIds.has(p.id)).map(p => p.text));
  const phrases = [];
  for (const slider of sliders) {
    const neutral = Number(slider.default ?? 0);
    const value = Number(values[slider.id] ?? neutral);
    if (slider.hidden || Math.abs(value - neutral) < 1e-6) continue;
    phrases.push(slider.steps?.[sliderKey(value)], slider.lock);
  }
  append(phrases);
  return { base: base.trim(), rendered, additions };
}

const QUOTED_INSCRIPTION_RE = /«[^»]+»|„[^“”]+[“”]|“[^”]+”|"[^"]+"|(?<!\p{L})'(?:[^'\n]|(?<=\p{L})'(?=\p{L}))+'(?!\p{L})|‘[^’\n]+’/gu;
const NON_LATIN_LETTER_RE = /(?!\p{Script=Latin})\p{L}/u;
const NON_LATIN_OR_HAN_LETTER_RE = /(?!\p{Script=Latin})(?!\p{Script=Han})\p{L}/u;

export function hasNonNativePromptScript(text, { allowCjk = true } = {}) {
  const raw = String(text || '').trim();
  if (!raw) return false;
  const prose = raw.replace(QUOTED_INSCRIPTION_RE, ' ');
  return allowCjk ? NON_LATIN_OR_HAN_LETTER_RE.test(prose) : NON_LATIN_LETTER_RE.test(prose);
}
