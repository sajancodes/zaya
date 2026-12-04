import crypto from 'node:crypto';
import { config } from './config.js';
import { store } from './db.js';
import { generateReply } from './policy.js';

const igQueues = new Map(); // senderId -> { timer, lastMessage }

// Pass-along / urgent language, mirroring the desktop importance classifier's
// 85+ voice threshold. Ordinary owner-review alerts stay below it.
const URGENT_PATTERN = /urgent|emergency|asap|right away|immediately|call me|tell sajan|let sajan know|pass\s+(it\s+|this\s+|the\s+message\s+)?(along|on)|बोला|फोन|सम्पर्क/i;

function hasValidWebhookSignature(req) {
  const secret = config.instagram.appSecret;
  const signature = req.headers['x-hub-signature-256'];
  if (!secret || typeof signature !== 'string' || !signature.startsWith('sha256=')) {
    return false;
  }
  const rawBody = Buffer.isBuffer(req.rawBody) ? req.rawBody : Buffer.alloc(0);
  const expected = `sha256=${crypto.createHmac('sha256', secret).update(rawBody).digest('hex')}`;
  const providedBuf = Buffer.from(signature, 'utf-8');
  const expectedBuf = Buffer.from(expected, 'utf-8');
  return providedBuf.length === expectedBuf.length && crypto.timingSafeEqual(providedBuf, expectedBuf);
}

function isAllowedInstagramSender(senderId) {
  const allowed = config.instagram.allowedSenders || [];
  if (allowed.length === 0) return true; // no contact policy configured
  return allowed.includes(String(senderId));
}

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

  const expected = config.instagram.verifyToken;
  if (mode === 'subscribe' && typeof challenge === 'string' && challenge
      && expected && expected !== 'zaya_ig_webhook_verify_token' && token === expected) {
    console.log('[instagram] Webhook verification handshake successful!');
    return res.status(200).send(challenge);
  }

  console.warn('[instagram] Webhook verification failed (token mismatch or invalid mode).');
  return res.status(403).send('Forbidden');
}

export async function handleInstagramEvent(req, res) {
  // Verify Meta's HMAC over the raw body before dispatching anything.
  if (!hasValidWebhookSignature(req)) {
    console.warn('[instagram] Rejected webhook event: missing/invalid X-Hub-Signature-256 or unset app secret.');
    return res.status(403).send('Forbidden');
  }

  // Respond immediately to Meta
  res.status(200).send('EVENT_RECEIVED');

  const body = req.body;
  if (!body || (body.object !== 'instagram' && body.object !== 'page')) {
    return;
  }

  for (const entry of body.entry || []) {
    for (const event of entry.messaging || []) {
      const message = event.message;
      if (!message?.mid) continue;

      const senderId = event.sender?.id;
      const recipientId = event.recipient?.id;
      const myId = config.instagram.instagramAccountId;
      const myPageId = config.instagram.pageId;

      const outgoing = Boolean(message.is_echo || senderId === myId || senderId === myPageId);
      const peerId = outgoing ? recipientId : senderId;
      if (!peerId) continue;

      const text = message.text || '';
      if (!text && !message.attachments) continue;

      const messageId = message.mid;
      const timestamp = Math.floor(event.timestamp / 1000) || Math.floor(Date.now() / 1000);
      const chatId = `ig_${peerId}`;

      // Save incoming message in store
      const changed = store.saveMessage({
        messageId,
        chatId,
        senderId,
        direction: outgoing ? 'outgoing' : 'incoming',
        text,
        timestamp,
        replyToId: message.reply_to?.mid || null,
        aiGenerated: 0,
      });
      if (!changed) continue;
      if (outgoing) {
        if (store.getRecentChatMessages(chatId, 1)[0]?.message_id === messageId) {
          clearTimeout(igQueues.get(peerId)?.timer);
          igQueues.delete(peerId);
        }
        continue;
      }

      // An unverified sender can never reach this point (HMAC is checked above),
      // and a configured contact policy further restricts who gets a reply.
      if (!isAllowedInstagramSender(senderId)) {
        console.log(`[instagram] Sender ${senderId} is outside the allowed-contacts policy; message stored, no reply.`);
        continue;
      }

      if (!config.autoReply) {
        console.log(`[instagram] Message from ${senderId}: Auto-reply is disabled.`);
        continue;
      }

      if (!store.canReplyOffline(chatId, messageId)) continue;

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

const PASS_ALONG_OR_URGENT_RE = /\b(?:urgent|emergency|asap|right now|immediately|call me|tell (?:him|her|sajan) (?:to )?call|ask (?:him|her|sajan) (?:to )?call|call (?:me|back) when (?:he's|he is|free)|free bhayesi call garna|sajan lai (?:phone|call) garna|usko bolna mujhe call kare|turunta|ahile nai)\b/i;

async function handleOfflineInstagramReply({ senderId, chatId, lastMessage }) {
  try {
    if (!store.canReplyOffline(chatId, lastMessage.message_id)) return;
    const history = store.getRecentChatMessages(chatId, 25);
    const contact = store.getContact(senderId);
    const activity = store.getLastKnownActivity();

    // Persist pass-along / urgent alerts deterministically BEFORE AI reply generation
    if (PASS_ALONG_OR_URGENT_RE.test(lastMessage.text || '')) {
      store.saveAlert({
        alertId: `ig-alert:${lastMessage.message_id}`,
        chatId,
        messageId: lastMessage.message_id,
        reason: 'Explicit call-back or urgent pass-along request.',
        score: 92,
      });
    }

    const result = await generateReply({
      incomingMessage: lastMessage,
      history,
      contact,
      activity,
      isOnline: false,
      platform: 'instagram',
    });

    if (result.needs_owner) {
      store.saveAlert({
        alertId: `ig-alert:${lastMessage.message_id}`,
        chatId,
        messageId: lastMessage.message_id,
        reason: result.owner_alert_reason || 'Urgent Instagram DM received.',
        score: alertScoreFor(result, lastMessage.text),
      });
    }
    if (!result.should_reply || !result.reply) {
      console.log(`[instagram] Policy determined no reply is needed for ${senderId}.`);
      return;
    }

    if (!store.canReplyOffline(chatId, lastMessage.message_id)) return;
    const sendResult = await sendInstagramMessage(senderId, result.reply);

    const sentMid = sendResult?.message_id;
    if (!sentMid) {
      console.warn('[instagram] Reply submission has no provider message ID.');
      return;
    }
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

  } catch (err) {
    console.error(`[instagram] Error handling reply for ${senderId}:`, err.message);
  }
}
