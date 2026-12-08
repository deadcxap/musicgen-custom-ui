"use strict";

const studioId = document.documentElement.dataset.studio;
function clearStudioCache() {
  try {
    for (const key of Object.keys(sessionStorage)) if (key.startsWith("studio.")) sessionStorage.removeItem(key);
  } catch { /* The studio can run without browser storage. */ }
}
try {
  const previous = sessionStorage.getItem("studio.identity") || "admin";
  if (previous !== studioId) clearStudioCache();
  sessionStorage.setItem("studio.identity", studioId);
} catch { /* Browser storage is optional. */ }
const el = (id) => document.getElementById(id);
const dom = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
};
function message(id, text = "") {
  const node = el(id);
  node.textContent = text;
  node.hidden = !text;
}
function report(error, target = "error") {
  message(target, error instanceof Error ? error.message : "Не удалось выполнить действие.");
}
async function api(path, method = "GET", data) {
  const options = {method, headers: {"X-Studio-Id": studioId}, credentials: "same-origin", cache: "no-store"};
  if (path === "/api/state" || path.startsWith("/api/state?")) options.signal = AbortSignal.timeout(5000);
  if (data instanceof FormData) options.body = data;
  else if (data !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(data);
  }
  let response;
  try { response = await fetch(path, options); }
  catch { throw new Error("Не удалось связаться с панелью. Проверьте соединение."); }
  if (response.headers.get("X-Studio-Changed")) {
    clearStudioCache();
    window.location.reload();
    throw new Error("Активная студия изменилась.");
  }
  if (response.status === 401) {
    clearStudioCache();
    window.location.replace("/login");
    throw new Error("Сеанс завершён. Войдите снова.");
  }
  const result = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(typeof result?.detail === "string" ? result.detail : "Не удалось выполнить действие. Проверьте поля и попробуйте ещё раз.");
  }
  return result;
}
let finishConfirmation;
function confirmAction(title, description, label, cancelLabel = "Отмена") {
  const dialog = el("confirmation");
  if (finishConfirmation) return Promise.resolve(false);
  const opener = document.activeElement;
  el("confirm-title").textContent = title;
  el("confirm-description").textContent = description;
  el("confirm-cancel").textContent = cancelLabel;
  el("confirm-accept").textContent = label;
  return new Promise(resolve => {
    finishConfirmation = accepted => {
      dialog.close();
      finishConfirmation = null;
      if (document.activeElement === document.body) {
        (opener?.isConnected && opener !== document.body ? opener : el("request")).focus({preventScroll: true});
      }
      resolve(accepted);
    };
    dialog.showModal();
  });
}
el("confirmation").querySelector("form").addEventListener("submit", event => {
  event.preventDefault();
  finishConfirmation?.(event.submitter?.value === "confirm");
});

function action(text, className, fn, confirmation) {
  const button = dom("button", className, text);
  button.type = "button";
  button.addEventListener("click", async () => {
    if (confirmation && !await confirmAction(...confirmation)) return;
    button.disabled = true;
    try { message("error"); await fn(); }
    catch (error) { report(error); }
    finally { button.disabled = false; }
  });
  return button;
}
function bindTabs(tabList, onSelect) {
  const tabs = [...tabList.querySelectorAll('[role="tab"]')];
  function selectTab(tab) {
    for (const button of tabs) {
      const selected = button === tab;
      button.setAttribute("aria-selected", String(selected));
      button.tabIndex = selected ? 0 : -1;
      el(button.getAttribute("aria-controls")).hidden = !selected;
    }
    onSelect?.(tab);
  }
  for (const [index, tab] of tabs.entries()) {
    tab.addEventListener("click", () => selectTab(tab));
    tab.addEventListener("keydown", event => {
      const position = {ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: tabs.length - 1}[event.key];
      if (position === undefined) return;
      event.preventDefault();
      const target = tabs[(position + tabs.length) % tabs.length];
      selectTab(target);
      target.focus();
    });
  }
  return selectTab;
}
function studioCacheKey(key) {
  return studioId === "admin" ? key : key.replace(/^studio\./, "studio." + studioId + ".");
}
function readCache(key) {
  key = studioCacheKey(key);
  try { return JSON.parse(sessionStorage.getItem(key)); } catch { return null; }
}
function cache(key, value) {
  key = studioCacheKey(key);
  try {
    if (value === null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, JSON.stringify(value));
  } catch { /* The server still persists valid edits if browser storage is disabled. */ }
}

let state = {jobs: [], history: [], drafts: [], presets: [], settings: {autoplay: false, sound: "chime"}};
let selectedDraft = null;
let referenceId = null;
let languageChosen = false;
let saveTimer = null;
let draftWrite = Promise.resolve();
let lyricEdits = null;
let draftBusy = false;
let preparingScore = false;
let creating = false;
let refreshing = 0;
let stateVersion = 0;
let viewerRequestPage = 1;
let knownReady = null;
let playerId = null;
let stagedTrack = null; // "ready", "history" or "requested" until playback starts.
let waitingTracks = [];
let audioContext;
const historyDetails = new Map();

const encoded = (id) => encodeURIComponent(id);
const draftPath = (id) => "/api/drafts/" + encoded(id);
const lyricReview = createLyricReview(
  (id, lyrics, revision) => api(draftPath(id) + "/review", "POST", {lyrics, revision}),
  () => persistDraft(),
  edit => { if (lyricEdits) lyricEdits.pending.push(edit); },
);
const historyPath = (id) => "/api/history/" + encoded(id);
const audioPath = (id) => "/api/audio/" + encoded(id);
const refPath = (id) => "/api/references/" + encoded(id) + "/audio";
const active = (job) => ["queued", "running", "uncertain"].includes(job.status) || (job.status === "timed_out" && !job.deletable);
const engineName = engine => ({yue2: "YuE2", runware: "ACE-Step (Runware, облако)"})[engine] || "ACE-Step";
const scoreEditor = createYueScoreEditor(renderEngineControls);
const renderRunwareEditor = createRunwareEditor();
function fillSelect(select, options, value) {
  if (select.options.length !== options.length || options.some(([id, name], i) =>
    select.options[i].value !== id || select.options[i].text !== name)) {
    select.replaceChildren(...options.map(([id, name]) => new Option(name, id)));
  }
  select.value = value || "";
}
function renderDraftList() {
  const drafts = state.drafts;
  if (!drafts.some(item => item.id === selectedDraft) && !draftBusy) {
    const saved = readCache("studio.selected");
    displayDraft(drafts.find(item => item.id === saved) || drafts[0]);
  }
  el("draft-picker-label").hidden = drafts.length < 2;
  fillSelect(el("draft-picker"), drafts.map(draft => [draft.id, draft.request]), selectedDraft);
  lyricReview.observe(drafts.find(item => item.id === selectedDraft));
  renderRefLabel();
  renderEngineControls();
}
function renderRefLabel() {
  const supportsReference = (state.engine || "ace_step") === "ace_step";
  const preset = state.presets.find(item => item.id === referenceId);
  el("reference-row").hidden = !supportsReference && !referenceId;
  el("open-reference").hidden = !supportsReference;
  el("open-reference").dataset.selected = String(Boolean(referenceId));
  el("open-reference").setAttribute("aria-label", referenceId ? "Аудиореференс выбран. Изменить" : "Аудиореференс");
  const label = !supportsReference && referenceId ? "Аудиореференс ACE-Step" + (preset ? " «" + preset.name + "»" : "") : preset?.name;
  message("ref-label", label);
  el("remove-reference").hidden = !referenceId;
  const draft = state.drafts.find(item => item.id === selectedDraft);
  el("missing-reference").hidden = !supportsReference || !draft?.missing_reference || Boolean(referenceId);
  el("apply-reference").hidden = !supportsReference;
  el("ref-engine-hint").hidden = supportsReference;
}
const briefFields = ["style", "bpm", "time", "duration", "lyrics", "language"];
function renderEngineControls() {
  if (!selectedDraft) return;
  const yue = state.engine === "yue2";
  const cloud = state.engine === "runware";
  const brief = draftPayload().brief;
  const cloudIssue = renderRunwareEditor(cloud, brief);
  for (const id of ["meter-field", "duration-field", "duration-hint"]) el(id).hidden = yue;
  el("brief-time").disabled = yue;
  el("brief-duration").disabled = yue;
  if (!yue && !draftBusy && !el("brief-duration").validity.valid) el("save-status").textContent = "Есть изменения";
  el("language-field").hidden = brief.instrumental || yue;
  el("brief-language").disabled = brief.instrumental || yue;
  el("yue-hint").hidden = !yue;
  el("brief-instrumental").disabled = yue && !brief.instrumental;
  const health = state.health?.services?.ace;
  let issue = "";
  if (cloud && health?.status === "red") issue = health.detail || "Проверьте настройки Runware.";
  else if (health?.status === "red") issue = engineName(state.engine) + " недоступен. Черновик можно редактировать.";
  else if (health?.failures > 0) issue = "Проверяем связь с " + engineName(state.engine) + ". Черновик можно редактировать.";
  else if (yue && brief.instrumental) issue = "Для YuE2 снимите отметку «Инструментал» и добавьте текст песни.";
  else if ((yue || cloud) && referenceId) issue = "Чтобы отправить песню в " + (yue ? "YuE2" : "Runware") + ", уберите прикреплённый аудиореференс.";
  else issue = cloudIssue;
  const draft = state.drafts.find(item => item.id === selectedDraft);
  scoreEditor.sync(draft, brief);
  const scoreIssue = scoreEditor.render(yue, issue, preparingScore);
  message("generation-blocker", issue || scoreIssue);
  el("approve-access").disabled = Boolean(issue || scoreIssue || preparingScore);
}
function showDraftMode() {
  const instrumental = el("brief-instrumental").checked;
  el("lyrics-field").hidden = instrumental;
  el("language-field").hidden = instrumental;
  el("brief-lyrics").disabled = instrumental;
  el("brief-language").disabled = instrumental;
  window.songStyles?.setDraft(selectedDraft, instrumental);
}
function savedEditCount(sent, draft) {
  return sent && draft.revision > sent.revision && sent.lyrics === draft.brief.lyrics ? sent.count : 0;
}
function restoreLyricEdits(draft, local) {
  const base = draft.brief.lyrics;
  const cached = local && readCache("studio.lyricEdits." + draft.id);
  let pending = [];
  if (Array.isArray(cached?.pending)) {
    // The tab may have closed after a PUT reached the server but before receiving its response.
    const saved = savedEditCount(cached.sent, draft);
    if (saved || cached.base === base) pending = cached.pending.slice(saved);
  }
  if (local && applyLyricEdits(base, pending) !== local.brief.lyrics) {
    // Older session caches only contain the final text. Its precise edit locations are unknown.
    pending = [{start: 0, end: base.length, text: local.brief.lyrics}];
  }
  return {id: draft.id, revision: draft.revision, base, pending, acknowledged: 0, sent: null};
}
function cacheLyricEdits(journal) {
  if (journal !== lyricEdits) return;
  const {base, pending, sent} = journal;
  cache("studio.lyricEdits." + journal.id, pending.length ? {base, pending, sent} : null);
}
function acknowledgeLyricEdits(journal, draft, count) {
  journal.base = draft.brief.lyrics;
  journal.revision = draft.revision;
  journal.pending.splice(0, count);
  journal.acknowledged += count;
  journal.sent = null;
  cacheLyricEdits(journal);
}
function displayDraft(draft) {
  clearTimeout(saveTimer);
  selectedDraft = draft?.id || null;
  lyricEdits = null;
  cache("studio.selected", selectedDraft);
  scoreEditor.open(draft);
  el("draft-panel").hidden = !draft;
  el("save-status").textContent = "";
  if (!draft) {
    lyricReview.open(null);
    window.songStyles?.setDraft(null, false);
    return;
  }
  const local = readCache("studio.edit." + draft.id);
  const values = local?.brief || draft.brief;
  for (const key of briefFields) el("brief-" + key).value = values[key] ?? (key === "language" ? "ru" : "");
  const unfinishedDuration = readCache("studio.unfinishedDuration." + draft.id);
  if (unfinishedDuration !== null) el("brief-duration").value = unfinishedDuration;
  el("brief-instrumental").checked = Boolean(values.instrumental);
  showDraftMode();
  lyricEdits = restoreLyricEdits(draft, local);
  lyricReview.open(draft, lyricEdits.pending);
  languageChosen = !!readCache("studio.language." + draft.id) || values.language !== lyricsLanguage(values.lyrics);
  referenceId = local ? local.reference_id : draft.reference_id;
  el("draft-request").textContent = draft.request;
  renderRefLabel();
  renderEngineControls();
  if (local) markChanged();
}
function draftPayload() {
  const brief = {instrumental: el("brief-instrumental").checked};
  for (const key of briefFields) {
    const input = el("brief-" + key);
    if (input.type === "number") {
      brief[key] = input.value === "" ? null : input.valueAsNumber;
    } else {
      brief[key] = input.value;
    }
  }
  return {brief, reference_id: referenceId || null};
}
function serverDraftPayload(payload, id, engine) {
  const duration = payload.brief.duration;
  const field = el("brief-duration");
  if (engine !== "yue2" || duration == null ||
      (Number.isInteger(duration) && duration >= Number(field.min) && duration <= Number(field.max))) return payload;
  // Use the last acknowledged value after earlier writes finish. Keep the unfinished input in this tab.
  const saved = state.drafts.find(draft => draft.id === id);
  return {...payload, brief: {...payload.brief, duration: saved?.brief.duration ?? null}};
}
function markChanged() {
  if (!selectedDraft) return;
  renderEngineControls();
  const duration = el("brief-duration");
  if (!duration.validity.valid) cache("studio.unfinishedDuration." + selectedDraft, duration.value);
  cache("studio.edit." + selectedDraft, draftPayload());
  cacheLyricEdits(lyricEdits);
  el("save-status").textContent = "Есть изменения";
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => { persistDraft().catch(error => report(error)); }, 550);
}
function persistDraft(nextReferenceId) {
  clearTimeout(saveTimer);
  const id = selectedDraft;
  const attaching = nextReferenceId !== undefined;
  if (!id || !attaching && !readCache("studio.edit." + id) && el("save-status").textContent !== "Есть изменения") return draftWrite;
  // Words can be left blank while editing. Approval validates the whole form.
  const valid = briefFields.map(key => el("brief-" + key)).every(field =>
    !field.willValidate || field.validity.valid || (field.id === "brief-lyrics" && field.validity.valueMissing));
  const local = draftPayload();
  const signature = JSON.stringify(local);
  const engine = state.engine;
  const journal = lyricEdits;
  const through = journal.acknowledged + journal.pending.length;
  const task = draftWrite.then(async () => {
    const payload = serverDraftPayload({...local, reference_id: attaching ? nextReferenceId : local.reference_id}, id, engine);
    if (!valid) {
      const saved = state.drafts.find(item => item.id === id);
      if (!saved) throw new Error("Черновик уже закрыт.");
      if (!attaching && saved.reference_id === payload.reference_id) return;
      // Keep unfinished fields in this tab while persisting a reference change.
      payload.brief = saved.brief;
    }
    let savedDraft;
    if (valid) {
      if (journal.sent) {
        // A failed response can leave the outcome of the preceding PUT unknown.
        const current = (await api("/api/state")).drafts.find(item => item.id === id);
        if (!current) throw new Error("Черновик уже закрыт.");
        acknowledgeLyricEdits(journal, current, savedEditCount(journal.sent, current));
      }
      // Earlier writes may already have acknowledged a prefix; failed writes leave it for this save.
      // Each request accepts at most 256 edits. Long editing sessions use sequential batches.
      do {
        const remaining = through - journal.acknowledged;
        const edits = journal.pending.slice(0, Math.min(256, remaining));
        const lyrics = remaining > edits.length ? applyLyricEdits(journal.base, edits) : payload.brief.lyrics;
        journal.sent = {count: edits.length, lyrics, revision: journal.revision};
        cacheLyricEdits(journal);
        const body = {...payload, brief: {...payload.brief, lyrics}};
        if (edits.length) body.review_edits = edits;
        savedDraft = await api(draftPath(id), "PUT", body);
        acknowledgeLyricEdits(journal, savedDraft, edits.length);
      } while (journal.acknowledged < through);
    } else {
      savedDraft = await api(draftPath(id), "PUT", payload);
    }
    stateVersion++;
    lyricReview.saved(savedDraft);
    const original = state.drafts.find(item => item.id === id);
    if (original) {
      Object.assign(original, savedDraft);
      if (payload.reference_id) original.missing_reference = false;
    }
    const latest = readCache("studio.edit." + id);
    if (valid && !journal.pending.length && latest && JSON.stringify(latest) === signature) cache("studio.edit." + id, null);
    else if (attaching && latest) cache("studio.edit." + id, {...latest, reference_id: nextReferenceId});
    if (selectedDraft !== id) return;
    if (valid && !journal.pending.length && JSON.stringify(draftPayload()) === signature) el("save-status").textContent = "Сохранено";
    if (attaching) { referenceId = nextReferenceId; renderRefLabel(); renderEngineControls(); }
  });
  draftWrite = task.catch(() => {});
  return task;
}
function lyricsLanguage(lyrics) {
  const sung = (lyrics || "").replace(/\[[^\]\n]*\]/g, "");
  return (sung.match(/[а-яё]/gi) || []).length > (sung.match(/[a-z]/gi) || []).length ? "ru" : "en";
}
el("brief-fields").addEventListener("input", event => {
  if (event.target.id === "brief-duration" && event.target.validity.valid) cache("studio.unfinishedDuration." + selectedDraft, null);
  if (event.target.id === "brief-instrumental") {
    showDraftMode();
    lyricReview.open(state.drafts.find(item => item.id === selectedDraft), lyricEdits?.pending);
  }
  if (event.target.id === "brief-language") {
    languageChosen = true;
    cache("studio.language." + selectedDraft, true);
  }
  if (event.target.id === "brief-lyrics" && !languageChosen && event.target.value.trim()) {
    el("brief-language").value = lyricsLanguage(event.target.value);
  }
  markChanged();
});
el("draft-picker").addEventListener("change", async () => {
  const id = el("draft-picker").value;
  try { await persistDraft(); displayDraft(state.drafts.find(item => item.id === id)); }
  catch (error) { report(error); el("draft-picker").value = selectedDraft; }
});
function updateCreateButtons() {
  const disabled = draftBusy || creating;
  el("create-draft").disabled = disabled;
  el("use-example").disabled = disabled;
}
function setDraftBusy(busy) {
  draftBusy = busy;
  el("brief-fields").disabled = busy;
  el("draft-picker").disabled = busy;
  el("regen-draft").disabled = busy;
  updateCreateButtons();
}
el("prepare-score").addEventListener("click", async () => {
  if (!selectedDraft || draftBusy || state.engine !== "yue2") return;
  const id = selectedDraft;
  const payload = draftPayload();
  if (!payload.brief.lyrics.trim() || !payload.brief.style.trim() || !el("brief-bpm").validity.valid) {
    message("error", "Для подготовки партитуры заполните текст, стиль и темп.");
    return;
  }
  const save = persistDraft();
  preparingScore = true;
  setDraftBusy(true);
  renderEngineControls();
  message("error");
  try {
    await save;
    const score = await api(draftPath(id) + "/score", "POST", {...serverDraftPayload(payload, id, "yue2"), expected_engine: "yue2"});
    stateVersion++;
    const draft = state.drafts.find(item => item.id === id);
    if (draft) draft.score = score;
  } catch (error) {
    report(error);
  } finally {
    preparingScore = false;
    setDraftBusy(false);
    renderEngineControls();
    if (selectedDraft === id && !el("score-preview").hidden) el("score-tempo").focus();
  }
});
el("request").value = readCache("studio.request") || "";
if (el("request").value) el("request").dispatchEvent(new Event("input"));
el("request").addEventListener("input", () => cache("studio.request", el("request").value));
function selectNewDraft(draft) {
  stateVersion++;
  state.drafts = [draft, ...state.drafts.filter(item => item.id !== draft.id)];
  displayDraft(draft);
  renderDraftList();
}
async function openViewerDraft(path, decision) {
  if (draftBusy || creating) return;
  const save = persistDraft();
  setDraftBusy(true);
  try {
    await save;
    selectNewDraft(await api(path + "/accept", "POST", decision));
    await refresh();
  } finally { setDraftBusy(false); }
  el("brief-style").focus();
}
el("request-form").addEventListener("submit", async event => {
  event.preventDefault();
  const request = el("request").value.trim();
  if (!request || creating || draftBusy) return;
  creating = true;
  updateCreateButtons();
  el("request-status").textContent = "Готовим черновик…";
  message("error");
  try {
    const draft = await api("/api/drafts", "POST", {request});
    await persistDraft();
    selectNewDraft(draft);
    if (el("request").value.trim() === request) {
      el("request").value = "";
      el("request").dispatchEvent(new Event("input"));
      cache("studio.request", null);
    }
    el("brief-style").focus();
    await refresh();
  } catch (error) { report(error); }
  finally { creating = false; updateCreateButtons(); el("request-status").textContent = ""; }
});
async function createVariant(id) {
  if (draftBusy || creating) return;
  const save = persistDraft();
  setDraftBusy(true);
  try {
    await save;
    const draft = await api(historyPath(id) + "/variant", "POST");
    selectNewDraft(draft);
    await refresh();
  } finally {
    setDraftBusy(false);
  }
  el("brief-style").focus();
}
async function changeDraft(operation) {
  if (!selectedDraft || draftBusy) return;
  if (operation === "approve" && el("approve-draft").matches(":disabled")) return;
  const id = selectedDraft;
  if (operation === "regenerate" && !await confirmAction("Пересоздать черновик?", "Текст песни и музыкальные параметры будут заменены новым вариантом.", "Пересоздать")) return;
  if (operation === "discard" && !await confirmAction("Отбросить черновик?", state.drafts.find(draft => draft.id === id)?.request || "Черновик будет удалён.", "Отбросить")) return;
  if (id !== selectedDraft) return;
  const payload = draftPayload();
  if (operation === "approve") {
    payload.expected_engine = state.engine || "ace_step";
    const score = payload.expected_engine === "yue2" && scoreEditor.selection();
    if (score) payload.score = score;
  }
  clearTimeout(saveTimer);
  const pendingSave = operation === "regenerate" ? persistDraft() : draftWrite;
  setDraftBusy(true);
  el("save-status").textContent = operation === "regenerate" ? "Готовим новый вариант…" : "Сохраняем…";
  message("error");
  try {
    await pendingSave;
    let replacement = null;
    if (operation === "approve") await api(draftPath(id) + "/approve", "POST", serverDraftPayload(payload, id, payload.expected_engine));
    if (operation === "discard") await api(draftPath(id), "DELETE");
    if (operation === "regenerate") replacement = await api(draftPath(id) + "/regenerate", "POST", {instrumental: payload.brief.instrumental});
    stateVersion++;
    cache("studio.edit." + id, null);
    cache("studio.lyricEdits." + id, null);
    cache("studio.score." + id, null);
    cache("studio.unfinishedDuration." + id, null);
    cache("studio.language." + id, null);
    state.drafts = state.drafts.filter(item => item.id !== id);
    if (replacement) state.drafts.unshift(replacement);
    displayDraft(replacement || state.drafts[0]);
    renderDraftList();
    await refresh();
  } catch (error) { report(error); el("save-status").textContent = ""; }
  finally { setDraftBusy(false); }
}
el("brief-form").addEventListener("submit", e => { e.preventDefault(); changeDraft("approve"); });
el("regen-draft").addEventListener("click", () => changeDraft("regenerate"));
el("discard-draft").addEventListener("click", () => changeDraft("discard"));
el("remove-reference").addEventListener("click", () => { referenceId = null; renderRefLabel(); markChanged(); });

function renderJobs() {
  const inQueue = state.jobs.filter(active);
  const history = [...state.history].reverse();
  el("queue-count").textContent = inQueue.length;
  el("history-count").textContent = history.length;
  el("clear-history").hidden = !state.jobs.some(job => job.deletable);
  const queueItems = inQueue.map(job => {
    const row = dom("div", "job");
    row.dataset.id = job.id;
    row.append(dom("div", "item-title", job.request));
    if (job.status === "queued") {
      row.append(dom("p", "meta", "В очереди · позиция " + (job.position ?? "…")));
      row.append(action("Снять из очереди", "text-btn", async () => {
        await api("/api/queue/" + encoded(job.id), "DELETE"); await refresh();
      }));
    } else if (job.engine === "yue2" || job.engine === "runware") {
      row.append(dom("p", "meta", job.stage || engineName(job.engine) + " генерирует трек"));
      if (Number.isFinite(job.elapsed_seconds)) row.append(dom("p", "meta", "Прошло " + songTime(job.elapsed_seconds)));
      if (job.error && job.error !== job.stage) row.append(dom("p", "danger", job.error));
    } else {
      const pct = typeof job.progress === "number" ? Math.round(job.progress) : null;
      const stage = job.stage || "Ожидаем ответ генератора";
      const label = (pct === null ? "" : pct + "% · ") + stage;
      const track = dom("div", "progress-track");
      const progress = dom("progress");
      progress.max = 100;
      if (pct !== null) progress.value = pct;
      progress.setAttribute("aria-label", stage);
      const caption = dom("span", "progress-caption", label);
      caption.setAttribute("aria-hidden", "true");
      track.append(progress, caption);
      row.append(track);
      if (Number.isInteger(job.last_response_seconds)) {
        row.append(dom("p", "meta", "Последний ответ генератора " + job.last_response_seconds + " с назад"));
      }
      if (job.error && job.error !== stage) row.append(dom("p", "danger", job.error));
    }
    return row;
  });
  updateRows("jobs", queueItems, "Подтверждённые заявки появятся здесь.");
  renderHistory(history);
}

const costFormat = new Intl.NumberFormat("ru", {minimumFractionDigits: 2, maximumFractionDigits: 8});

function formatCost(value) {
  const cost = Number(value);
  if (value == null || !Number.isFinite(cost) || cost < 0) return "нет данных";
  if (cost > 0 && cost < 1e-8) return "< $" + costFormat.format(1e-8);
  return "$" + costFormat.format(cost);
}

function songTime(seconds) {
  if (!Number.isFinite(seconds)) return "нет данных";
  const whole = Math.round(seconds);
  return Math.floor(whole / 60) + ":" + String(whole % 60).padStart(2, "0");
}

function historyMetrics(job) {
  const parts = [];
  if (!active(job)) parts.push("Генерация " + songTime(job.elapsed_seconds));
  if (job.status === "ready") parts.push("Трек " + songTime(job.duration_seconds));
  const {text, reviews, music, total} = job.costs ?? {};
  parts.push(`Стоимость: текст ${formatCost(text)}, проверки ${formatCost(reviews)}, ` +
             `музыка ${formatCost(music)}, ВСЕГО ${formatCost(total)}`);
  return parts.join(" · ");
}

function getHistoryDetail(id) {
  if (!historyDetails.has(id)) {
    const request = api(historyPath(id)).catch(error => {
      if (historyDetails.get(id) === request) historyDetails.delete(id);
      throw error;
    });
    historyDetails.set(id, request);
  }
  return historyDetails.get(id);
}

const parameterLabels = {
  bpm: "Темп", time_signature: "Размер", vocal_language: "Язык вокала", audio_duration: "Длина, с",
  thinking: "Обдумывание", use_cot_caption: "Переработка описания", use_cot_language: "Определение языка",
  batch_size: "Число треков", audio_format: "Формат",
  model: "Модель", seed: "Seed", cot: "Планирование", guidance_scale: "Сила управления",
  num_inference_steps: "Шаги",
  taskType: "Тип задачи", taskUUID: "ID задачи", outputFormat: "Формат", includeCost: "Запрос стоимости",
  duration: "Заказанная длительность, с", timeSignature: "Размер", vocalLanguage: "Язык вокала",
};

function historySection(className, title) {
  const section = dom("section", className);
  section.append(dom("h3", "", title));
  return section;
}

function historyParameters(rows) {
  const list = dom("dl", "ace-params");
  for (const [label, value] of rows) {
    if (value != null) list.append(dom("dt", "", label), dom("dd", "", value));
  }
  return list;
}

function historyBrief(data, engine) {
  const brief = data.brief;
  const section = historySection("history-brief", "Утверждённый черновик");
  const rows = [["Стиль и звучание", brief?.style], ["Режим", data.instrumental ? "Инструментал" : "Вокал"]];
  if (engine === "yue2" && data.payload) {
    rows.push(["Способ генерации", data.payload.request?.options?.abc ? "По подготовленной партитуре" : "Прямая генерация"]);
  }
  if (brief?.bpm != null) rows.push(["Темп черновика", brief.bpm + " BPM"]);
  if (engine !== "yue2") {
    if (brief) {
      rows.push(["Размер", brief.time], ["Длительность", brief.duration == null ? "Авто" : brief.duration + " с"]);
      if (!data.instrumental) {
        rows.push(["Язык вокала", {ru: "Русский", en: "Английский"}[brief.language] ?? brief.language]);
      }
    }
    if (engine === "ace_step") rows.push(["Аудиореференс", data.reference_name || (data.has_reference ? "Приложен" : "Нет")]);
  }
  section.append(historyParameters(rows));
  return section;
}

function historyScoreParameters(score, planned) {
  const section = historySection("history-score-params", planned ? "Утверждённая партитура" : "Партитура готового трека");
  const rows = [
    ["Темп партитуры", score.tempo + " BPM"], ["Размер партитуры", score.meter],
    ["Тактов в треке", score.bars], ["Расчётная длительность", songTime(score.duration_seconds)],
    ["Тактов вступления", score.intro_bars],
  ];
  if (planned) rows.push(["Убрано тактов вступления", score.trimmed_bars ?? "Нет данных"],
                         ["Убрано блоков вступления", score.trim_intro_blocks ?? "Нет данных"]);
  section.append(historyParameters(rows));
  return section;
}

function historyDisclosure(className, label, text) {
  const details = dom("details", className);
  details.append(dom("summary", "", label), dom("pre", "", text));
  return details;
}

async function showHistoryDetail(job, content) {
  if (!content.firstElementChild) content.textContent = "Загрузка…";
  const request = getHistoryDetail(job.id);
  try {
    const data = await request;
    if (!content.isConnected || historyDetails.get(job.id) !== request) return;
    const fields = data.payload;
    const engine = data.engine || job.engine || "ace_step";
    const name = engineName(engine);
    const yue = engine === "yue2";
    const options = fields?.request?.options;
    const body = document.createDocumentFragment();
    if (data.brief || fields) body.append(historyBrief(data, engine));
    if (document.documentElement.hasAttribute("data-admin")) {
      const tokens = data.usage?.total_tokens?.toLocaleString("ru") ?? "нет данных";
      body.append(dom("p", "meta history-tokens", "Токены OpenRouter — " + tokens));
    }
    if (data.score_parameters) body.append(historyScoreParameters(data.score_parameters, Boolean(options?.abc)));
    if (fields) {
      const settings = historySection("history-engine-params", "Параметры запроса к " + name);
      let paramsSent = fields;
      if (yue) paramsSent = {model: fields.model, seed: fields.request?.seed, ...options};
      else if (engine === "runware") {
        const {settings: music, ...task} = fields[0] || {};
        paramsSent = {...task, ...music};
      }
      const rows = [];
      const style = paramsSent.style || paramsSent.positivePrompt || paramsSent.prompt;
      if (style && style !== data.brief?.style) rows.push(["Стиль и звучание", style]);
      for (const [key, value] of Object.entries(paramsSent)) {
        if (["style", "positivePrompt", "prompt", "lyrics", "abc"].includes(key)) continue;
        const label = parameterLabels[key] ? parameterLabels[key] + " (" + key + ")" : key;
        rows.push([label, typeof value === "string" ? value : JSON.stringify(value)]);
      }
      settings.append(historyParameters(rows));
      body.append(settings);
    } else {
      body.append(dom("p", "meta", "Параметры " + name + " для этой записи недоступны."));
    }
    if (data.runware?.audioUUID || data.runware?.seed != null || data.runware?.cost != null) {
      const result = historySection("history-runware", "Ответ Runware");
      const rows = [["ID аудио", data.runware.audioUUID], ["Seed", data.runware.seed]];
      if (data.runware.cost != null && Number.isFinite(Number(data.runware.cost))) {
        rows.push(["Стоимость Runware", formatCost(data.runware.cost)]);
      }
      result.append(historyParameters(rows));
      body.append(result);
    }
    if (data.lyrics != null || data.brief?.lyrics) {
      const words = historySection("history-lyrics", data.lyrics != null ? "Текст для " + name : "Текст черновика");
      words.append(dom("div", "song-text", data.lyrics ?? data.brief.lyrics));
      body.append(words);
    }
    if (options?.abc) body.append(historyDisclosure("submitted-score", "Отправленная партитура ABC", options.abc));
    if (fields) body.append(historyDisclosure("generation-payload", "Полный запрос к " + name, JSON.stringify(fields, null, 2)));
    if (data.has_score) {
      const link = dom("a", "button-link history-score-download", "Скачать партитуру ABC");
      link.href = historyPath(job.id) + "/score";
      link.download = "song-" + job.id + ".abc";
      body.append(link);
    }
    // Keep an open request readable when a finished job gains its score and download link.
    for (const previous of content.querySelectorAll("details[open]")) {
      const current = body.querySelector("details." + previous.className);
      if (current) current.open = true;
    }
    content.replaceChildren(body);
    if (data.duration_seconds != null) {
      const current = state.history.find(item => item.id === job.id);
      if (current) content.closest(".history-row").querySelector(".history-metrics").textContent =
        historyMetrics({...current, duration_seconds: data.duration_seconds});
    }
  } catch {
    if (!content.isConnected || (historyDetails.has(job.id) && historyDetails.get(job.id) !== request)) return;
    content.replaceChildren(dom("p", "meta", "Не удалось загрузить параметры."),
                            action("Повторить", "text-btn", () => showHistoryDetail(job, content)));
  }
}

function labelHistoryIcon(control, name, label) {
  control.title = label;
  control.setAttribute("aria-label", label);
  control.classList.add("history-icon");
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", "/static/history-icons.svg#" + name);
  svg.append(use);
  control.replaceChildren(svg);
  return control;
}

function createHistoryRow(job) {
  const row = dom("article", "history-row");
  row.dataset.id = job.id;
  const info = dom("div");
  const date = new Date(job.created_at * 1000).toLocaleString("ru", {day:"2-digit",month:"2-digit",year:"numeric",hour:"2-digit",minute:"2-digit"});
  const metrics = dom("p", "meta history-metrics");
  metrics.title = "Время генерации считается от отправки в генератор до сохранения трека или ошибки.";
  const status = dom("p", "meta", date + " · ");
  status.append(dom("span", "history-status"));
  if (job.owner_name) status.prepend("Студия ", dom("span", "history-owner"), " · ");
  info.append(dom("div", "item-title", job.request), status, dom("p", "danger history-error"), metrics);
  const actions = dom("div", "actions");
  const listen = labelHistoryIcon(dom("button", "history-listen"), "play", "Слушать");
  listen.type = "button";
  const stop = dom("span", "stop-icon");
  stop.setAttribute("aria-hidden", "true");
  listen.append(stop);
  listen.addEventListener("click", () => toggleHistoryPlayback(job));
  const download = dom("a", "button-link history-download", "Скачать");
  download.href = audioPath(job.id) + "?download=true";
  actions.append(listen, labelHistoryIcon(download, "download", "Скачать"));
  if (job.is_own !== false) {
    const variant = action("Ещё вариант", "history-variant", () => createVariant(job.id));
    const remove = action("Удалить", "danger history-delete", async () => {
      await api(historyPath(job.id), "DELETE"); await refresh();
    }, ["Удалить запись из истории?", job.request, "Удалить"]);
    actions.append(labelHistoryIcon(variant, "repeat", "Ещё вариант"), labelHistoryIcon(remove, "delete", "Удалить"));
  }
  const details = dom("details", "history-details");
  const content = dom("div", "history-content");
  details.append(dom("summary", "", "Параметры " + engineName(job.engine)), content);
  details.addEventListener("toggle", () => { if (details.open) showHistoryDetail(job, content); });
  row.append(info, actions, details);
  return row;
}

function renderHistory(history) {
  const list = el("history");
  const ids = new Set(history.map(job => job.id));
  for (const id of historyDetails.keys()) if (!ids.has(id)) historyDetails.delete(id);
  if (!history.length) { updateRows("history", [], "Здесь появятся подтверждённые заявки."); return; }
  const rows = new Map();
  for (const row of [...list.children]) {
    if (ids.has(row.dataset.id)) rows.set(row.dataset.id, row);
    else row.remove();
  }
  history.forEach((job, index) => {
    const row = rows.get(job.id) || createHistoryRow(job);
    const becameReady = row.dataset.status !== "ready" && job.status === "ready";
    const gainedScore = job.engine === "yue2" && becameReady;
    const cloudChanged = job.engine === "runware" && (row.dataset.status !== job.status || row.dataset.stage !== (job.stage || ""));
    if (job.engine === "runware" && becameReady) healthBalances.runware?.invalidate();
    if (row.dataset.status && (gainedScore || cloudChanged)) {
      historyDetails.delete(job.id);
      if (row.querySelector("details").open) showHistoryDetail(job, row.querySelector(".history-content"));
    }
    row.dataset.status = job.status;
    row.dataset.stage = job.stage || "";
    const owner = row.querySelector(".history-owner");
    if (owner && owner.textContent !== job.owner_name) owner.textContent = job.owner_name;
    const stage = job.stage || (job.status === "ready" ? "Готово" : job.status === "failed" ? "Ошибка" : "В очереди");
    const label = active(job) && Number.isFinite(job.progress) ? Math.round(job.progress) + "% · " + stage : stage;
    const status = row.querySelector(".history-status");
    if (status.textContent !== label) status.textContent = label;
    const error = row.querySelector(".history-error");
    const reason = job.error && job.error !== stage ? job.error : "";
    if (error.textContent !== reason) error.textContent = reason;
    error.hidden = !reason;
    row.querySelector(".history-listen").hidden = job.status !== "ready";
    row.querySelector(".history-download").hidden = job.status !== "ready";
    const remove = row.querySelector(".history-delete");
    if (remove) remove.hidden = !job.deletable;
    const metrics = row.querySelector(".history-metrics");
    const text = historyMetrics(job);
    if (metrics.textContent !== text) metrics.textContent = text;
    if (row !== list.children[index]) list.insertBefore(row, list.children[index] || null);
  });
}
function updateRows(id, rows, emptyText) {
  const node = el(id);
  if (!rows.length) rows.push(dom("p", "empty", emptyText));
  const fragment = document.createDocumentFragment();
  fragment.append(...rows);
  // Keep focused action buttons in place when a poll returns the same content.
  const old = Array.from(node.children);
  const children = Array.from(fragment.children);
  if (old.length !== children.length || children.some((child, index) => !child.isEqualNode(old[index]))) node.replaceChildren(fragment);
}
el("clear-history").addEventListener("click", async () => {
  if (!await confirmAction("Очистить свою историю?", "Будут удалены завершённые записи вашей студии и сохранённые файлы этих треков.", "Очистить свою историю")) return;
  try { await api("/api/history", "DELETE"); await refresh(); } catch (error) { report(error); }
});

function audioEngine() {
  const AudioClass = window.AudioContext || window.webkitAudioContext;
  if (!AudioClass) throw new Error("Браузер не поддерживает обработку звука.");
  if (!audioContext || audioContext.state === "closed") audioContext = new AudioClass();
  return audioContext;
}
function unlockAudio() {
  try {
    const context = audioEngine();
    if (context.state !== "running") context.resume().catch(() => {});
  } catch { /* Native audio playback remains available. */ }
}
document.addEventListener("click", unlockAudio, {capture: true});
document.addEventListener("keydown", unlockAudio, {capture: true});
async function playSignal(name) {
  if (name === "off") return;
  const ctx = audioEngine();
  if (ctx.state !== "running") await ctx.resume();
  const notes = name === "bell" ? [880] : [587.33, 783.99];
  notes.forEach((hz, i) => {
    const note = ctx.createOscillator(), gain = ctx.createGain();
    const start = ctx.currentTime + .015 + i * .12;
    note.type = "sine"; note.frequency.value = hz;
    gain.gain.setValueAtTime(.001, start);
    gain.gain.exponentialRampToValueAtTime(.15, start + .02);
    gain.gain.exponentialRampToValueAtTime(.001, start + .36);
    note.connect(gain); gain.connect(ctx.destination);
    note.start(start); note.stop(start + .38);
    note.onended = () => { note.disconnect(); gain.disconnect(); };
  });
}
const mainPlayer = el("player");
let startingPlayback = null;

function playingTrackId() {
  return mainPlayer.paused || mainPlayer.ended || mainPlayer.error ? null : playerId;
}

function setHistoryPlaybackButton(button, playing) {
  const label = playing ? "Остановить" : "Слушать";
  button.classList.toggle("primary", playing);
  button.title = label;
  button.setAttribute("aria-label", label);
}

function updatePlaybackControls() {
  const id = playingTrackId();
  mainPlayer.closest("section").classList.toggle("playing", id !== null);
  const history = el("history");
  const previous = history.querySelector(".history-listen.primary");
  const current = id === null ? null : history.querySelector(`[data-id="${CSS.escape(id)}"] .history-listen:not([hidden])`);
  if (previous === current) return;
  if (previous) setHistoryPlaybackButton(previous, false);
  if (current) setHistoryPlaybackButton(current, true);
}

function toggleHistoryPlayback(job) {
  message("error");
  if (playingTrackId() === job.id) {
    mainPlayer.pause();
    mainPlayer.currentTime = 0;
  } else playJob(job);
}

async function showPlayerLyrics(id) {
  const section = el("player-lyrics");
  const content = el("player-lyrics-content");
  section.hidden = false;
  content.textContent = "Загрузка…";
  try {
    const data = await getHistoryDetail(id);
    if (playerId !== id) return;
    const lyrics = (data.lyrics ?? data.payload?.lyrics ?? "").replace(/\[[^\]\n]*\]/g, "")
      .replace(/[ \t]+/g, " ").replace(/ *\r?\n */g, "\n").replace(/\n{3,}/g, "\n\n").trim();
    content.textContent = lyrics || "Нет текста для отображения.";
  } catch {
    if (playerId !== id) return;
    content.replaceChildren(dom("p", "meta", "Не удалось загрузить текст песни."),
                            action("Повторить", "text-btn", () => showPlayerLyrics(id)));
  }
}

function selectTrack(job, staged) {
  playerId = job.id;
  stagedTrack = staged;
  el("player-title").textContent = job.request;
  el("player").src = audioPath(job.id);
  el("player-status").textContent = "";
  el("player-instrumental").hidden = !job.instrumental;
  if (job.instrumental) {
    el("player-lyrics").hidden = true;
    el("player-lyrics-content").replaceChildren();
  } else {
    showPlayerLyrics(job.id);
  }
}
function playJob(job) {
  waitingTracks = waitingTracks.filter(id => id !== job.id);
  selectTrack(job, "requested");
  const playback = mainPlayer.play();
  startingPlayback = playback;
  playback.catch(error => {
    if (startingPlayback !== playback || playerId !== job.id || error.name === "AbortError") return;
    el("player-status").textContent = error.name === "NotAllowedError" ? "Нажмите ▶ на плеере, чтобы начать воспроизведение." : "Не удалось воспроизвести трек. Попробуйте скачать файл.";
  }).finally(() => {
    if (startingPlayback === playback) startingPlayback = null;
  });
}
function nextSong() {
  const id = waitingTracks.shift();
  const job = state.jobs.find(item => item.id === id && item.status === "ready");
  if (!job) return;
  if (state.settings.autoplay) playJob(job);
  else selectTrack(job, "ready");
}
function handleReady() {
  // The single generator completes jobs in the FIFO order returned by the server.
  const ready = state.jobs.filter(job => job.status === "ready");
  const ids = new Set(ready.map(item => item.id));
  // After a reload, only announce jobs this tab was waiting for.
  const pending = knownReady === null ? readCache("studio.pendingJobs") : null;
  const fresh = knownReady === null
    ? ready.filter(job => Array.isArray(pending) && pending.includes(job.id))
    : ready.filter(job => !knownReady.has(job.id));
  knownReady = ids;
  const activeIds = state.jobs.filter(active).map(job => job.id);
  cache("studio.pendingJobs", activeIds.length ? activeIds : null);
  const player = el("player");
  if (playerId && !state.history.some(job => job.id === playerId && job.status === "ready")) {
    player.pause(); player.removeAttribute("src"); player.load(); playerId = null;
    stagedTrack = null;
    el("player-title").textContent = "Трек не выбран"; el("player-status").textContent = "";
    el("player-lyrics").hidden = true;
    el("player-instrumental").hidden = true;
    el("player-lyrics-content").replaceChildren();
  }
  waitingTracks = waitingTracks.filter(id => ids.has(id));
  const notice = el("ready-notice");
  if (fresh.length) {
    const latest = fresh.at(-1);
    notice.dataset.id = latest.id;
    message("ready-notice", `Готов трек «${latest.request}».`);
  } else if (!notice.hidden && !ids.has(notice.dataset.id)) {
    message("ready-notice");
  }
  for (const job of fresh) {
    playSignal(state.settings.sound).catch(() => {});
    waitingTracks.push(job.id);
  }
  if (startingPlayback) return;
  const replacePaused = state.settings.autoplay && fresh.length > 0 && player.paused && stagedTrack === null;
  if (state.settings.autoplay && stagedTrack === "ready") {
    playJob(ready.find(job => job.id === playerId));
  } else if (waitingTracks.length && (!playerId || player.ended || stagedTrack === "history" || replacePaused)) {
    nextSong();
  } else if (!playerId && !state.settings.autoplay && ready.length) {
    selectTrack(ready.at(-1), "history");
  }
}
mainPlayer.addEventListener("play", () => { stagedTrack = null; el("player-status").textContent = ""; });
for (const event of ["play", "pause", "ended", "emptied", "error"]) {
  mainPlayer.addEventListener(event, updatePlaybackControls);
}
mainPlayer.addEventListener("ended", nextSong);
let settingsAtOpen = null;
function loadSoundSettings() {
  settingsAtOpen = {...state.settings};
  el("setting-sound").value = settingsAtOpen.sound;
  el("setting-autoplay").checked = settingsAtOpen.autoplay;
}
el("settings-dialog").addEventListener("close", event => {
  if (!event.currentTarget.open) settingsAtOpen = null;
});
el("test-sound").addEventListener("click", () => playSignal(el("setting-sound").value).catch(error => report(error,"settings-error")));
el("settings-form").addEventListener("submit", async event => {
  event.preventDefault();
  const fields = el("settings-fields");
  if (fields.disabled) return;
  const settings = {sound: el("setting-sound").value, autoplay: el("setting-autoplay").checked};
  const close = el("settings-dialog").querySelector("[data-close]");
  fields.disabled = true;
  close.disabled = true;
  try {
    await api("/api/settings", "PUT", settings); state.settings = settings;
    el("settings-dialog").close();
  } catch (error) {
    report(error, "settings-error");
    return;
  } finally {
    fields.disabled = false;
    close.disabled = false;
  }
  await refresh();
});

async function dismissDialog(dialog) {
  if (dialog.id === "confirmation") {
    finishConfirmation?.(false);
    return;
  }
  let unsaved = false;
  if (dialog.id === "settings-dialog") {
    if (el("settings-fields").disabled) return;
    unsaved = settingsAtOpen && (el("setting-sound").value !== settingsAtOpen.sound ||
                                 el("setting-autoplay").checked !== settingsAtOpen.autoplay);
  } else if (dialog.id === "reference-dialog") {
    if (savingReference) return;
    unsaved = referenceHasUnsavedChanges();
  }
  if (unsaved && !await confirmAction("Изменения не сохранятся", "Закрыть окно и сбросить изменения?",
                                       "Закрыть без сохранения", "Продолжить редактирование")) return;
  dialog.close();
}

function isBackdrop(event, dialog) {
  if (event.target !== dialog) return false;
  const bounds = dialog.getBoundingClientRect();
  return event.clientX < bounds.left || event.clientX >= bounds.right ||
         event.clientY < bounds.top || event.clientY >= bounds.bottom;
}

for (const dialog of document.querySelectorAll("dialog")) {
  const close = dialog.querySelector("[data-close]");
  close?.addEventListener("click", () => dismissDialog(dialog));
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    dismissDialog(dialog);
  });
  // A selection drag that finishes on the backdrop must keep the editor open.
  let backdropPress = false;
  dialog.addEventListener("pointerdown", event => {
    backdropPress = event.isPrimary && event.button === 0 && isBackdrop(event, dialog);
    if (backdropPress) event.preventDefault();
  });
  dialog.addEventListener("pointercancel", () => { backdropPress = false; });
  dialog.addEventListener("click", event => {
    if (backdropPress && isBackdrop(event, dialog)) dismissDialog(dialog);
    backdropPress = false;
  });
}

const statusText = {green: "Доступен", yellow: "Проверяем связь", red: "Недоступен"};
let panelFailures = 0;
let lastPanelSuccess = null;

function worstStatus(colors) {
  if (colors.includes("red")) return "red";
  return colors.includes("yellow") ? "yellow" : "green";
}

function renderConnection() {
  const services = state.health?.services || {};
  const app = {...services.app, last_success: lastPanelSuccess, failures: panelFailures || services.app?.failures || 0};
  const browserStatus = panelFailures >= 4 ? "red" : (panelFailures || !lastPanelSuccess ? "yellow" : "green");
  app.status = worstStatus([services.app?.status || "green", browserStatus]);
  if (panelFailures) app.detail = "Браузер не получил состояние панели.";
  const values = {app, ace: services.ace, openrouter: services.openrouter};
  const serviceNames = {app: "Панель в Docker", ace: engineName(state.engine), openrouter: "OpenRouter"};
  const cloud = state.engine === "runware";
  const keyStatus = services.ace?.status === "green" ? "ключ задан" : "проверьте настройки";
  const engineStatus = panelFailures ? "нет связи с панелью" : (cloud ? keyStatus : statusText[services.ace?.status || "yellow"].toLowerCase());
  el("active-engine").textContent = serviceNames.ace + " · " + engineStatus;
  const colors = Object.values(values).map(service => service?.status || "yellow");
  const overall = worstStatus(colors);
  const summary = {green: cloud ? "ключ Runware задан, панель и OpenRouter доступны" : "все доступны",
                   yellow: "идёт проверка связи", red: "есть недоступные сервисы"};
  const indicator = el("connection");
  indicator.dataset.health = overall;
  indicator.setAttribute("aria-label", "Состояние сервисов — " + summary[overall]);

  if (!healthPopover.matches(":popover-open")) return;
  const rows = Object.entries(serviceNames).map(([key, name]) => {
    const service = values[key];
    const color = service?.status || "yellow";
    const row = dom("li", "health-row");
    row.dataset.health = color;
    const dot = dom("span", "health-dot");
    dot.setAttribute("aria-hidden", "true");
    const lines = dom("div", "health-lines");
    const heading = dom("div", "health-service-name", name);
    const failures = service?.failures || 0;
    let label = statusText[color];
    if (key === "app" && color !== "yellow") label = color === "green" ? "Доступна" : "Недоступна";
    if (key === "ace" && cloud) label = color === "green" ? "Ключ задан" : "Проверьте настройки";
    heading.append(dom("span", "health-label", label));
    lines.append(heading);
    if (service?.detail && failures) lines.append(dom("p", "meta", service.detail));
    const facts = [];
    if (service?.last_success && !(key === "ace" && cloud)) {
      const time = new Date(service.last_success * 1000).toLocaleTimeString("ru");
      facts.push("Последний ответ в " + time);
    }
    if (failures && !(key === "ace" && cloud)) facts.push("Неудачных проверок подряд — " + failures);
    if (facts.length) lines.append(dom("p", "meta", facts.join(" · ")));
    const balance = key === "ace" && cloud ? healthBalances.runware :
      key === "openrouter" ? healthBalances.openrouter : null;
    if (balance) {
      lines.append(balance.element);
      balance.refresh();
    }
    row.append(dot, lines);
    return row;
  });
  el("health-services").replaceChildren(...rows);
  el("health-stale").hidden = panelFailures === 0 || !lastPanelSuccess;
  positionHealthPopover();
}
const healthPopover = el("health-popover");
const healthBalances = healthPopover.hasAttribute("data-show-balances") ? {
  runware: createBalanceReadout("runware", api, positionHealthPopover),
  openrouter: createBalanceReadout("openrouter", api, positionHealthPopover),
} : {};
function positionHealthPopover(event) {
  if (!healthPopover.matches(":popover-open") && event?.newState !== "open") return;
  const anchor = el("connection").getBoundingClientRect();
  const spaceBelow = window.innerHeight - anchor.bottom;
  const above = spaceBelow < healthPopover.scrollHeight + 12 && anchor.top > spaceBelow;
  healthPopover.style.right = Math.max(8, document.documentElement.clientWidth - anchor.right) + "px";
  healthPopover.style.top = above ? "auto" : (anchor.bottom + 4) + "px";
  healthPopover.style.bottom = above ? (window.innerHeight - anchor.top + 4) + "px" : "auto";
  healthPopover.style.maxHeight = Math.max(0, (above ? anchor.top : spaceBelow) - 12) + "px";
}
healthPopover.addEventListener("beforetoggle", positionHealthPopover);
healthPopover.addEventListener("toggle", renderConnection);
window.addEventListener("resize", positionHealthPopover);
window.addEventListener("scroll", positionHealthPopover, {passive: true});

async function refresh() {
  const sequence = ++refreshing, version = stateVersion;
  const path = viewerRequestPage === 1 ? "/api/state" : `/api/state?viewer_page=${viewerRequestPage}`;
  let latest;
  try {
    latest = await api(path);
    if (!latest || !Array.isArray(latest.jobs)) throw new Error("Не удалось прочитать состояние панели.");
  } catch {
    if (sequence !== refreshing) return;
    panelFailures++;
    lyricReview.disconnected();
    renderConnection();
    return;
  }
  if (sequence !== refreshing) return;
  panelFailures = 0;
  lastPanelSuccess = Date.now() / 1000;
  if (version !== stateVersion) { renderConnection(); return; }
  state = latest;
  viewerRequestPage = state.viewer_requests?.page ?? 1;
  state.history ??= state.jobs;
  message("model-error", state.model_error || "");
  updateCreateButtons();
  el("regen-draft").disabled = draftBusy;
  renderDraftList(); renderJobs(); renderViewerRequests(state.viewer_requests); renderConnection(); handleReady();
  updatePlaybackControls();
}
async function poll() {
  await refresh();
  window.setTimeout(poll, 2500);
}

const maxClipLength = 180;
const recommendedClipLength = 30;
let referenceSource = null;
let referenceBuffer = null;
let waveformPeaks = [];
let sourceRevision = 0;
let startSeconds = 0;
let endSeconds = 0;
let pointerSelection = null;
let previewSource = null;
let previewVersion = 0;
let previewFrame = null;
let playheadSeconds = 0;
let savingReference = false;
let referenceLoading = null;
let attachedOnOpen = null;
let preparedReference = null;

function stopPreview() {
  previewVersion++;
  cancelAnimationFrame(previewFrame);
  if (previewSource) {
    previewSource.onended = null;
    try { previewSource.stop(); } catch { /* Playback has already ended. */ }
    previewSource.disconnect();
    previewSource = null;
  }
  el("stop-ref").disabled = true;
}
function secondsLabel(seconds) {
  const tenths = Math.round(seconds * 10);
  return Math.floor(tenths / 600) + ":" + String(Math.floor(tenths / 10) % 60).padStart(2, "0") + "," + tenths % 10;
}
function setPlayhead(seconds) {
  playheadSeconds = seconds;
  const duration = referenceBuffer?.duration;
  const marker = el("ref-playhead");
  marker.hidden = !duration;
  if (!duration) {
    el("ref-time").textContent = "";
    el("waveform").setAttribute("aria-valuemax", "0");
    el("waveform").setAttribute("aria-valuenow", "0");
    el("waveform").removeAttribute("aria-valuetext");
    return;
  }
  marker.style.left = Math.min(100, 100 * seconds / duration) + "%";
  const label = secondsLabel(seconds) + " / " + secondsLabel(duration);
  if (label !== el("ref-time").textContent) {
    el("ref-time").textContent = label;
    el("waveform").setAttribute("aria-valuenow", seconds.toFixed(1));
    el("waveform").setAttribute("aria-valuetext", label);
  }
}
async function playFrom(from, until) {
  stopPreview();
  const version = previewVersion;
  setPlayhead(from);
  if (!referenceBuffer || until <= from) return;
  try {
    const ctx = audioEngine();
    await ctx.resume();
    if (version !== previewVersion) return;
    const node = ctx.createBufferSource();
    previewSource = node;
    node.buffer = referenceBuffer;
    node.connect(ctx.destination);
    const when = ctx.currentTime;
    function advance() {
      setPlayhead(Math.min(until, from + ctx.currentTime - when));
      previewFrame = requestAnimationFrame(advance);
    }
    node.onended = () => { stopPreview(); setPlayhead(until); };
    node.start(when, from, until - from);
    el("stop-ref").disabled = false;
    advance();
  } catch (error) {
    if (version === previewVersion) { stopPreview(); report(error, "ref-error"); }
  }
}
function updateConsent() {
  const long = endSeconds - startSeconds > recommendedClipLength + 1e-9;
  el("ref-consent-row").hidden = !long;
  el("apply-reference").disabled = long && !el("ref-consent").checked;
}
const roundSeconds = seconds => Math.round(seconds * 10) / 10;
const formatSeconds = seconds => roundSeconds(seconds).toFixed(1).replace(".", ",");
function maxSelectionEnd() {
  const duration = referenceBuffer.duration;
  return Math.min(duration, roundSeconds(duration) || duration);
}
function selectBounds(start, end, writeInputs) {
  if (start !== startSeconds || end !== endSeconds) el("ref-consent").checked = false;
  startSeconds = start;
  endSeconds = end;
  if (writeInputs) {
    el("clip-start").value = formatSeconds(start);
    el("clip-end").value = formatSeconds(end);
  }
  el("clip-duration").value = formatSeconds(end - start);
  updateConsent();
  drawWave();
}
el("ref-consent").addEventListener("change", updateConsent);
function drawWave() {
  const canvas = el("waveform");
  if (!canvas.clientWidth) return;
  const scale = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  canvas.width = Math.max(1, Math.round(w * scale)); canvas.height = Math.max(1, Math.round(h * scale));
  const ctx = canvas.getContext("2d");
  if (!referenceBuffer) return;
  ctx.scale(scale, scale);
  const accent = getComputedStyle(canvas).color;
  const neutral = getComputedStyle(canvas.parentElement).color;
  const from = startSeconds / referenceBuffer.duration * w;
  const to = endSeconds / referenceBuffer.duration * w;
  ctx.fillStyle = accent;
  ctx.globalAlpha = 0.12;
  ctx.fillRect(from, 0, to - from, h);
  for (let x = 0; x < w; x += 2) {
    const peak = waveformPeaks[Math.min(waveformPeaks.length - 1, Math.floor(x / w * waveformPeaks.length))] || 0;
    const length = Math.max(1, peak * (h - 12));
    const selected = x >= from && x <= to;
    ctx.globalAlpha = selected ? 1 : 0.55;
    ctx.fillStyle = selected ? accent : neutral;
    ctx.fillRect(x, (h - length) / 2, 1.5, length);
  }
  ctx.globalAlpha = 1;
  ctx.fillStyle = accent;
  for (const x of [from, to]) {
    const bounded = Math.min(w - 2, Math.max(0, x - 1));
    ctx.fillRect(bounded, 0, 2, h); ctx.fillRect(Math.min(w - 6, Math.max(0, x - 3)), 0, 6, 10);
  }
}
function prepareWave(buffer) {
  const channel = buffer.getChannelData(0);
  const bins = Math.min(1200, channel.length);
  const peaks = new Float32Array(bins);
  for (let i = 0; i < channel.length; i++) {
    const bin = Math.floor(i / channel.length * bins);
    peaks[bin] = Math.max(peaks[bin], Math.abs(channel[i]));
  }
  return peaks;
}
function resetReference() {
  sourceRevision++;
  preparedReference = null;
  referenceLoading?.abort();
  referenceLoading = null;
  referenceSource = null; referenceBuffer = null; waveformPeaks = [];
  stopPreview(); setPlayhead(0);
  pointerSelection = null;
  startSeconds = 0; endSeconds = 0;
  el("ref-consent").checked = false; updateConsent();
  el("reference-dialog").classList.remove("drag-over");
  el("trim-fields").disabled = true;
  el("clip-start").value = ""; el("clip-end").value = "";
  el("clip-duration").value = "—";
  el("ref-status").textContent = "";
  message("ref-error"); drawWave();
}
async function loadReference(source) {
  resetReference();
  referenceSource = source;
  if (!source) return;
  const revision = sourceRevision;
  try {
    el("ref-status").textContent = "Загружаем волновую форму…";
    let bytes;
    if (source.file) {
      if (source.file.size > 64 * 1024 * 1024) throw new Error("Размер файла должен быть не больше 64 МБ.");
      bytes = await source.file.arrayBuffer();
    } else {
      referenceLoading = new AbortController();
      const response = await fetch(refPath(source.id), {signal: referenceLoading.signal});
      if (!response.ok) throw new Error("Не удалось загрузить аудиореференс.");
      bytes = await response.arrayBuffer();
    }
    if (revision !== sourceRevision) return;
    const buffer = await audioEngine().decodeAudioData(bytes);
    if (revision !== sourceRevision) return;
    if (!(buffer.duration > 0)) throw new Error("Файл не содержит аудиозапись.");
    referenceBuffer = buffer;
    waveformPeaks = prepareWave(buffer);
    el("trim-fields").disabled = false;
    el("ref-status").textContent = (source.file?.name || source.name || "Фрагмент") + " · " + formatSeconds(buffer.duration) + " с. Выберите до 180 с.";
    el("waveform").setAttribute("aria-valuemax", buffer.duration.toFixed(1));
    selectBounds(0, Math.min(maxSelectionEnd(), maxClipLength), true);
    setPlayhead(0);
  } catch (error) {
    if (revision !== sourceRevision) return;
    el("ref-status").textContent = "";
    message("ref-error", error.name === "EncodingError" ? "Браузер не смог прочитать запись. Выберите WAV, MP3 или другой поддерживаемый аудиофайл." : error.message || "Не удалось открыть запись.");
  }
}
el("open-reference").addEventListener("click", () => {
  attachedOnOpen = referenceId || null;
  const named = state.presets.map(preset => [preset.id, preset.name]);
  if (referenceId && !named.some(([id]) => id === referenceId)) named.push([referenceId, "Фрагмент черновика"]);
  fillSelect(el("ref-presets"), [["", "Выберите пресет"], ...named], referenceId);
  el("ref-file").value = ""; el("preset-name").value = "";
  el("reference-dialog").showModal();
  loadReference(referenceId ? {id: referenceId, name: el("ref-presets").selectedOptions[0]?.text} : null);
});
el("reference-dialog").addEventListener("close", event => {
  if (!event.currentTarget.open) resetReference();
});
function selectReferenceFile(file) {
  el("ref-presets").value = ""; el("preset-name").value = "";
  loadReference(file ? {file} : null);
}
el("ref-file").addEventListener("change", () => selectReferenceFile(el("ref-file").files[0]));
const referenceDialog = el("reference-dialog");
function draggingFiles(event) {
  return Array.from(event.dataTransfer.types).includes("Files");
}
function showFileDrop(event) {
  if (!draggingFiles(event)) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = savingReference ? "none" : "copy";
  referenceDialog.classList.toggle("drag-over", !savingReference);
}
referenceDialog.addEventListener("dragenter", showFileDrop, true);
referenceDialog.addEventListener("dragover", showFileDrop, true);
referenceDialog.addEventListener("dragleave", event => {
  if (!referenceDialog.contains(event.relatedTarget)) referenceDialog.classList.remove("drag-over");
});
referenceDialog.addEventListener("drop", event => {
  if (!draggingFiles(event)) return;
  event.preventDefault();
  referenceDialog.classList.remove("drag-over");
  if (savingReference) return;
  const files = event.dataTransfer.files;
  if (files.length !== 1) { message("ref-error", "Перетащите один аудиофайл."); return; }
  el("ref-file").files = files;
  selectReferenceFile(files[0]);
}, true);
el("ref-presets").addEventListener("change", () => {
  el("ref-file").value = ""; el("preset-name").value = "";
  const select = el("ref-presets");
  loadReference(select.value ? {id: select.value, name: select.selectedOptions[0].text} : null);
});
function parseSeconds(input) {
  const value = input.value.trim().replace(",", ".");
  return /^(?:\d+(?:\.\d*)?|\.\d+)$/.test(value) ? roundSeconds(Number(value)) : NaN;
}
function enteredBounds() {
  const start = parseSeconds(el("clip-start"));
  const end = parseSeconds(el("clip-end"));
  const limit = maxSelectionEnd();
  if (!Number.isFinite(start) || !Number.isFinite(end) || end > roundSeconds(limit)) return null;
  // The last displayed tenth can extend just past the decoded file.
  const boundedEnd = roundSeconds(limit) === 0 ? limit : Math.min(limit, end);
  return start < boundedEnd && boundedEnd - start <= maxClipLength + 1e-9 ? [start, boundedEnd] : null;
}
function referenceHasUnsavedChanges() {
  if (referenceSource?.file || (referenceSource?.id || null) !== attachedOnOpen) return true;
  if (el("preset-name").value.trim() || el("ref-consent").checked) return true;
  if (!referenceBuffer) return false;
  const bounds = enteredBounds();
  return !bounds || bounds[0] !== 0 || bounds[1] !== Math.min(maxSelectionEnd(), maxClipLength);
}
function readBounds(writeInputs = false) {
  if (!referenceBuffer) return false;
  const bounds = enteredBounds();
  if (!bounds) {
    el("clip-duration").value = "—";
    el("apply-reference").disabled = true;
    message("ref-error", "Проверьте начало и конец фрагмента. Длина должна быть больше нуля и до 180 секунд.");
    return false;
  }
  selectBounds(bounds[0], bounds[1], writeInputs);
  message("ref-error");
  return true;
}
function wholePresetSelected() {
  return referenceSource?.id && !el("preset-name").value.trim() &&
    startSeconds === 0 && endSeconds === maxSelectionEnd() &&
    referenceBuffer.duration <= maxClipLength &&
    (referenceBuffer.duration <= recommendedClipLength || el("ref-consent").checked);
}
for (const id of ["clip-start", "clip-end"]) {
  el(id).addEventListener("input", () => { stopPreview(); readBounds(); });
  el(id).addEventListener("blur", () => readBounds(true));
}
function pointerTime(event) {
  const rect = el("waveform").getBoundingClientRect();
  return Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width)) * referenceBuffer.duration;
}
function dragSelection(event) {
  if (!pointerSelection || event.pointerId !== pointerSelection.id || !referenceBuffer) return;
  if (!pointerSelection.dragging) {
    if (Math.abs(event.clientX - pointerSelection.x) < 5) return;
    pointerSelection.dragging = true;
    stopPreview();
  }
  const time = pointerTime(event);
  const limit = maxSelectionEnd();
  if (pointerSelection.handle === "start") {
    const lastStart = Math.max(0, roundSeconds(roundSeconds(endSeconds) - .1));
    const firstStart = Math.max(0, roundSeconds(endSeconds - maxClipLength));
    selectBounds(Math.min(lastStart, Math.max(firstStart, roundSeconds(time))), endSeconds, true);
  } else if (pointerSelection.handle === "end") {
    const firstEnd = roundSeconds(startSeconds + .1);
    selectBounds(startSeconds, Math.min(limit, Math.max(firstEnd, Math.min(startSeconds + maxClipLength, roundSeconds(time)))), true);
  } else {
    const length = roundSeconds(pointerSelection.end - pointerSelection.start);
    const shifted = roundSeconds(pointerSelection.start + time - pointerSelection.anchor);
    const start = Math.max(0, Math.min(roundSeconds(limit - length), shifted));
    selectBounds(start, Math.min(limit, roundSeconds(start + length) || limit), true);
  }
  message("ref-error");
}
el("waveform").addEventListener("pointerdown", event => {
  if (!event.isPrimary || event.button !== 0 || !referenceBuffer || savingReference) return;
  const time = pointerTime(event);
  const threshold = referenceBuffer.duration * 12 / el("waveform").clientWidth;
  let handle;
  if (time > startSeconds + threshold && time < endSeconds - threshold) handle = "move";
  else handle = Math.abs(time - startSeconds) < Math.abs(time - endSeconds) ? "start" : "end";
  pointerSelection = {id: event.pointerId, x: event.clientX, handle, anchor: time, start: startSeconds, end: endSeconds, dragging: false};
  el("waveform").setPointerCapture(event.pointerId);
});
el("waveform").addEventListener("pointermove", dragSelection);
el("waveform").addEventListener("pointerup", event => {
  if (!pointerSelection || pointerSelection.id !== event.pointerId || !referenceBuffer) return;
  if (!pointerSelection.dragging) playFrom(pointerTime(event), referenceBuffer.duration);
  pointerSelection = null;
});
el("waveform").addEventListener("lostpointercapture", () => { pointerSelection = null; });
el("waveform").addEventListener("keydown", event => {
  if (!referenceBuffer || savingReference) return;
  const duration = referenceBuffer.duration;
  const step = event.shiftKey ? 5 : 1;
  const positions = {ArrowLeft: Math.max(0, playheadSeconds - step),
                     ArrowRight: Math.min(duration, playheadSeconds + step), Home: 0, End: duration};
  if (Object.hasOwn(positions, event.key)) {
    event.preventDefault();
    if (previewSource) playFrom(positions[event.key], duration);
    else setPlayhead(positions[event.key]);
  } else if (event.key === " " || event.key === "Enter") {
    event.preventDefault();
    if (previewSource) stopPreview();
    else playFrom(playheadSeconds < duration ? playheadSeconds : 0, duration);
  }
});
window.addEventListener("resize", drawWave);
window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", drawWave);
el("preview-ref").addEventListener("click", () => {
  if (readBounds(true)) playFrom(startSeconds, wholePresetSelected() ? referenceBuffer.duration : endSeconds);
});
el("stop-ref").addEventListener("click", stopPreview);
async function prepareSelectedReference() {
  if (wholePresetSelected()) return referenceSource.id;
  const name = el("preset-name").value.trim();
  if (preparedReference?.start === startSeconds && preparedReference.end === endSeconds && preparedReference.name === name) {
    return preparedReference.id;
  }
  const data = new FormData();
  if (referenceSource.file) data.append("file", referenceSource.file);
  else data.append("source_id", referenceSource.id);
  data.append("start", String(startSeconds)); data.append("end", String(endSeconds));
  data.append("long_confirmed", String(el("ref-consent").checked));
  if (name) data.append("name", name);
  const result = await api("/api/references", "POST", data);
  preparedReference = {id: result.id, start: startSeconds, end: endSeconds, name};
  return result.id;
}
el("reference-form").addEventListener("submit", async event => {
  event.preventDefault();
  if ((state.engine || "ace_step") !== "ace_step" || savingReference || !readBounds() || !referenceSource || el("apply-reference").disabled) return;
  savingReference = true;
  const id = selectedDraft;
  const close = document.querySelector('[data-close="reference-dialog"]');
  stopPreview(); close.disabled = true; el("trim-fields").disabled = true;
  el("ref-file").disabled = true; el("ref-presets").disabled = true;
  el("ref-status").textContent = "Применяем фрагмент…";
  try {
    const clipId = await prepareSelectedReference();
    if (selectedDraft !== id) throw new Error("Черновик больше недоступен.");
    await persistDraft(clipId);
    el("reference-dialog").close(); await refresh();
  } catch (error) { report(error, "ref-error"); el("ref-status").textContent = "Не удалось применить фрагмент."; }
  finally {
    savingReference = false; close.disabled = false; el("trim-fields").disabled = !referenceBuffer;
    el("ref-file").disabled = false; el("ref-presets").disabled = false;
  }
});
document.querySelector('form[action="/logout"]').addEventListener("submit", clearStudioCache);
const renderViewerRequests = createViewerInbox(page => {
  viewerRequestPage = page;
  return refresh();
});
initSettingsTabs(loadSoundSettings);
poll();
