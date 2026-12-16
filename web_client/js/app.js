import { EfmWebClient } from "./protocol.js";
import { WebBluetoothTransport, WebSerialTransport } from "./transport.js";

const els = {
  transportKind: document.getElementById("transportKind"),
  baudRate: document.getElementById("baudRate"),
  btnConnect: document.getElementById("btnConnect"),
  driveSelect: document.getElementById("driveSelect"),
  boardBadge: document.getElementById("boardBadge"),
  cwdLabel: document.getElementById("cwdLabel"),
  btnUp: document.getElementById("btnUp"),
  btnRefresh: document.getElementById("btnRefresh"),
  btnMkdir: document.getElementById("btnMkdir"),
  filePicker: document.getElementById("filePicker"),
  btnUploadTrigger: document.getElementById("btnUploadTrigger"),
  dropZone: document.getElementById("dropZone"),
  fileTableBody: document.getElementById("fileTableBody"),
  xferProgress: document.getElementById("xferProgress"),
  consoleOut: document.getElementById("consoleOut"),
  consoleIn: document.getElementById("consoleIn"),
  btnSendConsole: document.getElementById("btnSendConsole"),
  btnClearConsole: document.getElementById("btnClearConsole"),
  offlineBadge: document.getElementById("offlineBadge"),
  btnInstallPwa: document.getElementById("btnInstallPwa"),
  editorPath: document.getElementById("editorPath"),
  editorText: document.getElementById("editorText"),
  btnSaveEditor: document.getElementById("btnSaveEditor"),
  btnLoadDiag: document.getElementById("btnLoadDiag"),
  healthOut: document.getElementById("healthOut"),
  otaPath: document.getElementById("otaPath"),
  btnFlashOta: document.getElementById("btnFlashOta"),
  statusBar: document.getElementById("statusBar"),
};

let client = null;
let currentDir = "sd0:/";
let deferredInstallPrompt = null;

function setStatus(msg) {
  els.statusBar.textContent = msg;
}

function fmtSize(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function joinChild(base, name) {
  return base.endsWith("/") ? `${base}${name}` : `${base}/${name}`;
}

function setConnectedUi(connected) {
  els.btnConnect.textContent = connected ? "Disconnect" : "Connect";
  els.btnConnect.className = connected ? "danger" : "primary";
  for (const el of [
    els.driveSelect,
    els.btnUp,
    els.btnRefresh,
    els.btnMkdir,
    els.btnUploadTrigger,
    els.consoleIn,
    els.btnSendConsole,
    els.btnLoadDiag,
    els.btnFlashOta,
  ]) {
    el.disabled = !connected;
  }
  if (!connected) {
    els.btnSaveEditor.disabled = true;
    els.boardBadge.textContent = "Disconnected";
    els.fileTableBody.innerHTML = "";
  }
}

async function refreshDir(path = currentDir) {
  if (!client) return;
  currentDir = path;
  els.cwdLabel.textContent = currentDir;
  const entries = await client.listDir(currentDir);
  entries.sort((a, b) => Number(b.isDir) - Number(a.isDir) || a.name.localeCompare(b.name));
  els.fileTableBody.innerHTML = "";
  for (const ent of entries) {
    const tr = document.createElement("tr");
    tr.className = "link-row";
    const full = joinChild(currentDir, ent.name);

    const tdName = document.createElement("td");
    tdName.textContent = (ent.isDir ? "📁 " : "📄 ") + ent.name;
    tdName.onclick = () => {
      if (ent.isDir) void refreshDir(full);
    };

    const tdSize = document.createElement("td");
    tdSize.textContent = ent.isDir ? "<DIR>" : fmtSize(ent.size);

    const tdAct = document.createElement("td");
    if (!ent.isDir) {
      const bDl = document.createElement("button");
      bDl.textContent = "⬇";
      bDl.title = "Download";
      bDl.onclick = () => void downloadItem(full, ent.name);
      tdAct.appendChild(bDl);

      const bEd = document.createElement("button");
      bEd.textContent = "✎";
      bEd.title = "Edit";
      bEd.onclick = () => void editItem(full);
      tdAct.appendChild(bEd);
    }
    const bRn = document.createElement("button");
    bRn.textContent = "Rename";
    bRn.onclick = async () => {
      const n = prompt("New name:", ent.name);
      if (n && n !== ent.name) {
        await client.renameMove(full, joinChild(currentDir, n));
        await refreshDir();
      }
    };
    tdAct.appendChild(bRn);

    const bRm = document.createElement("button");
    bRm.textContent = "🗑";
    bRm.onclick = async () => {
      if (confirm(`Delete '${ent.name}'?`)) {
        await client.deletePath(full);
        await refreshDir();
      }
    };
    tdAct.appendChild(bRm);

    tr.append(tdName, tdSize, tdAct);
    els.fileTableBody.appendChild(tr);
  }
}

async function downloadItem(remotePath, name) {
  setStatus(`Downloading: ${remotePath}`);
  const bytes = await client.downloadBytes(remotePath, (done, tot) => {
    els.xferProgress.value = tot > 0 ? Math.round((done / tot) * 100) : 0;
  });
  const blob = new Blob([bytes]);
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = name;
  a.click();
  setStatus(`Downloaded: ${name} (${fmtSize(bytes.length)})`);
}

async function editItem(remotePath) {
  const bytes = await client.downloadBytes(remotePath);
  els.editorPath.textContent = remotePath;
  els.editorText.value = new TextDecoder().decode(bytes);
  els.btnSaveEditor.disabled = false;
  activateTab("editor");
}

async function uploadFiles(fileList) {
  if (!client || !fileList.length) return;
  for (const file of fileList) {
    const buf = new Uint8Array(await file.arrayBuffer());
    const dst = joinChild(currentDir, file.name);
    setStatus(`Uploading: ${file.name} -> ${dst}`);
    await client.uploadBytes(dst, buf, (done, tot) => {
      els.xferProgress.value = tot > 0 ? Math.round((done / tot) * 100) : 100;
    });
  }
  await refreshDir();
  setStatus("Upload complete.");
}

function activateTab(tabId) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabId);
  });
  document.querySelectorAll(".tab-pane").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tabId}`);
  });
}

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.onclick = () => activateTab(btn.dataset.tab);
});

els.btnConnect.onclick = async () => {
  if (client) {
    await client.close();
    client = null;
    setConnectedUi(false);
    setStatus("Disconnected.");
    return;
  }
  try {
    const tr =
      els.transportKind.value === "ble"
        ? new WebBluetoothTransport()
        : new WebSerialTransport(Number(els.baudRate.value));
    client = new EfmWebClient(tr);
    client.onLog = (m) => {
      els.consoleOut.textContent += `[${m.level}] ${m.text}\n`;
      if (els.consoleOut.textContent.length > 50000) {
        els.consoleOut.textContent = els.consoleOut.textContent.slice(-40000);
      }
      els.consoleOut.scrollTop = els.consoleOut.scrollHeight;
    };
    client.onDisconnect = () => {
      client = null;
      setConnectedUi(false);
      setStatus("Device connection lost.");
    };

    const caps = await client.connect();
    els.driveSelect.innerHTML = "";
    for (const d of caps.drives) {
      const opt = document.createElement("option");
      opt.value = d;
      opt.textContent = d;
      els.driveSelect.appendChild(opt);
    }
    currentDir = `${caps.drives[0] || "sd0:"}/`;
    els.boardBadge.textContent = `${caps.boardName} v${caps.fwVersion}`;
    setConnectedUi(true);
    setStatus(`Connected: ${caps.boardName}`);
    await refreshDir(currentDir);
  } catch (err) {
    client = null;
    setConnectedUi(false);
    setStatus(`Connection error: ${err.message}`);
  }
};

els.driveSelect.onchange = () => void refreshDir(`${els.driveSelect.value}/`);
els.btnRefresh.onclick = () => void refreshDir();
els.btnUp.onclick = () => {
  const [drv, rest = "/"] = currentDir.split(":", 2);
  const parts = rest.split("/").filter(Boolean);
  parts.pop();
  void refreshDir(`${drv}:/${parts.join("/")}`);
};
els.btnMkdir.onclick = async () => {
  const name = prompt("New folder name:");
  if (name) {
    await client.mkdir(joinChild(currentDir, name));
    await refreshDir();
  }
};
els.btnUploadTrigger.onclick = () => els.filePicker.click();
els.filePicker.onchange = () => void uploadFiles([...els.filePicker.files]);
els.dropZone.ondragover = (e) => {
  e.preventDefault();
  els.dropZone.classList.add("dragover");
};
els.dropZone.ondragleave = () => els.dropZone.classList.remove("dragover");
els.dropZone.ondrop = (e) => {
  e.preventDefault();
  els.dropZone.classList.remove("dragover");
  void uploadFiles([...e.dataTransfer.files]);
};

els.btnSendConsole.onclick = async () => {
  const txt = els.consoleIn.value.trim();
  if (txt && client) {
    els.consoleIn.value = "";
    await client.sendConsoleInput(txt);
  }
};
els.consoleIn.onkeydown = (e) => {
  if (e.key === "Enter") void els.btnSendConsole.click();
};
els.btnClearConsole.onclick = () => {
  els.consoleOut.textContent = "";
};

els.btnSaveEditor.onclick = async () => {
  const p = els.editorPath.textContent;
  if (!client || !p.includes(":")) return;
  await client.uploadBytes(p, new TextEncoder().encode(els.editorText.value));
  setStatus(`Saved: ${p}`);
  await refreshDir();
};

function updateOnlineBadge() {
  if (!els.offlineBadge) return;
  if (navigator.onLine) {
    els.offlineBadge.textContent = "PWA Offline Ready";
    els.offlineBadge.classList.remove("offline");
  } else {
    els.offlineBadge.textContent = "Offline Mode";
    els.offlineBadge.classList.add("offline");
  }
}

window.addEventListener("online", updateOnlineBadge);
window.addEventListener("offline", updateOnlineBadge);
window.addEventListener("beforeinstallprompt", (ev) => {
  ev.preventDefault();
  deferredInstallPrompt = ev;
  if (els.btnInstallPwa) els.btnInstallPwa.hidden = false;
});
if (els.btnInstallPwa) {
  els.btnInstallPwa.onclick = async () => {
    if (!deferredInstallPrompt) return;
    deferredInstallPrompt.prompt();
    await deferredInstallPrompt.userChoice;
    deferredInstallPrompt = null;
    els.btnInstallPwa.hidden = true;
  };
}
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("./sw.js").catch(() => {});
}
updateOnlineBadge();

els.btnLoadDiag.onclick = async () => {
  const diag = await client.diagInfo();
  els.healthOut.textContent = JSON.stringify(diag, null, 2);
};

els.btnFlashOta.onclick = async () => {
  const rpath = els.otaPath.value.trim();
  if (!rpath || !confirm(`Flash ${rpath} over OTA to the device?`)) return;
  const res = await client.otaFlash(rpath, true, (d, t) => {
    els.xferProgress.value = t > 0 ? Math.round((d / t) * 100) : 0;
  });
  setStatus(`OTA complete (${fmtSize(res.flashedBytes)})`);
};
