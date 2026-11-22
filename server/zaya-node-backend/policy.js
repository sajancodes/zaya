import { generateContent } from './gemini.js';
import { config } from './config.js';

const GREETING_REGEX = /^(hi+|hello+|hey+|hlo+|namaste+|namaskar+|oi+|yo+|hola+|zaya|k\s*xa|ke\s*xa|k\s*cha|ke\s*cha|sanchai\s*xau|sanchai\s*chau|who\s*is\s*this|who\s*are\s*you|subha\s*bihani|good\s*morning|good\s*afternoon|good\s*evening)[!?.\s]*$/i;

export function fastGreetingReflex(text, contactProfile = null, activity = [], isOnline = false) {
  if (!text || !GREETING_REGEX.test(text.trim())) {
    return null;
  }

  const contact = contactProfile || {};
  const kinship = (contact.kinship || '').trim().toLowerCase();

  let replyBody = '';
  if (kinship === 'didi') {
    if (isOnline) {
      replyBody = `Namaste Didi! Sajan ahile online xan. Hajur lai kasto xa? K kaam thiyo ma bhani rakhum?`;
    } else {
      replyBody = "Namaste Didi! Sajan ahile offline hunuhunxa. Hajur lai kasto xa? K kaam thiyo ma bhani rakhum?";
    }
  } else if (kinship === 'dada') {
    if (isOnline) {
      replyBody = "Namaste Dada! Sajan ahile computer ma xan. Kasto xa? K kaam thiyo bhannu na, ma bhani dinxu.";
    } else {
      replyBody = "Namaste Dada! Sajan ahile offline xan. Kasto xa? K kaam thiyo bhannu na, ma bhani dinxu.";
    }
  } else {
    if (isOnline) {
      let act = '';
      if (activity && activity.length > 0 && activity[0]?.summary) {
        act = ` (currently ${activity[0].summary.toLowerCase()})`;
      }
      replyBody = `Hello! Zaya here, ${config.ownerName}'s AI assistant. ${config.ownerName} is online right now${act}. Feel free to leave a note or chat with me!`;
    } else {
      replyBody = `Hello! Zaya here, ${config.ownerName}'s AI assistant. ${config.ownerName} is currently offline right now, but I'm keeping an eye on his messages. Feel free to leave a note or chat with me!`;
    }
  }

  return {
    reply: replyBody,
    needs_owner: false,
    should_reply: true,
    reply_to_id: null,
    fast_reflex: true,
    owner_alert_reason: '',
  };
}

export function canReplyToConversation(history = []) {
  if (!history || history.length === 0) return true;
  const last = history[history.length - 1];
  // CRITICAL TURN RULE: Never reply if the most recent message was sent by owner or Zaya
  if (last.direction === 'outgoing') {
    return false;
  }
  return true;
}

export async function generateReply({
  incomingMessage,
  history = [],
  contact = null,
  activity = [],
  isOnline = false,
  platform = 'whatsapp',
}) {
  if (!incomingMessage || !incomingMessage.text || !incomingMessage.text.trim()) {
    return { reply: '', needs_owner: false, should_reply: false, owner_alert_reason: '' };
  }

  // Turn rule check
  if (!canReplyToConversation(history)) {
    console.log(`[policy] [${platform}] Last message in history was outgoing. Turn rule suppresses reply.`);
    return { reply: '', needs_owner: false, should_reply: false, owner_alert_reason: '' };
  }

  // Check fast greeting reflex if no prior conversation or short single turn
  if (history.length <= 1) {
    const reflex = fastGreetingReflex(incomingMessage.text, contact, activity, isOnline);
    if (reflex) {
      return reflex;
    }
  }

  // Format chronological conversation history
  const formattedHistory = [];
  const recentHistory = history.slice(-40);
  for (const msg of recentHistory) {
    formattedHistory.push({
      message_id: msg.message_id,
      direction: msg.direction,
      text: (msg.text || '').slice(0, 1500),
      reply_to_id: msg.reply_to_id || null,
      pending_reply: msg.message_id === incomingMessage.message_id,
    });
  }

  const promptData = {
    incoming: (incomingMessage.text || '').slice(0, 2000),
    owner_online: Boolean(isOnline),
    platform,
    shared_current_activity: activity,
    contact: {
      name: contact?.display_name || '',
      kinship: contact?.kinship || '',
      relationship: contact?.relationship || '',
      emotional_tone: contact?.emotional_tone || '',
      notes: contact?.notes || '',
    },
    conversation: formattedHistory,
  };

  const aiResult = await generateContent({
    prompt: JSON.stringify(promptData, null, 2),
    timeoutMs: 20000,
  });

  if (aiResult && typeof aiResult.reply === 'string' && aiResult.reply.trim()) {
    return {
      reply: aiResult.reply.trim(),
      needs_owner: Boolean(aiResult.needs_owner),
      should_reply: aiResult.should_reply !== false,
      reply_to_id: aiResult.reply_to_id || null,
      owner_alert_reason: aiResult.owner_alert_reason || '',
    };
  }

  // Safe dynamic fallback if AI timed out
  const statusNote = isOnline
    ? `${config.ownerName} is currently online at his computer`
    : `${config.ownerName} is currently offline`;

  return {
    reply: `Hello! Zaya here, ${config.ownerName}'s AI assistant. ${statusNote}, but I've noted down your message for him!`,
    needs_owner: true,
    should_reply: true,
    reply_to_id: null,
    owner_alert_reason: 'Fallback reply generated after AI timeout.',
  };
}
