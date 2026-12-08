import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import transform from "../hooks/tetyana-dyck-ci.mjs";

test("read-only probe actions return null (HTTP 204) with zero side effects", async () => {
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "ci-hook-probe-"));
  const prev = process.env.OPENCLAW_STATE_DIR;
  process.env.OPENCLAW_STATE_DIR = tmp;
  try {
    for (const action of ["list_flows", "find_latest_flow", "ping", "unknown_action"]) {
      const res = await transform({ payload: { action }, headers: {}, path: "tetyana-dyck-ci" });
      assert.equal(res, null);
    }
    await assert.rejects(
      fs.access(path.join(tmp, "workspace-tetyana-dyck/state/ci-deploy-events.jsonl")),
      { code: "ENOENT" },
    );
  } finally {
    if (prev === undefined) delete process.env.OPENCLAW_STATE_DIR;
    else process.env.OPENCLAW_STATE_DIR = prev;
    await fs.rm(tmp, { recursive: true, force: true });
  }
});

test("create_flow records sanitized deploy event and returns bounded wake action", async () => {
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "ci-hook-flow-"));
  const prev = process.env.OPENCLAW_STATE_DIR;
  process.env.OPENCLAW_STATE_DIR = tmp;
  try {
    const state = {
      siteUrl: "https://familybuilder.io",
      version: "0.1.104",
      sha: "abcdef123456",
      runUrl: "https://github.com/t-boris/Tetyana-Dyck-Web/actions/runs/999",
      conclusion: "success",
    };
    const res = await transform({
      payload: {
        action: "create_flow",
        goal: "deploy-success 0.1.104\nwith-newline",
        stateJson: JSON.stringify(state),
      },
      headers: {},
      path: "tetyana-dyck-ci",
    });
    assert.equal(res.kind, "wake");
    assert.equal(res.mode, "now");
    assert.match(res.text, /deploy-success 0\.1\.104 with-newline/);
    assert.match(res.text, /version=0\.1\.104/);
    assert.match(res.text, /conclusion=success/);
    assert.match(res.text, /siteUrl=https:\/\/familybuilder\.io/);
    assert.ok(!res.text.includes("\n"));

    const logPath = path.join(tmp, "workspace-tetyana-dyck/state/ci-deploy-events.jsonl");
    const lines = (await fs.readFile(logPath, "utf8")).trim().split("\n");
    assert.equal(lines.length, 1);
    const rec = JSON.parse(lines[0]);
    assert.equal(rec.route, "tetyana-dyck-ci");
    assert.equal(rec.action, "create_flow");
    assert.equal(rec.state.version, "0.1.104");
  } finally {
    if (prev === undefined) delete process.env.OPENCLAW_STATE_DIR;
    else process.env.OPENCLAW_STATE_DIR = prev;
    await fs.rm(tmp, { recursive: true, force: true });
  }
});
