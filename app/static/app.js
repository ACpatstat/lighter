const state = {
  themes: [],
  current: null,
  sliderTimer: null,
  isDraggingSlider: false,
};

const $ = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = await res.json();
  const method = String(options.method || "GET").toUpperCase();
  if (method !== "GET" && /^\/api\/(scenes\/custom|presets|scenes\/.+\/duplicate)/.test(path) && !/\/apply$/.test(path)) {
    if (typeof v32ScheduleRefresh === "function" && document.getElementById("historyUndoBtn")) v32ScheduleRefresh();
  }
  return data;
}

function deviceIcon(type) {
  const t = (type || "").toLowerCase();
  if (t.includes("keyboard")) return "⌨️";
  if (t.includes("mouse")) return "🖱️";
  if (t.includes("headset")) return "🎧";
  if (t.includes("motherboard")) return "🧩";
  if (t.includes("gpu")) return "🎮";
  if (t.includes("dram")) return "⚡";
  if (t.includes("cooler") || t.includes("ledstrip")) return "🌀";
  return "💡";
}

function renderThemes() {
  const grid = $("themeGrid");
  grid.innerHTML = "";
  const activeId = state.current?.theme_id;
  const usingCustom = state.current?.use_custom_colors;

  for (const t of state.themes) {
    const btn = document.createElement("button");
    btn.className = "theme-card" + (!usingCustom && activeId === t.id ? " active" : "");
    const grad = t.colors.length > 1
      ? `linear-gradient(90deg, ${t.colors.join(", ")})`
      : t.colors[0];
    btn.innerHTML = `
      <div class="theme-swatch" style="background: ${grad}"></div>
      <div class="theme-name">${t.name}</div>
      <div class="theme-sub">${t.subtitle}</div>
    `;
    btn.addEventListener("click", () => {
      updateMode({ mode: "theme", theme_id: t.id, use_custom_colors: false });
    });
    grid.appendChild(btn);
  }
}

function renderDevices(devices, openrgb) {
  const list = $("deviceList");
  if (!devices || devices.length === 0) {
    const msg = openrgb?.connected
      ? "OpenRGB is connected, but 0 RGB devices were detected yet. Try Rescan or reboot once after removing vendor RGB apps."
      : "Running in Preview Mode (OpenRGB server not connected yet). Click the status pill or Rescan to launch OpenRGB.";
    list.innerHTML = `<div class="empty-state">${msg}</div>`;
    return;
  }

  list.innerHTML = "";
  for (const d of devices) {
    const row = document.createElement("div");
    row.className = "device-chip" + (d.enabled ? "" : " disabled");
    row.innerHTML = `
      <div class="device-info">
        <div class="device-name">${deviceIcon(d.type)} ${d.name}</div>
        <div class="device-meta">${d.type} · ${d.led_count} LEDs</div>
      </div>
      <span class="toggle-pill">${d.enabled ? "SYNCED" : "OFF"}</span>
    `;
    row.addEventListener("click", async () => {
      try {
        await api(`/api/devices/${d.id}/toggle`, {
          method: "POST",
          body: JSON.stringify({ enabled: !d.enabled }),
        });
        pollState();
      } catch (e) {
        console.error(e);
      }
    });
    list.appendChild(row);
  }
}

function renderAlerts(alerts) {
  const log = $("alertLog");
  if (!alerts || alerts.length === 0) {
    log.innerHTML = `<div class="empty-state">No alerts yet. External apps like SysWatch v2 can flash your lights anytime.</div>`;
    return;
  }
  log.innerHTML = "";
  for (const a of alerts.slice(0, 10)) {
    const item = document.createElement("div");
    item.className = `alert-item ${a.level}`;
    item.innerHTML = `
      <span><strong>${a.level.toUpperCase()}</strong>: ${a.message}</span>
      <span class="alert-time">${a.timestamp}</span>
    `;
    log.appendChild(item);
  }
}

function renderState(s) {
  state.current = s;
  try { renderLooksActive(); } catch (e) { /* looks not loaded yet */ }

  // Live preview LED bar
  const colors = s.preview_colors && s.preview_colors.length ? s.preview_colors : ["#FF2A85", "#00F0FF"];
  const grad = `linear-gradient(90deg, ${colors.join(", ")})`;
  $("ledBar").style.background = grad;
  $("ledBar").style.boxShadow = `0 0 28px ${colors[0]}55`;
  $("brandMark").style.background = `linear-gradient(135deg, ${colors[0]}, ${colors[colors.length - 1]})`;

  // Active mode badge & summary
  const modeLabels = {
    theme: "THEMES",
    ambient: "AMBIENT SYNC",
    pc_status: "LIVE PC STATUS",
    audio: "AUDIO REACTIVE",
  };
  $("activeModeBadge").textContent = s.alert_active ? "ALERT FLASH" : (modeLabels[s.mode] || s.mode.toUpperCase());

  if (s.mode === "theme") {
    const themeObj = state.themes.find((t) => t.id === s.theme_id);
    const label = s.use_custom_colors ? "Custom 2-Color" : (themeObj?.name || s.theme_id);
    $("activeSummary").textContent = `${label} · ${s.style.charAt(0).toUpperCase() + s.style.slice(1)}`;
  } else if (s.mode === "ambient") {
    $("activeSummary").textContent = "Matching primary display live";
  } else if (s.mode === "pc_status") {
    $("activeSummary").textContent = `Thermal status: ${s.telemetry?.status_label || "Cool"}`;
  } else {
    $("activeSummary").textContent = `${s.audio?.message || "WASAPI Audio Reactive"} - ${Math.round((s.audio?.energy || 0) * 100)}%`;
  }

  // Alert banner
  const banner = $("alertBanner");
  if (s.alert_active) {
    banner.classList.remove("hidden");
    $("alertBannerText").textContent = `⚡ ${(s.alert_level || "info").toUpperCase()}: ${s.alert_message || ""}`;
    $("alertBannerTimer").textContent = `${s.alert_remaining_s}s left`;
  } else {
    banner.classList.add("hidden");
  }

  // Mode cards
  document.querySelectorAll(".mode-card").forEach((el) => {
    el.classList.toggle("active", el.dataset.mode === s.mode);
  });

  // Style chips
  document.querySelectorAll("#stylePills .chip").forEach((el) => {
    el.classList.toggle("active", el.dataset.style === s.style);
  });

  // Ambient & Audio panels
  $("ambientControls").classList.toggle("hidden", s.mode !== "ambient");
  $("audioMeterWrap").classList.toggle("hidden", s.mode !== "audio");
  if (s.mode === "audio") {
    renderAudioPanel(s);
  } else {
    $("audioStatusHint").textContent = "";
  }

  // Sliders (don't fight the user while dragging)
  if (!state.isDraggingSlider) {
    $("brightnessSlider").value = s.brightness;
    $("brightnessVal").textContent = `${s.brightness}%`;
    $("speedSlider").value = s.speed;
    $("speedVal").textContent = `${Number(s.speed).toFixed(1)}x`;
    $("smoothingSlider").value = s.ambient_smoothing;
    $("smoothingVal").textContent = `${Math.round(s.ambient_smoothing * 100)}%`;
    $("saturationSlider").value = s.ambient_saturation;
    $("saturationVal").textContent = `${Number(s.ambient_saturation).toFixed(2)}x`;
    if ($("audioSensitivitySlider")) {
      const sens = Number(s.audio_sensitivity ?? s.audio?.sensitivity ?? 1.5);
      $("audioSensitivitySlider").value = sens;
      $("audioSensitivityVal").textContent = `${sens.toFixed(2)}x`;
    }
  }

  // Custom colors
  if (s.custom_colors && s.custom_colors.length >= 2) {
    if (document.activeElement !== $("color1")) $("color1").value = s.custom_colors[0];
    if (document.activeElement !== $("color2")) $("color2").value = s.custom_colors[1];
    $("color1Hex").textContent = s.custom_colors[0].toUpperCase();
    $("color2Hex").textContent = s.custom_colors[1].toUpperCase();
  }

  // Telemetry pills
  const tel = s.telemetry || {};
  $("cpuPill").innerHTML = `CPU <strong>${tel.cpu_pct ?? "--"}%</strong>`;
  if (tel.gpu_available && tel.gpu_temp_c != null) {
    $("gpuPill").innerHTML = `GPU <strong>${Math.round(tel.gpu_temp_c)}°C · ${Math.round(tel.gpu_util_pct ?? 0)}%</strong>`;
  } else {
    $("gpuPill").innerHTML = `RAM <strong>${tel.ram_pct ?? "--"}%</strong>`;
  }

  // OpenRGB status pill
  const orgb = s.openrgb || {};
  const dot = $("openrgbDot");
  if (orgb.connected && orgb.device_count > 0) {
    dot.className = "dot ok";
    $("openrgbText").textContent = `OpenRGB · ${orgb.device_count} synced`;
  } else if (orgb.connected) {
    dot.className = "dot warn";
    $("openrgbText").textContent = "OpenRGB · 0 devices";
  } else {
    dot.className = "dot warn";
    $("openrgbText").textContent = "Preview Mode";
  }

  renderThemes();
  renderDevices(s.devices, orgb);
  renderAlerts(s.alerts);
}

async function updateMode(payload) {
  try {
    const next = await api("/api/mode", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    renderState(next);
  } catch (e) {
    console.error("Failed to update mode:", e);
  }
}

function scheduleSliderUpdate(payload) {
  clearTimeout(state.sliderTimer);
  state.sliderTimer = setTimeout(() => updateMode(payload), 60);
}

async function pollState() {
  try {
    const s = await api("/api/state");
    renderState(s);
  } catch (e) {
    console.error("Poll error:", e);
  }
}

function bindEvents() {
  document.querySelectorAll(".mode-card").forEach((el) => {
    el.addEventListener("click", () => updateMode({ mode: el.dataset.mode }));
  });

  document.querySelectorAll("#stylePills .chip").forEach((el) => {
    el.addEventListener("click", () => updateMode({ mode: "theme", style: el.dataset.style }));
  });

  $("color1").addEventListener("input", (e) => {
    $("color1Hex").textContent = e.target.value.toUpperCase();
  });
  $("color2").addEventListener("input", (e) => {
    $("color2Hex").textContent = e.target.value.toUpperCase();
  });
  $("applyCustomBtn").addEventListener("click", () => {
    updateMode({
      mode: "theme",
      color1: $("color1").value,
      color2: $("color2").value,
      use_custom_colors: true,
    });
  });

  const bindRange = (id, labelId, fmt, key, parse) => {
    const el = $(id);
    el.addEventListener("pointerdown", () => { state.isDraggingSlider = true; });
    el.addEventListener("pointerup", () => { state.isDraggingSlider = false; });
    el.addEventListener("change", () => { state.isDraggingSlider = false; });
    el.addEventListener("input", (e) => {
      const val = parse(e.target.value);
      $(labelId).textContent = fmt(val);
      scheduleSliderUpdate({ [key]: val });
    });
  };

  bindRange("brightnessSlider", "brightnessVal", (v) => `${v}%`, "brightness", (v) => parseInt(v, 10));
  bindRange("speedSlider", "speedVal", (v) => `${v.toFixed(1)}x`, "speed", parseFloat);
  bindRange("smoothingSlider", "smoothingVal", (v) => `${Math.round(v * 100)}%`, "ambient_smoothing", parseFloat);
  bindRange("saturationSlider", "saturationVal", (v) => `${v.toFixed(2)}x`, "ambient_saturation", parseFloat);

  const rescan = async () => {
    $("rescanBtn").textContent = "Scanning...";
    try {
      await api("/api/devices/rescan", { method: "POST" });
      await pollState();
    } finally {
      $("rescanBtn").textContent = "↻ Rescan";
    }
  };
  $("rescanBtn").addEventListener("click", rescan);
  $("openrgbPill").addEventListener("click", rescan);

  $("testAlertBtn").addEventListener("click", async () => {
    await api("/api/alert", {
      method: "POST",
      body: JSON.stringify({ level: "critical", message: "Test alert flash from Lighter UI", duration: 5 }),
    });
    pollState();
  });

  document.querySelectorAll("[data-alert]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const level = btn.dataset.alert;
      await api("/api/alert", {
        method: "POST",
        body: JSON.stringify({ level, message: `Manual ${level} test alert`, duration: 4 }),
      });
      pollState();
    });
  });
}

async function init() {
  bindEvents();
  try {
    const res = await api("/api/themes");
    state.themes = res.themes || [];
  } catch (e) {
    console.error("Could not load themes:", e);
  }
  await pollState();
  setInterval(pollState, 350);
}

init();

async function loadHotkeys() {
  const tag = $("hotkeysStatus");
  if (!tag) return;
  try {
    const hk = await api("/api/hotkeys");
    tag.textContent = !hk.supported
      ? "Windows only"
      : `${hk.registered_count}/${hk.total} active`;
    for (const k of hk.hotkeys || []) {
      const li = document.querySelector(`.hotkey-list li[data-combo="${k.combo}"]`);
      if (!li) continue;
      li.classList.toggle("ok", !!k.registered);
      li.classList.toggle("fail", hk.supported && !k.registered);
      li.title = k.registered ? "Registered" : (k.error || "Not registered");
    }
  } catch (e) {
    tag.textContent = "Unavailable";
  }
}
setTimeout(loadHotkeys, 1500);
setInterval(loadHotkeys, 15000);

// ---------------------------------------------------------------- Audio Reactive panel
function cleanAudioName(name) {
  return (name || "").replace(" [Loopback]", "");
}

function renderAudioPanel(s) {
  const a = s.audio || {};
  const pct = Math.round((a.energy || 0) * 100);
  $("audioEnergyVal").textContent = `${pct}%`;
  $("audioMeterFill").style.width = `${pct}%`;
  $("audioMeterFill").classList.toggle("hot", pct >= 80);
  $("audioBassFill").style.width = `${Math.round((a.bass || 0) * 100)}%`;
  $("audioMidFill").style.width = `${Math.round((a.mid || 0) * 100)}%`;
  $("audioHighFill").style.width = `${Math.round((a.high || 0) * 100)}%`;
  const beat = a.beat || 0;
  const dot = $("audioBeatDot");
  dot.style.opacity = String(0.2 + 0.8 * beat);
  dot.style.transform = `scale(${1 + 0.6 * beat})`;
  $("audioDeviceName").textContent = cleanAudioName(a.device) || (a.available ? "Detecting..." : "Audio capture unavailable");
  const reason = a.device_reason || "";
  $("audioDeviceReason").textContent = reason && !reason.startsWith("Windows default") && reason !== "selected" ? `(${reason})` : "";
  $("audioStatusHint").textContent = a.message || "";
  const sel = $("audioDeviceSelect");
  const want = String(s.audio_device ?? a.selection ?? "auto");
  if (document.activeElement !== sel && sel.value !== want && [...sel.options].some((o) => o.value === want)) {
    sel.value = want;
  }
}

async function loadAudioDevices() {
  const sel = $("audioDeviceSelect");
  if (!sel) return;
  try {
    const res = await api("/api/audio/devices");
    const current = String(state.current?.audio_device ?? res.selection ?? "auto");
    const opts = [`<option value="auto">Auto (Windows Default${res.default_name ? ": " + cleanAudioName(res.default_name) : ""})</option>`];
    for (const d of res.devices || []) {
      opts.push(`<option value="${d.index}">${cleanAudioName(d.name)}${d.is_default ? " (default)" : ""}</option>`);
    }
    const html = opts.join("");
    if (sel.dataset.html !== html && document.activeElement !== sel) {
      sel.innerHTML = html;
      sel.dataset.html = html;
    }
    if (document.activeElement !== sel && [...sel.options].some((o) => o.value === current)) sel.value = current;
  } catch (e) {
    console.error("Audio device list unavailable:", e);
  }
}

function bindAudioControls() {
  const sel = $("audioDeviceSelect");
  if (sel) {
    sel.addEventListener("change", () => updateMode({ audio_device: sel.value }));
  }
  const slider = $("audioSensitivitySlider");
  if (slider) {
    slider.addEventListener("pointerdown", () => { state.isDraggingSlider = true; });
    slider.addEventListener("pointerup", () => { state.isDraggingSlider = false; });
    slider.addEventListener("change", () => { state.isDraggingSlider = false; });
    slider.addEventListener("input", (e) => {
      const v = parseFloat(e.target.value);
      $("audioSensitivityVal").textContent = `${v.toFixed(2)}x`;
      scheduleSliderUpdate({ audio_sensitivity: v });
    });
  }
  document.querySelectorAll('.mode-card[data-mode="audio"]').forEach((el) => {
    el.addEventListener("click", loadAudioDevices);
  });
  loadAudioDevices();
  setInterval(loadAudioDevices, 10000);
}
bindAudioControls();

// ==================================================================== Lighter v2
function escHtml(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function renderV2State(s) {
  const spatial = $("ambientSpatialToggle");
  if (spatial && document.activeElement !== spatial) spatial.checked = s.ambient_spatial !== false;
  const mon = $("ambientMonitorSelect");
  if (mon && document.activeElement !== mon) mon.value = String(s.ambient_monitor ?? 0);
  if (!state.isDraggingSlider && $("ambientVibrancySlider")) {
    const v = Number(s.ambient_vibrancy ?? 1.5);
    $("ambientVibrancySlider").value = v;
    $("ambientVibrancyVal").textContent = v.toFixed(2) + "x";
  }
  const zones = s.ambient_zones || {};
  document.querySelectorAll("#ambientZones span").forEach((el) => {
    const c = zones[el.dataset.zone];
    el.style.background = c || "rgba(255,255,255,0.08)";
    el.title = el.dataset.zone + (c ? ": " + c : "");
  });
  document.querySelectorAll("#audioSplitPills .chip").forEach((el) => {
    el.classList.toggle("active", (el.dataset.split === "true") === (s.audio_band_split !== false));
  });
}

const _renderStateV1 = renderState;
renderState = function (s) {
  _renderStateV1(s);
  try { renderV2State(s); } catch (e) { console.error(e); }
};

async function loadMonitors() {
  const sel = $("ambientMonitorSelect");
  if (!sel) return;
  try {
    const res = await api("/api/monitors");
    const opts = (res.monitors || []).map((m) => '<option value="' + m.index + '">' + escHtml(m.index === 0 ? "All / Primary monitor" : m.label) + "</option>");
    if (opts.length) sel.innerHTML = opts.join("");
    sel.value = String(state.current?.ambient_monitor ?? 0);
  } catch (e) { console.error("Monitor list unavailable", e); }
}

// ---- presets (v2.3: Your Saved Looks)
const LOOKS_EMPTY = 'No saved looks yet. Set up your lights the way you like, type a name, and click Save Current Look.';
let savedLooks = [];

function lookMatches(p, s) {
  if (!p || !s || p.mode !== s.mode) return false;
  const close = (a, b) => Math.abs(Number(a) - Number(b)) <= 0.011;
  const up = (c) => String(c || "").toUpperCase();
  if (p.brightness != null && Number(p.brightness) !== Number(s.brightness)) return false;
  if (p.mode === "theme") {
    if (!!p.use_custom_colors !== !!s.use_custom_colors) return false;
    if (p.use_custom_colors) {
      const a = (p.custom_colors || []).slice(0, 2).map(up), b = (s.custom_colors || []).slice(0, 2).map(up);
      if (a.join(",") !== b.join(",")) return false;
    } else if (p.theme_id && p.theme_id !== s.theme_id) return false;
    if (p.style && p.style !== s.style) return false;
  }
  if (p.speed != null && !close(p.speed, s.speed)) return false;
  return true;
}

function renderLooksActive() {
  const s = state.current;
  if (!s) return;
  let activeName = null;
  for (const p of savedLooks) { if (lookMatches(p, s)) { activeName = p.name; break; } }
  document.querySelectorAll("#presetChips .look-chip").forEach((chip) => {
    const on = chip.dataset.name === activeName;
    chip.classList.toggle("active", on);
    const tag = chip.querySelector(".look-active-tag");
    if (tag) tag.hidden = !on;
  });
}

async function loadPresets() {
  const wrap = $("presetChips");
  if (!wrap) return;
  try {
    const res = await api("/api/presets");
    const list = res.presets || [];
    savedLooks = list;
    v22.savedPresets = list;
    try { refreshScheduleDropdowns(); } catch (e) { console.error(e); }
    if ($("presetCount")) $("presetCount").textContent = String(list.length);
    if (!list.length) {
      wrap.innerHTML = '<div class="empty-state">' + LOOKS_EMPTY + '</div>';
      return;
    }
    wrap.innerHTML = "";
    for (const p of list) {
      const chip = document.createElement("span");
      chip.className = "preset-chip look-chip";
      chip.dataset.name = p.name;
      const sub = p.subtitle || (p.mode === "theme" ? (p.theme_id || "") + " / " + (p.style || "") : p.mode);
      const sw = (p.swatches && p.swatches.length ? p.swatches : ["#94A3B8", "#475569"]).slice(0, 2);
      chip.innerHTML =
        '<button class="preset-apply" title="Apply ' + escHtml(p.name) + '" aria-label="Apply saved look ' + escHtml(p.name) + '">' +
        '<span class="look-swatch" aria-hidden="true"><i style="background:' + escHtml(sw[0]) + '"></i><i style="background:' + escHtml(sw[1] || sw[0]) + '"></i></span>' +
        '<span class="look-text"><span class="look-name">' + escHtml(p.name) + ' <em class="look-active-tag" hidden>ACTIVE</em></span>' +
        '<span class="look-sub">' + escHtml(sub) + '</span></span></button>' +
        '<button class="look-star' + (p.favorite ? ' starred' : '') + '" title="' + (p.favorite ? 'Starred as your favorite. Click to go back to the default Christmas Eve favorite.' : 'Star this look as your favorite') + '" aria-label="' + (p.favorite ? 'Unstar favorite look ' : 'Star as favorite look ') + escHtml(p.name) + '" aria-pressed="' + (p.favorite ? 'true' : 'false') + '">' + (p.favorite ? '&#9733;' : '&#9734;') + '</button>' +
        '<button class="preset-del" title="Delete this look" aria-label="Delete saved look ' + escHtml(p.name) + '">&times;</button>';
      chip.classList.toggle("favorite", !!p.favorite);
      chip.querySelector(".preset-apply").addEventListener("click", async () => {
        try {
          await api("/api/presets/" + encodeURIComponent(p.name) + "/apply", { method: "POST" });
          await pollState();
          renderLooksActive();
        } catch (e) { console.error("Apply look failed", e); }
      });
      chip.querySelector(".look-star").addEventListener("click", async (ev) => {
        ev.stopPropagation();
        try {
          await api("/api/favorite", { method: "POST", body: JSON.stringify({ preset: p.favorite ? null : p.name }) });
          await loadPresets();
          await refreshFavorite();
        } catch (e) { console.error("Star favorite failed", e); }
      });
      chip.insertBefore(v31DuplicateButton("preset:" + p.name, p.name), chip.querySelector(".preset-del"));
      const renameLook = document.createElement("button");
      renameLook.type = "button";
      renameLook.className = "btn btn-small scene-tool look-rename";
      renameLook.textContent = "Rename";
      renameLook.title = "Rename this saved look";
      renameLook.setAttribute("aria-label", "Rename saved look " + p.name);
      renameLook.addEventListener("click", (ev) => { ev.stopPropagation(); v32RenameLook(p); });
      chip.insertBefore(renameLook, chip.querySelector(".preset-del"));
      chip.querySelector(".preset-del").addEventListener("click", async (ev) => {
        ev.stopPropagation();
        if (!window.confirm('Delete the saved look "' + p.name + '"? You can restore it from Recently Deleted for 30 days.')) return;
        await api("/api/presets/" + encodeURIComponent(p.name), { method: "DELETE" });
        loadPresets();
        refreshFavorite();
      });
      wrap.appendChild(chip);
    }
    renderLooksActive();
  } catch (e) { console.error(e); }
}

async function savePreset() {
  const input = $("presetName");
  const name = input.value.trim();
  if (!name) { input.focus(); input.classList.add("needs-name"); setTimeout(() => input.classList.remove("needs-name"), 1200); return; }
  try {
    await api("/api/presets", { method: "POST", body: JSON.stringify({ name }) });
    input.value = "";
    await loadPresets();
  } catch (e) { console.error("Save look failed", e); }
}

// ---- auto profiles
async function loadAutoProfiles() {
  try {
    const res = await api("/api/auto-profiles");
    const t = $("autoProfilesToggle");
    if (document.activeElement !== t) t.checked = !!res.enabled;
    let status = res.enabled ? "On" : "Off";
    if (res.enabled && !res.supported) status += " (only switches apps on Windows)";
    if (res.current_exe) status += " - foreground: " + res.current_exe;
    if (res.last_applied) status += " - last: " + res.last_applied.exe + " -> " + (res.last_applied.label || "");
    $("autoProfilesStatus").textContent = status + ". Switches lighting based on the app in front.";
    const ul = $("autoProfilesList");
    ul.innerHTML = "";
    for (const r of res.rules || []) {
      const li = document.createElement("li");
      li.innerHTML = '<span class="rule-exe">' + escHtml(r.exe) + '</span><span class="rule-label">' + escHtml(r.label || r.settings?.mode || "") + '</span><button class="rule-del" title="Remove rule">&times;</button>';
      li.querySelector(".rule-del").addEventListener("click", async () => {
        await api("/api/auto-profiles", { method: "POST", body: JSON.stringify({ remove: r.exe }) });
        loadAutoProfiles();
      });
      ul.appendChild(li);
    }
  } catch (e) { console.error(e); }
}

async function addRule() {
  const exe = $("ruleExe").value.trim();
  if (!exe) { $("ruleExe").focus(); return; }
  const m = $("ruleMode").value;
  const add = m === "clean_white"
    ? { exe, label: "Clean White focus", settings: { mode: "theme", theme_id: "clean_white", style: "static", brightness: 80 } }
    : { exe, mode: m };
  await api("/api/auto-profiles", { method: "POST", body: JSON.stringify({ add }) });
  $("ruleExe").value = "";
  loadAutoProfiles();
}

// ---- external LEDs
async function loadExternalLeds() {
  const list = $("externalLedList");
  try {
    const res = await api("/api/external-leds");
    const devs = res.devices || [];
    if (!devs.length) {
      list.innerHTML = '<div class="empty-state">No external strips added yet. Use Discover or add one by IP.</div>';
      return;
    }
    list.innerHTML = "";
    for (const d of devs) {
      const row = document.createElement("div");
      row.className = "device-chip" + (d.enabled ? "" : " disabled");
      const online = d.online === true ? "ONLINE" : d.online === false ? "OFFLINE" : "SAVED";
      row.innerHTML = '<div class="device-info"><div class="device-name">' + (d.kind === "govee" ? "🌈" : "💡") + " " + escHtml(d.name) + '</div><div class="device-meta">' + escHtml(d.kind.toUpperCase()) + " · " + escHtml(d.ip) + " · " + online + (d.enabled ? "" : " · OFF") + '</div></div><span class="ext-actions"><button class="btn btn-small ext-test">Test</button><button class="btn btn-small ext-del">&times;</button></span>';
      row.querySelector(".device-info").addEventListener("click", async () => {
        await api("/api/external-leds/" + d.id + "/toggle", { method: "POST" });
        loadExternalLeds();
      });
      row.querySelector(".ext-test").addEventListener("click", async () => {
        const r = await api("/api/external-leds/" + d.id + "/test", { method: "POST" });
        row.querySelector(".device-meta").textContent += r.ok ? " · test OK" : " · test failed";
      });
      row.querySelector(".ext-del").addEventListener("click", async () => {
        await api("/api/external-leds/" + d.id, { method: "DELETE" });
        loadExternalLeds();
      });
      list.appendChild(row);
    }
  } catch (e) { console.error(e); }
}

async function discoverExternalLeds() {
  const btn = $("discoverLedsBtn");
  btn.textContent = "Scanning...";
  try {
    const res = await api("/api/external-leds/discover", { method: "POST" });
    const box = $("discoveredLeds");
    const found = res.found || [];
    if (!found.length) {
      box.innerHTML = '<div class="hint">No strips found automatically. Add one by IP below.</div>';
    } else {
      box.innerHTML = "";
      for (const f of found) {
        const b = document.createElement("button");
        b.className = "chip";
        b.textContent = "+ " + f.name + " (" + f.ip + ")";
        b.addEventListener("click", async () => {
          await api("/api/external-leds", { method: "POST", body: JSON.stringify({ kind: f.kind, ip: f.ip, name: f.name }) });
          loadExternalLeds();
        });
        box.appendChild(b);
      }
    }
  } catch (e) { console.error(e); }
  finally { btn.textContent = "Discover"; }
}

async function addExternalLed() {
  const ip = $("extIp").value.trim();
  if (!ip) { $("extIp").focus(); return; }
  await api("/api/external-leds", { method: "POST", body: JSON.stringify({ kind: $("extKind").value, ip }) });
  $("extIp").value = "";
  loadExternalLeds();
}

function bindV2() {
  $("ambientMonitorSelect")?.addEventListener("change", (e) => updateMode({ ambient_monitor: parseInt(e.target.value, 10) }));
  $("ambientSpatialToggle")?.addEventListener("change", (e) => updateMode({ ambient_spatial: e.target.checked }));
  const vib = $("ambientVibrancySlider");
  if (vib) {
    vib.addEventListener("pointerdown", () => { state.isDraggingSlider = true; });
    vib.addEventListener("pointerup", () => { state.isDraggingSlider = false; });
    vib.addEventListener("change", () => { state.isDraggingSlider = false; });
    vib.addEventListener("input", (e) => {
      const v = parseFloat(e.target.value);
      $("ambientVibrancyVal").textContent = v.toFixed(2) + "x";
      scheduleSliderUpdate({ ambient_vibrancy: v });
    });
  }
  document.querySelectorAll("#audioSplitPills .chip").forEach((el) => {
    el.addEventListener("click", () => updateMode({ audio_band_split: el.dataset.split === "true" }));
  });
  $("savePresetBtn")?.addEventListener("click", savePreset);
  $("presetName")?.addEventListener("keydown", (e) => { if (e.key === "Enter") savePreset(); });
  $("autoProfilesToggle")?.addEventListener("change", async (e) => {
    await api("/api/auto-profiles", { method: "POST", body: JSON.stringify({ enabled: e.target.checked }) });
    loadAutoProfiles();
  });
  $("addRuleBtn")?.addEventListener("click", addRule);
  $("discoverLedsBtn")?.addEventListener("click", discoverExternalLeds);
  $("addExtBtn")?.addEventListener("click", addExternalLed);
  loadMonitors();
  loadPresets();
  loadAutoProfiles();
  loadExternalLeds();
  setInterval(loadAutoProfiles, 5000);
  setInterval(loadExternalLeds, 8000);
}
bindV2();

// ==================================================================== Lighter v2.1
let autoStartEnabled = false;

function renderAutoStart(res) {
  const pill = $("autoStartPill");
  const btn = $("autoStartBtn");
  if (!pill || !btn) return;
  autoStartEnabled = !!res.enabled;
  if (res.supported === false) {
    pill.textContent = "Windows only";
    pill.className = "status-pill off";
    btn.disabled = true;
    $("autoStartStatus").textContent = "Auto-start is only available on your Windows PC.";
    return;
  }
  btn.disabled = false;
  pill.textContent = autoStartEnabled ? "On" : "Off";
  pill.className = "status-pill " + (autoStartEnabled ? "on" : "off");
  btn.textContent = autoStartEnabled ? "Turn Off" : "Turn On";
  $("autoStartStatus").textContent = autoStartEnabled
    ? "On. Lighter opens by itself after you sign in to Windows. Click Turn Off to stop that."
    : "Off. Turn On to have Lighter open by itself after you sign in to Windows. No admin rights needed.";
  if (res.error) $("autoStartStatus").textContent = "Could not change auto-start: " + res.error;
}

async function loadAutoStart() {
  try { renderAutoStart(await api("/api/autostart")); } catch (e) { console.error(e); }
}

async function toggleAutoStart() {
  const btn = $("autoStartBtn");
  btn.disabled = true;
  try {
    renderAutoStart(await api("/api/autostart", { method: "POST", body: JSON.stringify({ enabled: !autoStartEnabled }) }));
  } catch (e) {
    console.error(e);
    btn.disabled = false;
  }
}

async function loadSysWatch() {
  const box = $("syswatchLatest");
  const pill = $("syswatchPill");
  if (!box || !pill) return;
  try {
    const res = await api("/api/syswatch/status");
    pill.textContent = res.alert_active ? "Flashing now" : res.connected ? "Connected" : res.watcher_running ? "Listening" : "Offline";
    pill.className = "status-pill " + (res.alert_active ? "amber" : (res.connected || res.watcher_running) ? "on" : "off");
    const a = res.last_alert;
    if (!a) {
      box.innerHTML = '<div class="empty-state">Listening for SysWatch alerts &mdash; no alerts yet</div>';
      return;
    }
    const color = /^#[0-9a-f]{6}$/i.test(a.suggested_color || "") ? a.suggested_color : "#38BDF8";
    box.innerHTML =
      '<div class="syswatch-row"><span class="syswatch-swatch" style="background:' + color + '"></span>' +
      '<div class="syswatch-text"><div><strong>' + escHtml(String(a.severity || "info").toUpperCase()) + '</strong> · ' + escHtml(a.category || "system") + '</div>' +
      '<div class="syswatch-detail">' + escHtml(a.detail || "") + '</div>' +
      '<div class="syswatch-meta">' + escHtml(a.timestamp || "") + (a.source ? " · from " + escHtml(a.source) : "") + '</div></div></div>';
  } catch (e) { console.error(e); }
}

async function testSysWatchFlash() {
  const btn = $("syswatchTestBtn");
  const out = $("syswatchTestResult");
  btn.disabled = true;
  out.textContent = "Flashing amber for 2 seconds...";
  try {
    const res = await api("/api/syswatch/test", { method: "POST" });
    loadSysWatch();
    setTimeout(() => {
      const back = res.restores_to || {};
      out.textContent = "Done. Your lights went back to " + (back.mode === "theme" ? (back.theme_id || "your theme") : (back.mode || "your lighting")) + ".";
      btn.disabled = false;
      loadSysWatch();
    }, 2300);
  } catch (e) {
    out.textContent = "Test flash failed.";
    btn.disabled = false;
  }
}

function bindV21() {
  $("autoStartBtn")?.addEventListener("click", toggleAutoStart);
  $("syswatchTestBtn")?.addEventListener("click", testSysWatchFlash);
  loadAutoStart();
  loadSysWatch();
  setInterval(loadSysWatch, 4000);
  setInterval(loadAutoStart, 10000);
}
bindV21();

// ==================================================================== Lighter v2.2
const v22 = {
  quick: [],
  schedule: null,
  schedDirty: false,
  pollFails: 0,
  savedPresets: [],
  themes: [],
};

function v22IsLocalHost() {
  const h = (location.hostname || "").toLowerCase();
  return h === "localhost" || h === "127.0.0.1" || h === "::1" || h === "[::1]" || h === "";
}

function v22IsTailscaleHost() {
  const h = location.hostname || "";
  const m = h.match(/^100\.(\d+)\./);
  if (m) { const n = Number(m[1]); return n >= 64 && n <= 127; }
  return /\.ts\.net$/i.test(h);
}

function renderLiveConnection() {
  const pill = $("livePill");
  if (!pill) return;
  const dot = $("liveDot");
  const text = $("liveText");
  pill.classList.remove("reconnecting", "down");
  if (v22.pollFails === 0) {
    dot.className = "live-dot ok";
    text.textContent = v22IsLocalHost() ? "Live \u2022 Local" : (v22IsTailscaleHost() ? "Live \u2022 Remote (Tailscale)" : "Live \u2022 Remote");
    pill.title = "Connected to Lighter at " + location.host;
  } else {
    dot.className = "live-dot " + (v22.pollFails >= 4 ? "bad" : "warn");
    pill.classList.add(v22.pollFails >= 4 ? "down" : "reconnecting");
    text.textContent = "Reconnecting\u2026";
    pill.title = "Lost connection to Lighter. Retrying automatically.";
  }
}

function renderStatusStrip(s) {
  if (!$("statusStrip")) return;
  renderLiveConnection();
  const rgb = s.rgb_status || {};
  const devs = s.devices || [];
  const total = rgb.total ?? devs.length;
  const ready = rgb.ready ?? devs.filter((d) => d.direct_ready && !d.error).length;
  $("rgbText").textContent = rgb.label || (total ? ready + "/" + total + " RGB Ready" : "Preview Mode");
  $("rgbSub").textContent = rgb.openrgb_label || ((s.openrgb || {}).connected ? "OpenRGB connected" : "OpenRGB offline");
  $("rgbDot").className = "live-dot " + (total && ready === total ? "ok" : (total ? "warn" : "idle"));

  const modeNames = { theme: "Themes", ambient: "Ambient Screen Sync", pc_status: "Live PC Status", audio: "Audio Reactive" };
  let now;
  if (s.active_quick_preset_name) {
    now = s.active_quick_preset_name + " preset";
  } else if (s.mode === "theme") {
    const t = (state.themes || []).find((x) => x.id === s.theme_id);
    now = (s.use_custom_colors ? "Custom colors" : (t ? t.name : s.theme_id)) + " \u00b7 " + (s.style || "");
  } else {
    now = modeNames[s.mode] || s.mode;
  }
  if (s.alert_active) now = "Alert flash";
  $("nowText").textContent = now + " \u00b7 " + (s.brightness ?? "--") + "%";

  const rp = $("remoteUrlPill");
  if (s.tailscale_url) {
    rp.classList.remove("hidden");
    $("remoteUrlText").textContent = s.tailscale_url;
    rp.dataset.url = s.tailscale_url;
  } else {
    rp.classList.add("hidden");
  }
  renderQuickActive(s.active_quick_preset ?? null);
}

const _pollStateV21 = pollState;
pollState = async function () {
  try {
    const s = await api("/api/state");
    v22.pollFails = 0;
    renderState(s);
  } catch (e) {
    v22.pollFails += 1;
    renderLiveConnection();
  }
};

const _renderStateV21 = renderState;
renderState = function (s) {
  _renderStateV21(s);
  try { renderStatusStrip(s); } catch (e) { console.error(e); }
};

// ---- quick presets
function renderQuickActive(activeId) {
  document.querySelectorAll("#quickGrid .quick-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.id === activeId);
    b.setAttribute("aria-pressed", b.dataset.id === activeId ? "true" : "false");
  });
  const txt = $("quickActiveText");
  if (txt) {
    const q = v22.quick.find((x) => x.id === activeId);
    txt.textContent = q ? "Active: " + q.name : "Tap one to change all your lights instantly";
  }
}

async function loadQuickPresets() {
  const grid = $("quickGrid");
  if (!grid) return;
  try {
    const res = await api("/api/quick-presets");
    v22.quick = res.quick_presets || [];
    grid.innerHTML = "";
    for (const q of v22.quick) {
      const b = document.createElement("button");
      b.className = "quick-btn";
      b.dataset.id = q.id;
      b.title = q.description || q.name;
      const sw = (q.swatches || []).map((c) => '<i style="background:' + escHtml(c) + '"></i>').join("");
      b.innerHTML = '<span class="q-active-tag">ACTIVE</span><span class="q-icon">' + escHtml(q.icon || "") + '</span>' +
        '<span class="q-name">' + escHtml(q.name) + '</span><span class="q-desc">' + escHtml(q.description || "") + '</span>' +
        '<span class="q-swatches">' + sw + "</span>";
      b.addEventListener("click", async () => {
        try {
          const r = await api("/api/quick-presets/" + encodeURIComponent(q.id) + "/apply", { method: "POST" });
          if (r.state) { v22.pollFails = 0; renderState({ ...r.state, tailscale_url: state.current?.tailscale_url, rgb_status: state.current?.rgb_status }); }
          renderQuickActive(r.active ?? q.id);
          pollState();
        } catch (e) { console.error("Quick preset failed", e); }
      });
      grid.appendChild(b);
    }
    v31DecorateQuickPresets();
    renderQuickActive(res.active ?? null);
  } catch (e) { console.error(e); }
}

// ---- daily schedule
const V29_SCENES = [
  { id: "work", value: "scene:work", name: "Work" },
  { id: "relax", value: "scene:relax", name: "Relax" },
  { id: "evening", value: "scene:evening", name: "Evening" },
];

function schedulePresetOptions(selected) {
  // v2.4: grouped dropdown - Quick Presets + Your Saved Looks (saved looks use "preset:<name>").
  // v2.9: + Scenes (scene:work / scene:relax / scene:evening), Favorite, and Themes (theme:<id>).
  const quickIds = new Set(v22.quick.map((q) => q.id));
  const lookNames = v22.savedPresets.map((p) => p.name);
  const themes = (v22.schedule && v22.schedule.themes) || [];
  let sel = selected || "";
  if (sel.toLowerCase().startsWith("saved:")) sel = "preset:" + sel.slice(6);
  else if (V29_SCENES.some((x) => x.id === sel.toLowerCase())) sel = "scene:" + sel.toLowerCase();
  else if (!quickIds.has(sel) && lookNames.includes(sel)) sel = "preset:" + sel;
  else if (!sel.startsWith("theme:") && themes.some((t) => t.id === sel)) sel = "theme:" + sel;
  const opt = (v, t, chosen) => '<option value="' + escHtml(v) + '"' + (chosen ? " selected" : "") + ">" + escHtml(t) + "</option>";
  const v30Custom = ((v22.schedule && v22.schedule.scenes) || []).filter((x) => x.custom);
  let html = '<optgroup label="Scenes">' +
    V29_SCENES.map((x) => opt(x.value, x.name, sel === x.value)).join("") +
    v30Custom.map((x) => opt(x.value, x.name, sel === x.value)).join("") +
    opt("favorite", "Favorite Look", sel === "favorite") + "</optgroup>";
  html += '<optgroup label="Quick Presets">' +
    v22.quick.map((q) => opt(q.id, q.name, q.id === sel || ("quick:" + q.id) === sel)).join("") + "</optgroup>";
  let looks = lookNames.map((n) => opt("preset:" + n, n, sel === "preset:" + n)).join("");
  let themeOpts = themes.map((t) => opt(t.value, t.name, sel === t.value)).join("");
  let matched = quickIds.has(sel) || quickIds.has(sel.replace(/^quick:/, "")) || lookNames.some((n) => sel === "preset:" + n)
    || sel === "favorite" || V29_SCENES.some((x) => x.value === sel) || themes.some((t) => t.value === sel)
    || v30Custom.some((x) => x.value === sel);
  if (sel && !matched) {
    const friendly = sel.startsWith("detached:") ? "Not linked (schedule time skipped)" : sel.replace(/^(preset:|saved:|theme:)/, "");
    const missing = sel.startsWith("preset:") || sel.startsWith("saved:") || sel.startsWith("scene:custom:");
    looks += opt(sel, missing ? friendly + " (deleted look)" : friendly, true);
  }
  html += '<optgroup label="Your Saved Looks">' + (looks || '<option disabled>No saved looks yet</option>') + "</optgroup>";
  if (themeOpts) html += '<optgroup label="Themes">' + themeOpts + "</optgroup>";
  return html;
}

function refreshScheduleDropdowns() {
  // Called whenever a look is saved or deleted: rebuild options, keeping the current (even unsaved) choices.
  document.querySelectorAll("#scheduleRows .sched-preset").forEach((selEl) => {
    const cur = selEl.value;
    selEl.innerHTML = schedulePresetOptions(cur);
    const row = selEl.closest(".sched-row");
    if (row && row.querySelector(".sched-warning")) updateScheduleRowDetails(row);
  });
}

function renderScheduleRows(rules) {
  const wrap = $("scheduleRows");
  wrap.innerHTML = "";
  if (!rules.length) {
    wrap.innerHTML = '<div class="empty-state">No times yet. Click + Add Time.</div>';
    return;
  }
  rules.forEach((r) => {
    const row = document.createElement("div");
    row.className = "sched-row plain" + (r.enabled === false ? " disabled-row" : "");
    row.dataset.id = r.id || "";
    row._days = Array.isArray(r.days) ? r.days.slice() : [0, 1, 2, 3, 4, 5, 6];
    const on = r.enabled !== false;
    row.innerHTML =
      '<label class="sched-row-switch" title="Turn this time on or off">' +
      '<input type="checkbox" role="switch" class="sched-on" aria-label="Use this time"' + (on ? " checked" : "") + ' />' +
      '<span class="sched-on-text">' + (on ? "On" : "Off") + '</span></label>' +
      '<span class="sched-word">At</span>' +
      '<input type="time" class="sched-time" aria-label="Time" value="' + escHtml(r.time || "08:00") + '" />' +
      '<span class="sched-word">&rarr;</span>' +
      '<select class="sched-preset" aria-label="Scene or look">' + schedulePresetOptions(r.preset) + "</select>" +
      '<button type="button" class="sched-del" title="Remove this time" aria-label="Remove this time">&times;</button>' +
      '<div class="sched-days" role="group" aria-label="Days of the week">' +
      '<div class="sched-day-chips">' +
      SCHED_DAYS.map((d, i) => '<button type="button" class="sched-day" data-day="' + i + '" aria-label="' + d + '" title="' + d + '" aria-pressed="false">' + d.slice(0, 3) + '</button>').join("") +
      '</div><div class="sched-day-picks">' +
      '<button type="button" class="sched-pick" data-pick="all">Every day</button>' +
      '<button type="button" class="sched-pick" data-pick="weekdays">Weekdays</button>' +
      '<button type="button" class="sched-pick" data-pick="weekends">Weekends</button>' +
      '</div></div>' +
      '<div class="sched-warning" role="status" hidden></div>';
    row.querySelector(".sched-on").addEventListener("change", (e) => {
      row.classList.toggle("disabled-row", !e.target.checked);
      scheduleEdited(row);
    });
    row.querySelectorAll(".sched-day").forEach((btn) => btn.addEventListener("click", () => {
      const d = Number(btn.dataset.day);
      row._days = row._days.includes(d) ? row._days.filter((x) => x !== d) : row._days.concat(d).sort((a, b) => a - b);
      scheduleEdited(row);
    }));
    row.querySelectorAll(".sched-pick").forEach((btn) => btn.addEventListener("click", () => {
      const pick = btn.dataset.pick;
      row._days = pick === "weekdays" ? [0, 1, 2, 3, 4] : pick === "weekends" ? [5, 6] : [0, 1, 2, 3, 4, 5, 6];
      scheduleEdited(row);
    }));
    row.querySelectorAll(".sched-time, .sched-preset").forEach((el) => {
      el.addEventListener("input", () => scheduleEdited(row));
      el.addEventListener("change", () => scheduleEdited(row));
    });
    row.querySelector(".sched-del").addEventListener("click", () => {
      row.remove();
      if (!wrap.querySelector(".sched-row")) wrap.innerHTML = '<div class="empty-state">No times yet. Click + Add Time.</div>';
      scheduleEdited(null);
    });
    wrap.appendChild(row);
    updateScheduleRowDetails(row);
  });
}

const SCHED_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
let schedPreviewSeq = 0;
let schedWriteVersion = 0;

function updateScheduleRowDetails(row) {
  const days = row._days || [];
  const on = row.querySelector(".sched-on").checked;
  row.querySelector(".sched-on-text").textContent = on ? "On" : "Off";
  row.querySelectorAll(".sched-day").forEach((btn) => {
    const selected = days.includes(Number(btn.dataset.day));
    btn.classList.toggle("selected", selected);
    btn.setAttribute("aria-pressed", selected ? "true" : "false");
  });
  const key = days.slice().sort((a, b) => a - b).join(",");
  row.querySelectorAll(".sched-pick").forEach((btn) => {
    const choices = { all: "0,1,2,3,4,5,6", weekdays: "0,1,2,3,4", weekends: "5,6" };
    btn.classList.toggle("selected", choices[btn.dataset.pick] === key);
  });
  const warnings = [];
  if (!days.length) warnings.push("Pick at least one day");
  const preset = row.querySelector(".sched-preset").value;
  const saved = ((v22.schedule && v22.schedule.rules) || []).find((r) => r.id && r.id === row.dataset.id);
  if (saved && saved.preset === preset && saved.target_warning) {
    warnings.push(saved.target_warning);
  } else if (preset.startsWith("detached:")) {
    warnings.push("This time is not linked to a saved look. Pick a scene or look to use this time.");
  } else if (preset.startsWith("preset:") || preset.startsWith("saved:")) {
    const name = preset.slice(preset.indexOf(":") + 1);
    if (!(v22.savedPresets || []).some((p) => p.name.toLowerCase() === name.toLowerCase()))
      warnings.push("This scene or saved look is no longer available. This time will use your Favorite Look instead.");
  } else if (preset.startsWith("scene:custom:")) {
    const scenes = (v22.schedule && v22.schedule.scenes) || [];
    if (!scenes.some((s) => s.value === preset))
      warnings.push("This scene or saved look is no longer available. This time will use your Favorite Look instead.");
  }
  const warning = row.querySelector(".sched-warning");
  warning.textContent = warnings.join(" · ");
  warning.hidden = warnings.length === 0;
}

function scheduleEdited(row) {
  v22.schedDirty = true;
  if (row) updateScheduleRowDetails(row);
  $("scheduleSaveResult").textContent = "You have unsaved changes. Click Save Schedule to keep them.";
  previewScheduleEdits();
}

function renderScheduleNext(res) {
  const next = res.next || {};
  $("scheduleNext").textContent = next.text || res.summary || res.next_text || "Nothing scheduled";
  const skip = res.skip;
  const state = $("scheduleSkipState");
  state.hidden = !skip;
  $("scheduleSkipText").textContent = skip ? skip.text + " · " : "";
  const skipBtn = $("scheduleSkipBtn");
  skipBtn.hidden = !!skip;
  skipBtn.disabled = !res.enabled || !(next.at || next.rule_id);
  skipBtn.title = !res.enabled ? "Turn on the schedule to skip a time" : "Skip only the next scheduled change";
  const pause = $("schedulePause");
  pause.textContent = res.enabled && res.paused_by
    ? "Schedule paused while " + (res.paused_by === "Custom Scene Editor" ? "the Custom Scene Editor is open"
      : res.paused_by === "Game Mode" ? "Game Mode is on" : "Away Mode is active") + "."
    : "";
  const draft = $("scheduleDraft");
  draft.hidden = !v22.schedDirty;
}

async function previewScheduleEdits() {
  const seq = ++schedPreviewSeq;
  try {
    const res = await api("/api/schedule/preview", { method: "POST", body: JSON.stringify({ rules: collectScheduleRows() }) });
    if (seq !== schedPreviewSeq || !v22.schedDirty) return;
    renderScheduleNext(res);
  } catch (e) {
    // Incomplete times are expected while the user is editing.
    if (seq === schedPreviewSeq && v22.schedule) renderScheduleNext(v22.schedule);
  }
}

function renderScheduleStatus(res) {
  const pill = $("schedulePill");
  pill.textContent = res.enabled ? "On" : "Off";
  pill.className = "status-pill " + (res.enabled ? "on" : "off");
  const t = $("scheduleToggle");
  if (document.activeElement !== t) t.checked = !!res.enabled;
  renderScheduleNext(res);
  if (v22.schedDirty) previewScheduleEdits();
  document.querySelectorAll("#scheduleRows .sched-row").forEach((row) => updateScheduleRowDetails(row));
  const last = res.last_triggered;
  $("scheduleLast").textContent = last
    ? "Last ran: " + (last.when || last.at) + " \u2192 " + (last.label || last.preset_name || last.preset) + (last.ok === false ? " (failed: " + (last.error || "") + ")" : "")
    : "";
}

async function loadSchedule(force) {
  if (!$("scheduleCard")) return;
  try {
    const version = schedWriteVersion;
    const [res, pr] = await Promise.all([api("/api/schedule"), api("/api/presets").catch(() => ({ presets: [] }))]);
    if (version !== schedWriteVersion) return;
    const prev = v22.schedule;
    v22.schedule = res;
    const oldPresets = JSON.stringify(v22.savedPresets || []);
    v22.savedPresets = pr.presets || [];
    if (force || !v22.schedDirty) {
      const changed = !prev || JSON.stringify(prev.rules) !== JSON.stringify(res.rules)
        || JSON.stringify(prev.scenes) !== JSON.stringify(res.scenes)
        || oldPresets !== JSON.stringify(v22.savedPresets);
      const wrap = $("scheduleRows");
      const editing = wrap.contains(document.activeElement);
      if (force || (changed && !editing)) renderScheduleRows(res.rules || []);
    }
    renderScheduleStatus(res);
  } catch (e) { console.error(e); }
}

function collectScheduleRows() {
  return Array.from(document.querySelectorAll("#scheduleRows .sched-row")).map((row) => ({
    id: row.dataset.id || undefined,
    time: row.querySelector(".sched-time").value,
    preset: row.querySelector(".sched-preset").value,
    enabled: row.querySelector(".sched-on").checked,
    days: (row._days || [0, 1, 2, 3, 4, 5, 6]).slice(),
  }));
}

async function saveSchedule() {
  const out = $("scheduleSaveResult");
  const rules = collectScheduleRows();
  if (rules.some((r) => !r.time)) { out.textContent = "Please pick a time for every row."; return false; }
  try {
    const snapshot = JSON.stringify(rules);
    schedWriteVersion++;
    const res = await api("/api/schedule", { method: "POST", body: JSON.stringify({ rules }) });
    schedWriteVersion++;
    schedPreviewSeq++;
    v22.schedule = res;
    if (JSON.stringify(collectScheduleRows()) === snapshot) {
      v22.schedDirty = false;
      renderScheduleRows(res.rules || []);
    }
    renderScheduleStatus(res);
    out.textContent = v22.schedDirty ? "You have unsaved changes. Click Save Schedule to keep them." : "Saved.";
    setTimeout(() => { if (out.textContent === "Saved.") out.textContent = ""; }, 2500);
    return true;
  } catch (e) {
    out.textContent = "Could not save. Check each time looks like HH:MM.";
    return false;
  }
}

async function toggleSchedule() {
  const want = $("scheduleToggle").checked;
  try {
    if (want && v22.schedDirty) {
      const saved = await saveSchedule();
      if (!saved) { $("scheduleToggle").checked = !want; return; }
    }
    schedWriteVersion++;
    const res = await api("/api/schedule", { method: "POST", body: JSON.stringify({ enabled: want }) });
    schedWriteVersion++;
    schedPreviewSeq++;
    v22.schedule = res;
    renderScheduleStatus(res);
  } catch (e) {
    $("scheduleToggle").checked = !want;
  }
}

async function skipNextSchedule() {
  try {
    if (v22.schedDirty && !(await saveSchedule())) return;
    $("scheduleSkipBtn").disabled = true;
    schedWriteVersion++;
    const res = await api("/api/schedule/skip-next", { method: "POST", body: JSON.stringify({}) });
    schedWriteVersion++;
    schedPreviewSeq++;
    v22.schedule = res;
    renderScheduleStatus(res);
  } catch (e) {
    await loadSchedule(false);
    $("scheduleSaveResult").textContent = "Could not skip the next time. Please try again.";
  }
}

async function unskipSchedule() {
  try {
    schedWriteVersion++;
    const res = await api("/api/schedule/unskip", { method: "POST", body: JSON.stringify({}) });
    schedWriteVersion++;
    schedPreviewSeq++;
    v22.schedule = res;
    renderScheduleStatus(res);
  } catch (e) {
    $("scheduleSaveResult").textContent = "Could not undo the skip. Please try again.";
  }
}

function addScheduleRow() {
  v22.schedDirty = true;
  const rules = collectScheduleRows();
  rules.push({ id: "", time: "18:00", preset: "scene:evening", enabled: true, days: [0, 1, 2, 3, 4, 5, 6] });
  renderScheduleRows(rules);
  scheduleEdited(null);
}

async function copyRemoteUrl() {
  const pill = $("remoteUrlPill");
  const url = pill.dataset.url;
  if (!url) return;
  let ok = false;
  try { await navigator.clipboard.writeText(url); ok = true; } catch (e) {}
  if (!ok) {
    try {
      const ta = document.createElement("textarea");
      ta.value = url; document.body.appendChild(ta); ta.select(); ok = document.execCommand("copy"); ta.remove();
    } catch (e) {}
  }
  $("remoteUrlCopy").textContent = ok ? "copied!" : url;
  setTimeout(() => { $("remoteUrlCopy").textContent = "copy"; }, 1800);
}

function bindV22() {
  renderLiveConnection();
  $("remoteUrlPill")?.addEventListener("click", copyRemoteUrl);
  $("scheduleToggle")?.addEventListener("change", toggleSchedule);
  $("scheduleSaveBtn")?.addEventListener("click", saveSchedule);
  $("scheduleAddBtn")?.addEventListener("click", addScheduleRow);
  $("scheduleSkipBtn")?.addEventListener("click", skipNextSchedule);
  $("scheduleUnskipBtn")?.addEventListener("click", unskipSchedule);
  loadQuickPresets().then(() => loadSchedule(true));
  setInterval(() => loadSchedule(false), 10000);
  setInterval(loadQuickPresets, 20000);
}
bindV22();



// ==================================================================== Lighter v2.4: Connected RGB Devices
function deviceIsDirect(d) {
  const mode = String(d.active_mode || "").toLowerCase();
  return !!d.direct_ready && !d.error && (!mode || ["direct", "static", "custom"].includes(mode));
}

function renderDeviceStrip(s) {
  const wrap = $("deviceStrip");
  const pill = $("deviceStripPill");
  if (!wrap || !pill) return;
  const devices = s.devices || [];
  const orgb = s.openrgb || {};
  if (!devices.length) {
    pill.textContent = orgb.connected ? "0 devices" : "Preview Mode";
    pill.className = "status-pill off";
    wrap.innerHTML = '<div class="empty-state">' + (orgb.connected
      ? "No RGB devices detected yet. Click Re-Sync All Lights."
      : "OpenRGB is not connected yet. Click Re-Sync All Lights to reconnect.") + "</div>";
    return;
  }
  const good = devices.filter((d) => d.enabled !== false && deviceIsDirect(d)).length;
  pill.textContent = good + "/" + devices.length + " Connected";
  pill.className = "status-pill " + (good === devices.length ? "on" : "off");
  wrap.innerHTML = "";
  for (const d of devices) {
    const off = d.enabled === false;
    const direct = deviceIsDirect(d);
    const chip = document.createElement("span");
    chip.className = "dev-pill" + (off ? " off" : direct ? "" : " warn");
    const mode = off ? "Off" : (d.active_mode || (direct ? "Direct" : "Not synced"));
    chip.title = d.name + " - " + (off ? "turned off" : direct ? "synced (Direct mode)" : "not in Direct mode - try Re-Sync All Lights");
    chip.innerHTML = '<span class="dev-dot"></span><span class="dev-name">' + escHtml(d.name) + '</span>' +
      '<span class="dev-leds">' + Number(d.led_count || 0) + ' LEDs</span>' +
      '<span class="dev-mode">' + escHtml(mode) + "</span>";
    wrap.appendChild(chip);
  }
}

async function resyncAllLights() {
  const btn = $("resyncAllBtn");
  const out = $("resyncResult");
  if (!btn || btn.classList.contains("busy")) return;
  btn.classList.add("busy");
  btn.disabled = true;
  const label = btn.innerHTML;
  btn.textContent = "Re-syncing…";
  out.className = "hint";
  out.textContent = "";
  try {
    const res = await api("/api/devices/resync", { method: "POST" });
    const devices = res.devices || [];
    const good = devices.filter((d) => d.enabled !== false && deviceIsDirect(d)).length;
    if (res.ok && devices.length && good === devices.length) {
      out.className = "hint ok";
      out.textContent = good + "/" + devices.length + " synced!";
    } else if (res.ok) {
      out.className = "hint bad";
      out.textContent = good + "/" + devices.length + " synced - check the amber devices";
    } else {
      out.className = "hint bad";
      out.textContent = "OpenRGB did not respond. Try again in a moment.";
    }
    renderDeviceStrip({ devices, openrgb: res.openrgb });
    await pollState();
  } catch (e) {
    out.className = "hint bad";
    out.textContent = "Re-sync failed. Try again.";
  } finally {
    btn.classList.remove("busy");
    btn.disabled = false;
    btn.innerHTML = label;
    setTimeout(() => { out.textContent = ""; }, 6000);
  }
}

const _renderStateV23 = renderState;
renderState = function (s) {
  _renderStateV23(s);
  try { renderDeviceStrip(s); } catch (e) { console.error(e); }
};
$("resyncAllBtn")?.addEventListener("click", resyncAllLights);


// ==================================================================== Lighter v2.5: Live Color Preview + Favorite Look + Export/Import
const v25 = {
  preview: null,
  from: null,
  to: null,
  blendStart: 0,
  phase: 0,
  lastTs: 0,
  favorite: null,
  raf: 0,
};

function v25HexToRgb(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || "").trim());
  if (!m) return [148, 163, 184];
  const n = parseInt(m[1], 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

function v25Sample(cols, t) {
  const n = cols.length;
  if (n === 0) return [0, 0, 0];
  if (n === 1) return cols[0];
  const x = ((t % 1) + 1) % 1;
  const f = x * n;
  const i = Math.floor(f) % n;
  const j = (i + 1) % n;
  const k = f - Math.floor(f);
  return [0, 1, 2].map((c) => cols[i][c] + (cols[j][c] - cols[i][c]) * k);
}

function v25UpdatePreview(s) {
  const pv = s && s.preview ? s.preview : null;
  const colors = pv && Array.isArray(pv.colors) && pv.colors.length
    ? pv.colors
    : (s && s.preview_colors && s.preview_colors.length ? s.preview_colors : ["#FF1414", "#00E640"]);
  const next = colors.map(v25HexToRgb);
  const now = performance.now();
  if (v25.to) {
    v25.from = v25CurrentColors(now);
  } else {
    v25.from = next;
  }
  v25.to = next;
  v25.blendStart = now;
  v25.preview = pv || { colors, style: s?.style, mode: s?.mode, brightness: s?.brightness, speed: s?.speed, label: "" };
  const label = $("livePreviewLabel");
  if (label) {
    const p = v25.preview;
    const bits = [];
    if (p.label) bits.push(p.label);
    if (p.brightness != null) bits.push(Math.round(Number(p.brightness)) + "% brightness");
    label.textContent = bits.length ? bits.join(" · ") : "Showing what your lights are doing right now";
  }
  if (s && s.favorite) v25RenderFavorite(s.favorite);
}

function v25CurrentColors(now) {
  if (!v25.to) return null;
  const k = Math.min(1, Math.max(0, (now - v25.blendStart) / 320));
  const from = v25.from || v25.to;
  const n = v25.to.length;
  const out = [];
  for (let i = 0; i < n; i++) {
    const a = from[Math.floor(i * from.length / n)] || from[0];
    const b = v25.to[i];
    out.push([0, 1, 2].map((c) => a[c] + (b[c] - a[c]) * k));
  }
  return out;
}

function v25Draw(ts) {
  v25.raf = requestAnimationFrame(v25Draw);
  const canvas = $("livePreviewCanvas");
  if (!canvas || !v25.to) return;
  const wrap = canvas.parentElement;
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(1, Math.floor(wrap.clientWidth * dpr));
  const h = Math.max(1, Math.floor(wrap.clientHeight * dpr));
  if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
  const dt = v25.lastTs ? Math.min(0.1, (ts - v25.lastTs) / 1000) : 0;
  v25.lastTs = ts;
  const p = v25.preview || {};
  const speed = Math.max(0.1, Number(p.speed) || 0.45);
  const style = String(p.style || "wave");
  const mode = String(p.mode || "theme");
  const ctx = canvas.getContext("2d");
  const cols = v25CurrentColors(ts) || v25.to;

  if (p.stealth_off) {
    ctx.fillStyle = "#030407";
    ctx.fillRect(0, 0, w, h);
    wrap.style.boxShadow = "none";
    return;
  }

  let shift = 0;
  let pulse = 1;
  const animated = mode === "theme";
  if (animated && style === "wave") { v25.phase += dt * speed * 0.32; shift = v25.phase; }
  else if (animated && style === "aurora") { v25.phase += dt * speed * 0.07; shift = v25.phase; pulse = 0.86 + 0.14 * Math.sin(ts / 1000 * speed * 0.9); }
  else if (animated && style === "comet") { v25.phase += dt * speed * 0.45; shift = v25.phase; }
  else if (animated && style === "breathing") { pulse = 0.35 + 0.65 * (0.5 + 0.5 * Math.sin(ts / 1000 * speed * 2.2)); }
  else if (mode === "audio" && p.energy != null) { pulse = 0.55 + 0.45 * Math.min(1, Number(p.energy) * 1.4); v25.phase += dt * 0.15; shift = v25.phase; }
  else if (mode === "ambient") { v25.phase += dt * 0.04; shift = v25.phase; }

  // The engine frame already carries the wave position; scrolling it keeps the bar alive between polls.
  const loop = cols.concat([cols[0]]);
  const grad = ctx.createLinearGradient(0, 0, w, 0);
  const stops = 24;
  for (let i = 0; i <= stops; i++) {
    const x = i / stops;
    let c;
    if (animated && style === "comet") {
      const head = ((shift % 1) + 1) % 1;
      let d = Math.abs(x - head); d = Math.min(d, 1 - d);
      const glow = Math.max(0, 1 - d * 7);
      const base = v25Sample(loop, x + shift * 0.2).map((v) => v * 0.18);
      const top = v25Sample(loop, head);
      c = base.map((v, k) => v + (top[k] - v) * glow);
    } else {
      c = v25Sample(loop, x + shift);
    }
    const r = Math.round(Math.min(255, c[0] * pulse));
    const g = Math.round(Math.min(255, c[1] * pulse));
    const b = Math.round(Math.min(255, c[2] * pulse));
    grad.addColorStop(x, "rgb(" + r + "," + g + "," + b + ")");
  }
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, w, h);

  const avg = cols.reduce((acc, c) => [acc[0] + c[0], acc[1] + c[1], acc[2] + c[2]], [0, 0, 0]).map((v) => Math.round(v / cols.length));
  wrap.style.boxShadow = "0 0 " + Math.round(26 * pulse) + "px rgba(" + avg[0] + "," + avg[1] + "," + avg[2] + "," + (0.55 * pulse).toFixed(2) + ")";
}

function v25RenderFavorite(fav) {
  if (!fav) return;
  v25.favorite = fav;
  const btn = $("favoriteApplyBtn");
  const sub = $("favoriteSublabel");
  const name = fav.name || "Christmas Eve";
  const desc = fav.is_default ? "Christmas Eve (crimson & emerald wave, 100%)" : name + (fav.subtitle ? " (" + fav.subtitle + ")" : "");
  if (btn) btn.title = "Go back to your favorite look: " + desc;
  if (sub) sub.textContent = "Favorite: " + (fav.is_default ? "Christmas Eve (default)" : name);
}

async function refreshFavorite() {
  try {
    const fav = await api("/api/favorite");
    v25RenderFavorite(fav);
  } catch (e) { /* older server or offline */ }
}

async function applyFavoriteLook() {
  const btn = $("favoriteApplyBtn");
  try {
    const res = await api("/api/favorite/apply", { method: "POST", body: "{}" });
    if (btn) { btn.classList.remove("flash"); void btn.offsetWidth; btn.classList.add("flash"); }
    if (res.favorite) v25RenderFavorite(res.favorite);
    await pollState();
    try { renderLooksActive(); } catch (e) { /* ignore */ }
  } catch (e) { console.error("Favorite look failed", e); }
}

function v25LooksStatus(msg, kind) {
  const el = $("looksIoStatus");
  if (!el) return;
  el.textContent = msg || "";
  el.classList.toggle("ok", kind === "ok");
  el.classList.toggle("err", kind === "err");
  clearTimeout(v25LooksStatus._t);
  if (msg) v25LooksStatus._t = setTimeout(() => { el.textContent = ""; el.classList.remove("ok", "err"); }, 6000);
}

async function exportLooks() {
  try {
    const res = await fetch("/api/presets/export");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "lighter-looks.json";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
    let n = 0;
    try { n = Object.keys(JSON.parse(await blob.text()).presets || {}).length; } catch (e) { /* ignore */ }
    v25LooksStatus("Exported " + n + " look" + (n === 1 ? "" : "s") + " to lighter-looks.json", "ok");
  } catch (e) {
    v25LooksStatus("Export failed. Try again.", "err");
  }
}

async function importLooksFile(file) {
  if (!file) return;
  try {
    const text = await file.text();
    let parsed;
    try { parsed = JSON.parse(text); } catch (e) { v25LooksStatus("That file is not a valid looks backup (not JSON).", "err"); return; }
    const res = await fetch("/api/presets/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(parsed),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      v25LooksStatus("Import failed: " + (data.detail || "invalid looks file"), "err");
      return;
    }
    const n = Number(data.imported_count || 0);
    v25LooksStatus("Imported " + n + " look" + (n === 1 ? "" : "s") + "!", "ok");
    await loadPresets();
    await refreshFavorite();
  } catch (e) {
    v25LooksStatus("Import failed. Try again.", "err");
  }
}

const _renderStateV25 = renderState;
renderState = function (s) {
  _renderStateV25(s);
  try { v25UpdatePreview(s); } catch (e) { console.error(e); }
};

function initV25() {
  $("favoriteApplyBtn")?.addEventListener("click", applyFavoriteLook);
  $("exportLooksBtn")?.addEventListener("click", exportLooks);
  $("importLooksBtn")?.addEventListener("click", () => $("importLooksFile")?.click());
  $("importLooksFile")?.addEventListener("change", async (e) => {
    const file = e.target.files && e.target.files[0];
    await importLooksFile(file);
    e.target.value = "";
  });
  refreshFavorite();
  if (!v25.raf) v25.raf = requestAnimationFrame(v25Draw);
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initV25);
else initV25();



// ==================================================================== Lighter v2.6: Per-Device Brightness/Mute + Lighting Health
const v26 = {
  controls: {},
  hasOverrides: false,
  dragging: null,      // device name whose slider is being dragged
  pending: {},         // device name -> timer for debounced slider POST
  stripSig: "",
  health: null,
  healthOpen: false,
};

function v26Ctl(name) {
  const c = v26.controls[name];
  return {
    brightness: c && c.brightness != null ? Number(c.brightness) : 100,
    muted: !!(c && c.muted),
  };
}

function v26AnyOverride() {
  if (v26.hasOverrides) return true;
  return Object.values(v26.controls).some((c) => c && (c.muted || Number(c.brightness) !== 100));
}

function v26ApplyControlsResponse(res) {
  if (!res) return;
  v26.controls = res.controls || {};
  v26.hasOverrides = !!res.has_overrides;
  const reset = $("resetDeviceControlsBtn");
  if (reset) reset.classList.toggle("hidden", !v26AnyOverride());
}

async function v26LoadControls() {
  try { v26ApplyControlsResponse(await api("/api/devices/controls")); } catch (e) { /* ignore */ }
}

async function v26SetControl(name, payload) {
  try {
    const res = await api("/api/devices/controls", { method: "POST", body: JSON.stringify(Object.assign({ device_name: name }, payload)) });
    v26ApplyControlsResponse(res);
    v26.paintControls();
  } catch (e) { console.error("Device control failed", e); }
}

async function v26ResetControls() {
  try {
    const res = await api("/api/devices/controls/reset", { method: "POST", body: "{}" });
    v26ApplyControlsResponse(res);
    v26.stripSig = "";
    await pollState();
  } catch (e) { console.error("Reset device controls failed", e); }
}

// Update the control widgets in place (never rebuilds while a slider is being dragged).
v26.paintControls = function () {
  const wrap = $("deviceStrip");
  if (!wrap) return;
  wrap.querySelectorAll(".dev-pill[data-dev-name]").forEach((chip) => {
    const name = chip.getAttribute("data-dev-name");
    const c = v26Ctl(name);
    chip.classList.toggle("muted", c.muted);
    chip.classList.toggle("dimmed", !c.muted && c.brightness !== 100);
    const btn = chip.querySelector(".dev-mute-btn");
    if (btn) {
      btn.textContent = c.muted ? "Off" : "On";
      btn.classList.toggle("is-muted", c.muted);
      btn.setAttribute("aria-pressed", c.muted ? "true" : "false");
      btn.title = c.muted ? name + " is muted (off). Click to turn it back on." : "Mute " + name + " (turn just this device off)";
    }
    const slider = chip.querySelector(".dev-bright");
    if (slider && v26.dragging !== name && document.activeElement !== slider) slider.value = String(c.brightness);
    const val = chip.querySelector(".dev-bright-val");
    if (val && v26.dragging !== name) val.textContent = (c.muted ? 0 : c.brightness) + "%";
    const mode = chip.querySelector(".dev-mode");
    if (mode && c.muted) mode.textContent = "Muted";
  });
  const reset = $("resetDeviceControlsBtn");
  if (reset) reset.classList.toggle("hidden", !v26AnyOverride());
};

const _renderDeviceStripV24 = renderDeviceStrip;
renderDeviceStrip = function (s) {
  const wrap = $("deviceStrip");
  if (!wrap) return;
  const devices = s.devices || [];
  for (const d of devices) {
    if (d && d.name != null && (d.brightness != null || d.muted != null)) {
      v26.controls[d.name] = { brightness: d.brightness != null ? Number(d.brightness) : 100, muted: !!d.muted };
    }
  }
  if (devices.length) {
    v26.hasOverrides = Object.values(v26.controls).some((c) => c && (c.muted || Number(c.brightness) !== 100));
  }
  const sig = JSON.stringify(devices.map((d) => [d.id, d.name, d.enabled !== false, deviceIsDirect(d), d.led_count, d.active_mode])) +
    "|" + !!((s.openrgb || {}).connected);
  if (sig === v26.stripSig && wrap.querySelector(".dev-pill[data-dev-name]")) {
    v26.paintControls();
    return;
  }
  if (v26.dragging) return; // finish the drag first
  _renderDeviceStripV24(s);
  v26.stripSig = sig;
  const chips = wrap.querySelectorAll(".dev-pill");
  chips.forEach((chip, i) => {
    const d = devices[i];
    if (!d) return;
    chip.classList.add("dev-ctl");
    chip.setAttribute("data-dev-name", d.name);
    const row = document.createElement("span");
    row.className = "dev-row";
    while (chip.firstChild) row.appendChild(chip.firstChild);
    chip.appendChild(row);
    const ctl = document.createElement("span");
    ctl.className = "dev-ctl-row";
    ctl.innerHTML = '<button type="button" class="dev-mute-btn" aria-label="Mute or unmute ' + escHtml(d.name) + '">On</button>' +
      '<input type="range" class="dev-bright" min="0" max="100" step="1" value="100" aria-label="Brightness for ' + escHtml(d.name) + '" />' +
      '<span class="dev-bright-val">100%</span>';
    chip.appendChild(ctl);
    const btn = ctl.querySelector(".dev-mute-btn");
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      v26SetControl(d.name, { muted: !v26Ctl(d.name).muted });
    });
    const slider = ctl.querySelector(".dev-bright");
    const val = ctl.querySelector(".dev-bright-val");
    slider.addEventListener("pointerdown", () => { v26.dragging = d.name; });
    slider.addEventListener("input", () => {
      v26.dragging = d.name;
      val.textContent = slider.value + "%";
      clearTimeout(v26.pending[d.name]);
      v26.pending[d.name] = setTimeout(() => v26SetControl(d.name, { brightness: Number(slider.value) }), 120);
    });
    const endDrag = () => {
      if (v26.dragging !== d.name) return;
      v26.dragging = null;
      clearTimeout(v26.pending[d.name]);
      v26SetControl(d.name, { brightness: Number(slider.value) });
    };
    slider.addEventListener("change", endDrag);
    slider.addEventListener("pointerup", endDrag);
    slider.addEventListener("pointercancel", () => { v26.dragging = null; });
  });
  v26.paintControls();
};

// ---------------------------------------------------------------- Lighting Health popover
function v26RenderHealth(h) {
  v26.health = h;
  const healthy = h && h.status === "healthy";
  const dot = $("healthDot");
  if (dot) dot.className = "dot " + (healthy ? "ok" : "warn");
  const pill = $("healthStatusPill");
  if (pill) {
    pill.textContent = healthy ? "All good" : "Needs attention";
    pill.className = "status-pill " + (healthy ? "on" : "off");
  }
  const sum = $("healthSummary");
  if (sum) sum.textContent = (h && h.summary) || "";
  const list = $("healthChecks");
  if (list) {
    list.innerHTML = "";
    for (const c of (h && h.checks) || []) {
      const li = document.createElement("li");
      li.className = c.ok ? "ok" : "bad";
      li.innerHTML = '<span class="hc-dot"></span><span><span class="hc-label">' + escHtml(c.label) + '</span><br>' +
        '<span class="hc-detail">' + escHtml(c.detail) + "</span></span>";
      list.appendChild(li);
    }
  }
}

async function v26LoadHealth() {
  try { v26RenderHealth(await api("/api/health/summary")); }
  catch (e) {
    const sum = $("healthSummary");
    if (sum) sum.textContent = "Could not reach Lighter to check lighting health.";
    const dot = $("healthDot");
    if (dot) dot.className = "dot warn";
  }
}

function v26ToggleHealth(open) {
  const pop = $("healthPopover");
  const btn = $("healthBtn");
  if (!pop || !btn) return;
  v26.healthOpen = open == null ? !v26.healthOpen : !!open;
  pop.classList.toggle("hidden", !v26.healthOpen);
  btn.setAttribute("aria-expanded", v26.healthOpen ? "true" : "false");
  if (v26.healthOpen) v26LoadHealth();
}

async function v26HealthAction(btnId, path, describe) {
  const btn = $(btnId);
  const out = $("healthActionResult");
  if (!btn || btn.disabled) return;
  btn.disabled = true;
  if (out) { out.className = "hint health-action-result"; out.textContent = "Working\u2026"; }
  try {
    const res = await api(path, { method: "POST", body: "{}" });
    const r = describe(res);
    if (out) { out.className = "hint health-action-result " + (r.ok ? "ok" : "bad"); out.textContent = r.text; }
  } catch (e) {
    if (out) { out.className = "hint health-action-result bad"; out.textContent = "That didn't work. Try again in a moment."; }
  } finally {
    btn.disabled = false;
    v26.stripSig = "";
    await pollState();
    await v26LoadHealth();
  }
}

function initV26() {
  $("resetDeviceControlsBtn")?.addEventListener("click", v26ResetControls);
  $("healthBtn")?.addEventListener("click", (e) => { e.stopPropagation(); v26ToggleHealth(); });
  $("healthCloseBtn")?.addEventListener("click", () => v26ToggleHealth(false));
  document.addEventListener("click", (e) => {
    const wrap = $("healthWrap");
    if (v26.healthOpen && wrap && !wrap.contains(e.target)) v26ToggleHealth(false);
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && v26.healthOpen) v26ToggleHealth(false); });
  $("healthResyncBtn")?.addEventListener("click", () => v26HealthAction("healthResyncBtn", "/api/devices/resync", (res) => {
    const devs = res.devices || [];
    const good = devs.filter((d) => d.enabled !== false && deviceIsDirect(d)).length;
    return { ok: !!res.ok && devs.length > 0 && good === devs.length, text: "Re-synced " + good + "/" + devs.length + " RGB devices." };
  }));
  $("healthFavoriteBtn")?.addEventListener("click", () => v26HealthAction("healthFavoriteBtn", "/api/favorite/apply", (res) => {
    const fav = res.favorite || {};
    return { ok: res.ok !== false, text: "Back to your favorite look" + (fav.name ? ": " + fav.name : "") + "." };
  }));
  $("healthReconnectBtn")?.addEventListener("click", () => v26HealthAction("healthReconnectBtn", "/api/openrgb/reconnect", (res) => {
    return { ok: !!res.ok, text: res.ok
      ? "OpenRGB reconnected - " + res.direct_count + "/" + res.device_count + " RGB devices in Direct mode."
      : "OpenRGB did not respond. Try again in a moment." };
  }));
  v26LoadControls();
  v26LoadHealth();
  setInterval(() => { if (!v26.healthOpen) v26LoadHealth(); }, 15000);
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initV26);
else initV26();

// ---------------------------------------------------------------- v2.7: Game Mode & Auto-Recovery UI
const v27 = { active: false, busy: false, previousLabel: null };

function v27ReasonLabel(reason) {
  if (reason === "sleep_wake") return "Sleep / Wake";
  if (reason === "openrgb_disconnect") return "OpenRGB Reconnect";
  if (reason === "device_drop") return "Device Drop";
  return String(reason || "Auto-Recovery");
}

function v27ShortTime(iso) {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    if (!isNaN(d.getTime())) {
      return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    }
  } catch (e) {}
  return String(iso).slice(11, 16);
}

function v27PaintGameMode(state) {
  const gm = (state && state.game_mode) || {};
  const active = !!gm.active;
  v27.active = active;
  const fallbackName = (state && state.favorite && state.favorite.name) || "Christmas Eve";
  const prevLabel = gm.previous_label || fallbackName;
  v27.previousLabel = prevLabel;

  const btn = $("gameModeBtn");
  const icon = $("gameModeIcon");
  const text = $("gameModeBtnText");
  const pill = $("gameModePill");
  const sub = $("gameModeSublabel");

  if (btn) btn.classList.toggle("active", active);
  if (icon) icon.textContent = active ? "\u21A9" : "\uD83C\uDFAE";
  if (text) text.textContent = active ? "Back to Normal" : "Game Mode";
  if (pill) pill.classList.toggle("hidden", !active);
  if (sub) sub.textContent = active ? ("Restore " + prevLabel) : "Vivid Screen Sync";
}

async function v27ToggleGameMode() {
  const btn = $("gameModeBtn");
  if (!btn || v27.busy) return;
  v27.busy = true;
  btn.disabled = true;
  try {
    const target = !v27.active;
    const res = await api("/api/game-mode", {
      method: "POST",
      body: JSON.stringify({ enabled: target }),
    });
    if (res && res.state) {
      applyState(res.state);
    } else {
      await pollState();
    }
  } catch (e) {
    console.warn("Game Mode toggle failed:", e);
  } finally {
    v27.busy = false;
    btn.disabled = false;
  }
}

function v27RenderRecovery(rec) {
  const list = $("healthRecoveryList");
  if (!list) return;
  const events = (rec && Array.isArray(rec.recent_events)) ? rec.recent_events.slice(0, 3) : [];
  list.innerHTML = "";
  if (!events.length) {
    const li = document.createElement("li");
    li.className = "hint";
    li.textContent = "No drops \u2014 all lights steady";
    list.appendChild(li);
    return;
  }
  for (const ev of events) {
    const li = document.createElement("li");
    li.className = ev.ok ? "ok" : "bad";
    const when = v27ShortTime(ev.timestamp);
    const look = ev.restored_look ? (" \u00b7 " + ev.restored_look) : "";
    li.innerHTML =
      '<span class="rec-dot"></span><span><span class="rec-main">' +
      escHtml(v27ReasonLabel(ev.reason)) + "</span> (" +
      escHtml(String(ev.devices_before)) + " \u2192 " + escHtml(String(ev.devices_after)) + " RGB" +
      escHtml(look) + ")" + (when ? " \u00b7 " + escHtml(when) : "") + "</span>";
    list.appendChild(li);
  }
}

const _renderStateV27 = renderState;
renderState = function (state) {
  _renderStateV27(state);
  try { v27PaintGameMode(state); } catch (e) { console.error(e); }
};
function applyState(state) {
  return renderState(state);
}

const _v26RenderHealthBase = v26RenderHealth;
v26RenderHealth = function (h) {
  _v26RenderHealthBase(h);
  v27RenderRecovery(h && h.recovery);
};

function initV27() {
  $("gameModeBtn")?.addEventListener("click", v27ToggleGameMode);
  if (typeof lastState !== "undefined" && lastState) v27PaintGameMode(lastState);
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initV27);
else initV27();

// ---------------------------------------------------------------- v2.8: Status Lighting
const v28Status = {
  map: {
    syswatch_alert: { toggle: "statusSyswatchToggle", test: "statusSyswatchTest", state: "statusSyswatchState" },
    hub_sync: { toggle: "statusHubToggle", test: "statusHubTest", state: "statusHubState" },
  },
};

function v28RenderStatus(data) {
  if (!data || !data.events) return;
  for (const [ev, ids] of Object.entries(v28Status.map)) {
    const info = data.events[ev] || {};
    const btn = $(ids.toggle);
    const st = $(ids.state);
    if (btn) {
      btn.textContent = info.enabled ? "On" : "Off";
      btn.setAttribute("aria-pressed", info.enabled ? "true" : "false");
      btn.dataset.enabled = info.enabled ? "1" : "0";
    }
    if (st) st.textContent = info.status || (info.reachable ? "Ready" : "Waiting for local service");
  }
}

async function v28LoadStatus() {
  try {
    v28RenderStatus(await api("/api/status-lighting"));
  } catch (e) { console.error(e); }
}

async function v28Toggle(ev) {
  const btn = $(v28Status.map[ev].toggle);
  const next = !(btn && btn.dataset.enabled === "1");
  try {
    const body = { events: {} };
    body.events[ev] = { enabled: next };
    v28RenderStatus(await api("/api/status-lighting", { method: "POST", body: JSON.stringify(body) }));
  } catch (e) {
    const out = $("statusLightingResult");
    if (out) out.textContent = "Could not save that setting.";
  }
}

async function v28Test(ev) {
  const out = $("statusLightingResult");
  const btn = $(v28Status.map[ev].test);
  if (btn) btn.disabled = true;
  if (out) out.textContent = ev === "hub_sync" ? "Flashing bright emerald green..." : "Pulsing bright crimson and amber...";
  try {
    const res = await api("/api/status-lighting/test", { method: "POST", body: JSON.stringify({ event: ev }) });
    const wait = Math.round(((res.duration_s || 3) + 0.4) * 1000);
    setTimeout(() => {
      const back = res.restores_to || {};
      if (out) out.textContent = "Done. Your lights went back to " + (back.mode === "theme" ? (back.theme_id || "your theme") : (back.mode || "your lighting")) + ".";
      if (btn) btn.disabled = false;
      v28LoadStatus();
    }, wait);
  } catch (e) {
    if (out) out.textContent = "Test failed.";
    if (btn) btn.disabled = false;
  }
}

function bindV28() {
  $("statusSyswatchToggle")?.addEventListener("click", () => v28Toggle("syswatch_alert"));
  $("statusHubToggle")?.addEventListener("click", () => v28Toggle("hub_sync"));
  $("statusSyswatchTest")?.addEventListener("click", () => v28Test("syswatch_alert"));
  $("statusHubTest")?.addEventListener("click", () => v28Test("hub_sync"));
  v28LoadStatus();
  setInterval(v28LoadStatus, 4000);
}
bindV28();


// ---------------------------------------------------------------- v2.9: Scenes + Away Mode
const v29 = { scenes: [], awayDirty: false };

function renderSceneActive(activeId) {
  document.querySelectorAll("#sceneGrid .scene-btn").forEach((b) => {
    const on = b.dataset.id === activeId;
    b.classList.toggle("active", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
  });
  const txt = $("scenesActiveText");
  if (txt) {
    const sc = v29.scenes.find((x) => x.id === activeId);
    txt.textContent = sc ? "Active: " + sc.name : "Bright, cohesive one-tap scenes for any time of day";
  }
}

async function loadScenes() {
  const grid = $("sceneGrid");
  if (!grid) return;
  try {
    const res = await api("/api/scenes");
    v29.scenes = res.scenes || [];
    grid.innerHTML = "";
    for (const sc of v29.scenes) {
      const b = document.createElement("button");
      b.className = "scene-btn";
      b.dataset.id = sc.id;
      b.title = sc.description || sc.name;
      const sw = (sc.swatches || []).map((c) => '<i style="background:' + escHtml(c) + '"></i>').join("");
      b.innerHTML = '<span class="s-active-tag">ACTIVE</span><span class="s-icon">' + escHtml(sc.icon || "") + "</span>" +
        '<span class="s-name">' + escHtml(sc.name) + '</span><span class="s-desc">' + escHtml(sc.description || "") + "</span>" +
        '<span class="s-swatches">' + sw + "</span>";
      b.addEventListener("click", async () => {
        try {
          const r = await api("/api/scenes/apply", { method: "POST", body: JSON.stringify({ scene: sc.id }) });
          renderSceneActive(r.active ?? null);
          if (typeof pollState === "function") pollState();
          loadSchedule(false);
        } catch (e) { console.error("Scene failed", e); }
      });
      grid.appendChild(b);
    }
    renderSceneActive(res.active ?? null);
    if (typeof v30DecorateCustomScenes === "function") v30DecorateCustomScenes();
  } catch (e) { console.error(e); }
}

function renderAwayMode(res) {
  const pill = $("awayModePill");
  if (!pill) return;
  pill.textContent = res.enabled ? (res.active ? "Away" : "On") : "Off";
  pill.className = "status-pill " + (res.enabled ? "on" : "off");
  const t = $("awayModeToggle");
  if (t && document.activeElement !== t) t.checked = !!res.enabled;
  const inp = $("awayIdleMinutes");
  if (inp && document.activeElement !== inp && !v29.awayDirty) inp.value = res.idle_minutes ?? 10;
  $("awayModeStatus").textContent = res.status_text || (res.enabled ? "Watching" : "Off");
}

async function loadAwayMode() {
  if (!$("awayModeCard")) return;
  try { renderAwayMode(await api("/api/away-mode")); } catch (e) { console.error(e); }
}

async function saveAwayMode(payload) {
  const out = $("awayModeResult");
  try {
    const res = await api("/api/away-mode", { method: "POST", body: JSON.stringify(payload) });
    v29.awayDirty = false;
    renderAwayMode(res);
    if (out) { out.textContent = "Saved."; setTimeout(() => { out.textContent = ""; }, 2000); }
  } catch (e) {
    if (out) out.textContent = "Please choose 1 to 120 minutes.";
    loadAwayMode();
  }
}

function bindV29() {
  loadScenes();
  setInterval(loadScenes, 15000);
  $("awayModeToggle")?.addEventListener("change", (e) => saveAwayMode({ enabled: e.target.checked }));
  const inp = $("awayIdleMinutes");
  if (inp) {
    inp.addEventListener("input", () => { v29.awayDirty = true; });
    inp.addEventListener("change", () => {
      const v = parseInt(inp.value, 10);
      if (!Number.isFinite(v)) { loadAwayMode(); return; }
      saveAwayMode({ idle_minutes: Math.max(1, Math.min(120, v)) });
    });
  }
  loadAwayMode();
  setInterval(loadAwayMode, 5000);
}
bindV29();

// ---------------------------------------------------------------- v3.0: Custom Scene Editor + Live Preview + Undo
const v30 = {
  open: false, editingId: null, swatches: [], effect: "wave", two: true,
  debounce: null, heartbeat: null, busy: false, lastAnalysis: null, pending: null,
};

function v30SwatchButtons(containerId, which) {
  const box = $(containerId);
  if (!box) return;
  box.innerHTML = "";
  for (const sw of v30.swatches) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "se-swatch";
    b.style.background = sw.hex;
    b.title = sw.name;
    b.setAttribute("aria-label", sw.name);
    b.addEventListener("click", () => {
      const inp = $(which === 1 ? "seColor1" : "seColor2");
      if (inp) inp.value = sw.hex;
      if (which === 2 && $("seTwoColors")) $("seTwoColors").checked = true;
      v30QueuePreview();
    });
    box.appendChild(b);
  }
}

function v30Draft() {
  const two = $("seTwoColors") ? $("seTwoColors").checked : true;
  return {
    color1: ($("seColor1")?.value || "#FF1744").toUpperCase(),
    color2: two ? ($("seColor2")?.value || "#00E676").toUpperCase() : null,
    two_colors: two,
    effect: v30.effect,
    speed: parseFloat($("seSpeed")?.value || "0.4"),
    brightness: parseInt($("seBrightness")?.value || "100", 10),
  };
}

function v30RenderControls() {
  document.querySelectorAll(".se-effect").forEach((b) => b.classList.toggle("active", b.dataset.effect === v30.effect));
  const sr = $("seSpeedRow");
  if (sr) sr.style.display = v30.effect === "wave" ? "" : "none";
  const two = $("seTwoColors")?.checked;
  if ($("seColor2")) $("seColor2").disabled = !two;
  const sw2 = $("seSwatches2");
  if (sw2) sw2.style.opacity = two ? "1" : "0.4";
  if ($("seSpeedVal")) $("seSpeedVal").textContent = parseFloat($("seSpeed")?.value || "0.4").toFixed(2);
  if ($("seBrightnessVal")) $("seBrightnessVal").textContent = ($("seBrightness")?.value || "100") + "%";
}

function v30ApplyStatus(res) {
  if (!res) return;
  const undo = $("seUndoBtn");
  if (undo) undo.disabled = !res.can_undo;
  const redo = $("seRedoBtn");
  if (redo) redo.disabled = !res.can_redo;
  const a = res.analysis;
  if (a) {
    v30.lastAnalysis = a;
    const bn = $("seBrightened");
    if (bn) bn.hidden = !a.brightened;
    // Show the brightened colors in the pickers so what you see is what is saved.
    if (a.brightened) {
      if ($("seColor1") && a.color1) $("seColor1").value = a.color1.toLowerCase();
      if ($("seColor2") && a.color2 && $("seTwoColors")?.checked) $("seColor2").value = a.color2.toLowerCase();
    }
    const w = $("seWarning");
    const warns = (a.warnings || []).filter((x) => x.kind !== "brightness_floor");
    if (w) {
      w.hidden = warns.length === 0;
      if ($("seWarningText")) $("seWarningText").textContent = warns.map((x) => x.message).join(" ");
      const sb = $("seSuggestBtn");
      if (sb) {
        if (a.suggestion) {
          sb.hidden = false;
          sb.textContent = a.suggestion.label || "Try this instead";
          sb.style.borderColor = a.suggestion.hex;
          sb.dataset.hex = a.suggestion.hex;
        } else {
          sb.hidden = true;
        }
      }
    }
  }
  if (res.draft) {
    v30.effect = res.draft.effect === "steady" ? "steady" : "wave";
    if ($("seSpeed") && document.activeElement !== $("seSpeed")) $("seSpeed").value = res.draft.speed;
    if ($("seBrightness") && document.activeElement !== $("seBrightness")) $("seBrightness").value = res.draft.brightness;
    v30RenderControls();
  }
}

function v30SendPreview() {
  if (!v30.open) return Promise.resolve();
  const draft = v30Draft();
  return v32EditorQueue(async () => {
    if (!v30.open) return;
    try {
      const res = await api("/api/editor/preview", { method: "POST", body: JSON.stringify(draft) });
      v30ApplyStatus(res);
      if (typeof pollState === "function") pollState();
    } catch (e) { console.error("Preview failed", e); }
  });
}

function v30QueuePreview() {
  v30RenderControls();
  clearTimeout(v30.debounce);
  v30.debounce = setTimeout(() => { v30.debounce = null; v30SendPreview(); }, 130); // debounced so OpenRGB is not flooded
}

function v30FillFromScene(sc) {
  if (!sc) return;
  if ($("seColor1")) $("seColor1").value = (sc.color1 || "#FF1744").toLowerCase();
  if ($("seColor2")) $("seColor2").value = (sc.color2 || sc.color1 || "#00E676").toLowerCase();
  if ($("seTwoColors")) $("seTwoColors").checked = (sc.color2 || sc.color1) !== sc.color1;
  v30.effect = sc.effect === "steady" ? "steady" : "wave";
  if ($("seSpeed")) $("seSpeed").value = sc.speed ?? 0.4;
  if ($("seBrightness")) $("seBrightness").value = Math.max(60, sc.brightness ?? 100);
  if ($("seName")) $("seName").value = sc.name || "";
}

async function openSceneEditor(scene) {
  const panel = $("sceneEditor");
  if (!panel) return;
  try {
    const begin = await api("/api/editor/begin", { method: "POST", body: "{}" });
    v30.open = true;
    v30.editingId = scene && scene.custom ? scene.custom_id : null;
    panel.hidden = false;
    if ($("sceneEditorTitle")) $("sceneEditorTitle").textContent = v30.editingId ? "Edit Custom Scene" : "Create a Custom Scene";
    if ($("seSaveBtn")) $("seSaveBtn").innerHTML = v30.editingId ? "&#128190; Save Changes" : "&#128190; Save as Scene";
    if (scene && scene.custom) {
      v30FillFromScene(scene);
    } else if (begin.draft) {
      v30FillFromScene(Object.assign({}, begin.draft, { name: "" }));
    }
    v30RenderControls();
    v30ApplyStatus(begin);
    if (scene && scene.custom) await v30SendPreview();
    clearInterval(v30.heartbeat);
    v30.heartbeat = setInterval(async () => {
      if (!v30.open) return;
      try { await api("/api/editor/heartbeat", { method: "POST", body: "{}" }); } catch (e) { /* ignore */ }
    }, 15000);
    if ($("seStatus")) $("seStatus").textContent = "Live preview is on. Cancel puts your lights back exactly as they were.";
    panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (e) { console.error("Open editor failed", e); }
}

function v30ClosePanel() {
  v30.open = false;
  clearInterval(v30.heartbeat);
  clearTimeout(v30.debounce);
  const panel = $("sceneEditor");
  if (panel) panel.hidden = true;
}

async function v30Cancel() {
  try {
    await v32EditorChain;
    await api("/api/editor/cancel", { method: "POST", body: "{}" });
  } catch (e) { console.error(e); }
  v30ClosePanel();
  if (typeof pollState === "function") pollState();
  loadScenes();
}

function v30Undo() {
  return v32EditorStep("undo");
}

function v30Redo() {
  return v32EditorStep("redo");
}

async function v30Save() {
  const name = ($("seName")?.value || "").trim();
  const out = $("seStatus");
  if (!name) { if (out) out.textContent = "Please type a name for your scene."; $("seName")?.focus(); return; }
  const d = v30Draft();
  const body = { name, color1: d.color1, color2: d.two_colors ? d.color2 : d.color1, effect: d.effect, speed: d.speed, brightness: d.brightness };
  try {
    let res;
    if (v30.debounce) { clearTimeout(v30.debounce); v30.debounce = null; v30SendPreview(); }
    await v32EditorChain;
    if (v30.editingId) {
      res = await api("/api/scenes/custom/" + encodeURIComponent(v30.editingId), { method: "PUT", body: JSON.stringify(body) });
    } else {
      res = await api("/api/scenes/custom", { method: "POST", body: JSON.stringify(body) });
    }
    await api("/api/editor/commit", { method: "POST", body: "{}" });
    v30ClosePanel();
    const warn = (res.warnings || []).map((w) => w.message).join(" ");
    loadScenes();
    loadSchedule(false);
    if (typeof pollState === "function") pollState();
    if (warn) console.info("Scene saved with note:", warn);
  } catch (e) {
    if (out) out.textContent = (e && e.message) ? String(e.message) : "Could not save the scene.";
  }
}

async function v30DeleteScene(sc) {
  if (!confirm('Delete the custom scene "' + sc.name + '"? You can restore it from Recently Deleted for 30 days.')) return;
  try {
    const res = await api("/api/scenes/custom/" + encodeURIComponent(sc.custom_id), { method: "DELETE" });
    if (res.warnings && res.warnings.length) alert(res.warnings.join("\n"));
    loadScenes();
    loadSchedule(false);
    refreshFavorite();
  } catch (e) { console.error(e); }
}

async function v30RenameScene(sc) {
  const name = prompt("New name for this scene:", sc.name);
  if (name === null) return;
  const clean = name.trim();
  if (!clean || clean === sc.name) return;
  try {
    await api("/api/scenes/custom/" + encodeURIComponent(sc.custom_id), { method: "PUT", body: JSON.stringify({ name: clean }) });
    loadScenes();
    loadSchedule(false);
    refreshFavorite();
  } catch (e) { alert("Could not rename: " + (e && e.message ? e.message : e)); }
}

async function v30StarScene(sc) {
  try {
    await api("/api/favorite", { method: "POST", body: JSON.stringify({ preset: sc.favorite ? null : sc.value }) });
    refreshFavorite();
    loadScenes();
  } catch (e) { console.error(e); }
}

function v30DecorateCustomScenes() {
  v31DecorateBuiltinScenes();
  // Called after loadScenes renders the grid: add Edit / Rename / Delete / Star to custom scene buttons.
  for (const sc of v29.scenes) {
    if (!sc.custom) continue;
    const btn = document.querySelector('#sceneGrid .scene-btn[data-id="' + sc.id + '"]');
    if (!btn || btn.parentElement.classList.contains("scene-custom-wrap")) continue;
    const wrap = document.createElement("div");
    wrap.className = "scene-custom-wrap";
    btn.parentNode.insertBefore(wrap, btn);
    wrap.appendChild(btn);
    btn.classList.add("custom");
    const tools = document.createElement("div");
    tools.className = "scene-tools";
    const mk = (label, title, fn) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "btn btn-small scene-tool";
      b.innerHTML = label;
      b.title = title;
      b.addEventListener("click", (ev) => { ev.stopPropagation(); fn(); });
      return b;
    };
    tools.appendChild(mk(sc.favorite ? "&#9733;" : "&#9734;", sc.favorite ? "Your favorite. Click to go back to Christmas Eve." : "Make this your Favorite Look", () => v30StarScene(sc)));
    tools.appendChild(mk("&#9998; Edit", "Edit colors, effect and brightness with live preview", () => openSceneEditor(sc)));
    tools.appendChild(v31DuplicateButton(sc.id, sc.name));
    tools.appendChild(mk("Rename", "Rename this scene", () => v30RenameScene(sc)));
    tools.appendChild(mk("&#128465;", "Delete this scene", () => v30DeleteScene(sc)));
    wrap.appendChild(tools);
  }
}

function bindV30() {
  if (!$("sceneEditor")) return;
  api("/api/scenes").then((res) => {
    v30.swatches = res.swatches || [];
    v30SwatchButtons("seSwatches1", 1);
    v30SwatchButtons("seSwatches2", 2);
    // A reload while editing: the server still holds the pre-edit snapshot; restore it now.
    if (res.editor && res.editor.active) {
      api("/api/editor/cancel", { method: "POST", body: "{}" }).then(() => { if (typeof pollState === "function") pollState(); }).catch(() => {});
    }
  }).catch(() => {});
  $("sceneEditorOpenBtn")?.addEventListener("click", () => openSceneEditor(null));
  ["seColor1", "seColor2"].forEach((id) => $(id)?.addEventListener("input", v30QueuePreview));
  $("seTwoColors")?.addEventListener("change", v30QueuePreview);
  $("seSpeed")?.addEventListener("input", v30QueuePreview);
  $("seBrightness")?.addEventListener("input", v30QueuePreview);
  document.querySelectorAll(".se-effect").forEach((b) => b.addEventListener("click", () => { v30.effect = b.dataset.effect; v30QueuePreview(); }));
  $("seSuggestBtn")?.addEventListener("click", () => {
    const hex = $("seSuggestBtn").dataset.hex;
    if (!hex) return;
    if ($("seTwoColors")) $("seTwoColors").checked = true;
    if ($("seColor2")) $("seColor2").value = hex.toLowerCase();
    v30QueuePreview();
  });
  $("seUndoBtn")?.addEventListener("click", v30Undo);
  $("seCancelBtn")?.addEventListener("click", v30Cancel);
  $("seSaveBtn")?.addEventListener("click", v30Save);
  window.addEventListener("pagehide", () => {
    if (v30.open && navigator.sendBeacon) {
      try { navigator.sendBeacon("/api/editor/cancel", new Blob(["{}"], { type: "application/json" })); } catch (e) { /* ignore */ }
    }
  });
  // If the server auto-cancelled (timeout), close the panel.
  setInterval(async () => {
    if (!v30.open) return;
    try {
      const st = await api("/api/editor");
      if (!st.active) { v30ClosePanel(); loadScenes(); }
    } catch (e) { /* ignore */ }
  }, 10000);
}
bindV30();


// ---------------------------------------------------------------- v3.1: Duplicate Scenes + Missing Device Helper
let v31Duplicating = false;

async function v31Duplicate(ref) {
  if (v31Duplicating) return;
  v31Duplicating = true;
  try {
    if (v30.open && v30.debounce) {
      clearTimeout(v30.debounce);
      v30.debounce = null;
    }
    const res = await api("/api/scenes/" + encodeURIComponent(ref) + "/duplicate", { method: "POST" });
    await loadScenes();
    try { loadSchedule(false); } catch (e) { /* schedule panel may be unavailable */ }
    await openSceneEditor(res.scene);
    if ($("seStatus") && v30.open) {
      $("seStatus").textContent = 'Created "' + res.scene.name + '". Live preview is on. Cancel restores your previous lights and keeps this copy saved.';
    }
  } catch (e) {
    alert("Could not duplicate this scene. If you already have 40 custom scenes, delete one and try again. (" + (e && e.message ? e.message : e) + ")");
  } finally {
    v31Duplicating = false;
  }
}

function v31DuplicateButton(ref, name) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "btn btn-small scene-tool scene-duplicate";
  b.textContent = "Duplicate";
  b.title = 'Make an editable copy of "' + name + '"';
  b.setAttribute("aria-label", "Duplicate " + name);
  b.addEventListener("click", (ev) => { ev.preventDefault(); ev.stopPropagation(); v31Duplicate(ref); });
  return b;
}

function v31DecorateBuiltinScenes() {
  for (const sc of v29.scenes) {
    if (sc.custom) continue;
    const btn = Array.from(document.querySelectorAll("#sceneGrid .scene-btn")).find((b) => b.dataset.id === sc.id);
    if (!btn || btn.parentElement.classList.contains("scene-custom-wrap")) continue;
    const wrap = document.createElement("div");
    wrap.className = "scene-custom-wrap";
    btn.parentNode.insertBefore(wrap, btn);
    wrap.appendChild(btn);
    const tools = document.createElement("div");
    tools.className = "scene-tools";
    tools.appendChild(v31DuplicateButton(sc.id, sc.name));
    wrap.appendChild(tools);
  }
}

function v31DecorateQuickPresets() {
  document.querySelectorAll("#quickGrid > .quick-btn").forEach((btn) => {
    const q = (v22.quick || []).find((x) => x.id === btn.dataset.id);
    if (!q) return;
    const wrap = document.createElement("div");
    wrap.className = "scene-custom-wrap";
    btn.parentNode.insertBefore(wrap, btn);
    wrap.appendChild(btn);
    btn.style.width = "100%";
    btn.style.flex = "1";
    const tools = document.createElement("div");
    tools.className = "scene-tools";
    tools.appendChild(v31DuplicateButton("quick:" + q.id, q.name));
    wrap.appendChild(tools);
  });
}

const v31 = { busy: false, signature: "", data: null, sequence: 0, timer: null };

function v31LastSeen(value) {
  if (!value) return "Last seen: time unknown";
  const d = new Date(value);
  if (isNaN(d.getTime())) return "Last seen: time unknown";
  const secs = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
  let rel = "just now";
  if (secs >= 86400) { const n = Math.floor(secs / 86400); rel = n + (n === 1 ? " day ago" : " days ago"); }
  else if (secs >= 3600) { const n = Math.floor(secs / 3600); rel = n + (n === 1 ? " hour ago" : " hours ago"); }
  else if (secs >= 60) { const n = Math.floor(secs / 60); rel = n + (n === 1 ? " minute ago" : " minutes ago"); }
  const local = d.toLocaleString("en-US", {
    timeZone: "America/Chicago", month: "short", day: "numeric", hour: "numeric", minute: "2-digit"
  });
  return "Last seen " + rel + " (" + local + " CT)";
}

function v31Message(text) {
  const el = $("missingCheckResult");
  if (!el) return;
  el.textContent = text;
  el.hidden = !text;
}

function v31RenderMissing(data, force) {
  const box = $("missingDevices");
  const list = $("missingDeviceList");
  if (!box || !list || !data) return;
  v31.data = data;
  const missing = data.missing || [];
  box.hidden = missing.length === 0;
  const signature = JSON.stringify(missing.map((d) => [d.id, d.name, d.last_seen, d.usb_present, d.steps])) + "|" + v31.busy;
  if (!force && signature === v31.signature) {
    list.querySelectorAll(".missing-last-seen").forEach((el) => { el.textContent = v31LastSeen(el.dataset.seen); });
    return;
  }
  v31.signature = signature;
  list.innerHTML = "";
  for (const d of missing) {
    const card = document.createElement("div");
    card.className = "missing-device-card";
    card.dataset.id = d.id;
    const meta = [d.vendor, d.vid_pid].filter(Boolean).join(" \u00b7 ");
    let usb = "";
    if (d.usb_present === true) usb = "<p class=\"hint\">Windows can see this device's USB connection. Click Re-Sync to reconnect its lights.</p>";
    else if (d.usb_present === false) usb = '<p class="hint">Windows cannot see this device\'s USB connection right now.</p>';
    card.innerHTML =
      '<div class="missing-device-head"><strong>' + escHtml(d.name) + '</strong><span class="missing-badge">Missing</span></div>' +
      '<p>' + escHtml(d.message || "Lighter can't find this device right now.") + '</p>' +
      '<p class="missing-last-seen" data-seen="' + escHtml(d.last_seen || "") + '">' + escHtml(v31LastSeen(d.last_seen)) + '</p>' +
      (meta ? '<p class="hint">' + escHtml(meta) + '</p>' : "") + usb +
      '<ol>' + (d.steps || []).map((s) => "<li>" + escHtml(s) + "</li>").join("") + "</ol>" +
      '<div class="missing-actions"><button type="button" class="btn btn-small btn-primary missing-check"' + (v31.busy ? " disabled" : "") + '>' +
      (v31.busy ? "Checking\u2026" : "Check Again") + '</button>' +
      '<button type="button" class="btn btn-small missing-resync"' + (v31.busy ? " disabled" : "") + '>Re-Sync</button>' +
      '<button type="button" class="btn btn-small missing-forget"' + (v31.busy ? " disabled" : "") + ' title="Stop showing this device as missing">Forget this device</button></div>';
    card.querySelector(".missing-check").addEventListener("click", v31CheckAgain);
    card.querySelector(".missing-resync").addEventListener("click", async () => {
      v31.busy = true;
      v31RenderMissing(v31.data, true);
      try {
        await api("/api/devices/resync", { method: "POST", body: "{}" });
        await v31LoadMissing();
        if (typeof pollState === "function") pollState();
        v31Message("Re-Sync finished.");
      } catch (e) { v31Message("Re-Sync failed. Please try again."); }
      finally { v31.busy = false; await v31LoadMissing(true); }
    });
    card.querySelector(".missing-forget").addEventListener("click", async () => {
      if (!confirm('Forget "' + d.name + '"? Lighter will stop showing it as missing. If you connect it again, Lighter will remember it again.')) return;
      v31.busy = true;
      try {
        const res = await api("/api/devices/forget", { method: "POST", body: JSON.stringify({ id: d.id }) });
        v31.sequence++;
        v31.busy = false;
        v31RenderMissing(res, true);
        v31Message('Forgot "' + d.name + '".');
        v26LoadHealth();
      } catch (e) { v31Message("Could not forget this device. Please try again."); }
      finally { v31.busy = false; v31RenderMissing(v31.data, true); }
    });
    list.appendChild(card);
  }
}

async function v31LoadMissing(force) {
  if (v31.busy && !force) return;
  const seq = ++v31.sequence;
  try {
    const data = await api("/api/devices/missing");
    if (seq === v31.sequence) v31RenderMissing(data, !!force);
  } catch (e) { console.error("Missing device status failed", e); }
}

async function v31CheckAgain() {
  if (v31.busy) return;
  v31.busy = true;
  v31.sequence++;
  v31RenderMissing(v31.data, true);
  v31Message("Checking OpenRGB and USB connections\u2026");
  try {
    const data = await api("/api/devices/check-again", { method: "POST", body: "{}" });
    v31.busy = false;
    v31.sequence++;
    v31RenderMissing(data, true);
    v31Message((data.message || "Check finished.") + (data.error ? " " + data.error : ""));
    v26LoadHealth();
    if (data.pending && data.pending.length) {
      clearTimeout(v31.timer);
      v31.timer = setTimeout(async () => {
        await v31LoadMissing(true);
        const left = v31.data ? v31.data.missing_count : 0;
        v31Message(left ? "Check finished. " + left + (left === 1 ? " device is still missing." : " devices are still missing.")
                        : "Check finished. All known RGB devices are connected.");
        v26LoadHealth();
      }, ((data.debounce_seconds || 6) + 1) * 1000);
    }
  } catch (e) {
    v31Message("Could not check devices. Please try again.");
  } finally {
    v31.busy = false;
    v31RenderMissing(v31.data, true);
  }
}

const _v31RenderHealth = v26RenderHealth;
v26RenderHealth = function (h) {
  _v31RenderHealth(h);
  const section = $("healthMissingSection");
  const list = $("healthMissingList");
  const missing = (h && h.missing_devices) || [];
  if (section && list) {
    section.hidden = missing.length === 0;
    list.innerHTML = "";
    for (const d of missing) {
      const li = document.createElement("li");
      li.className = "bad";
      const a = document.createElement("a");
      a.href = "#deviceStripCard";
      a.textContent = d.name;
      a.addEventListener("click", () => { if (typeof v26ToggleHealth === "function") v26ToggleHealth(false); });
      const span = document.createElement("span");
      span.appendChild(a);
      span.appendChild(document.createTextNode(" \u2014 " + v31LastSeen(d.last_seen)));
      li.appendChild(span);
      list.appendChild(li);
    }
  }
};

const _v31RenderRecovery = v27RenderRecovery;
v27RenderRecovery = function (rec) {
  _v31RenderRecovery(rec);
  const list = $("healthRecoveryList");
  const events = (rec && Array.isArray(rec.recent_events)) ? rec.recent_events.slice(0, 3) : [];
  if (!list) return;
  Array.from(list.children).forEach((li, i) => {
    const ev = events[i];
    if (!ev || (ev.event !== "device_missing" && ev.event !== "device_back")) return;
    const when = v27ShortTime(ev.timestamp);
    li.innerHTML = '<span class="rec-dot"></span><span><span class="rec-main">' +
      escHtml(ev.device + (ev.event === "device_missing" ? " is missing" : " is back online")) +
      "</span>" + (when ? " \u00b7 " + escHtml(when) : "") + "</span>";
  });
};

function initV31() {
  v31LoadMissing();
  setInterval(() => { if (!document.hidden) v31LoadMissing(); }, 4000);
}
if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initV31);
else initV31();


// ---------------------------------------------------------------- v3.2: Redo, scene history, Recently Deleted
const v32 = { busy: false, deletedSig: "", prompts: [], refreshSeq: 0, timer: null, history: null };

async function v32Request(path, method = "POST", body) {
  const options = { method, headers: { "Content-Type": "application/json" } };
  if (method !== "GET" && method !== "DELETE") options.body = JSON.stringify(body || {});
  const res = await fetch(path, options);
  let data = {};
  try { data = await res.json(); } catch (e) { /* empty response */ }
  if (!res.ok) {
    const detail = data && data.detail;
    throw new Error(typeof detail === "string" ? detail : "HTTP " + res.status);
  }
  return data;
}

function v32Message(text, warning = false) {
  const el = $("sceneHistoryStatus");
  if (!el) return;
  el.textContent = text || "";
  el.classList.toggle("warning", !!warning);
}

function v32RenderHistory(h) {
  if (!h) return;
  v32.history = h;
  [["historyUndoBtn", "↶ ", h.can_undo, h.undo_label, "Undo"],
   ["historyRedoBtn", "↷ ", h.can_redo, h.redo_label, "Redo"]].forEach(([id, icon, can, label, fallback]) => {
    const b = $(id);
    if (!b) return;
    b.disabled = v32.busy || !can;
    b.textContent = icon + (can ? label : fallback);
    b.title = can ? label : "Nothing to " + fallback.toLowerCase();
  });
}

function v32Ago(iso) {
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return "recently";
  const sec = Math.max(0, Math.floor((Date.now() - t) / 1000));
  if (sec < 60) return "just now";
  for (const [unit, size] of [["day", 86400], ["hour", 3600], ["minute", 60]]) {
    if (sec >= size) {
      const n = Math.floor(sec / size);
      return n + " " + unit + (n === 1 ? "" : "s") + " ago";
    }
  }
  return "just now";
}

function v32RenderDeleted(data) {
  const list = $("recentlyDeletedList");
  if (!list || !data) return;
  const items = data.deleted || [];
  if ($("recentlyDeletedCount")) $("recentlyDeletedCount").textContent = String(items.length);
  const rows = items.map((e) => e.name + ": " + (e.type === "custom_scene" ? "custom scene" : "saved look") + ", deleted " + v32Ago(e.deleted_at));
  const sig = JSON.stringify([items.map((e) => e.id), rows, v32.busy]);
  if (sig === v32.deletedSig) return;
  v32.deletedSig = sig;
  list.innerHTML = "";
  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "Nothing here. Deleted scenes and saved looks will appear here.";
    list.appendChild(empty);
    return;
  }
  items.forEach((e, i) => {
    const row = document.createElement("div");
    row.className = "recently-deleted-item";
    row.dataset.deletedId = e.id;
    const text = document.createElement("div");
    text.className = "recently-deleted-text";
    const main = document.createElement("span");
    main.textContent = rows[i];
    const sub = document.createElement("span");
    sub.className = "hint";
    const days = e.days_remaining ?? 30;
    sub.textContent = days <= 1 ? "Removed for good within a day" : "Kept for " + days + " more days";
    text.append(main, sub);
    const actions = document.createElement("div");
    actions.className = "recently-deleted-actions";
    const restore = document.createElement("button");
    restore.type = "button";
    restore.className = "btn btn-small btn-primary deleted-restore";
    restore.textContent = "Restore";
    restore.setAttribute("aria-label", "Restore " + e.name);
    restore.disabled = v32.busy;
    restore.addEventListener("click", () => v32Restore(e));
    const forever = document.createElement("button");
    forever.type = "button";
    forever.className = "btn btn-small deleted-forever";
    forever.textContent = "Delete forever";
    forever.setAttribute("aria-label", "Delete " + e.name + " forever");
    forever.disabled = v32.busy;
    forever.addEventListener("click", () => v32DeleteForever(e));
    actions.append(restore, forever);
    row.append(text, actions);
    list.appendChild(row);
  });
}

async function v32Refresh() {
  const seq = ++v32.refreshSeq;
  try {
    const [h, d] = await Promise.all([v32Request("/api/history", "GET"), v32Request("/api/deleted", "GET")]);
    if (seq !== v32.refreshSeq) return;
    v32RenderHistory(h);
    v32RenderDeleted(d);
  } catch (e) {
    v32Message("Could not load scene history. Refresh the page and try again.", true);
  }
}

function v32ScheduleRefresh() {
  clearTimeout(v32.timer);
  v32.timer = setTimeout(v32Refresh, 60);
}

async function v32RefreshAll() {
  await Promise.allSettled([loadScenes(), loadPresets(), loadSchedule(false), refreshFavorite()]);
  await v32Refresh();
}

async function v32Step(direction) {
  if (v32.busy) return;
  v32.busy = true;
  ["historyUndoBtn", "historyRedoBtn"].forEach((id) => { if ($(id)) $(id).disabled = true; });
  try {
    const endpoint = direction === "redo" ? "/api/history/redo" : "/api/history/undo";
    const res = await v32Request(endpoint, "POST", {});
    if (res.changed) {
      if (v30.open && v30.editingId) {
        const scenes = await v32Request("/api/scenes/custom", "GET");
        const exists = (scenes.custom_scenes || []).some((s) => s.custom_id === v30.editingId);
        if (!exists) await v30Cancel();
      }
      v32.prompts = [];
      v32RenderPrompt();
      const warnings = res.warnings || [];
      v32Message((direction === "undo" ? "Undid: " : "Redid: ") + res.label + (warnings.length ? ". " + warnings.join(" ") : ""), warnings.length > 0);
    } else {
      v32Message(direction === "undo" ? "Nothing to undo." : "Nothing to redo.");
    }
  } catch (e) {
    v32Message("Could not " + direction + ": " + e.message, true);
  } finally {
    v32.busy = false;
    await v32RefreshAll();
  }
}

function v32RenderPrompt() {
  const box = $("relinkPrompt");
  if (!box) return;
  const p = v32.prompts[0];
  box.hidden = !p;
  if (!p) return;
  $("relinkPromptTitle").textContent = "Restored " + p.name;
  $("relinkPromptText").textContent = p.message;
  $("relinkYes").disabled = false;
  $("relinkNo").disabled = false;
}

async function v32AnswerRelink(yes) {
  const p = v32.prompts[0];
  if (!p) return;
  $("relinkYes").disabled = true;
  $("relinkNo").disabled = true;
  try {
    const res = await v32Request("/api/deleted/" + encodeURIComponent(p.id) + "/restore", "POST", { relink: !!yes });
    v32.prompts.shift();
    const warnings = res.warnings || [];
    v32Message((yes ? "Put " + p.name + " back where it was used." : p.name + " was restored without changing your schedule or Favorite.") +
      (warnings.length ? " " + warnings.join(" ") : ""), warnings.length > 0);
  } catch (e) {
    v32Message("Could not update your schedule and Favorite: " + e.message, true);
  }
  v32RenderPrompt();
  await v32RefreshAll();
}

async function v32Restore(e) {
  if (v32.busy) return;
  v32.busy = true;
  try {
    const res = await v32Request("/api/deleted/" + encodeURIComponent(e.id) + "/restore", "POST", { relink: false });
    v32Message(res.renamed
      ? "Restored as " + res.name + " because you already have an item named " + e.name + "."
      : "Restored " + res.name + ".");
    if (res.relink_prompt && res.relink_prompt.needed) {
      v32.prompts.push({ id: e.id, name: res.name, message: res.relink_prompt.message });
      v32RenderPrompt();
    }
  } catch (err) {
    v32Message("Could not restore: " + err.message, true);
  } finally {
    v32.busy = false;
    await v32RefreshAll();
  }
}

async function v32DeleteForever(e) {
  if (v32.busy) return;
  if (!window.confirm('Delete "' + e.name + '" forever? You will not be able to restore it.')) return;
  v32.busy = true;
  try {
    await v32Request("/api/deleted/" + encodeURIComponent(e.id), "DELETE");
    v32Message("Deleted " + e.name + " forever.");
  } catch (err) {
    v32Message("Could not delete forever: " + err.message, true);
  } finally {
    v32.busy = false;
    await v32Refresh();
  }
}

async function v32RenameLook(p) {
  const name = window.prompt("New name for this saved look:", p.name);
  if (name === null) return;
  const clean = name.trim();
  if (!clean || clean === p.name) return;
  try {
    await v32Request("/api/presets/" + encodeURIComponent(p.name) + "/rename", "POST", { name: clean });
    v32Message("Renamed " + p.name + " to " + clean + ".");
    await v32RefreshAll();
  } catch (e) {
    window.alert("Could not rename: " + e.message);
  }
}

// Serialize editor previews, undo and redo so the lights and controls stay in sync.
let v32EditorChain = Promise.resolve();
function v32EditorQueue(fn) {
  const run = v32EditorChain.then(fn, fn);
  v32EditorChain = run.catch(() => {});
  return run;
}

function v32EditorStep(direction) {
  if (!v30.open) return Promise.resolve();
  if (v30.debounce) {
    clearTimeout(v30.debounce);
    v30.debounce = null;
    v30SendPreview();
  }
  return v32EditorQueue(async () => {
    if (!v30.open) return;
    try {
      const endpoint = direction === "redo" ? "/api/editor/redo" : "/api/editor/undo";
      const res = await api(endpoint, { method: "POST", body: "{}" });
      if (res.draft) {
        v30FillFromScene(Object.assign({}, res.draft, { name: $("seName")?.value || "" }));
        if ($("seSpeed")) $("seSpeed").value = res.draft.speed;
        if ($("seBrightness")) $("seBrightness").value = res.draft.brightness;
      }
      v30ApplyStatus(res);
      if (typeof pollState === "function") pollState();
    } catch (e) { console.error(e); }
  });
}

document.addEventListener("keydown", (e) => {
  if (!v30.open || e.defaultPrevented || e.altKey || !(e.ctrlKey || e.metaKey)) return;
  const panel = $("sceneEditor");
  const target = e.target;
  if (!panel || panel.hidden) return;
  const inside = panel.contains(target) || target === document.body || target === document.documentElement || target === document;
  if (!inside) return;
  if (target && (target.isContentEditable || target.tagName === "TEXTAREA" ||
      (target.tagName === "INPUT" && ["text", "search", "email", "number", ""].includes((target.getAttribute("type") || "").toLowerCase())))) {
    return; // Keep normal text editing in the scene name field.
  }
  const key = String(e.key || "").toLowerCase();
  if (key === "z" && !e.shiftKey) {
    e.preventDefault();
    v30Undo();
  } else if ((key === "y" && !e.shiftKey) || (key === "z" && e.shiftKey)) {
    e.preventDefault();
    v30Redo();
  }
});

function initV32() {
  $("seRedoBtn")?.addEventListener("click", v30Redo);
  $("historyUndoBtn")?.addEventListener("click", () => v32Step("undo"));
  $("historyRedoBtn")?.addEventListener("click", () => v32Step("redo"));
  $("relinkYes")?.addEventListener("click", () => v32AnswerRelink(true));
  $("relinkNo")?.addEventListener("click", () => v32AnswerRelink(false));
  v32Refresh();
  setInterval(() => { if (!document.hidden && !v32.busy) v32Refresh(); }, 5000);
}
if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initV32);
else initV32();
