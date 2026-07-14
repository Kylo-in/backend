#!/usr/bin/env node
/*
 * Widget delivery-resilience tests (the "stuck thinking forever" fixes).
 *
 * Extracts pollReply and the error/retry helpers STRAIGHT FROM the shipped
 * template so the tests can't drift from production code.
 *
 * Run:  node apps/chatbots/widget_tests/test_delivery.js
 *
 * Locks:
 *   1. pollReply gives up after its ceiling by REJECTING (→ Retry bubble),
 *      never by resolving fake bot text
 *   2. pollReply keeps polling through transient fetch failures
 *   3. addErrorRetry keeps at most ONE retry bubble
 *   4. clearErrorRows removes stale retry bubbles (late replies)
 *   5. poll ceiling stays BELOW the 75s reply backstop
 */
"use strict";
const fs = require("fs");
const path = require("path");

const tpl = fs.readFileSync(
  path.join(__dirname, "..", "templates", "widget", "chatbot_widget.html"),
  "utf8"
);

function extract(startMarker, endMarker) {
  const s = tpl.indexOf(startMarker);
  const e = tpl.indexOf(endMarker, s);
  if (s < 0 || e < 0) throw new Error("marker not found: " + startMarker);
  return tpl.slice(s, e);
}

const pollSrc = extract("function pollReply", "/* ── Agent bubble");
const retrySrc = extract("function clearErrorRows", "/* ── Send a message");

/* ── minimal DOM stub with class matching ─────────────────────────────── */
function makeEl(tag) {
  return {
    tag, className: "", innerHTML: "", children: [], parentNode: null,
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) {
      const i = this.children.indexOf(c);
      if (i >= 0) this.children.splice(i, 1);
      c.parentNode = null; return c;
    },
    remove() { if (this.parentNode) this.parentNode.removeChild(this); },
    closest(sel) {
      const cls = sel.slice(1);
      let n = this;
      while (n) { if ((n.className || "").split(/\s+/).includes(cls)) return n; n = n.parentNode; }
      return null;
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const cls = sel.slice(1);
      const out = [];
      (function walk(n) {
        n.children.forEach((c) => {
          if ((c.className || "").split(/\s+/).includes(cls)) out.push(c);
          walk(c);
        });
      })(this);
      return out;
    },
  };
}

let failures = 0;
function check(label, cond) {
  if (cond) console.log("  ok  " + label);
  else { failures++; console.error("FAIL  " + label); }
}

/* ── 1+2: pollReply semantics (instant timers, scripted fetch) ────────── */
async function testPollReply() {
  const instantSetTimeout = (fn) => { fn(); return 0; };
  let calls = 0;
  const pendingForever = () =>
    Promise.resolve({ ok: true, json: () => Promise.resolve({ status: "pending" }) });

  const mkPoll = (fetchImpl) => new Function(
    "fetch", "STATUS_URL", "setTimeout", "Promise",
    pollSrc + "; return pollReply;"
  )(fetchImpl, "http://x/status/", instantSetTimeout, Promise);

  // 1. ceiling → rejection, not fake text
  let rejected = false, resolvedValue = null;
  await mkPoll((u) => { calls++; return pendingForever(); })("t1", 0, null)
    .then((v) => { resolvedValue = v; })
    .catch((e) => { rejected = String(e && e.message); });
  check("ceiling rejects with reply_timeout", rejected === "reply_timeout");
  check("never resolves apology text", resolvedValue === null);
  check("poll ceiling ≈120 attempts (below 75s backstop)", calls >= 120 && calls <= 125);

  // 2. transient network failures don't kill the poll
  let n = 0;
  const flaky = () => {
    n++;
    if (n < 3) return Promise.reject(new Error("net down"));
    return Promise.resolve({ ok: true, json: () => Promise.resolve({ status: "ready", response: "hi" }) });
  };
  const out = await mkPoll(flaky)("t2", 0, null);
  check("survives transient fetch failures", out && out.response === "hi");
}

/* ── 3+4: retry bubble lifecycle ──────────────────────────────────────── */
function testRetryBubbles() {
  const msgs = makeEl("div");
  const documentStub = {
    createElement(tag) {
      const el = makeEl(tag);
      if (tag === "button") el.onclick = null;
      return el;
    },
  };
  // addErrorRetry's innerHTML-built button: emulate querySelector('.retry-btn')
  // by injecting a child when innerHTML mentions retry-btn.
  const origMake = documentStub.createElement.bind(documentStub);
  documentStub.createElement = (tag) => {
    const el = origMake(tag);
    let html = "";
    Object.defineProperty(el, "innerHTML", {
      get: () => html,
      set: (v) => {
        html = v;
        if (v && v.indexOf("retry-btn") !== -1) {
          const btn = makeEl("button");
          btn.className = "retry-btn";
          el.children.length = 0;
          el.appendChild(btn);
        }
      },
    });
    return el;
  };

  let delivered = [];
  const harness = new Function(
    "document", "msgs", "clearSkeleton", "makeAvatar", "deliver", "scroll",
    retrySrc + "; return { addErrorRetry: addErrorRetry, clearErrorRows: clearErrorRows };"
  )(documentStub, msgs, () => {}, () => makeEl("div"), (t) => delivered.push(t), () => {});

  harness.addErrorRetry("first message");
  harness.addErrorRetry("second message");
  check("at most one retry bubble", msgs.querySelectorAll(".error-bubble").length === 1);

  // 4. late reply clears the stale bubble
  harness.clearErrorRows();
  check("late reply clears stale retry", msgs.querySelectorAll(".error-bubble").length === 0);

  // retry button re-dispatches the exact text
  harness.addErrorRetry("resend me");
  const btn = msgs.querySelectorAll(".retry-btn")[0];
  btn.onclick();
  check("retry re-sends the same text", delivered.length === 1 && delivered[0] === "resend me");
}

/* ── 5: template wiring constants ─────────────────────────────────────── */
function testWiring() {
  check("reply backstop is 75s", /replyTimer = setTimeout[\s\S]{0,400}?75000\)/.test(tpl));
  check("backstop shows Retry not plain text", /replyTimer = setTimeout[\s\S]{0,400}?addErrorRetry\(t\)/.test(tpl));
  check("WS drop while sending falls back to polling", /ws\.onclose[\s\S]{0,600}?if \(sending\) startPolling\(\)/.test(tpl));
}

(async () => {
  await testPollReply();
  testRetryBubbles();
  testWiring();
  console.log(failures ? `\n${failures} failure(s)` : "\nall delivery-resilience tests passed");
  process.exit(failures ? 1 : 0);
})();
