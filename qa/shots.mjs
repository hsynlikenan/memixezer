// Screenshot sweep. Usage: node qa/shots.mjs <before|after>   (env: QA_PORT, QA_PYTHON)
import { chromium } from "@playwright/test";
import { spawn } from "node:child_process";
import { mkdirSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const PORT = process.env.QA_PORT || "5077";
const BASE = `http://127.0.0.1:${PORT}`;
const label = process.argv[2] || "after";
const OUT = join(ROOT, "qa-report", label);
mkdirSync(OUT, { recursive: true });
const VPS = [["phone", 390, 844], ["tablet", 768, 1024], ["desktop", 1366, 768]];
const CREDS = { user: ["user1", "Matrix-Red-Pill-2026"], admin: ["admin", "Adm1n-Str0ng-Pass!"] };
const PAGES = {
  guest: [["home", "/"], ["login", "/login"], ["rules", "/rules"], ["contact", "/contact"]],
  user: [["challenges", "/challenges/"], ["scoreboard", "/scoreboard"], ["profile", "/profile"]],
  admin: [["admin", "/admin/"], ["admin-users", "/admin/users"]],
};
const py = process.env.QA_PYTHON || join(ROOT, ".venv/Scripts/python.exe");
const proc = spawn(py, [join(ROOT, "qa/server.py")], { cwd: ROOT, env: { ...process.env, QA_PORT: PORT }, stdio: "ignore" });
for (let i = 0; i < 60; i++) { try { if ((await fetch(BASE + "/login")).ok) break; } catch {} await new Promise(r => setTimeout(r, 500)); }
const browser = await chromium.launch();
try {
  for (const [vn, w, h] of VPS) for (const lang of ["en", "az"]) for (const role of Object.keys(PAGES)) {
    const ctx = await browser.newContext({ viewport: { width: w, height: h } });
    await ctx.addCookies([{ name: "lang", value: lang, url: BASE }]);
    const pg = await ctx.newPage();
    if (role !== "guest") {
      await pg.goto(BASE + "/login");
      await pg.fill("input[name=username]", CREDS[role][0]);
      await pg.fill("input[name=password]", CREDS[role][1]);
      await pg.click("form button[type=submit], form input[type=submit]");
      await pg.waitForURL(u => !u.pathname.startsWith("/login"), { timeout: 10000 }).catch(() => {});
    }
    for (const [name, path] of PAGES[role]) {
      const r = await pg.goto(BASE + path).catch(() => null);
      if (!r || r.status() >= 400) continue;
      await pg.waitForTimeout(400);
      await pg.screenshot({ path: join(OUT, `${name}-${vn}-${lang}.png`), fullPage: true });
    }
    await ctx.close();
  }
} finally { await browser.close(); proc.kill(); }
console.log("shots saved to", OUT);
