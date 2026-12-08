import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";

const SAFE_READ_ONLY_ACTIONS = new Set([
  "list_flows",
  "find_latest_flow",
  "ping",
]);

const MAX_GOAL_CHARS = 240;
const MAX_FIELD_CHARS = 120;
const MAX_URL_CHARS = 240;
const MAX_WAKE_CHARS = 480;

function resolveStateDir() {
  const configured = process.env.OPENCLAW_STATE_DIR?.trim();
  return configured ? path.resolve(configured) : path.join(os.homedir(), ".openclaw");
}

function sanitizeText(value, maxChars) {
  if (typeof value !== "string") return "";
  return value
    .replace(/[\r\n\t]+/g, " ")
    .replace(/[\u0000-\u001f\u007f]/g, "")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, maxChars);
}

function sanitizeUrl(value) {
  const cleaned = sanitizeText(value, MAX_URL_CHARS);
  if (!cleaned) return "";
  try {
    const parsed = new URL(cleaned);
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
      return "";
    }
    return parsed.toString().slice(0, MAX_URL_CHARS);
  } catch {
    return "";
  }
}

function parseState(rawState) {
  if (rawState === null || rawState === undefined || rawState === "") {
    return {};
  }
  if (typeof rawState === "object" && !Array.isArray(rawState)) {
    return rawState;
  }
  if (typeof rawState === "string") {
    try {
      const parsed = JSON.parse(rawState);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed;
      }
      return { value: parsed };
    } catch {
      return { raw: rawState.slice(0, 2000) };
    }
  }
  return { value: rawState };
}

function buildWakeText(goal, state) {
  const parts = [`CI deploy webhook (tetyana-dyck-ci): ${goal}`];
  const version = sanitizeText(
    state?.version ?? state?.release ?? state?.tag ?? "",
    MAX_FIELD_CHARS,
  );
  const conclusion = sanitizeText(
    state?.conclusion ?? state?.status ?? state?.result ?? "",
    MAX_FIELD_CHARS,
  );
  const siteUrl = sanitizeUrl(
    state?.siteUrl ?? state?.site_url ?? state?.url ?? "",
  );
  const runUrl = sanitizeUrl(
    state?.runUrl ?? state?.run_url ?? state?.workflowUrl ?? "",
  );

  if (version) parts.push(`version=${version}`);
  if (conclusion) parts.push(`conclusion=${conclusion}`);
  if (siteUrl) parts.push(`siteUrl=${siteUrl}`);
  if (runUrl) parts.push(`runUrl=${runUrl}`);
  parts.push("log=state/ci-deploy-events.jsonl");

  return parts.join(" | ").slice(0, MAX_WAKE_CHARS);
}

export async function transform({ payload, headers, path: reqPath } = {}) {
  void headers;
  void reqPath;

  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return null;
  }

  const action = typeof payload.action === "string" ? payload.action.trim() : "";
  if (!action || SAFE_READ_ONLY_ACTIONS.has(action)) {
    return null;
  }

  if (action !== "create_flow") {
    return null;
  }

  const goal = sanitizeText(payload.goal, MAX_GOAL_CHARS) || "CI deploy event";
  const state = parseState(payload.stateJson);

  const stateDir = resolveStateDir();
  const eventsDir = path.join(stateDir, "workspace-tetyana-dyck", "state");
  const eventsPath = path.join(eventsDir, "ci-deploy-events.jsonl");

  const record = {
    receivedAt: new Date().toISOString(),
    route: "tetyana-dyck-ci",
    action: "create_flow",
    goal,
    state,
  };

  await fs.mkdir(eventsDir, { recursive: true, mode: 0o700 });
  await fs.appendFile(eventsPath, `${JSON.stringify(record)}\n`, {
    encoding: "utf8",
    mode: 0o600,
  });

  return {
    kind: "wake",
    mode: "now",
    text: buildWakeText(goal, state),
  };
}

export default transform;
