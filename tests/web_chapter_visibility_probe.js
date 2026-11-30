// R02 regression: chapter visibility while transcript editing and racing saves.
// Uses the real app.js handlers and the real renderJob/renderChapters, with a
// minimal synthetic DOM and controlled network promises. No browser/backend.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(
  path.resolve(__dirname, "../app/static/app.js"),
  "utf8",
);
const marker = "(async function init() {";
if (!source.includes(marker)) throw new Error("app.js bootstrap marker changed");

class Element {
  constructor(tag = "div") {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.value = "";
    this.textContent = "";
    this.className = "";
    this.disabled = false;
    this.classList = { add() {}, remove() {}, toggle() {} };
  }
  append(...nodes) {
    this.children.push(...nodes);
  }
  replaceChildren(...nodes) {
    this.children = nodes;
  }
  addEventListener() {}
  querySelectorAll(selector) {
    const matches = (node) => {
      if (selector.startsWith(".")) {
        return node.className.split(" ").includes(selector.slice(1));
      }
      if (selector === "p[data-index]") {
        return node.tag === "p" && node.dataset.index != null;
      }
      if (selector === "p") return node.tag === "p";
      if (selector === "select.speaker-select") {
        return node.tag === "select" && node.className === "speaker-select";
      }
      if (selector === "input[data-speaker-id]") {
        return node.tag === "input" && node.dataset.speakerId != null;
      }
      return false;
    };
    return this.children.flatMap((node) => [
      ...(matches(node) ? [node] : []),
      ...node.querySelectorAll(selector),
    ]);
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function job(
  text = "original text",
  chapters = [],
  speakers = [{ id: "S1", name: "Synthetic" }]
) {
  return {
    id: "A",
    title: "Synthetic A",
    status: "done",
    paragraphs: [{ start: 0, text, speaker_id: "S1" }],
    speakers,
    chapters,
  };
}

function setup() {
  const roots = new Map();
  const toastLog = [];
  const warnings = [];
  const root = (selector) => {
    if (!roots.has(selector)) roots.set(selector, new Element());
    return roots.get(selector);
  };
  const context = vm.createContext({
    document: {
      querySelector: root,
      querySelectorAll(selector) {
        const [first, ...rest] = selector.split(" ");
        return root(first).querySelectorAll(rest.join(" "));
      },
      createElement: (tag) => new Element(tag),
      createTextNode: (text) => {
        const node = new Element("text");
        node.textContent = text;
        return node;
      },
    },
    localStorage: { setItem() {}, getItem() { return null; } },
    console: { warn: (error) => warnings.push(String(error)), log: console.log },
    setTimeout,
    clearTimeout,
    structuredClone,
    toastLog,
  });
  vm.runInContext(source.slice(0, source.indexOf(marker)), context);
  vm.runInContext(
    `
    globalThis.probe = {
      state,
      saveTranscript,
      runAutoChapters,
      refreshJobState,
      toggleTranscriptEditing,
      renderJob,
      saveSpeakers,
      saveChapters,
      addChapter,
    };
    renderJobs = () => {};
    switchTab = () => {};
    toast = (message, kind) => globalThis.toastLog.push({ message, kind: kind || "" });
    api = (...args) => globalThis.mockAPI(...args);
    `,
    context,
  );
  const probe = context.probe;
  probe.state.job = job();
  probe.state.selectedJobId = "A";
  probe.state.editing = false;
  probe.state.draftVersion = 0;
  probe.state.mutationVersion = 0;
  probe.state.snapshotVersion = 0;
  probe.state.saveRequest = 0;
  probe.state.chapterRequest = 0;
  probe.state.refreshRequest = 0;
  probe.renderJob(probe.state.job);
  return { context, probe, root, toastLog, warnings };
}

function beginDraft(harness, text) {
  const { probe, root } = harness;
  probe.toggleTranscriptEditing();
  const draft = root("#transcript").querySelectorAll("p[data-index]")[0];
  assert.ok(draft, "editable transcript paragraph was rendered");
  draft.textContent = text;
  probe.state.draftVersion += 1;
  return draft;
}

function speakerInput(harness, index = 0) {
  return harness.root("#speaker-inputs")
    .querySelectorAll("input[data-speaker-id]")[index];
}

function chapterTitle(harness, index = 0) {
  return harness.root("#chapter-editor")
    .querySelectorAll(".chapter-title")[index];
}

function chapterTitles(harness) {
  return harness.root("#chapter-editor")
    .querySelectorAll(".chapter-title")
    .map((input) => input.value);
}

function observe(harness, draftText) {
  const { probe, root } = harness;
  const renderedParagraphs = root("#transcript").querySelectorAll("p");
  return {
    editing: probe.state.editing,
    state_text: probe.state.job.paragraphs[0].text,
    state_chapters: probe.state.job.chapters.length,
    rendered_chapters: root("#chapter-editor").querySelectorAll(".chapter-row").length,
    rendered_text: renderedParagraphs[0] ? renderedParagraphs[0].textContent : null,
    draft_text: draftText,
  };
}

function installChapterAndSaveMock(harness, chapter, save, server) {
  harness.context.mockAPI = (url) => {
    if (url.endsWith("/chapters/auto")) return chapter.promise;
    if (url.endsWith("/paragraphs")) return save.promise;
    if (url === "/api/jobs/A") return Promise.resolve(structuredClone(server.value));
    return Promise.reject(new Error(`unexpected URL ${url}`));
  };
}

async function chapterFirst() {
  const harness = setup();
  const chapter = deferred();
  const save = deferred();
  const server = { value: job() };
  installChapterAndSaveMock(harness, chapter, save, server);
  const chapterTask = harness.probe.runAutoChapters();
  const draft = beginDraft(harness, "newer saved text");
  const saveTask = harness.probe.saveTranscript();
  const latest = job("newer saved text", [{ start: 0, title: "Generated" }]);
  server.value = latest;
  chapter.resolve(structuredClone(latest));
  await chapterTask;
  const afterChapter = observe(harness, draft.textContent);
  assert.equal(afterChapter.state_chapters, 1);
  assert.equal(afterChapter.rendered_chapters, 1);
  assert.equal(afterChapter.editing, true);
  assert.equal(afterChapter.draft_text, "newer saved text");

  save.resolve(job("newer saved text", []));
  await saveTask;
  const final = observe(harness, draft.textContent);
  assert.equal(final.editing, false);
  assert.equal(final.state_chapters, 1);
  assert.equal(final.rendered_chapters, 1);
  assert.equal(final.state_text, "newer saved text");
  assert.equal(final.rendered_text, "newer saved text");
  return { afterChapter, final };
}

async function saveFirst() {
  const harness = setup();
  const chapter = deferred();
  const save = deferred();
  const server = { value: job() };
  installChapterAndSaveMock(harness, chapter, save, server);
  const chapterTask = harness.probe.runAutoChapters();
  const draft = beginDraft(harness, "newer saved text");
  const saveTask = harness.probe.saveTranscript();
  save.resolve(job("newer saved text", []));
  await saveTask;
  const afterSave = observe(harness, draft.textContent);
  assert.equal(afterSave.rendered_chapters, 0);
  assert.equal(afterSave.editing, false);

  const latest = job("newer saved text", [{ start: 0, title: "Generated" }]);
  server.value = latest;
  chapter.resolve(structuredClone(latest));
  await chapterTask;
  const final = observe(harness, draft.textContent);
  assert.equal(final.state_chapters, 1);
  assert.equal(final.rendered_chapters, 1);
  assert.equal(final.editing, false);
  assert.equal(final.rendered_text, "newer saved text");
  return { afterSave, final };
}

async function newDraftDuringSave() {
  const harness = setup();
  const chapter = deferred();
  const save = deferred();
  const server = { value: job() };
  installChapterAndSaveMock(harness, chapter, save, server);
  const chapterTask = harness.probe.runAutoChapters();
  const draft = beginDraft(harness, "saved text");
  const saveTask = harness.probe.saveTranscript();
  const latest = job("saved text", [{ start: 0, title: "Generated" }]);
  server.value = latest;
  chapter.resolve(structuredClone(latest));
  await chapterTask;
  draft.textContent = "newer unsaved draft";
  harness.probe.state.draftVersion += 1;
  save.resolve(job("saved text", []));
  await saveTask;
  const final = observe(harness, draft.textContent);
  assert.equal(final.editing, true);
  assert.equal(final.rendered_chapters, 1);
  assert.equal(final.state_text, "saved text");
  assert.equal(final.draft_text, "newer unsaved draft");
  assert.equal(final.rendered_text, "newer unsaved draft");
  assert.ok(
    harness.toastLog.some((entry) => entry.message.includes("当前还有未保存草稿")),
    "new draft completion was reported",
  );
  return final;
}

async function newDraftOnNormalSave() {
  const harness = setup();
  const save = deferred();
  harness.context.mockAPI = (url) => {
    if (url.endsWith("/paragraphs")) return save.promise;
    return Promise.reject(new Error(`unexpected URL ${url}`));
  };
  const draft = beginDraft(harness, "saved text");
  const saveTask = harness.probe.saveTranscript();
  draft.textContent = "newer unsaved draft";
  harness.probe.state.draftVersion += 1;
  save.resolve(job("saved text", [{ start: 0, title: "From save" }]));
  await saveTask;
  const final = observe(harness, draft.textContent);
  assert.equal(final.editing, true);
  assert.equal(final.state_text, "saved text");
  assert.equal(final.state_chapters, 1);
  assert.equal(final.rendered_chapters, 1);
  assert.equal(final.rendered_text, "newer unsaved draft");
  assert.ok(
    harness.toastLog.some((entry) => entry.message.includes("当前还有未保存草稿")),
    "normal save with new draft reported the draft",
  );
  return final;
}

async function chapterDraftSurvivesRefresh() {
  const harness = setup();
  harness.probe.state.job = job("original text", [
    { start: 0, title: "Saved chapter" },
  ]);
  harness.probe.renderJob(harness.probe.state.job);
  const draft = beginDraft(harness, "body draft");
  const title = chapterTitle(harness);
  title.value = "UNSAVED chapter title";
  harness.context.mockAPI = async () =>
    structuredClone(harness.probe.state.job);
  const unchanged = await harness.probe.refreshJobState("A");
  assert.equal(unchanged, true);
  assert.equal(chapterTitle(harness).value, "UNSAVED chapter title");
  assert.equal(draft.textContent, "body draft");
  assert.equal(harness.toastLog.length, 0);

  const changed = job("original text", [
    { start: 0, title: "Changed on server" },
  ]);
  harness.context.mockAPI = async () => structuredClone(changed);
  const conflicted = await harness.probe.refreshJobState("A");
  assert.equal(conflicted, true);
  assert.equal(chapterTitle(harness).value, "UNSAVED chapter title");
  assert.equal(harness.probe.state.job.chapters[0].title, "Changed on server");
  assert.ok(
    harness.toastLog.some((entry) => entry.message.includes("服务器章节已更新")),
    "server chapter conflict was reported",
  );

  const clean = setup();
  clean.probe.state.job = job("original text", [
    { start: 0, title: "Saved chapter" },
  ]);
  clean.probe.renderJob(clean.probe.state.job);
  clean.context.mockAPI = async () =>
    structuredClone(job("original text", [
      { start: 0, title: "Latest server chapter" },
    ]));
  await clean.probe.refreshJobState("A");
  assert.equal(chapterTitle(clean).value, "Latest server chapter");

  return {
    unchanged_refresh_title: chapterTitle(harness).value,
    conflict_toast: harness.toastLog.map((entry) => entry.message),
    no_draft_title: chapterTitle(clean).value,
  };
}

async function chapterOperationsSurviveRefresh() {
  const harness = setup();
  harness.probe.state.job = job("original text", [
    { start: 0, title: "Saved chapter" },
  ]);
  harness.probe.renderJob(harness.probe.state.job);
  beginDraft(harness, "body draft");
  harness.probe.addChapter();
  let rows = harness.root("#chapter-editor").querySelectorAll(".chapter-row");
  assert.equal(rows.length, 2);
  rows[1].querySelector(".chapter-title").value = "Added draft";
  harness.context.mockAPI = async () =>
    structuredClone(harness.probe.state.job);
  await harness.probe.refreshJobState("A");
  assert.equal(harness.root("#chapter-editor").querySelectorAll(".chapter-row").length, 2);
  assert.equal(chapterTitle(harness, 1).value, "Added draft");
  const afterAdd = chapterTitles(harness);

  rows = harness.root("#chapter-editor").querySelectorAll(".chapter-row");
  rows[0].querySelector(".chapter-title").value = "Edited draft";
  const container = harness.root("#chapter-editor");
  container.children = container.children.filter((node) => node !== rows[1]);
  await harness.probe.refreshJobState("A");
  assert.equal(harness.root("#chapter-editor").querySelectorAll(".chapter-row").length, 1);
  assert.equal(chapterTitle(harness).value, "Edited draft");
  const afterDelete = chapterTitles(harness);

  container.children = [];
  await harness.probe.refreshJobState("A");
  assert.equal(harness.root("#chapter-editor").querySelectorAll(".chapter-row").length, 0);
  return {
    after_add: afterAdd,
    after_modify_and_delete: afterDelete,
    after_delete_all: chapterTitles(harness),
  };
}

async function speakerDraftSurvivesBodySave() {
  const harness = setup();
  const chapter = deferred();
  const save = deferred();
  const server = { value: job() };
  installChapterAndSaveMock(harness, chapter, save, server);
  const chapterTask = harness.probe.runAutoChapters();
  const body = beginDraft(harness, "saved transcript");
  const saveTask = harness.probe.saveTranscript();
  speakerInput(harness).value = "UNSAVED speaker name";

  const latest = job("saved transcript", [{ start: 0, title: "Generated" }]);
  server.value = latest;
  chapter.resolve(structuredClone(latest));
  await chapterTask;
  const during = speakerInput(harness).value;
  save.resolve(job("saved transcript", []));
  await saveTask;
  const after = speakerInput(harness).value;
  assert.equal(during, "UNSAVED speaker name");
  assert.equal(after, "UNSAVED speaker name");
  assert.equal(harness.probe.state.editing, false);
  assert.equal(body.textContent, "saved transcript");
  assert.equal(
    harness.root("#chapter-editor").querySelectorAll(".chapter-row").length,
    1
  );
  return { speaker_during_refresh: during, speaker_after_save: after };
}

async function speakerDraftSurvivesSaveFirst() {
  const harness = setup();
  const chapter = deferred();
  const save = deferred();
  const server = { value: job() };
  installChapterAndSaveMock(harness, chapter, save, server);
  const chapterTask = harness.probe.runAutoChapters();
  beginDraft(harness, "saved transcript");
  const saveTask = harness.probe.saveTranscript();
  speakerInput(harness).value = "UNSAVED speaker name";

  save.resolve(job("saved transcript", []));
  await saveTask;
  assert.equal(speakerInput(harness).value, "UNSAVED speaker name");
  const latest = job("saved transcript", [{ start: 0, title: "Generated" }]);
  server.value = latest;
  chapter.resolve(structuredClone(latest));
  await chapterTask;
  assert.equal(speakerInput(harness).value, "UNSAVED speaker name");
  return { speaker_after_save: speakerInput(harness).value };
}

async function speakerDraftRefreshFailureRecovery() {
  const harness = setup();
  const draft = beginDraft(harness, "body draft");
  speakerInput(harness).value = "UNSAVED speaker name";
  const latest = job(
    "saved transcript",
    [{ start: 0, title: "Recovered" }],
    [{ id: "S1", name: "Server name" }]
  );
  let calls = 0;
  harness.context.mockAPI = () => {
    calls += 1;
    if (calls === 1) return Promise.reject(new Error("synthetic refresh failure"));
    return Promise.resolve(structuredClone(latest));
  };
  assert.equal(await harness.probe.refreshJobState("A"), false);
  assert.equal(speakerInput(harness).value, "UNSAVED speaker name");
  assert.equal(await harness.probe.refreshJobState("A"), true);
  assert.equal(speakerInput(harness).value, "UNSAVED speaker name");
  assert.equal(draft.textContent, "body draft");
  return {
    speaker_after_failure: "UNSAVED speaker name",
    speaker_after_recovery: speakerInput(harness).value,
    server_name: harness.probe.state.job.speakers[0].name,
  };
}

async function speakerSaveResponseKeepsNewInput() {
  const harness = setup();
  const save = deferred();
  harness.context.mockAPI = (url) => {
    if (url.endsWith("/speakers")) return save.promise;
    return Promise.reject(new Error(`unexpected URL ${url}`));
  };
  speakerInput(harness).value = "Submitted name";
  const task = harness.probe.saveSpeakers();
  speakerInput(harness).value = "Newer unsaved name";
  save.resolve(job("original text", [], [{ id: "S1", name: "Submitted name" }]));
  await task;
  assert.equal(speakerInput(harness).value, "Newer unsaved name");
  assert.equal(harness.probe.state.job.speakers[0].name, "Submitted name");
  assert.ok(
    harness.toastLog.some((entry) => entry.message.includes("当前还有未保存姓名草稿")),
    "speaker save reported the newer draft",
  );
  return {
    input_after_response: speakerInput(harness).value,
    state_name: harness.probe.state.job.speakers[0].name,
  };
}

async function speakerWithoutDraftShowsLatest() {
  const harness = setup();
  const draft = beginDraft(harness, "body draft");
  harness.context.mockAPI = async () =>
    structuredClone(job("original text", [], [{ id: "S1", name: "Server name" }]));
  await harness.probe.refreshJobState("A");
  assert.equal(speakerInput(harness).value, "Server name");
  assert.equal(draft.textContent, "body draft");
  return {
    speaker_value: speakerInput(harness).value,
    body_draft: draft.textContent,
  };
}

async function refreshFailureRecovery() {
  const harness = setup();
  const draft = beginDraft(harness, "unsaved during refresh");
  const latest = job("saved text", [{ start: 0, title: "Recovered" }]);
  let calls = 0;
  harness.context.mockAPI = () => {
    calls += 1;
    if (calls === 1) return Promise.reject(new Error("synthetic refresh failure"));
    return Promise.resolve(structuredClone(latest));
  };
  const first = await harness.probe.refreshJobState("A");
  const afterFailure = observe(harness, draft.textContent);
  assert.equal(first, false);
  assert.equal(afterFailure.state_chapters, 0);
  assert.equal(afterFailure.rendered_chapters, 0);
  assert.equal(afterFailure.editing, true);
  assert.equal(afterFailure.draft_text, "unsaved during refresh");

  const second = await harness.probe.refreshJobState("A");
  const afterRecovery = observe(harness, draft.textContent);
  assert.equal(second, true);
  assert.equal(afterRecovery.state_chapters, 1);
  assert.equal(afterRecovery.rendered_chapters, 1);
  assert.equal(afterRecovery.editing, true);
  assert.equal(afterRecovery.draft_text, "unsaved during refresh");
  return { afterFailure, afterRecovery };
}

(async () => {
  const chapterFirstResult = await chapterFirst();
  const saveFirstResult = await saveFirst();
  const newDraftResult = await newDraftDuringSave();
  const normalDraftResult = await newDraftOnNormalSave();
  const chapterDraftResult = await chapterDraftSurvivesRefresh();
  const chapterOperationsResult = await chapterOperationsSurviveRefresh();
  const speakerFirstResult = await speakerDraftSurvivesBodySave();
  const speakerSaveFirstResult = await speakerDraftSurvivesSaveFirst();
  const speakerFailureResult = await speakerDraftRefreshFailureRecovery();
  const speakerSaveResponseResult = await speakerSaveResponseKeepsNewInput();
  const speakerLatestResult = await speakerWithoutDraftShowsLatest();
  const refreshResult = await refreshFailureRecovery();
  console.log(JSON.stringify({
    chapter_response_before_save: chapterFirstResult,
    save_response_before_chapter: saveFirstResult,
    new_draft_during_save: newDraftResult,
    new_draft_on_normal_save: normalDraftResult,
    chapter_draft_survives_refresh: chapterDraftResult,
    chapter_operations_survive_refresh: chapterOperationsResult,
    speaker_draft_chapter_first: speakerFirstResult,
    speaker_draft_save_first: speakerSaveFirstResult,
    speaker_draft_refresh_failure: speakerFailureResult,
    speaker_save_response_keeps_new_input: speakerSaveResponseResult,
    speaker_without_draft_shows_latest: speakerLatestResult,
    refresh_failure_recovery: refreshResult,
  }, null, 2));
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
