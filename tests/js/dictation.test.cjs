// Dictation core (static/chat/dictation-core.js): WAV framing, splicing into
// the composer, and phrase splitting on synthetic 16 kHz audio.
const { test } = require('node:test');
const assert = require('node:assert/strict');

const core = () => import('../../static/chat/dictation-core.js');

// 20 ms chunks of a sine at `amp` (0 is silence).
function feed(phrases, ms, amp) {
  for (let t = 0; t < ms; t += 20) {
    const chunk = new Int16Array(320);
    for (let i = 0; i < chunk.length; i++) chunk[i] = Math.round(amp * 32767 * Math.sin((t * 16 + i) / 6));
    phrases.push(chunk);
  }
}

test('wav frames 16 kHz mono 16-bit PCM', async () => {
  const { wav, RATE } = await core();
  const buf = wav([new Int16Array([1, -2]), new Int16Array([3])]);
  const v = new DataView(buf);
  assert.equal(String.fromCharCode(...new Uint8Array(buf, 0, 4)), 'RIFF');
  assert.equal(String.fromCharCode(...new Uint8Array(buf, 8, 4)), 'WAVE');
  assert.deepEqual([v.getUint16(22, true), v.getUint32(24, true), v.getUint16(34, true), v.getUint32(40, true)], [1, RATE, 16, 6]);
  assert.deepEqual([v.getInt16(44, true), v.getInt16(46, true), v.getInt16(48, true)], [1, -2, 3]);
});

test('splice spaces dictated text into the composer', async () => {
  const { splice } = await core();
  assert.deepEqual(splice('', 'hello', ''), { value: 'hello', caret: 5 });
  assert.deepEqual(splice('Fix', 'the bug', ''), { value: 'Fix the bug', caret: 11 });
  assert.deepEqual(splice('a ', 'b', 'c'), { value: 'a b c', caret: 3 });
  assert.deepEqual(splice('x', '', 'y'), { value: 'xy', caret: 1 });
  assert.deepEqual(splice('Try', 'this', '?'), { value: 'Try this?', caret: 8 });
});

test('clean only obvious hesitations and loose punctuation', async () => {
  const { cleanTranscript } = await core();
  assert.equal(cleanTranscript("Um, uh, I'm, um, ready !"), "I'm ready!");
  assert.equal(cleanTranscript('Uh-huh, so I like this , you know ?'), 'Uh-huh, so I like this, you know?');
  assert.equal(cleanTranscript('Umm.'), '');
  assert.equal(cleanTranscript('Check the. latest build. Then stop.'), 'Check the latest build. Then stop.');
  assert.equal(cleanTranscript('UM, umbrella, uh_oh and uh.js'), 'UM, umbrella, uh_oh and uh.js');
});

test('dictation preserves quotes, code and numbers', async () => {
  const { cleanTranscript } = await core();
  const text = 'I’m using `git add .` and "wait, um, no !" on v1.2.3 at 1,000.50 or 3 . 14';
  assert.equal(cleanTranscript('Um, ' + text), text);
  assert.equal(cleanTranscript('git add .'), 'git add .');
  assert.equal(cleanTranscript('x ? y : z'), 'x ? y : z');
  assert.equal(cleanTranscript('```js\nconst x = a ? b : 1;\n```'), '```js\nconst x = a ? b : 1;\n```');
});

test('empty, filler and truncated revisions cannot erase a phrase, including on the final pass', async () => {
  const { Phrases, applyTranscript } = await core();
  const p = new Phrases();
  feed(p, 500, 0.3);
  const first = p.next();
  applyTranscript(first, first.samples, 'Check the nightly build.');
  for (const text of ['', '   ', 'Um, uh.', 'Check']) {
    feed(p, 500, 0.3);
    applyTranscript(first, first.samples, text);
    assert.equal(p.text(), 'Check the nightly build.');
    assert.equal(p.next(), null, 'do not loop on the same audio');
  }
  feed(p, 500, 0.3);
  applyTranscript(first, first.samples, 'Check the last build.');
  feed(p, 1500, 0);
  applyTranscript(first, first.samples, '');
  assert.ok(p.settled());
  feed(p, 500, 0.3);
  applyTranscript(p.open, p.open.samples, 'Um, then stop !');
  assert.equal(p.text(), 'Check the last build. then stop!');
});

test('a malformed reply leaves words and the audio retryable', async () => {
  const { Phrases, applyTranscript } = await core();
  const p = new Phrases();
  feed(p, 500, 0.3);
  const first = p.next();
  const sent = first.samples;
  feed(p, 500, 0.3);
  applyTranscript(first, sent, 'Keep this');
  assert.equal(p.next(), first, 'audio captured during the request still needs decoding');
  for (const text of [undefined, null, {}]) {
    assert.throws(() => applyTranscript(first, first.samples, text), /Invalid transcription/);
    assert.equal(p.text(), 'Keep this');
    assert.equal(first.sent, sent);
  }
});

test('quiet speech and short syllables with gaps open a phrase, isolated clicks do not', async () => {
  const { Phrases } = await core();
  const quiet = new Phrases();
  feed(quiet, 600, 0.012);
  assert.equal(quiet.next(), quiet.open);
  const syllables = new Phrases();
  for (let i = 0; i < 4; i++) {
    feed(syllables, 100, 0.1);
    feed(syllables, 60, 0);
  }
  assert.equal(syllables.next().samples, 640 * 16);
  const clicks = new Phrases();
  for (let i = 0; i < 10; i++) {
    feed(clicks, 60, 0.5);
    feed(clicks, 260, 0);
  }
  assert.equal(clicks.list.length, 0);
  assert.ok(clicks.open.samples <= 300 * 16);
});

test('a raised noise floor cannot lock out subsequent speech', async () => {
  const { Phrases } = await core();
  const p = new Phrases();
  feed(p, 7000, 0.016);
  p.close();
  const next = p.open;
  feed(p, 600, 0.021);
  assert.ok(p.list.includes(next));
});

test('phrases open on speech, grow, and close at a pause', async () => {
  const { Phrases } = await core();
  const p = new Phrases();
  feed(p, 600, 0);
  assert.equal(p.list.length, 0);
  assert.equal(p.next(), null);
  assert.ok(p.settled());
  feed(p, 1000, 0.3);
  const first = p.next();
  assert.equal(first, p.open);
  first.sent = first.samples;
  first.text = 'one';
  assert.equal(p.next(), null, 'no re-decode until it grows');
  feed(p, 700, 0);
  assert.ok(!first.done, 'a short pause inside a short phrase keeps it open');
  feed(p, 900, 0);
  assert.ok(first.done, 'a long pause ends the phrase');
  assert.equal(p.next(), first, 'its whole audio is decoded once more');
  first.sent = first.samples;
  feed(p, 600, 0.3);
  p.close();
  assert.equal(p.list.length, 2);
  assert.equal(p.next(), p.list[1]);
  p.list[1].text = 'two';
  p.list[1].sent = p.list[1].samples;
  assert.ok(p.settled());
  assert.equal(p.text(), 'one two');
});

test('a short pause ends a long phrase; a click is not speech; long speech is cut', async () => {
  const { Phrases } = await core();
  const long = new Phrases({ minMs: 2000 });
  feed(long, 2200, 0.3);
  feed(long, 650, 0);
  assert.ok(long.list[0].done);
  const click = new Phrases();
  feed(click, 60, 0.5);
  feed(click, 1600, 0);
  click.close();
  assert.equal(click.list.length, 0);
  assert.ok(click.settled());
  const cut = new Phrases({ maxMs: 3000, softMs: 2000 });
  feed(cut, 3200, 0.3);
  assert.ok(cut.list[0].done);
  assert.ok(cut.list[0].samples <= 3000 * 16 + 320);
});
