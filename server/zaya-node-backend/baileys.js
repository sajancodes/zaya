import path from 'node:path';
import fs from 'node:fs';
import {
  makeWASocket,
  useMultiFileAuthState,
  DisconnectReason,
  fetchLatestBaileysVersion,
  jidNormalizedUser,
} from '@whiskeysockets/baileys';
import pino from 'pino';
import qrcode from 'qrcode-terminal';
import { Boom } from '@hapi/boom';
import { config } from './config.js';
import { store } from './db.js';
import { generateReply } from './policy.js';

let sock = null;
let currentQr = null;
let connectionStatus = 'disconnected';
const chatQueues = new Map(); // chatId -> { timer, lastMessage }

const RECONNECT_BASE_DELAY_MS = 5000;
const RECONNECT_MAX_DELAY_MS = 300000;
const MAX_RECONNECT_ATTEMPTS = 10;
let reconnectAttempts = 0;

// Pass-along / urgent language, mirroring the desktop importance classifier's
// 85+ voice threshold. Ordinary owner-review alerts stay below it.
const URGENT_PATTERN = /urgent|emergency|asap|right away|immediately|call me|tell sajan|let sajan know|pass\s+(it\s+|this\s+|the\s+message\s+)?(along|on)|बोला|फोन|सम्पर्क/i;

function alertScoreFor(result, text = '') {
  const numeric = Number(result?.score);
  if (Number.isFinite(numeric)) {
    return Math.max(0, Math.min(100, Math.round(numeric)));
  }
  const urgency = String(result?.urgency || '').toLowerCase();
  if (urgency === 'urgent') return 85;
  if (urgency === 'important') return 70;
  const reason = String(result?.owner_alert_reason || '');
  if (URGENT_PATTERN.test(`${reason} ${text || ''}`)) return 85;
  return result?.needs_owner ? 70 : 40;
}

function scheduleReconnect() {
  if (reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
    console.error('[baileys] Reconnect attempt limit reached; restart the backend manually after checking the session/network.');
    return;
  }
  const attempt = ++reconnectAttempts;
  const delay = Math.min(RECONNECT_BASE_DELAY_MS * 2 ** (attempt - 1), RECONNECT_MAX_DELAY_MS);
  console.warn(`[baileys] Scheduling reconnect attempt ${attempt}/${MAX_RECONNECT_ATTEMPTS} in ${Math.round(delay / 1000)}s.`);
  setTimeout(() => {
    // Every throw (sync or async) is caught here, so no rejection is left unhandled.
    Promise.resolve()
      .then(() => initWhatsApp())
      .catch((err) => {
        console.error('[baileys] Reconnect attempt failed:', err);
        scheduleReconnect();
      });
  }, delay);
}

export function getStatus() {
  return {
    connectionStatus,
    hasQr: Boolean(currentQr),
    user: sock?.user || null,
    isOwnerOnline: store.isOwnerOnline(),
  };
}

export function getCurrentQr() {
  return currentQr;
}

export async function sendMessage(chatId, text, options = {}) {
  if (!sock) throw new Error('WhatsApp bridge is not initialized.');
  const normalizedChatId = jidNormalizedUser(chatId);
  return await sock.sendMessage(normalizedChatId, { text }, options);
}

function extractMessageText(msg) {
  if (!msg.message) return '';
  return (
    msg.message.conversation ||
    msg.message.extendedTextMessage?.text ||
    msg.message.imageMessage?.caption ||
    msg.message.videoMessage?.caption ||
    ''
  );
}

export async function initWhatsApp() {
  const sessionDir = config.sessionDir;
  if (!fs.existsSync(sessionDir)) {
    fs.mkdirSync(sessionDir, { recursive: true });
  }

  const { state, saveCreds } = await useMultiFileAuthState(sessionDir);
  const { version } = await fetchLatestBaileysVersion().catch(() => ({ version: [2, 3000, 1015901307] }));

  console.log(`[baileys] Starting WhatsApp client with version ${version.join('.')}...`);
  connectionStatus = 'connecting';

  sock = makeWASocket({
    version,
    auth: state,
    logger: pino({ level: 'silent' }),
    printQRInTerminal: false,
    generateHighQualityLinkPreview: false,
    syncFullHistory: false,
  });

  sock.ev.on('creds.update', saveCreds);

  sock.ev.on('connection.update', async (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      currentQr = qr;
      connectionStatus = 'qr_ready';
      console.log('\n======================================================');
      console.log('[baileys] SCAN THIS QR CODE WITH YOUR PHONE (WhatsApp > Linked Devices):');
      console.log('======================================================\n');
      qrcode.generate(qr, { small: true });
      console.log('======================================================\n');
    }

    if (connection === 'close') {
      currentQr = null;
      connectionStatus = 'disconnected';
      const statusCode = lastDisconnect?.error instanceof Boom ? lastDisconnect.error.output?.statusCode : null;
      const shouldReconnect = statusCode !== DisconnectReason.loggedOut;

      console.warn(`[baileys] Connection closed. Reason: ${statusCode || lastDisconnect?.error}. Reconnecting: ${shouldReconnect}`);

      if (shouldReconnect) {
        scheduleReconnect();
      } else {
        console.error('[baileys] Device logged out. Please delete the session directory and restart to scan QR code again.');
      }
    } else if (connection === 'open') {
      currentQr = null;
      reconnectAttempts = 0;
      connectionStatus = 'connected';
      console.log(`[baileys] Connected successfully as ${sock.user?.name || sock.user?.id}!`);
    }
  });

  sock.ev.on('messages.upsert', async ({ messages, type }) => {
    if (type !== 'notify' && type !== 'append') return;

    for (const msg of messages) {
      if (!msg.message) continue;
      const remoteJid = msg.key.remoteJid;
      if (!remoteJid || remoteJid === 'status@broadcast' || remoteJid.endsWith('@broadcast')) {
        continue;
      }

      const chatId = jidNormalizedUser(remoteJid);
      const senderId = jidNormalizedUser(msg.key.participant || remoteJid);
      const fromMe = Boolean(msg.key.fromMe);
      const text = extractMessageText(msg);

      if (!text && !msg.message.imageMessage && !msg.message.audioMessage && !msg.message.documentMessage) {
        continue;
      }

      const messageId = msg.key.id;
      if (!messageId) continue;
      const timestamp = Number(msg.messageTimestamp || Math.floor(Date.now() / 1000));
      const replyToId = msg.message.extendedTextMessage?.contextInfo?.stanzaId || null;

      // Save message to store
      const changed = store.saveMessage({
        messageId,
        chatId,
        senderId,
        direction: fromMe ? 'outgoing' : 'incoming',
        text,
        timestamp,
        replyToId,
        aiGenerated: 0,
      });
      if (!changed) continue;

      // Update contact name if provided
      if (!fromMe && msg.pushName) {
        store.upsertContact({
          contactId: senderId,
          displayName: msg.pushName,
        });
      }

      // If sent by owner, cancel any pending auto-reply
      if (fromMe) {
        if (chatQueues.has(chatId) && store.getRecentChatMessages(chatId, 1)[0]?.message_id === messageId) {
          clearTimeout(chatQueues.get(chatId).timer);
          chatQueues.delete(chatId);
        }
        continue;
      }

      // If owner is currently ONLINE at desktop, let desktop/owner handle it
      if (store.isOwnerOnline()) {
        console.log(`[baileys] Message from ${chatId}: Owner is online at desktop. Zaya remains silent.`);
        continue;
      }

      if (!config.autoReply) {
        console.log(`[baileys] Message from ${chatId}: Auto-reply is disabled in config.`);
        continue;
      }

      if (!store.canReplyOffline(chatId, messageId)) continue;

      // Debounce and batch fast successive messages
      if (chatQueues.has(chatId)) {
        clearTimeout(chatQueues.get(chatId).timer);
      }

      const timer = setTimeout(async () => {
        chatQueues.delete(chatId);
        await handleOfflineAutoReply({ chatId, senderId, lastMessage: { message_id: messageId, text, reply_to_id: replyToId } });
      }, config.quietWindowMs);

      chatQueues.set(chatId, { timer, lastMessage: { messageId, text } });
    }
  });
}

async function handleOfflineAutoReply({ chatId, senderId, lastMessage }) {
  try {
    if (!store.canReplyOffline(chatId, lastMessage.message_id)) return;

    const history = store.getRecentChatMessages(chatId, 30);
    const contact = store.getContact(senderId);
    const activity = store.getLastKnownActivity();

    console.log(`[baileys] Generating offline auto-reply for ${chatId} (${contact?.display_name || senderId})...`);

    const result = await generateReply({
      incomingMessage: lastMessage,
      history,
      contact,
      activity,
    });

    // Flag alert if urgent or needs owner attention
    if (result.needs_owner) {
      store.saveAlert({
        alertId: `wa-alert:${lastMessage.message_id}`,
        chatId,
        messageId: lastMessage.message_id,
        reason: result.owner_alert_reason || 'Urgent contact message received while owner offline.',
        score: alertScoreFor(result, lastMessage.text),
      });
    }
    if (!result.should_reply || !result.reply) {
      console.log(`[baileys] Policy determined no reply is needed for ${chatId}.`);
      return;
    }

    // Natural typing simulation
    try {
      await sock.sendPresenceUpdate('composing', chatId);
      await new Promise((r) => setTimeout(r, 1200));
    } catch {}

    let outgoingMsg;
    try {
      if (!store.canReplyOffline(chatId, lastMessage.message_id)) return;
      outgoingMsg = await sock.sendMessage(chatId, { text: result.reply });
    } finally {
      try {
        await sock.sendPresenceUpdate('paused', chatId);
      } catch {}
    }

    const sentId = outgoingMsg?.key?.id;
    if (!sentId) {
      console.warn('[baileys] Reply submission has no provider message ID.');
      return;
    }
    const now = Date.now() / 1000;

    store.saveMessage({
      messageId: sentId,
      chatId,
      senderId: 'me',
      direction: 'outgoing',
      text: result.reply,
      timestamp: now,
      replyToId: result.reply_to_id || null,
      aiGenerated: 1,
    });


  } catch (err) {
    console.error(`[baileys] Error handling offline auto-reply for ${chatId}:`, err);
  }
}
