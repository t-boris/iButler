import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { test } from "node:test";
import { mkdtemp, mkdir, copyFile, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { existsSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import { createInboxFeeder, guardIngestOnlySocket, toInboxRecord } from "../lib/ingest-only.mjs";

const TRACKED_INBOX = fileURLToPath(new URL("../../butler-core/workspace/lib/inbox.py", import.meta.url));
const INSTALLER = fileURLToPath(new URL("../install.py", import.meta.url));
const TEST_PYTHON = process.env.BUTLER_TEST_PYTHON || "python3";

const message = (extra = {}) => ({ accessControlPassed: true, from: "+15550000001",
  id: "fixture-id", body: "Входящее сообщение", timestamp: Date.now(), chatType: "direct", ...extra });

const normalizedMessage = ({ admission = {}, event = {}, payload = {}, platform = {}, group } = {}) => ({
  admission: {
    accountId: "default",
    conversation: { kind: "direct", id: "+15550000001", ...admission.conversation },
    ingress: { admission: "dispatch", decision: "allow", ...admission.ingress },
    senderAccess: "senderAccess" in admission ? admission.senderAccess : { allowed: true, decision: "allow" },
  },
  event: { id: "norm-fixture-id", timestamp: Date.now(), ...event },
  payload: { body: "Входящее сообщение", ...payload },
  platform: {
    chatJid: "15550000001@s.whatsapp.net",
    senderE164: "+15550000001",
    senderName: "Alice",
    pushName: "Alice Push",
    fromMe: false,
    ...platform,
  },
  ...(group !== undefined ? { group } : {}),
});

test("only admitted inbound content is buffered; self messages cannot loop", () => {
  assert.equal(toInboxRecord(message({ accessControlPassed: false })), null);
  assert.equal(toInboxRecord(message({ accessControlPassed: undefined })), null);
  assert.equal(toInboxRecord(message({ fromMe: true })), null);
  assert.equal(toInboxRecord(message({ body: " " })), null);
});

test("group source and speaker remain separate, including media placeholders", () => {
  const record = toInboxRecord(message({ chatType: "group", chatId: "fixture@g.us",
    groupSubject: "Project", senderName: "Sender", body: "<media:image>" }));
  assert.equal(record.source_id, "fixture@g.us");
  assert.equal(record.sender, "Sender");
  assert.equal(record.text, "<media:image>");
  assert.equal(record.from_self, false);
});

test("2026.12.4 normalizedMsg direct, group, and media placeholder payloads map cleanly", () => {
  const ts = Date.now();
  const direct = toInboxRecord(normalizedMessage({
    event: { id: "dm-123", timestamp: ts },
    payload: { body: "Привет" },
  }));
  assert.deepEqual(direct, {
    platform: "whatsapp",
    source_id: "+15550000001",
    text: "Привет",
    source_title: "Alice",
    sender: "Alice",
    timestamp_ms: ts,
    msg_id: "dm-123",
    from_self: false,
  });

  const fallbackDirect = toInboxRecord(normalizedMessage({
    admission: { conversation: { kind: "direct", id: "+15550000099" }, senderAccess: undefined, ingress: { decision: "allow", admission: "dispatch" } },
    platform: { senderE164: undefined, sender: { e164: "+15550000009" }, senderName: undefined, pushName: "Bob" },
    payload: { body: "Fallback" },
  }));
  assert.equal(fallbackDirect.source_id, "+15550000009");
  assert.equal(fallbackDirect.source_title, "Bob");
  assert.equal(fallbackDirect.sender, "Bob");

  const groupMsg = toInboxRecord(normalizedMessage({
    admission: {
      conversation: { kind: "group", id: "fixture@g.us" },
      ingress: { admission: "observe", decision: "observe" },
      senderAccess: { allowed: true, decision: "allow" },
    },
    platform: {
      chatJid: "fixture@g.us",
      senderE164: "+15550000002",
      senderName: "Sender",
      pushName: "Sender Push",
    },
    group: { subject: "Project" },
    payload: { body: "<media:image>" },
  }));
  assert.equal(groupMsg.source_id, "fixture@g.us");
  assert.equal(groupMsg.source_title, "Project");
  assert.equal(groupMsg.sender, "Sender");
  assert.equal(groupMsg.text, "<media:image>");
  assert.equal(groupMsg.from_self, false);
});

test("2026.12.4 normalizedMsg enforces fromMe, senderAccess, ingress decision, admission, and source checks", () => {
  assert.equal(toInboxRecord(normalizedMessage({ platform: { fromMe: true } })), null);
  assert.equal(toInboxRecord(normalizedMessage({
    admission: { senderAccess: { allowed: false, decision: "block" }, ingress: { decision: "allow", admission: "dispatch" } },
  })), null);
  assert.equal(toInboxRecord(normalizedMessage({
    admission: { senderAccess: undefined, ingress: { decision: "block", admission: "dispatch" } },
  })), null);
  assert.equal(toInboxRecord(normalizedMessage({
    admission: { senderAccess: { decision: "pairing" }, ingress: { decision: "pairing", admission: "dispatch" } },
  })), null);
  assert.equal(toInboxRecord(normalizedMessage({
    admission: { senderAccess: { allowed: true }, ingress: { decision: "allow", admission: "drop" } },
  })), null);
  assert.equal(toInboxRecord(normalizedMessage({
    admission: { senderAccess: { allowed: true }, ingress: { decision: "allow", admission: "block" } },
  })), null);
  assert.equal(toInboxRecord(normalizedMessage({ payload: { body: "   " } })), null);
  assert.throws(() => toInboxRecord(normalizedMessage({
    admission: { conversation: { kind: "direct", id: "" } },
    platform: { chatJid: "", senderE164: undefined, sender: {} },
  })), /missing source identifier/);
});

test("socket blocks text, media, reactions, online, typing, and read receipts", async () => {
  const calls = [];
  const sock = guardIngestOnlySocket({
    sendMessage: async (...args) => calls.push(["send", ...args]),
    sendPresenceUpdate: async (...args) => calls.push(["presence", ...args]),
    readMessages: async (...args) => calls.push(["read", ...args]),
  });
  for (const content of [{ text: "error" }, { image: Buffer.alloc(1) }, { react: { text: "👍" } }]) {
    await assert.rejects(sock.sendMessage("fixture", content), /outbound messages are disabled/);
  }
  for (const presence of ["available", "composing", "recording", "paused"]) {
    await sock.sendPresenceUpdate(presence, "fixture");
  }
  await sock.readMessages([{ id: "fixture-id" }]);
  assert.deepEqual(calls, []);
  await sock.sendPresenceUpdate("unavailable");
  assert.deepEqual(calls, [["presence", "unavailable", undefined]]);
});

test("real inbox persists, deduplicates bursts, preserves literal shell syntax and local timestamps", async () => {
  assert.ok(existsSync(TRACKED_INBOX), `tracked inbox library missing: ${TRACKED_INBOX}`);
  const workspace = await mkdtemp(join(tmpdir(), "wa-inbox-test-"));
  try {
    await mkdir(join(workspace, "lib"));
    await copyFile(TRACKED_INBOX, join(workspace, "lib/inbox.py"));
    const feed = createInboxFeeder({ workspace, python: TEST_PYTHON });
    const text = 'Привет "Борис"\n$(touch SHOULD_NOT_EXIST) `echo unsafe` & <tag>';
    const input = message({ body: text });
    const receipts = await Promise.all(Array.from({ length: 5 }, () => feed(input)));
    assert.equal(receipts.filter((r) => r.buffered).length, 1);
    const rows = (await readFile(join(workspace, "state/inbox/buffer.jsonl"), "utf8")).trim().split("\n").map(JSON.parse);
    assert.equal(rows.length, 1);
    assert.equal(rows[0].text, text);
    assert.equal(rows[0].key, "whatsapp:+15550000001:fixture-id");
    assert.ok(Math.abs(new Date(rows[0].ts).getTime() - input.timestamp) < 1000);
    assert.equal(rows[0].processed, false);
    await assert.rejects(readFile(join(workspace, "SHOULD_NOT_EXIST")), { code: "ENOENT" });
    assert.deepEqual(await feed(message({ id: "old", timestamp: Date.now() - 4 * 86400000 })), { buffered: false });
  } finally { await rm(workspace, { recursive: true, force: true }); }
});

test("worker failures and timeouts reject locally without exposing message content", async () => {
  const feed = createInboxFeeder({ workspace: tmpdir(), python: "/missing/python" });
  await assert.rejects(feed(message()), /could not start inbox worker/);
  const workspace = await mkdtemp(join(tmpdir(), "wa-timeout-test-"));
  try {
    const { writeFile } = await import("node:fs/promises");
    const writer = join(workspace, "slow.py");
    await writeFile(writer, "import time\ntime.sleep(10)\n");
    await assert.rejects(createInboxFeeder({ workspace, writer, python: TEST_PYTHON, timeoutMs: 100 })(message()), /timed out/);
  } finally { await rm(workspace, { recursive: true, force: true }); }
});

test("patched inbound handler returns before route, reactions, typing, commands, or model dispatch", async () => {
  const root = await mkdtemp(join(tmpdir(), "wa-handler-test-"));
  try {
    const dist = join(root, "dist");
    const setupDir = join(dist, ".setup");
    const fakeHome = join(root, "home");
    await mkdir(setupDir, { recursive: true });
    await mkdir(fakeHome, { recursive: true });
    const monitorPath = join(setupDir, "monitor-fixture.mjs");
    const socketPath = join(setupDir, "socket-close-fixture.mjs");
    await writeFile(
      monitorPath,
      [
        "function connect(options) {",
        '\tconst presence = options.selfChatMode ? "unavailable" : "available";',
        "\treturn presence;",
        "}",
        "function createWebOnMessageHandler(params) {",
        "\treturn async (normalizedMsg) => {",
        '\t\tconst canRunDirectEarlyAudioPreflight = normalizedMsg.admission.ingress.decision === "allow";',
        "\t\tconst cfg = params.loadConfig?.() ?? params.cfg;",
        "\t\treturn resolvePeerId(cfg, canRunDirectEarlyAudioPreflight, normalizedMsg);",
        "\t};",
        "}",
        "",
      ].join("\n"),
      "utf8",
    );
    await writeFile(
      socketPath,
      [
        "async function createWaSocket() {",
        "\tconst sock = make({",
        "\t\tmarkOnlineOnConnect: false,",
        "\t});",
        '\tsock.ev.on("creds.update", () => {});',
        "\treturn sock;",
        "}",
        "",
      ].join("\n"),
      "utf8",
    );
    const env = { ...process.env, HOME: fakeHome, BUTLER_NODE_BIN: process.execPath };
    execFileSync(TEST_PYTHON, [INSTALLER, "--dist", dist], { env, stdio: "pipe" });
    execFileSync(TEST_PYTHON, [INSTALLER, "--dist", dist, "--check"], { env, stdio: "pipe" });

    const text = await readFile(monitorPath, "utf8");
    const after = text.split("function createWebOnMessageHandler(params)")[1];
    assert.ok(after, "patched monitor contains createWebOnMessageHandler");
    const endIdx = after.indexOf("\n}\n");
    const handler = endIdx !== -1 ? after.slice(0, endIdx + 2) : after.split("//#endregion")[0];
    const sample = (body = "Входящее сообщение") => normalizedMessage({ payload: { body } });
    let writes = 0;
    const context = vm.createContext({ bufferWhatsAppInboxMessage: async () => { writes++; } });
    const onMessage = vm.runInContext("(function createWebOnMessageHandler(params)" + handler + ")({})", context);
    await onMessage(sample("/status"));
    assert.equal(writes, 1); // Any 2026.12.4 loadConfig/resolvePeerId/route reference would throw in this context.
    const failed = vm.createContext({ bufferWhatsAppInboxMessage: async () => { throw new Error("storage failure"); } });
    const failingHandler = vm.runInContext("(function createWebOnMessageHandler(params)" + handler + ")({})", failed);
    await assert.rejects(failingHandler(sample()), /storage failure/);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});
