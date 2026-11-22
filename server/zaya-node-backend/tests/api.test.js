process.env.NODE_ENV = 'test';
import test from 'node:test';
import assert from 'node:assert/strict';
import { app } from '../server.js';
import { config } from '../config.js';

let testServer = null;
let baseUrl = '';

test.before(async () => {
  await new Promise((resolve) => {
    testServer = app.listen(0, () => {
      const port = testServer.address().port;
      baseUrl = `http://127.0.0.1:${port}`;
      resolve();
    });
  });
});

test.after(async () => {
  if (testServer) {
    await new Promise((resolve) => testServer.close(resolve));
  }
});

test('GET /health returns 200 with status ok', async () => {
  const res = await fetch(`${baseUrl}/health`);
  assert.equal(res.status, 200);
  const data = await res.json();
  assert.equal(data.status, 'ok');
  assert.ok(data.whatsapp);
});

test('POST /api/presence/heartbeat rejects invalid token with 401', async () => {
  const res = await fetch(`${baseUrl}/api/presence/heartbeat`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Authorization': 'Bearer wrong-token',
    },
    body: JSON.stringify({ deviceId: 'desktop_main', status: 'online' }),
  });
  assert.equal(res.status, 401);
});

test('POST /api/presence/heartbeat succeeds with valid auth token', async () => {
  const res = await fetch(`${baseUrl}/api/presence/heartbeat`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Authorization': `Bearer ${config.serverAuthToken}`,
    },
    body: JSON.stringify({
      deviceId: 'desktop_main',
      status: 'online',
      activity: [{ summary: 'Building 24/7 backend' }],
    }),
  });
  assert.equal(res.status, 200);
  const data = await res.json();
  assert.equal(data.success, true);
  assert.equal(data.ownerOnline, true);
});

test('GET /api/sync/offline-messages returns messages and alerts', async () => {
  const res = await fetch(`${baseUrl}/api/sync/offline-messages`, {
    headers: {
      'Authorization': `Bearer ${config.serverAuthToken}`,
    },
  });
  assert.equal(res.status, 200);
  const data = await res.json();
  assert.equal(data.success, true);
  assert.ok(Array.isArray(data.messages));
  assert.ok(Array.isArray(data.alerts));
});

test('POST /api/contacts/sync upserts contact profiles', async () => {
  const res = await fetch(`${baseUrl}/api/contacts/sync`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Authorization': `Bearer ${config.serverAuthToken}`,
    },
    body: JSON.stringify({
      contacts: [
        {
          contactId: '9800000000@s.whatsapp.net',
          displayName: 'Didi',
          kinship: 'didi',
        },
      ],
    }),
  });
  assert.equal(res.status, 200);
  const data = await res.json();
  assert.equal(data.success, true);
  assert.equal(data.count, 1);
});

test('GET /webhook/instagram verifies Meta challenge handshake', async () => {
  const challenge = '1122334455';
  const url = `${baseUrl}/webhook/instagram?hub.mode=subscribe&hub.verify_token=${config.instagram.verifyToken}&hub.challenge=${challenge}`;
  const res = await fetch(url);
  assert.equal(res.status, 200);
  const text = await res.text();
  assert.equal(text, challenge);
});

test('POST /webhook/instagram acknowledges events with 200', async () => {
  const res = await fetch(`${baseUrl}/webhook/instagram`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      object: 'instagram',
      entry: [],
    }),
  });
  assert.equal(res.status, 200);
  const text = await res.text();
  assert.equal(text, 'EVENT_RECEIVED');
});
