"use strict";

const ALL = "all";
const POLL_MS = 4000;
const GROUP_GAP_MS = 1000;    // the bridge handles about one group command a second
const $ = (id) => document.getElementById(id);
const sleepFor = (ms) => new Promise((done) => setTimeout(done, ms));

const cards = new Map();      // target -> Card
let state = null;             // last known state, or null when it can't be read
let receivedAt = 0;           // when that state arrived, for local countdowns
let commands = 0;             // commands started; outdates polls already in flight
let pending = 0;              // commands queued or running
let queue = Promise.resolve();
let polling = false;
let holdErrorUntil = 0;       // keeps a command's error up long enough to read
let dailyEdited = false;      // the schedule form has changes that aren't saved
let searched = false;         // a search for new bulbs was started from this page

// ---------------------------------------------------------------- server

async function request(path, body) {
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 20000);
  try {
    const response = await fetch(path, {
      cache: "no-store",
      signal: abort.signal,
      ...(body && {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }),
    });
    const data = await response.json();
    if (!response.ok) throw Object.assign(new Error(data.error), { code: data.code });
    return data;
  } catch (e) {
    if (typeof e.code === "string") throw e;
    throw new Error("Can't reach the Mac. Check that it's awake and that this phone is on the home Wi-Fi.");
  } finally {
    clearTimeout(timer);
  }
}

// Commands run one at a time, in the order they were tapped.
function send(path, body) {
  commands++;
  pending++;
  queue = queue.then(async () => {
    let failure = null;
    try {
      showState(await request(path, body));
      showError("");
    } catch (e) {
      failure = e;
    }
    pending--;
    if (failure) {
      showError(failure.message);
      holdErrorUntil = Date.now() + 6000;
      refresh();              // part of the command may have worked
    }
    return !failure;
  });
  return queue;
}

async function refresh() {
  const adjusting = [...cards.values()].some((card) => card.adjusting);
  if (document.hidden || polling || pending || adjusting) return;
  polling = true;
  const started = commands;
  try {
    const fresh = await request("/api/state");
    if (started === commands) {
      showState(fresh);
      if (Date.now() >= holdErrorUntil) showError("");
    }
  } catch (e) {
    if (started === commands) {
      state = null;
      showError(e.message);
      render();
    }
  } finally {
    polling = false;
  }
}

// ---------------------------------------------------------------- page

function setText(el, text) {
  // Only touch the page on a change, so screen readers don't repeat it.
  if (el.textContent !== text) el.textContent = text;
}

function showError(message) {
  setText($("error"), message);
  $("error").hidden = !message;
}

function secondsLeft(item) {
  return Math.max(0, item.seconds_left - Math.floor((Date.now() - receivedAt) / 1000));
}

function clock(seconds) {
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

function describe(lamp) {
  if (!lamp.reachable) return "Unreachable. Is it on at the wall?";
  if (lamp.sleep) return `Dimming, off in ${clock(secondsLeft(lamp.sleep))}`;
  if (lamp.fade) return `Fading ${lamp.fade.direction}, ${secondsLeft(lamp.fade)} s left`;
  return lamp.on ? "On" : "Off";
}

class Card {
  constructor(target) {
    this.target = target;
    this.dragging = false;
    this.wanted = null;       // newest slider value not sent yet
    this.sending = false;
    this.el = $("card").content.firstElementChild.cloneNode(true);
    this.q = (selector) => this.el.querySelector(selector);

    const group = target === ALL;
    this.q(".onoff").hidden = !group;
    this.q(".power").hidden = this.q(".blink").hidden = this.q(".edit").hidden = group;

    this.tap(".power", "/api/power", () => ({ on: !this.lamps()[0].on }));
    this.tap(".on", "/api/power", () => ({ on: true }));
    this.tap(".off", "/api/power", () => ({ on: false }));
    this.tap(".fade-in", "/api/fade", () => ({ direction: "in" }));
    this.tap(".fade-out", "/api/fade", () => ({ direction: "out" }));
    this.tap(".blink", "/api/blink", () => ({}));
    this.tap(".cancel", "/api/sleep/cancel", () => ({}));
    for (const minutes of [10, 20, 30]) {
      this.tap(`[data-minutes="${minutes}"]`, "/api/sleep", () => ({ minutes }));
    }

    const form = this.q(".rename");
    const input = this.q(".rename input");
    this.q(".edit").addEventListener("click", () => {
      form.hidden = !form.hidden;
      if (form.hidden || !state) return;
      input.value = this.lamps()[0].name;
      input.focus();
    });
    this.q(".cancel-name").addEventListener("click", () => { form.hidden = true; });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const name = input.value.trim();
      input.blur();
      if (new TextEncoder().encode(name).length > 32) {
        showError("That name is too long for the bridge. Try a shorter one.");
        holdErrorUntil = Date.now() + 6000;
      } else if (name && await send("/api/rename", { target: this.target, name })) {
        form.hidden = true;
      }
    });

    const slider = this.q(".bri");
    slider.addEventListener("input", () => {
      this.dragging = true;
      this.wanted = Number(slider.value);
      this.render();
      this.sendBrightness();
    });
    // "change" alone isn't enough: it doesn't fire when a drag ends where it began.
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

  lamps() {
    if (!state) return [];
    return this.target === ALL ? state.lamps : state.lamps.filter((l) => l.id === this.target);
  }

  tap(selector, path, body) {
    const button = this.q(selector);
    button.addEventListener("click", async () => {
      // A slider value still waiting must not undo this command afterwards.
      for (const card of cards.values()) {
        if (card === this || card.target === ALL || this.target === ALL) card.wanted = null;
      }
      button.inert = true;    // ignore a double tap until the answer is in
      await send(path, { target: this.target, ...body() });
      button.inert = false;
    });
  }

  // One request at a time, always with the newest value.
  async sendBrightness() {
    if (this.sending) return;
    this.sending = true;
    while (this.wanted !== null) {
      const bri = this.wanted;
      this.wanted = null;
      const started = Date.now();
      if (!await send("/api/brightness", { target: this.target, bri })) this.wanted = null;
      if (this.target === ALL) await sleepFor(GROUP_GAP_MS - (Date.now() - started));
    }
    this.sending = false;
    this.render();
  }

  render() {
    const lamps = this.lamps();
    const lit = lamps.filter((l) => l.on);
    const sleeping = lamps.some((l) => l.sleep);
    const slider = this.q(".bri");

    for (const control of this.el.querySelectorAll("button, input")) {
      control.disabled = !lamps.length;
    }
    if (!lamps.length) {
      setText(this.q(".status"), "Not connected");
      return;
    }

    const name = this.target === ALL ? (lamps.length === 2 ? "Both" : "All") : lamps[0].name;
    setText(this.q(".name"), name);
    slider.setAttribute("aria-label", `${name} brightness`);
    this.q(".power").setAttribute("aria-label", `${name} power`);
    this.q(".edit").setAttribute("aria-label", `Rename ${name}`);
    this.el.setAttribute("aria-label", name);

    if (this.target === ALL) {
      setText(this.q(".status"), lit.length === lamps.length ? "On" :
        lit.length ? `${lit.length} of ${lamps.length} on` : "Off");
    } else {
      setText(this.q(".status"), describe(lamps[0]));
      this.el.classList.toggle("unreachable", !lamps[0].reachable);
    }

    if (!this.adjusting) {
      const shown = lit.length ? lit : lamps;
      slider.value = Math.round(shown.reduce((sum, l) => sum + l.bri, 0) / shown.length);
    }
    const bri = Number(slider.value);
    setText(this.q(".level"), percent(bri));
    this.q(".level").classList.toggle("covered", bri > 127);
    this.el.classList.toggle("dark", !lit.length && !this.adjusting);

    this.q(".power").setAttribute("aria-pressed", String(lit.length > 0));
    this.q(".on").classList.toggle("lit", lit.length === lamps.length);
    this.q(".fade-out").disabled = !lit.length;
    const canSleep = lit.some((l) => l.reachable && !(l.fade && l.fade.direction === "out"));
    for (const button of this.el.querySelectorAll("[data-minutes]")) button.disabled = !canSleep;
    this.q(".sleep").hidden = sleeping;
    this.q(".cancel").hidden = !sleeping;
  }
}

function showState(fresh) {
  state = fresh;
  receivedAt = Date.now();

  const targets = fresh.lamps.map((l) => l.id);
  if (targets.length > 1) targets.unshift(ALL);
  if (targets.join() !== [...cards.keys()].join()) {
    const old = new Map(cards);
    cards.clear();
    for (const target of targets) cards.set(target, old.get(target) || new Card(target));
    $("cards").replaceChildren(...[...cards.values()].map((card) => card.el));
  }
  render();
}

function render() {
  $("loading").hidden = Boolean(state) || cards.size > 0 || !$("error").hidden;
  for (const card of cards.values()) card.render();

  renderDaily();

  $("pair").hidden = !state || state.lamps.length > 1;
  if (!$("pair").hidden) {
    const left = state.search ? secondsLeft(state.search) : 0;
    $("search").disabled = left > 0;
    setText($("search-result"),
      left ? `Searching, ${left} s left. The bulb appears here by itself.` :
      searched ? "No new bulb found. Move it closer to the bridge, or enter its serial number and search again." : "");
  }
}

// ---------------------------------------------------------------- daily schedule

function percent(bri) {
  return `${Math.max(1, Math.round(bri / 254 * 100))}%`;
}

function showTime(value) {
  if (!value) return "(no time)";
  const [hours, minutes] = value.split(":");
  return new Date(2000, 0, 1, hours, minutes)
    .toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

function renderDaily() {
  $("daily").hidden = !cards.size;
  for (const control of $("daily").elements) control.disabled = !state;
  if (!state || !cards.size) return;

  const { daily, clock, lamps } = state;
  const options = lamps.map((l) => [l.id, l.name]);
  if (lamps.length > 1) options.unshift([ALL, lamps.length === 2 ? "Both" : "All"]);
  if (JSON.stringify(options) !== $("daily-target").dataset.options) {
    const chosen = $("daily-target").value;
    $("daily-target").replaceChildren(...options.map(([id, name]) => new Option(name, id)));
    $("daily-target").dataset.options = JSON.stringify(options);
    if (options.some(([id]) => id === chosen)) $("daily-target").value = chosen;
  }

  if (daily && !dailyEdited) {
    $("daily-on").value = daily.on || "";
    $("daily-off").value = daily.off || "";
    $("daily-bri").value = daily.bri;
    if (options.some(([id]) => id === daily.target)) $("daily-target").value = daily.target;
  }
  const bri = Number($("daily-bri").value);
  setText($("daily-level"), percent(bri));
  $("daily-level").classList.toggle("covered", bri > 127);

  const running = Boolean(daily && daily.enabled);
  setText($("daily-status"), (running ?
    `On at ${showTime(daily.on)}, off at ${showTime(daily.off)}` : "Schedule is off") +
    (dailyEdited ? ". Changes not saved" : ""));
  setText($("daily-save"), running ? "Save changes" : "Start schedule");
  $("daily-save").disabled = running && !dailyEdited;
  $("daily-stop").disabled = !running;

  $("clock").hidden = !clock;
  if (clock) {
    const zone = clock.problem === "zone";
    setText($("clock-text"), zone ?
      `The bridge is set to a different time zone than the Mac${clock.zone ? ` (${clock.zone})` : ""}, so the schedule would run at the wrong time.` :
      "The bridge's clock is wrong, so the schedule would run at the wrong time. It sets itself from the internet through your router.");
    $("fix-zone").hidden = !zone || !clock.zone;
  }
}

for (const id of ["daily-on", "daily-off", "daily-target", "daily-bri"]) {
  $(id).addEventListener("input", () => {
    dailyEdited = true;
    renderDaily();
  });
}
$("daily").addEventListener("submit", async (event) => {
  event.preventDefault();
  const saved = await send("/api/daily", {
    target: $("daily-target").value,
    on: $("daily-on").value,
    off: $("daily-off").value,
    bri: Number($("daily-bri").value),
  });
  if (saved) dailyEdited = false;
  render();
});
$("daily-stop").addEventListener("click", async () => {
  if (await send("/api/daily/stop", {})) dailyEdited = false;
  render();
});
$("fix-zone").addEventListener("click", () => send("/api/time-zone", {}));

// ---------------------------------------------------------------- pairing

$("pair").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("serial").blur();
  $("search").disabled = true;
  if (await send("/api/search", { serial: $("serial").value.trim() || null })) searched = true;
  render();
});

document.addEventListener("visibilitychange", refresh);
window.addEventListener("pageshow", refresh);
setInterval(refresh, POLL_MS);
setInterval(() => {
  if (state && (state.search || state.lamps.some((l) => l.fade || l.sleep))) render();
}, 1000);
