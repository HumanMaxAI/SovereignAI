import { chromium } from "playwright-core";
import assert from "node:assert/strict";
const base = "http://127.0.0.1:18093",
  tenant = "northwind",
  admin = process.env.L3_ADMIN;
assert(admin && process.env.L3_VOLUME?.startsWith("l3-console-test-"));
async function call(key, op, body, code = 200) {
  const r = await fetch(base + (op === "mcp" ? "/mcp" : "/v1/" + op), {
    method: "POST",
    redirect: "error",
    headers: {
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
      ...(key ? { Authorization: "Bearer " + key } : {}),
    },
    body: JSON.stringify(body),
  });
  assert.equal(r.status, code, op + " " + r.status);
  assert.equal(r.headers.get("cache-control"), "no-store");
  return r.json();
}
await call(null, "console", { tenant }, 401);
await call(null, "mcp", {}, 401);
const issue = async (id, role) =>
  (await call(admin, "issue", { tenant, id, role })).token;
const user = await issue("olivia", "user"),
  reviewer = await issue("case-review", "reviewer");
const agents = {};
for (const id of [
  "support-agent",
  "refund-agent",
  "billing-agent",
  "service-agent",
])
  agents[id] = await issue(id, "agent");
const policy = {
  tenant,
  ceiling: 5000,
  enabled: true,
  expected_revision: 0,
  delegates: ["billing-agent"],
};
await call(admin, "publish", policy);
await call(admin, "publish", policy, 409);
await call(reviewer, "publish", policy, 403);
await call(user, "console", { tenant: "different" }, 403);
await call(agents["support-agent"], "console", { tenant }, 403);
// Backend must enforce roles and tenant scope independently of hidden UI controls.
const foreign = (
  await call(admin, "issue", {
    tenant: "other",
    id: "foreign-user",
    role: "user",
  })
).token;
await call(foreign, "console", { tenant }, 403);
await call(foreign, "console", { tenant: "other" });
await call(user, "issue", { tenant, id: "blocked-user", role: "user" }, 403);
await call(user, "publish", policy, 403);
await call(user, "preview", policy, 403);
await call(user, "policies", { tenant }, 403);
await call(user, "audit", { tenant }, 403);
await call(user, "queue", {}, 403);
await call(user, "rotate", { tenant, id: "olivia" }, 403);
await call(user, "disable", { tenant, id: "case-review" }, 403);
await call(
  user,
  "rebind",
  { tenant, id: "support-agent", key_alias: "x" },
  403,
);
await call(
  user,
  "ticket",
  { tenant, ticket: "CASE-X", owner: "olivia", balance: 1 },
  403,
);
await call(user, "timeline", { tenant, task: "0".repeat(32) }, 403);
await call(user, "review", { action: "0".repeat(32), approve: true }, 403);
await call(reviewer, "issue", { tenant, id: "blocked-user", role: "user" }, 403);
await call(reviewer, "audit", { tenant }, 403);
await call(reviewer, "disable", { tenant, id: "olivia" }, 403);
await call(reviewer, "console", { tenant });
await call(agents["support-agent"], "publish", policy, 403);
await call(agents["support-agent"], "revoke", { task: "0".repeat(32) }, 403);
const userSnapshot = await call(user, "console", { tenant });
assert(!("identities" in userSnapshot) && !("policies" in userSnapshot));
const reviewerSnapshot = await call(reviewer, "console", { tenant });
assert(!("tickets" in reviewerSnapshot) && !("tasks" in reviewerSnapshot));
const adminSnapshot = await call(admin, "console", { tenant });
assert(
  Array.isArray(adminSnapshot.identities) &&
    Array.isArray(adminSnapshot.tickets),
);
let firstTask;
for (let i = 0; i < 10; i++) {
  const agent = Object.keys(agents)[i % 4],
    ticket = "CASE-" + (1040 + i);
  await call(admin, "ticket", {
    tenant,
    owner: "olivia",
    ticket,
    balance: 9000,
  });
  const { task } = await call(user, "delegate", {
    agent,
    ticket,
    ttl: 1800,
    ceiling: 4000,
  });
  if (i === 0) firstTask = task;
  const tool = async (name, args) =>
    (
      await call(agents[agent], "mcp", {
        jsonrpc: "2.0",
        id: 1,
        method: "tools/call",
        params: { name, arguments: args },
      })
    ).result.structuredContent;
  const { action } = await tool("propose_refund", {
    task,
    amount: 300 + i * 100,
  });
  assert(action);
  if (i < 7) {
    await call(reviewer, "review", { action, approve: i !== 4 });
    if (i < 4)
      assert.equal(
        (await tool("execute_refund", { action })).outcome,
        "executed",
      );
  } else await call(admin, "review", { action, approve: true }, 403);
}
await call(foreign, "revoke", { task: firstTask }, 403);
delete process.env.L3_ADMIN;
const browser = await chromium.launch({
  executablePath:
    process.env.CHROME_PATH ||
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
});
try {
  const page = await browser.newPage({
    viewport: { width: 1440, height: 980 },
    locale: "zh-CN",
  });
  page.setDefaultTimeout(4800);
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text().slice(0, 150));
  });
  const button = (name) => page.getByRole("button", { name, exact: true });
  const shot = async (name) => {
    await page.waitForTimeout(500);
    assert(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    );
    if (process.env.SCREENSHOTS === "1")
      await page.screenshot({
        path: "../../docs/evidence/l3/console-" + name + ".png",
        fullPage: true,
      });
  };
  const login = async (key, tab) => {
    await page.getByPlaceholder("租户 ID").fill(tenant);
    await page.getByPlaceholder("Bearer Token").fill(key);
    await page.locator("button[type=submit]").click();
    await page.locator("h1").getByText(tab).waitFor();
    assert(
      await page.evaluate(
        () =>
          !localStorage.length && !sessionStorage.length && !document.cookie,
      ),
    );
  };
  const r = await page.goto(base + "/console/");
  assert(
    r.headers()["content-security-policy"].includes("frame-ancestors 'none'"),
  );
  await page.locator("h1").last().waitFor();
  await shot("login");
  await login(admin, "运行总览");
  await shot("overview");
  await page.setViewportSize({ width: 390, height: 844 });
  await shot("mobile");
  await page.setViewportSize({ width: 1440, height: 980 });
  for (const name of [
    "身份管理",
    "工单管理",
    "任务委托",
    "审计日志",
    "策略管理",
  ])
    await button(name).click();
  await button("编辑策略").click();
  await page.getByRole("spinbutton").fill("3000");
  await button("预览影响").click();
  await button("发布策略").waitFor();
  await shot("policy");
  await page.getByRole("spinbutton").fill("2000");
  assert.equal(await button("发布策略").count(), 0);
  await page.keyboard.press("Escape");
  await page.reload();
  await login(reviewer, "审批中心");
  await shot("review");
  await page.locator(".ant-table button.ant-btn-link").first().click();
  await page.locator(".ant-popconfirm button:last-child").click();
  await page.waitForFunction(
    () => document.querySelectorAll("tr.ant-table-row").length === 2,
  );
  await button("退出登录").click();
  await login(user, "工单管理");
  await button("任务委托").click();
  await page.locator("tr.ant-table-row").first().waitFor();
  assert.equal(await button("身份管理").count(), 0);
  await page
    .locator(".ant-table button.ant-btn-link")
    .filter({ hasText: "撤销" })
    .first()
    .click();
  await page.locator(".ant-popconfirm button:last-child").click();
  await page.getByText("已撤销", { exact: true }).first().waitFor();
  await button("退出登录").click();
  await login(admin, "运行总览");
  await button("策略管理").click();
  await button("编辑策略").click();
  await page.getByRole("spinbutton").fill("2500");
  await button("预览影响").click();
  await button("发布策略").click();
  await page.locator(".ant-popconfirm button:last-child").click();
  await page.getByText("v2 · 当前", { exact: true }).waitFor();
  assert.equal(
    (await call(admin, "console", { tenant })).policies[0].ceiling,
    2500,
  );
  await button("身份管理").click();
  await button("签发凭据").click();
  await page.getByLabel("身份 ID").fill("new-agent");
  await page.locator(".ant-drawer .ant-select").first().click();
  await page
    .locator(".ant-select-item-option")
    .filter({ hasText: "Agent" })
    .first()
    .click();
  await page.locator(".ant-drawer button[type=submit]").click();
  await page.getByText("请立即保存新凭据").waitFor();
  const secret = page.locator(".ant-modal input[type=password]");
  assert((await secret.inputValue()).length >= 32);
  await button("已保存").click();
  await secret.waitFor({ state: "detached" });
  await page.getByText("new-agent", { exact: true }).first().waitFor();
  await button("任务委托").click();
  await page
    .locator(".ant-table button")
    .filter({ hasText: "时间线" })
    .first()
    .click();
  await page
    .locator(".ant-drawer pre")
    .filter({ hasText: "delegate" })
    .waitFor();
  assert.deepEqual(errors, []);
  console.log(
    "PASS: login, permissions, policy preview, approval, logout, mobile",
  );
} finally {
  await browser.close();
}
