const $ = (s) => document.querySelector(s);
let currentPath = "/";
let allItems = [];
let filteredItems = [];
let selectedPaths = new Set();
let viewMode = "grid";
let sortBy = "name";
let sortAsc = true;
let isReadOnly = Boolean(window.APP_CONFIG?.readOnly);
let isAdmin = Boolean(window.APP_CONFIG?.isAdmin);
let canWrite = Boolean(window.APP_CONFIG?.canWrite);
let previewItems = [];
let previewIndex = -1;
let currentPreviewItem = null;
let activeUploadXhr = null;
let dragDepth = 0;
let queuedPhotos = [];

function esc(value) {
  return String(value).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtSize(n) {
  if (n == null || n < 0) return "0 B";
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let i = -1;
  do { n /= 1024; i++; } while (n >= 1024 && i < units.length - 1);
  return `${n.toFixed(1)} ${units[i]}`;
}

function fmtDate(ts) {
  return ts ? new Date(ts * 1000).toLocaleString() : "";
}

function setMessage(text, error = false) {
  $("#message").textContent = text || "";
  $("#message").className = "message" + (error ? " error" : "");
}

function handleAuthExpired(status) {
  if (status === 401) {
    location.href = "/login";
    return true;
  }
  return false;
}

function apiUrl(path, params = {}) {
  const u = new URL(path, location.origin);
  Object.entries(params).forEach(([k, v]) => u.searchParams.set(k, v));
  return u;
}

function pathFromHash() {
  const raw = location.hash || "";
  if (raw.startsWith("#path=")) {
    try {
      return decodeURIComponent(raw.slice(6)) || "/";
    } catch {
      return "/";
    }
  }
  return "/";
}

function applyReadOnlyUI() {
  const roleBadge = $("#roleBadge");
  if (roleBadge) {
    roleBadge.textContent = isAdmin ? "Admin" : "Download Only";
    roleBadge.className = "role-pill " + (isAdmin ? "admin" : "viewer");
  }
  $("#readonlyBadge").classList.toggle("hidden", !isReadOnly);
  const atRoot = currentPath === "/";
  const writableHere = canWrite && !atRoot;
  $("#newFolderBtn").classList.toggle("hidden", !writableHere);
  $("#cameraBtn").classList.toggle("hidden", !writableHere);
  $("#uploadPhotosBtn").classList.toggle("hidden", !writableHere);
  $("#uploadBtn").classList.toggle("hidden", !writableHere);
  $("#mobileUploadBar").classList.toggle("hidden", !writableHere);
  $("#adminRootHint").classList.toggle("hidden", !(canWrite && atRoot));
  $("#batchDeleteBtn").classList.toggle("hidden", !canWrite);
}

async function loadFolder(path, { updateHash = true } = {}) {
  setMessage("Loading…");
  try {
    const response = await fetch(apiUrl("/api/list", { path }));
    if (handleAuthExpired(response.status)) return;
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Unable to load folder.");
    currentPath = data.path;
    isReadOnly = Boolean(data.read_only);
    if (typeof data.is_admin === "boolean") isAdmin = data.is_admin;
    if (typeof data.can_write === "boolean") canWrite = data.can_write;
    else canWrite = isAdmin && !isReadOnly;
    allItems = data.items || [];
    selectedPaths.clear();
    if (updateHash) {
      const targetHash = "#path=" + encodeURIComponent(currentPath);
      if (location.hash !== targetHash) {
        location.hash = targetHash;
      }
    }
    applyReadOnlyUI();
    renderBreadcrumbs();
    renderItems();
    setMessage("");
  } catch (e) {
    setMessage(e.message, true);
  }
}

function renderBreadcrumbs() {
  const pieces = currentPath.split("/").filter(Boolean);
  let html = `<button class="crumb ${pieces.length === 0 ? "current" : ""}" data-path="/">Drives</button>`;
  let built = "";
  pieces.forEach((p, i) => {
    built += "/" + p;
    html += `<span class="muted">›</span><button class="crumb ${i === pieces.length - 1 ? "current" : ""}" data-path="${esc(built)}">${esc(p)}</button>`;
  });
  $("#breadcrumbs").innerHTML = html;
  $("#breadcrumbs").querySelectorAll("button").forEach((b) =>
    b.addEventListener("click", () => loadFolder(b.dataset.path))
  );
}

function iconFor(item) {
  if (item.kind === "drive") return "💽";
  if (item.kind === "folder") return "📁";
  if (item.kind === "video") return "🎬";
  if (item.kind === "audio") return "🎵";
  if (item.kind === "pdf") return "📕";
  if (item.kind === "text") return "📝";
  const ext = item.extension || "";
  if ([".doc", ".docx", ".odt"].includes(ext)) return "📘";
  if ([".xls", ".xlsx", ".csv"].includes(ext)) return "📗";
  if ([".zip", ".rar", ".7z"].includes(ext)) return "🗜️";
  return "📄";
}

function sortItems(items) {
  const dir = sortAsc ? 1 : -1;
  return [...items].sort((a, b) => {
    if (Boolean(a.is_dir) !== Boolean(b.is_dir)) return a.is_dir ? -1 : 1;
    if (sortBy === "size") {
      return ((a.size || 0) - (b.size || 0)) * dir || a.name.localeCompare(b.name, undefined, { sensitivity: "base" });
    }
    if (sortBy === "modified") {
      return ((a.modified || 0) - (b.modified || 0)) * dir || a.name.localeCompare(b.name, undefined, { sensitivity: "base" });
    }
    if (sortBy === "kind") {
      return (a.kind || "").localeCompare(b.kind || "") * dir || a.name.localeCompare(b.name, undefined, { sensitivity: "base" });
    }
    return a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: "base" }) * dir;
  });
}

function updateBatchBar() {
  const count = selectedPaths.size;
  $("#batchBar").classList.toggle("hidden", count === 0 || currentPath === "/");
  $("#selectedCount").textContent = `${count} selected`;
  applyReadOnlyUI();
}

function isPreviewable(item) {
  return ["image", "video", "audio", "pdf", "text"].includes(item.kind);
}

function renderItems() {
  const query = $("#search").value.toLowerCase().trim();
  filteredItems = sortItems(allItems.filter((i) => i.name.toLowerCase().includes(query)));
  const content = $("#content");
  content.className = viewMode === "grid" ? "grid-view" : "list-view";

  content.innerHTML = filteredItems.map((item) => {
    const isImage = item.kind === "image";
    const isDrive = item.kind === "drive";
    const isSelected = selectedPaths.has(item.path);
    const thumb = isImage
      ? `<img loading="lazy" src="${apiUrl("/api/thumbnail", { path: item.path })}" alt="">`
      : `<span class="file-symbol">${iconFor(item)}</span>`;

    let displayName = item.name;
    let meta = "";
    let driveMeter = "";
    if (isDrive) {
      if (item.label) displayName = `${item.name} (${item.label})`;
      if (item.total_bytes > 0) {
        const usedPct = Math.min(100, Math.max(0, Math.round(((item.total_bytes - item.free_bytes) / item.total_bytes) * 100)));
        meta = `${fmtSize(item.free_bytes)} free / ${fmtSize(item.total_bytes)}`;
        driveMeter = `<div class="drive-meter" title="${usedPct}% used"><div class="drive-meter-fill" style="width:${usedPct}%"></div></div>`;
      } else {
        meta = "Drive";
      }
    } else {
      meta = item.is_dir ? "Folder" : `${fmtSize(item.size)} · ${fmtDate(item.modified)}`;
    }

    const action = item.is_dir
      ? `data-open="${esc(item.path)}"`
      : (isPreviewable(item) ? `data-preview="${esc(item.path)}"` : `data-download="${esc(item.path)}"`);

    const checkbox = isDrive
      ? ""
      : `<input type="checkbox" class="item-check" data-select="${esc(item.path)}" ${isSelected ? "checked" : ""} aria-label="Select ${esc(item.name)}">`;

    const writeBtns = canWrite
      ? `<button title="Rename" data-rename="${esc(item.path)}">✎</button><button title="Delete" data-delete="${esc(item.path)}">×</button>`
      : "";

    const menu = isDrive
      ? ""
      : `<div class="item-menu">
          <button title="${item.is_dir ? "Download folder as ZIP" : "Download file"}" data-download="${esc(item.path)}">↓</button>
          ${writeBtns}
        </div>`;

    return `<article class="item ${isSelected ? "selected" : ""}">
      ${checkbox}
      <div class="thumb" ${action}>${thumb}</div>
      <div class="item-info"><div class="item-name" ${action} title="${esc(displayName)}">${esc(displayName)}</div><div class="item-meta">${esc(meta)}</div>${driveMeter}</div>
      ${menu}
    </article>`;
  }).join("");

  $("#empty").classList.toggle("hidden", filteredItems.length !== 0);
  $("#itemCount").textContent = `${filteredItems.length} item${filteredItems.length === 1 ? "" : "s"}`;
  updateBatchBar();

  content.querySelectorAll("[data-select]").forEach((cb) =>
    cb.addEventListener("change", () => {
      const p = cb.dataset.select;
      if (cb.checked) selectedPaths.add(p);
      else selectedPaths.delete(p);
      cb.closest(".item")?.classList.toggle("selected", cb.checked);
      updateBatchBar();
    })
  );
  content.querySelectorAll("[data-open]").forEach((el) =>
    el.addEventListener("click", () => loadFolder(el.dataset.open))
  );
  content.querySelectorAll("[data-preview]").forEach((el) =>
    el.addEventListener("click", () => openPreviewByPath(el.dataset.preview))
  );
  content.querySelectorAll("[data-download]").forEach((el) =>
    el.addEventListener("click", () => downloadFile(el.dataset.download))
  );
  content.querySelectorAll("[data-rename]").forEach((el) =>
    el.addEventListener("click", () => renameItem(el.dataset.rename))
  );
  content.querySelectorAll("[data-delete]").forEach((el) =>
    el.addEventListener("click", () => deleteItem(el.dataset.delete))
  );
}

function resetPreviewElements() {
  const img = $("#previewImage");
  const vid = $("#previewVideo");
  const aud = $("#previewAudio");
  const pdf = $("#previewPdf");
  const txt = $("#previewText");

  img.classList.add("hidden");
  img.src = "";

  vid.pause();
  vid.classList.add("hidden");
  vid.removeAttribute("src");
  vid.load();

  aud.pause();
  aud.classList.add("hidden");
  aud.removeAttribute("src");
  aud.load();

  pdf.classList.add("hidden");
  pdf.src = "about:blank";

  txt.classList.add("hidden");
  txt.textContent = "";
}

function openPreviewByPath(path) {
  previewItems = filteredItems.filter((i) => !i.is_dir && isPreviewable(i));
  previewIndex = previewItems.findIndex((i) => i.path === path);
  if (previewIndex === -1) return;
  renderPreviewAtIndex();
}

async function renderPreviewAtIndex() {
  if (previewIndex < 0 || previewIndex >= previewItems.length) return;
  const item = previewItems[previewIndex];
  currentPreviewItem = item;
  resetPreviewElements();

  $("#previewName").textContent = item.name;
  $("#previewCounter").textContent = previewItems.length > 1 ? `${previewIndex + 1} / ${previewItems.length}` : "";
  $("#previewPrev").classList.toggle("hidden", previewItems.length <= 1);
  $("#previewNext").classList.toggle("hidden", previewItems.length <= 1);
  $("#previewModal").classList.remove("hidden");

  const previewUrl = apiUrl("/api/preview", { path: item.path });
  if (item.kind === "image") {
    $("#previewImage").src = previewUrl;
    $("#previewImage").classList.remove("hidden");
  } else if (item.kind === "video") {
    const vid = $("#previewVideo");
    vid.src = previewUrl;
    vid.classList.remove("hidden");
  } else if (item.kind === "audio") {
    const aud = $("#previewAudio");
    aud.src = previewUrl;
    aud.classList.remove("hidden");
  } else if (item.kind === "pdf") {
    const pdf = $("#previewPdf");
    pdf.src = previewUrl;
    pdf.classList.remove("hidden");
  } else if (item.kind === "text") {
    const txt = $("#previewText");
    txt.textContent = "Loading text preview…";
    txt.classList.remove("hidden");
    try {
      const res = await fetch(apiUrl("/api/preview_text", { path: item.path }));
      if (handleAuthExpired(res.status)) return;
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Unable to preview text.");
      if (currentPreviewItem?.path !== item.path) return;
      txt.textContent = data.content + (data.truncated ? "\n\n--- Preview truncated at 512 KB. Click Download for full file. ---" : "");
    } catch (e) {
      txt.textContent = e.message;
    }
  }
}

function stepPreview(delta) {
  if (previewItems.length <= 1) return;
  previewIndex = (previewIndex + delta + previewItems.length) % previewItems.length;
  renderPreviewAtIndex();
}

function closePreview() {
  $("#previewModal").classList.add("hidden");
  currentPreviewItem = null;
  resetPreviewElements();
}

$("#previewPrev").addEventListener("click", () => stepPreview(-1));
$("#previewNext").addEventListener("click", () => stepPreview(1));
$("#previewDownloadBtn").addEventListener("click", () => {
  if (currentPreviewItem) {
    location.href = apiUrl("/api/download", { path: currentPreviewItem.path });
  }
});
$("#previewModal").addEventListener("click", (e) => {
  if (e.target.dataset.close) closePreview();
});
document.addEventListener("keydown", (e) => {
  if ($("#previewModal").classList.contains("hidden")) return;
  if (e.key === "Escape") closePreview();
  else if (e.key === "ArrowLeft") stepPreview(-1);
  else if (e.key === "ArrowRight") stepPreview(1);
});

function downloadFile(path) {
  const item = allItems.find((i) => i.path === path);
  const name = path.split("/").filter(Boolean).pop() || "selected item";
  const description = item?.is_dir ? " and all its contents as a ZIP archive" : "";
  if (!confirm(`Download "${name}"${description}?`)) return;
  location.href = apiUrl("/api/download", { path });
}

async function postForm(url, values) {
  const body = new FormData();
  body.append("_csrf", window.APP_CONFIG.csrf);
  Object.entries(values).forEach(([k, v]) => body.append(k, v));
  const res = await fetch(url, { method: "POST", body });
  if (handleAuthExpired(res.status)) {
    throw new Error("Session expired. Redirecting to sign in…");
  }
  const data = await res.json().catch(() => ({ error: "Unexpected server response." }));
  if (!res.ok) throw new Error(data.error || "Request failed.");
  return data;
}

async function renameItem(path) {
  const old = path.split("/").pop();
  const name = prompt("Enter the new name:", old);
  if (!name || name === old) return;
  try {
    await postForm("/api/rename", { path, name });
    setMessage("Renamed successfully.");
    await loadFolder(currentPath, { updateHash: false });
  } catch (e) {
    setMessage(e.message, true);
  }
}

async function deleteItem(path) {
  const name = path.split("/").pop();
  if (!confirm(`Delete "${name}"? Folders can only be deleted when empty.`)) return;
  try {
    await postForm("/api/delete", { path });
    setMessage("Deleted.");
    await loadFolder(currentPath, { updateHash: false });
  } catch (e) {
    setMessage(e.message, true);
  }
}

$("#selectAllBtn").addEventListener("click", () => {
  filteredItems.forEach((i) => {
    if (i.kind !== "drive") selectedPaths.add(i.path);
  });
  renderItems();
});
$("#clearSelBtn").addEventListener("click", () => {
  selectedPaths.clear();
  renderItems();
});
$("#batchDownloadBtn").addEventListener("click", () => {
  const paths = [...selectedPaths];
  if (!paths.length) return;
  const form = document.createElement("form");
  form.method = "POST";
  form.action = "/api/download_batch";
  form.style.display = "none";

  const csrfInput = document.createElement("input");
  csrfInput.type = "hidden";
  csrfInput.name = "_csrf";
  csrfInput.value = window.APP_CONFIG.csrf;
  form.appendChild(csrfInput);

  paths.forEach((p) => {
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = "paths";
    input.value = p;
    form.appendChild(input);
  });

  document.body.appendChild(form);
  form.submit();
  form.remove();
  setMessage(`Started ZIP download for ${paths.length} selected item(s).`);
});

$("#batchDeleteBtn").addEventListener("click", async () => {
  const paths = [...selectedPaths];
  if (!paths.length) return;
  if (!confirm(`Delete ${paths.length} selected item(s)? Folders are deleted only when empty.`)) return;
  try {
    const res = await fetch("/api/delete_batch", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": window.APP_CONFIG.csrf,
      },
      body: JSON.stringify({ paths }),
    });
    if (handleAuthExpired(res.status)) return;
    const data = await res.json().catch(() => ({ error: "Delete failed." }));
    if (!res.ok) throw new Error(data.error || "Delete failed.");
    const msg = `Deleted ${data.deleted.length} item(s).` + (data.errors?.length ? ` (${data.errors.length} failed)` : "");
    setMessage(msg, Boolean(data.errors?.length && !data.deleted.length));
    await loadFolder(currentPath, { updateHash: false });
  } catch (e) {
    setMessage(e.message, true);
  }
});

$("#newFolderBtn").addEventListener("click", async () => {
  const name = prompt("New folder name:");
  if (!name) return;
  try {
    await postForm("/api/mkdir", { path: currentPath, name });
    setMessage("Folder created.");
    await loadFolder(currentPath, { updateHash: false });
  } catch (e) {
    setMessage(e.message, true);
  }
});

function uploadFiles(fileList, { subfolder = "", autoRename = false, customNames = null } = {}) {
  const files = [...fileList];
  if (!files.length || currentPath === "/" || !canWrite) return;

  const body = new FormData();
  body.append("_csrf", window.APP_CONFIG.csrf);
  body.append("path", currentPath);
  if (subfolder) body.append("subfolder", subfolder);
  if (autoRename) body.append("auto_rename", "1");
  files.forEach((f, idx) => {
    const filename = customNames && customNames[idx] ? customNames[idx] : f.name;
    body.append("files", f, filename);
  });

  const progressBox = $("#uploadProgress");
  const fill = $("#uploadProgressFill");
  const status = $("#uploadStatus");
  progressBox.classList.remove("hidden");
  fill.style.width = "0%";
  status.textContent = `Uploading ${files.length} file(s)…`;
  setMessage("");

  const xhr = new XMLHttpRequest();
  activeUploadXhr = xhr;
  xhr.open("POST", "/api/upload");
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) {
      const pct = Math.round((e.loaded / e.total) * 100);
      fill.style.width = `${pct}%`;
      status.textContent = `Uploading ${files.length} file(s) — ${pct}% (${fmtSize(e.loaded)} / ${fmtSize(e.total)})`;
    }
  };
  xhr.onload = async () => {
    activeUploadXhr = null;
    progressBox.classList.add("hidden");
    if (handleAuthExpired(xhr.status)) return;
    let data = {};
    try { data = JSON.parse(xhr.responseText); } catch {}
    if (xhr.status >= 200 && xhr.status < 300) {
      const savedList = data.saved || [];
      setMessage(`Uploaded ${savedList.length} file(s): ${savedList.join(", ") || "Done"}`);
      const nextFolder = data.path || currentPath;
      await loadFolder(nextFolder, { updateHash: nextFolder !== currentPath });
    } else {
      const fallbackMsg = xhr.status === 413 ? "Upload exceeds the 2 GB request limit." : "Upload failed.";
      setMessage(data.error || fallbackMsg, true);
    }
    $("#fileInput").value = "";
  };
  xhr.onerror = () => {
    activeUploadXhr = null;
    progressBox.classList.add("hidden");
    setMessage("Network error during upload.", true);
    $("#fileInput").value = "";
  };
  xhr.onabort = () => {
    activeUploadXhr = null;
    progressBox.classList.add("hidden");
    setMessage("Upload cancelled.");
    $("#fileInput").value = "";
  };
  xhr.send(body);
}

function makePhotoUploadName(file, fromCamera, index) {
  const raw = file.name || "photo.jpg";
  const lower = raw.toLowerCase();
  const genericNames = new Set(["image.jpg", "image.jpeg", "image.png", "photo.jpg", "photo.jpeg", "img.jpg", "picture.jpg", "capture.jpg"]);
  if (fromCamera || genericNames.has(lower)) {
    const d = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const stamp = `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
    const dot = raw.lastIndexOf(".");
    const ext = dot >= 0 ? raw.slice(dot) : ".jpg";
    return `Photo_${stamp}_${index + 1}${ext}`;
  }
  return raw;
}

function clearPhotoQueue() {
  queuedPhotos.forEach((p) => URL.revokeObjectURL(p.url));
  queuedPhotos = [];
}

function closePhotoUploadModal() {
  $("#photoUploadModal").classList.add("hidden");
  clearPhotoQueue();
  $("#photoInput").value = "";
  $("#cameraInput").value = "";
}

function renderPhotoQueue() {
  const totalBytes = queuedPhotos.reduce((acc, p) => acc + (p.file.size || 0), 0);
  $("#photoModalTitle").textContent = `Upload ${queuedPhotos.length} Photo${queuedPhotos.length === 1 ? "" : "s"}`;
  $("#photoModalMeta").textContent = queuedPhotos.length ? fmtSize(totalBytes) : "";
  $("#photoDestPath").textContent = currentPath;
  $("#photoStartUploadBtn").disabled = queuedPhotos.length === 0;
  $("#photoStartUploadBtn").textContent = queuedPhotos.length
    ? `Upload ${queuedPhotos.length} Photo${queuedPhotos.length === 1 ? "" : "s"}`
    : "Upload Photos";

  const grid = $("#photoPreviewGrid");
  grid.innerHTML = queuedPhotos.map((p, idx) => `
    <div class="photo-queue-item">
      <img src="${p.url}" alt="${esc(p.uploadName)}">
      <span class="photo-queue-size">${esc(fmtSize(p.file.size))}</span>
      <button class="photo-queue-remove" type="button" data-remove-photo="${idx}" title="Remove">×</button>
    </div>
  `).join("");

  grid.querySelectorAll("[data-remove-photo]").forEach((btn) =>
    btn.addEventListener("click", () => {
      const idx = Number(btn.dataset.removePhoto);
      const removed = queuedPhotos.splice(idx, 1);
      removed.forEach((p) => URL.revokeObjectURL(p.url));
      if (!queuedPhotos.length) {
        closePhotoUploadModal();
      } else {
        renderPhotoQueue();
      }
    })
  );
}

function queuePhotosForUpload(fileList, { fromCamera = false } = {}) {
  const files = [...fileList];
  if (!files.length || currentPath === "/" || !canWrite) return;
  const startIdx = queuedPhotos.length;
  files.forEach((file, i) => {
    queuedPhotos.push({
      file,
      uploadName: makePhotoUploadName(file, fromCamera, startIdx + i),
      url: URL.createObjectURL(file),
    });
  });
  $("#photoInput").value = "";
  $("#cameraInput").value = "";
  renderPhotoQueue();
  $("#photoUploadModal").classList.remove("hidden");
}

$("#cancelUploadBtn").addEventListener("click", () => {
  if (activeUploadXhr) activeUploadXhr.abort();
});
$("#uploadBtn").addEventListener("click", () => $("#fileInput").click());
$("#fileInput").addEventListener("change", () => uploadFiles($("#fileInput").files));
$("#uploadPhotosBtn").addEventListener("click", () => $("#photoInput").click());
$("#cameraBtn").addEventListener("click", () => $("#cameraInput").click());
$("#mobileCameraBtn").addEventListener("click", () => $("#cameraInput").click());
$("#mobilePhotoBtn").addEventListener("click", () => $("#photoInput").click());
$("#mobileFileBtn").addEventListener("click", () => $("#fileInput").click());
$("#photoInput").addEventListener("change", () => queuePhotosForUpload($("#photoInput").files, { fromCamera: false }));
$("#cameraInput").addEventListener("change", () => queuePhotosForUpload($("#cameraInput").files, { fromCamera: true }));
$("#photoAddMoreBtn").addEventListener("click", () => $("#photoInput").click());
$("#photoUploadModal").addEventListener("click", (e) => {
  if (e.target.dataset.closePhoto) closePhotoUploadModal();
});
$("#photoStartUploadBtn").addEventListener("click", () => {
  if (!queuedPhotos.length) return;
  const files = queuedPhotos.map((p) => p.file);
  const customNames = queuedPhotos.map((p) => p.uploadName);
  const subfolder = $("#photoSubfolder").value.trim();
  const autoRename = Boolean($("#photoAutoRename").checked);
  closePhotoUploadModal();
  $("#photoSubfolder").value = "";
  uploadFiles(files, { subfolder, autoRename, customNames });
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#photoUploadModal").classList.contains("hidden")) {
    closePhotoUploadModal();
  }
});

document.addEventListener("dragenter", (e) => {
  if (!e.dataTransfer?.types?.includes("Files") || currentPath === "/" || !canWrite) return;
  e.preventDefault();
  dragDepth++;
  $("#dropTargetLabel").textContent = currentPath;
  $("#dropOverlay").classList.remove("hidden");
});
document.addEventListener("dragover", (e) => {
  if (!e.dataTransfer?.types?.includes("Files") || currentPath === "/" || !canWrite) return;
  e.preventDefault();
});
document.addEventListener("dragleave", (e) => {
  if (!e.dataTransfer?.types?.includes("Files")) return;
  dragDepth = Math.max(0, dragDepth - 1);
  if (dragDepth === 0) $("#dropOverlay").classList.add("hidden");
});
document.addEventListener("drop", (e) => {
  if (!e.dataTransfer?.files?.length) return;
  e.preventDefault();
  dragDepth = 0;
  $("#dropOverlay").classList.add("hidden");
  uploadFiles(e.dataTransfer.files);
});

$("#search").addEventListener("input", renderItems);
$("#sortBy").addEventListener("change", (e) => {
  sortBy = e.target.value;
  renderItems();
});
$("#sortDirBtn").addEventListener("click", () => {
  sortAsc = !sortAsc;
  $("#sortDirBtn").textContent = sortAsc ? "↑" : "↓";
  renderItems();
});
$("#gridBtn").addEventListener("click", () => {
  viewMode = "grid";
  $("#gridBtn").classList.add("active");
  $("#listBtn").classList.remove("active");
  renderItems();
});
$("#listBtn").addEventListener("click", () => {
  viewMode = "list";
  $("#listBtn").classList.add("active");
  $("#gridBtn").classList.remove("active");
  renderItems();
});

window.addEventListener("hashchange", () => {
  const target = pathFromHash();
  if (target !== currentPath) {
    loadFolder(target, { updateHash: false });
  }
});

loadFolder(pathFromHash(), { updateHash: false });
