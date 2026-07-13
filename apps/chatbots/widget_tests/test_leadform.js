#!/usr/bin/env node
/*
 * Widget lead-form lifecycle tests (the JS half of the form-reappear fix).
 *
 * Extracts renderLeadForm STRAIGHT FROM the shipped template
 * (chatbot_widget.html) and runs it against a minimal DOM stub, so the test
 * can never drift from production code.
 *
 * Run:  node apps/chatbots/widget_tests/test_leadform.js
 *
 * Locks:
 *   1. first directive renders one form
 *   2. repeat directive MOVES the same live form to the bottom (no duplicate)
 *   3. after submission, directives render nothing
 */
"use strict";
const fs = require("fs");
const path = require("path");

const tpl = fs.readFileSync(
  path.join(__dirname, "..", "templates", "widget", "chatbot_widget.html"),
  "utf8"
);
const start = tpl.indexOf("function renderLeadForm");
const end = tpl.indexOf("function renderSlotPicker");
if (start < 0 || end < 0) throw new Error("renderLeadForm not found in template");
const fnSource = tpl.slice(start, end);

/* ── minimal DOM stub ──────────────────────────────────────────────────── */
function makeEl(tag) {
  return {
    tag, children: [], style: {}, value: "", disabled: false,
    parentNode: null, offsetWidth: 0, textContent: "", className: "",
    appendChild(c) {
      if (c.parentNode) {
        const i = c.parentNode.children.indexOf(c);
        if (i >= 0) c.parentNode.children.splice(i, 1);
      }
      c.parentNode = this;
      this.children.push(c);
      return c;
    },
    removeChild(c) {
      const i = this.children.indexOf(c);
      if (i >= 0) this.children.splice(i, 1);
      c.parentNode = null;
      return c;
    },
    get firstChild() { return this.children[0] || null; },
    addEventListener() {},
    setAttribute() {}, removeAttribute() {},
    focus() {},
    querySelector() { return this.querySelectorAll("input")[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      (function walk(n) {
        n.children.forEach((c) => {
          if (sel.indexOf(c.tag) === 0 || sel.indexOf("input") === 0 && c.tag === "input") out.push(c);
          walk(c);
        });
      })(this);
      return out;
    },
  };
}

const msgs = makeEl("div");
const documentStub = { createElement: makeEl };
let scrolls = 0;

/* Evaluate the extracted function with the widget's expected environment. */
const harness = new Function(
  "document", "msgs", "scroll", "LEAD_URL", "convId", "sessionId", "fetch",
  `
  var leadFormEl = null;
  var leadFormDone = false;
  ${fnSource}
  return {
    render: renderLeadForm,
    live: function () { return leadFormEl; },
    markDone: function () { leadFormDone = true; leadFormEl = null; },
  };
  `
)(documentStub, msgs, () => scrolls++, "", "", "", () => {});

/* ── tiny assert ───────────────────────────────────────────────────────── */
let failures = 0;
function check(label, cond) {
  if (cond) console.log("  ok  " + label);
  else { failures++; console.error("FAIL  " + label); }
}
const FORM = { title: "T", fields: [{ key: "email", label: "Email", type: "email", required: true }] };

/* 1. first directive renders one form */
harness.render(FORM);
check("first directive renders exactly one form", msgs.children.length === 1);
check("live form tracked", harness.live() === msgs.children[0]);
const wrap = msgs.children[0];

/* 2. repeat directive moves the SAME node to the bottom, no duplicate */
const other = makeEl("div");
msgs.appendChild(other); // a later chat message below the ignored form
check("form is no longer last", msgs.children[msgs.children.length - 1] !== wrap);
harness.render(FORM);
check("repeat: no duplicate form", msgs.children.filter((c) => c === wrap).length === 1);
check("repeat: same node moved to bottom", msgs.children[msgs.children.length - 1] === wrap);
check("repeat: total children unchanged", msgs.children.length === 2);

/* 3. after submission, nothing renders */
harness.markDone();
const before = msgs.children.length;
harness.render(FORM);
check("after submit: no render", msgs.children.length === before);

console.log(failures ? `\n${failures} failure(s)` : "\nall lead-form lifecycle tests passed");
process.exit(failures ? 1 : 0);
