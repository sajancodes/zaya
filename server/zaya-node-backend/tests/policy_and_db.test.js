import test from 'node:test';
import assert from 'node:assert/strict';
process.env.DB_PATH = ':memory:';
const { fastGreetingReflex, canReplyToConversation } = await import('../policy.js');
const { store } = await import('../db.js');

test('fastGreetingReflex: handles standard greeting with offline note', () => {
  const reflex = fastGreetingReflex('Hello', null, [{ summary: 'working on code' }]);
  assert.ok(reflex);
  assert.equal(reflex.should_reply, true);
  assert.match(reflex.reply, /Zaya here/);
  assert.match(reflex.reply, /currently offline/);
});

test('fastGreetingReflex: respects kinship for Didi (elder sister)', () => {
  const reflex = fastGreetingReflex('Namaste', { kinship: 'didi' });
  assert.ok(reflex);
  assert.match(reflex.reply, /Namaste Didi/);
  assert.match(reflex.reply, /Sajan ahile offline/);
});

test('fastGreetingReflex: respects kinship for Dada (elder brother)', () => {
  const reflex = fastGreetingReflex('k cha', { kinship: 'dada' });
  assert.ok(reflex);
  assert.match(reflex.reply, /Namaste Dada/);
  assert.match(reflex.reply, /Sajan ahile offline/);
});

test('fastGreetingReflex: returns null for complex substantive questions', () => {
  const reflex = fastGreetingReflex('Can we meet tomorrow at 3pm for coffee?', null);
  assert.equal(reflex, null);
});

test('canReplyToConversation: enforces turn rule against outgoing echoes', () => {
  // 1. Incoming message -> Allowed to reply
  assert.equal(canReplyToConversation([{ direction: 'incoming', text: 'Hi' }]), true);

  // 2. Outgoing message -> CRITICAL TURN RULE: Must NOT reply
  assert.equal(canReplyToConversation([
    { direction: 'incoming', text: 'Hi' },
    { direction: 'outgoing', text: 'Hello! Zaya here' }
  ]), false);
});

test('db: presence tracking correctly reflects online vs offline', () => {
  const testDevice = 'test_device_' + Date.now();

  // Initially device has not checked in
  assert.equal(store.isOwnerOnline(testDevice), false);

  // Record active heartbeat
  store.recordHeartbeat(testDevice, [{ summary: 'testing' }], 'online');
  assert.equal(store.isOwnerOnline(testDevice), true);

  // Explicitly mark away / offline
  store.recordHeartbeat(testDevice, [], 'offline');
  assert.equal(store.isOwnerOnline(testDevice), false);
});

test('db: message storage and offline sync workflow', () => {
  const testChat = 'test_chat_' + Date.now();
  const testMsgId = 'msg_' + Date.now();

  store.saveMessage({
    messageId: testMsgId,
    chatId: testChat,
    senderId: 'contact1',
    direction: 'incoming',
    text: 'Urgent meeting requested',
    timestamp: Date.now() / 1000,
  });

  const history = store.getRecentChatMessages(testChat, 10);
  assert.equal(history.length, 1);
  assert.equal(history[0].text, 'Urgent meeting requested');

  // Verify unsynced messages list
  const unsynced = store.getUnsyncedMessages(100);
  const found = unsynced.find(m => m.message_id === testMsgId);
  assert.ok(found);

  // Mark synced
  store.markMessagesSynced([testMsgId]);
  const unsyncedAfter = store.getUnsyncedMessages(100);
  assert.equal(unsyncedAfter.some(m => m.message_id === testMsgId), false);
});

test('db: alert queueing and acknowledgment', () => {
  const testAlertId = 'alert_' + Date.now();
  store.saveAlert({
    alertId: testAlertId,
    chatId: '12345@s.whatsapp.net',
    messageId: 'msg_alert',
    reason: 'Pass along urgent request to Sajan',
    score: 1,
  });

  const pending = store.getUnacknowledgedAlerts(50);
  assert.ok(pending.some(a => a.alert_id === testAlertId));

  store.acknowledgeAlerts([testAlertId]);
  const pendingAfter = store.getUnacknowledgedAlerts(50);
  assert.equal(pendingAfter.some(a => a.alert_id === testAlertId), false);
});

test('db: replaying an acknowledged message does not queue it for another sync', () => {
  const event = {
    messageId: 'duplicate-sync', chatId: 'duplicate-chat',
    senderId: 'peer', direction: 'incoming', text: 'Original', timestamp: 123,
  };
  assert.equal(store.saveMessage(event), true);
  store.markMessagesSynced([event.messageId]);
  assert.equal(store.saveMessage(event), false);
  assert.ok(!store.getUnsyncedMessages().some(row => row.message_id === event.messageId));
  assert.equal(store.saveMessage({ ...event, text: 'Edited' }), true);
  assert.ok(store.getUnsyncedMessages().some(row => row.message_id === event.messageId && row.text === 'Edited'));
});

test('db: a pending offline reply becomes stale after takeover or a new message', () => {
  store.recordHeartbeat('desktop_main', [], 'offline');
  const event = {
    messageId: 'pending-reply', chatId: 'offline-guard', senderId: 'peer',
    direction: 'incoming', text: 'question', timestamp: 200,
  };
  store.saveMessage(event);
  assert.equal(store.canReplyOffline(event.chatId, event.messageId), true);
  store.recordHeartbeat('desktop_main', [], 'online');
  assert.equal(store.canReplyOffline(event.chatId, event.messageId), false);
  store.recordHeartbeat('desktop_main', [], 'offline');
  store.saveMessage({ ...event, messageId: 'owner-takeover', direction: 'outgoing', timestamp: 201 });
  assert.equal(store.canReplyOffline(event.chatId, event.messageId), false);
  store.saveMessage({ ...event, messageId: 'latest-question', timestamp: 202 });
  assert.equal(store.canReplyOffline(event.chatId, event.messageId), false);
});

test('db: a provider echo can be upgraded to AI attribution after confirmation', () => {
  const event = {
    messageId: 'echo-receipt', chatId: 'echo-chat', senderId: 'me',
    direction: 'outgoing', text: 'reply', timestamp: 203,
  };
  store.saveMessage(event);
  assert.equal(store.saveMessage({ ...event, aiGenerated: 1 }), true);
  assert.equal(store.saveMessage(event), false);
  assert.equal(store.getRecentChatMessages(event.chatId, 1)[0].ai_generated, 1);
});
