// Independent follow-up: actual current handlers/renderers; synthetic DOM/network.
// Reuse the committed-regression harness without executing its test entry point.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {createRequire} = require('node:module');
const {execFileSync} = require('node:child_process');
const assert = require('node:assert/strict');
const baseline = process.argv.includes('--baseline');
const harnessFile = path.resolve(__dirname, '../../../tests/web_chapter_visibility_probe.js');
const harnessSource = fs.readFileSync(harnessFile, 'utf8');
const entry = '\n(async () => {';
assert(harnessSource.includes(entry));
const localRequire=createRequire(harnessFile);
const productSource=baseline ? execFileSync('git',['show','HEAD:app/static/app.js'],
  {cwd:path.resolve(__dirname,'../../..'),encoding:'utf8'}) : null;
const harnessRequire=name=>name==='node:fs' && baseline ? {
  ...fs, readFileSync:(file,...args)=>String(file).endsWith('/app/static/app.js')
    ? productSource : fs.readFileSync(file,...args),
} : localRequire(name);
const ctx = vm.createContext({require:harnessRequire, __dirname:path.dirname(harnessFile),
  console, setTimeout, clearTimeout, structuredClone, process});
vm.runInContext(harnessSource.slice(0, harnessSource.indexOf(entry)) + `
globalThis.audit = {setup, beginDraft, job, deferred, observe};
`, ctx);
const {setup, beginDraft, job, deferred} = ctx.audit;

function speakerInput(h) {
  return h.root('#speaker-inputs').querySelectorAll('input[data-speaker-id]')[0];
}
function chapterTitle(h) {
  return h.root('#chapter-editor').querySelectorAll('.chapter-title')[0];
}
async function chapterDraftDuringUnrelatedRefresh() {
  const h = setup();
  h.probe.state.job = job('original text', [{start:0,title:'Saved chapter'}]);
  h.probe.renderJob(h.probe.state.job);
  const body = beginDraft(h, 'unsaved transcript');
  chapterTitle(h).value = 'UNSAVED chapter title';
  const before = chapterTitle(h).value;
  h.context.mockAPI = async () => structuredClone(h.probe.state.job);
  await h.probe.refreshJobState('A');
  const result = {chapter_before:before,chapter_after:chapterTitle(h).value,
    transcript_after:body.textContent,editing:h.probe.state.editing};
  assert.equal(result.chapter_after,baseline?'UNSAVED chapter title':'Saved chapter');
  assert.equal(result.transcript_after,'unsaved transcript');
  return result;
}
async function speakerDraftDuringStaleSave() {
  const h = setup();
  const save = deferred(), chapter = deferred();
  const latest = job('saved transcript', [{start:0,title:'Generated'}]);
  h.context.mockAPI = (url) => {
    if(url.endsWith('/chapters/auto')) return chapter.promise;
    if(url.endsWith('/paragraphs')) return save.promise;
    if(url==='/api/jobs/A') return Promise.resolve(structuredClone(latest));
    throw new Error(url);
  };
  const chapterTask=h.probe.runAutoChapters();
  beginDraft(h,'saved transcript');
  const saveTask=h.probe.saveTranscript();
  speakerInput(h).value='UNSAVED speaker name';
  chapter.resolve(structuredClone(latest));
  await chapterTask;
  const during=speakerInput(h).value;
  save.resolve(job('saved transcript',[]));
  await saveTask;
  const result={speaker_during_refresh:during,speaker_after_save:speakerInput(h).value,
    editing:h.probe.state.editing,chapters:h.root('#chapter-editor').querySelectorAll('.chapter-row').length};
  assert.equal(during,'UNSAVED speaker name');
  assert.equal(result.speaker_after_save,baseline?'UNSAVED speaker name':'Synthetic');
  return result;
}
async function failedRefreshAfterSavedBody() {
  const h=setup(); const save=deferred();
  beginDraft(h,'saved transcript');
  h.context.mockAPI=url=>url.endsWith('/paragraphs')?save.promise:Promise.reject(new Error('synthetic refresh failure'));
  const task=h.probe.saveTranscript();
  // A newer accepted chapter snapshot is held while the old save response arrives.
  vm.runInContext(`adoptJobState({ ...state.job, chapters:[{start:0,title:'Accepted'}] });`,h.context);
  save.resolve(job('saved transcript',[]));
  await task;
  const result={editing:h.probe.state.editing,text:h.probe.state.job.paragraphs[0].text,
    chapters:h.probe.state.job.chapters.length};
  assert.equal(result.text,'saved transcript');assert.equal(result.chapters,1);assert.equal(result.editing,false);
  return result;
}
(async()=>console.log(JSON.stringify({
  source:baseline?'HEAD before remediation':'working tree remediation',
  chapter_draft:await chapterDraftDuringUnrelatedRefresh(),
  speaker_draft:await speakerDraftDuringStaleSave(),
  failed_refresh_saved_body:baseline?null:await failedRefreshAfterSavedBody(),
},null,2)))().catch(error=>{console.error(error);process.exitCode=1;});
