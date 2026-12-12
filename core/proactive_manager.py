"""Selective, deterministic notifications; never promote contact text to commands."""
from __future__ import annotations
import time


DEFAULT_RELAY_MAX_AGE_SECONDS = 6 * 3600  # Do not read stale messages older than 6 hours.


def _format_age(seconds: float) -> str:
    age = max(0, int(seconds))
    if age < 60:
        return "just now"
    if age < 3600:
        return f"{age // 60}m ago"
    if age < 86400:
        return f"{age // 3600}h ago"
    return f"{age // 86400}d ago"


class ProactiveManager:
    def __init__(self, store, clock=time.time, max_age_seconds: float = DEFAULT_RELAY_MAX_AGE_SECONDS) -> None:
        self.store, self.clock = store, clock
        self.max_age_seconds = max(60.0, float(max_age_seconds))
        self.last_spoken = 0.0

    def _muted_until(self) -> float:
        """Mute deadline; a corrupt/non-numeric value counts as expired."""
        try:
            muted = self.store.rows('SELECT value FROM wa_settings WHERE key=?', ('alerts_muted_until',))
            return float(muted[0]['value']) if muted else 0.0
        except (TypeError, ValueError, IndexError, KeyError):
            return 0.0

    def _prune_stale_and_handled(self, now: float) -> float:
        """Consume stale alerts and messages the owner already saw or replied to."""
        cutoff = now - self.max_age_seconds
        with self.store.lock, self.store.db:
            # 1. Suppress alerts older than the freshness window so restarts never replay old backlog.
            self.store.db.execute(
                "UPDATE wa_alerts SET delivered_at=? "
                "WHERE delivered_at IS NULL AND acknowledged_at IS NULL "
                "AND COALESCE((SELECT NULLIF(m.timestamp, 0) FROM wa_messages m WHERE m.message_id=wa_alerts.message_id), created_at) < ?",
                (now, cutoff),
            )
            # 2. Suppress alerts if the owner has already read past or manually replied after the message.
            self.store.db.execute(
                "UPDATE wa_alerts SET delivered_at=? "
                "WHERE delivered_at IS NULL AND acknowledged_at IS NULL AND EXISTS ("
                "  SELECT 1 FROM wa_messages m JOIN wa_chats c ON c.chat_id=m.chat_id "
                "  WHERE m.message_id=wa_alerts.message_id AND ("
                "    m.seen_at IS NOT NULL "
                "    OR COALESCE(NULLIF(m.timestamp, 0), m.received_at, 0) <= COALESCE(c.read_through, 0) "
                "    OR (COALESCE(c.last_manual_owner_message_at, 0) > 0 AND COALESCE(NULLIF(m.timestamp, 0), m.received_at, 0) <= c.last_manual_owner_message_at) "
                "    OR EXISTS ("
                "      SELECT 1 FROM wa_messages r "
                "      WHERE r.chat_id=m.chat_id AND r.direction='outgoing' "
                "      AND COALESCE(r.ai_generated, 0)=0 AND COALESCE(NULLIF(r.timestamp, 0), r.received_at, 0) > COALESCE(NULLIF(m.timestamp, 0), m.received_at, 0)"
                "    )"
                "  )"
                ")",
                (now,),
            )
            # 3. Mark stale or already-replied incoming messages consumed for inbox announcements.
            self.store.db.execute(
                "UPDATE wa_messages SET notified_at=? "
                "WHERE direction='incoming' AND notified_at IS NULL AND ("
                "  COALESCE(NULLIF(timestamp, 0), received_at, 0) < ? "
                "  OR EXISTS ("
                "    SELECT 1 FROM wa_messages r "
                "    WHERE r.chat_id=wa_messages.chat_id AND r.direction='outgoing' "
                "    AND COALESCE(r.ai_generated, 0)=0 AND COALESCE(NULLIF(r.timestamp, 0), r.received_at, 0) > COALESCE(NULLIF(wa_messages.timestamp, 0), wa_messages.received_at, 0)"
                "  )"
                ")",
                (now, cutoff),
            )
        return cutoff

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
        if self._muted_until() > now:
            return None
        cutoff = self._prune_stale_and_handled(now)
        relays = self.store.rows(
            "SELECT a.alert_id,m.text,m.timestamp,a.created_at,c.title,a.score,a.reason FROM wa_alerts a "
            "JOIN wa_messages m ON m.message_id=a.message_id "
            "JOIN wa_chats c ON c.chat_id=a.chat_id "
            "WHERE (a.notify_owner=1 OR a.score>=85) "
            "AND a.delivered_at IS NULL AND a.acknowledged_at IS NULL "
            "AND c.mode!='paused' "
            "AND COALESCE(NULLIF(m.timestamp, 0), a.created_at) >= ? "
            "ORDER BY a.score DESC,a.created_at DESC LIMIT 5",
            (cutoff,),
        )
        if relays:
            count = len(relays)
            from services.messaging.conversation import is_pass_along_call_request
            if count == 1 and is_pass_along_call_request(relays[0].get('text') or ''):
                age_label = _format_age(now - float(relays[0].get('timestamp') or relays[0].get('created_at') or now))
                summary = f"Sir, {relays[0]['title']} asked you to call them ({age_label})."
            else:
                # LIMIT 5 caps the batch, not the total pending count.
                count_label = "at least 5" if count >= 5 else str(count)
                summary = f"Sir, you have {count_label} recent urgent WhatsApp message{'s' if count != 1 else ''}."
            announcements = []
            for row in relays:
                msg_ts = float(row.get('timestamp') or row.get('created_at') or now)
                age_label = _format_age(now - msg_ts)
                ctx = f" - {row['reason']}" if row.get('reason') else ""
                announcements.append(f"{row['title']} ({age_label}, urgent{ctx}): {row['text'][:900]}")
            return {'kind': 'relay', 'platform': 'whatsapp', 'ids': [row['alert_id'] for row in relays],
                    'summary': summary,
                    'announcement': '\n'.join(announcements)}
        if instagram_store is not None:
            ig_relays = instagram_store.next_pending_alerts(limit=5, max_age_seconds=self.max_age_seconds)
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
        if self._muted_until() <= now:
            # Global auto is quiet even if the owner manually took over one chat.
            # Only explicit pass-along requests and urgency reach the voice path.
            if self.store.global_mode() == 'auto':
                # Consume previews NOW (auto + manual + group chats) so
                # stopping auto cannot replay this backlog as new inbox items.
                with self.store.lock, self.store.db:
                    self.store.db.execute(
                        "UPDATE wa_messages SET notified_at=? WHERE direction='incoming' AND notified_at IS NULL "
                        "AND (chat_id IN (SELECT chat_id FROM wa_chats WHERE mode IN ('auto','manual')) "
                        "OR chat_id IN (SELECT chat_id FROM wa_chats WHERE chat_type='group'))", (now,))
                return None
            # Auto mode handles the conversation quietly. Mark those previews
            # consumed locally so stopping auto cannot announce an old backlog.
            with self.store.lock, self.store.db:
                self.store.db.execute("UPDATE wa_messages SET notified_at=? WHERE direction='incoming' AND notified_at IS NULL AND chat_id IN (SELECT chat_id FROM wa_chats WHERE mode='auto')", (now,))
                self.store.db.execute("UPDATE wa_messages SET notified_at=? WHERE direction='incoming' AND notified_at IS NULL AND (seen_at IS NOT NULL OR timestamp<=(SELECT COALESCE(read_through,0) FROM wa_chats WHERE wa_chats.chat_id=wa_messages.chat_id))", (now,))
            messages = self.store.rows("SELECT m.message_id,m.text,c.title FROM wa_messages m JOIN wa_chats c ON c.chat_id=m.chat_id WHERE m.direction='incoming' AND m.notified_at IS NULL AND (m.seen_at IS NULL AND COALESCE(NULLIF(m.timestamp, 0), m.received_at, 0) > c.read_through) AND c.mode IN ('observe','manual') ORDER BY m.received_at LIMIT 10")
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
        if item.get('platform') == 'instagram' and instagram_store is not None:
            instagram_store.mark_alerts_delivered(item['ids'])
            self.last_spoken = self.clock()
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
        self.last_spoken = self.clock()
