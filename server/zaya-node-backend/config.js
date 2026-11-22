import path from 'node:path';
import { fileURLToPath } from 'node:url';
import dotenv from 'dotenv';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// Load .env if present
dotenv.config({ path: path.join(__dirname, '.env') });

export const config = {
  port: parseInt(process.env.PORT || '3456', 10),
  geminiApiKey: process.env.GEMINI_API_KEY || '',
  geminiModel: process.env.GEMINI_MODEL || 'gemini-2.5-flash',
  serverAuthToken: process.env.SERVER_AUTH_TOKEN || 'zaya-secret-token-change-me',
  offlineTimeoutSeconds: parseInt(process.env.OFFLINE_TIMEOUT_SECONDS || '120', 10),
  sessionDir: process.env.SESSION_DIR || path.join(__dirname, 'session'),
  dbPath: process.env.DB_PATH || path.join(__dirname, 'data', 'zaya_server.db'),
  quietWindowMs: parseInt(process.env.QUIET_WINDOW_MS || '2500', 10),
  autoReply: (process.env.AUTO_REPLY || 'true').toLowerCase() === 'true',
  ownerName: process.env.OWNER_NAME || 'Sajan Rai',
};
