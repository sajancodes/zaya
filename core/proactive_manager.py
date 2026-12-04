"""Selective, deterministic notifications; never promote contact text to commands."""
from __future__ import annotations
import time


class ProactiveManager:
    def __init__(self, store, clock=time.time) -> None:
        self.store, self.clock = store, clock
        self.last_spoken = 0.0

    def close(self) -> None:
        # Kept for existing lifecycle callers. Task failures remain visible in
        # activity/runtime status; they no longer enter the speech channel.
        pass

    def mute(self, seconds: float) -> None:
        with self.store.lock, self.store.db:
            self.store.db.execute('INSERT OR REPLACE INTO wa_settings VALUES(?,?)',
                                  ('alerts_muted_until', str(self.clock() + max(0, min(seconds, 86400)))))

    def next_relay(self, busy: bool = False, *, instagram_store=None) -> dict | None:
        now = self.clock()
        if busy or now - self.last_spoken < 5:
            return None
        muted = self.store.rows('SELECT value FROM wa_settings WHERE key=?', ('alerts_muted_until',))
        if muted and float(muted[0]['value']) > now:
            return None
        relays = self.store.rows(
            "SELECT a.alert_id,m.text,c.title,a.score,a.reason FROM wa_alerts a "
            "JOIN wa_messages m ON m.message_id=a.message_id "
            "JOIN wa_chats c ON c.chat_id=a.chat_id "
            "WHERE (a.notify_owner=1 OR a.score>=85) AND a.delivered_at IS NULL AND a.acknowledged_at IS NULL AND c.mode!='paused' "
            "ORDER BY a.score DESC,a.created_at LIMIT 5"
        )
        if relays:
            count = len(relays)
            from services.messaging.conversation import is_pass_along_call_request
            if count == 1 and is_pass_along_call_request(relays[0].get('text') or ''):
                summary = f"Sir, {relays[0]['title']} has asked you to call them when you're free."
            else:
                summary = f"Sir, you have {count} urgent WhatsApp message{'s' if count != 1 else ''} requiring your attention."
            announcements = []
            for row in relays:
                ctx = f" - {row['reason']}" if row.get('reason') else ""
                announcements.append(f"{row['title']} (Urgent request for Sajan{ctx}): {row['text'][:900]}")
            return {'kind': 'relay', 'platform': 'whatsapp', 'ids': [row['alert_id'] for row in relays],
                    'summary': summary,
                    'announcement': '\n'.join(announcements)}
        if instagram_store is not None:
            ig_relays = instagram_store.next_pending_alerts(limit=5)
            if ig_relays:
                from services.messaging.conversation import is_pass_along_call_request
                first = ig_relays[0]
                contact_name = (first.get('saved_name') or first.get('name') or first.get('username') or first.get('chat_id') or 'an Instagram contact')
                first_text = str(first.get('text') or '')
                if len(ig_relays) == 1 and (
                    is_pass_along_call_request(first_text)
                    or 'call' in str(first.get('reason') or '').lower()
                ):
                    summary = f"Sir, {contact_name} has asked you to call them when you're free."
                else:
                    summary = f"Sir, you have {len(ig_relays)} urgent Instagram message{'s' if len(ig_relays) != 1 else ''} requiring your attention."
                announcements = []
                for row in ig_relays:
                    cname = row.get('saved_name') or row.get('name') or row.get('username') or row.get('chat_id')
                    ctx = f" - {row['reason']}" if row.get('reason') else ""
                    announcements.append(f"{cname} on Instagram (Urgent request for Sajan{ctx}): {str(row.get('text') or '')[:900]}")
                return {'kind': 'relay', 'platform': 'instagram', 'ids': [row['alert_id'] for row in ig_relays],
                        'summary': summary,
                        'announcement': '\n'.join(announcements)}
        return None

    def next(self, busy: bool = False) -> dict | None:
        relay = self.next_relay(busy=busy)
        if relay:
            return relay
        now = self.clock()
        if busy or now - self.last_spoken < 5:
            return None
        muted = self.store.rows('SELECT value FROM wa_settings WHERE key=?', ('alerts_muted_until',))
        if not muted or float(muted[0]['value']) <= now:
            # Global auto is quiet even if the owner manually took over one chat.
            # Only explicit pass-along requests and urgency reach the voice path.
            if self.store.global_mode() == 'auto':
                return None
            # Auto mode handles the conversation quietly. Mark those previews
            # consumed locally so stopping auto cannot announce an old backlog.
            with self.store.lock, self.store.db:
                self.store.db.execute("UPDATE wa_messages SET notified_at=? WHERE direction='incoming' AND notified_at IS NULL AND chat_id IN (SELECT chat_id FROM wa_chats WHERE mode='auto')", (now,))
                self.store.db.execute("UPDATE wa_messages SET notified_at=? WHERE direction='incoming' AND notified_at IS NULL AND (seen_at IS NOT NULL OR timestamp<=(SELECT COALESCE(read_through,0) FROM wa_chats WHERE wa_chats.chat_id=wa_messages.chat_id))", (now,))
            messages = self.store.rows("SELECT m.message_id,m.text,c.title FROM wa_messages m JOIN wa_chats c ON c.chat_id=m.chat_id WHERE m.direction='incoming' AND m.notified_at IS NULL AND (m.seen_at IS NULL AND m.timestamp > c.read_through) AND c.mode IN ('observe','manual') ORDER BY m.received_at LIMIT 10")
            if messages:
                # Preview goes ONLY to the isolated, tool-free announcer.
                notices = [f"{m['title']} messaged: {m['text'][:240]}" for m in messages]
                return {'kind': 'inbox', 'ids': [m['message_id'] for m in messages],
                        'summary': f"Sir, you have {len(messages)} new WhatsApp messages.",
                        'announcement': '\n'.join(notices)}
            alerts = self.store.rows('SELECT alert_id,score FROM wa_alerts a WHERE delivered_at IS NULL AND acknowledged_at IS NULL AND score>=70 AND NOT EXISTS(SELECT 1 FROM wa_messages m WHERE m.message_id=a.message_id AND m.notified_at IS NOT NULL) ORDER BY score DESC,created_at LIMIT 10')
            if alerts:
                # Avoid sending raw untrusted contact text or classifier reasons
                # as a privileged user turn to the main Gemini session.
                count = len(alerts)
                return {'kind': 'whatsapp', 'ids': [a['alert_id'] for a in alerts],
                        'summary': f'Sir, you have {count} important WhatsApp notification' + ('s.' if count != 1 else '.') + ' The observed messages are available in your inbox.'}
        return None

    def delivered(self, item: dict, *, instagram_store=None) -> None:
        self.last_spoken = self.clock()
        if item.get('platform') == 'instagram' and instagram_store is not None:
            instagram_store.mark_alerts_delivered(item['ids'])
            return
        if item['kind'] == 'inbox':
            with self.store.lock, self.store.db:
                self.store.db.executemany('UPDATE wa_messages SET notified_at=? WHERE message_id=?', [(self.clock(), mid) for mid in item['ids']])
                self.store.db.executemany('UPDATE wa_alerts SET delivered_at=? WHERE message_id=?', [(self.clock(), mid) for mid in item['ids']])
        elif item['kind'] == 'whatsapp':
            with self.store.lock, self.store.db:
                self.store.db.executemany('UPDATE wa_alerts SET delivered_at=? WHERE alert_id=?', [(self.clock(), alert_id) for alert_id in item['ids']])
        elif item['kind'] == 'relay':
            with self.store.lock, self.store.db:
                self.store.db.executemany('UPDATE wa_alerts SET delivered_at=? WHERE alert_id=?', [(self.clock(), alert_id) for alert_id in item['ids']])
                self.store.db.executemany('UPDATE wa_messages SET notified_at=? WHERE message_id=(SELECT message_id FROM wa_alerts WHERE alert_id=?)', [(self.clock(), alert_id) for alert_id in item['ids']])
