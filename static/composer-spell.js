/* Code-aware spell-check for #chat-input. Tokenizer + overlay + correction popover. */
(() => {
  const root = typeof window !== "undefined" ? window : globalThis;
  const DICT_URL = "/static/dict/en-US.bin.gz?v=1";
  const DICT_VER = "1";
  const SPELL_STORE = "fuse.chat.spell.v1";
  const IDB_NAME = "fuse-composer";
  const IDB_STORE = "dict";
  const TWO_LETTER_ENGLISH = new Set(
    "am an as at be by do go he if in is it me my no of ok on or ox so to up us we ye".split(" ")
  );
  const CONTRACTIONS = new Set([
    "aren't", "can't", "couldn't", "didn't", "doesn't", "don't", "hadn't", "hasn't",
    "haven't", "he'd", "he'll", "he's", "i'd", "i'll", "i'm", "i've", "isn't", "let's",
    "she'd", "she'll", "she's", "shouldn't", "that's", "there's", "they'd", "they'll",
    "they're", "they've", "wasn't", "we'd", "we'll", "we're", "we've", "weren't",
    "what's", "won't", "wouldn't", "you'd", "you'll", "you're", "you've",
  ]);
  const EXT_RE = /^(py|js|ts|tsx|jsx|mjs|cjs|css|html|json|md|mdc|toml|yml|yaml|go|rs|rb|java|kt|c|h|cc|cpp|hpp|sh|zsh|bash|sql|proto|lock|map|svg|png|jpg|webp|wasm|so|dll|exe|deb|appimage)$/i;
  const OPS = new Set(["C++", "C#", "F#", "++", "=>", "==="]);
  const METRIC_PROPS = [
    "box-sizing", "font", "font-family", "font-size", "font-weight",
    "font-style", "font-variant", "line-height", "letter-spacing",
    "text-transform", "text-indent", "word-spacing",
    "padding-top", "padding-right", "padding-bottom", "padding-left",
    "border-top-width", "border-right-width", "border-bottom-width", "border-left-width",
    "border-top-style", "border-right-style", "border-bottom-style", "border-left-style",
    "overflow-wrap", "word-wrap", "word-break", "white-space", "tab-size",
  ];

  let englishSet = null;
  let dictState = "idle";
  let dictAttempt = 0;
  let dictFailedAt = 0;
  const DICT_RETRY_MS = 30000;
  let env = null;
  let composing = false;
  let main = null;
  let lastPainted = "";
  let checkTimer = 0;
  let paintFrame = 0;
  let metricsFrame = 0;
  let metricsCopied = false;
  // The mirror's lines as drawn: { html, node }, one span each.
  let mirrorLines = [];
  let menu = null;
  const ignored = new Set();
  const sessionLearned = new Set();
  const seenOnce = new Set();
  // Sent prompts that arrived before the dictionary did.
  let unlearned = [];
  const added = loadAdded();
  let debug = false;

  try {
    debug = typeof location !== "undefined" && /(?:^|[?&])composer_debug=1(?:&|$)/.test(location.search || "");
  } catch (_) {}

  function loadAdded() {
    try {
      const raw = JSON.parse(root.localStorage.getItem(SPELL_STORE) || "null");
      const list = raw && Array.isArray(raw.added) ? raw.added : [];
      return new Set(list.map((w) => String(w || "").toLowerCase()).filter((w) => /^[a-z][a-z']{0,31}$/.test(w)).slice(0, 2000));
    } catch (_) {
      return new Set();
    }
  }

  function addWord(word) {
    if (added.size >= 2000) {
      root.fuseUI?.toast({ kind: "err", msg: "Dictionary full. Use Ignore for this session." });
      return;
    }
    added.add(word);
    try {
      root.localStorage.setItem(SPELL_STORE, JSON.stringify({ v: 1, added: [...added] }));
    } catch (_) {
      root.fuseUI?.toast({ kind: "err", msg: "Could not save this word. It will be remembered until you reload." });
    }
  }

  function isCamel(t) {
    return /^[a-z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*$/.test(t);
  }
  function isPascalInterior(t) {
    return /^[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*$/.test(t);
  }
  function isInteriorCapital(t) {
    if (t === t.toLowerCase() || t === t.toUpperCase()) return false;
    return /[A-Z]/.test(t.slice(1));
  }
  function isSnake(t) {
    return /^[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+$/.test(t);
  }
  function isSlugWithDigit(t) {
    return /[0-9]/.test(t) && /^[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)+$/.test(t);
  }
  function isAlnumAbbrev(t) {
    return /^[A-Za-z][A-Za-z0-9]*[0-9][A-Za-z0-9]*$/.test(t);
  }
  function isAcronym(t) {
    return /^[A-Z]{2,6}$/.test(t);
  }
  function isIdentSkip(t) {
    return isCamel(t) || isPascalInterior(t) || isInteriorCapital(t) || isSnake(t)
      || isSlugWithDigit(t) || isAlnumAbbrev(t) || isAcronym(t);
  }
  function isLatinWord(t) {
    return /^[A-Za-z]+(?:'[A-Za-z]+)?$/.test(t);
  }
  function hasNonLatin(t) {
    return /[^\u0000-\u024F]/.test(t);
  }

  function atLineStart(text, idx) {
    return idx === 0 || text[idx - 1] === "\n" || text[idx - 1] === "\r";
  }

  function emit(tokens, text, kind, start, end) {
    if (end > start) tokens.push({ kind, start, end, text: text.slice(start, end) });
  }

  function skipFence(text, i) {
    if (!atLineStart(text, i)) return -1;
    let fence = "";
    if (text.startsWith("```", i)) fence = "```";
    else if (text.startsWith("~~~", i)) fence = "~~~";
    else return -1;
    const n = text.length;
    let j = i + fence.length;
    while (j < n && text[j] !== "\n" && text[j] !== "\r") j += 1;
    if (j < n && text[j] === "\r") j += 1;
    if (j < n && text[j] === "\n") j += 1;
    let k = j;
    while (k < n) {
      if (atLineStart(text, k) && text.startsWith(fence, k)) {
        k += fence.length;
        while (k < n && text[k] !== "\n" && text[k] !== "\r") k += 1;
        if (k < n && text[k] === "\r") k += 1;
        if (k < n && text[k] === "\n") k += 1;
        return k;
      }
      k += 1;
    }
    return n;
  }

  function skipInlineCode(text, i) {
    if (text[i] !== "`") return -1;
    let ticks = 0;
    const n = text.length;
    while (i + ticks < n && text[i + ticks] === "`") ticks += 1;
    if (ticks >= 3 && atLineStart(text, i)) return -1;
    let j = i + ticks;
    while (j < n && text[j] !== "\n" && text[j] !== "\r") {
      let k = 0;
      while (j + k < n && text[j + k] === "`") k += 1;
      if (k === ticks) return j + k;
      j += 1;
    }
    return j;
  }

  function skipUrl(text, i) {
    const n = text.length;
    let rest = text.slice(i);
    let m = rest.match(/^(https?:\/\/\S+|www\.\S+|mailto:\S+)/i);
    if (!m) return -1;
    let end = i + m[1].length;
    while (end > i && ".,;:!?)]}".includes(text[end - 1])) end -= 1;
    return end;
  }

  function skipEmail(text, i) {
    const m = text.slice(i).match(/^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/);
    return m ? i + m[0].length : -1;
  }

  function skipMdLinkUrl(text, i) {
    if (text[i] !== "(") return -1;
    if (i === 0) return -1;
    if (text[i - 1] !== "]") return -1;
    let j = i + 1;
    const n = text.length;
    while (j < n && text[j] !== ")" && text[j] !== "\n") j += 1;
    if (j < n && text[j] === ")") return j + 1;
    return -1;
  }

  function skipSlashCommand(text, i) {
    if (i !== 0 || text[0] !== "/" || text.includes("\n")) return -1;
    const m = text.match(/^\/([a-z0-9]*(?:-[a-z0-9]*)*)/i);
    if (!m) return -1;
    return m[0].length;
  }

  function skipAtToken(text, i) {
    if (text[i] !== "@") return -1;
    const m = text.slice(i).match(/^@[A-Za-z0-9_./:+-]+/);
    return m ? i + m[0].length : -1;
  }

  function skipPath(text, i) {
    const rest = text.slice(i);
    if (/^(\.\/|\.\.\/|~\/)/.test(rest)) {
      const m = rest.match(/^(?:\.\.?|~)?\/[^\s,;:!?)]*/);
      return m ? i + m[0].length : -1;
    }
    if (text[i] === "/" && i > 0 && /[A-Za-z0-9._-]/.test(text[i + 1] || "")) {
      const m = rest.match(/^\/[^\s,;:!?)]+/);
      return m ? i + m[0].length : -1;
    }
    if (/^[A-Za-z]:[\\/]/.test(rest)) {
      const m = rest.match(/^[A-Za-z]:[\\/][^\s,;:!?)]*/);
      return m ? i + m[0].length : -1;
    }
    if (text[i] === "." && /[A-Za-z0-9]/.test(text[i + 1] || "") && (i === 0 || /\s/.test(text[i - 1]))) {
      const m = rest.match(/^\.[A-Za-z0-9_.-]+/);
      if (m) return i + m[0].length;
    }
    if (/^[A-Za-z0-9_.-]+[\\/]/.test(rest)) {
      const m = rest.match(/^[^\s,;:!?)]+[\\/][^\s,;:!?)]+/);
      if (m && /[\\/]/.test(m[0])) return i + m[0].length;
    }
    return -1;
  }

  function skipExt(text, i) {
    const m = text.slice(i).match(/^[A-Za-z0-9_.-]+\.([A-Za-z0-9]+)/);
    if (!m) return -1;
    if (!EXT_RE.test(m[1])) return -1;
    const prev = i === 0 ? "" : text[i - 1];
    if (prev && /[A-Za-z0-9]/.test(prev)) return -1;
    return i + m[0].length;
  }

  function skipHash(text, i) {
    const m = text.slice(i).match(/^[0-9a-fA-F]{7,64}/);
    if (!m) return -1;
    const tok = m[0];
    const next = text[i + tok.length] || "";
    if (/[A-Za-z]/.test(next)) return -1;
    if (!/[0-9]/.test(tok) && tok.length < 12) return -1;
    return i + tok.length;
  }

  function skipColor(text, i) {
    if (text[i] !== "#") return -1;
    const m = text.slice(i).match(/^#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})(?![A-Za-z0-9])/);
    return m ? i + m[0].length : -1;
  }

  function skipVersion(text, i) {
    const prev = i === 0 ? "" : text[i - 1];
    if (prev && /[A-Za-z0-9]/.test(prev)) return -1;
    const m = text.slice(i).match(/^v?\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9.]+)?/);
    if (!m) return -1;
    const next = text[i + m[0].length] || "";
    if (/[A-Za-z]/.test(next)) return -1;
    return i + m[0].length;
  }

  function skipTicket(text, i) {
    const prev = i === 0 ? "" : text[i - 1];
    if (prev && /[A-Za-z0-9]/.test(prev)) return -1;
    let m = text.slice(i).match(/^[A-Z]{2,10}-\d+/);
    if (m) return i + m[0].length;
    m = text.slice(i).match(/^PR\s*#?\d+/);
    if (m) return i + m[0].length;
    if (text[i] === "#" && !atLineStart(text, i)) {
      m = text.slice(i).match(/^#\d+/);
      if (m) return i + m[0].length;
    }
    if (atLineStart(text, i) && /^#{1,6}\s/.test(text.slice(i))) {
      let j = i;
      while (text[j] === "#") j += 1;
      return j;
    }
    return -1;
  }

  function skipNumber(text, i) {
    const prev = i === 0 ? "" : text[i - 1];
    if (prev && /[A-Za-z0-9]/.test(prev)) return -1;
    let m = text.slice(i).match(/^0x[0-9a-fA-F]+/);
    if (m) return i + m[0].length;
    m = text.slice(i).match(/^\d+(?:\.\d+)?(?:e[+-]?\d+)?(?:px|rem|em|dvh|vh|vw|ms|s|kb|mb|gb|k|m)?/i);
    if (m) return i + m[0].length;
    m = text.slice(i).match(/^\d+%/);
    if (m) return i + m[0].length;
    return -1;
  }

  function skipOp(text, i) {
    for (const op of OPS) {
      if (text.startsWith(op, i)) {
        const next = text[i + op.length] || "";
        if (op.length <= 2 && /[A-Za-z]/.test(next) && op !== "C#" && op !== "F#" && op !== "C++") continue;
        return i + op.length;
      }
    }
    return -1;
  }

  function skipHostOrModel(text, i) {
    const m = text.slice(i).match(/^[A-Za-z0-9][A-Za-z0-9._-]*(?:\/[A-Za-z0-9._-]+)+/);
    if (!m) return -1;
    if (!/[./]/.test(m[0])) return -1;
    if (m[0].includes(".") || m[0].includes("/")) return i + m[0].length;
    return -1;
  }

  function classifyWord(part) {
    if (!part) return "skip";
    part = part.replaceAll("’", "'");
    if (hasNonLatin(part)) return "skip";
    if (isIdentSkip(part)) return "skip";
    if (/^[A-Z][A-Za-z]*'[A-Z][A-Za-z]+$/.test(part)) return "skip";
    let stem = part;
    if (/^[A-Za-z]+'s$/i.test(part)) stem = part.slice(0, -2);
    if (CONTRACTIONS.has(part.toLowerCase())) return "word";
    if (!isLatinWord(stem) && !isLatinWord(part)) return "skip";
    const probe = isLatinWord(stem) ? stem : part;
    if (probe.length === 1) return "skip";
    if (probe.length > 32) return "skip";
    if (probe.length === 2) {
      const low = probe.toLowerCase();
      const lex = root.FuseComposerLexicon;
      if (TWO_LETTER_ENGLISH.has(low) || (lex && lex.has(low))) return "word";
      return "skip";
    }
    return "word";
  }

  function emitIdent(tokens, text, start, end) {
    const candidate = text.slice(start, end);
    if (isIdentSkip(candidate)) {
      emit(tokens, text, "skip", start, end);
      return;
    }
    if (/^[A-Z][A-Za-z]*'[A-Z][A-Za-z]+$/.test(candidate)) {
      emit(tokens, text, "skip", start, end);
      return;
    }
    if (candidate.includes("-") && !isSlugWithDigit(candidate)) {
      let pos = start;
      for (const part of candidate.split("-")) {
        if (!part) {
          emit(tokens, text, "skip", pos, pos + 1);
          pos += 1;
          continue;
        }
        emit(tokens, text, classifyWord(part), pos, pos + part.length);
        pos += part.length;
        if (pos < end && text[pos] === "-") {
          emit(tokens, text, "skip", pos, pos + 1);
          pos += 1;
        }
      }
      return;
    }
    emit(tokens, text, classifyWord(candidate), start, end);
  }

  function tokenize(text) {
    const tokens = [];
    const n = text.length;
    let i = 0;
    while (i < n) {
      let end = skipFence(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipInlineCode(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipUrl(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipEmail(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipMdLinkUrl(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipSlashCommand(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipAtToken(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipPath(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipExt(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipHash(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipColor(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipVersion(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipTicket(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipNumber(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipOp(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }
      end = skipHostOrModel(text, i);
      if (end > i) { emit(tokens, text, "skip", i, end); i = end; continue; }

      if (/[\p{L}\p{M}\d]/u.test(text[i])) {
        let j = i + 1;
        while (j < n && /[\p{L}\p{M}\d_’'.-]/u.test(text[j])) j += 1;
        // Quotes, sentence stops and Markdown emphasis aren't part of a word.
        // Keep interior dots/underscores together so identifiers stay skipped.
        let endWord = j;
        while (endWord > i && /[.’'_\-]/.test(text[endWord - 1])) endWord -= 1;
        emitIdent(tokens, text, i, endWord);
        emit(tokens, text, "skip", endWord, j);
        i = j;
        continue;
      }
      emit(tokens, text, "skip", i, i + 1);
      i += 1;
    }
    return tokens;
  }

  function suppressCurrent(token, caret, text) {
    if (caret == null || caret < token.start || caret > token.end) return false;
    const after = text[caret] || "";
    if (after && /[\s.,;:!?)"'`\]]/.test(after)) return false;
    return true;
  }

  function contextWords(ctx) {
    const out = new Set();
    if (!ctx) return out;
    const push = (value) => {
      String(value || "").toLowerCase().split(/[^a-z0-9']+/).forEach((part) => {
        if (part.length >= 2 && part.length <= 32) out.add(part);
      });
    };
    (ctx.skills || []).forEach((s) => push(s.slug || s.name));
    (ctx.models || []).forEach((m) => {
      push(m.id); push(m.name); push(m.label);
    });
    (ctx.projects || []).forEach((p) => {
      push(p.project_name); push(p.host_alias); push(p.name);
    });
    (ctx.threads || []).forEach((t) => push(t.title));
    (ctx.traces || []).forEach((t) => {
      push(t.name); push(t.path); push(t.cwd);
    });
    (ctx.attachments || []).forEach((a) => push((a.name || a.filename || "").replace(/\.[A-Za-z0-9]+$/, "")));
    ((ctx.listing && ctx.listing.entries) || []).forEach((e) => push(e.name));
    if (ctx.project) {
      push(ctx.project.project_name);
      push(ctx.project.host_alias);
    }
    return out;
  }

  function check(text, opts) {
    opts = opts || {};
    if (opts.composing) return [];
    const ready = opts.ready != null ? opts.ready : dictState === "ready";
    const english = opts.english || englishSet;
    if (!ready || !english) return [];
    const caret = opts.caret;
    const learned = opts.learned || sessionLearned;
    const ctxSet = opts.contextSet || contextWords(opts.context);
    const lex = root.FuseComposerLexicon;
    const issues = [];
    const tokens = tokenize(text);
    for (const tok of tokens) {
      if (tok.kind !== "word") continue;
      if (suppressCurrent(tok, caret, text)) continue;
      const word = tok.text.replace(/['’]s$/i, "");
      const low = word.toLowerCase().replaceAll("’", "'");
      if (ignored.has(low) || added.has(low) || learned.has(low)) continue;
      if (lex && lex.has(low)) continue;
      if (ctxSet.has(low)) continue;
      if (CONTRACTIONS.has(low)) continue;
      if (english.has(low)) continue;
      issues.push({ start: tok.start, end: tok.start + word.length, word });
    }
    return issues;
  }

  // Only branch at a mismatch, at most twice. Scanning actual words avoids
  // generating hundreds of thousands of two-edit strings on the UI thread.
  function distance(a, b, i, j, left) {
    const gap = (a.length - i) - (b.length - j);
    if (Math.abs(gap) > left) return Infinity;
    while (i < a.length && a[i] === b[j]) { i++; j++; }
    if (i === a.length || j === b.length) return Math.abs(gap);
    if (!left) return Infinity;
    let best = Infinity;
    if (Math.abs(gap) < left) {
      if (a[i] === b[j + 1] && a[i + 1] === b[j]) best = distance(a, b, i + 2, j + 2, left - 1);
      best = Math.min(best, distance(a, b, i + 1, j + 1, left - 1));
    }
    if (gap >= 0) best = Math.min(best, distance(a, b, i + 1, j, left - 1));
    if (gap <= 0) best = Math.min(best, distance(a, b, i, j + 1, left - 1));
    return 1 + best;
  }

  // The word list has no frequencies. Prefer swapped letters, missing
  // apostrophes and doubled letters to an arbitrary substitution or deletion.
  function rank(a, b) {
    let i = 0;
    while (i < a.length && a[i] === b[i]) i++;
    let suffix = 0;
    while (suffix + i < Math.min(a.length, b.length) && a.at(-1 - suffix) === b.at(-1 - suffix)) suffix++;
    const swap = a[i] === b[i + 1] && a[i + 1] === b[i];
    const longer = a.length > b.length ? a : b;
    const duplicate = a.length !== b.length && i > 0 && longer[i] === longer[i - 1];
    return (swap ? 10 : b[i] === "'" ? 9 : duplicate ? 7 : 0)
      + (i ? 2 : 0) + (suffix ? 2 : 0) + i + suffix + (b.length >= a.length ? 1 : 0);
  }

  function suggest(word, english = englishSet) {
    const low = word.toLowerCase().replaceAll("’", "'");
    const hits = new Map();
    let limit = low.length < 5 ? 1 : 2;
    for (const words of [added, CONTRACTIONS, root.FuseComposerLexicon?.WORDS, english]) {
      if (!words) continue;
      for (const w of words) {
        if (Math.abs(w.length - low.length) > limit || w === low) continue;
        const d = distance(low, w, 0, 0, limit);
        if (d > limit || !isLatinWord(w)) continue;
        if (d < limit) { limit = d; hits.clear(); }
        hits.set(w, rank(low, w));
      }
    }
    // Don't fill the menu with weak alternatives to a clear match.
    const best = Math.max(...hits.values());
    return [...hits.keys()].filter((w) => hits.get(w) >= best - 4)
      .sort((a, b) => hits.get(b) - hits.get(a) || a.localeCompare(b))
      .slice(0, 4).map((w) => preserveCase(word, word.includes("’") ? w.replace("'", "’") : w));
  }

  function preserveCase(orig, next) {
    if (orig === orig.toUpperCase()) return next.toUpperCase();
    if (orig[0] === orig[0].toUpperCase()) return next[0].toUpperCase() + next.slice(1);
    return next;
  }

  function prefs() {
    if (env && typeof env.getPrefs === "function") {
      try { return env.getPrefs() || { spell: true }; } catch (_) {}
    }
    return { spell: true, palettes: true, history: true };
  }

  // The field's font, padding and wrapping change only with the appearance or
  // the layout (a resize, the keyboard): copied then (`restyle`) and the first
  // time, not on every keystroke. Size and scroll follow on every call.
  function syncMetrics(restyle) {
    if (!env || !env.input || !env.mirror) return;
    const input = env.input;
    const mirror = env.mirror;
    if (restyle || !metricsCopied) {
      metricsCopied = true;
      const cs = getComputedStyle(input);
      for (const p of METRIC_PROPS) mirror.style.setProperty(p, cs.getPropertyValue(p));
    }
    const width = input.clientWidth + "px";
    const height = input.clientHeight + "px";
    if (mirror.style.width !== width) mirror.style.width = width;
    if (mirror.style.height !== height) mirror.style.height = height;
    mirror.scrollTop = input.scrollTop;
    mirror.scrollLeft = input.scrollLeft;
  }

  // One span per line (`parts`), and only lines whose HTML changed are
  // replaced: a keystroke restyles its own line, not the whole message.
  function fillMirror(mirror, parts) {
    let kept = mirrorLines;
    // Written by anyone else since: start over.
    if (mirror.childNodes.length !== (kept.length ? kept.length + 1 : 0) || kept.some((line) => line.node.parentNode !== mirror)) {
      mirror.textContent = "";
      kept = [];
    }
    if (!parts.length) {
      if (kept.length) mirror.textContent = "";
      mirrorLines = [];
      return;
    }
    if (!kept.length) mirror.append("\n");
    let head = 0;
    while (head < kept.length && head < parts.length && kept[head].html === parts[head]) head += 1;
    let tail = 0;
    while (tail < kept.length - head && tail < parts.length - head
      && kept[kept.length - 1 - tail].html === parts[parts.length - 1 - tail]) tail += 1;
    const before = tail ? kept[kept.length - tail].node : mirror.lastChild;
    // Changed lines reuse their spans (env.patch keeps what still matches): a
    // new element restyles the whole composer, new text does not.
    const gone = kept.slice(head, kept.length - tail);
    const patch = env.patch || ((node, html) => { node.innerHTML = html; });
    const fresh = parts.slice(head, parts.length - tail).map((html, i) => {
      const line = gone[i];
      if (line) {
        patch(line.node, html);
        return { html, node: line.node };
      }
      const node = document.createElement("span");
      node.innerHTML = html;
      mirror.insertBefore(node, before);
      return { html, node };
    });
    gone.slice(fresh.length).forEach((line) => line.node.remove());
    mirrorLines = kept.slice(0, head).concat(fresh, kept.slice(kept.length - tail));
  }

  // The mirror behind the field: spelling marks, and through env.markup the
  // inline markdown styles. While styled, the field's own glyphs are hidden
  // (env.onStyled), so the mirror must always hold the field's current text.
  function paint() {
    if (!env || !env.mirror || !env.input) return;
    if (paintFrame) {
      root.cancelAnimationFrame(paintFrame);
      paintFrame = 0;
    }
    const prose = env.proseFields?.();
    if (prose) {
      prose.forEach(env.paintProse);
      return;
    }
    const mirror = env.mirror;
    const text = env.input.value;
    lastPainted = text;
    // Marks found on older text are kept only where their word still is.
    const issues = main.issues.filter((iss) => text.slice(iss.start, iss.end) === iss.word);
    const { parts, styled } = text && !composing ? env.markup(text, issues) : { parts: [], styled: false };
    fillMirror(mirror, parts);
    if (typeof env.onStyled === "function") env.onStyled(styled);
    if (parts.length) syncMetrics();
  }

  function schedulePaint() {
    if (paintFrame) return;
    paintFrame = root.requestAnimationFrame(() => {
      paintFrame = 0;
      paint();
    });
  }

  // Each prose textarea has its own mirror and local character offsets. Code
  // and language fields never participate, even in a very large paste.
  function fields() {
    return env.proseFields?.() || [main];
  }

  function refresh() {
    if (!env || composing) return;
    root.clearTimeout(checkTimer);
    checkTimer = 0;
    const active = prefs().spell;
    const text = env.input.value;
    if (text && active) startDictLoad();
    const contextSet = active && text && englishSet ? contextWords(env.getContext?.()) : null;
    const prose = fields();
    for (const field of prose) {
      const value = field.el.value;
      if (!active || !value || !field.el.offsetParent) field.issues = [];
      else if (value.length <= 20000) field.issues = check(value, { contextSet });
      else {
        const offset = value.length - 8000;
        field.issues = check(value.slice(0, 1000), { contextSet }).concat(
          check(value.slice(offset), { contextSet }).map(({ word, start, end }) => ({ word, start: start + offset, end: end + offset }))
        );
      }
    }
    if (menu && (!prose.includes(menu.field) || !menu.field.issues.some((i) => sameIssue(i, menu.issue)))) close();
    if (debug) {
      const tokens = tokenize(text);
      console.info("composer-spell", {
        dictStatus: dictState, tokens: tokens.length,
        skipped: tokens.filter((t) => t.kind === "skip").length,
        issues: prose.reduce((n, field) => n + field.issues.length, 0),
      });
    }
    schedulePaint();
  }

  function debounceCheck() {
    close();
    schedulePaint();
    root.clearTimeout(checkTimer);
    // After a pause check even the final word, without requiring a space.
    checkTimer = root.setTimeout(refresh, /[a-z]$/i.test(env.input.value) ? 550 : 200);
  }

  function valueChanged() {
    if (!env) return;
    debounceCheck();
    paint();
  }

  function sameIssue(a, b) {
    return a.start === b.start && a.end === b.end && a.word === b.word;
  }

  function close() {
    if (!menu) return;
    const { el } = menu.field;
    menu.span.classList.remove("is-target");
    el.removeAttribute("aria-controls");
    el.removeAttribute("aria-activedescendant");
    el.setAttribute("enterkeyhint", "send");
    env.popover.hidden = true;
    env.popover.replaceChildren();
    menu = null;
  }

  function placePopover(rect) {
    const pop = env.popover;
    const vv = root.visualViewport;
    const x = (vv?.offsetLeft || 0) + 8;
    const y = (vv?.offsetTop || 0) + 8;
    const width = (vv?.width || root.innerWidth) - 16;
    const height = (vv?.height || root.innerHeight) - 16;
    const gap = 5;
    const above = rect.top - y - gap;
    const below = y + height - rect.bottom - gap;
    pop.style.maxWidth = width + "px";
    pop.style.maxHeight = Math.max(above, below) + "px";
    pop.style.left = "0px";
    pop.style.top = "0px";
    pop.style.transformOrigin = "top left";
    pop.hidden = false;
    pop.scrollTop = 0;
    // A transformed dock can be the fixed positioning origin, not the page.
    const origin = pop.getBoundingClientRect();
    // Align the replacement text with the typo. Use the unscaled size even
    // during the menu's opening animation.
    const left = Math.max(x, Math.min(rect.left - 14, x + width - pop.offsetWidth));
    // Expanding the quick fix must not flip the menu across the word.
    const up = above > below;
    const top = up ? rect.top - gap - pop.offsetHeight : rect.bottom + gap;
    pop.style.left = Math.round(left - origin.left) + "px";
    pop.style.top = Math.round(Math.max(y, Math.min(top, y + height - pop.offsetHeight)) - origin.top) + "px";
    pop.style.transformOrigin = `${rect.left - left}px ${up ? "bottom" : "top"}`;
  }

  function highlight(index, scroll = false) {
    const { buttons, field } = menu;
    menu.index = index;
    buttons.forEach((btn, i) => btn.setAttribute("aria-selected", String(i === index)));
    const active = buttons[index];
    if (active) field.el.setAttribute("aria-activedescendant", active.id);
    else field.el.removeAttribute("aria-activedescendant");
    if (scroll) active.scrollIntoView({ block: "nearest" });
  }

  function choose(action, label) {
    const { field: { el }, issue, value } = menu;
    close();
    if (composing || el.disabled || el.readOnly || !el.isConnected || el.value !== value) return;
    const { word, start, end } = issue;
    const low = word.toLowerCase().replaceAll("’", "'");
    el.focus({ preventScroll: true });
    if (action === "ignore") ignored.add(low);
    else if (action === "add") addWord(low);
    else {
      el.setSelectionRange(start, end);
      if (action === "select") return;
      // Like a typed edit: keep native Undo and notify drafts, prompt fields,
      // the context meter and (for a prose segment) the whole-message field.
      if (!document.execCommand?.("insertText", false, label) && el.value === value) {
        el.setRangeText(label, start, end, "end");
        el.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }
    refresh();
  }

  function openIssue(field, issue, span, rect, trigger) {
    const pop = env.popover;
    const { el } = field;
    if (!pop || !rect || el.disabled || el.readOnly || el.value.slice(issue.start, issue.end) !== issue.word) return;
    close();
    env.closeSlash?.();
    el.focus({ preventScroll: true });
    const buttons = [];
    menu = { field, issue, span, buttons, value: el.value };
    span.classList.add("is-target");
    el.setAttribute("enterkeyhint", "enter");
    el.setAttribute("aria-controls", pop.id);
    const words = suggest(issue.word);
    const title = words.length ? "Spelling" : "No suggestions";
    pop.setAttribute("aria-label", `${title} for ${issue.word}`);
    const option = (label, action = "replace", hint = "") => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.id = "chat-spell-opt-" + buttons.length;
      btn.tabIndex = -1;
      btn.setAttribute("role", "option");
      btn.setAttribute("data-spell-" + action, "");
      if (action === "more") btn.setAttribute("aria-label", label);
      else btn.textContent = label;
      if (hint) btn.setAttribute("aria-description", hint);
      const index = buttons.push(btn) - 1;
      btn.addEventListener("pointermove", (e) => {
        if (e.pointerType === "mouse" && menu?.buttons[index] === btn && menu.index !== index) highlight(index);
      });
      btn.addEventListener("pointerleave", (e) => {
        if (e.pointerType === "mouse" && menu?.buttons[index] === btn && menu.index === index) highlight(-1);
      });
      btn.addEventListener("click", (e) => {
        if (menu?.buttons[index] !== btn) return;
        if (action === "more") show(false, e.detail === 0);
        else choose(action, label);
      });
      pop.append(btn);
    };
    // A primary click offers one quick fix. More, right-click and Alt+Enter
    // share the full menu, without moving focus or searching a second time.
    function show(quick, keyboard) {
      pop.replaceChildren();
      buttons.length = 0;
      pop.classList.toggle("is-quick", quick);
      if (quick) {
        option(words[0]);
        option("More spelling options", "more");
      } else {
        if (words.length) words.forEach((word) => option(word));
        else {
          const note = document.createElement("div");
          note.className = "chat-spell-empty";
          note.textContent = "No suggestions";
          pop.append(note);
          option("Select word", "select", "Select to retype the word");
        }
        option("Ignore", "ignore", "Ignore this spelling until you reload");
        option("Add to dictionary", "add", "Remember this spelling on this device");
      }
      highlight(keyboard ? 0 : -1);
      placePopover(rect);
    }
    show(trigger === "click" && words.length > 0, trigger === "keyboard");
  }

  function openAtCaret() {
    if (!env || composing || !prefs().spell) return;
    const field = fields().find((f) => f.el === document.activeElement);
    if (!field || field.el.selectionStart !== field.el.selectionEnd) return;
    if (checkTimer) refresh();
    if (paintFrame) paint();
    const caret = field.el.selectionStart;
    const issue = field.issues?.find((i) => caret >= i.start && caret <= i.end);
    if (!issue) return;
    const span = field.mirror.querySelector(`[data-i="${issue.start}:${issue.end}"]`);
    if (span) openIssue(field, issue, span, span.getBoundingClientRect(), "keyboard");
  }

  function openAtPointer(event) {
    if (composing || !prefs().spell || event.shiftKey || event.detail > 1) return;
    const field = fields().find((f) => f.el === event.target);
    if (!field || field.el.selectionStart !== field.el.selectionEnd) return;
    // Hit the actual line fragment, not the caret: clicking empty space at
    // the end of a line also puts the caret at the end of its last word.
    for (const span of field.mirror.querySelectorAll(".chat-misspell")) {
      for (const rect of span.getClientRects()) {
        if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top - 2 || event.clientY > rect.bottom + 3) continue;
        const issue = field.issues?.find((i) => span.dataset.i === `${i.start}:${i.end}`);
        if (!issue) return;
        openIssue(field, issue, span, rect, event.type);
        if (menu) event.preventDefault();
        return;
      }
    }
  }

  function handleKey(event) {
    const key = event.key;
    if (key === "Enter" && event.altKey && !event.shiftKey) {
      event.preventDefault();
      openAtCaret();
      return true;
    }
    if (!menu) return false;
    if (event.shiftKey || !["ArrowDown", "ArrowUp", "Enter", "Tab", "Escape"].includes(key)) {
      if (!["Shift", "Alt", "Control", "Meta"].includes(key)) close();
      return false;
    }
    event.preventDefault();
    const { buttons, index } = menu;
    if (key === "Escape") close();
    else if (key === "Enter" || key === "Tab") buttons[Math.max(0, index)].click();
    else if (key === "ArrowDown") highlight((index + 1) % buttons.length, true);
    else highlight(index <= 0 ? buttons.length - 1 : index - 1, true);
    return true;
  }

  function learnFromSent(text) {
    if (!text) return;
    // Nothing can be learned without the dictionary: kept until it loads.
    if (dictState !== "ready") {
      unlearned.push(text);
      return;
    }
    // Sending one typo must not teach it as a correction. Only suppress a
    // term repeated in distinct messages, and only within this conversation.
    const words = new Set(check(text).map((i) => i.word.toLowerCase().replaceAll("’", "'")));
    for (const word of words) {
      if (seenOnce.has(word)) sessionLearned.add(word);
      else if (seenOnce.size < 500) seenOnce.add(word);
    }
  }

  function rebuildLearned(prompts) {
    sessionLearned.clear();
    seenOnce.clear();
    unlearned = [];
    (prompts || []).forEach((p) => learnFromSent(p));
  }

  function idbOpen() {
    return new Promise((resolve, reject) => {
      const req = indexedDB.open(IDB_NAME, 1);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(IDB_STORE)) db.createObjectStore(IDB_STORE);
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  function idbGet(db, key) {
    return new Promise((resolve, reject) => {
      const tx = db.transaction(IDB_STORE, "readonly");
      const req = tx.objectStore(IDB_STORE).get(key);
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  function idbPut(db, key, value) {
    return new Promise((resolve, reject) => {
      const tx = db.transaction(IDB_STORE, "readwrite");
      const req = tx.objectStore(IDB_STORE).put(value, key);
      req.onsuccess = () => resolve();
      req.onerror = () => reject(req.error);
    });
  }

  // 100k words: built a slice at a time, so typing is not held up meanwhile.
  async function decodeWords(buf) {
    const lines = new TextDecoder("utf-8").decode(buf).split(/\n+/);
    const set = new Set();
    for (let i = 0; i < lines.length; i += 1) {
      const w = lines[i].trim().toLowerCase();
      if (w) set.add(w);
      if (i % 20000 === 19999) await new Promise((resolve) => root.setTimeout(resolve, 0));
    }
    return set;
  }

  async function loadEnglish() {
    try {
      const db = await idbOpen();
      const cached = await idbGet(db, "en-US:" + DICT_VER).finally(() => db.close());
      if (cached instanceof Uint8Array || cached instanceof ArrayBuffer) {
        const words = await decodeWords(cached);
        if (words.size >= 1000) return words;
      }
    } catch (_) {}
    const res = await fetch(DICT_URL, { credentials: "same-origin" });
    if (!res.ok) throw new Error("dict http " + res.status);
    let buf = new Uint8Array(await res.arrayBuffer());
    const gzipMagic = buf.length >= 2 && buf[0] === 0x1f && buf[1] === 0x8b;
    if (gzipMagic) {
      if (typeof DecompressionStream !== "function") throw new Error("no DecompressionStream");
      buf = new Uint8Array(await new Response(
        new Blob([buf]).stream().pipeThrough(new DecompressionStream("gzip"))
      ).arrayBuffer());
    }
    const words = await decodeWords(buf);
    if (words.size < 1000) throw new Error("incomplete dictionary");
    try {
      const db = await idbOpen();
      await idbPut(db, "en-US:" + DICT_VER, buf).finally(() => db.close());
    } catch (_) {}
    return words;
  }

  function startDictLoad(force = false) {
    if (dictState === "ready" || dictState === "loading") return;
    if (dictState === "failed" && !force && Date.now() - dictFailedAt < DICT_RETRY_MS) return;
    if (!prefs().spell) return;
    dictState = "loading";
    const attempt = ++dictAttempt;
    const fail = () => {
      if (attempt !== dictAttempt || dictState !== "loading") return;
      dictState = "failed";
      dictFailedAt = Date.now();
      englishSet = null;
      refresh();
    };
    const timer = root.setTimeout(fail, 8000);
    loadEnglish().then((set) => {
      root.clearTimeout(timer);
      if (attempt !== dictAttempt) return;
      englishSet = set;
      dictState = "ready";
      unlearned.splice(0).forEach((text) => learnFromSent(text));
      refresh();
    }).catch(() => {
      root.clearTimeout(timer);
      fail();
    });
  }

  if (typeof root.addEventListener === "function") {
    root.addEventListener("online", () => {
      if (dictState === "failed") {
        dictState = "idle";
        if (env && env.input && env.input.value) startDictLoad(true);
      }
    });
  }

  function bindInput() {
    const input = env.input;
    const compose = env.compose || input;
    // The dictionary loads on the first text, not on focus (Desktop focuses
    // the empty field on load). A restored draft is text too.
    input.addEventListener("input", () => { if (input.value) startDictLoad(); });
    input.addEventListener("scroll", () => {
      if (metricsFrame) return;
      metricsFrame = root.requestAnimationFrame(() => {
        metricsFrame = 0;
        syncMetrics();
      });
    });
    compose.addEventListener("compositionstart", () => {
      composing = true;
      close();
      paint();
    });
    compose.addEventListener("compositionend", () => {
      composing = false;
      refresh();
      paint();
    });
    input.addEventListener("focus", () => { if (lastPainted !== input.value) paint(); });
    compose.addEventListener("click", openAtPointer);
    compose.addEventListener("contextmenu", openAtPointer);
    compose.addEventListener("scroll", close, true);
    compose.addEventListener("focusout", close);
    if (env.popover) {
      env.popover.addEventListener("mousedown", (e) => e.preventDefault());
      document.addEventListener("pointerdown", (e) => {
        if (menu && !env.popover.contains(e.target)) close();
      }, true);
      root.addEventListener("resize", close);
      root.visualViewport?.addEventListener("resize", close);
    }
  }

  function mount(next) {
    env = next || null;
    if (!env || !env.input) return;
    main = { el: env.input, mirror: env.mirror, issues: [] };
    bindInput();
    metricsCopied = false;
    syncMetrics();
    if (env.input.value) refresh();
  }

  root.FuseComposerSpell = {
    tokenize,
    check,
    suggest,
    isCamel,
    isPascalInterior,
    isInteriorCapital,
    isSnake,
    isSlugWithDigit,
    isAlnumAbbrev,
    isAcronym,
    mount,
    syncMetrics,
    refresh,
    valueChanged,
    debounceCheck,
    isOpen: () => Boolean(menu),
    close,
    handleKey,
    openAtCaret,
    dictStatus() { return dictState; },
    learnFromSent,
    rebuildLearned,
    get composing() { return composing; },
    set composing(v) { composing = Boolean(v); },
  };
})();
