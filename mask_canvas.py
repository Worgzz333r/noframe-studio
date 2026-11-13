"""Канвас маски для Qwen Edit за макетом: панель інструментів, пензель/гумка/ласо,
розмір, undo/redo, зум (1:1, −, +), фулскрін, drag&drop, вставка з буфера.

    from mask_canvas import mask_canvas, decode_canvas
    cv = mask_canvas()                                   # gr.HTML-компонент
    ...click(fn, [cv, ...])                              # у fn: img, mask = decode_canvas(cv_value)

Значення компонента — JSON-рядок {"image": dataURL|null, "mask": dataURL|null, "w": int, "h": int}.
mask — ЧБ PNG тих самих розмірів, що й image: біле = червоний мазок (що змінити).
"""
import base64, io, json
import gradio as gr

def _ic(path):
    return ('<svg class="mc-i" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" '
            f'stroke-linecap="round" stroke-linejoin="round">{path}</svg>')

IC = dict(
    folder=_ic('<path d="m6 14 1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2"/>'),
    brush=_ic('<path d="m9.06 11.9 8.07-8.06a2.85 2.85 0 1 1 4.03 4.03l-8.06 8.08"/><path d="M7.07 14.94c-1.66 0-3 1.35-3 3.02 0 1.33-2.5 1.52-2 2.02 1.08 1.1 2.49 2.02 4 2.02 2.2 0 4-1.8 4-4.04a3.01 3.01 0 0 0-3-3.02z"/>'),
    eraser=_ic('<path d="m7 21-4.3-4.3c-1-1-1-2.5 0-3.4l9.6-9.6c1-1 2.5-1 3.4 0l5.6 5.6c1 1 1 2.5 0 3.4L13 21"/><path d="M22 21H7"/><path d="m5 11 9 9"/>'),
    lasso=_ic('<path d="M7 22a5 5 0 0 1-2-4"/><path d="M3.3 14A6.8 6.8 0 0 1 2 10c0-4.4 4.5-8 10-8s10 3.6 10 8-4.5 8-10 8a12 12 0 0 1-5-1"/><path d="M5 18a2 2 0 1 0 0-4 2 2 0 0 0 0 4"/>'),
    undo=_ic('<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 5.5 5.5a5.5 5.5 0 0 1-5.5 5.5H11"/>'),
    redo=_ic('<path d="m15 14 5-5-5-5"/><path d="M20 9H9.5A5.5 5.5 0 0 0 4 14.5A5.5 5.5 0 0 0 9.5 20H13"/>'),
    trash=_ic('<path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/><line x1="10" x2="10" y1="11" y2="17"/><line x1="14" x2="14" y1="11" y2="17"/>'),
    max=_ic('<path d="M15 3h6v6"/><path d="m21 3-7 7"/><path d="m3 21 7-7"/><path d="M9 21H3v-6"/>'),
    plus=_ic('<path d="M5 12h14"/><path d="M12 5v14"/>'),
    minus=_ic('<path d="M5 12h14"/>'),
)

HTML = f'''
<div class="mc">
  <div class="mc-tools">
    <button class="mc-t" data-act="open" title="Фото" aria-label="Фото">{IC['folder']}</button>
    <span class="mc-hsep"></span>
    <button class="mc-t on" data-tool="brush" title="Пензель (B)" aria-label="Пензель">{IC['brush']}</button>
    <button class="mc-t" data-tool="eraser" title="Гумка (E)" aria-label="Гумка">{IC['eraser']}</button>
    <button class="mc-t" data-tool="lasso" title="Ласо (L)" aria-label="Ласо">{IC['lasso']}</button>
    <span class="mc-hsep"></span>
    <span class="mc-mut mc-size-num">64</span>
    <input class="mc-size" type="range" min="4" max="256" step="1" value="64" aria-label="Розмір пензля">
    <span class="mc-grow"></span>
    <button class="mc-t" data-act="clear" title="Очистити" aria-label="Очистити">{IC['trash']}</button>
  </div>
  <div class="mc-stage" tabindex="0">
    <div class="mc-view"><canvas class="mc-base"></canvas><canvas class="mc-mask"></canvas><canvas class="mc-lasso"></canvas></div>
    <div class="mc-empty"><div class="mc-empty-ic">{IC['folder']}</div>Кинь фото сюди або натисни «Фото»</div>
    <div class="mc-cursor"></div>
    <div class="mc-pill mc-tr">
      <button class="mc-t sm" data-act="undo" title="Назад (Ctrl+Z)" aria-label="Назад">{IC['undo']}</button>
      <button class="mc-t sm" data-act="redo" title="Вперед (Ctrl+Y)" aria-label="Вперед">{IC['redo']}</button>
    </div>
    <div class="mc-pill mc-tl mc-badge" style="display:none" title="Намальоване червоним зміниться; порожня маска = змінюється весь кадр"><span class="mc-badge-t"></span></div>
    <div class="mc-pill mc-br">
      <button class="mc-t sm mc-txt" data-act="one" title="Реальний розмір" aria-label="1:1">1:1</button>
      <button class="mc-t sm" data-act="zout" aria-label="Зменшити">{IC['minus']}</button>
      <span class="mc-mut mc-zoom">100%</span>
      <button class="mc-t sm" data-act="zin" aria-label="Збільшити">{IC['plus']}</button>
      <span class="mc-vsep"></span>
      <button class="mc-t sm" data-act="full" title="На весь екран (Esc — вихід)" aria-label="На весь екран">{IC['max']}</button>
    </div>
    <input class="mc-file" type="file" accept="image/*" hidden>
  </div>
</div>'''

CSS = '''
.mc{display:flex;gap:12px;height:var(--mc-h,480px);color:var(--fs-text,#ececee);font-family:Inter,sans-serif;box-sizing:border-box}
.mc *{box-sizing:border-box}
.mc.mc-fs{position:fixed;inset:0;z-index:99999;height:100vh;padding:12px;background:var(--fs-card,#17171a)}
.mc:fullscreen{height:100vh;padding:12px;background:var(--fs-card,#17171a)}
.mc-i{width:16px;height:16px;fill:none;flex:none}
.mc-tools{display:flex;flex-direction:column;align-items:center;gap:6px;width:58px;flex:none;padding:7px;background:var(--fs-card-2,#101012);border:1px solid var(--fs-line,#2e2e34);border-radius:12px}
.mc-t{width:42px;height:42px;display:flex;align-items:center;justify-content:center;border-radius:10px;border:1px solid transparent;background:transparent;color:var(--fs-mid,#b4b4bb);cursor:pointer;padding:0}
.mc-t:hover{background:var(--fs-hover,#27272c);color:var(--fs-text-hi,#f4f4f6)}
.mc-t.on{background:var(--fs-hover,#27272c);border-color:var(--fs-line-2,#3e3e46);color:var(--fs-acc,#a3b350)}
.mc-t.sm{width:34px;height:34px}
.mc-t.mc-txt{font:600 12px Inter,sans-serif}
.mc-t:disabled{opacity:.35;cursor:default;background:transparent}
.mc-hsep{width:24px;height:1px;background:var(--fs-line,#2e2e34);margin:2px 0}
.mc-vsep{width:1px;height:22px;background:var(--fs-line,#2e2e34);margin:0 4px}
.mc-mut{font-size:12px;color:var(--fs-mut,#92929a)}
.mc-grow{flex:1}
.mc-size{-webkit-appearance:none;appearance:none;writing-mode:vertical-lr;direction:rtl;width:4px;height:84px;margin:6px 0;padding:0;border:0;border-radius:2px;
  background:linear-gradient(to top,var(--fs-acc,#a3b350) var(--p,40%),var(--fs-line-2,#3e3e46) var(--p,40%))}
.mc-size::-webkit-slider-thumb{-webkit-appearance:none;width:14px;height:14px;border-radius:50%;background:var(--fs-text,#ececee);border:0;box-shadow:0 0 0 3px var(--fs-card-2,#101012);cursor:pointer}
.mc-size::-moz-range-thumb{width:14px;height:14px;border-radius:50%;background:var(--fs-text,#ececee);border:0;box-shadow:0 0 0 3px var(--fs-card-2,#101012)}
.mc-stage{position:relative;flex:1;min-width:0;overflow:hidden;border:1.5px dashed var(--fs-line-3,#4a4a53);border-radius:12px;background:var(--fs-bg,#09090a);outline:none;touch-action:none}
.mc-stage.has{border-style:solid;border-color:var(--fs-line,#2e2e34)}
.mc-stage.drag{border-color:var(--fs-acc,#a3b350)}
.mc-view{position:absolute;left:0;top:0;transform-origin:0 0;display:none}
.mc-stage.has .mc-view{display:block}
.mc-view canvas{position:absolute;left:0;top:0;image-rendering:auto}
.mc-mask{opacity:.55}
.mc-lasso{pointer-events:none}
.mc-empty{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;color:var(--fs-mut,#92929a);font-size:14px;pointer-events:none}
.mc-stage.has .mc-empty{display:none}
.mc-empty-ic{width:48px;height:48px;border-radius:12px;background:var(--fs-hover,#27272c);color:var(--fs-acc,#a3b350);display:flex;align-items:center;justify-content:center}
.mc-empty-ic .mc-i{width:22px;height:22px}
.mc-pill{position:absolute;display:flex;align-items:center;gap:2px;padding:4px;background:rgba(23,23,26,.92);border:1px solid var(--fs-line-2,#3e3e46);border-radius:11px;z-index:3}
.mc-tr{top:12px;right:12px}.mc-br{bottom:12px;right:12px}
.mc-tl{top:12px;left:12px;padding:3px 8px}
.mc-badge-t{font:600 11px Inter,sans-serif;white-space:nowrap}
.mc-badge.on{border-color:rgba(163,179,80,.55)}
.mc-badge.on .mc-badge-t{color:var(--fs-acc,#a3b350)}
.mc-badge.off .mc-badge-t{color:var(--fs-mut,#92929a)}
.mc-zoom{min-width:40px;text-align:center}
.mc-cursor{position:absolute;left:0;top:0;border:1.5px solid rgba(255,255,255,.9);box-shadow:0 0 0 1px rgba(0,0,0,.6);border-radius:50%;pointer-events:none;display:none;z-index:2}
.mc-stage.has.brush,.mc-stage.has.eraser{cursor:none}
.mc-stage.has.lasso{cursor:crosshair}
.mc-stage.pan{cursor:grab}
'''

JS = r'''
const root = element.querySelector('.mc');
const stage = root.querySelector('.mc-stage'), view = root.querySelector('.mc-view');
const base = root.querySelector('.mc-base'), mask = root.querySelector('.mc-mask'), las = root.querySelector('.mc-lasso');
const bctx = base.getContext('2d'), mctx = mask.getContext('2d'), lctx = las.getContext('2d');
const file = root.querySelector('.mc-file'), cursor = root.querySelector('.mc-cursor');
const sizeEl = root.querySelector('.mc-size'), sizeNum = root.querySelector('.mc-size-num'), zoomEl = root.querySelector('.mc-zoom');
const btn = a => root.querySelector('[data-act="'+a+'"]');
const S = { tool:'brush', size:64, w:0, h:0, s:1, tx:0, ty:0, img:null, undo:[], redo:[], hover:false, space:false, drawing:false, pan:null, pts:[], last:null, t:null };
let lastSeenImage = null;   // останнє значення image, яке бачили з props.value (для полінгу П.6)
const MAXSIDE = 2560;

function setSize(v){ S.size = +v; sizeEl.value = v; sizeNum.textContent = v;
  sizeEl.style.setProperty('--p', ((v-4)/(256-4)*100)+'%'); }
function setTool(t){ S.tool = t;
  root.querySelectorAll('[data-tool]').forEach(b => b.classList.toggle('on', b.dataset.tool===t));
  stage.classList.remove('brush','eraser','lasso'); stage.classList.add(t); cursorUpdate(); }
function applyView(){ view.style.transform = 'translate('+S.tx+'px,'+S.ty+'px) scale('+S.s+')'; zoomEl.textContent = Math.round(S.s*100)+'%'; cursorUpdate(); }
function fit(){ if(!S.w) return; const r = stage.getBoundingClientRect();
  S.userZoomed = false; S.s = Math.min(r.width/S.w, r.height/S.h)*0.96; S.tx = (r.width-S.w*S.s)/2; S.ty = (r.height-S.h*S.s)/2; applyView(); }
function zoomAt(f, cx, cy){ if(!S.w) return; const ns = Math.max(0.05, Math.min(16, S.s*f)); const k = ns/S.s;
  S.tx = cx-(cx-S.tx)*k; S.ty = cy-(cy-S.ty)*k; S.s = ns; S.userZoomed = true; applyView(); }
function stageCenter(){ const r = stage.getBoundingClientRect(); return [r.width/2, r.height/2]; }
function toImg(e){ const r = mask.getBoundingClientRect(); return [(e.clientX-r.left)/r.width*S.w, (e.clientY-r.top)/r.height*S.h]; }

function btnState(){ btn('undo').disabled = !S.undo.length; btn('redo').disabled = !S.redo.length; }
function snap(){ S.undo.push(mctx.getImageData(0,0,S.w,S.h)); if(S.undo.length>30) S.undo.shift(); S.redo = []; btnState(); }
function undo(){ if(!S.undo.length) return; S.redo.push(mctx.getImageData(0,0,S.w,S.h)); mctx.putImageData(S.undo.pop(),0,0); btnState(); push(); }
function redo(){ if(!S.redo.length) return; S.undo.push(mctx.getImageData(0,0,S.w,S.h)); mctx.putImageData(S.redo.pop(),0,0); btnState(); push(); }

function exportMask(){ const d = mctx.getImageData(0,0,S.w,S.h), p = d.data; let any = false;
  for(let i=0;i<p.length;i+=4){ const on = p[i+3]>8; if(on) any = true; p[i]=p[i+1]=p[i+2]=on?255:0; p[i+3]=255; }
  if(!any) return null; const c = document.createElement('canvas'); c.width=S.w; c.height=S.h; c.getContext('2d').putImageData(d,0,0); return c.toDataURL('image/png'); }
function badge(){ const b = root.querySelector('.mc-badge'); if(!b) return;
  if(!S.img){ b.style.display = 'none'; return; }
  b.style.display = 'flex';
  const on = !!S.hasMask;
  b.classList.toggle('on', on); b.classList.toggle('off', !on);
  b.querySelector('.mc-badge-t').textContent = on ? 'маска ✓ — зміниться тільки червоне' : 'без маски — зміниться весь кадр'; }
function push(){ clearTimeout(S.t); S.t = setTimeout(() => {
  const m = exportMask(); S.hasMask = !!m;
  props.value = JSON.stringify(S.img ? {image:S.img, mask:m, w:S.w, h:S.h} : {image:null, mask:null, w:0, h:0});
  if (typeof lastSeenImage !== 'undefined') lastSeenImage = S.img;   // власний запис — не перезавантажувати
  badge(); trigger('change'); }, 150); }

function loadFromURL(url){ const im = new Image(); im.onload = () => {
  let w = im.naturalWidth, h = im.naturalHeight, k = Math.min(1, MAXSIDE/Math.max(w,h)); w = Math.round(w*k); h = Math.round(h*k);
  [base,mask,las].forEach(c => { c.width = w; c.height = h; }); S.w = w; S.h = h;
  bctx.clearRect(0,0,w,h); bctx.drawImage(im,0,0,w,h);
  S.img = (k<1 || url.length>8e6) ? base.toDataURL('image/jpeg',0.93) : url;
  S.undo = []; S.redo = []; btnState(); stage.classList.add('has'); fit(); push(); };
  im.src = url; }
function loadFile(f){ if(!f || !f.type.startsWith('image/')) return; const r = new FileReader(); r.onload = () => loadFromURL(r.result); r.readAsDataURL(f); }
function clearAll(){ if(!S.img) return; mctx.clearRect(0,0,S.w,S.h);
  if(S.undo.length===0 && !exportMask()){ S.img = null; S.w = 0; stage.classList.remove('has'); }
  S.undo = []; S.redo = []; btnState(); push(); }

function stamp(x,y){ mctx.save(); mctx.globalCompositeOperation = S.tool==='eraser' ? 'destination-out' : 'source-over';
  mctx.fillStyle = '#ff2d2d'; mctx.beginPath(); mctx.arc(x,y,S.size/2,0,Math.PI*2); mctx.fill(); mctx.restore(); }
function seg(a,b){ mctx.save(); mctx.globalCompositeOperation = S.tool==='eraser' ? 'destination-out' : 'source-over';
  mctx.strokeStyle = '#ff2d2d'; mctx.lineWidth = S.size; mctx.lineCap = 'round'; mctx.lineJoin = 'round';
  mctx.beginPath(); mctx.moveTo(a[0],a[1]); mctx.lineTo(b[0],b[1]); mctx.stroke(); mctx.restore(); }
function lassoPreview(){ lctx.clearRect(0,0,S.w,S.h); if(S.pts.length<2) return; const lw = 2/S.s;
  lctx.lineWidth = lw; lctx.setLineDash([6/S.s,4/S.s]); lctx.strokeStyle = '#fff'; lctx.beginPath();
  S.pts.forEach((p,i) => i ? lctx.lineTo(p[0],p[1]) : lctx.moveTo(p[0],p[1])); lctx.stroke(); }
function cursorUpdate(e){ if(!S.img || S.tool==='lasso' || !S.hover){ cursor.style.display = 'none'; return; }
  const d = S.size*S.s; cursor.style.display = 'block'; cursor.style.width = cursor.style.height = d+'px';
  if(e){ const r = stage.getBoundingClientRect(); cursor.style.transform = 'translate('+(e.clientX-r.left-d/2)+'px,'+(e.clientY-r.top-d/2)+'px)'; } }

stage.addEventListener('pointerdown', e => {
  if(e.target.closest('.mc-pill')) return; stage.focus();
  if(!S.img){ if(e.button===0) file.click(); return; }
  if(e.button===1 || S.space){ S.pan = {x:e.clientX,y:e.clientY,tx:S.tx,ty:S.ty}; stage.setPointerCapture(e.pointerId); stage.classList.add('pan'); e.preventDefault(); return; }
  if(e.button!==0) return; stage.setPointerCapture(e.pointerId); snap(); S.drawing = true;
  const p = toImg(e);
  if(S.tool==='lasso'){ S.pts = [p]; } else { stamp(p[0],p[1]); S.last = p; } });
stage.addEventListener('pointermove', e => {
  S.hover = true; cursorUpdate(e);
  if(S.pan){ S.tx = S.pan.tx+e.clientX-S.pan.x; S.ty = S.pan.ty+e.clientY-S.pan.y; applyView(); return; }
  if(!S.drawing) return; const p = toImg(e);
  if(S.tool==='lasso'){ S.pts.push(p); lassoPreview(); } else { seg(S.last,p); S.last = p; } });
function endDraw(e){
  if(S.pan){ S.pan = null; stage.classList.remove('pan'); return; }
  if(!S.drawing) return; S.drawing = false;
  if(S.tool==='lasso'){ if(S.pts.length>2){ mctx.save(); mctx.fillStyle = '#ff2d2d'; mctx.beginPath();
      S.pts.forEach((p,i) => i ? mctx.lineTo(p[0],p[1]) : mctx.moveTo(p[0],p[1])); mctx.closePath(); mctx.fill(); mctx.restore(); }
    S.pts = []; lctx.clearRect(0,0,S.w,S.h); }
  push(); }
stage.addEventListener('pointerup', endDraw); stage.addEventListener('pointercancel', endDraw);
stage.addEventListener('pointerenter', () => { S.hover = true; }); stage.addEventListener('pointerleave', () => { S.hover = false; cursorUpdate(); });
stage.addEventListener('wheel', e => { if(!S.img) return; e.preventDefault(); const r = stage.getBoundingClientRect();
  zoomAt(e.deltaY<0 ? 1.12 : 1/1.12, e.clientX-r.left, e.clientY-r.top); }, {passive:false});
stage.addEventListener('dragover', e => { e.preventDefault(); stage.classList.add('drag'); });
stage.addEventListener('dragleave', () => stage.classList.remove('drag'));
stage.addEventListener('drop', e => { e.preventDefault(); stage.classList.remove('drag'); loadFile(e.dataTransfer.files[0]); });
file.addEventListener('change', () => { loadFile(file.files[0]); file.value = ''; });

root.addEventListener('click', e => { const t = e.target.closest('[data-tool]'); if(t){ setTool(t.dataset.tool); return; }
  const b = e.target.closest('[data-act]'); if(!b) return; const a = b.dataset.act;
  if(a==='open') file.click(); else if(a==='clear') clearAll(); else if(a==='undo') undo(); else if(a==='redo') redo();
  else if(a==='one'){ const [cx,cy] = stageCenter(); zoomAt(1/S.s, cx, cy); }
  else if(a==='zin'){ const [cx,cy] = stageCenter(); zoomAt(1.25,cx,cy); } else if(a==='zout'){ const [cx,cy] = stageCenter(); zoomAt(0.8,cx,cy); }
  else if(a==='full') toggleFull(); });
sizeEl.addEventListener('input', () => setSize(sizeEl.value));

function isFull(){ return document.fullscreenElement===root || root.classList.contains('mc-fs'); }
function toggleFull(){ if(isFull()){ if(document.fullscreenElement) document.exitFullscreen(); root.classList.remove('mc-fs'); setTimeout(fit,50); return; }
  if(root.requestFullscreen) root.requestFullscreen().catch(() => { root.classList.add('mc-fs'); setTimeout(fit,50); }); else { root.classList.add('mc-fs'); setTimeout(fit,50); } }
document.addEventListener('fullscreenchange', () => setTimeout(fit,50));

document.addEventListener('keydown', e => {
  const ae = document.activeElement; if(ae && /INPUT|TEXTAREA|SELECT/.test(ae.tagName) && ae.type!=='range') return;
  if(!S.hover && !isFull()) return; const k = e.key.toLowerCase();
  if(e.key==='Escape' && root.classList.contains('mc-fs')){ root.classList.remove('mc-fs'); setTimeout(fit,50); return; }
  if((e.ctrlKey||e.metaKey) && k==='z'){ e.preventDefault(); e.shiftKey ? redo() : undo(); return; }
  if((e.ctrlKey||e.metaKey) && k==='y'){ e.preventDefault(); redo(); return; }
  if(e.ctrlKey||e.metaKey||e.altKey) return;
  if(k==='b') setTool('brush'); else if(k==='e') setTool('eraser'); else if(k==='l') setTool('lasso');
  else if(e.key==='[') setSize(Math.max(4, S.size-(S.size>64?16:4))); else if(e.key===']') setSize(Math.min(256, S.size+(S.size>=64?16:4)));
  else if(e.code==='Space'){ S.space = true; stage.classList.add('pan'); e.preventDefault(); } });
document.addEventListener('keyup', e => { if(e.code==='Space'){ S.space = false; if(!S.pan) stage.classList.remove('pan'); } });
document.addEventListener('paste', e => { if(!S.hover) return; const it = [...(e.clipboardData?.items||[])].find(i => i.type.startsWith('image/')); if(it) loadFile(it.getAsFile()); });
new ResizeObserver(() => { if(S.img && !S.userZoomed) fit(); }).observe(stage);

setSize(64); setTool('brush'); btnState();
if(props.value){ try{ const v = JSON.parse(props.value); if(v.image) loadFromURL(v.image); lastSeenImage = v.image; }catch(_){} }
/* Прийом значення з Python (пн. 6): props.value змінює обробник на кшталт
   «Результат → на канвас». js_on_load виконується один раз, тому поллімо
   props.value і при зміні image ззовні викликаємо loadFromURL (маска скидається).
   Власні push() не тригерять перезавантаження: порівнюємо з lastSeenImage,
   який оновлюється і в push(). */
setInterval(() => {
  try { const v = typeof props.value === 'string' ? JSON.parse(props.value) : props.value;
    if (!v || !v.image) return;
    if (v.image !== lastSeenImage){ lastSeenImage = v.image; loadFromURL(v.image); }
  } catch(_){}
}, 400);
'''

def mask_canvas(height=480, **kw):
    """Створює компонент. height — висота полотна в px."""
    css = CSS.replace("var(--mc-h,480px)", f"{int(height)}px")
    return gr.HTML(value=json.dumps({"image": None, "mask": None, "w": 0, "h": 0}),
                   html_template=HTML, css_template=css, js_on_load=JS, apply_default_css=False,
                   padding=False, container=False, elem_classes=kw.pop("elem_classes", "fs-canvas"), **kw)

def _data_url_to_pil(u, mode):
    from PIL import Image
    if not u: return None
    return Image.open(io.BytesIO(base64.b64decode(u.split(",", 1)[1]))).convert(mode)

def decode_canvas(value):
    """JSON-рядок з компонента -> (PIL.Image RGB | None, PIL.Image 'L' маска | None)."""
    try: v = json.loads(value) if isinstance(value, str) else (value or {})
    except Exception: return None, None
    return _data_url_to_pil(v.get("image"), "RGB"), _data_url_to_pil(v.get("mask"), "L")
