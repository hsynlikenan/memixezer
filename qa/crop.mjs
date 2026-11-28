import { chromium } from "playwright";
const b = await chromium.launch();
const p = await b.newPage({ viewport: { width: 1366, height: 800 } });
await p.goto("https://akm.az/", { waitUntil: "domcontentloaded", timeout: 45000 });
await p.waitForTimeout(3000);
await p.screenshot({ path: "qa-report/akm-fold.png" });
await b.close();
