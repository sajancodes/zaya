"""Transactional inbox, unread counts, alerts and transport idempotency."""
from __future__ import annotations
from dataclasses import asdict, replace
import json
import sqlite3
import threading
import time
from pathlib import Path
from services.whatsapp.models import Message, validate_chat_id

MODES = {'observe', 'draft', 'auto', 'manual', 'paused'}


class WhatsAppStore:
    def __init__(self, path: Path | str = ':memory:') -> None:
        self.path = str(path)
        if self.path != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS wa_contacts (
          contact_id TEXT PRIMARY KEY, display_name TEXT, aliases_json TEXT DEFAULT '[]',
          priority INTEGER DEFAULT 0, notes TEXT DEFAULT '', first_seen_at REAL, last_seen_at REAL);
        CREATE TABLE IF NOT EXISTS wa_chats (
          chat_id TEXT PRIMARY KEY, title TEXT, chat_type TEXT DEFAULT 'dm', mode TEXT DEFAULT 'observe',
          ai_active INTEGER DEFAULT 0, started_at REAL, paused_at REAL, last_message_at REAL,
          unread_count INTEGER DEFAULT 0, last_manual_owner_message_at REAL, last_ai_message_at REAL);
        CREATE TABLE IF NOT EXISTS wa_messages (
          message_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, sender_id TEXT, direction TEXT,
          source TEXT, text TEXT, timestamp REAL, received_at REAL, handled INTEGER DEFAULT 0,
          reply_to_id TEXT, ai_generated INTEGER DEFAULT 0, transport_status TEXT,
          complete INTEGER DEFAULT 1, draft TEXT);
        CREATE INDEX IF NOT EXISTS wa_message_chat_time ON wa_messages(chat_id, timestamp);
        CREATE TABLE IF NOT EXISTS wa_alerts (
          alert_id TEXT PRIMARY KEY, chat_id TEXT, message_id TEXT UNIQUE, score INTEGER,
          category TEXT, reason TEXT, created_at REAL, delivered_at REAL, acknowledged_at REAL);
        CREATE TABLE IF NOT EXISTS wa_send_intents (
          request_id TEXT PRIMARY KEY, chat_id TEXT, text TEXT, status TEXT,
          message_id TEXT, detail TEXT, created_at REAL);
        CREATE TABLE IF NOT EXISTS wa_settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS wa_chat_aliases (alias TEXT PRIMARY KEY, chat_id TEXT NOT NULL);
        ''')
        for table, column, declaration in [('wa_contacts', 'name_verified', 'INTEGER DEFAULT 0'),
                                            ('wa_chats', 'read_through', 'REAL DEFAULT 0'),
                                            ('wa_messages', 'notified_at', 'REAL'),
                                            ('wa_alerts', 'notify_owner', 'INTEGER DEFAULT 0'),
                                            ('wa_messages', 'seen_at', 'REAL'),
                                            ('wa_contacts', 'relationship', "TEXT DEFAULT ''"),
                                            ('wa_contacts', 'kinship', "TEXT DEFAULT ''"),
                                            ('wa_contacts', 'emotional_tone', "TEXT DEFAULT ''"),
                                            ('wa_contacts', 'context_summary', "TEXT DEFAULT ''"),
                                            ('wa_contacts', 'saved_name', "TEXT DEFAULT ''"),
                                            ('wa_contacts', 'push_name', "TEXT DEFAULT ''")]:
            if column not in {row[1] for row in self.db.execute(f'PRAGMA table_info({table})')}:
                self.db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {declaration}')
        self.db.commit()
        # Repair old counters using owner replies and backfill seen_at for historical messages.
        with self.lock, self.db:
            self.db.execute("UPDATE wa_messages SET seen_at=timestamp WHERE direction='outgoing' AND seen_at IS NULL")
            self.db.execute("UPDATE wa_messages SET seen_at=timestamp WHERE direction='incoming' AND seen_at IS NULL AND timestamp<=(SELECT COALESCE(read_through,0) FROM wa_chats WHERE wa_chats.chat_id=wa_messages.chat_id)")
            for row in self.db.execute('SELECT chat_id,last_manual_owner_message_at,read_through FROM wa_chats WHERE last_manual_owner_message_at>read_through').fetchall():
                self._mark_read_through(row['chat_id'], row['last_manual_owner_message_at'])
            # Seed known contacts with verified saved names, pushnames, kinship, and aliases
            known_seeds = [
                ('9779764488044@s.whatsapp.net', 'mote', 'Sumiran', 'mote', ['mote', 'sumiran', 'motey'], 'close friend', '', 'casual, brotherly banter, affectionate roasting'),
                ('9779704033178@s.whatsapp.net', 'Binita Didi', '😉', 'Binita Didi', ['binita', 'binita didi', 'didi'], 'elder sister', 'didi', 'warm, caring sisterly bond, supportive'),
                ('61410772056@s.whatsapp.net', 'Arpana Didi', 'Arpana✨', 'Arpana✨', ['arpana', 'arpana didi', 'didi'], 'elder sister', 'didi', 'warm, familial, loving sibling kinship'),
                ('9779819337307@s.whatsapp.net', 'Sushil Dada', 'Sushil Dada', 'Sushil Dada', ['sushil', 'sushil dada', 'dada', 'dai'], 'elder brother', 'dada', 'warm, respectful brotherhood'),
            ]
            for jid, saved_n, push_n, disp_n, aliases, rel, kin, tone in known_seeds:
                self.db.execute('''
                    INSERT INTO wa_contacts(contact_id, display_name, saved_name, push_name, aliases_json, name_verified, relationship, kinship, emotional_tone)
                    VALUES(?, ?, ?, ?, ?, 1, ?, ?, ?)
                    ON CONFLICT(contact_id) DO UPDATE SET
                        saved_name = CASE WHEN excluded.saved_name != '' THEN excluded.saved_name ELSE wa_contacts.saved_name END,
                        push_name = CASE WHEN excluded.push_name != '' THEN excluded.push_name ELSE wa_contacts.push_name END,
                        display_name = CASE WHEN excluded.saved_name != '' THEN excluded.saved_name ELSE wa_contacts.display_name END,
                        aliases_json = CASE WHEN wa_contacts.aliases_json IS NULL OR wa_contacts.aliases_json='[]' THEN excluded.aliases_json ELSE wa_contacts.aliases_json END,
                        name_verified = 1,
                        relationship = CASE WHEN excluded.relationship != '' THEN excluded.relationship ELSE wa_contacts.relationship END,
                        kinship = CASE WHEN excluded.kinship != '' THEN excluded.kinship ELSE wa_contacts.kinship END,
                        emotional_tone = CASE WHEN excluded.emotional_tone != '' THEN excluded.emotional_tone ELSE wa_contacts.emotional_tone END
                ''', (jid, disp_n, saved_n, push_n, json.dumps(aliases), rel, kin, tone))
                if saved_n:
                    self.db.execute('UPDATE wa_chats SET title=? WHERE chat_id=?', (saved_n, jid))
            self.db.execute("UPDATE wa_chats SET chat_type='group', mode='observe', ai_active=0 WHERE chat_id LIKE '%@g.us' AND chat_type!='group'")

    def canonical_chat(self, chat_id: str) -> str:
        validate_chat_id(chat_id)
        rows = self.rows('SELECT chat_id FROM wa_chat_aliases WHERE alias=?', (chat_id,))
        return rows[0]['chat_id'] if rows else chat_id

    def link_alias(self, alias: str, chat_id: str) -> None:
        """Unify only identities established by the native WhatsApp event."""
        validate_chat_id(alias)
        chat_id = self.canonical_chat(chat_id)
        if alias == chat_id:
            return
        with self.lock, self.db:
            old = self.db.execute('SELECT * FROM wa_chats WHERE chat_id=?', (alias,)).fetchone()
            target = self.db.execute('SELECT * FROM wa_chats WHERE chat_id=?', (chat_id,)).fetchone()
            if old:
                if not target:
                    self.db.execute('UPDATE wa_chats SET chat_id=? WHERE chat_id=?', (chat_id, alias))
                else:
                    self.db.execute('UPDATE wa_chats SET unread_count=unread_count+?,last_message_at=MAX(COALESCE(last_message_at,0),?),last_manual_owner_message_at=MAX(COALESCE(last_manual_owner_message_at,0),?) WHERE chat_id=?',
                                    (old['unread_count'], old['last_message_at'] or 0, old['last_manual_owner_message_at'] or 0, chat_id))
                    # An owner takeover on either identity must still stop auto mode.
                    if old['mode'] in {'manual', 'paused'}:
                        self.db.execute('UPDATE wa_chats SET mode=?,ai_active=0 WHERE chat_id=?', (old['mode'], chat_id))
                    self.db.execute('DELETE FROM wa_chats WHERE chat_id=?', (alias,))
            for table in ('wa_messages', 'wa_alerts', 'wa_send_intents'):
                self.db.execute(f'UPDATE {table} SET chat_id=? WHERE chat_id=?', (chat_id, alias))
            self.db.execute('UPDATE wa_chat_aliases SET chat_id=? WHERE chat_id=?', (chat_id, alias))
            self.db.execute('INSERT OR REPLACE INTO wa_chat_aliases VALUES(?,?)', (alias, chat_id))
            if old:
                current = self.db.execute('SELECT read_through FROM wa_chats WHERE chat_id=?', (chat_id,)).fetchone()
                self._mark_read_through(chat_id, max(old['read_through'], current['read_through']))

    def identify_contact(self, chat_id: str, name: str, aliases: list[str] | None = None) -> dict:
        chat_id = self.canonical_chat(chat_id)
        self.chat(chat_id)
        name = name.strip()
        if not name or len(name) > 100:
            raise ValueError('Supply a contact name of 1 to 100 characters.')
        with self.lock, self.db:
            existing = self.db.execute('SELECT aliases_json FROM wa_contacts WHERE contact_id=?', (chat_id,)).fetchone()
            current_aliases = []
            if existing and existing['aliases_json']:
                try:
                    parsed = json.loads(existing['aliases_json'])
                    if isinstance(parsed, list):
                        current_aliases = [str(a).lower() for a in parsed]
                except Exception:
                    pass
            alias_set = set(current_aliases)
            alias_set.add(name.lower())
            if aliases:
                for a in aliases:
                    if a and a.strip():
                        alias_set.add(a.strip().lower())
            self.db.execute('''
                INSERT INTO wa_contacts(contact_id, display_name, saved_name, aliases_json, name_verified)
                VALUES(?,?,?,?,1)
                ON CONFLICT(contact_id) DO UPDATE SET
                    display_name=excluded.display_name,
                    saved_name=excluded.saved_name,
                    aliases_json=excluded.aliases_json,
                    name_verified=1
            ''', (chat_id, name, name, json.dumps(list(alias_set))))
            self.db.execute('UPDATE wa_chats SET title=? WHERE chat_id=?', (name, chat_id))
        return self.chat(chat_id)

    def sync_contacts(self, contacts: list[dict]) -> int:
        """Sync phone address-book contact names (e.g. mote) and usernames (e.g. Sumiran) from Baileys."""
        if not contacts:
            return 0
        updated = 0
        with self.lock, self.db:
            for c in contacts:
                raw_id = c.get('id') or ''
                if not raw_id:
                    continue
                try:
                    chat_id = self.canonical_chat(raw_id)
                except Exception:
                    chat_id = raw_id
                saved_name = (c.get('name') or '').strip()
                push_name = (c.get('notify') or '').strip()
                if not saved_name and not push_name:
                    continue

                existing = self.db.execute('SELECT display_name, name_verified, saved_name, push_name, aliases_json FROM wa_contacts WHERE contact_id=?', (chat_id,)).fetchone()
                aliases = []
                if existing and existing['aliases_json']:
                    try:
                        parsed = json.loads(existing['aliases_json'])
                        if isinstance(parsed, list):
                            aliases = [str(a).lower() for a in parsed]
                    except Exception:
                        pass
                alias_set = set(aliases)
                if saved_name:
                    alias_set.add(saved_name.lower())
                if push_name:
                    alias_set.add(push_name.lower())

                target_saved = saved_name or (existing['saved_name'] if existing else '')
                target_push = push_name or (existing['push_name'] if existing else '')
                target_display = target_saved or target_push or (existing['display_name'] if existing else chat_id)
                name_verified = 1 if target_saved else (existing['name_verified'] if existing else 0)

                self.db.execute('''
                    INSERT INTO wa_contacts(contact_id, display_name, saved_name, push_name, aliases_json, name_verified)
                    VALUES(?, ?, ?, ?, ?, ?)
                    ON CONFLICT(contact_id) DO UPDATE SET
                        saved_name = CASE WHEN excluded.saved_name != '' THEN excluded.saved_name ELSE wa_contacts.saved_name END,
                        push_name = CASE WHEN excluded.push_name != '' THEN excluded.push_name ELSE wa_contacts.push_name END,
                        display_name = CASE WHEN excluded.saved_name != '' THEN excluded.saved_name WHEN wa_contacts.name_verified=0 AND excluded.display_name != '' THEN excluded.display_name ELSE wa_contacts.display_name END,
                        aliases_json = excluded.aliases_json,
                        name_verified = MAX(wa_contacts.name_verified, excluded.name_verified)
                ''', (chat_id, target_display, target_saved, target_push, json.dumps(list(alias_set)), name_verified))

                if target_saved:
                    self.db.execute('UPDATE wa_chats SET title=? WHERE chat_id=?', (target_saved, chat_id))
                updated += 1
        return updated

    def rows(self, query: str, values: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(row) for row in self.db.execute(query, values).fetchall()]

    def chat(self, chat_id: str) -> dict:
        chat_id = self.canonical_chat(chat_id)
        rows = self.rows('SELECT * FROM wa_chats WHERE chat_id=?', (chat_id,))
        if not rows:
            raise ValueError('Chat has not been observed. Supply an exact observed chat ID.')
        return rows[0]

    def ingest(self, message: Message) -> bool:
        for alias in message.chat_aliases:
            self.link_alias(alias, message.chat_id)
        message = replace(message, chat_id=self.canonical_chat(message.chat_id))
        m = asdict(message)
        with self.lock, self.db:
            if self.db.execute('SELECT 1 FROM wa_messages WHERE message_id=?', (message.message_id,)).fetchone():
                return False
            self.db.execute('INSERT OR IGNORE INTO wa_contacts(contact_id,display_name,first_seen_at,last_seen_at) VALUES(?,?,?,?)',
                            (message.sender_id, message.display_name if message.direction == 'incoming' else message.sender_id, message.timestamp, message.timestamp))
            self.db.execute('UPDATE wa_contacts SET last_seen_at=? WHERE contact_id=?', (message.timestamp, message.sender_id))
            group = message.chat_id.endswith('@g.us')
            mode = 'auto' if not group and self.global_mode() == 'auto' else 'observe'
            self.db.execute('INSERT OR IGNORE INTO wa_chats(chat_id,title,chat_type,mode,ai_active) VALUES(?,?,?,?,?)',
                            (message.chat_id, (message.chat_name if group else message.display_name if message.direction == 'incoming' else '') or message.chat_id,
                             'group' if group else 'dm', mode, int(mode == 'auto')))
            if group and message.chat_name:
                self.db.execute('UPDATE wa_chats SET title=? WHERE chat_id=?', (message.chat_name, message.chat_id))
            if message.direction == 'incoming' and message.display_name:
                contact = self.db.execute('SELECT display_name,name_verified,saved_name,aliases_json FROM wa_contacts WHERE contact_id=?', (message.sender_id,)).fetchone()
                saved_name = contact['saved_name'] if contact and contact['saved_name'] else ''
                title = saved_name or (contact['display_name'] if contact and contact['name_verified'] else message.display_name)
                if not message.chat_id.endswith('@g.us'):
                    self.db.execute('UPDATE wa_chats SET title=? WHERE chat_id=?', (title, message.chat_id))
                aliases = []
                if contact and contact['aliases_json']:
                    try:
                        parsed = json.loads(contact['aliases_json'])
                        if isinstance(parsed, list):
                            aliases = [str(a).lower() for a in parsed]
                    except Exception:
                        aliases = []
                if message.display_name.lower() not in aliases:
                    aliases.append(message.display_name.lower())
                self.db.execute('UPDATE wa_contacts SET push_name=?, aliases_json=? WHERE contact_id=?',
                                (message.display_name, json.dumps(aliases), message.sender_id))
                if not contact or not contact['name_verified']:
                    self.db.execute('UPDATE wa_contacts SET display_name=? WHERE contact_id=?', (message.display_name, message.sender_id))
            chat_row = self.db.execute('SELECT read_through FROM wa_chats WHERE chat_id=?', (message.chat_id,)).fetchone()
            read_through = float(chat_row['read_through']) if (chat_row and chat_row['read_through']) else 0.0
            is_seen = (message.direction == 'outgoing') or (message.seen_at is not None) or (message.direction == 'incoming' and message.timestamp <= read_through)
            seen_at = message.seen_at if message.seen_at is not None else (message.timestamp if is_seen else None)

            fields = ['message_id', 'chat_id', 'sender_id', 'direction', 'source', 'text', 'timestamp', 'reply_to_id', 'ai_generated', 'transport_status', 'complete', 'seen_at']
            msg_dict = dict(m)
            msg_dict['seen_at'] = seen_at
            self.db.execute(f'INSERT INTO wa_messages ({",".join(fields)},received_at) VALUES ({",".join("?" for _ in fields)},?)',
                            (*[msg_dict[k] for k in fields], time.time()))
            self.db.execute("UPDATE wa_chats SET last_message_at=MAX(COALESCE(last_message_at,0),?), unread_count=unread_count+CASE WHEN ?='incoming' AND ?>read_through AND ? IS NULL THEN 1 ELSE 0 END WHERE chat_id=?",
                            (message.timestamp, message.direction, message.timestamp, seen_at, message.chat_id))
            if message.direction == 'incoming':
                self.db.execute(
                    "UPDATE wa_messages SET notified_at=? WHERE message_id=? AND "
                    "(?='server_sync' OR EXISTS(SELECT 1 FROM wa_chats WHERE chat_id=? AND mode='auto'))",
                    (time.time(), message.message_id, message.source, message.chat_id),
                )
                self.db.execute('UPDATE wa_messages SET notified_at=? WHERE message_id=? AND timestamp<=(SELECT read_through FROM wa_chats WHERE chat_id=?)',
                                (time.time(), message.message_id, message.chat_id))
            if message.direction == 'outgoing':
                if message.ai_generated:
                    self.db.execute('UPDATE wa_chats SET last_ai_message_at=? WHERE chat_id=?', (message.timestamp, message.chat_id))
                else:
                    self.db.execute("UPDATE wa_chats SET last_manual_owner_message_at=MAX(COALESCE(last_manual_owner_message_at,0),?) WHERE chat_id=?", (message.timestamp, message.chat_id))
                    self._mark_read_through(message.chat_id, message.timestamp)
            return True

    def set_mode(self, chat_id: str, mode: str) -> dict:
        chat_id = self.canonical_chat(chat_id)
        if mode not in MODES:
            raise ValueError('Invalid chat mode.')
        self.chat(chat_id)
        with self.lock, self.db:
            self.db.execute('UPDATE wa_chats SET mode=?,ai_active=?,started_at=?,paused_at=? WHERE chat_id=?',
                            (mode, int(mode == 'auto'), time.time() if mode == 'auto' else None,
                             time.time() if mode in {'manual', 'paused'} else None, chat_id))
            if mode == 'auto':
                self.db.execute('UPDATE wa_messages SET notified_at=? WHERE chat_id=? AND notified_at IS NULL', (time.time(), chat_id))
        return self.chat(chat_id)

    def global_mode(self) -> str:
        rows = self.rows('SELECT value FROM wa_settings WHERE key=?', ('default_dm_mode',))
        return rows[0]['value'] if rows else 'observe'

    def set_global_mode(self, mode: str) -> dict:
        """Fresh owner delegation for direct chats; never replay old messages.

        An owner message still takes over its chat. Explicitly paused chats and
        draft chats and groups keep their own modes. Future direct chats inherit this setting.
        """
        if mode not in {'auto', 'observe'}:
            raise ValueError('Global WhatsApp mode must be auto or observe.')
        with self.lock, self.db:
            self.db.execute('INSERT OR REPLACE INTO wa_settings VALUES(?,?)', ('default_dm_mode', mode))
            if mode == 'auto':
                changed = self.db.execute("UPDATE wa_chats SET mode='auto',ai_active=1,started_at=? WHERE chat_type='dm' AND mode IN ('observe','auto')", (time.time(),)).rowcount
                # Auto mode starts with the next incoming message. Old pending
                # previews must not all be read aloud when auto is later stopped.
                self.db.execute("UPDATE wa_messages SET notified_at=? WHERE notified_at IS NULL AND chat_id IN (SELECT chat_id FROM wa_chats WHERE chat_type='dm' AND mode='auto')", (time.time(),))
            else:
                changed = self.db.execute("UPDATE wa_chats SET mode='observe',ai_active=0 WHERE chat_type='dm' AND mode='auto'").rowcount
        return {'scope': 'direct_chats', 'mode': mode, 'updated_chats': changed,
                'group_chats_included': False, 'replays_history': False}

    def conversation(self, chat_id: str, limit: int = 20) -> list[dict]:
        chat_id = self.canonical_chat(chat_id)
        rows = self.rows('SELECT * FROM wa_messages WHERE chat_id=? ORDER BY timestamp DESC, rowid DESC LIMIT ?', (chat_id, max(1, min(limit, 100))))
        chat_info = self.rows('SELECT read_through, last_manual_owner_message_at FROM wa_chats WHERE chat_id=?', (chat_id,))
        read_through = float(chat_info[0]['read_through']) if chat_info and chat_info[0]['read_through'] else 0.0
        last_owner_msg_at = float(chat_info[0]['last_manual_owner_message_at']) if chat_info and chat_info[0]['last_manual_owner_message_at'] else 0.0

        enriched = []
        for r in rows:
            d = dict(r)
            is_outgoing = d.get('direction') == 'outgoing'
            is_seen = is_outgoing or (d.get('seen_at') is not None) or (d.get('timestamp') is not None and float(d['timestamp']) <= read_through)
            d['seen'] = is_seen
            d['seen_status'] = 'outgoing' if is_outgoing else ('seen' if is_seen else 'unseen')
            d['replied'] = bool(not is_outgoing and d.get('timestamp') and float(d['timestamp']) <= last_owner_msg_at)
            enriched.append(d)
        return enriched

    def _mark_read_through(self, chat_id: str, timestamp: float) -> None:
        self.db.execute('UPDATE wa_chats SET read_through=MAX(read_through,?) WHERE chat_id=?', (timestamp, chat_id))
        self.db.execute("UPDATE wa_messages SET seen_at=COALESCE(seen_at,?) WHERE chat_id=? AND direction='incoming' AND timestamp<=?", (timestamp, chat_id, timestamp))
        self.db.execute("UPDATE wa_chats SET unread_count=(SELECT COUNT(*) FROM wa_messages m WHERE m.chat_id=wa_chats.chat_id AND direction='incoming' AND (m.seen_at IS NULL AND m.timestamp>read_through)) WHERE chat_id=?", (chat_id,))
        self.db.execute("UPDATE wa_messages SET notified_at=COALESCE(notified_at,?) WHERE chat_id=? AND direction='incoming' AND timestamp<=(SELECT read_through FROM wa_chats WHERE chat_id=?)", (time.time(), chat_id, chat_id))
        self.db.execute('UPDATE wa_alerts SET acknowledged_at=COALESCE(acknowledged_at,?) WHERE chat_id=? AND message_id IN (SELECT message_id FROM wa_messages WHERE chat_id=? AND timestamp<=?)', (time.time(), chat_id, chat_id, timestamp))

    def mark_message_seen(self, message_id: str, timestamp: float | None = None) -> bool:
        timestamp = timestamp or time.time()
        with self.lock, self.db:
            row = self.db.execute('SELECT chat_id, timestamp FROM wa_messages WHERE message_id=?', (message_id,)).fetchone()
            if not row:
                return False
            chat_id = row['chat_id']
            msg_ts = row['timestamp']
            self.db.execute('UPDATE wa_messages SET seen_at=COALESCE(seen_at,?) WHERE message_id=?', (timestamp, message_id))
            self._mark_read_through(chat_id, msg_ts)
            return True

    def mark_read(self, chat_id: str, through: float | None = None) -> None:
        chat_id = self.canonical_chat(chat_id)
        self.chat(chat_id)
        with self.lock, self.db:
            if through is None:
                through = min(time.time(), self.chat(chat_id)['last_message_at'] or time.time())
            self._mark_read_through(chat_id, through)

    def sync_read_state(self, event: dict) -> None:
        """Read state from our owned bridge; never sends WhatsApp read receipts."""
        import math
        chat_id = self.canonical_chat(validate_chat_id(event['chatId']))
        raw_ts = event.get('timestamp')
        try:
            timestamp = float(raw_ts) if raw_ts is not None else time.time()
        except (ValueError, TypeError):
            timestamp = time.time()
        if not math.isfinite(timestamp) or timestamp <= 0:
            timestamp = time.time()

        evt_type = event.get('event')
        with self.lock, self.db:
            timestamp = min(timestamp, time.time())
            self.db.execute('INSERT OR IGNORE INTO wa_chats(chat_id,title,chat_type,mode) VALUES(?,?,?,?)',
                            (chat_id, chat_id, 'group' if chat_id.endswith('@g.us') else 'dm',
                             'observe' if chat_id.endswith('@g.us') else self.global_mode()))

            # 1. Per-message read receipts
            if evt_type == 'message.read_state' or 'messageId' in event or 'messageIds' in event:
                mids = event.get('messageIds') or ([event['messageId']] if event.get('messageId') else [])
                for mid in mids:
                    if not mid:
                        continue
                    row = self.db.execute("SELECT timestamp FROM wa_messages WHERE chat_id=? AND message_id=? AND direction='incoming'", (chat_id, mid)).fetchone()
                    if row:
                        self.db.execute("UPDATE wa_messages SET seen_at=COALESCE(seen_at,?) WHERE chat_id=? AND message_id=?", (timestamp, chat_id, mid))
                        self._mark_read_through(chat_id, min(row['timestamp'], timestamp))
                return

            # 2. Chat-level unread count updates
            count = event.get('unreadCount')
            if count is not None and type(count) is int and count >= 0:
                if count == 0:
                    self._mark_read_through(chat_id, min(timestamp, time.time()))
                else:
                    rows = self.db.execute(
                        "SELECT message_id, timestamp FROM wa_messages WHERE chat_id=? AND direction='incoming' AND seen_at IS NULL "
                        "AND timestamp>(SELECT COALESCE(read_through,0) FROM wa_chats WHERE chat_id=?) ORDER BY timestamp DESC, rowid DESC",
                        (chat_id, chat_id)
                    ).fetchall()
                    if len(rows) > count:
                        cutoff = min(timestamp, rows[count]['timestamp'])
                        if cutoff < rows[count-1]['timestamp']:
                            self._mark_read_through(chat_id, cutoff)
                        else:
                            self.db.executemany("UPDATE wa_messages SET seen_at=? WHERE chat_id=? AND message_id=?",
                                                [(timestamp, chat_id, r['message_id']) for r in rows[count:] if r['timestamp'] <= timestamp])
                            self._mark_read_through(chat_id, math.nextafter(cutoff, -math.inf))

    def claim_message(self, message_id: str) -> bool:
        with self.lock, self.db:
            return self.db.execute('UPDATE wa_messages SET handled=1 WHERE message_id=? AND handled=0', (message_id,)).rowcount == 1

    def save_draft(self, message_id: str, text: str) -> None:
        with self.lock, self.db:
            self.db.execute('UPDATE wa_messages SET draft=? WHERE message_id=?', (text, message_id))

    def alert(self, message: Message, score: int, category: str, reason: str, notify_owner: bool = False) -> bool:
        with self.lock, self.db:
            state = self.db.execute('SELECT read_through FROM wa_chats WHERE chat_id=?', (self.canonical_chat(message.chat_id),)).fetchone()
            if state and message.timestamp <= state['read_through']:
                return False  # The owner read/replied while classification ran.
            alert_id = 'alert-' + message.message_id
            cursor = self.db.execute('''
                INSERT INTO wa_alerts(alert_id, chat_id, message_id, score, category, reason, created_at, notify_owner)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(alert_id) DO UPDATE SET
                    score = MAX(wa_alerts.score, excluded.score),
                    category = CASE WHEN excluded.score >= wa_alerts.score THEN excluded.category ELSE wa_alerts.category END,
                    reason = CASE WHEN excluded.notify_owner > wa_alerts.notify_owner THEN excluded.reason ELSE wa_alerts.reason END,
                    notify_owner = MAX(wa_alerts.notify_owner, excluded.notify_owner)
            ''', (alert_id, message.chat_id, message.message_id, score, category, reason, time.time(), int(notify_owner)))
            return cursor.rowcount > 0

    def reserve_send(self, request_id: str, chat_id: str, text: str) -> bool:
        with self.lock, self.db:
            return self.db.execute("INSERT OR IGNORE INTO wa_send_intents VALUES(?,?,?,'pending',NULL,NULL,?)", (request_id, chat_id, text, time.time())).rowcount == 1

    def finish_send(self, request_id: str, status: str, message_id: str | None, detail: str) -> None:
        with self.lock, self.db:
            self.db.execute('UPDATE wa_send_intents SET status=?,message_id=?,detail=? WHERE request_id=?', (status, message_id, detail, request_id))
