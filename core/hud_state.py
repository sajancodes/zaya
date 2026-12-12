"""Human-readable activity labels derived from runtime events."""
TOOLS = {'git_control': 'Git operation', 'github_control': 'GitHub operation', 'terminal_exec': 'Terminal task',
         'whatsapp': 'WhatsApp', 'runtime_status': 'Checking task state',
         'system_diagnostics': 'Checking capabilities', 'browser_control': 'Browser task'}
STATES = {'waiting_confirmation': 'awaiting your confirmation',
          'waiting_clarification': 'needs clarification',
          'waiting_external': 'awaiting verification',
          'executing': 'working', 'verifying': 'verifying', 'completed': 'completed',
          'failed': 'failed', 'cancelled': 'cancelled', 'paused': 'paused', 'created': 'starting',
          'standby': 'standby'}


def label(event: dict) -> str | None:
    if event.get('event') == 'zaya.standby.entered':
        return 'Standby · listening for Zaya'
    if event.get('event') == 'zaya.standby.exited':
        return 'Online · ready'
    if event['event'].startswith('task.'):
        task = event.get('task', {})
        name = str(task.get('active_step') or task.get('goal') or 'Task')
        return f"{TOOLS.get(name, name.replace('_', ' ').capitalize())} · {STATES.get(task.get('state'), task.get('state', 'working'))}"
    if event['event'] == 'whatsapp.mode.changed':
        mode = event.get('mode', 'observe')
        if mode == 'auto':
            return 'WhatsApp auto · listening' if event.get('feed_ready') else 'WhatsApp auto · awaiting complete feed'
        return f'WhatsApp · {mode}'
    return None
