// Headless probe for the dashboard UI: runs host/templates/index.html's inline
// script against a stub DOM and asserts what the link indicator actually shows.
//
//   node scripts/ui_probe.js
//
// The bug under test: with one of two devices failing, the header used to show
// a green "online" dot and the error was never rendered.

const fs = require("fs");
const path = require("path");

const templatePath = path.join(__dirname, "..", "host", "templates", "index.html");
const html = fs.readFileSync(templatePath, "utf8");

const match = html.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!match) {
  console.error("FAIL: could not find the inline <script> in index.html");
  process.exit(1);
}
// Replace the Jinja placeholders so the script is valid JavaScript.
const script = match[1].replace(/\{\{[\s\S]*?\}\}/g, "0");

const failures = [];

function check(label, condition, detail) {
  const status = condition ? "PASS" : "FAIL";
  console.log(
    "[" + status + "] " + label + (detail === undefined ? "" : " -> " + detail)
  );
  if (!condition) failures.push(label);
}

function makeElement(tag) {
  const node = {
    tagName: tag,
    className: "",
    textContent: "",
    hidden: false,
    disabled: false,
    style: {},
    dataset: {},
    children: [],
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    addEventListener() {},
  };
  return node;
}

// Run the UI script once with a given /api/data payload and return the
// elements the probe needs to inspect.
function runUI(payload) {
  const ids = {};
  ["link-dot", "link-text", "devices", "devices-empty", "footer", "toast", "chart"]
    .forEach(function (id) { ids[id] = makeElement("div"); });

  const sandbox = {
    document: {
      getElementById: (id) => ids[id] || makeElement("div"),
      createElement: (tag) => makeElement(tag),
    },
    Chart: function () {
      this.data = { labels: [], datasets: [] };
      this.update = function () {};
    },
    fetch: async function () {
      return { ok: true, json: async () => payload };
    },
    setInterval: function () {},
    setTimeout: function () { return 0; },
    clearTimeout: function () {},
    console: console,
    Date: Date,
    JSON: JSON,
    Map: Map,
    Object: Object,
    String: String,
    Number: Number,
    Math: Math,
    Array: Array,
  };

  const vm = require("vm");
  vm.createContext(sandbox);
  vm.runInContext(script, sandbox);

  return { ids, flush: () => new Promise((r) => setImmediate(r)) };
}

function device(id, name) {
  return {
    id: id, name: name, type: id === 0 ? "pump" : "valve",
    reg_base: id * 10, unit: id === 0 ? "rpm" : "%",
  };
}

function reading(id, name, error) {
  const ok = error === null || error === undefined;
  return {
    id: id, name: name, type: id === 0 ? "pump" : "valve",
    unit: id === 0 ? "rpm" : "%",
    target: ok ? 1000 : null, current: ok ? 380 : null,
    state: ok ? 1 : null, state_name: ok ? "RUN" : "UNKNOWN",
    error: ok ? null : error,
  };
}

const config = [device(0, "Pump-1"), device(1, "Valve-1")];

async function main() {
  // --- 1. healthy round -------------------------------------------------
  let ui = runUI({
    status: "ok", connected: true, error: null, polls: 7,
    devices_ok: 2, devices_failed: 0, failures: [],
    config: config, devices: [reading(0, "Pump-1"), reading(1, "Valve-1")],
    history: {},
  });
  await ui.flush(); await ui.flush();
  check("healthy -> green online dot",
    ui.ids["link-dot"].className === "dot online", ui.ids["link-dot"].className);
  check("healthy -> header says online",
    /online/.test(ui.ids["link-text"].textContent),
    ui.ids["link-text"].textContent);

  // --- 2. THE BUG: one device of two failing ----------------------------
  const failure = "Valve-1: Modbus read error: Exception Response";
  ui = runUI({
    status: "degraded", connected: true, error: failure, polls: 8,
    devices_ok: 1, devices_failed: 1,
    failures: [{ id: 1, name: "Valve-1", error: failure }],
    config: config,
    devices: [reading(0, "Pump-1"), reading(1, "Valve-1", failure)],
    history: {},
  });
  await ui.flush(); await ui.flush();

  check("partial failure -> NOT a green online dot",
    ui.ids["link-dot"].className !== "dot online", ui.ids["link-dot"].className);
  check("partial failure -> amber degraded dot",
    ui.ids["link-dot"].className === "dot degraded", ui.ids["link-dot"].className);
  check("partial failure -> header does not claim online",
    !/^online/.test(ui.ids["link-text"].textContent),
    ui.ids["link-text"].textContent);
  check("partial failure -> header names the degraded state",
    /degraded/.test(ui.ids["link-text"].textContent),
    ui.ids["link-text"].textContent);
  check("partial failure -> header counts the dead device",
    /1 of 2/.test(ui.ids["link-text"].textContent),
    ui.ids["link-text"].textContent);
  check("partial failure -> footer renders payload.error",
    ui.ids["footer"].textContent.indexOf("Valve-1") !== -1,
    ui.ids["footer"].textContent);

  const card = ui.ids.devices.children.find((c) => c.className.indexOf("offline") !== -1);
  check("partial failure -> the dead device card is offline",
    Boolean(card), card && card.className);

  // --- 3. everything down ------------------------------------------------
  ui = runUI({
    status: "offline", connected: false, error: "cannot reach Modbus server",
    polls: 9, devices_ok: 0, devices_failed: 2,
    failures: [{ id: 0, name: "Pump-1", error: "boom" },
               { id: 1, name: "Valve-1", error: "boom" }],
    config: config,
    devices: [reading(0, "Pump-1", "boom"), reading(1, "Valve-1", "boom")],
    history: {},
  });
  await ui.flush(); await ui.flush();
  check("total failure -> red offline dot",
    ui.ids["link-dot"].className === "dot offline", ui.ids["link-dot"].className);
  check("total failure -> footer shows the error",
    ui.ids["footer"].textContent.indexOf("cannot reach") !== -1,
    ui.ids["footer"].textContent);

  // --- 4. defensive: older payload without an explicit status ------------
  ui = runUI({
    connected: true, error: failure, polls: 10,
    config: config,
    devices: [reading(0, "Pump-1"), reading(1, "Valve-1", failure)],
    history: {},
  });
  await ui.flush(); await ui.flush();
  check("payload without status but with a device error -> degraded, not online",
    ui.ids["link-dot"].className === "dot degraded", ui.ids["link-dot"].className);

  console.log("");
  if (failures.length) {
    console.log("RESULT: " + failures.length + " check(s) failed: " + failures.join(", "));
    process.exit(1);
  }
  console.log("RESULT: all checks passed");
}

main().catch((err) => {
  console.error("probe crashed:", err);
  process.exit(1);
});
