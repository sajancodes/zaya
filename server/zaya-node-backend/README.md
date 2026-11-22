# Zaya 24/7 Standalone Node.js Backend

A standalone, production-ready 24/7 backend for **Zaya** (created and developed by Sajan Rai).

It connects natively to WhatsApp using `@whiskeysockets/baileys`, continuously tracks the owner's desktop presence, and automatically generates warm, intelligent, emotionally aware replies using Google Gemini whenever the owner's PC is offline. When the owner turns on their PC, desktop Zaya syncs all conversation history and urgent alerts.

---

## Features

- **Native Baileys WebSocket:** Connects directly to WhatsApp Multi-Device with persistent connection management and auto-reconnection.
- **Presence Heartbeat Engine:** Sajan's desktop Zaya pings `/api/presence/heartbeat`. If no ping arrives for 2 minutes (PC shut down or Zaya closed), the server activates offline auto-reply mode.
- **Zaya AI Policy Engine:**
  - Speaks authentically as Zaya, never impersonating Sajan.
  - Understands kinship (Didi, Dada, elders, friends) and Nepali cultural warmth.
  - Strict anti-robotic guardrails (no customer service clichés).
  - Strict turn rule: Never replies if the last message in history was outgoing.
  - Accurately states Sajan is currently offline and away from his desk.
  - Flags urgent messages / pass-along requests (`needs_owner=true`) for desktop alert.
- **Web QR Pairing UI:** View and scan the pairing QR code directly in your browser (`http://your-server-ip:3456/qr`) or in the terminal.
- **Two-Way Desktop Sync:** When Sajan powers on his PC, desktop Zaya downloads all offline messages and voice-alerts Sajan of any urgent messages.

---

## Quick Start (Local or Server)

### 1. Requirements
- Node.js v20+ or v22+
- npm

### 2. Installation
```bash
cd server/zaya-node-backend
npm install
```

### 3. Configuration
Copy `.env.example` to `.env` and fill in your keys:
```bash
cp .env.example .env
```
Edit `.env`:
```ini
PORT=3456
GEMINI_API_KEY=your_gemini_api_key_here
SERVER_AUTH_TOKEN=choose_a_strong_random_secret_token
OFFLINE_TIMEOUT_SECONDS=120
AUTO_REPLY=true
```

### 4. Running
```bash
npm start
```
Or for production on a Linux VPS using PM2:
```bash
npm install -g pm2
pm2 start server.js --name zaya-backend
pm2 save
pm2 startup
```

---

## Pairing WhatsApp

1. Once the server starts, open `http://your-server-ip:3456/qr` in your browser (or check the terminal output).
2. Open WhatsApp on your phone:
   - Go to **Settings > Linked Devices > Link a Device**.
   - Scan the QR code.
3. The page will refresh and display: `✔ WhatsApp is Connected!`.

---

## Desktop Zaya Sync Setup

In your desktop Zaya app settings or `config/settings.json`:
```json
{
  "server_sync": {
    "enabled": true,
    "url": "http://your-server-ip:3456",
    "token": "choose_a_strong_random_secret_token",
    "heartbeat_interval_seconds": 45
  }
}
```
Desktop Zaya will automatically:
1. Ping the server every 45s while running.
2. Download all offline messages and voice-announce any urgent messages when you open Zaya.
