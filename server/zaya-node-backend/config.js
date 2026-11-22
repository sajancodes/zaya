import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import dotenv from 'dotenv';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// Load .env if present
dotenv.config({ path: path.join(__dirname, '.env') });

function loadLocalZayaConfig() {
  const candidatePaths = [
    path.join(__dirname, '..', '..', 'config', 'api_keys.json'),
    path.join(process.env.LOCALAPPDATA || '', 'Zaya', 'config', 'api_keys.json'),
    path.join(process.env.HOME || '', '.config', 'zaya', 'api_keys.json'),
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

const localZaya = loadLocalZayaConfig();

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
  serverAuthToken: process.env.SERVER_AUTH_TOKEN || 'zaya-secret-token-change-me',
  offlineTimeoutSeconds: parseInt(process.env.OFFLINE_TIMEOUT_SECONDS || '120', 10),
  sessionDir: process.env.SESSION_DIR || path.join(__dirname, 'session'),
  dbPath: process.env.DB_PATH || path.join(__dirname, 'data', 'zaya_server.db'),
  quietWindowMs: parseInt(process.env.QUIET_WINDOW_MS || '2500', 10),
  autoReply: (process.env.AUTO_REPLY || 'true').toLowerCase() === 'true',
  ownerName: process.env.OWNER_NAME || localZaya.assistant_name ? 'Sajan Rai' : 'Sajan Rai',
};
