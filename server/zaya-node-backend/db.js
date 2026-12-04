import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { config } from './config.js';

class ServerStore {
  constructor(dbPath = config.dbPath) {
    const dir = path.dirname(dbPath);
    if (!fs.existsSync(dir)) {
      fs.mkdirSync(dir, { recursive: true });
    }

    this.db = new DatabaseSync(dbPath);
    this._initSchema();
  }

  _initSchema() {
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS presence (
        device_id TEXT PRIMARY KEY,
        status TEXT DEFAULT 'online',
        last_seen_at REAL,
        activity_json TEXT DEFAULT '[]'
      );

      CREATE TABLE IF NOT EXISTS contacts (
        contact_id TEXT PRIMARY KEY,
        display_name TEXT DEFAULT '',
        kinship TEXT DEFAULT '',
        relationship TEXT DEFAULT '',
        emotional_tone TEXT DEFAULT '',
        notes TEXT DEFAULT '',
        last_seen_at REAL
      );

      CREATE TABLE IF NOT EXISTS chats (
        chat_id TEXT PRIMARY KEY,
        title TEXT DEFAULT '',
        mode TEXT DEFAULT 'auto',
        last_message_at REAL,
        unread_count INTEGER DEFAULT 0
      );

      CREATE TABLE IF NOT EXISTS messages (
        message_id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL,
        sender_id TEXT,
        direction TEXT,
        text TEXT,
        timestamp REAL,
        reply_to_id TEXT,
        ai_generated INTEGER DEFAULT 0,
        synced_to_desktop INTEGER DEFAULT 0
      );

      CREATE INDEX IF NOT EXISTS idx_msg_chat_time ON messages(chat_id, timestamp);
      CREATE INDEX IF NOT EXISTS idx_msg_sync ON messages(synced_to_desktop);

      CREATE TABLE IF NOT EXISTS alerts (
        alert_id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL,
        message_id TEXT,
        reason TEXT,
        score INTEGER DEFAULT 1,
        created_at REAL,
        acknowledged INTEGER DEFAULT 0
      );
    `);
  }

  recordHeartbeat(deviceId = 'desktop_main', activity = [], status = 'online') {
    const now = Date.now() / 1000;
    const stmt = this.db.prepare(`
      INSERT INTO presence (device_id, status, last_seen_at, activity_json)
      VALUES (?, ?, ?, ?)
      ON CONFLICT(device_id) DO UPDATE SET
        status = excluded.status,
        last_seen_at = excluded.last_seen_at,
        activity_json = excluded.activity_json
    `);
    stmt.run(deviceId, status, now, JSON.stringify(activity || []));
  }

  isOwnerOnline(deviceId = 'desktop_main') {
    const stmt = this.db.prepare(`
      SELECT status, last_seen_at FROM presence WHERE device_id = ?
    `);
    const row = stmt.get(deviceId);
    if (!row) return false;
    if (row.status === 'offline' || row.status === 'away') return false;

    const elapsed = (Date.now() / 1000) - Number(row.last_seen_at || 0);
    return elapsed <= config.offlineTimeoutSeconds;
  }

  getLastKnownActivity(deviceId = 'desktop_main') {
    const stmt = this.db.prepare(`
      SELECT activity_json FROM presence WHERE device_id = ?
    `);
    const row = stmt.get(deviceId);
    if (!row || !row.activity_json) return [];
    try {
      return JSON.parse(row.activity_json);
    } catch {
      return [];
    }
  }

  saveMessage({ messageId, chatId, senderId, direction, text, timestamp, replyToId = null, aiGenerated = 0 }) {
    const ts = timestamp || (Date.now() / 1000);
    const stmt = this.db.prepare(`
      INSERT INTO messages (message_id, chat_id, sender_id, direction, text, timestamp, reply_to_id, ai_generated, synced_to_desktop)
      VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
      ON CONFLICT(message_id) DO UPDATE SET
        text = excluded.text,
        ai_generated = MAX(messages.ai_generated, excluded.ai_generated),
        synced_to_desktop = 0
      WHERE messages.chat_id = excluded.chat_id AND messages.direction = excluded.direction
        AND (messages.text IS NOT excluded.text OR messages.ai_generated < excluded.ai_generated)
    `);
    const { changes } = stmt.run(messageId, chatId, senderId, direction, text, ts, replyToId, aiGenerated ? 1 : 0);
    if (changes === 0) return false;

    const chatStmt = this.db.prepare(`
      INSERT INTO chats (chat_id, last_message_at)
      VALUES (?, ?)
      ON CONFLICT(chat_id) DO UPDATE SET
        last_message_at = MAX(chats.last_message_at, excluded.last_message_at)
    `);
    chatStmt.run(chatId, ts);
    return true;
  }

  canReplyOffline(chatId, messageId) {
    if (this.isOwnerOnline()) return false;
    const latest = this.getRecentChatMessages(chatId, 1)[0];
    return latest?.direction === 'incoming' && latest.message_id === messageId;
  }

  getRecentChatMessages(chatId, limit = 50) {
    const stmt = this.db.prepare(`
      SELECT message_id, chat_id, sender_id, direction, text, timestamp, reply_to_id, ai_generated
      FROM messages
      WHERE chat_id = ?
      ORDER BY timestamp DESC, rowid DESC
      LIMIT ?
    `);
    const rows = stmt.all(chatId, limit);
    return rows.reverse();
  }

  saveAlert({ alertId, chatId, messageId, reason, score = 1 }) {
    const now = Date.now() / 1000;
    const stmt = this.db.prepare(`
      INSERT INTO alerts (alert_id, chat_id, message_id, reason, score, created_at, acknowledged)
      VALUES (?, ?, ?, ?, ?, ?, 0)
      ON CONFLICT(alert_id) DO NOTHING
    `);
    stmt.run(alertId, chatId, messageId, reason, score, now);
  }

  getUnsyncedMessages(limit = 100) {
    const stmt = this.db.prepare(`
      SELECT message_id, chat_id, sender_id, direction, text, timestamp, reply_to_id, ai_generated
      FROM messages
      WHERE synced_to_desktop = 0
      ORDER BY timestamp ASC
      LIMIT ?
    `);
    return stmt.all(limit);
  }

  markMessagesSynced(messageIds = []) {
    if (!messageIds || messageIds.length === 0) return;
    const stmt = this.db.prepare(`
      UPDATE messages SET synced_to_desktop = 1 WHERE message_id = ?
    `);
    for (const id of messageIds) {
      stmt.run(id);
    }
  }

  getUnacknowledgedAlerts(limit = 50) {
    const stmt = this.db.prepare(`
      SELECT alert_id, chat_id, message_id, reason, score, created_at
      FROM alerts
      WHERE acknowledged = 0
      ORDER BY created_at ASC
      LIMIT ?
    `);
    return stmt.all(limit);
  }

  acknowledgeAlerts(alertIds = []) {
    if (!alertIds || alertIds.length === 0) return;
    const stmt = this.db.prepare(`
      UPDATE alerts SET acknowledged = 1 WHERE alert_id = ?
    `);
    for (const id of alertIds) {
      stmt.run(id);
    }
  }

  upsertContact({ contactId, displayName = '', kinship = '', relationship = '', emotionalTone = '', notes = '' }) {
    const now = Date.now() / 1000;
    const stmt = this.db.prepare(`
      INSERT INTO contacts (contact_id, display_name, kinship, relationship, emotional_tone, notes, last_seen_at)
      VALUES (?, ?, ?, ?, ?, ?, ?)
      ON CONFLICT(contact_id) DO UPDATE SET
        display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE contacts.display_name END,
        kinship = CASE WHEN excluded.kinship != '' THEN excluded.kinship ELSE contacts.kinship END,
        relationship = CASE WHEN excluded.relationship != '' THEN excluded.relationship ELSE contacts.relationship END,
        emotional_tone = CASE WHEN excluded.emotional_tone != '' THEN excluded.emotional_tone ELSE contacts.emotional_tone END,
        notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE contacts.notes END,
        last_seen_at = excluded.last_seen_at
    `);
    stmt.run(contactId, displayName, kinship, relationship, emotionalTone, notes, now);
  }

  getContact(contactId) {
    const stmt = this.db.prepare(`
      SELECT contact_id, display_name, kinship, relationship, emotional_tone, notes
      FROM contacts WHERE contact_id = ?
    `);
    return stmt.get(contactId) || null;
  }

  close() {
    this.db.close();
  }
}

export const store = new ServerStore();
export default store;
