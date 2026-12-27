"use strict";

const ALL = "all";
const POLL_MS = 4000;
const GROUP_GAP_MS = 1000;      // the bridge handles about one group command a second
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const $ = (id) => document.getElementById(id);
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

// ---------------------------------------------------------------- helpers

function setText(el, text) {    // only on a change, so screen readers don't repeat it
  if (el.textContent !== text) el.textContent = text;
}

function duration(seconds) {
  const h = Math.floor(seconds / 3600);
  const m = Math.floor(seconds % 3600 / 60);
  const s = String(seconds % 60).padStart(2, "0");
  return h ? `${h} h ${m} min` : `${m}:${s}`;
}

function timeOf(date) {
  return date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

function timeText(value) {      // "18:05" as the phone writes times
  const [h, m] = value.split(":");
  return timeOf(new Date(2000, 0, 1, h, m));
}

function whenText(at) {
  const date = new Date(at * 1000);
  const today = new Date().toDateString() === date.toDateString();
  return today ? timeOf(date) : `${date.toLocaleDateString([], { weekday: "short" })} ${timeOf(date)}`;
}

function onOff(on) {
  return on ? "on" : "off";
}

function makeButton(text, label, action) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = text;
  button.setAttribute("aria-label", label);
  button.addEventListener("click", action);
  return button;
}

// Rebuild a list only when its items change, so taps and focus aren't lost.
// Each item is { key, text, buttons: [[text, label, action, pressed?], ...] }.
function showList(list, items) {
  const shape = JSON.stringify(items.map((i) => [i.key, i.buttons.map((b) => [b[0], b[1], b[3]])]));
  if (list.dataset.shape !== shape) {
    list.dataset.shape = shape;
    list.replaceChildren(...items.map((item) => {
      const row = document.createElement("li");
      row.append(document.createElement("div"), ...item.buttons.map(([text, label, action, pressed]) => {
        const button = makeButton(text, label, action);
        if (pressed !== undefined) button.setAttribute("aria-pressed", String(pressed));
        return button;
      }));
      return row;
    }));
  }
  items.forEach((item, i) => setText(list.children[i].firstChild, item.text));
}

// ---------------------------------------------------------------- one side of the app

// Each tab has its own state, errors and queue, so trouble with one device never
// holds up the other.
class Side {
  constructor(name, render) {
    this.name = name;
    this.render = () => render(this.state);
    this.panel = $(name);
    this.errorBox = this.panel.querySelector(".error");
    this.state = null;
    this.receivedAt = 0;
    this.commands = 0;          // commands started; outdates polls already in flight
    this.pending = 0;
    this.queue = Promise.resolve();
    this.polling = false;
    this.holdUntil = 0;         // keeps a command's error up long enough to read
    this.busy = () => false;
  }

  async request(path, body) {
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), 25000);
    try {
      const response = await fetch(`/api/${this.name}/${path}`, {
        cache: "no-store",
        signal: abort.signal,
        ...(body && {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }),
      });
      const data = await response.json();
      if (!response.ok) throw Object.assign(new Error(data.error), { fromServer: true });
      return data;
    } catch (e) {
      if (e.fromServer) throw e;
      throw new Error("Can't reach the Mac. Check that it's awake and that this phone is on the home Wi-Fi.");
    } finally {
      clearTimeout(timer);
    }
  }

  error(message) {
    setText(this.errorBox, message);
    this.errorBox.hidden = !message;
  }

  show(state) {
    this.state = state;
    this.receivedAt = Date.now();
    this.render();
  }

  left(seconds) {
    return Math.max(0, seconds - Math.floor((Date.now() - this.receivedAt) / 1000));
  }

  // Runs commands one at a time, in the order they were tapped.
  send(path, body = {}) {
    this.commands++;
    this.pending++;
    this.queue = this.queue.then(async () => {
      let failure = null;
      try {
        const state = await this.request(path, body);
        this.holdUntil = 0;
        this.error(state.error || "");
        this.show(state);
      } catch (e) {
        failure = e;
      }
      this.pending--;
      if (failure) {
        this.error(failure.message);
        this.holdUntil = Date.now() + 6000;
        this.refresh();
      }
      return !failure;
    });
    return this.queue;
  }

  async refresh() {
    if (document.hidden || this.panel.hidden || this.polling || this.pending || this.busy()) return;
    this.polling = true;
    const started = this.commands;
    try {
      const state = await this.request("state");
      if (started === this.commands) {
        if (state.error || Date.now() >= this.holdUntil) this.error(state.error || "");
        this.show(state);
      }
    } catch (e) {
      if (started === this.commands) {
        this.state = null;
        this.error(e.message);
        this.render();
      }
    } finally {
      this.polling = false;
    }
  }
}

// ---------------------------------------------------------------- Hue

const cards = new Map();        // target -> Card
let searched = false;
const chosenDays = { "weekly": new Set(), "hue-weekly": new Set() };

const hue = new Side("hue", (state) => {
  if (state) {
    const targets = state.bulbs.map((b) => b.id);
    if (targets.length > 1) targets.unshift(ALL);
    if (targets.join() !== [...cards.keys()].join() || !cards.size) {
      const old = new Map(cards);
      cards.clear();
      for (const target of targets) cards.set(target, old.get(target) || new Card(target));
      $("bulbs").replaceChildren(...[...cards.values()].map((c) => c.el));
    }
  }
  for (const card of cards.values()) card.render();

  const sleeping = state ? state.bulbs.filter((b) => b.sleep) : [];
  $("hue-upcoming").hidden = !sleeping.length;
  showList($("hue-upcoming").querySelector("ul"), sleeping.map((b) => ({
    key: b.id,
    text: `${b.name} off in ${duration(hue.left(b.sleep.seconds_left))}`,
    buttons: [["Cancel", `Cancel sleep timer for ${b.name}`, () => hue.send("sleep/cancel", { target: b.id })]],
  })));

  renderHueWeekly(state);
  $("pair").hidden = !state || state.bulbs.length > 1;
  if (!$("pair").hidden) {
    const left = hue.left(state.searching);
    $("pair").querySelector("button").disabled = left > 0;
    setText($("pair").querySelector(".result"),
      left ? `Searching, ${left} s left. The bulb appears here by itself.` :
      searched ? "Nothing found. Move the bulb closer, or enter its serial number and search again." : "");
  }
});
hue.busy = () => [...cards.values()].some((card) => card.adjusting);

function targetName(target) {
  const bulbs = hue.state.bulbs;
  if (target === ALL) return bulbs.length === 2 ? "Both" : "All";
  return (bulbs.find((b) => b.id === target) || { name: `Bulb ${target}` }).name;
}

function percent(bri) {
  return `${Math.max(1, Math.round(bri / 254 * 100))}%`;
}

function renderHueWeekly(state) {
  const form = $("hue-weekly");
  form.hidden = !cards.size;
  for (const control of form.elements) control.disabled = !state;
  if (!state) return;
  showList(form.querySelector("ul"), state.weekly.map((w) => ({
    key: w.id,
    text: `${targetName(w.target)}, ${daysText(w.days)} at ${timeText(w.time)}: turn ${onOff(w.on)}` +
      (w.on ? ` at ${percent(w.bri)}` : ""),
    buttons: [["Delete", `Delete schedule ${targetName(w.target)} ${daysText(w.days)} ${timeText(w.time)}`,
      () => hue.send("weekly/delete", { id: w.id })]],
  })));
  const { target, bri } = form.elements;
  const options = [...cards.keys()].map((id) => [id, targetName(id)]);
  if (target.dataset.options !== JSON.stringify(options)) {
    const chosen = target.value;
    target.replaceChildren(...options.map(([id, name]) => new Option(name, id)));
    target.dataset.options = JSON.stringify(options);
    if (cards.has(chosen)) target.value = chosen;
  }
  setText(form.querySelector(".level"), percent(Number(bri.value)));
  form.querySelector(".level").classList.toggle("over", Number(bri.value) > 127);
  markForms();
}

class Card {
  constructor(target) {
    this.target = target;
    this.dragging = false;
    this.wanted = null;         // newest slider value not sent yet
    this.sending = false;
    this.el = $("bulb").content.firstElementChild.cloneNode(true);
    this.q = (selector) => this.el.querySelector(selector);
    const all = target === ALL;
    this.q(".onoff").hidden = !all;
    this.q(".power").hidden = all;

    this.tap(".power", "power", () => ({ on: !this.bulbs()[0].on }));
    this.tap(".on", "power", () => ({ on: true }));
    this.tap(".off", "power", () => ({ on: false }));
    this.tap(".fade-in", "fade", () => ({ direction: "in" }));
    this.tap(".fade-out", "fade", () => ({ direction: "out" }));
    this.tap(".blink", "blink", () => ({}));
    for (const minutes of [10, 20, 30]) {
      this.tap(`[data-minutes="${minutes}"]`, "sleep", () => ({ minutes }));
    }

    const slider = this.q(".bri");
    slider.addEventListener("input", () => {
      this.dragging = true;
      this.wanted = Number(slider.value);
      this.render();
      this.sendBrightness();
    });
    // "change" doesn't fire when a drag ends where it began, so watch for release too.
    for (const type of ["change", "pointerup", "pointercancel", "touchend", "touchcancel"]) {
      slider.addEventListener(type, () => {
        this.dragging = false;
        this.render();
      });
    }
  }

  get adjusting() {
    return this.dragging || this.sending || this.wanted !== null;
  }

  bulbs() {
    if (!hue.state) return [];
    return this.target === ALL ? hue.state.bulbs : hue.state.bulbs.filter((b) => b.id === this.target);
  }

  tap(selector, path, body) {
    const button = this.q(selector);
    button.addEventListener("click", async () => {
      // A slider value still waiting must not undo this command afterwards.
      for (const card of cards.values()) {
        if (card === this || card.target === ALL || this.target === ALL) card.wanted = null;
      }
      button.inert = true;      // ignore a double tap until the answer is in
      await hue.send(path, { target: this.target, ...body() });
      button.inert = false;
    });
  }

  async sendBrightness() {
    if (this.sending) return;
    this.sending = true;
    while (this.wanted !== null) {
      const bri = this.wanted;
      this.wanted = null;
      const started = Date.now();
      if (!await hue.send("brightness", { target: this.target, bri })) this.wanted = null;
      if (this.target === ALL) await pause(GROUP_GAP_MS - (Date.now() - started));
    }
    this.sending = false;
    this.render();
  }

  describe(bulb) {
    if (!bulb.reachable) return "Unreachable. Is it on at the wall?";
    if (bulb.sleep) return `Dimming, off in ${duration(hue.left(bulb.sleep.seconds_left))}`;
    if (bulb.fade) return `Fading ${bulb.fade.direction}, ${hue.left(bulb.fade.seconds_left)} s left`;
    return bulb.on ? "On" : "Off";
  }

  render() {
    const bulbs = this.bulbs();
    for (const control of this.el.querySelectorAll("button, input")) control.disabled = !bulbs.length;
    if (!bulbs.length) {
      setText(this.q(".status"), "Not connected");
      return;
    }
    const all = this.target === ALL;
    const lit = bulbs.filter((b) => b.on);
    const name = !all ? bulbs[0].name : bulbs.length === 2 ? "Both" : "All";
    setText(this.q(".name"), name);
    this.el.setAttribute("aria-label", name);
    this.q(".power").setAttribute("aria-label", `${name} power`);
    this.q(".bri").setAttribute("aria-label", `${name} brightness`);
    setText(this.q(".status"), !all ? this.describe(bulbs[0]) :
      lit.length === bulbs.length ? "On" : lit.length ? `${lit.length} of ${bulbs.length} on` : "Off");
    this.el.classList.toggle("unreachable", !all && !bulbs[0].reachable);

    const slider = this.q(".bri");
    if (!this.adjusting) {
      const shown = lit.length ? lit : bulbs;
      slider.value = Math.round(shown.reduce((sum, b) => sum + b.bri, 0) / shown.length);
    }
    const bri = Number(slider.value);
    setText(this.q(".level"), percent(bri));
    this.q(".level").classList.toggle("over", bri > 127);
    this.el.classList.toggle("resting", !lit.length && !this.adjusting);

    this.q(".power").setAttribute("aria-pressed", String(lit.length > 0));
    this.q(".on").classList.toggle("lit", lit.length === bulbs.length);
    this.q(".fade-out").disabled = !lit.length;
    const canSleep = lit.some((b) => b.reachable && !(b.fade && b.fade.direction === "out"));
    for (const button of this.el.querySelectorAll("[data-minutes]")) {
      button.disabled = !canSleep;
      button.setAttribute("aria-pressed", String(lit.length > 0 &&
        lit.every((b) => b.sleep && b.sleep.minutes === Number(button.dataset.minutes))));
    }
  }
}

$("pair").addEventListener("submit", async (event) => {
  event.preventDefault();
  const field = event.target.elements.serial;
  field.blur();
  if (await hue.send("search", { serial: field.value.trim() || null })) searched = true;
  hue.render();
});

// ---------------------------------------------------------------- Wemo

const edited = { auto: false, away: false };    // forms with changes not saved yet

const wemo = new Side("wemo", (state) => {
  for (const control of $("wemo").querySelectorAll("button, input")) control.disabled = !state;
  if (!state) {
    setText($("plug-status"), "Not connected");
    $("plug-power").setAttribute("aria-pressed", "false");
    return;
  }
  setText($("wemo").querySelector("h1"), state.name);
  $("plug-power").setAttribute("aria-pressed", String(state.on === true));
  $("plug-power").disabled = state.on === null;
  setText($("plug-status"), state.on !== null ? (state.on ? "On" : "Off") :
    state.scanning ? "Looking for it on your network…" : state.error ? "Unreachable" : "Connecting…");

  const names = { timer: "Timer", weekly: "Weekly", auto: "Auto-off", away: "Away mode" };
  showList($("wemo-upcoming"), state.upcoming.map((u) => {
    const soon = u.seconds_left < 86400 && u.kind !== "weekly";
    const turn = `turn ${onOff(u.on)}`;
    const verb = { weekly: "Pause", away: "Stop" }[u.kind] || "Cancel";
    return {
      key: [u.kind, u.id],
      text: `${names[u.kind]}: ${turn} ${soon ? `in ${duration(wemo.left(u.seconds_left))}` : whenText(u.at)}`,
      buttons: [[verb, `${verb}: ${names[u.kind]}, ${turn}`,
        () => wemo.send("cancel", { kind: u.kind, id: u.id })]],
    };
  }));
  $("wemo-none").hidden = state.upcoming.length > 0;

  $("skipped").hidden = !state.skipped.length;
  showList($("skipped").querySelector("ul"), state.skipped.map((s) => ({
    key: s.at, text: `${s.what}: turn ${onOff(s.on)} at ${whenText(s.at)}, because ${s.reason}`, buttons: [],
  })));

  showList($("weekly").querySelector("ul"), state.weekly.map((w) => ({
    key: w.id,
    text: `${daysText(w.days)} at ${timeText(w.time)}: turn ${onOff(w.on)}`,
    buttons: [
      [w.enabled ? "Active" : "Paused", `Schedule ${daysText(w.days)} ${timeText(w.time)} active`,
        () => wemo.send("weekly/enable", { id: w.id, enabled: !w.enabled }), w.enabled],
      ["Delete", `Delete schedule ${daysText(w.days)} ${timeText(w.time)}`,
        () => wemo.send("weekly/delete", { id: w.id })],
    ],
  })));
  const weeklyError = $("weekly").querySelector(".error");
  weeklyError.hidden = !state.weekly_error;
  setText(weeklyError, state.weekly_error ? `Not stored on the plug yet: ${state.weekly_error}` : "");

  const auto = $("auto");
  if (!edited.auto) auto.elements.minutes.value = state.auto_off || "";
  setText(auto.querySelector(".status"), state.auto_off ?
    `Turns off ${state.auto_off} min after it comes on` : "Off");
  auto.querySelector(".stop").disabled = !state.auto_off;

  const away = $("away");
  if (!edited.away) {
    away.elements.start.value = state.away.start || "";
    away.elements.end.value = state.away.end || "";
  }
  setText(away.querySelector(".status"), state.away.enabled ?
    `Switching at random, ${timeText(state.away.start)} to ${timeText(state.away.end)}` :
    "Off. Switches at random times in the evening, so the house looks lived in.");
  setText(away.querySelector("[type=submit]"), state.away.enabled ? "Save" : "Start");
  away.querySelector(".stop").disabled = !state.away.enabled;
  markForms();
});

function daysText(days) {
  if (days.length === 7) return "Every day";
  if (days.join() === "0,1,2,3,4") return "Weekdays";
  if (days.join() === "5,6") return "Weekends";
  return days.map((d) => DAYS[d]).join(", ");
}

function markForms() {
  for (const field of document.querySelectorAll(".time input")) {
    field.parentElement.classList.toggle("empty", !field.value);
  }
  for (const [id, side] of [["weekly", wemo], ["hue-weekly", hue]]) {
    const ready = side.state && chosenDays[id].size > 0 && $(id).elements.time.value;
    for (const button of $(id).querySelectorAll("[type=submit]")) button.disabled = !ready;
  }
  const { start, end } = $("away").elements;
  $("away").querySelector("[type=submit]").disabled = !wemo.state || !start.value || !end.value;
}

async function tapSide(side, button, path, body) {
  button.inert = true;
  const done = await side.send(path, body);
  button.inert = false;
  return done;
}

const tapWemo = (...args) => tapSide(wemo, ...args);

$("plug-power").addEventListener("click", (e) => tapWemo(e.currentTarget, "power", { on: !wemo.state.on }));
$("clear-skipped").addEventListener("click", () => wemo.send("skipped/clear"));

for (const chip of document.querySelectorAll(".chips button")) {
  chip.addEventListener("click", () => { $("timer").elements.minutes.value = chip.dataset.minutes; });
}
$("timer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const field = $("timer").elements.minutes;
  if (await tapWemo(event.submitter, "timer",
    { minutes: Number(field.value), on: event.submitter.value === "on" })) field.value = "";
});

// The two weekly forms look alike but save to different places: the Hue Bridge
// or the plug.
function setUpWeekly(id, side, extra) {
  const form = $(id);
  const days = chosenDays[id];
  form.querySelector(".days").append(...DAYS.map((day, i) => {
    const button = makeButton(day, day, () => {
      if (!days.delete(i)) days.add(i);
      button.setAttribute("aria-pressed", String(days.has(i)));
      markForms();
    });
    button.setAttribute("aria-pressed", "false");
    return button;
  }));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (await tapSide(side, event.submitter, "weekly", {
      days: [...days], time: form.elements.time.value, on: event.submitter.value === "on", ...extra(form),
    })) {
      form.elements.time.value = "";    // the days stay, ready for the matching "off"
      markForms();
    }
  });
}
setUpWeekly("weekly", wemo, () => ({}));
setUpWeekly("hue-weekly", hue, (form) => ({
  target: form.elements.target.value, bri: Number(form.elements.bri.value),
}));
$("hue-weekly").addEventListener("input", () => renderHueWeekly(hue.state));

// Return would pick the first button, "turn on", so make people choose one.
for (const id of ["timer", "weekly", "hue-weekly"]) {
  $(id).addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.target.tagName !== "INPUT") return;
    event.preventDefault();
    event.target.blur();
  });
}
for (const id of ["auto", "away"]) {
  $(id).addEventListener("input", () => { edited[id] = true; });
}
document.addEventListener("input", markForms);

async function saveForm(id, button, path, body) {
  if (await tapWemo(button, path, body)) {
    edited[id] = false;
    wemo.render();
  }
}
$("auto").addEventListener("submit", (event) => {
  event.preventDefault();
  saveForm("auto", event.submitter, "auto-off", { minutes: Number($("auto").elements.minutes.value) });
});
$("auto").querySelector(".stop").addEventListener("click", (e) =>
  saveForm("auto", e.currentTarget, "auto-off", { minutes: null }));
function sendAway(button, enabled) {
  const { start, end } = enabled ? { start: $("away").elements.start.value, end: $("away").elements.end.value } :
    wemo.state.away;
  saveForm("away", button, "away", { enabled, start, end });
}
$("away").addEventListener("submit", (event) => {
  event.preventDefault();
  sendAway(event.submitter, true);
});
$("away").querySelector(".stop").addEventListener("click", (e) => sendAway(e.currentTarget, false));

// ---------------------------------------------------------------- tabs

const sides = { hue, wemo };

function openTab(name) {
  for (const id of Object.keys(sides)) {
    $(id).hidden = id !== name;
    $(`tab-${id}`).setAttribute("aria-selected", String(id === name));
  }
  scrollTo(0, 0);
  try { localStorage.setItem("tab", name); } catch { /* private browsing */ }
  sides[name].refresh();
}

let lastTab = null;
try { lastTab = localStorage.getItem("tab"); } catch { /* private browsing */ }
for (const name of Object.keys(sides)) $(`tab-${name}`).addEventListener("click", () => openTab(name));
markForms();
openTab(lastTab in sides ? lastTab : "hue");

const refreshAll = () => { hue.refresh(); wemo.refresh(); };    // only the open tab polls
document.addEventListener("visibilitychange", refreshAll);
window.addEventListener("pageshow", refreshAll);
setInterval(refreshAll, POLL_MS);
setInterval(() => {
  if (!hue.panel.hidden && hue.state && (hue.state.searching || hue.state.bulbs.some((b) => b.fade || b.sleep))) hue.render();
  if (!wemo.panel.hidden && wemo.state && wemo.state.upcoming.length) wemo.render();
}, 1000);
