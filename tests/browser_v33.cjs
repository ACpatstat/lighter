const assert = require("assert");
const fs = require("fs");

function loadPlaywright() {
  const candidates = [
    process.env.PLAYWRIGHT_MODULE, "playwright", "playwright-core",
    "/usr/local/lib/pnpm/5/.pnpm/playwright@1.63.0-alpha-2026-08-31/node_modules/playwright",
    "/var/tmp/sand-playwright-runtime/1a1c2d9b27d10d4dabbffb50c40547a6/node_modules/playwright-core",
  ].filter(Boolean);
  for (const c of candidates) {
    try { return require(c); } catch (e) { if (c === process.env.PLAYWRIGHT_MODULE) throw e; }
  }
  throw new Error("Playwright is not installed. Set PLAYWRIGHT_MODULE or NODE_PATH.");
}

const base = process.env.LIGHTER_TEST_URL;
const errors = [];
let dialogs = [];

async function api(method, path, body) {
  const opts = { method, headers: { "Content-Type": "application/json" } };
  if (body !== undefined) opts.body = JSON.stringify(body);
  const r = await fetch(base + path, opts);
  const text = await r.text();
  if (!r.ok) throw new Error(method + " " + path + ": " + r.status + " " + text);
  return JSON.parse(text);
}

async function until(fn, label, timeout = 8000) {
  const end = Date.now() + timeout;
  let last;
  while (Date.now() < end) {
    try {
      last = await fn();
      if (last) return last;
    } catch (e) { last = e; }
    await new Promise((r) => setTimeout(r, 80));
  }
  throw new Error("Timed out: " + label + (last ? " (" + String(last) + ")" : ""));
}

function pass(name) { console.log("PASS " + name); }

(async () => {
  const { chromium } = loadPlaywright();
  let executablePath = process.env.CHROMIUM_PATH;
  if (!executablePath) {
    for (const p of ["/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"]) {
      if (fs.existsSync(p)) { executablePath = p; break; }
    }
  }
  const browser = await chromium.launch({ headless: true, executablePath, args: ["--no-sandbox"] });
  try {
    await api("POST", "/api/mode", { mode: "theme", theme_id: "christmas_eve", use_custom_colors: false,
      style: "wave", brightness: 100, speed: 0.45 });

    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    page.setDefaultTimeout(8000);
    page.on("console", (msg) => { if (msg.type() === "error") errors.push("console: " + msg.text() + " " + (msg.location().url || "")); });
    page.on("pageerror", (err) => errors.push("pageerror: " + err.message));
    page.on("response", (r) => { if (r.status() >= 400) console.log("HTTP " + r.status() + " " + r.url()); });
    page.on("dialog", async (d) => {
      const next = dialogs.shift();
      if (next && next.dismiss) await d.dismiss();
      else if (d.type() === "prompt") await d.accept(next ? next.value : d.defaultValue());
      else await d.accept();
    });

    const response = await page.goto(base + "/", { waitUntil: "load" });
    assert.strictEqual(response.status(), 200);
    await page.locator('#sceneGrid .scene-btn[data-id="evening"]').waitFor();
    const version = (await page.locator("#lighterVersion").innerText()).replace(/^v/, "").split(".").map(Number);
    assert(version[0] > 3 || (version[0] === 3 && version[1] >= 3));
    pass("page loads with mocked RGB devices");

    await api("POST", "/api/schedule", { enabled: false, rules: [] });
    await page.reload({ waitUntil: "load" });
    const next = page.locator("#scheduleNext");
    await until(async () => (await next.innerText()) === "Schedule is off — turn on to switch scenes automatically", "master off text");
    assert.strictEqual(await page.locator("#schedulePill").innerText(), "Off");
    assert(await page.locator("#scheduleSkipBtn").isDisabled());

    const server = await api("GET", "/api/schedule");
    const now = new Date(server.local_time.replace(" ", "T") + ":00");
    const later = new Date(now.getTime() + 3 * 3600000);
    const time = String(later.getHours()).padStart(2, "0") + ":" + String(later.getMinutes()).padStart(2, "0");

    await page.click("#scheduleAddBtn");
    const row = page.locator("#scheduleRows .sched-row").last();
    await row.locator(".sched-time").fill(time);
    await row.locator(".sched-preset").selectOption("scene:work");
    assert.strictEqual(await row.locator(".sched-day.selected").count(), 7);
    pass("add a schedule row with every day selected");

    const master = page.locator("#scheduleToggle");
    await page.locator('label[for="scheduleToggle"], #scheduleCard .sched-toggle label.switch').click();
    await until(async () => (await api("GET", "/api/schedule")).enabled === true, "master enabled");
    assert(await master.isChecked());
    assert.strictEqual(await page.locator("#schedulePill").innerText(), "On");

    await row.locator('.sched-pick[data-pick="weekdays"]').click();
    const selected = await row.locator(".sched-day").evaluateAll(els => els.filter(e => e.getAttribute("aria-pressed") === "true").map(e => Number(e.dataset.day)));
    assert.deepStrictEqual(selected, [0, 1, 2, 3, 4]);
    let expected = new Date(later);
    while (expected.getDay() === 0 || expected.getDay() === 6) expected.setDate(expected.getDate() + 1);
    const names = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
    const midnight = d => Date.UTC(d.getFullYear(), d.getMonth(), d.getDate());
    const diff = Math.round((midnight(expected) - midnight(now)) / 86400000);
    const day = diff === 0 ? "today" : diff === 1 ? "tomorrow" : names[expected.getDay()];
    const h = expected.getHours();
    const friendly = (h % 12 || 12) + ":" + String(expected.getMinutes()).padStart(2, "0") + " " + (h < 12 ? "AM" : "PM");
    const expectedText = "Next: Work at " + friendly + " " + day;
    await until(async () => (await next.innerText()) === expectedText, "weekday next line " + expectedText);
    pass("Weekdays quick pick updates next line");

    await row.locator(".sched-on").uncheck();
    await until(async () => (await next.innerText()) === "Nothing scheduled", "row off");
    assert.strictEqual(await row.locator(".sched-on-text").innerText(), "Off");
    await row.locator(".sched-on").check();
    await until(async () => (await next.innerText()) === expectedText, "row on");
    pass("row On/Off switch updates next line");

    await page.click("#scheduleSaveBtn");
    await until(async () => {
      const s = await api("GET", "/api/schedule");
      return s.rules.length === 1 && JSON.stringify(s.rules[0].days) === "[0,1,2,3,4]" && s.rules[0].time === time;
    }, "saved weekdays");

    // Clear all days to verify the warning, then choose weekends and every day.
    for (let i = 0; i < 5; i++) await row.locator('.sched-day[data-day="' + i + '"]').click();
    assert.strictEqual(await row.locator(".sched-warning").innerText(), "Pick at least one day");
    await until(async () => (await next.innerText()) === "Nothing scheduled", "no days");
    await row.locator('.sched-pick[data-pick="weekends"]').click();
    assert.strictEqual(await row.locator(".sched-day.selected").count(), 2);
    await row.locator('.sched-pick[data-pick="all"]').click();
    assert.strictEqual(await row.locator(".sched-day.selected").count(), 7);
    await row.locator('.sched-pick[data-pick="weekdays"]').click();
    await page.click("#scheduleSaveBtn");
    await until(async () => !(await page.locator("#scheduleDraft").isVisible()), "saved");
    pass("no-day warning and remaining quick picks");

    await until(async () => !(await page.locator("#scheduleSkipBtn").isDisabled()), "skip enabled");
    await page.click("#scheduleSkipBtn");
    await until(async () => await page.locator("#scheduleSkipState").isVisible(), "skip shown");
    const skipText = await page.locator("#scheduleSkipState").innerText();
    assert(skipText.includes("Skipping Work at " + friendly + " " + day) && skipText.includes("Undo skip"), skipText);
    assert((await api("GET", "/api/schedule")).skip);
    await until(async () => (await next.innerText()) !== expectedText, "next advances after skip");

    await page.reload({ waitUntil: "load" });
    await until(async () => await page.locator("#scheduleSkipState").isVisible(), "skip persists after reload");
    await page.locator("#scheduleCard").screenshot({ path: process.env.LIGHTER_SCREENSHOT });
    await page.click("#scheduleUnskipBtn");
    await until(async () => !(await page.locator("#scheduleSkipState").isVisible()), "undo skip");
    await until(async () => (await next.innerText()) === expectedText, "next restored");
    assert.strictEqual((await api("GET", "/api/schedule")).skip, null);
    pass("Skip next persists and Undo skip restores next event");

    await page.locator("#scheduleCard .sched-toggle label.switch").click();
    await until(async () => (await next.innerText()) === "Schedule is off — turn on to switch scenes automatically", "master off");
    assert.strictEqual(await page.locator("#schedulePill").innerText(), "Off");
    assert.strictEqual((await api("GET", "/api/schedule")).enabled, false);
    pass("master toggle turns schedule off");

    await page.setViewportSize({ width: 390, height: 844 });
    const overflow = await page.locator("#scheduleCard").evaluate(el => el.scrollWidth - el.clientWidth);
    assert(overflow <= 2, "mobile schedule overflow: " + overflow);
    pass("schedule fits a narrow screen");

    assert.deepStrictEqual(errors, []);
    pass("zero browser console errors");
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
