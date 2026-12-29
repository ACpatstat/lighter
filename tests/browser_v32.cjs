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
    { const v = (await page.locator("#lighterVersion").innerText()).replace(/^v/, "").split(".").map(Number); assert(v[0] > 3 || (v[0] === 3 && v[1] >= 2)); }
    assert.strictEqual((await api("GET", "/api/devices")).devices?.length ?? 2, 2);
    const st = await api("GET", "/api/state");
    assert.strictEqual(st.devices.length, 2);
    pass("page loads with two mocked RGB devices");

    // Editor undo and redo.
    await page.click("#sceneEditorOpenBtn");
    await page.locator("#sceneEditor").waitFor({ state: "visible" });
    assert(await page.locator("#seRedoBtn").isDisabled());
    const initial = (await api("GET", "/api/editor")).draft;

    async function setColor(value) {
    await page.evaluate(() => v32EditorChain);
      await page.locator("#seColor1").evaluate((el, v) => {
        el.value = v;
        el.dispatchEvent(new Event("input", { bubbles: true }));
      }, value);
      await until(async () => (await api("GET", "/api/editor")).draft.color1 === value.toUpperCase(), "preview " + value);
      await page.evaluate(() => v32EditorChain);
    }

    await setColor("#40c4ff");
    await page.click("#seEffectSteady");
    await until(async () => (await api("GET", "/api/editor")).draft.effect === "steady", "steady preview");
    await until(async () => !(await page.locator("#seUndoBtn").isDisabled()), "undo enabled");

    await page.click("#seUndoBtn");
    await until(async () => (await api("GET", "/api/editor")).draft.effect === initial.effect, "editor undo");
    await page.click("#seUndoBtn");
    await until(async () => (await api("GET", "/api/editor")).draft.color1 === initial.color1, "second editor undo");
    await until(async () => (await page.inputValue("#seColor1")) === initial.color1.toLowerCase(), "undo updates controls");

    await page.click("#seRedoBtn");
    await until(async () => (await page.inputValue("#seColor1")) === "#40c4ff", "redo updates controls");
    assert.strictEqual((await api("GET", "/api/editor")).draft.color1, "#40C4FF");

    await page.locator("#seEffectWave").focus();
    await page.keyboard.press("Control+Y");
    await until(async () => (await api("GET", "/api/editor")).draft.effect === "steady", "Ctrl+Y redo");
    await until(async () => {
      const m = await api("GET", "/api/test-mock");
      return m.devices.every((d) => d.colors.length && d.colors[0][0] === 64 && d.colors[0][1] === 196 && d.colors[0][2] === 255);
    }, "redo reaches mocked devices");
    await page.keyboard.press("Control+Z");
    await until(async () => (await api("GET", "/api/editor")).draft.effect !== "steady", "Ctrl+Z undo");
    await page.keyboard.press("Control+Shift+Z");
    await until(async () => (await api("GET", "/api/editor")).draft.effect === "steady", "Ctrl+Shift+Z redo");
    await page.keyboard.press("Control+Z");
    await until(async () => (await api("GET", "/api/editor")).can_redo, "undo enables redo");
    await page.evaluate(() => v32EditorChain);
    await setColor("#00e676");
    await until(async () => await page.locator("#seRedoBtn").isDisabled(), "new edit disables redo");
    pass("editor Undo and Redo buttons, keyboard shortcuts, and live mock-device preview");

    await page.fill("#seName", "Browser Scene");
    await page.click("#seSaveBtn");
    await page.locator("#sceneEditor").waitFor({ state: "hidden" });
    const scene = (await api("GET", "/api/scenes/custom")).custom_scenes.find((s) => s.name === "Browser Scene");
    assert(scene);
    const cid = scene.custom_id;
    const wrap = () => page.locator("#sceneGrid .scene-custom-wrap").filter({
      has: page.locator('[data-id="custom:' + cid + '"]'),
    });
    const sceneName = async () => {
      const s = (await api("GET", "/api/scenes/custom")).custom_scenes.find((x) => x.custom_id === cid);
      return s ? s.name : null;
    };

    // Rename, then app-level undo and redo.
    dialogs.push({ value: "Night Drive" });
    await wrap().getByRole("button", { name: "Rename", exact: true }).click();
    await until(async () => (await sceneName()) === "Night Drive", "rename");
    await until(async () => (await page.locator("#historyUndoBtn").innerText()).includes("Rename 'Browser Scene' → 'Night Drive'"), "undo label");
    await page.click("#historyUndoBtn");
    await until(async () => (await sceneName()) === "Browser Scene", "app undo rename");
    await until(async () => (await wrap().locator(".s-name").innerText()) === "Browser Scene", "undo updates scene list");
    assert((await page.locator("#historyRedoBtn").innerText()).includes("Rename 'Browser Scene'"));
    await page.click("#historyRedoBtn");
    await until(async () => (await sceneName()) === "Night Drive", "app redo rename");
    await until(async () => (await wrap().locator(".s-name").innerText()) === "Night Drive", "redo updates scene list");
    pass("rename scene, then app-level Undo and Redo");

    await api("POST", "/api/schedule", { enabled: false, rules: [
      { id: "browser6", time: "18:00", preset: "scene:custom:" + cid, enabled: true },
    ] });
    await api("POST", "/api/favorite", { preset: "scene:custom:" + cid });
    await page.evaluate(() => loadScenes());

    // Delete and restore.
    await wrap().locator('button[title="Delete this scene"]').click();
    await until(async () => (await sceneName()) === null, "delete scene");
    const deletedRow = page.locator(".recently-deleted-item").filter({ hasText: "Night Drive" });
    await deletedRow.waitFor({ state: "visible" });
    assert((await deletedRow.innerText()).includes("Night Drive: custom scene, deleted just now"));

    // Declining permanent deletion keeps the item.
    dialogs.push({ dismiss: true });
    await deletedRow.locator(".deleted-forever").click();
    assert.strictEqual((await api("GET", "/api/deleted")).count, 1);

    await deletedRow.locator(".deleted-restore").click();
    await page.locator("#relinkPrompt").waitFor({ state: "visible" });
    assert.strictEqual(await page.locator("#relinkPromptText").innerText(),
      "This scene was used at 6:00 PM in your schedule and as your Favorite. Put it back there?");
    assert.strictEqual(await sceneName(), "Night Drive");
    assert.strictEqual((await api("GET", "/api/schedule")).rules[0].preset, "favorite");
    await page.click("#relinkYes");
    await page.locator("#relinkPrompt").waitFor({ state: "hidden" });
    assert.strictEqual((await api("GET", "/api/schedule")).rules[0].preset, "scene:custom:" + cid);
    assert.strictEqual((await api("GET", "/api/favorite")).preset, "scene:custom:" + cid);
    pass("delete scene, Restore, and accept the relink prompt");

    // Saved look lifecycle.
    await api("POST", "/api/favorite", { preset: null });
    await page.evaluate(() => api("/api/scenes/apply", { method: "POST", body: JSON.stringify({ scene: "favorite" }) }));
    await api("POST", "/api/mode", { mode: "theme", theme_id: "christmas_eve", use_custom_colors: false,
      style: "wave", brightness: 100, speed: 0.45 });
    await page.fill("#presetName", "Browser Look");
    await page.click("#savePresetBtn");
    const chip = (name) => page.locator('#presetChips .preset-chip[data-name="' + name + '"]');
    await chip("Browser Look").waitFor();
    dialogs.push({ value: "Browser Look 2" });
    await chip("Browser Look").getByRole("button", { name: "Rename saved look Browser Look" }).click();
    await chip("Browser Look 2").waitFor();
    await chip("Browser Look 2").locator(".preset-del").click();
    const lookRow = page.locator(".recently-deleted-item").filter({ hasText: "Browser Look 2: saved look" });
    await lookRow.waitFor();
    await lookRow.locator(".deleted-restore").click();
    await chip("Browser Look 2").waitFor();
    await chip("Browser Look 2").locator(".preset-del").click();
    await lookRow.waitFor();
    await lookRow.locator(".deleted-forever").click();
    await lookRow.waitFor({ state: "detached" });
    assert.strictEqual((await api("GET", "/api/deleted")).count, 0);
    pass("saved look save, rename, delete, restore, and confirmed permanent deletion");

    // Duplicate through the UI and undo it.
    await wrap().getByRole("button", { name: "Duplicate Night Drive" }).click();
    await page.locator("#sceneEditor").waitFor({ state: "visible" });
    await page.click("#seCancelBtn");
    await page.locator("#sceneEditor").waitFor({ state: "hidden" });
    await until(async () => (await page.locator("#historyUndoBtn").innerText()).includes("Duplicate 'Night Drive'"), "duplicate history");
    await page.click("#historyUndoBtn");
    await until(async () => !(await api("GET", "/api/scenes/custom")).custom_scenes.some((s) => s.name === "Night Drive (copy)"), "undo duplicate");
    pass("duplicate through the UI and undo");

    await page.reload({ waitUntil: "load" }).catch(async () => { throw new Error("reload"); });
    await until(async () => (await page.locator("#historyRedoBtn").innerText()).includes("Duplicate 'Night Drive'"), "history after reload");
    pass("history remains visible after reloading the page");
    await page.locator("#quickPresetsCard").screenshot({ path: process.env.LIGHTER_SCREENSHOT });
    await page.waitForTimeout(300);
    assert.deepStrictEqual(errors, [], "Browser console errors:\n" + errors.join("\n"));
    pass("no browser console or page errors");
  } catch (e) {
    try { console.log("MOCK", JSON.stringify(await api("GET", "/api/test-mock"))); console.log("EDITOR", JSON.stringify(await api("GET", "/api/editor"))); } catch (_) {}
    throw e;
  } finally {
    await browser.close();
  }
})().catch((e) => {
  console.error(e);
  if (errors.length) console.error(errors.join("\n"));
  process.exit(1);
});
