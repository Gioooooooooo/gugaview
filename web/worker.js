// GugaView web worker: runs the GugaView emulator (Python) in Pyodide, off the page's main thread.
// Every file the visitor drops stays in this browser tab; nothing is uploaded anywhere.
const PYODIDE = "https://cdn.jsdelivr.net/pyodide/v0.27.7/full/";
let py = null, api = null;

function post(msg) { self.postMessage(msg); }
function status(text, progress) { post({ t: "status", text, progress }); }

async function init() {
  status("Downloading the Python runtime (about 10 MB, once)…", 0.05);
  importScripts(PYODIDE + "pyodide.js");
  py = await loadPyodide({ indexURL: PYODIDE });
  status("Loading the decrypter…", 0.55);
  await py.loadPackage("pycryptodome");
  status("Loading GugaView…", 0.8);
  const res = await fetch("gugaview.json");
  if (!res.ok) throw new Error("could not load gugaview.json (" + res.status + ")");
  const files = await res.json();
  for (const [path, text] of Object.entries(files)) {
    const full = "/app/" + path;
    py.FS.mkdirTree(full.slice(0, full.lastIndexOf("/")));
    py.FS.writeFile(full, text);
  }
  py.runPython("import sys\nsys.path.insert(0, '/app')\n");
  py.FS.mkdirTree("/work");
  api = py.pyimport("api");
  status("Ready", 1);
  return { buttons: JSON.parse(api.button_bits()) };
}

const handlers = {
  init,
  eboot({ data }) {
    py.FS.writeFile("/work/EBOOT.elf", new Uint8Array(data));
    return JSON.parse(api.set_eboot());
  },
  keys({ text }) { return api.set_keys(text); },
  games() { return JSON.parse(api.games()); },
  load({ name, data, game }) {
    py.FS.writeFile("/work/in.bin", new Uint8Array(data));
    return JSON.parse(api.load(name, "/work/in.bin", game || null));
  },
  step({ n, mask }) {
    const t0 = performance.now();
    const json = api.step(n, mask);
    return { json, ms: (performance.now() - t0) / Math.max(1, n) };
  },
};

self.onmessage = async (e) => {
  const { id, t, ...args } = e.data;
  try {
    const value = await handlers[t](args);
    post({ id, ok: true, value });
  } catch (err) {
    let msg = String(err && err.message || err);
    const m = msg.match(/(\w+Error: [^\n]+)\s*$/);   // last line of a Python traceback
    if (m) msg = m[1];
    post({ id, ok: false, error: msg });
  }
};
