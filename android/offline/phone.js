'use strict';
const $ = selector => document.querySelector(selector);
const form = $('form');
const file = $('input[type=file]');
const preview = $('img');
let draft;
let busy = false;

// Keep source, controls and applied pixels in one transaction, never a file URI.
const database = new Promise((resolve, reject) => {
  const open = indexedDB.open('badshop-phone', 1);
  open.onupgradeneeded = () => open.result.createObjectStore('local');
  open.onsuccess = () => resolve(open.result);
  open.onerror = () => reject(open.error);
});
async function store(operation) {
  const db = await database;
  return new Promise((resolve, reject) => {
    const tx = db.transaction('local', 'readwrite');
    const request = operation(tx.objectStore('local'));
    tx.oncomplete = () => resolve(request.result);
    tx.onabort = () => reject(tx.error);
  });
}
function settings() {
  const values = Object.fromEntries(new FormData(form));
  values.level = Number(values.level);
  return values;
}
function update() {
  $('#pick').disabled = $('#sample').disabled = busy;
  $('fieldset').disabled = busy || !draft;
  $('output').value = $('#fry').value === '0' ? 'Off' : `${$('#fry').value} / 5`;
  const dirty = draft && !busy && JSON.stringify(settings()) !== JSON.stringify(draft.recipe);
  $('#save').disabled = busy || !draft || dirty;
  $('[role=status]').textContent = busy ? 'Working on this phone…' : dirty ? 'Apply edits before saving.' :
    draft ? 'Draft saved on this phone.' : 'JPEG, PNG or WebP · up to 20 MP / 20 MiB';
}
function show(next) {
  draft = next;
  if (preview.src) URL.revokeObjectURL(preview.src);
  preview.hidden = !draft;
  $('#empty').hidden = !!draft;
  $('#size').textContent = '';
  if (!draft) HTMLFormElement.prototype.reset.call(form);
  if (draft) {
    for (const [key, value] of Object.entries(draft.recipe)) form.elements.namedItem(key).value = value;
    preview.src = URL.createObjectURL(draft.result);
  } else preview.removeAttribute('src');
}
preview.onload = () => { $('#size').textContent = `${preview.naturalWidth} × ${preview.naturalHeight}`; };
async function run(task) {
  if (busy) return;
  busy = true;
  const alert = $('[role=alert]');
  alert.hidden = true;
  update();
  try { await task(); }
  catch (error) {
    alert.textContent = error.message || 'Cannot save the draft. Check free space on this phone.';
    alert.hidden = false;
  } finally { busy = false; update(); }
}
async function render(photo, recipe) {
  if (photo.size > 20 * 1024 * 1024) throw new Error('Choose an image up to 20 MiB.');
  const result = await renderPNG(photo, recipe);
  const next = { source: photo === draft?.source ? photo : result, result, recipe };
  await store(table => table.put(next, 'draft'));
  show(next);
  window.scrollTo(0, 0);
}
const defaults = { headline: '', punchline: '', style: 'impact', filter: '', level: 0 };
file.onchange = () => {
  const photo = file.files[0];
  file.value = '';
  if (photo) run(() => render(photo, defaults));
};
$('#pick').onclick = () => file.click();
$('#sample').onclick = () => run(async () => render(await (await fetch('pigeon.png')).blob(), defaults));
form.oninput = update;
form.onsubmit = event => {
  event.preventDefault();
  const recipe = settings();
  run(() => render(draft.source, recipe));
};
$('#reset').onclick = () => run(() => render(draft.source, defaults));
$('#clear').onclick = () => {
  if (confirm('Delete this local photo and its edits?')) run(async () => {
    await store(table => table.delete('draft'));
    show(null);
  });
};
$('#save').onclick = () => run(async () => {
  if (window.BadShopSave) {
    window.BadShopSave.postMessage('badshop.png');
    window.BadShopSave.postMessage(await draft.result.arrayBuffer());
  } else {
    const link = document.createElement('a');
    link.download = 'badshop.png';
    link.href = preview.src;
    link.click();
  }
});
run(async () => show(await store(table => table.get('draft'))));
