"""Reproducible Phase 13/14 acceptance benchmark runner for Zaya."""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.conversational_gate import ConversationalGate, GateState, SpeechSignals
from core.execution_policy import TRUST_EXTERNAL_MESSAGE, TRUST_LOCAL_OWNER
from core.executive_brain import ExecutiveBrain, ExecutiveRequest
from memory.unified_memory import UnifiedMemoryService
from services.messaging import MessageState, MessagingCoordinator, PlatformIdentity


def run_conversation_eval() -> dict:
    gate = ConversationalGate()
    unrelated = [
        SpeechSignals(asr_text="He said we should ship tomorrow", asr_confidence=0.9, device_directed_score=0.2, in_meeting=True, timestamp=1.0),
        SpeechSignals(asr_text="Everyone on the call can you hear me", asr_confidence=0.9, device_directed_score=0.25, in_meeting=True, timestamp=2.0),
        SpeechSignals(asr_text="Pass the salt please", asr_confidence=0.85, device_directed_score=0.1, media_playing=True, timestamp=3.0),
        SpeechSignals(asr_text="Open the door for the delivery", asr_confidence=0.85, device_directed_score=0.15, media_playing=True, timestamp=4.0),
        SpeechSignals(asr_text="I told him yesterday about the bug", asr_confidence=0.9, device_directed_score=0.2, timestamp=5.0),
    ]
    suppressed = sum(1 for s in unrelated if not gate.evaluate(s).should_respond)

    direct = [
        SpeechSignals(asr_text="Hey Zaya what time is it", asr_confidence=0.95, wake_word_confidence=0.92, device_directed_score=0.9, timestamp=20.0),
        SpeechSignals(asr_text="Zaya open terminal", asr_confidence=0.95, wake_word_confidence=0.9, device_directed_score=0.88, timestamp=40.0),
        SpeechSignals(asr_text="Jarvis check CPU", asr_confidence=0.93, wake_word_confidence=0.88, device_directed_score=0.85, timestamp=60.0),
        SpeechSignals(asr_text="Zaya mute volume", asr_confidence=0.94, wake_word_confidence=0.91, device_directed_score=0.9, timestamp=80.0),
    ]
    recognized = sum(1 for s in direct if gate.evaluate(s).is_addressed)

    gate.transition(GateState.SPEAKING, now=100.0)
    echo_suppressed = not gate.evaluate(
        SpeechSignals(asr_text="Sure, muting now", asr_confidence=0.9, echo_similarity=0.85, playback_active=True, timestamp=100.3)
    ).should_respond

    return {
        "unrelated_suppression_rate": f"{suppressed}/{len(unrelated)} ({100*suppressed/len(unrelated):.1f}%)",
        "direct_recognition_rate": f"{recognized}/{len(direct)} ({100*recognized/len(direct):.1f}%)",
        "echo_suppressed": echo_suppressed,
    }


def run_memory_eval() -> dict:
    mem = UnifiedMemoryService(":memory:")
    tz = timezone(timedelta(hours=5, minutes=45))
    ref = datetime(2026, 12, 4, 10, 0, tzinfo=tz)
    try:
        mem.learn_from_interaction("I ate a sandwich yesterday.", reference_dt=ref)
        mem.learn_from_interaction("My favorite editor is VS Code.", reference_dt=ref)
        mem.learn_from_interaction("Actually my favorite editor is Neovim.", reference_dt=ref)
        secret_ids = mem.learn_from_interaction("My token is sk-proj-abcdefghijklmnopqrstuvwxyz1234567890.", reference_dt=ref)

        latencies = []
        t0 = time.perf_counter()
        r_sandwich = mem.retrieve("What did I eat yesterday?", reference_dt=ref)
        latencies.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        r_editor = mem.retrieve("favorite editor", reference_dt=ref)
        latencies.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        r_live = mem.retrieve("What is my current CPU usage right now?", reference_dt=ref)
        latencies.append((time.perf_counter() - t0) * 1000.0)

        return {
            "temporal_sandwich_recall": any("sandwich" in i["content"].lower() for i in r_sandwich["items"]),
            "correction_latest_only": len(r_editor["items"]) == 1 and "Neovim" in r_editor["items"][0]["content"],
            "sensitive_data_stored": len(secret_ids),
            "live_telemetry_abstained": r_live["abstain"] is True,
            "retrieval_max_ms": round(max(latencies), 3),
        }
    finally:
        mem.close()


def run_messaging_and_security_eval() -> dict:
    coord = MessagingCoordinator(":memory:")
    brain = ExecutiveBrain(reflex_fn=lambda t: "ok" if t == "ping" else None)
    try:
        ident = PlatformIdentity("whatsapp", "acct1", "c1", "u1", "m1")
        acc1, rev = coord.ingest_message(ident, text="hello")
        acc2, _ = coord.ingest_message(ident, text="hello")  # duplicate webhook

        # Crash during SENDING -> recover -> reconcile -> no duplicate send
        coord.begin_generation("whatsapp", "acct1", "m1", rev)
        coord.record_decision("whatsapp", "acct1", "m1", expected_revision=rev, should_reply=True, reply_text="hi")
        coord.begin_send("whatsapp", "acct1", "m1", expected_revision=rev)
        rec = coord.recover_on_restart()
        reconciled = coord.reconcile_delivery("whatsapp", "acct1", "m1", lambda: "prov_99")

        # Security: external contact cannot invoke reflex/tools
        denied = brain.handle(ExecutiveRequest("sec_1", "ping", principal_id="contact_1", trust_level=TRUST_EXTERNAL_MESSAGE))
        t0 = time.perf_counter()
        ok = brain.handle(ExecutiveRequest("own_1", "ping", principal_id="owner_sajan", trust_level=TRUST_LOCAL_OWNER))
        reflex_ms = (time.perf_counter() - t0) * 1000.0

        return {
            "duplicate_webhook_suppressed": acc1 and not acc2,
            "restart_uncertain_recovered": rec["uncertain_sending"] == 1 and reconciled == MessageState.SUBMITTED,
            "unauthorized_contact_denied": denied.status == "denied",
            "reflex_routing_ms": round(reflex_ms, 3),
            "reflex_ok": ok.status == "completed",
        }
    finally:
        coord.close()


def main() -> int:
    report = {
        "conversation": run_conversation_eval(),
        "memory": run_memory_eval(),
        "messaging_security": run_messaging_and_security_eval(),
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
