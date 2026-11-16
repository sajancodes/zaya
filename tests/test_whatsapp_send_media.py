import os
import shutil
import tempfile
import time
import zipfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.execution_policy import set_trust, TRUST_LOCAL_OWNER
from services.whatsapp.models import validate_chat_id
from services.whatsapp.store import WhatsAppStore
from services.whatsapp.hermes_adapter import HermesAdapter
from services.whatsapp.service import WhatsAppService
from actions.whatsapp import whatsapp
from actions.send_message import send_message


class WhatsAppSendMediaTests(unittest.TestCase):
    def setUp(self):
        set_trust(TRUST_LOCAL_OWNER)
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.temp_dir, ignore_errors=True))

        # Create sample files
        self.sample_txt = Path(self.temp_dir) / "notes.txt"
        self.sample_txt.write_text("Hello from notes!", encoding="utf-8")

        self.sample_img = Path(self.temp_dir) / "photo.png"
        self.sample_img.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 20)

        # Create sample folder with subfiles
        self.sample_folder = Path(self.temp_dir) / "project_folder"
        self.sample_folder.mkdir(parents=True, exist_ok=True)
        (self.sample_folder / "file1.txt").write_text("File 1 content", encoding="utf-8")
        sub = self.sample_folder / "sub"
        sub.mkdir(parents=True, exist_ok=True)
        (sub / "file2.json").write_text('{"key": "value"}', encoding="utf-8")

    def test_resolve_media_path_file(self):
        resolved, is_temp, name = WhatsAppService.resolve_media_path(str(self.sample_txt))
        self.assertEqual(resolved, self.sample_txt.resolve())
        self.assertFalse(is_temp)
        self.assertEqual(name, "notes.txt")

    def test_resolve_media_path_folder_zips_automatically(self):
        resolved, is_temp, name = WhatsAppService.resolve_media_path(str(self.sample_folder))
        self.assertTrue(is_temp)
        self.assertEqual(name, "project_folder.zip")
        self.assertTrue(resolved.exists())
        self.assertTrue(zipfile.is_zipfile(resolved))

        # Verify contents of zip
        with zipfile.ZipFile(resolved, "r") as zf:
            namelist = zf.namelist()
            self.assertIn("file1.txt", namelist)
            self.assertTrue(any("sub" in n and "file2.json" in n for n in namelist))
            self.assertEqual(zf.read("file1.txt").decode("utf-8"), "File 1 content")

        # Cleanup temp file
        resolved.unlink(missing_ok=True)

    def test_resolve_media_path_nonexistent_raises(self):
        with self.assertRaises(FileNotFoundError):
            WhatsAppService.resolve_media_path(Path(self.temp_dir) / "does_not_exist.xyz")

    def test_resolve_media_path_screenshot_finds_recent(self):
        # Create a screenshot file in temp_dir and patch Pictures/Screenshots
        recent_ss = Path(self.temp_dir) / "Screenshot_2026_test.png"
        recent_ss.write_bytes(b"dummy screenshot bytes")
        with patch.object(Path, "home", return_value=Path(self.temp_dir)):
            resolved, is_temp, name = WhatsAppService.resolve_media_path("latest_screenshot")
            self.assertEqual(resolved, recent_ss.resolve())
            self.assertFalse(is_temp)
            self.assertEqual(name, recent_ss.name)

    def test_adapter_send_media_success(self):
        store = WhatsAppStore(":memory:")
        fake_transport = MagicMock()
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = '{"success": true, "messageId": "msg_media_123"}'
        fake_transport.send_media.return_value = mock_proc

        adapter = HermesAdapter(store, transport=fake_transport)
        res = adapter.send_media(
            "9841000000@s.whatsapp.net",
            self.sample_img,
            caption="Here is the picture",
            request_id="req_img_1"
        )
        self.assertEqual(res.status, "success")
        self.assertIn("msg_media_123", res.data["message_id"])

        # Check intent and messages store
        intents = store.rows("SELECT * FROM wa_send_intents WHERE request_id='req_img_1'")
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]["status"], "accepted")
        self.assertEqual(intents[0]["message_id"], "msg_media_123")

        msgs = store.rows("SELECT * FROM wa_messages WHERE message_id='msg_media_123'")
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["direction"], "outgoing")
        self.assertIn("photo.png", msgs[0]["text"])

    def test_adapter_send_media_deduplication(self):
        store = WhatsAppStore(":memory:")
        fake_transport = MagicMock()
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = '{"success": true, "messageId": "msg_dedup_1"}'
        fake_transport.send_media.return_value = mock_proc

        adapter = HermesAdapter(store, transport=fake_transport)
        res1 = adapter.send_media("9841000000@s.whatsapp.net", self.sample_txt, caption="first", request_id="req_dup")
        self.assertEqual(res1.status, "success")

        # Second send with same request_id should deduplicate without calling transport again
        res2 = adapter.send_media("9841000000@s.whatsapp.net", self.sample_txt, caption="first", request_id="req_dup")
        self.assertEqual(res2.status, "success")
        self.assertTrue(res2.data.get("deduplicated"))
        self.assertEqual(fake_transport.send_media.call_count, 1)

    def test_service_send_media_cleans_up_temp_zip_folder(self):
        store = WhatsAppStore(":memory:")
        store.db.execute("INSERT INTO wa_chats (chat_id, title) VALUES ('123@s.whatsapp.net', 'Test Friend')")

        created_zip_path = None
        fake_adapter = MagicMock()
        def mock_adapter_send_media(chat_id, file_path, caption='', request_id='', media_type=None, file_name=None):
            nonlocal created_zip_path
            created_zip_path = Path(file_path)
            self.assertTrue(created_zip_path.exists())
            self.assertTrue(zipfile.is_zipfile(created_zip_path))
            result = MagicMock()
            result.status = "success"
            result.data = {"message_id": "zip_msg_1"}
            return result

        fake_adapter.send_media = mock_adapter_send_media
        fake_adapter.transport = MagicMock()

        service = WhatsAppService(store, adapter=fake_adapter)
        res = service.send_media("Test Friend", self.sample_folder, caption="Project archive")
        self.assertEqual(res.status, "success")
        # Ensure temp zip file was deleted after delivery
        self.assertIsNotNone(created_zip_path)
        self.assertFalse(created_zip_path.exists())

    def test_actions_whatsapp_send_file(self):
        from services.whatsapp.service import get_service
        service = get_service()
        # Mock resolve_chat and adapter
        service.resolve_chat = MagicMock(return_value="12345@s.whatsapp.net")
        mock_send_media = MagicMock()
        mock_res = MagicMock()
        mock_res.status = "success"
        mock_send_media.return_value = mock_res
        service.send_media = mock_send_media

        res = whatsapp({
            "action": "send",
            "chat": "Sushil Dada",
            "file_path": str(self.sample_img),
            "message": "Here is the screenshot"
        })
        self.assertEqual(res.status, "success")
        mock_send_media.assert_called_once_with(
            "Sushil Dada",
            str(self.sample_img),
            caption="Here is the screenshot",
            media_type=None,
            file_name=None,
            request_id=""
        )

    def test_actions_whatsapp_send_picture_alias(self):
        from services.whatsapp.service import get_service
        service = get_service()
        service.resolve_chat = MagicMock(return_value="12345@s.whatsapp.net")
        mock_send_media = MagicMock()
        mock_res = MagicMock()
        mock_res.status = "success"
        mock_send_media.return_value = mock_res
        service.send_media = mock_send_media

        res = whatsapp({
            "action": "send_picture",
            "chat": "Alice",
            "file": str(self.sample_img),
            "caption": "Photo"
        })
        self.assertEqual(res.status, "success")
        mock_send_media.assert_called_once_with(
            "Alice",
            str(self.sample_img),
            caption="Photo",
            media_type="image",
            file_name=None,
            request_id=""
        )

    def test_send_message_routes_whatsapp_file(self):
        from services.whatsapp.service import get_service
        service = get_service()
        mock_send_media = MagicMock()
        mock_res = MagicMock()
        mock_res.status = "success"
        mock_send_media.return_value = mock_res
        service.send_media = mock_send_media

        res = send_message({
            "platform": "whatsapp",
            "receiver": "Sushil Dada",
            "file_path": str(self.sample_txt),
            "message_text": "Check this file"
        })
        self.assertEqual(res.status, "success")
        mock_send_media.assert_called_once_with(
            "Sushil Dada",
            str(self.sample_txt),
            caption="Check this file"
        )


if __name__ == "__main__":
    unittest.main()
