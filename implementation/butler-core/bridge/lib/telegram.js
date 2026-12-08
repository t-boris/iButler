// Receipt reaction through the Telegram Bot API. The gateway has no in-process
// reaction API, so the bridge calls setMessageReaction with the bot's token.
import fs from "node:fs";

const API = "https://api.telegram.org";
const ENV_PLACEHOLDER = /^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$/;

function resolveBotTokenValue(raw, env) {
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (!trimmed) return "";
    const match = ENV_PLACEHOLDER.exec(trimmed);
    if (match) {
      const value = env?.[match[1]];
      return typeof value === "string" ? value.trim() : "";
    }
    return trimmed;
  }
  if (raw && typeof raw === "object" && raw.source === "env" && typeof raw.id === "string") {
    const id = raw.id.trim();
    if (!id) return "";
    const value = env?.[id];
    return typeof value === "string" ? value.trim() : "";
  }
  return "";
}

export function resolveTelegramToken(cfg, accountId, env = process.env) {
  const telegram = cfg?.channels?.telegram;
  const accountKey = typeof accountId === "string" ? accountId.trim() : "";
  const isDefault = !accountKey || accountKey === "default";
  const accountCfg = accountKey && telegram?.accounts && typeof telegram.accounts === "object" && !Array.isArray(telegram.accounts)
    ? telegram.accounts[accountKey]
    : undefined;
  const candidates = accountCfg && typeof accountCfg === "object"
    ? (isDefault && telegram && typeof telegram === "object" ? [accountCfg, telegram] : [accountCfg])
    : (telegram && typeof telegram === "object" ? [telegram] : []);

  for (const entry of candidates) {
    const token = resolveBotTokenValue(entry.botToken, env);
    if (token) return token;
    if (typeof entry.tokenFile === "string" && entry.tokenFile.trim()) {
      try {
        const fileToken = fs.readFileSync(entry.tokenFile.trim(), "utf8").trim();
        if (fileToken) return fileToken;
      } catch {
        return "";
      }
    }
  }

  if (isDefault && typeof env?.TELEGRAM_BOT_TOKEN === "string") {
    return env.TELEGRAM_BOT_TOKEN.trim();
  }
  return "";
}

export async function setReaction({ token, chatId, messageId, emoji, timeoutMs = 4000, fetchImpl = fetch }) {
  if (!token) return { ok: false, reason: "no token" };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetchImpl(`${API}/bot${token}/setMessageReaction`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        chat_id: chatId,
        message_id: Number(messageId),
        reaction: [{ type: "emoji", emoji }],
      }),
      signal: controller.signal,
    });
    const body = await response.json().catch(() => ({}));
    return body.ok === true ? { ok: true } : { ok: false, reason: String(body.description ?? response.status).slice(0, 80) };
  } catch (error) {
    return { ok: false, reason: error.name === "AbortError" ? "timeout" : "network" };
  } finally {
    clearTimeout(timer);
  }
}
