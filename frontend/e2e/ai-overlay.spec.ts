import { expect, test } from "@playwright/test";
import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtempSync, rmSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

const repo = resolve("..");
const venvPython = join(repo, ".local-runtime", "venv", "Scripts", "python.exe");
const recordsPython = join(repo, ".local-runtime", "records", "Scripts", "python.exe");
const python = process.env.LAF_TEST_PYTHON ?? (existsSync(venvPython) ? venvPython : existsSync(recordsPython) ? recordsPython : "python");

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

async function stopChild(child: ChildProcess | undefined) {
  if (!child?.pid || child.exitCode !== null || child.signalCode !== null) return;
  await new Promise<void>((done) => {
    const timer = setTimeout(() => {
      try { child.kill("SIGKILL"); } catch { /* ignore */ }
      done();
    }, 5_000);
    child.once("close", () => { clearTimeout(timer); done(); });
    child.kill();
  });
}

test("shows live advisory AI overlay, camera FPS, and AI rate against the fixture backend", async ({ page }) => {
  test.setTimeout(60_000);
  const root = mkdtempSync(join(tmpdir(), "laf-ai-overlay-"));
  const frontendPort = await unusedPort();
  const backendPort = await unusedPort();
  const frontendUrl = `http://127.0.0.1:${frontendPort}`;
  const backendUrl = `http://127.0.0.1:${backendPort}/api/v1`;
  let backend: ChildProcess | undefined;
  let frontend: ChildProcess | undefined;

  try {
    backend = spawn(python, ["-m", "backend.app"], {
      cwd: repo,
      windowsHide: true,
      env: {
        ...process.env,
        LOCALAPPDATA: root,
        LAF_DATA_ROOT: join(root, "records"),
        LAF_BACKEND_PORT: String(backendPort),
        LAF_FRONTEND_PORT: String(frontendPort),
        LAF_BACKEND_MODE: "fixture",
        LAF_SIMULATION_PROFILE: "fixture-review-v1",
      },
    });
    let backendLog = "";
    backend.stderr?.on("data", (chunk) => { backendLog += String(chunk); });
    backend.stdout?.resume();

    frontend = spawn(process.execPath, [resolve("scripts/serve.mjs"), "start"], {
      cwd: resolve("."),
      windowsHide: true,
      env: {
        ...process.env,
        LAF_FRONTEND_PORT: String(frontendPort),
        LAF_BACKEND_PORT: String(backendPort),
        LAF_MODE: "records",
      },
    });
    let frontendLog = "";
    frontend.stderr?.on("data", (chunk) => { frontendLog += String(chunk); });
    frontend.stdout?.resume();

    await expect.poll(async () => {
      if (backend?.exitCode !== null) throw new Error(backendLog);
      try {
        const res = await fetch(`${backendUrl}/bootstrap`, { headers: { Origin: frontendUrl }, signal: AbortSignal.timeout(850) });
        return res.status;
      } catch {
        return 0;
      }
    }, { timeout: 15_000, message: "Fixture backend did not start" }).toBe(200);

    await expect.poll(async () => {
      if (frontend?.exitCode !== null) throw new Error(frontendLog);
      try {
        const res = await fetch(frontendUrl, { signal: AbortSignal.timeout(850) });
        return res.status;
      } catch {
        return 0;
      }
    }, { timeout: 15_000, message: "Frontend server did not start" }).toBe(200);

    const refImage = join(root, "ref.png");
    execFileSync(python, [
      "-c",
      "import sys; from PIL import Image; Image.new('RGB', (80, 40), (40, 120, 160)).save(sys.argv[1])",
      refImage,
    ], { windowsHide: true });

    await page.goto(`${frontendUrl}/objects/new`);
    await page.getByRole("textbox", { name: "Object name" }).fill("Overlay target");
    await page.locator('input[type="file"]').setInputFiles(refImage);
    await expect(page.getByRole("img", { name: "Normalized reference preview" })).toBeVisible();
    await page.getByRole("button", { name: "Next", exact: true }).click();
    for (const [index, label] of ["X", "Y", "Width", "Height"].entries()) {
      await page.getByRole("textbox", { name: `${label} · px`, exact: true }).fill(["10", "10", "30", "20"][index]);
    }
    await page.getByRole("button", { name: "Register Object" }).click();
    await expect(page.getByRole("heading", { name: "Object Details" })).toBeVisible();

    await page.getByRole("link", { name: "Open Search Setup" }).click();
    await page.getByRole("radio", { name: "PS4 controller" }).check();
    await page.getByRole("button", { name: "Acquire control" }).click();
    await expect(page.getByRole("button", { name: "Start Search" })).toBeEnabled();
    await page.getByRole("button", { name: "Start Search" }).click();
    await expect(page).toHaveURL(/\/sessions\/[^/]+\/live$/);

    const robotRegion = page.getByRole("region", { name: "Robot camera" });
    await expect(robotRegion.getByRole("status", { name: "Advisory AI overlay" })).toContainText("Advisory AI overlay · Searching");
    await expect(robotRegion.getByText(/Camera: \d+\.\d+ fps/)).toBeVisible();
    await expect(robotRegion.getByText(/AI rate: \d+\.\d+ Hz/)).toBeVisible();

    // Candidate review pauses the search and hides the live advisory overlay.
    const review = page.getByRole("region", { name: "Review potential match" });
    await expect(review).toBeVisible({ timeout: 10_000 });
    await expect(robotRegion.getByRole("status", { name: "Advisory AI overlay" })).toHaveCount(0);

    // Reject and resume so continuity suppression shows the suppressed advisory box on the live canvas.
    await review.getByRole("button", { name: "Reject Match" }).click();
    await expect(review).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Resume", exact: true })).toBeEnabled();
    await page.getByRole("button", { name: "Resume", exact: true }).click();

    const overlayStatus = robotRegion.getByRole("status", { name: "Advisory AI overlay" });
    await expect(overlayStatus).toContainText("Advisory AI overlay · Suppressed after reject (85%)", { timeout: 10_000 });
    await expect(robotRegion.getByText(/Camera: \d+\.\d+ fps/)).toBeVisible();
    await expect(robotRegion.getByText(/AI rate: \d+\.\d+ Hz/)).toBeVisible();

    const canvasHasAmberBox = await robotRegion.locator("canvas").evaluate((canvas) => {
      if (!(canvas instanceof HTMLCanvasElement)) return false;
      const ctx = canvas.getContext("2d");
      if (!ctx || canvas.width === 0 || canvas.height === 0) return false;
      // Scan the top edge of the suppressed box (303, 203, 83, 41) for amber #f59e0b dash pixels.
      const { data } = ctx.getImageData(303, 201, 24, 5);
      for (let i = 0; i < data.length; i += 4) {
        if (data[i] > 200 && data[i + 1] > 120 && data[i + 2] < 60) return true;
      }
      return false;
    });
    expect(canvasHasAmberBox).toBe(true);

    await page.getByRole("button", { name: "Stop Search", exact: true }).click();
    await expect(page).toHaveURL(/\/sessions\/[^/]+\/result$/);
  } finally {
    await stopChild(frontend);
    await stopChild(backend);
    rmSync(root, { recursive: true, force: true });
  }
});
