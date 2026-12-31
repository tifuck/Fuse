// Following a transcript's end (static/chat/transcript/follow.js): what the
// reader's input does to it, rows opened while it follows, and the reading
// anchor kept while older replies are drawn in.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { S } = require('../../static/chat/state.js');
const { bindFollow, createFollow } = require('../../static/chat/transcript/follow.js');

global.requestAnimationFrame = () => 1;
global.cancelAnimationFrame = () => {};

// A scroll box 2000px tall in a 500px view, at its end unless told otherwise.
function box({ height = 2000, view = 500, top = height - view } = {}) {
  const on = {};
  const doc = { on: {}, addEventListener: (type, fn) => (doc.on[type] ||= []).push(fn) };
  const el = {
    scrollHeight: height, clientHeight: view, clientWidth: 780, scrollTop: top, ownerDocument: doc,
    addEventListener: (type, fn) => (on[type] ||= []).push(fn),
    fire: (type, event = {}) => (on[type] || []).forEach((fn) => fn({ target: el, ...event })),
    // The browser moves the view, then says so.
    scrollTo: (next) => { el.scrollTop = next; el.fire('scroll'); },
  };
  return el;
}

function follow(el, following = true) {
  const ctl = {
    on: following, pauses: 0, resumes: 0, last: el.scrollTop,
    following: () => ctl.on, pause: () => { ctl.on = false; ctl.pauses += 1; }, resume: () => { ctl.on = true; ctl.resumes += 1; },
    ignore: () => false, inner: () => false, scrolled: () => {},
  };
  bindFollow(el, ctl);
  return ctl;
}

test('a wheel up stops following; a wheel down at the end follows again with nothing left to scroll', () => {
  const el = box();
  const ctl = follow(el);
  el.fire('wheel', { deltaY: -40, deltaX: 0 });
  assert.equal(ctl.on, false);
  // Still at the end (a row folded, the view clamped): no scroll event can come.
  el.fire('wheel', { deltaY: 40, deltaX: 0 });
  assert.equal(ctl.on, true);
});

test('a wheel down follows only from a step away from the end', () => {
  const el = box({ top: 1000 });
  const ctl = follow(el, false);
  el.fire('wheel', { deltaY: 100, deltaX: 0 });
  assert.equal(ctl.on, false, '500px short of the end');
  el.scrollTop = 1440;
  el.fire('wheel', { deltaY: 100, deltaX: 0 });
  assert.equal(ctl.on, true, 'this step reaches it');
});

test('a chat shorter than its view stays followed under a wheel up', () => {
  const el = box({ height: 400, view: 500, top: 0 });
  const ctl = follow(el);
  el.fire('wheel', { deltaY: -40, deltaX: 0 });
  assert.equal(ctl.on, true);
});

test('content shrinking under a followed view keeps following', () => {
  const el = box();
  const ctl = follow(el);
  el.scrollHeight = 1700;
  el.scrollTo(1200);
  assert.equal(ctl.on, true);
});

test('the page moving the view up (find, focus, a jump) stops following', () => {
  const el = box();
  const ctl = follow(el);
  el.scrollTo(600);
  assert.equal(ctl.on, false);
});

test('a scrollbar drag stops following from its first pixel up', () => {
  const el = box();
  const ctl = follow(el);
  el.fire('pointerdown', { button: 0, offsetX: 790 });
  el.scrollTo(1496);
  assert.equal(ctl.on, false);
});

test('the reader scrolling into the end follows again; moving up near it does not', () => {
  const el = box({ top: 1200 });
  const ctl = follow(el, false);
  el.fire('pointerdown', { button: 0, offsetX: 790 });
  el.scrollTo(1496);
  assert.equal(ctl.resumes, 1, 'dragged down into the end');
  ctl.on = false;
  el.scrollTo(1494);
  assert.equal(ctl.resumes, 1, 'moving up never follows');
});

test('the runtime placing a read view at the end (a row folding open upward) does not follow it', () => {
  const el = box({ top: 1200 });
  const ctl = follow(el, false);
  el.scrollTo(1500);
  assert.equal(ctl.on, false);
  el.fire('touchstart', { touches: [{ clientY: 300 }] });
  el.fire('touchmove', { touches: [{ clientY: 340 }] });
  el.fire('touchend');
  el.scrollTo(1300);
  el.scrollTo(1500);
  assert.equal(ctl.on, true, 'a flick carried into the end');
});

test('a tap is not reading: the runtime placing the view at the end after it does not follow', () => {
  const el = box({ top: 1200 });
  const ctl = follow(el, false);
  el.fire('touchstart', { touches: [{ clientY: 300 }] });
  el.fire('touchend');
  el.scrollTo(1500);
  assert.equal(ctl.on, false);
});

test('a finger dragging the content down stops following; Space on a button does nothing', () => {
  const el = box();
  const ctl = follow(el);
  el.fire('keydown', { key: ' ', shiftKey: true, target: { closest: (sel) => (sel.includes('button') ? {} : null) } });
  assert.equal(ctl.on, true);
  el.fire('touchstart', { touches: [{ clientY: 100 }] });
  el.fire('touchmove', { touches: [{ clientY: 140 }] });
  assert.equal(ctl.on, false);
  el.fire('keydown', { key: 'End', target: { closest: () => null } });
  assert.equal(ctl.on, true);
});

function mainThread() {
  const el = box();
  el.getBoundingClientRect = () => ({ top: 0, bottom: 500 });
  Object.assign(S, { thread: el, log: { _threadId: 't', children: [] }, currentId: 't', latestPill: null, liveDockFollowFrame: 0,
    reduceMotion: { matches: true }, stickToBottom: true, agentStick: true, ignoreScroll: false });
  return el;
}

test('a row opened while following holds the view; folded again, the transcript follows', () => {
  mainThread();
  const f = createFollow({ ui: {}, agents: {} });
  const row = { closest: () => null };
  f.disclosureFollow(row, true);
  assert.equal(S.stickToBottom, false);
  f.disclosureFollow(row, false);
  assert.equal(S.stickToBottom, true);
});

test('folding a row inside an open one keeps the view; the last open row folding follows again', () => {
  mainThread();
  const f = createFollow({ ui: {}, agents: {} });
  const inner = { closest: () => null };
  const outer = { closest: () => null, contains: (row) => row === inner };
  f.disclosureFollow(outer, true);
  f.disclosureFollow(inner, true);
  f.disclosureFollow(inner, false);
  assert.equal(S.stickToBottom, false, 'the outer row is still open');
  f.disclosureFollow(inner, true);
  f.disclosureFollow(outer, false);
  assert.equal(S.stickToBottom, true, 'the outer row took the inner one with it');
});

test('a reader who scrolled after opening a row is not followed when it folds', () => {
  mainThread();
  const f = createFollow({ ui: {}, agents: {} });
  const row = { closest: () => null };
  f.disclosureFollow(row, true);
  f.pauseThreadFollow();
  f.disclosureFollow(row, false);
  assert.equal(S.stickToBottom, false);
});

test('a row folded after the reader moved the held view, or in another chat, does not jump to the end', () => {
  const el = mainThread();
  const f = createFollow({ ui: {}, agents: {} });
  bindFollow(el, { following: () => S.stickToBottom, pause: f.pauseThreadFollow, resume: f.resumeThreadFollow,
    ignore: () => false, inner: () => false, scrolled: () => {}, last: el.scrollTop });
  const row = { closest: () => null };
  f.disclosureFollow(row, true);
  el.fire('wheel', { deltaY: -100, deltaX: 0 });
  el.scrollTo(1200);
  f.disclosureFollow(row, false);
  assert.equal(S.stickToBottom, false, 'the reader scrolled up to read');
  S.stickToBottom = true;
  f.disclosureFollow(row, true);
  S.currentId = 'u';
  f.disclosureFollow(row, false);
  assert.equal(S.stickToBottom, false, 'another chat is open');
});

test('a row opened just after a wheel is held: the runtime placing the view at the end does not follow', () => {
  const el = mainThread();
  const f = createFollow({ ui: {}, agents: {} });
  const ctl = { following: () => S.stickToBottom, pause: f.pauseThreadFollow, resume: f.resumeThreadFollow,
    ignore: () => false, inner: () => false, scrolled: () => {}, last: el.scrollTop };
  bindFollow(el, ctl);
  el.fire('wheel', { deltaY: 40, deltaX: 0 });
  f.disclosureFollow({ closest: () => null }, true);
  el.scrollHeight = 2300;
  el.scrollTo(1800);
  assert.equal(S.stickToBottom, false);
});

test('a row in a subagent transcript holds that transcript, not the main one', () => {
  mainThread();
  const pinned = [];
  const f = createFollow({ ui: {}, agents: { restoreAgentScroll: (atEnd) => { pinned.push(atEnd); S.agentStick = true; } } });
  const row = { closest: (sel) => (sel === '[data-agent-log]' ? {} : null) };
  f.disclosureFollow(row, true);
  assert.deepEqual([S.stickToBottom, S.agentStick], [true, false]);
  f.disclosureFollow(row, false);
  assert.deepEqual(pinned, [true]);
});

test('an anchor near the end skips hidden rows without measuring the whole log', () => {
  mainThread();
  let reads = 0;
  S.log.children = Array.from({ length: 2000 }, (_, i) => ({
    hidden: i === 1000 || i === 1950, dataset: { messageId: String(i) },
    getBoundingClientRect() { reads++; return { top: i - 1950, bottom: i - 1949 }; },
  }));
  const f = createFollow({ ui: {}, agents: {} });
  assert.equal(f.captureThreadViewport().anchorId, '1951');
  assert.ok(reads < 20);
});

test('a shell about to be drawn never holds the reading place: the reply after it does', () => {
  mainThread();
  const at = (id, top, bottom) => ({ dataset: { messageId: id }, getBoundingClientRect: () => ({ top, bottom }) });
  const shell = at('shell', -40, 200);
  S.log.children = [at('a', -300, -40), shell, at('b', 200, 600)];
  const f = createFollow({ ui: {}, agents: {} });
  assert.equal(f.captureThreadViewport().anchorId, 'shell');
  const kept = f.captureThreadViewport(undefined, new Set([shell]));
  assert.deepEqual([kept.anchorId, kept.offset], ['b', 200]);
});
