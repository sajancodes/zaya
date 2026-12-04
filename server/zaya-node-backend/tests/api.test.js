import test from 'node:test';
import assert from 'node:assert/strict';
import { createHmac } from 'node:crypto';

process.env.NODE_ENV = 'test';
process.env.DB_PATH = ':memory:';
process.env.SERVER_AUTH_TOKEN = 'api-test-token';
process.env.INSTAGRAM_APP_SECRET = 'api-test-signing-key';
process.env.INSTAGRAM_VERIFY_TOKEN = 'api-test-verify-token';

const { app } = await import('../server.js');
const { config } = await import('../config.js');

let testServer = null;
let baseUrl = '';

test.before(async () => {
  await new Promise((resolve) => {
    testServer = app.listen(0, '127.0.0.1', () => {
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

test('POST /webhook/instagram rejects unsigned events and accepts signed events', async () => {
  const url = `${baseUrl}/webhook/instagram`;
  const body = JSON.stringify({ object: 'instagram', entry: [] });
  const headers = { 'Content-Type': 'application/json' };

  const rejected = await fetch(url, { method: 'POST', headers, body });
  assert.equal(rejected.status, 403);

  const signature = createHmac('sha256', config.instagram.appSecret).update(body).digest('hex');
  const accepted = await fetch(url, {
    method: 'POST',
    headers: { ...headers, 'X-Hub-Signature-256': `sha256=${signature}` },
    body,
  });
  assert.equal(accepted.status, 200);
  assert.equal(await accepted.text(), 'EVENT_RECEIVED');
});
