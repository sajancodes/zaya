"""Chat simulation and emotional contact intelligence for Zaya WhatsApp.

Maintains live simulated chat environments with full conversational timelines,
kinship/emotional profiling, persistent contact memory, and live seen/unseen state.
"""
from __future__ import annotations
import datetime
import json
import logging
import time
from typing import Any
from services.whatsapp.models import validate_chat_id
from services.whatsapp.store import WhatsAppStore

logger = logging.getLogger('zaya.whatsapp.simulation')

# Standard kinship and emotional mappings in Nepali, South Asian, and global contexts
KINSHIP_MAP = {
    'didi': {
        'kinship': 'didi',
        'relationship': 'elder sister',
        'emotional_tone': 'warm, familial, loving, respectful sibling kinship',
        'culture_notes': 'In Nepali culture, Didi is an elder sister figure deserving deep affection, family loyalty, and respectful warmth.',
    },
    'dada': {
        'kinship': 'dada',
        'relationship': 'elder brother',
        'emotional_tone': 'warm, respectful, protective brotherhood',
        'culture_notes': 'In Nepali culture, Dada is an elder brother figure, respected and close.',
    },
    'dai': {
        'kinship': 'dai',
        'relationship': 'elder brother',
        'emotional_tone': 'warm, respectful, brotherhood',
        'culture_notes': 'Synonymous with Dada (elder brother).',
    },
    'bhai': {
        'kinship': 'bhai',
        'relationship': 'younger brother',
        'emotional_tone': 'affectionate, caring, guiding, fraternal',
        'culture_notes': 'Younger brother; addressed with warmth and casual guidance.',
    },
    'bahini': {
        'kinship': 'bahini',
        'relationship': 'younger sister',
        'emotional_tone': 'affectionate, protective, sisterly',
        'culture_notes': 'Younger sister; addressed with gentle care.',
    },
    'aunty': {
        'kinship': 'aunty',
        'relationship': 'aunt / family elder',
        'emotional_tone': 'polite, courteous, familial respect',
        'culture_notes': 'Respected maternal or paternal family elder.',
    },
    'uncle': {
        'kinship': 'uncle',
        'relationship': 'uncle / family elder',
        'emotional_tone': 'polite, courteous, respectful',
        'culture_notes': 'Respected elder.',
    },
    'mom': {
        'kinship': 'mom',
        'relationship': 'mother',
        'emotional_tone': 'deeply loving, filial, utmost respect and care',
        'culture_notes': 'Mother.',
    },
    'dad': {
        'kinship': 'dad',
        'relationship': 'father',
        'emotional_tone': 'deeply loving, filial, respect',
        'culture_notes': 'Father.',
    },
    'friend': {
        'kinship': 'friend',
        'relationship': 'close friend',
        'emotional_tone': 'informal, humorous, trusting, candid',
        'culture_notes': 'Friend/peer; casual and friendly communication.',
    },
}


def infer_kinship_from_text(title: str, text: str = '') -> dict | None:
    """Detect if title or text conveys a known kinship or relationship term."""
    combined = f"{title} {text}".lower()
    for term, meta in KINSHIP_MAP.items():
        # Match standalone word boundary
        import re
        if re.search(rf'\b{re.escape(term)}\b', combined):
            return meta
    return None


class ChatSimulator:
    def __init__(self, store: WhatsAppStore) -> None:
        self.store = store

    def _resolve_chat_id(self, chat_id: str) -> str:
        chat_id = str(chat_id or '').strip()
        if not chat_id:
            raise ValueError('Chat ID or contact name is required.')
        if '@' in chat_id:
            try:
                return self.store.canonical_chat(chat_id)
            except Exception:
                return chat_id
        val_lower = chat_id.lower()
        rows = self.store.rows('''
            SELECT c.chat_id, c.title, co.display_name, co.saved_name, co.push_name, co.kinship, co.aliases_json, c.last_message_at
            FROM wa_chats c
            LEFT JOIN wa_contacts co ON co.contact_id = c.chat_id
        ''')
        # 1. Kinship match (e.g. 'didi', 'dada')
        kinship_matches = [r for r in rows if (r.get('kinship') or '').strip().lower() == val_lower]
        if len(kinship_matches) == 1:
            return kinship_matches[0]['chat_id']
        if len(kinship_matches) > 1:
            exact_match = [r for r in kinship_matches if (r.get('saved_name') or '').strip().lower() == val_lower or (r.get('display_name') or '').strip().lower() == val_lower]
            if len(exact_match) == 1:
                return exact_match[0]['chat_id']
            kinship_matches.sort(key=lambda x: float(x.get('last_message_at') or 0.0), reverse=True)
            return kinship_matches[0]['chat_id']

        # 2. Aliases match
        for r in rows:
            if r.get('aliases_json'):
                try:
                    aliases = json.loads(r['aliases_json'])
                    if isinstance(aliases, list) and any(str(a).strip().lower() == val_lower for a in aliases):
                        return r['chat_id']
                except Exception:
                    pass
        # 3. Exact saved_name, title, or display_name match
        for r in rows:
            if (r.get('saved_name') or '').strip().lower() == val_lower:
                return r['chat_id']
            if (r.get('display_name') or '').strip().lower() == val_lower:
                return r['chat_id']
            if (r.get('title') or '').strip().lower() == val_lower:
                return r['chat_id']
            if (r.get('push_name') or '').strip().lower() == val_lower:
                return r['chat_id']
        # 4. Fallback to canonical_chat
        return self.store.canonical_chat(chat_id)

    def get_contact_profile(self, chat_id: str) -> dict:
        """Fetch contact profile with emotional relationship and notes."""
        chat_id = self._resolve_chat_id(chat_id)
        rows = self.store.rows('SELECT * FROM wa_contacts WHERE contact_id=?', (chat_id,))
        chat_rows = self.store.rows('SELECT title, last_message_at, mode FROM wa_chats WHERE chat_id=?', (chat_id,))
        title = chat_rows[0]['title'] if chat_rows else chat_id

        if not rows:
            # Create stub contact row
            inferred = infer_kinship_from_text(title)
            kinship = inferred['kinship'] if inferred else ''
            relationship = inferred['relationship'] if inferred else ''
            tone = inferred['emotional_tone'] if inferred else ''
            aliases = [kinship] if kinship else []
            with self.store.lock, self.store.db:
                self.store.db.execute(
                    'INSERT OR IGNORE INTO wa_contacts(contact_id, display_name, kinship, relationship, emotional_tone, aliases_json) VALUES(?,?,?,?,?,?)',
                    (chat_id, title, kinship, relationship, tone, json.dumps(aliases))
                )
            rows = self.store.rows('SELECT * FROM wa_contacts WHERE contact_id=?', (chat_id,))

        contact = dict(rows[0])
        # Auto-infer if kinship is empty but title has clues
        if contact.get('name_verified') and not contact.get('kinship'):
            inferred = infer_kinship_from_text(contact.get('saved_name') or '')
            if inferred:
                contact['kinship'] = inferred['kinship']
                contact['relationship'] = contact.get('relationship') or inferred['relationship']
                contact['emotional_tone'] = contact.get('emotional_tone') or inferred['emotional_tone']
                aliases = self._parse_aliases(contact.get('aliases_json'))
                if inferred['kinship'] not in aliases:
                    aliases.append(inferred['kinship'])
                with self.store.lock, self.store.db:
                    self.store.db.execute(
                        'UPDATE wa_contacts SET kinship=?, relationship=?, emotional_tone=?, aliases_json=? WHERE contact_id=?',
                        (contact['kinship'], contact['relationship'], contact['emotional_tone'], json.dumps(aliases), chat_id)
                    )

        # Parse aliases
        contact['aliases'] = self._parse_aliases(contact.get('aliases_json'))
        contact['saved_name'] = contact.get('saved_name') or ''
        contact['push_name'] = contact.get('push_name') or ''
        return contact

    def _parse_aliases(self, raw: Any) -> list[str]:
        if isinstance(raw, list):
            return [str(a).lower() for a in raw]
        if isinstance(raw, str) and raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(a).lower() for a in parsed]
            except Exception:
                pass
        return []

    def update_contact_profile(
        self,
        chat_id: str,
        *,
        relationship: str = '',
        kinship: str = '',
        emotional_tone: str = '',
        notes: str = '',
        aliases: list[str] | None = None
    ) -> dict:
        """Update and persist emotional relationship, kinship, aliases, and memory."""
        chat_id = self._resolve_chat_id(chat_id)
        current = self.get_contact_profile(chat_id)

        kinship = (kinship or current.get('kinship') or '').strip().lower()
        if kinship and kinship in KINSHIP_MAP and not relationship:
            relationship = KINSHIP_MAP[kinship]['relationship']
            if not emotional_tone:
                emotional_tone = KINSHIP_MAP[kinship]['emotional_tone']

        relationship = relationship or current.get('relationship', '')
        emotional_tone = emotional_tone or current.get('emotional_tone', '')
        notes = notes if notes != '' else current.get('notes', '')

        merged_aliases = set(current.get('aliases', []))
        if aliases:
            merged_aliases.update([a.strip().lower() for a in aliases if a.strip()])
        if kinship:
            merged_aliases.add(kinship)

        with self.store.lock, self.store.db:
            self.store.db.execute(
                'UPDATE wa_contacts SET kinship=?, relationship=?, emotional_tone=?, notes=?, aliases_json=? WHERE contact_id=?',
                (kinship, relationship, emotional_tone, notes, json.dumps(list(merged_aliases)), chat_id)
            )

        return self.get_contact_profile(chat_id)

    def simulate(self, chat_id: str, limit: int = 50, mark_as_seen: bool = False) -> dict:
        """Simulate real-time chat screen, emotional dynamic, history, and seen state."""
        chat_id = self._resolve_chat_id(chat_id)
        chat_row = self.store.chat(chat_id)
        profile = self.get_contact_profile(chat_id)

        # If requested or reviewing the chat simulation, mark messages seen
        if mark_as_seen:
            self.store.mark_read(chat_id)
            chat_row = self.store.chat(chat_id)

        raw_messages = self.store.conversation(chat_id, limit=limit)
        # Sort oldest first for natural timeline simulation
        raw_messages.reverse()

        messages = []
        last_incoming_time = 0.0
        last_outgoing_time = 0.0
        latest_text = ''
        unseen_in_chat = 0

        for r in raw_messages:
            msg = dict(r)
            ts = float(msg.get('timestamp') or 0.0)
            is_out = msg.get('direction') == 'outgoing'
            if is_out:
                last_outgoing_time = max(last_outgoing_time, ts)
            else:
                last_incoming_time = max(last_incoming_time, ts)
                if not msg.get('seen'):
                    unseen_in_chat += 1

            latest_text = msg.get('text', '')
            try:
                time_str = datetime.datetime.fromtimestamp(ts).strftime('%b %d, %I:%M %p')
            except Exception:
                time_str = str(ts)

            saved_name = profile.get('saved_name') or ''
            push_name = profile.get('push_name') or ''
            display_name = profile.get('display_name') or ''
            if saved_name and push_name and saved_name.lower() != push_name.lower():
                contact_label = f"{saved_name} ({push_name})"
            else:
                contact_label = saved_name or display_name or 'Contact'

            msg['formatted_time'] = time_str
            msg['sender_label'] = 'Sajan' if is_out else contact_label
            messages.append(msg)

        who_spoke_last = 'owner' if last_outgoing_time >= last_incoming_time else 'contact'
        awaiting_reply = (who_spoke_last == 'contact')
        seen_by_owner = (unseen_in_chat == 0)

        # Derive active conversation topic and context
        active_topic = self._summarize_topic(messages)

        # Build screen visualization
        screen = self._render_screen(profile, chat_row, messages, active_topic, awaiting_reply, seen_by_owner)

        return {
            'chat_id': chat_id,
            'title': chat_row.get('title') or chat_id,
            'contact': {
                'display_name': profile.get('display_name'),
                'saved_name': profile.get('saved_name'),
                'push_name': profile.get('push_name'),
                'kinship': profile.get('kinship'),
                'relationship': profile.get('relationship'),
                'emotional_tone': profile.get('emotional_tone'),
                'notes': profile.get('notes'),
                'aliases': profile.get('aliases', []),
            },
            'state': {
                'seen_by_owner': seen_by_owner,
                'unseen_count': unseen_in_chat,
                'awaiting_owner_reply': awaiting_reply,
                'who_spoke_last': who_spoke_last,
                'last_message_at': chat_row.get('last_message_at'),
                'last_manual_owner_message_at': chat_row.get('last_manual_owner_message_at'),
                'active_topic': active_topic,
            },
            'messages_count': len(messages),
            'messages': messages,
            'screen_simulation': screen,
        }

    def _summarize_topic(self, messages: list[dict]) -> str:
        if not messages:
            return 'No message history observed.'
        recent = messages[-5:]
        snippets = [f"{m['sender_label']}: {m['text'][:60]}" for m in recent if m.get('text')]
        return ' | '.join(snippets) if snippets else 'Recent message exchange'

    def _render_screen(
        self,
        profile: dict,
        chat: dict,
        messages: list[dict],
        topic: str,
        awaiting_reply: bool,
        seen_by_owner: bool
    ) -> str:
        saved_name = profile.get('saved_name') or ''
        push_name = profile.get('push_name') or ''
        display_name = profile.get('display_name') or chat.get('title') or 'Contact'
        if saved_name and push_name and saved_name.lower() != push_name.lower():
            name = f"{saved_name} ({push_name})"
        else:
            name = saved_name or display_name
        kinship = f" [{profile['kinship'].upper()}]" if profile.get('kinship') else ""
        rel = profile.get('relationship') or 'Direct Contact'
        tone = profile.get('emotional_tone') or 'Standard'

        header = [
            f"==================== CHAT SIMULATION: {name}{kinship} ====================",
            f"Relationship: {rel} | Tone: {tone}",
            f"Seen by Sajan: {'Yes (Seen)' if seen_by_owner else 'No (Unseen incoming messages)'} | Awaiting Sajan's Reply: {'Yes' if awaiting_reply else 'No'}",
            "----------------------------------------------------------------------",
        ]

        body = []
        for m in messages:
            time_tag = m.get('formatted_time', '')
            sender = m['sender_label']
            text = m.get('text', '')
            seen_indicator = "✓✓ (seen)" if m.get('seen') else "✓ (unseen)"
            if m.get('direction') == 'outgoing':
                body.append(f"[{time_tag}] [YOU/Sajan]: {text}  {seen_indicator}")
            else:
                body.append(f"[{time_tag}] [{sender}]: {text}  {seen_indicator}")

        footer = [
            "----------------------------------------------------------------------",
            f"Active Context Thread: {topic}",
            "======================================================================",
        ]

        return "\n".join(header + (body if body else ["(No message history recorded yet)"]) + footer)

    def simulate_all(self, limit_per_chat: int = 50, mark_as_seen: bool = False) -> dict:
        """Simulate real-time chat histories for all observed chats."""
        active_chats = self.store.rows('''
            SELECT c.chat_id, count(m.message_id) AS msg_count
            FROM wa_chats c
            JOIN wa_messages m ON m.chat_id = c.chat_id
            GROUP BY c.chat_id
            HAVING msg_count > 0
            ORDER BY c.last_message_at DESC
        ''')
        simulations = []
        screens = []
        total_msgs = 0
        for row in active_chats:
            sim = self.simulate(row['chat_id'], limit=limit_per_chat, mark_as_seen=mark_as_seen)
            simulations.append(sim)
            screens.append(sim['screen_simulation'])
            total_msgs += sim['messages_count']

        combined = "\n\n" + ("\n\n" + "="*70 + "\n\n").join(screens)
        return {
            'total_chats': len(simulations),
            'total_messages': total_msgs,
            'chats': simulations,
            'combined_simulation': combined,
        }

    def mark_all_seen(self, through: float | None = None) -> dict:
        """Mark all observed messages across all chats as seen."""
        through = through or time.time()
        chats = self.store.rows('SELECT chat_id FROM wa_chats')
        updated = 0
        with self.store.lock, self.store.db:
            for c in chats:
                cid = c['chat_id']
                self.store._mark_read_through(cid, through)
                updated += 1
        return {'status': 'success', 'updated_chats': updated, 'seen_through': through}
