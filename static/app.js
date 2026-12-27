"use strict";

const $ = (id) => document.getElementById(id);
const sleepButtons = [...document.querySelectorAll("#sleep button")];
const POLL_MS = 4000;

let lamp = null;          // last known state, or null when it can't be read
let receivedAt = 0;       // when that state arrived, for local countdowns
let commands = 0;         // commands started; outdates polls already in flight
let busy = false;         // a button command is running
let dragging = false;
let wantedBri = null;     // newest slider value not sent yet
let sendingBri = false;
let polling = false;
let holdErrorUntil = 0;   // keeps a command's error up long enough to read

async function request(path, body) {
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 15000);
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
    if (e.code && typeof e.code === "string") throw e;
    throw new Error("Can't reach the Mac. Check that it's awake and that this phone is on the home Wi-Fi.");
  } finally {
    clearTimeout(timer);
  }
}

function showState(state, fromPoll = false) {
  lamp = state;
  receivedAt = Date.now();
  if (!state.reachable) {
    showError("The bridge can't reach the lamp. Check that it's switched on at the wall.");
  } else if (!fromPoll || Date.now() >= holdErrorUntil) {
    showError("");
  }
  render();
}

function showError(message) {
  // Only touch the page on a change, so screen readers don't repeat it.
  if ($("error").textContent !== message) $("error").textContent = message;
  $("error").hidden = !message;
}

function secondsLeft(item) {
  return Math.max(0, item.seconds_left - Math.floor((Date.now() - receivedAt) / 1000));
}

function describe() {
  if (!lamp) return "Not connected";
  if (!lamp.reachable) return "Lamp not responding";
  if (lamp.sleep) {
    const left = secondsLeft(lamp.sleep);
    return `Dimming, off in ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
  }
  if (lamp.fade) return `Fading ${lamp.fade.direction}, ${secondsLeft(lamp.fade)} s left`;
  return lamp.on ? "On" : "Off";
}

function setText(el, text) {
  if (el.textContent !== text) el.textContent = text;
}

function render() {
  const blocked = !lamp || busy;
  const on = Boolean(lamp && lamp.on);
  const adjusting = dragging || sendingBri || wantedBri !== null;

  if (lamp) setText($("name"), lamp.name);
  setText($("status"), describe());
  if (lamp && !adjusting) $("bri").value = lamp.bri;
  const bri = Number($("bri").value);
  setText($("level"), lamp ? `${Math.max(1, Math.round(bri / 254 * 100))}%` : "–");

  $("power").setAttribute("aria-pressed", String(on));
  $("power").style.setProperty("--glow", (bri / 254).toFixed(2));
  $("power").disabled = blocked;
  $("bri").disabled = blocked && !dragging;
  $("fade-in").disabled = $("blink").disabled = blocked;
  $("fade-out").disabled = blocked || !on;

  const fadingOut = Boolean(lamp && lamp.fade && lamp.fade.direction === "out");
  for (const button of sleepButtons) {
    button.disabled = blocked || !on || fadingOut;
    button.setAttribute("aria-pressed",
      String(Boolean(lamp && lamp.sleep && lamp.sleep.minutes === Number(button.dataset.minutes))));
  }
  $("cancel").disabled = blocked || !lamp.sleep;
}

async function refresh() {
  if (document.hidden || polling || busy || dragging || sendingBri) return;
  polling = true;
  const started = commands;
  try {
    const state = await request("/api/state");
    if (started === commands) showState(state, true);
  } catch (e) {
    if (started !== commands) return;
    lamp = null;
    showError(e.message);
    render();
  } finally {
    polling = false;
  }
}

async function send(path, body = {}) {
  if (busy) return;
  busy = true;
  commands++;
  render();
  let failure = null;
  try {
    showState(await request(path, body));
  } catch (e) {
    failure = e;
  }
  busy = false;
  render();
  if (failure) commandFailed(failure);
}

function commandFailed(e) {
  showError(e.message);
  holdErrorUntil = Date.now() + 6000;
  refresh();   // part of the command may have worked
}

// Slider: one request at a time, always with the newest value.
async function sendBrightness() {
  if (sendingBri) return;
  sendingBri = true;
  let failure = null;
  try {
    while (wantedBri !== null) {
      const bri = wantedBri;
      wantedBri = null;
      commands++;
      showState(await request("/api/brightness", { bri }));
    }
  } catch (e) {
    wantedBri = null;
    failure = e;
  }
  sendingBri = false;
  render();
  if (failure) commandFailed(failure);
}

$("bri").addEventListener("input", () => {
  dragging = true;
  wantedBri = Number($("bri").value);
  render();
  sendBrightness();
});
// "change" alone isn't enough: it doesn't fire when a drag ends where it began.
for (const type of ["change", "pointerup", "pointercancel", "touchend", "touchcancel"]) {
  $("bri").addEventListener(type, () => {
    dragging = false;
    render();
  });
}

$("power").addEventListener("click", () => send("/api/power", { on: !lamp.on }));
$("fade-in").addEventListener("click", () => send("/api/fade", { direction: "in" }));
$("fade-out").addEventListener("click", () => send("/api/fade", { direction: "out" }));
$("blink").addEventListener("click", () => send("/api/blink"));
$("cancel").addEventListener("click", () => send("/api/sleep/cancel"));
for (const button of sleepButtons) {
  button.addEventListener("click", () =>
    send("/api/sleep", { minutes: Number(button.dataset.minutes) }));
}

document.addEventListener("visibilitychange", refresh);
window.addEventListener("pageshow", refresh);
setInterval(refresh, POLL_MS);
setInterval(() => { if (lamp && (lamp.fade || lamp.sleep)) setText($("status"), describe()); }, 1000);
