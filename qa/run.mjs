// Visual / a11y QA sweep. Usage: npm run qa   (env: QA_PORT, QA_PYTHON, QA_QUICK=1 for a smaller matrix)
import { chromium, webkit, devices } from "@playwright/test";
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const PORT = process.env.QA_PORT || "5077";
const BASE = `http://127.0.0.1:${PORT}`;
const OUT = join(ROOT, "qa-report");
const QUICK = !!process.env.QA_QUICK;

const VIEWPORTS = [
  { name: "360x640", width: 360, height: 640, phone: true },
  { name: "390x844", width: 390, height: 844, phone: true },
  { name: "430x932", width: 430, height: 932, phone: true },
  { name: "768x1024", width: 768, height: 1024, phone: false },
  { name: "1366x768", width: 1366, height: 768, phone: false },
  { name: "1920x1080", width: 1920, height: 1080, phone: false },
];
const CREDS = { user: ["user1", "Matrix-Red-Pill-2026"], admin: ["admin", "Adm1n-Str0ng-Pass!"] };
const PAGES = {
  visitor: ["/", "/login"],
  user: ["/", "/challenges/", "/scoreboard", "/profile", "/change-password"],
  admin: ["/admin/", "/admin/challenges", "/admin/challenges/new", "/admin/challenges/import", "/admin/users",
    "/admin/users/bulk", "/admin/events", "/admin/events/new", "/admin/submissions", "/admin/audit", "/scoreboard"],
};
const az = JSON.parse(readFileSync(join(ROOT, "app/translations/az.json"), "utf8"));

// ---------- in-page audit (runs inside the browser) ----------
function audit({ phone, lang, catalog }) {
  const out = [];
  const vw = document.documentElement.clientWidth;
  const sel = (el) => {
    if (el.id) return `#${el.id}`;
    let s = el.tagName.toLowerCase();
    const c = [...el.classList].slice(0, 2).join(".");
    return c ? `${s}.${c}` : s;
  };
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== "hidden" && cs.display !== "none" && +cs.opacity > 0;
  };
  const clipped = (el) => {
    for (let p = el.parentElement; p; p = p.parentElement) {
      const o = getComputedStyle(p);
      if (/(auto|scroll|hidden|clip)/.test(o.overflowX) && p !== document.documentElement && p !== document.body) {
        const pr = p.getBoundingClientRect(), r = el.getBoundingClientRect();
        if (r.left >= pr.right - 1 || r.right <= pr.left + 1) return true; // hidden / scrolled away by design
      }
      if (/(auto|scroll|hidden|clip)/.test(o.overflowY) && p !== document.documentElement && p !== document.body) {
        const pr = p.getBoundingClientRect(), r = el.getBoundingClientRect();
        if (r.top >= pr.bottom - 1 || r.bottom <= pr.top + 1) return true; // e.g. collapsed burger menu
      }
    }
    return false;
  };
  const inScroller = (el) => {
    for (let p = el.parentElement; p; p = p.parentElement)
      if (/(auto|scroll)/.test(getComputedStyle(p).overflowX) && p.scrollWidth > p.clientWidth) return true;
    return false;
  };

  // 1. page-level horizontal overflow
  const sw = Math.max(document.documentElement.scrollWidth, document.body.scrollWidth);
  if (sw > vw + 1) out.push({ type: "overflow", detail: `page scrollWidth ${sw} > viewport ${vw}` });
  for (const el of document.querySelectorAll("body *")) {
    if (!visible(el) || inScroller(el) || clipped(el)) continue;
    if ((el.closest("[aria-hidden='true']") && el.closest("svg")) && getComputedStyle(el.closest(".hero,section,header") || document.body).overflow !== "visible") continue; // decorative art clipped by its section
    const r = el.getBoundingClientRect();
    if ((r.right > vw + 1 || r.left < -1) && getComputedStyle(el).position !== "fixed")
      out.push({ type: "overflow", detail: `${sel(el)} spans ${Math.round(r.left)}..${Math.round(r.right)} (viewport ${vw})` });
  }

  // 2. clipped text (ellipsis / hidden overflow cutting content)
  for (const el of document.querySelectorAll("body *")) {
    if (!visible(el) || !el.childNodes.length || ![...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) continue;
    const cs = getComputedStyle(el);
    if (/(hidden|clip)/.test(cs.overflowX) && el.scrollWidth > el.clientWidth + 1 && cs.display !== "inline")
      out.push({ type: "clipped", detail: `${sel(el)} text cut off (${el.scrollWidth}>${el.clientWidth}): "${el.textContent.trim().slice(0, 40)}"` });
    if (/(hidden|clip)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 2 && cs.display !== "inline" && !/^(html|body)$/i.test(el.tagName))
      out.push({ type: "clipped", detail: `${sel(el)} vertically cut off (${el.scrollHeight}>${el.clientHeight})` });
  }

  // 3. overlap between interactive elements
  const ints = [...document.querySelectorAll("a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button]")]
    .filter((e) => visible(e) && !clipped(e));
  const openModal = document.querySelector(".modal.is-open");
  for (let i = 0; i < ints.length; i++) for (let j = i + 1; j < ints.length; j++) {
    const a = ints[i], b = ints[j];
    if (a.contains(b) || b.contains(a)) continue;
    if (openModal && openModal.contains(a) !== openModal.contains(b)) continue; // page behind a modal is covered by design
    if (!!a.closest(".nav") !== !!b.closest(".nav")) continue; // sticky nav legitimately floats over scrolled content
    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
    const w = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left);
    const h = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
    if (w > 2 && h > 2 && (w * h) / Math.min(ra.width * ra.height, rb.width * rb.height) > 0.3)
      out.push({ type: "overlap", detail: `${sel(a)} overlaps ${sel(b)}` });
  }

  // 4. tap targets (touch-size viewports; inline links in running text are exempt)
  if (phone) for (const el of ints) {
    if (el.tagName === "INPUT" && /(checkbox|radio)/.test(el.type)) {
      const lab = el.closest("label") || (el.labels && el.labels[0]);
      if (lab && lab.getBoundingClientRect().height >= 44) continue;
    }
    const r = el.getBoundingClientRect();
    if (r.width >= 44 && r.height >= 44) continue;
    if (el.tagName === "A" && el.closest("p,li,td,.muted,.hint,.err") && getComputedStyle(el).display === "inline") continue;
    if (el.classList.contains("skip-link")) continue;
    out.push({ type: "tap-target", detail: `${sel(el)} is ${Math.round(r.width)}x${Math.round(r.height)} ("${(el.innerText || el.getAttribute("aria-label") || el.value || "").trim().slice(0, 30)}")` });
  }

  // 5. broken images
  for (const img of document.images) if (visible(img) && img.complete && img.naturalWidth === 0)
    out.push({ type: "image", detail: `broken image ${img.src}` });

  // 6. untranslated strings (AZ only)
  if (lang === "az") {
    const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n; (n = w.nextNode()); ) {
      const p = n.parentElement;
      if (!p || /^(SCRIPT|STYLE|NOSCRIPT)$/.test(p.tagName) || !visible(p)) continue;
      const txt = n.textContent.replace(/\s+/g, " ").trim();
      if (txt.length > 1 && catalog[txt] !== undefined && catalog[txt] === txt && /[A-Za-z]{3,}/.test(txt)) continue; // same word in both languages
      if (txt.length > 1 && catalog[txt] !== undefined && catalog[txt] !== txt)
        out.push({ type: "untranslated", detail: `"${txt.slice(0, 60)}" in ${sel(p)}` });
    }
    for (const el of document.querySelectorAll("[placeholder],[aria-label],[title]"))
      for (const a of ["placeholder", "aria-label", "title"]) {
        const v = el.getAttribute(a);
        if (v && catalog[v] !== undefined && catalog[v] !== v) out.push({ type: "untranslated", detail: `${a}="${v.slice(0, 50)}" on ${sel(el)}` });
      }
    if (document.documentElement.lang !== "az") out.push({ type: "untranslated", detail: `<html lang="${document.documentElement.lang}">` });
  }

  // 7. contrast (sample the settled state, not mid-animation)
  document.getAnimations().forEach((an) => { try { an.finish(); } catch (e) {} });
  const parse = (c) => { const m = c.match(/rgba?\(([^)]+)\)/); if (!m) return null; const p = m[1].split(/[ ,\/]+/).map(Number); return { r: p[0], g: p[1], b: p[2], a: p[3] ?? 1 }; };
  const lum = ({ r, g, b }) => { const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }; return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b); };
  const blend = (fg, bg) => ({ r: fg.r * fg.a + bg.r * (1 - fg.a), g: fg.g * fg.a + bg.g * (1 - fg.a), b: fg.b * fg.a + bg.b * (1 - fg.a), a: 1 });
  const bgOf = (el) => {
    const layers = [];
    for (let p = el; p; p = p.parentElement) {
      const cs = getComputedStyle(p);
      if (cs.backgroundImage !== "none") return null; // gradient/image: cannot judge
      const c = parse(cs.backgroundColor);
      if (c && c.a > 0) { layers.push(c); if (c.a >= 1) break; }
    }
    let base = { r: 6, g: 11, b: 20, a: 1 }; // page background (--navy) when no ancestor is opaque
    for (const l of layers.reverse()) base = blend(l, base);
    return base;
  };
  const seen = new Set();
  const w2 = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n; (n = w2.nextNode()); ) {
    const p = n.parentElement;
    if (!p || !n.textContent.trim() || /^(SCRIPT|STYLE|NOSCRIPT|OPTION)$/.test(p.tagName) || !visible(p) || seen.has(p)) continue;
    seen.add(p);
    const cs = getComputedStyle(p);
    const bg = bgOf(p); if (!bg) continue;
    let fg = parse(cs.color); if (!fg) continue;
    fg = blend({ ...fg, a: fg.a * +cs.opacity }, bg);
    const l1 = lum(fg), l2 = lum(bg);
    const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    const size = parseFloat(cs.fontSize), bold = +cs.fontWeight >= 700;
    const need = size >= 24 || (size >= 18.66 && bold) ? 3 : 4.5;
    if (ratio < need && !p.disabled) out.push({ type: "contrast", detail: `${sel(p)} ${ratio.toFixed(2)}:1 < ${need} ("${n.textContent.trim().slice(0, 30)}")` });
  }

  // 8. fonts
  const bad = [...document.fonts].filter((f) => f.status === "error");
  for (const f of bad) out.push({ type: "font", detail: `font failed: ${f.family} ${f.weight}` });
  return out;
}

// ---------- helpers ----------
const issues = new Map();
let checks = 0;
function report(cfg, page, type, detail) {
  const key = `${type}|${page}|${detail.replace(/\d+(\.\d+)?/g, "#")}`;
  const e = issues.get(key) || { type, page, detail, configs: new Set() };
  e.configs.add(cfg);
  issues.set(key, e);
}

async function login(browser, ctxOpts, role) {
  const ctx = await browser.newContext(ctxOpts);
  const pg = await ctx.newPage();
  await pg.goto(BASE + "/login");
  await pg.fill("input[name=username]", CREDS[role][0]);
  await pg.fill("input[name=password]", CREDS[role][1]);
  await pg.click("form button[type=submit]");
  await pg.waitForURL((u) => !u.pathname.startsWith("/login"), { timeout: 10000 }).catch(() => {});
  if (pg.url().includes("/login")) throw new Error(`login failed for ${role}`);
  const state = await ctx.storageState();
  await ctx.close();
  return state;
}

async function runPage(ctx, cfgName, role, lang, vp, path, liveToken) {
  const page = await ctx.newPage();
  const label = `${path} [${role}]`;
  page.on("console", (m) => { if (m.type() === "error") report(cfgName, label, "console", m.text().slice(0, 200)); });
  page.on("pageerror", (e) => report(cfgName, label, "console", String(e).slice(0, 200)));
  page.on("requestfailed", (r) => report(cfgName, label, "network", `${r.url().replace(BASE, "")} failed: ${r.failure()?.errorText}`));
  page.on("response", (r) => { if (r.status() >= 400 && !r.url().includes("favicon")) report(cfgName, label, "network", `${r.url().replace(BASE, "")} -> ${r.status()}`); });
  await page.addInitScript(() => {
    window.__cls = 0;
    new PerformanceObserver((l) => { for (const e of l.getEntries()) if (!e.hadRecentInput) window.__cls += e.value; })
      .observe({ type: "layout-shift", buffered: true });
  });
  const resp = await page.goto(BASE + path, { waitUntil: "networkidle" });
  if (resp && resp.status() >= 400) report(cfgName, label, "network", `page status ${resp.status()}`);
  await page.evaluate(() => document.fonts.ready);
  await page.waitForTimeout(400);
  checks++;
  for (const f of await page.evaluate(audit, { phone: vp.phone, lang, catalog: az })) report(cfgName, label, f.type, f.detail);
  const cls = await page.evaluate(() => window.__cls);
  if (cls > 0.1) report(cfgName, label, "layout-shift", `CLS ${cls.toFixed(3)}`);

  // burger menu
  const burger = page.locator("#burger");
  const bVisible = await burger.isVisible();
  if (vp.width <= 768 && !bVisible) report(cfgName, label, "nav", "burger menu not visible on small viewport");
  if (vp.width > 1100 && bVisible) report(cfgName, label, "nav", "burger menu visible on desktop");
  if (bVisible && path === "/") {
    await burger.click();
    await page.waitForTimeout(400);
    const open = (await burger.getAttribute("aria-expanded")) === "true";
    const links = page.locator("#nav-links");
    const box = await links.boundingBox();
    if (!open || !(await links.isVisible())) report(cfgName, label, "nav", "burger did not open the menu");
    else if (box && (box.x < -1 || box.x + box.width > vp.width + 1)) report(cfgName, label, "nav", "open menu spills outside viewport");
    else for (const f of await page.evaluate(audit, { phone: vp.phone, lang, catalog: az })) report(cfgName, label + " (menu open)", f.type, f.detail);
    await burger.click();
    if ((await burger.getAttribute("aria-expanded")) !== "false") report(cfgName, label, "nav", "burger did not close the menu");
  }

  // challenge modal
  if (path === "/challenges/") {
    const card = page.locator(".ch-card[data-id]").first();
    if (await card.count()) {
      await card.click();
      const modal = page.locator("#modal, .modal").first();
      await page.waitForTimeout(500);
      if (!(await modal.isVisible())) report(cfgName, label, "modal", "modal did not open");
      else {
        const box = await modal.boundingBox();
        if (box && (box.x < -1 || box.y < -1 || box.x + box.width > vp.width + 1 || box.y + box.height > vp.height + 1)) {
          const scrollable = await modal.evaluate((m) => m.scrollHeight > m.clientHeight && /(auto|scroll)/.test(getComputedStyle(m).overflowY));
          if (!scrollable || box.x < -1 || box.x + box.width > vp.width + 1) report(cfgName, label, "modal", `modal ${Math.round(box.width)}x${Math.round(box.height)} does not fit ${vp.width}x${vp.height}`);
        }
        for (const f of await page.evaluate(audit, { phone: vp.phone, lang, catalog: az })) report(cfgName, label + " (modal)", f.type, f.detail);
        await page.keyboard.press("Escape");
        await modal.waitFor({ state: "hidden", timeout: 3000 }).catch(() => {});
        if (await modal.isVisible()) report(cfgName, label, "modal", "Escape does not close the modal");
      }
    } else report(cfgName, label, "modal", "no challenge card found to test the modal");
  }
  await page.close();
}

async function reducedMotion(browser, ctxOpts, cfgName, role, state) {
  const ctx = await browser.newContext({ ...ctxOpts, reducedMotion: "reduce", storageState: state });
  const page = await ctx.newPage();
  for (const path of ["/", "/scoreboard"]) {
    await page.goto(BASE + path, { waitUntil: "networkidle" });
    await page.waitForTimeout(600);
    const moving = await page.evaluate(() => document.getAnimations()
      .filter((a) => a.playState === "running" && (a.effect?.getTiming().iterations === Infinity || a.effect?.getComputedTiming().activeDuration > 400))
      .map((a) => `${a.animationName || a.transitionProperty || "anim"} on ${a.effect?.target?.tagName?.toLowerCase()}.${a.effect?.target?.className || ""}`));
    for (const m of moving) report(cfgName, `${path} [${role}]`, "reduced-motion", `animation still running: ${m}`);
    const smooth = await page.evaluate(() => getComputedStyle(document.documentElement).scrollBehavior);
    if (smooth === "smooth") report(cfgName, `${path} [${role}]`, "reduced-motion", "scroll-behavior: smooth ignores prefers-reduced-motion");
  }
  await ctx.close();
}

// ---------- server ----------
async function startServer() {
  const py = process.env.QA_PYTHON || [join(ROOT, ".venv/Scripts/python.exe"), join(ROOT, ".venv/bin/python")].find(existsSync) || "python";
  const proc = spawn(py, [join(ROOT, "qa/server.py")], { cwd: ROOT, env: { ...process.env, QA_PORT: PORT }, stdio: ["ignore", "pipe", "pipe"] });
  let log = "";
  proc.stdout.on("data", (d) => (log += d));
  proc.stderr.on("data", (d) => (log += d));
  for (let i = 0; i < 80; i++) {
    try { if ((await fetch(BASE + "/login")).ok) return proc; } catch {}
    if (proc.exitCode !== null) throw new Error("QA server exited:\n" + log.slice(-1500));
    await new Promise((r) => setTimeout(r, 500));
  }
  proc.kill();
  throw new Error("QA server did not start:\n" + log.slice(-1500));
}

function writeReport() {
  let code = 0;
  // ---------- report ----------
  const list = [...issues.values()].map((e) => ({ ...e, configs: [...e.configs] }));
  writeFileSync(join(OUT, "report.json"), JSON.stringify({ generated: new Date().toISOString(), pageChecks: checks, issues: list }, null, 2));
  const byType = {};
  for (const i of list) (byType[i.type] ||= []).push(i);
  let md = `# QA report\n\nGenerated ${new Date().toISOString()}. ${checks} page audits across Chromium (6 viewports) and WebKit with the iPhone profile (3 phone viewports), in EN and AZ, as visitor, user and admin.\n\n`;
  md += list.length ? `**${list.length} distinct issue(s).**\n\n` : "**No issues found.**\n\n";
  md += "| Type | Count |\n|---|---|\n" + Object.entries(byType).map(([k, v]) => `| ${k} | ${v.length} |`).join("\n") + "\n";
  for (const [type, items] of Object.entries(byType)) {
    md += `\n## ${type}\n\n`;
    for (const i of items) md += `- \`${i.page}\` ${i.detail} — ${i.configs.length} config(s), e.g. ${i.configs.slice(0, 2).join("; ")}\n`;
  }
  writeFileSync(join(OUT, "report.md"), md);
  console.log(`\n${checks} page audits, ${list.length} distinct issue(s). Report: qa-report/report.md`);
  for (const [k, v] of Object.entries(byType)) console.log(`  ${k}: ${v.length}`);
  code = list.length ? 1 : 0;
  return code;
}

// ---------- main ----------
const server = await startServer();
let code = 0;
try {
  rmSync(OUT, { recursive: true, force: true });
  mkdirSync(OUT, { recursive: true });
  const targets = [
    { engine: "chromium", launcher: chromium, base: {}, vps: VIEWPORTS },
    { engine: "webkit-iphone", launcher: webkit, base: devices["iPhone 13"], vps: VIEWPORTS.filter((v) => v.phone) },
  ];
  for (const t of targets) {
    const browser = await t.launcher.launch();
    const vps = QUICK ? t.vps.filter((_, i) => i % 2 === 0) : t.vps;
    for (const lang of ["en", "az"]) {
      for (const vp of vps) {
        const cfgName = `${t.engine} ${vp.name} ${lang.toUpperCase()}`;
        const ctxOpts = { ...t.base, viewport: { width: vp.width, height: vp.height }, locale: lang === "az" ? "az-AZ" : "en-US" };
        const states = { visitor: undefined };
        for (const role of ["user", "admin"]) states[role] = await login(browser, ctxOpts, role);
        let liveToken = null;
        for (const role of ["visitor", "user", "admin"]) {
          const ctx = await browser.newContext({ ...ctxOpts, storageState: states[role] });
          await ctx.addCookies([{ name: "lang", value: lang, url: BASE }]);
          let paths = [...PAGES[role]];
          if (role === "admin" && !liveToken) {
            const html = await (await ctx.request.get(BASE + "/admin/")).text();
            liveToken = (html.match(/\/live\/([\w-]+)/) || [])[1] || null;
          }
          if (role === "visitor" && liveToken) paths.push(`/live/${liveToken}`);
          if (role === "admin") paths.push("/admin/challenges/1/edit");
          for (const p of paths) {
            try { await runPage(ctx, cfgName, role, lang, vp, p, liveToken); }
            catch (e) { report(cfgName, `${p} [${role}]`, "harness", String(e).slice(0, 200)); }
          }
          await ctx.close();
        }
        if (!QUICK || vp.phone) {
          await reducedMotion(browser, ctxOpts, cfgName, "user", states.user);
        }
        console.log(`done: ${cfgName}  (issues so far: ${issues.size})`);
      }
    }
    await browser.close();
  }

  code = writeReport();
} catch (e) {
  console.error(e);
  writeReport();
  code = 2;
} finally {
  server.kill();
}
process.exit(code);
