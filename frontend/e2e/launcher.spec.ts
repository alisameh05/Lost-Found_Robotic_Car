import { expect, test, type Page } from "@playwright/test";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

test.skip(process.platform !== "win32", "Windows production launcher");

const repo = resolve("..");
const defaultPython = join(repo, ".local-runtime", "venv", "Scripts", "python.exe");
const recordsPython = join(repo, ".local-runtime", "records", "Scripts", "python.exe");
const python = process.env.LAF_TEST_PYTHON ?? (existsSync(defaultPython) ? defaultPython : recordsPython);

function unusedPort(): Promise<number> {
  return new Promise((done, reject) => {
    const server = createServer();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      if (address && typeof address === "object") server.close(() => done(address.port));
      else server.close(() => reject(new Error("No local test port was allocated.")));
    });
  });
}

function start(parent: string, frontend: number, backend: number, profile?: "fixture-v1" | "fixture-review-v1") {
  const env = { ...process.env };
  for (const key of Object.keys(env)) {
    if (key.startsWith("LAF_")) delete env[key];
  }
  const child = spawn("pwsh", ["-NoProfile", "-File", join(repo, "launch.ps1"), "--no-browser"], {
    cwd: repo, windowsHide: true, env: {
      ...env, LOCALAPPDATA: parent, LAF_PYTHON: python, LAF_FRONTEND_PORT: String(frontend),
      LAF_BACKEND_PORT: String(backend), LAF_MODE: "fixture", LAF_BACKEND_MODE: profile ? "fixture" : undefined,
      LAF_SIMULATION_PROFILE: profile, LAF_DATA_ROOT: profile ? join(parent, "LostAndFound-SoftwareReplay") : undefined,
      LAF_YOLOE_ASSETS: join(parent, "missing-models"), LAF_GESTURE_ASSETS: join(parent, "missing-models"),
    },
  });
  let output = "";
  child.stdout.on("data", (data) => { output += String(data); });
  child.stderr.on("data", (data) => { output += String(data); });
  child.stdin.on("error", () => { /* An early failure may have closed stdin. */ });
  const finished = new Promise<number | null>((done, reject) => {
    child.on("error", reject);
    child.on("close", done);
  });
  return {
    log: () => output,
    finished,
    async ready() {
      await expect.poll(() => output, { timeout: 20_000 }).toContain("Records storage ready.");
    },
    async stop() {
      child.stdin.end("\n");
      return finished;
    },
  };
}

async function register(page: Page, origin: string, name: string) {
  await page.goto(origin);
  await page.getByRole("link", { name: "Register Object", exact: true }).click();
  await page.getByRole("textbox", { name: "Object name" }).fill(name);
  await page.locator('input[type="file"]').setInputFiles(join(repo, "backend", "app", "preview_fixture", "robot.jpg"));
  await expect(page.getByRole("img", { name: "Normalized reference preview" })).toBeVisible();
  await page.getByRole("button", { name: "Next", exact: true }).click();
  for (const [field, value] of Object.entries({ X: "10", Y: "20", Width: "30", Height: "40" })) {
    await page.getByRole("textbox", { name: field + " · px", exact: true }).fill(value);
  }
  await page.getByRole("button", { name: "Register Object", exact: true }).click();
  await expect(page.getByRole("heading", { name })).toBeVisible();
}

test("the installed Windows app registers and reopens a record through a disarmed restart", { tag: "@records-qualification" }, async ({ page }, info) => {
  test.setTimeout(90_000);
  const parent = await mkdtemp(join(tmpdir(), "laf-launcher-"));
  const [frontend, backend, secondFrontend, secondBackend] = await Promise.all(
    Array.from({ length: 4 }, unusedPort),
  );
  const origin = `http://127.0.0.1:${frontend}`;
  const api = `http://127.0.0.1:${backend}`;
  await page.context().route("**/*", (route) =>
    [origin, api].includes(new URL(route.request().url()).origin) ? route.continue() : route.abort(),
  );
  let launcher = start(parent, frontend, backend);
  const boot = async () => {
    const response = await fetch(api + "/api/v1/bootstrap", { headers: { Origin: origin } });
    expect(response.status).toBe(200);
    return response.json();
  };
  try {
    await launcher.ready();
    expect(launcher.log()).toContain("Model missing, unreadable, or invalid: yoloe-26s-seg.pt");
    expect(launcher.log()).toContain("Device qualification is unavailable");
    const first = await boot();
    expect((await fetch(api + "/api/v1/health")).status).toBe(403);
    expect((await fetch(api + "/api/v1/bootstrap", { headers: { Origin: api } })).status).toBe(403);
    await page.goto(origin + "/objects");
    await expect(page.getByRole("status", { name: "Local application connection" }))
      .toHaveText("Records connected · Search unavailable");
    await expect(page.getByRole("heading", { name: "No objects registered" })).toBeVisible();
    await page.getByRole("link", { name: "Devices", exact: true }).click();
    await expect(page.locator("summary").filter({ hasText: "Qualification profile" })).toContainText("Unavailable");
    await register(page, origin, "Launcher test wallet");
    const saved = page.url();
    const reference = page.getByRole("img", { name: "Reference for Launcher test wallet", exact: true });
    await expect(reference).toBeVisible();

    const duplicate = start(parent, secondFrontend, secondBackend);
    try {
      expect(await duplicate.finished).toBe(1);
      expect(duplicate.log()).toContain("Cannot own the records data root");
    } finally {
      await duplicate.stop();
    }
    await expect(fetch(`http://127.0.0.1:${secondFrontend}/`)).rejects.toThrow();
    expect((await boot()).backend_boot_id).toBe(first.backend_boot_id);
    await page.reload();
    await expect(page.getByRole("heading", { name: "Launcher test wallet" })).toBeVisible();

    expect(await launcher.stop()).toBe(0);
    expect(launcher.log()).toContain("Motion permission revoked. Pending saves at shutdown: 0.");
    await expect(fetch(origin)).rejects.toThrow();
    await expect(fetch(api)).rejects.toThrow();
    launcher = start(parent, frontend, backend);
    await launcher.ready();
    const next = await boot();
    expect(next.backend_boot_id).not.toBe(first.backend_boot_id);
    expect(next.capability).not.toBe(first.capability);
    expect((await fetch(api + "/api/v1/health", { headers: { "X-App-Capability": first.capability } })).status).toBe(403);
    await page.goto(origin + "/objects");
    await page.getByRole("searchbox", { name: "Search objects" }).fill("Launcher test wallet");
    await page.getByRole("link", { name: "View details for Launcher test wallet", exact: true }).click();
    await expect(page).toHaveURL(saved);
    await expect(page.getByRole("heading", { name: "Launcher test wallet" })).toBeVisible();
    await expect(reference).toBeVisible();
    await page.getByRole("link", { name: "Start Search", exact: true }).click();
    await expect(page.getByRole("button", { name: "Start Search", exact: true })).toBeDisabled();
  } finally {
    await launcher.stop();
    await info.attach("launcher-output", { body: launcher.log(), contentType: "text/plain" });
    await rm(parent, { recursive: true, force: true, maxRetries: 3 });
  }
});

test("the Windows software replay connects every screen and reopens both search outcomes", { tag: "@connected-screens" }, async ({ page }, info) => {
  test.setTimeout(90_000);
  const parent = await mkdtemp(join(tmpdir(), "laf-launcher-screens-"));
  const [frontend, backend] = await Promise.all([unusedPort(), unusedPort()]);
  const origin = `http://127.0.0.1:${frontend}`;
  const api = `http://127.0.0.1:${backend}`;
  const ws = `ws://127.0.0.1:${backend}`;
  const responses = new Set<string>();
  const channels = new Set<string>();
  page.on("response", (response) => {
    const url = new URL(response.url());
    const request = response.request();
    if (url.origin === api && response.ok() &&
        (url.pathname === "/api/v1/bootstrap" || request.headers()["x-app-capability"])) {
      responses.add(`${request.method()} ${url.pathname}`);
    }
  });
  page.on("websocket", (socket) => {
    const url = new URL(socket.url());
    if (url.origin === ws) socket.on("framereceived", () => channels.add(url.pathname));
  });
  await page.context().route("**/*", (route) =>
    [origin, api].includes(new URL(route.request().url()).origin) ? route.continue() : route.abort(),
  );
  const cases = [
    { name: "Replay gesture target", mode: "Gestures", decision: "Confirm Match", disposition: "Confirmed" },
    { name: "Replay controller target", mode: "PS4 controller", decision: "Stop Search", disposition: "Not reviewed" },
  ] as const;
  const results: string[] = [];
  let launcher = start(parent, frontend, backend, "fixture-review-v1");
  try {
    await launcher.ready();
    for (const search of cases) {
      await register(page, origin, search.name);
      await page.getByRole("link", { name: "Open Search Setup", exact: true }).click();
      await expect(page.getByText("Simulated gesture input.", { exact: true })).toBeVisible();
      await expect(page.getByText("Simulated controller input.", { exact: true })).toBeVisible();
      await expect(page.getByRole("status", { name: "Local application connection" })).toHaveText("Backend simulation");
      await page.getByRole("radio", { name: search.mode }).check();
      await page.getByRole("link", { name: "View Devices" }).click();
      const selectedInput = page.getByRole("heading", { name: "Selected-mode input" }).locator("..");
      await expect(selectedInput).toContainText(search.mode === "Gestures" ? "Simulated gesture input" : "Simulated controller input");
      await expect(page.getByRole("heading", { name: "Simulated proximity" })).toBeVisible();
      await page.getByRole("link", { name: "Open Control Guide" }).click();
      await expect(page.getByRole("heading", { name: "Match review and recovery" })).toBeVisible();
      await page.getByRole("link", { name: "Return to Search Setup" }).click();
      await expect(page.getByRole("radio", { name: search.mode })).toBeChecked();
      const startSearch = page.getByRole("button", { name: "Start Search", exact: true });
      await expect(startSearch).toBeDisabled();
      await page.getByRole("button", { name: "Acquire control" }).click();
      await startSearch.click();
      await expect(page).toHaveURL(/\/sessions\/[^/]+\/live$/);
      const review = page.getByRole("region", { name: "Review potential match" });
      await expect(review.getByRole("img", { name: "Captured evidence" })).toBeVisible();
      await review.getByRole("button", { name: search.decision, exact: true }).click();
      await expect(page).toHaveURL(/\/sessions\/[^/]+\/result$/);
      results.push(page.url());
      await expect(page.getByRole("heading", {
        name: search.disposition === "Confirmed" ? "Match confirmed and saved" : "Search ended without confirmation",
      })).toBeVisible();
    }
    await page.getByRole("link", { name: "Return to Dashboard" }).click();
    const dashboard = page.getByRole("list", { name: "Recent registrations" });
    for (const search of cases) await expect(dashboard.getByRole("link", { name: new RegExp(search.name) })).toBeVisible();
    await expect(page.getByRole("list", { name: "Recent session records" }).getByRole("listitem")).toHaveCount(2);
    expect(await launcher.stop()).toBe(0);

    launcher = start(parent, frontend, backend, "fixture-review-v1");
    await launcher.ready();
    for (const [index, result] of results.entries()) {
      await page.goto(result);
      await expect(page.getByRole("img", { name: "Captured evidence" })).toBeVisible();
      await page.getByRole("link", { name: "View Session Details" }).click();
      const history = page.getByRole("region", { name: "Captured matches" });
      await expect(history.getByText(cases[index].disposition, { exact: true })).toBeVisible();
      await expect(history.getByRole("img", { name: "Captured evidence" })).toBeVisible();
    }
    await page.getByRole("link", { name: "Objects / History" }).click();
    await page.getByRole("searchbox", { name: "Search objects" }).fill(cases[0].name);
    await expect(page.getByRole("link", { name: `View details for ${cases[0].name}` })).toBeVisible();
    await expect(page.getByRole("link", { name: `View details for ${cases[1].name}` })).toHaveCount(0);
    await page.getByRole("link", { name: "Settings" }).click();
    const retention = page.getByRole("region", { name: "Saved retention" });
    await expect(retention).toContainText("7 days");
    await page.getByLabel("Proposed retention in days").fill("3");
    await page.getByRole("button", { name: "Preview Change" }).click();
    await page.getByRole("button", { name: "Review Change", exact: true }).click();
    await expect(retention).toContainText("7 days");
    await page.getByRole("button", { name: "Confirm and Apply" }).click();
    await expect(retention).toContainText("3 days");
    await page.reload();
    await expect(retention).toContainText("3 days");

    expect([...responses]).toEqual(expect.arrayContaining([
      "GET /api/v1/bootstrap", "GET /api/v1/health", "GET /api/v1/snapshot", "GET /api/v1/objects",
      "POST /api/v1/objects", "POST /api/v1/websocket-tickets", "POST /api/v1/control-lease", "POST /api/v1/sessions",
      "GET /api/v1/settings", "POST /api/v1/settings/retention-preview", "PUT /api/v1/settings/retention",
    ]));
    for (const result of results) {
      const apiSession = new URL(result).pathname.replace(/\/result$/, "");
      expect(responses.has(`POST /api/v1${apiSession}/actions`)).toBe(true);
      expect(responses.has(`GET /api/v1${apiSession}/matches`)).toBe(true);
    }
    expect([...channels]).toEqual(expect.arrayContaining(["/api/v1/events", "/api/v1/video/robot", "/api/v1/video/webcam"]));
  } finally {
    await launcher.stop();
    await info.attach("launcher-output", { body: launcher.log(), contentType: "text/plain" });
    await rm(parent, { recursive: true, force: true, maxRetries: 3 });
  }
});

test("launcher shutdown disarms an active fixture and restart shows it as Interrupted", async ({ page }, info) => {
  test.setTimeout(60_000);
  const parent = await mkdtemp(join(tmpdir(), "laf-launcher-active-"));
  const [frontend, backend] = await Promise.all([unusedPort(), unusedPort()]);
  const origin = `http://127.0.0.1:${frontend}`;
  const api = `http://127.0.0.1:${backend}`;
  await page.context().route("**/*", (route) =>
    [origin, api].includes(new URL(route.request().url()).origin) ? route.continue() : route.abort(),
  );
  let launcher = start(parent, frontend, backend, "fixture-v1");
  try {
    await launcher.ready();
    await register(page, origin, "Shutdown fixture");
    await page.getByRole("link", { name: "Open Search Setup", exact: true }).click();
    await page.getByRole("radio", { name: "PS4 controller" }).check();
    await page.getByRole("button", { name: "Acquire control" }).click();
    await page.getByRole("button", { name: "Start Search", exact: true }).click();
    await expect(page).toHaveURL(/\/sessions\/[^/]+\/live$/);
    await expect(page.getByText("Motion permission · Armed", { exact: true })).toBeVisible({ timeout: 15_000 });
    const live = page.url();
    expect(await launcher.stop()).toBe(0);
    expect(launcher.log()).toContain("Motion permission revoked. Pending saves at shutdown: 1.");

    launcher = start(parent, frontend, backend, "fixture-v1");
    await launcher.ready();
    await page.goto(live);
    await expect(page.getByText("Search has ended", { exact: true })).toBeVisible();
    await page.getByRole("link", { name: "View Search Result" }).click();
    await expect(page.getByText("Interrupted", { exact: true })).toBeVisible();
    await expect(page.getByText("The object remains Lost.", { exact: true })).toBeVisible();
  } finally {
    await launcher.stop();
    await info.attach("launcher-output", { body: launcher.log(), contentType: "text/plain" });
    await rm(parent, { recursive: true, force: true, maxRetries: 3 });
  }
});

test("an inaccessible data root closes both services", async ({}, info) => {
  const parent = await mkdtemp(join(tmpdir(), "laf-launcher-fault-"));
  const [frontend, backend] = await Promise.all([unusedPort(), unusedPort()]);
  const wrongFile = join(parent, "LostAndFound");
  await writeFile(wrongFile, "This path is occupied.");
  const launcher = start(parent, frontend, backend);
  try {
    expect(await launcher.finished).toBe(1);
    expect(launcher.log()).toContain("Cannot open the records data-root lock. Check LOCALAPPDATA permissions.");
    expect(await readFile(wrongFile, "utf8")).toBe("This path is occupied.");
    await expect(fetch(`http://127.0.0.1:${frontend}/`)).rejects.toThrow();
    await expect(fetch(`http://127.0.0.1:${backend}/`)).rejects.toThrow();
  } finally {
    await launcher.stop();
    await info.attach("launcher-output", { body: launcher.log(), contentType: "text/plain" });
    await rm(parent, { recursive: true, force: true, maxRetries: 3 });
  }
});

test("failed storage initialization preserves the incompatible database and closes both services", async ({}, info) => {
  const parent = await mkdtemp(join(tmpdir(), "laf-launcher-schema-"));
  const [frontend, backend] = await Promise.all([unusedPort(), unusedPort()]);
  const data = join(parent, "LostAndFound");
  await mkdir(data);
  const database = join(data, "records.sqlite3");
  const contents = "This file is not a SQLite database.";
  await writeFile(database, contents);
  const launcher = start(parent, frontend, backend);
  try {
    expect(await launcher.finished).toBe(1);
    expect(launcher.log()).toContain("Backend available. Checking records storage.");
    expect(launcher.log()).toContain("Records storage is unavailable.");
    expect(await readFile(database, "utf8")).toBe(contents);
    await expect(fetch(`http://127.0.0.1:${frontend}/`)).rejects.toThrow();
    await expect(fetch(`http://127.0.0.1:${backend}/`)).rejects.toThrow();
  } finally {
    await launcher.stop();
    await info.attach("launcher-output", { body: launcher.log(), contentType: "text/plain" });
    await rm(parent, { recursive: true, force: true, maxRetries: 3 });
  }
});

test("both services exit when the launcher process is lost", async ({}, info) => {
  const parent = await mkdtemp(join(tmpdir(), "laf-launcher-lost-"));
  const [frontend, backend] = await Promise.all([unusedPort(), unusedPort()]);
  const launcher = start(parent, frontend, backend);
  try {
    await launcher.ready();
    const pid = launcher.log().match(/Lost & Found launcher \(PID (\d+)\)/)?.[1];
    expect(pid).toBeDefined();
    process.kill(Number(pid));
    expect(await launcher.finished).not.toBe(0);
    expect(launcher.log()).toContain("Motion permission revoked.");
    await expect(fetch(`http://127.0.0.1:${frontend}/`)).rejects.toThrow();
    await expect(fetch(`http://127.0.0.1:${backend}/`)).rejects.toThrow();
  } finally {
    await launcher.stop();
    await info.attach("launcher-output", { body: launcher.log(), contentType: "text/plain" });
    await rm(parent, { recursive: true, force: true, maxRetries: 3 });
  }
});
