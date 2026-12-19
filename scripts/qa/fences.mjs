#!/usr/bin/env node
// Fence audit: where the chat's markdown parser (static/chat/markdown.js)
// and CommonMark disagree on what is code, over real replies. A disagreement
// is how a reply draws inside out: code as prose and prose as code.
//
//   node scripts/qa/fences.mjs                                # every reply in fuse_dev
//   node scripts/qa/fences.mjs --tree /tmp/worktrees/<name>   # with that checkout's parser
//   node scripts/qa/fences.mjs --all                          # every case, not 3 per shape
//   ... | node scripts/qa/fences.mjs --stdin                  # "id<TAB>messages JSON" lines instead
//
// Reads the chats of fuse_dev, and only those: no other database is ever
// named here. Prints the disagreements grouped by the shape of the opening
// line, most frequent first, and changes nothing. Some are meant (a sentence
// that starts with backticks stays a sentence): read the samples, and turn a
// real one into a case in tests/js/markdown.test.cjs.
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import path from "node:path";

const args = process.argv.slice(2);
const tree = args.includes("--tree") ? args[args.indexOf("--tree") + 1] : path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const all = args.includes("--all");
const { parseBlocks } = await import(path.join(tree, "static/chat/markdown.js"));

const norm = (text) => text.split("\n").map((line) => line.trim()).join("\n").trim();

// CommonMark's fenced code, read line by line. Looser than the spec in one
// way: any indent and any quote markers may lead, since the chat parser reads
// fences inside lists and quotes too. A close is at most 3 spaces deeper
// than its opener.
function specFences(text) {
  const out = [];
  let open = null;
  for (const raw of text.replace(/\r\n?/g, "\n").split("\n")) {
    const lead = raw.match(/^(?:\s*>)*(\s*)/);
    const line = raw.slice(lead[0].length);
    const indent = lead[1].replace(/\t/g, "    ").length;
    if (open) {
      const close = line.match(/^(`{3,}|~{3,})\s*$/);
      if (close && close[1][0] === open.ch && close[1].length >= open.n && indent <= open.indent + 3) { out.push(open); open = null; } else open.body.push(open.quoted ? line : raw);
      continue;
    }
    const m = line.match(/^(`{3,}|~{3,})(.*)$/);
    if (m && !(m[1][0] === "`" && m[2].includes("`"))) open = { ch: m[1][0], n: m[1].length, indent, opener: line, quoted: /^\s*>/.test(raw), body: [] };
  }
  if (open) out.push(open);
  return out;
}

function parserCode(tokens, out = []) {
  for (const token of tokens || []) {
    if (token.type === "code") out.push(token.text);
    parserCode(token.children, out);
    for (const item of token.items || []) parserCode(item.children, out);
  }
  return out;
}

// The opener with what varies taken out, so cases of one kind count together.
const shape = (opener) => opener.replace(/[A-Za-z_]+/g, "w").replace(/\d+/g, "N").slice(0, 60);

const groups = new Map();
let replies = 0;
let off = 0;
let rejected = 0;
const mysql = args.includes("--stdin") ? null
  : spawn("mysql", ["-N", "-B", "--raw", "--quick", "fuse_dev", "-e", "select id, messages from chat_threads"], { stdio: ["ignore", "pipe", "inherit"] });
const status = mysql && new Promise((resolve) => {
  mysql.on("error", (error) => { console.error(error.message); resolve(1); });
  mysql.on("close", (code) => resolve(code ?? 1));
});
const input = mysql ? mysql.stdout : process.stdin;
for await (const row of createInterface({ input, crlfDelay: Infinity })) {
  const tab = row.indexOf("\t");
  let messages;
  try { messages = JSON.parse(row.slice(tab + 1)); } catch { rejected++; continue; }
  if (tab < 1 || !Array.isArray(messages)) { rejected++; continue; }
  for (const message of messages) {
    if (message.role !== "assistant" || typeof message.content !== "string" || !/`{3}|~{3}/.test(message.content)) continue;
    replies += 1;
    const ours = new Map();
    for (const text of parserCode(parseBlocks(message.content))) ours.set(norm(text), (ours.get(norm(text)) || 0) + 1);
    let bad = false;
    for (const fence of specFences(message.content)) {
      const key = norm(fence.body.join("\n"));
      if (ours.get(key)) { ours.set(key, ours.get(key) - 1); continue; }
      bad = true;
      const group = groups.get(shape(fence.opener)) || { n: 0, samples: [] };
      group.n += 1;
      if (all || group.samples.length < 3) group.samples.push(`thread ${row.slice(0, tab)}: ${fence.opener.slice(0, 120)}`);
      groups.set(shape(fence.opener), group);
    }
    const extra = [...ours.values()].reduce((sum, n) => sum + n, 0);
    if (extra) {
      bad = true;
      const key = "parser-only code";
      const group = groups.get(key) || { n: 0, samples: [] };
      group.n += extra;
      if (all || group.samples.length < 3) group.samples.push(`thread ${row.slice(0, tab)}`);
      groups.set(key, group);
    }
    if (bad) off += 1;
  }
}

if (await status) throw new Error("Database read failed; fence audit incomplete");
if (rejected) throw new Error(`Fence audit incomplete: ${rejected} unreadable rows`);
console.log(`${replies} replies with fences, ${off} where the parser and CommonMark disagree`);
for (const [key, group] of [...groups].sort((a, b) => b[1].n - a[1].n)) {
  console.log(`\n${group.n} x  ${key}`);
  for (const sample of group.samples) console.log(`    ${sample}`);
}
