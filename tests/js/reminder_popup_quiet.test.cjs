const assert = require("node:assert/strict");
const fs = require("node:fs");
const { test } = require("node:test");
const { chromium } = require("playwright");

function reminderScript() {
  const js = fs.readFileSync("assets/app.js", "utf8");
  const scheduler = js.slice(
    js.indexOf("  let dashboardEntryPending ="),
    js.indexOf('  qa("form[data-parent-link-category-form]")'),
  );
  const start = js.indexOf("  const reminderQuietCookie =");
  const reminder = js.slice(start, js.indexOf('  document.addEventListener("submit", async (event)', start));
  return 'const q = (selector, root = document) => root.querySelector(selector);\n' + scheduler + reminder;
}

test("the desktop entry reads reminders after the overview or the bounded wait", async () => {
  const browser = await chromium.launch({executablePath: process.env.CRM_TEST_CHROME});
  try {
    const context = await browser.newContext();
    let reads = 0;
    await context.route("http://reminder.test/**", route => {
      if (new URL(route.request().url()).pathname === "/api/reminders/actionable") {
        reads++;
        return route.fulfill({json: {ok:true, toast_html:'<aside data-reminder-toast>Reminder</aside>'}});
      }
      return route.fulfill({
        contentType: "text/html",
        body: '<!doctype html><body><section data-dashboard-loading></section>'
          + '<span data-reminder-sync-enabled="aaie_reminder_quiet_7"></span>'
          + '<script>' + reminderScript() + '</script>',
      });
    });
    const page = await context.newPage();
    await page.clock.install();
    await page.goto("http://reminder.test/");
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    assert.equal(reads, 0);
    await page.evaluate(() => {
      const root = document.createElement("div");
      root.dataset.businessSyncFragment = "dashboard-overview";
      document.dispatchEvent(new CustomEvent("aaie:business-fragment-rendered", {detail:{root}}));
    });
    await page.locator("[data-reminder-toast]").waitFor();
    assert.equal(reads, 1);
    await page.reload();
    assert.equal(reads, 1);
    await page.clock.fastForward(2600);
    await page.locator("[data-reminder-toast]").waitFor();
    assert.equal(reads, 2);
  } finally {
    await browser.close();
  }
});

test("closing a reminder silences both tabs and a reload until two hours elapse", async () => {
  const browser = await chromium.launch({
    executablePath: process.env.CRM_TEST_CHROME,
  });
  try {
    const context = await browser.newContext();
    const toast = '<aside data-reminder-toast><button data-reminder-toast-close>×</button></aside>';
    const markup = '<span hidden data-reminder-sync-enabled="aaie_reminder_quiet_7"></span>';
    const script = reminderScript();
    let requests = 0;
    await context.route("http://reminder.test/**", async (route) => {
      if (new URL(route.request().url()).pathname === "/api/reminders/actionable") {
        requests += 1;
        return route.fulfill({ json: { ok: true, toast_html: toast } });
      }
      return route.fulfill({
        contentType: "text/html",
        body: '<!doctype html><body>' + markup + toast + '<script>' + script + '</script>',
      });
    });
    const first = await context.newPage();
    const second = await context.newPage();
    await first.clock.install();
    await second.clock.install();
    await first.goto("http://reminder.test/");
    await second.goto("http://reminder.test/");
    await second.locator("[data-reminder-toast]").waitFor({ state: "visible" });
    await first.locator("[data-reminder-toast-close]").click();
    await second.locator("[data-reminder-toast]").waitFor({ state: "detached" });
    const cookie = (await context.cookies()).find(({ name }) => name === "aaie_reminder_quiet_7");
    assert.ok(cookie);
    const remaining = Number(cookie.value) - await first.evaluate(() => Date.now());
    assert.ok(remaining <= 7_200_000 && remaining > 7_195_000);

    await first.reload();
    assert.equal(await first.locator("[data-reminder-toast]").count(), 0);
    await first.evaluate(() => window.dispatchEvent(new Event("focus")));
    assert.equal(await first.locator("[data-reminder-toast]").count(), 0);
    const requestsBeforeExpiry = requests;
    await first.clock.fastForward(7_201_000);
    await first.locator("[data-reminder-toast]").waitFor({ state: "visible" });
    assert.ok(requests > requestsBeforeExpiry);
  } finally {
    await browser.close();
  }
});
