import crypto from 'node:crypto';
import { config } from './config.js';
import { store } from './db.js';
import { generateReply } from './policy.js';

const igQueues = new Map(); // senderId -> { timer, lastMessage }

export async function sendInstagramMessage(recipientId, text) {
  const token = config.instagram.pageAccessToken || config.instagram.systemUserToken;
  if (!token) {
    throw new Error('Instagram Page Access Token is not configured.');
  }

  const version = config.instagram.graphApiVersion || 'v21.0';
  const url = `https://graph.facebook.com/${version}/me/messages`;

  const res = await fetch(url, {
    method: 'POST',
    headers: {
      'Authorization': `Bearer ${token}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      recipient: { id: recipientId },
      message: { text },
    }),
  });

  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Instagram Graph API error (${res.status}): ${errorText}`);
  }

  return await res.json();
}

export function handleInstagramVerify(req, res) {
  const mode = req.query['hub.mode'];
  const token = req.query['hub.verify_token'];
  const challenge = req.query['hub.challenge'];

  if (mode === 'subscribe' && token === config.instagram.verifyToken) {
    console.log('[instagram] Webhook verification handshake successful!');
    return res.status(200).send(challenge);
  }

  console.warn('[instagram] Webhook verification failed (token mismatch or invalid mode).');
  return res.status(403).send('Forbidden');
}

export async function handleInstagramEvent(req, res) {
  // Respond immediately to Meta
  res.status(200).send('EVENT_RECEIVED');

  const body = req.body;
  if (!body || (body.object !== 'instagram' && body.object !== 'page')) {
    return;
  }

  for (const entry of body.entry || []) {
    for (const event of entry.messaging || []) {
      const message = event.message;
      if (!message || message.is_echo) continue;

      const senderId = event.sender?.id;
      const recipientId = event.recipient?.id;
      const myId = config.instagram.instagramAccountId;
      const myPageId = config.instagram.pageId;

      if (!senderId || senderId === myId || senderId === myPageId) {
        continue;
      }

      const text = message.text || '';
      if (!text && !message.attachments) continue;

      const messageId = message.mid || `ig_${Date.now()}`;
      const timestamp = Math.floor(event.timestamp / 1000) || Math.floor(Date.now() / 1000);
      const chatId = `ig_${senderId}`;

      // Save incoming message in store
      store.saveMessage({
        messageId,
        chatId,
        senderId,
        direction: 'incoming',
        text,
        timestamp,
        replyToId: message.reply_to?.mid || null,
        aiGenerated: 0,
      });

      if (!config.autoReply) {
        console.log(`[instagram] Message from ${senderId}: Auto-reply is disabled.`);
        continue;
      }

      // Debounce and batch rapid messages
      if (igQueues.has(senderId)) {
        clearTimeout(igQueues.get(senderId).timer);
      }

      const timer = setTimeout(async () => {
        igQueues.delete(senderId);
        await handleOfflineInstagramReply({
          senderId,
          chatId,
          lastMessage: { message_id: messageId, text },
        });
      }, config.quietWindowMs);

      igQueues.set(senderId, { timer, lastMessage: { messageId, text } });
    }
  }
}

async function handleOfflineInstagramReply({ senderId, chatId, lastMessage }) {
  try {
    const isOnline = store.isOwnerOnline();
    const history = store.getRecentChatMessages(chatId, 25);
    const contact = store.getContact(senderId);
    const activity = store.getLastKnownActivity();

    console.log(`[instagram] Generating reply for ${senderId} (Owner is ${isOnline ? 'ONLINE' : 'OFFLINE'})...`);

    const result = await generateReply({
      incomingMessage: lastMessage,
      history,
      contact,
      activity,
      isOnline,
      platform: 'instagram',
    });

    if (!result.should_reply || !result.reply) {
      console.log(`[instagram] Policy determined no reply is needed for ${senderId}.`);
      return;
    }

    // Send reply via Meta Graph API
    const sendResult = await sendInstagramMessage(senderId, result.reply);
    console.log(`[instagram] Sent auto-reply to ${senderId}: "${result.reply}"`);

    const sentMid = sendResult?.message_id || `ig_ai_${Date.now()}`;
    const now = Date.now() / 1000;

    store.saveMessage({
      messageId: sentMid,
      chatId,
      senderId: 'me',
      direction: 'outgoing',
      text: result.reply,
      timestamp: now,
      replyToId: null,
      aiGenerated: 1,
    });

    if (result.needs_owner) {
      store.saveAlert({
        alertId: `alert_ig_${Date.now()}`,
        chatId,
        messageId: lastMessage.message_id,
        reason: result.owner_alert_reason || 'Urgent Instagram DM received.',
        score: 1,
      });
      console.log(`[instagram] Urgent alert queued for desktop sync: "${result.owner_alert_reason}"`);
    }
  } catch (err) {
    console.error(`[instagram] Error handling reply for ${senderId}:`, err.message);
  }
}
