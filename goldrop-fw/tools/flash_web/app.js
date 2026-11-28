"use strict";
const token = location.hash.slice(1);
history.replaceState(null, "", "/");
const $ = (id) => document.getElementById(id);
let busy = false, started = 0, completed = false, starting = false, polling = false;
let followLogs = true;

function logHasSelection() {
  const selection = window.getSelection();
  return selection && !selection.isCollapsed &&
    ($("logs").contains(selection.anchorNode) || $("logs").contains(selection.focusNode));
}

function logToEnd() {
  followLogs = true;
  $("logs").scrollTop = $("logs").scrollHeight;
}

function resumeLogs() {
  if (logHasSelection()) window.getSelection().removeAllRanges();
  logToEnd();
}

function renderLogs(lines) {
  const log = $("logs"), text = lines.join("\n");
  // Replacing text on every poll clears the browser's text selection.
  if (log.textContent === text || logHasSelection()) return;
  log.textContent = text;
  if (followLogs) logToEnd();
}

async function copyLogs() {
  try {
    await navigator.clipboard.writeText($("logs").textContent);
    $("copy-status").textContent = "Skopiowano log.";
  } catch {
    $("copy-status").textContent = "Zaznacz tekst w logu i użyj Ctrl+C, aby go skopiować.";
  }
}

async function api(path, body) {
  const response = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: {"X-Goldrop-Token": token, "Content-Type": "application/json"},
    ...(body === undefined ? {} : {body: JSON.stringify(body)})
  });
  if (!response.ok) {
    const data = await response.json();
    throw new Error(data.error || "Brak dostępu. Otwórz pełny adres wypisany przez aplikację w terminalu.");
  }
  return response.json();
}

async function refresh() {
  try {
    const previous = $("port").value;
    const ports = await api("/api/ports");
    $("port").replaceChildren();
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "Wybierz płytkę USB";
    $("port").append(placeholder);
    for (const item of ports) {
      const option = document.createElement("option");
      option.value = item.port;
      option.textContent = item.label + (item.serial ? ` · ${item.serial}` : "");
      $("port").append(option);
    }
    if (ports.some((item) => item.port === previous)) $("port").value = previous;
    else {
      const recommended = ports.filter((item) => item.recommended);
      if (recommended.length === 1) $("port").value = recommended[0].port;
    }
    if (!ports.length) $("error").textContent = "Nie wykryto portu USB. Podłącz płytkę przewodem z transmisją danych.";
    else $("error").textContent = "";
  } catch (error) { $("error").textContent = error.message; }
}

async function run(checkOnly) {
  if (busy || !$("setup").reportValidity()) return;
  busy = true;
  started = Date.now();
  completed = false;
  starting = true;
  $("inputs").disabled = true;
  $("error").textContent = "";
  $("result").replaceChildren();
  $("next").hidden = true;
  resumeLogs();
  $("copy-status").textContent = "";
  try { await api(checkOnly ? "/api/check" : "/api/start", formDataFromDisabled()); }
  catch (error) {
    busy = false;
    $("inputs").disabled = false;
    $("error").textContent = error.message;
  }
  finally { starting = false; }
}

// Disabled controls are omitted by FormData, so read the fixed list explicitly.
function formDataFromDisabled() {
  const data = {};
  for (const id of ["port", "ssid", "password", "host", "management_url", "ota_url", "ssh_host", "name"]) data[id] = $(id).value;
  data.tcp_port = Number($("tcp_port").value);
  data.external_sensor = $("external_sensor").checked;
  data.flash = $("flash").checked;
  return data;
}

function showResult(result) {
  const values = [
    ["MAC", result.mac], ["Firmware", result.firmware], ["Nazwa", result.name || "—"],
    ["Temperatura wewnętrzna", result.temperature_sht_c + " °C"],
    ["Wilgotność", result.humidity_rh + " %"],
    ["Czujnik zewnętrzny", result.external_sensor + (result.temperature_ds18_c === null ? "" : ` · ${result.temperature_ds18_c} °C`)],
    ["Zarządzanie", result.management], ["OTA", result.ota], ["Bufor / czas", "Flash / UTC — OK"]
  ];
  $("result").replaceChildren();
  for (const [label, value] of values) {
    const dt = document.createElement("dt"), dd = document.createElement("dd");
    dt.textContent = label; dd.textContent = value;
    $("result").append(dt, dd);
  }
}

async function poll() {
  if (polling) return;
  polling = true;
  try {
    const state = await api("/api/status");
    if (starting) return;
    busy = state.running;
    $("inputs").disabled = busy;
    $("stage").textContent = state.stage;
    renderLogs(state.logs);
    $("badge").textContent = state.running ? "W TRAKCIE" : state.error ? "SPRAWDŹ" : state.result ? "GOTOWE" : "OCZEKIWANIE";
    $("badge").className = "badge" + (state.error ? " failed" : state.result ? " success" : "");
    if (state.error) $("error").textContent = state.error;
    else if (state.running || state.result) $("error").textContent = "";
    if (started) $("elapsed").textContent = `Czas: ${Math.floor((Date.now() - started) / 1000)} s`;
    if (!state.running && state.result && !completed) {
      completed = true;
      showResult(state.result);
      $("name").value = "";
      $("next").hidden = false;
    }
    if (!state.running) started = 0;
  } catch (error) { $("error").textContent = error.message; }
  finally { polling = false; }
}

$("setup").addEventListener("submit", (event) => { event.preventDefault(); run(false); });
$("check").addEventListener("click", () => run(true));
$("refresh").addEventListener("click", refresh);
$("logs").addEventListener("scroll", () => {
  const log = $("logs");
  followLogs = log.scrollHeight - log.scrollTop - log.clientHeight <= 24;
});
$("log-panel").addEventListener("toggle", () => {
  if ($("log-panel").open && followLogs) logToEnd();
});
$("copy-logs").addEventListener("click", copyLogs);
$("follow-logs").addEventListener("click", resumeLogs);
refresh();
poll();
setInterval(poll, 1000);
