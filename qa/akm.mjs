import { chromium } from "playwright";
const b = await chromium.launch();
const p = await b.newPage({ viewport: { width: 1366, height: 800 } });
await p.goto("https://akm.az/", { waitUntil: "networkidle", timeout: 45000 }).catch(e => console.log("goto", e.message));
await p.screenshot({ path: "qa-report/akm-home.png", fullPage: true });
const info = await p.evaluate(() => {
  const q = s => document.querySelector(s);
  const m = (el) => { if (!el) return null; const r = el.getBoundingClientRect(), c = getComputedStyle(el); return { tag: el.tagName, x: Math.round(r.x), y: Math.round(r.y + scrollY), w: Math.round(r.width), h: Math.round(r.height), font: c.fontFamily.slice(0, 40), size: c.fontSize, weight: c.fontWeight, color: c.color, bg: c.backgroundColor, pad: c.padding }; };
  return { header: m(q("header")), nav: m(q("nav")), h1: m(q("h1")), footer: m(q("footer")), body: m(document.body), sections: [...document.querySelectorAll("section")].slice(0, 8).map(m) };
});
console.log(JSON.stringify(info, null, 1));
await b.close();
