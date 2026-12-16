// WebView's asset loader serves page requests, but not importScripts inside workers.
// Initialize on demand so opening a saved draft or connecting doesn't load Python.
let engine;
async function start() {
  const python = await loadPyodide({ indexURL: new URL('python/', self.location).href });
  // The shared caption module imports urllib's HTTPS handler even for bundled fonts.
  await python.loadPackage(['pillow', 'numpy', 'pydantic', 'platformdirs', 'ssl']);
  python.unpackArchive(await (await fetch('engine.zip')).arrayBuffer(), 'zip');
  return python.runPython('from phone import render\nrender');
}
async function renderPNG(photo, recipe) {
  try {
    const render = await (engine ??= start());
    const bytes = render(new Uint8Array(await photo.arrayBuffer()), JSON.stringify(recipe));
    try {
      return new Blob([bytes.toJs()], { type: 'image/png' });
    } finally { bytes.destroy(); }
  } catch (error) {
    const reason = error.message.match(/EngineError: ([^\n]+)/)?.[1];
    throw new Error(reason || 'Cannot render this image. Try a smaller photo or restart BadShop.');
  }
}
