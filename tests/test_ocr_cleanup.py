import gzip
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from velikie_opisi_mcp import ocr_cleanup as cleanup


class CleanupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.enterContext(patch.object(cleanup, "root", return_value=self.root))
        self.worker = str(uuid.uuid4())
        self.brain = self.root / "brain" / self.worker
        self.image = self.brain / ".user_uploaded" / "uploaded_media_0_123.jpg"
        self.image.parent.mkdir(parents=True)
        self.image.touch()
        self.pending = dict(workers=[self.worker], batch_id="one", targets=[3, 4])

    def test_only_matching_complete_receipt_removes_media(self):
        single = self.image.with_name("uploaded_media_123.jpg")
        single.touch()
        other = self.image.with_name("uploaded_media_backup.jpg")
        other.touch()
        step = self.brain / ".system_generated/logs/media/step_1_media_2.jpg"
        step.parent.mkdir(parents=True)
        step.touch()
        for receipt in [{}, dict(batch_id="two", accepted_image_ids=[3, 4]),
                        dict(batch_id="one", accepted_image_ids=[3]),
                        dict(batch_id="one", accepted_image_ids=[3, 4], retry=[4])]:
            cleanup.release(self.pending, receipt)
            self.assertTrue(self.image.exists() and single.exists() and step.exists())
        cleanup.release(self.pending, dict(batch_id="one", accepted_image_ids=[4, 3]))
        self.assertFalse(self.image.exists() or single.exists() or step.exists())
        self.assertTrue(other.exists())

    def test_review(self):
        self.pending.update(review=True)
        cleanup.release(self.pending, dict(batch_id="one", complete=False))
        self.assertTrue(self.image.exists())
        cleanup.release(self.pending, dict(batch_id="one", complete=True))
        self.assertFalse(self.image.exists())

    def test_linked_worker(self):
        link = self.brain.parent / str(uuid.uuid4())
        try:
            link.symlink_to(self.brain, target_is_directory=True)
        except OSError:
            self.skipTest("symlink unavailable")
        self.pending.update(workers=[link.name])
        cleanup.release(self.pending, dict(batch_id="one", accepted_image_ids=[3, 4]))
        self.assertTrue(self.image.exists())

    def test_rotation(self):
        logs = self.root / "log"
        logs.mkdir()
        old = logs / "acp-server-20260101_123456-34.log"
        active = logs / "cli-20260101_123456.log"
        fresh = logs / "cli-20260102_123456.log"
        unrelated = logs / "manual.log.gz"
        fresh.touch()
        now = time.time()
        for path in old, active, unrelated:
            path.write_bytes(b"diagnostic")
            os.utime(path, (now, now - 8 * 86400))
        self.enterContext(patch.object(cleanup, "open_logs", return_value={str(active)}))
        with patch.object(os, "link", side_effect=OSError):
            cleanup.rotate()
        self.assertTrue(old.exists())
        cleanup.rotate()
        self.assertFalse(old.exists())
        archive = old.with_suffix(".log.gz")
        cleanup.rotate()
        self.assertEqual(gzip.decompress(archive.read_bytes()), b"diagnostic")
        os.utime(archive, (now, now - 7 * 86400))
        cleanup.rotate()
        self.assertFalse(archive.exists())
        self.assertTrue(all(p.exists() for p in (active, fresh, unrelated)))
