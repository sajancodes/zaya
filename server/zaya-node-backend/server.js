import express from 'express';
import { config } from './config.js';
import { store } from './db.js';
import { initWhatsApp, getStatus, getCurrentQr, sendMessage } from './baileys.js';
import { handleInstagramVerify, handleInstagramEvent } from './instagram.js';

const app = express();
app.use(express.json({ limit: '5mb' }));

// Auth middleware for desktop sync endpoints
function requireAuth(req, res, next) {
  const authHeader = req.headers.authorization || '';
  const token = authHeader.replace(/^Bearer\s+/i, '').trim();

  if (!token || token !== config.serverAuthToken) {
    return res.status(401).json({ error: 'Unauthorized: Invalid or missing server auth token' });
  }
  next();
}

const router = express.Router();

// Root route: redirect to QR view
router.get('/', (req, res) => {
  res.redirect('./qr');
});

// 1. Health check
router.get('/health', (req, res) => {
  res.json({
    status: 'ok',
    timestamp: Math.floor(Date.now() / 1000),
    whatsapp: getStatus(),
  });
});

// 2. View QR Code in Browser (useful for VPS setup)
router.get('/qr', (req, res) => {
  const status = getStatus();
  if (status.connectionStatus === 'connected') {
    return res.send(`
      <!DOCTYPE html>
      <html>
        <head><title>Zaya WhatsApp Status</title><meta http-equiv="refresh" content="10"></head>
        <body style="font-family: sans-serif; display: flex; flex-direction: column; align-items: center; justify-content: center; height: 90vh; background: #0f172a; color: #f8fafc;">
          <h2 style="color: #22c55e;">&#x2714; WhatsApp is Connected!</h2>
          <p>Connected user: <b>${status.user?.name || status.user?.id || 'Active'}</b></p>
          <p>Owner status: <b>${status.isOwnerOnline ? 'Online at Desktop' : 'Offline (Auto-Reply Active)'}</b></p>
        </body>
      </html>
    `);
  }

  const qr = getCurrentQr();
  if (!qr) {
    return res.send(`
      <!DOCTYPE html>
      <html>
        <head><title>Zaya WhatsApp Status</title><meta http-equiv="refresh" content="3"></head>
        <body style="font-family: sans-serif; display: flex; flex-direction: column; align-items: center; justify-content: center; height: 90vh; background: #0f172a; color: #f8fafc;">
          <h2>WhatsApp is ${status.connectionStatus}...</h2>
          <p>Waiting for QR code generation or reconnecting. Refreshing automatically...</p>
        </body>
      </html>
    `);
  }

  // Render QR using qr-code-styling or Google Chart API fallback
  const qrImgUrl = `https://api.qrserver.com/v1/create-qr-code/?size=300x300&data=${encodeURIComponent(qr)}`;
  res.send(`
    <!DOCTYPE html>
    <html>
      <head><title>Zaya WhatsApp Pairing</title><meta http-equiv="refresh" content="15"></head>
      <body style="font-family: sans-serif; display: flex; flex-direction: column; align-items: center; justify-content: center; height: 90vh; background: #0f172a; color: #f8fafc;">
        <h2>Link Zaya WhatsApp</h2>
        <p>Open WhatsApp on your phone &gt; Settings &gt; Linked Devices &gt; Link a Device</p>
        <div style="background: white; padding: 20px; border-radius: 12px; margin: 20px 0;">
          <img src="${qrImgUrl}" alt="WhatsApp QR Code" width="300" height="300" />
        </div>
        <p style="color: #94a3b8; font-size: 14px;">This page refreshes automatically. Once scanned, this will show Connected.</p>
      </body>
    </html>
  `);
});

// 3. Status dashboard endpoint
router.get('/status', (req, res) => {
  res.json({
    status: 'ok',
    ownerOnline: store.isOwnerOnline(),
    whatsapp: getStatus(),
    unsyncedMessagesCount: store.getUnsyncedMessages(1000).length,
    pendingAlertsCount: store.getUnacknowledgedAlerts(1000).length,
  });
});

// 4. Desktop Heartbeat ping
router.post('/api/presence/heartbeat', requireAuth, (req, res) => {
  const { deviceId = 'desktop_main', activity = [], status = 'online' } = req.body;
  store.recordHeartbeat(deviceId, activity, status);
  res.json({
    success: true,
    ownerOnline: store.isOwnerOnline(deviceId),
    timestamp: Math.floor(Date.now() / 1000),
  });
});

// 5. Fetch offline messages & alerts for desktop sync
router.get('/api/sync/offline-messages', requireAuth, (req, res) => {
  const limit = parseInt(req.query.limit || '100', 10);
  const messages = store.getUnsyncedMessages(limit);
  const alerts = store.getUnacknowledgedAlerts(limit);
  res.json({
    success: true,
    messages,
    alerts,
  });
});

// 6. Acknowledge synced messages & alerts
router.post('/api/sync/ack', requireAuth, (req, res) => {
  const { messageIds = [], alertIds = [] } = req.body;
  store.markMessagesSynced(messageIds);
  store.acknowledgeAlerts(alertIds);
  res.json({
    success: true,
    syncedMessages: messageIds.length,
    acknowledgedAlerts: alertIds.length,
  });
});

// 7. Sync contact profiles from desktop
router.post('/api/contacts/sync', requireAuth, (req, res) => {
  const { contacts = [] } = req.body;
  for (const c of contacts) {
    if (c.contactId) {
      store.upsertContact(c);
    }
  }
  res.json({
    success: true,
    count: contacts.length,
  });
});

// 8. Send WhatsApp message remotely
router.post('/api/send', requireAuth, async (req, res) => {
  const { chatId, text } = req.body;
  if (!chatId || !text) {
    return res.status(400).json({ error: 'chatId and text are required' });
  }

  try {
    const result = await sendMessage(chatId, text);
    res.json({ success: true, messageId: result?.key?.id });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// 9. Meta Instagram Webhook verification & events
router.get('/webhook/instagram', handleInstagramVerify);
router.post('/webhook/instagram', handleInstagramEvent);

// Mount router on root and on subpaths (e.g. /zaya) for cPanel Passenger flexibility
app.use('/', router);
app.use('/zaya', router);

let server = null;
const isTest = process.env.NODE_ENV === 'test' || process.argv.some(a => a.includes('test'));
if (!isTest) {
  const listenPort = process.env.PORT || config.port;
  server = app.listen(listenPort, () => {
    console.log(`\n======================================================`);
    console.log(`Zaya 24/7 Node.js Backend listening on port ${listenPort}`);
    console.log(`Health check: http://localhost:${listenPort}/health`);
    console.log(`Web QR scan:  http://localhost:${listenPort}/qr`);
    console.log(`======================================================\n`);

    // Initialize WhatsApp connection
    initWhatsApp().catch((err) => {
      console.error('[baileys] Startup error:', err);
    });
  });
}

export { app, server };
export default app;
