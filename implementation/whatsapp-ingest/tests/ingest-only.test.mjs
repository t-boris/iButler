import assert from "node:assert/strict";
import { test } from "node:test";
import { mkdtemp, mkdir, copyFile, readFile, rm } from "node:fs/promises";
import { tmpdir, homedir } from "node:os";
import { existsSync } from "node:fs";
import { join } from "node:path";
import vm from "node:vm";
import { createInboxFeeder, guardIngestOnlySocket, toInboxRecord } from "../lib/ingest-only.mjs";

const INSTALLED_INBOX = join(homedir(), ".openclaw/workspace-butler/lib/inbox.py");
const INSTALLED_DIST = process.env.BUTLER_TEST_WHATSAPP_DIST || join(homedir(), ".openclaw/extensions/whatsapp/dist");
const TEST_PYTHON = process.env.BUTLER_TEST_PYTHON || (existsSync("/opt/miniconda3/bin/python3") ? "/opt/miniconda3/bin/python3" : "python3");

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

test("real inbox persists, deduplicates bursts, preserves literal shell syntax and local timestamps",
  { skip: !existsSync(INSTALLED_INBOX) && "private inbox library is not installed" }, async () => {
  const workspace = await mkdtemp(join(tmpdir(), "wa-inbox-test-"));
  try {
    await mkdir(join(workspace, "lib"));
    await copyFile(INSTALLED_INBOX, join(workspace, "lib/inbox.py"));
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

test("installed inbound handler returns before route, reactions, typing, commands, or model dispatch",
  { skip: !existsSync(INSTALLED_DIST) && "private WhatsApp extension is not installed" }, async () => {
  const dist = INSTALLED_DIST;
  const { readdir } = await import("node:fs/promises");
  const candidates = [];
  const setupDir = join(dist, ".setup");
  if (existsSync(setupDir)) {
    for (const file of (await readdir(setupDir)).filter((f) => /^monitor-.*\.mjs$/.test(f))) {
      candidates.push({ filePath: join(setupDir, file), isMjs: true });
    }
  }
  for (const file of (await readdir(dist)).filter((f) => /^monitor-.*\.js$/.test(f))) {
    candidates.push({ filePath: join(dist, file), isMjs: false });
  }
  let handler;
  let usesNormalized = false;
  for (const { filePath, isMjs } of candidates) {
    const text = await readFile(filePath, "utf8");
    if (!text.includes("function createWebOnMessageHandler(params)")) continue;
    const after = text.split("function createWebOnMessageHandler(params)")[1];
    const endIdx = after.indexOf("\n}\n");
    handler = endIdx !== -1 ? after.slice(0, endIdx + 2) : after.split("//#endregion")[0];
    usesNormalized = isMjs;
    break;
  }
  assert.ok(handler, "installed monitor exists");
  const sample = (body = "Входящее сообщение") => (
    usesNormalized ? normalizedMessage({ payload: { body } }) : message({ body })
  );
  let writes = 0;
  const context = vm.createContext({ bufferWhatsAppInboxMessage: async () => { writes++; } });
  const onMessage = vm.runInContext("(function createWebOnMessageHandler(params)" + handler + ")({})", context);
  await onMessage(sample("/status"));
  assert.equal(writes, 1); // Any legacy route or 2026.12.4 resolvePeerId/route reference would throw in this context.
  const failed = vm.createContext({ bufferWhatsAppInboxMessage: async () => { throw new Error("storage failure"); } });
  const failingHandler = vm.runInContext("(function createWebOnMessageHandler(params)" + handler + ")({})", failed);
  await assert.rejects(failingHandler(sample()), /storage failure/);
});
