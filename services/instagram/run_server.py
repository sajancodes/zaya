"""Standalone runner for Zaya Instagram Service.
Created and developed by Sajan Rai for Zaya.
"""
import logging
import time
import sys
from pathlib import Path

# Add project root to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from services.instagram.service import get_service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

if __name__ == "__main__":
    service = get_service()
    service.start()
    print("=" * 60)
    print("Zaya Instagram Service is LIVE.")
    print("Webhook listening on port 8085 at /webhook/instagram")
    print("=" * 60)
    sys.stdout.flush()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("Stopping Instagram service...")
        service.close()
