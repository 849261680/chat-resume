"""Exercise backup replication with disposable encrypted fixtures only."""
import tempfile
import unittest
from pathlib import Path

from cryptography.fernet import Fernet

from replica import replicate


class ReplicaTest(unittest.TestCase):
    """No real key, snapshot or cloud directory is accessed."""

    def test_encrypted_roundtrip(self):
        """Replicate only timestamped ciphertext and prune after readback."""
        cipher = Fernet(Fernet.generate_key())
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / 'separate'
            target.mkdir()
            (root / 'backup.key').write_bytes(b'ignored')
            (target / 'unrelated').touch()
            (root / '20260101T235959Z.fernet').symlink_to(root / 'backup.key')
            for n in range(31):
                snapshot = root / f'20260101T0000{n:02}Z.fernet'
                snapshot.write_bytes(cipher.encrypt(str(n).encode()))
                replicate(root, target, cipher.decrypt)
            self.assertEqual(len(list(target.glob('*.fernet'))), 30)
            self.assertEqual(cipher.decrypt((target / snapshot.name).read_bytes()), b'30')
            self.assertFalse((target / 'backup.key').exists())
            self.assertTrue((target / 'unrelated').exists())
            self.assertFalse((target / '20260101T235959Z.fernet').exists())

    def test_upload_must_finish_before_retention(self):
        """Do not remove older copies until the new upload has been acknowledged."""
        cipher = Fernet(Fernet.generate_key())
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / 'cloud'
            target.mkdir()
            for n in range(30):
                (target / f'20260101T0000{n:02}Z.fernet').write_bytes(cipher.encrypt(b'old'))
            for n in (30, 31):
                (root / f'20260101T0000{n:02}Z.fernet').write_bytes(cipher.encrypt(b'new'))
            with self.assertRaises(TimeoutError):
                replicate(root, target, cipher.decrypt, confirm=self.fail_upload)
            self.assertEqual(len(list(target.glob('*.fernet'))), 32)
            seen = []
            replicate(root, target, cipher.decrypt, confirm=seen.extend)
            self.assertEqual(len(seen), 2)
            self.assertEqual(len(list(target.glob('*.fernet'))), 30)

    @staticmethod
    def fail_upload(files):
        """Simulate a local copy awaiting an iCloud acknowledgement."""
        raise TimeoutError()
