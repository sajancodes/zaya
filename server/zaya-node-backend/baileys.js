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
        setTimeout(() => initWhatsApp(), 5000);
      } else {
        console.error('[baileys] Device logged out. Please delete the session directory and restart to scan QR code again.');
      }
    } else if (connection === 'open') {
      currentQr = null;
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
      const timestamp = Number(msg.messageTimestamp || Math.floor(Date.now() / 1000));
      const replyToId = msg.message.extendedTextMessage?.contextInfo?.stanzaId || null;

      // Save message to store
      store.saveMessage({
        messageId,
        chatId,
        senderId,
        direction: fromMe ? 'outgoing' : 'incoming',
        text,
        timestamp,
        replyToId,
        aiGenerated: 0,
      });

      // Update contact name if provided
      if (!fromMe && msg.pushName) {
        store.upsertContact({
          contactId: senderId,
          displayName: msg.pushName,
        });
      }

      // If sent by owner, cancel any pending auto-reply
      if (fromMe) {
        if (chatQueues.has(chatId)) {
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
    // Re-check owner presence
    if (store.isOwnerOnline()) {
      console.log(`[baileys] Owner came online before reply fired for ${chatId}. Cancelling reply.`);
      return;
    }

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

    if (!result.should_reply || !result.reply) {
      console.log(`[baileys] Policy determined no reply is needed for ${chatId}.`);
      return;
    }

    // Natural typing simulation
    try {
      await sock.sendPresenceUpdate('composing', chatId);
      await new Promise((r) => setTimeout(r, 1200));
    } catch {}

    // Send reply
    const outgoingMsg = await sock.sendMessage(chatId, {
      text: result.reply,
    });

    try {
      await sock.sendPresenceUpdate('paused', chatId);
    } catch {}

    const sentId = outgoingMsg?.key?.id || `ai_${Date.now()}`;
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

    console.log(`[baileys] Sent offline auto-reply to ${chatId}: "${result.reply}"`);

    // Flag alert if urgent or needs owner attention
    if (result.needs_owner) {
      store.saveAlert({
        alertId: `alert_${Date.now()}`,
        chatId,
        messageId: lastMessage.message_id,
        reason: result.owner_alert_reason || 'Urgent contact message received while owner offline.',
        score: 1,
      });
      console.log(`[baileys] Urgent alert queued for desktop sync: "${result.owner_alert_reason}"`);
    }
  } catch (err) {
    console.error(`[baileys] Error handling offline auto-reply for ${chatId}:`, err);
  }
}
