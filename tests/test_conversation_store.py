from memory.conversation_store import ConversationStore


def test_search_returns_a_bounded_snippet_containing_a_late_literal_match(tmp_path):
    store = ConversationStore(tmp_path / 'history.db')
    store.append('user', 'x' * 2400 + 'Discount 25%_OFF' + 'y' * 2000)
    store.append('user', 'Discount 25XXOFF should not match')

    rows = store.search('discount 25%_off', limit=5)

    assert len(rows) == 1
    assert 'Discount 25%_OFF' in rows[0]['text']
    assert len(rows[0]['text']) == 2000
