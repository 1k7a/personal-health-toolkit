#!/usr/bin/env node
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const { chromium, devices } = require("playwright");

const AUTH_ORIGIN = "https://oauth-login.cloud.huawei.com";
const AUTH_PATH = "/oauth2/v3/authorize";
const TOKEN_HOST = "https://healthsession.things.dbankcloud.cn";
const APP_ID = "10414141";
const APP_VERSION = "and_health_17.0.10.300";
const SCOPES = [
  "openid",
  "https://www.huawei.com/auth/account/base.profile",
  "https://www.huawei.com/healthkit/sleep.both",
  "https://www.huawei.com/healthkit/activityrecord.both",
  "https://www.huawei.com/healthkit/activity.both",
].join(" ");

function parseArgs(argv) {
  const result = {
    out: path.join(process.cwd(), ".secrets", "huawei-health", "session.json"),
    timeoutMs: 15 * 60 * 1000,
    autoConsent: true,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--out") result.out = argv[++i];
    else if (arg === "--timeout-ms") result.timeoutMs = Number(argv[++i]);
    else if (arg === "--no-auto-consent") result.autoConsent = false;
    else if (arg === "--help") {
      console.log("Usage: node login_huawei.js [--out PATH] [--timeout-ms N] [--no-auto-consent]");
      process.exit(0);
    } else {
      throw new Error(`Unknown argument: ${arg}`);
    }
  }
  return result;
}

function log(value) {
  process.stderr.write(`${JSON.stringify(value)}\n`);
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function buildAuthorizeUrl() {
  const random = crypto.randomBytes(64).toString("hex");
  const state = random.slice(0, 48);
  const params = new URLSearchParams({
    access_type: "offline",
    response_type: "code",
    client_id: APP_ID,
    ui_locales: "zh-cn",
    redirect_uri: "hms://redirect_url",
    state,
    nonce: random.slice(48, 96),
    uuid: random.slice(96),
    display: "touch",
    include_granted_scopes: "true",
    countryCode: "CN",
    cVersion: "HwID_6.12.0.303",
    scope: SCOPES,
  });
  return { url: `${AUTH_ORIGIN}${AUTH_PATH}?${params}`, state };
}

function extractCallback(text) {
  if (!text) return null;
  const match = String(text).match(/hms:\/\/redirect_url\?[^'"\s<>]+/i);
  if (!match) return null;
  try {
    return new URL(match[0].replaceAll("&amp;", "&"));
  } catch {
    return null;
  }
}

function redact(value) {
  return String(value || "")
    .replace(/\b1\d{10}\b/g, "[手机号]")
    .replace(/\b\d{6}\b/g, "[验证码]")
    .replace(/[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}/gi, "[邮箱]")
    .slice(-600);
}

async function tapElement(locator) {
  try {
    await locator.tap({ timeout: 3000 });
    return "tap";
  } catch {
    const box = await locator.boundingBox();
    if (!box) return null;
    return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
  }
}

async function tapLocator(page, locator) {
  const result = await tapElement(locator);
  if (result && typeof result === "object") {
    await page.touchscreen.tap(result.x, result.y);
    return "touchscreen";
  }
  return result;
}

async function postJson(url, body, extraHeaders = {}) {
  const response = await fetch(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-ts": String(Date.now()),
      "x-version": APP_VERSION,
      ...extraHeaders,
    },
    body: JSON.stringify(body),
  });
  const text = await response.text();
  let value;
  try {
    value = JSON.parse(text);
  } catch {
    throw new Error(`Token endpoint returned non-JSON HTTP ${response.status}`);
  }
  if (!response.ok) throw new Error(`Token endpoint HTTP ${response.status}`);
  if (!value || value.resultCode !== 0) {
    throw new Error(`Huawei resultCode=${value?.resultCode ?? "missing"}`);
  }
  return value;
}

function secureSessionFile(file) {
  fs.chmodSync(file, 0o600);
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const outPath = path.resolve(args.out);
  fs.mkdirSync(path.dirname(outPath), { recursive: true, mode: 0o700 });

  const { url, state: oauthState } = buildAuthorizeUrl();
  const browser = await chromium.launch({
    headless: false,
    channel: "chrome",
  });
  const context = await browser.newContext({
    ...devices["Pixel 7"],
    locale: "zh-CN",
    timezoneId: "Asia/Shanghai",
  });
  const page = await context.newPage();
  const state = { code: null, error: null };

  const captureUrl = (candidate) => {
    if (state.code) return;
    const callback = extractCallback(candidate);
    if (!callback) return;
    if (callback.searchParams.get("state") !== oauthState) {
      state.error = "OAuth state mismatch";
      return;
    }
    const code = callback.searchParams.get("code");
    if (code) state.code = code;
    const error = callback.searchParams.get("error");
    if (error) state.error = `OAuth error: ${error}`;
  };

  page.on("console", (message) => captureUrl(message.text()));
  page.on("request", (request) => captureUrl(request.url()));
  page.on("response", async (response) => {
    captureUrl(response.url());
    try {
      captureUrl((await response.allHeaders()).location);
      if (response.url().includes("/oauth2/ajax/login")) {
        const body = await response.json();
        if (String(body?.isSuccess) === "true" && typeof body.code === "string") {
          captureUrl(body.code);
          if (!state.code && body.code.length >= 16 && !/\s/.test(body.code)) state.code = body.code;
        }
      }
    } catch {
      // Unrelated response or body already consumed.
    }
  });

  await page.goto(url, { waitUntil: "domcontentloaded" }).catch(() => {});
  log({
    phase: "login",
    message: "请在这个 Chrome 窗口完成华为账号登录和短信验证；不要关闭窗口。",
  });

  const startedAt = Date.now();
  let lastStatusAt = 0;
  let lastActionAt = 0;
  while (!state.code && !state.error && Date.now() - startedAt < args.timeoutMs) {
    await sleep(750);
    if (page.isClosed()) break;

    if (Date.now() - lastStatusAt > 5000) {
      lastStatusAt = Date.now();
      const current = (() => {
        try {
          return new URL(page.url());
        } catch {
          return null;
        }
      })();
      const body = await page.locator("body").innerText({ timeout: 1000 }).catch(() => "");
      log({
        phase: "status",
        origin: current ? current.origin : null,
        path: current ? current.pathname : null,
        page: redact(body),
      });
    }

    if (!args.autoConsent || Date.now() - lastActionAt < 2000) continue;

    const noTrust = page.getByRole("button", { name: /^(不信任|Don't trust|Do not trust)$/i }).last();
    if (await noTrust.isVisible().catch(() => false)) {
      const result = await tapLocator(page, noTrust);
      if (result) {
        lastActionAt = Date.now();
        log({ phase: "consent", action: "decline-browser-trust", method: result });
        continue;
      }
    }

    const consent = page
      .getByRole("button", { name: /^(允许|同意|Allow|Agree)(并继续| and continue)?$/i })
      .last();
    if (await consent.isVisible().catch(() => false)) {
      const label = await consent.innerText().catch(() => "");
      const result = await tapLocator(page, consent);
      if (result) {
        lastActionAt = Date.now();
        log({ phase: "consent", action: "tap-allow", button: label.trim(), method: result });
      }
    }
  }

  if (!state.code) {
    log({
      phase: "failed",
      error: state.error || (page.isClosed() ? "browser closed" : "authorization timeout"),
    });
    await browser.close().catch(() => {});
    process.exit(2);
  }

  log({ phase: "authorization_code_captured" });
  const exchanged = await postJson(`${TOKEN_HOST}/commonAbility/userAccessToken/obtain`, {
    authorizationCode: state.code,
    appId: APP_ID,
  });
  state.code = null;

  if (!exchanged.accessToken || !exchanged.refreshToken || !exchanged.uid || !exchanged.accessTokenExpireTime) {
    throw new Error("Token exchange returned an incomplete session");
  }

  const session = {
    uid: String(exchanged.uid),
    accessToken: exchanged.accessToken,
    refreshToken: exchanged.refreshToken,
    accessTokenExpireTime: exchanged.accessTokenExpireTime,
    timeStamp: exchanged.timeStamp,
    siteId: exchanged.siteId,
    nationalCode: exchanged.nationalCode,
    srvNationalCode: exchanged.srvNationalCode,
    appId: APP_ID,
    appVersion: APP_VERSION,
  };

  fs.writeFileSync(outPath, `${JSON.stringify(session, null, 2)}\n`, { mode: 0o600 });
  secureSessionFile(outPath);
  await browser.close();

  log({
    phase: "success",
    sessionFile: outPath,
    hasAccessToken: true,
    hasRefreshToken: true,
    accessExpiresAt: Number(session.accessTokenExpireTime),
    passwordStored: false,
  });
}

main().catch((error) => {
  log({ phase: "error", message: redact(error?.message || String(error)) });
  process.exit(1);
});
