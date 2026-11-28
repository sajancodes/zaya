import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import dotenv from 'dotenv';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// Load .env if present
dotenv.config({ path: path.join(__dirname, '.env') });

function loadLocalJson(filename) {
  const candidatePaths = [
    path.join(__dirname, '..', '..', 'config', filename),
    path.join(__dirname, 'config', filename),
    path.join(process.env.LOCALAPPDATA || '', 'Zaya', 'config', filename),
    path.join(process.env.HOME || '', '.config', 'zaya', filename),
  ];
  for (const p of candidatePaths) {
    if (fs.existsSync(p)) {
      try {
        const raw = fs.readFileSync(p, 'utf-8');
        return JSON.parse(raw);
      } catch {}
    }
  }
  return {};
}

const localZaya = loadLocalJson('api_keys.json');
const localIg = loadLocalJson('instagram.json');

// Optional sender policy. Empty means no additional contact allowlist is configured;
// webhook events must still pass HMAC verification regardless.
const igAllowedSendersRaw =
  process.env.INSTAGRAM_ALLOWED_SENDERS ||
  (Array.isArray(localIg.allowed_senders) ? localIg.allowed_senders.join(',') : localIg.allowed_senders || '');
const igAllowedSenders = String(igAllowedSendersRaw)
  .split(',')
  .map((id) => id.trim())
  .filter(Boolean);

const resolvedApiKey =
  process.env.GEMINI_API_KEY ||
  localZaya.gemini_api_key ||
  (Array.isArray(localZaya.gemini_api_keys) ? localZaya.gemini_api_keys[0] : '') ||
  '';

const allApiKeys = Array.from(
  new Set(
    [
      resolvedApiKey,
      ...(Array.isArray(localZaya.gemini_api_keys) ? localZaya.gemini_api_keys : []),
    ].filter(Boolean)
  )
);

export const config = {
  port: parseInt(process.env.PORT || '3456', 10),
  geminiApiKey: resolvedApiKey,
  geminiApiKeys: allApiKeys,
  geminiModel: process.env.GEMINI_MODEL || 'gemini-2.5-flash',
  // No published default: startup refuses to run unless an explicit token is set.
  serverAuthToken: process.env.SERVER_AUTH_TOKEN || '',
  offlineTimeoutSeconds: parseInt(process.env.OFFLINE_TIMEOUT_SECONDS || '120', 10),
  sessionDir: process.env.SESSION_DIR || path.join(__dirname, 'session'),
  dbPath: process.env.DB_PATH || path.join(__dirname, 'data', 'zaya_server.db'),
  quietWindowMs: parseInt(process.env.QUIET_WINDOW_MS || '2500', 10),
  autoReply: (process.env.AUTO_REPLY || 'true').toLowerCase() === 'true',
  ownerName: process.env.OWNER_NAME || (localZaya.assistant_name ? 'Sajan Rai' : 'Sajan Rai'),
  instagram: {
    pageAccessToken:
      process.env.INSTAGRAM_PAGE_ACCESS_TOKEN || localIg.page_access_token || '',
    systemUserToken:
      process.env.INSTAGRAM_SYSTEM_USER_TOKEN || localIg.system_user_token || '',
    verifyToken:
      process.env.INSTAGRAM_VERIFY_TOKEN || localIg.verify_token || 'zaya_ig_webhook_verify_token',
    pageId: process.env.INSTAGRAM_PAGE_ID || localIg.page_id || '1401900686346516',
    instagramAccountId:
      process.env.INSTAGRAM_ACCOUNT_ID || localIg.instagram_account_id || '17841439123967413',
    appSecret: process.env.INSTAGRAM_APP_SECRET || localIg.app_secret || '',
    allowedSenders: igAllowedSenders,
    graphApiVersion:
      process.env.INSTAGRAM_API_VERSION || localIg.graph_api_version || 'v21.0',
    enabled: Boolean(
      process.env.INSTAGRAM_PAGE_ACCESS_TOKEN ||
        localIg.page_access_token ||
        localIg.system_user_token
    ),
  },
};
