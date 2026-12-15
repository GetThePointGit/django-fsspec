import unittest
from pathlib import Path

import fsspec
import s3fs
from fsspec.implementations.dirfs import DirFileSystem
from fsspec.implementations.memory import MemoryFileSystem

from django_fsspec.utils import build_virtual_hosted_url
from django_fsspec.utils import get_filesystem
from django_fsspec.utils import unwrap_s3_target

tmp_test_path = Path(Path(__file__).parent, "tmp", "test_media")


def _fake_s3fs():
    """A S3FileSystem that never hits the network — path-parsing is pure string logic."""
    return s3fs.S3FileSystem(
        key="x",
        secret="y",
        endpoint_url="https://example.com",
        skip_instance_cache=True,
    )


class TestGetFilesystem(unittest.TestCase):
    def test_with_fs_as_param(self):
        fs = fsspec.filesystem("file")
        self.assertEqual(("file", "local"), fs.protocol)
        fs_out = get_filesystem(fs)
        self.assertEqual(fs_out, fs)

    def test_with_fs_type_and_config(self):
        fs_out = get_filesystem(protocol="local", auto_mkdir=True)
        self.assertEqual(("file", "local"), fs_out.protocol)

    def test_with_relative_path(self):
        fs_out = get_filesystem(
            protocol="local",
            auto_mkdir=True,
            relative_to_path=tmp_test_path,
        )
        self.assertEqual("dir", fs_out.protocol)


class TestUnwrapS3Target(unittest.TestCase):
    """Offline (no network) coverage for unwrap_s3_target's bucket/key split."""

    def test_bare_bucket(self):
        s3 = _fake_s3fs()
        dfs = DirFileSystem(fs=s3, path="my-bucket")
        fs, bucket, key = unwrap_s3_target(dfs, "foo/bar.jpg")
        self.assertIs(fs, s3)
        self.assertEqual(bucket, "my-bucket")
        self.assertEqual(key, "foo/bar.jpg")

    def test_bucket_with_key_prefix(self):
        """Regression test: relative_to_path combining bucket + extra prefix
        segments (e.g. 'tapp-tijhuis-media/media/media') must not leak the
        whole string into `bucket`."""
        s3 = _fake_s3fs()
        dfs = DirFileSystem(fs=s3, path="tapp-tijhuis-media/media/media")
        fs, bucket, key = unwrap_s3_target(dfs, "2223/photos/xxx.jpg")
        self.assertIs(fs, s3)
        self.assertEqual(bucket, "tapp-tijhuis-media")
        self.assertEqual(key, "media/media/2223/photos/xxx.jpg")

    def test_bare_s3_filesystem(self):
        s3 = _fake_s3fs()
        fs, bucket, key = unwrap_s3_target(s3, "my-bucket/foo/bar.jpg")
        self.assertIs(fs, s3)
        self.assertEqual(bucket, "my-bucket")
        self.assertEqual(key, "foo/bar.jpg")

    def test_non_s3_backend_raises(self):
        dfs = DirFileSystem(fs=MemoryFileSystem(), path="/root")
        with self.assertRaises(NotImplementedError):
            unwrap_s3_target(dfs, "foo/bar.jpg")


class TestBuildVirtualHostedUrl(unittest.TestCase):
    def test_bucket_with_key_prefix_produces_well_formed_url(self):
        # Regression test companion to test_bucket_with_key_prefix above:
        # once bucket/key are split correctly, the resulting URL must not
        # contain '/' before the endpoint host.
        s3 = _fake_s3fs()
        url = build_virtual_hosted_url(s3, "tapp-tijhuis-media", "media/media/2223/photos/xxx.jpg")
        self.assertEqual(url, "https://tapp-tijhuis-media.example.com/media/media/2223/photos/xxx.jpg")
        self.assertNotIn("/", url.split("://", 1)[1].split("/", 1)[0])


class TestPresignClientReuse(unittest.TestCase):
    """Regression for fsspec/s3fs#1019 (s3fs 2026.4.0): url() rebuilt the client on every call."""

    def test_url_signed_reuses_s3_client(self):
        from django_fsspec import FsspecStorage

        storage = FsspecStorage(
            storage_config={
                "protocol": "s3",
                "key": "x",
                "secret": "y",
                "endpoint_url": "https://s3.nl-ams.scw.cloud",
                "relative_to_path": "dummy-bucket",
                "skip_instance_cache": True,
            },
        )
        s3_fs, _bucket, _key = storage._resolve_s3_target("x.bin")
        url = storage.url_signed("x.bin", expires=60)
        self.assertIn("dummy-bucket", url)
        client = s3_fs._s3
        self.assertIsNotNone(client)
        for _ in range(5):
            storage.url_signed("x.bin", expires=60)
            self.assertIs(s3_fs._s3, client)


class TestResolveS3TargetTransparent(unittest.TestCase):
    """resolve_s3_target on a transparent overlay: the mode picks the layer.

    Offline: the S3 layers never hit the network; ``exists`` is stubbed.
    """

    def _overlay(self, in_overlay=(), in_base=()):
        """Build an overlay with two S3 layers and stubbed ``exists``.

        Parameters
        ----------
        in_overlay, in_base : iterable of str
            Full ``bucket/key`` paths that exist in that layer.

        Returns
        -------
        tuple of (TransparentFileSystem, S3FileSystem, S3FileSystem)
            The overlay, the writable S3 layer and the base S3 layer.
        """
        from django_fsspec.transparent_fs import TransparentFileSystem

        dev, prod = _fake_s3fs(), _fake_s3fs()
        dev.exists = lambda path, **kwargs: path in set(in_overlay)
        prod.exists = lambda path, **kwargs: path in set(in_base)
        fs = TransparentFileSystem(
            transparent_fs=DirFileSystem(fs=dev, path="dev-bucket"),
            base_fs=DirFileSystem(fs=prod, path="prod-bucket"),
        )
        return fs, dev, prod

    def test_write_always_resolves_to_overlay(self):
        """A file that only exists in the base still resolves to the overlay for writing."""
        fs, dev, _prod = self._overlay(in_base=["prod-bucket/a/b.jpg"])
        s3, bucket, key = fs.resolve_s3_target("a/b.jpg", mode="write")
        self.assertIs(s3, dev)
        self.assertEqual((bucket, key), ("dev-bucket", "a/b.jpg"))

    def test_read_resolves_to_base_when_only_in_base(self):
        fs, _dev, prod = self._overlay(in_base=["prod-bucket/a/b.jpg"])
        s3, bucket, key = fs.resolve_s3_target("a/b.jpg")
        self.assertIs(s3, prod)
        self.assertEqual((bucket, key), ("prod-bucket", "a/b.jpg"))

    def test_read_resolves_to_overlay_when_file_is_there(self):
        fs, dev, _prod = self._overlay(
            in_overlay=["dev-bucket/a", "dev-bucket/a/b.jpg"],
            in_base=["prod-bucket/a/b.jpg"],
        )
        s3, bucket, _key = fs.resolve_s3_target("a/b.jpg", mode="read")
        self.assertIs(s3, dev)
        self.assertEqual(bucket, "dev-bucket")

    def test_read_of_deleted_file_does_not_fall_through_to_base(self):
        fs, dev, _prod = self._overlay(
            in_overlay=["dev-bucket/a", "dev-bucket/a/b.jpg.deleted"],
            in_base=["prod-bucket/a/b.jpg"],
        )
        s3, _bucket, _key = fs.resolve_s3_target("a/b.jpg", mode="read")
        self.assertIs(s3, dev)

    def test_write_on_local_overlay_raises(self):
        """A local overlay cannot be signed for writing; the S3 base must not be used instead."""
        from django_fsspec.transparent_fs import TransparentFileSystem

        fs = TransparentFileSystem(
            transparent_fs=MemoryFileSystem(),
            base_fs=DirFileSystem(fs=_fake_s3fs(), path="prod-bucket"),
        )
        with self.assertRaises(NotImplementedError):
            fs.resolve_s3_target("a/b.jpg", mode="write")

    def test_invalid_mode_raises(self):
        fs, _dev, _prod = self._overlay()
        with self.assertRaises(ValueError):
            fs.resolve_s3_target("a/b.jpg", mode="delete")

    def test_nested_with_transparent_sub_filesystem(self):
        """NestedFileSystem passes the mode on to a transparent sub-filesystem."""
        from django_fsspec.nested_fs import NestedFileSystem

        overlay, dev, prod = self._overlay(in_base=["prod-bucket/a/b.jpg"])
        nested = NestedFileSystem(path_storage_configs={"upload": {"fs": overlay}})

        s3, bucket, key = nested.resolve_s3_target("upload/a/b.jpg", mode="write")
        self.assertIs(s3, dev)
        self.assertEqual((bucket, key), ("dev-bucket", "a/b.jpg"))

        s3, bucket, _key = nested.resolve_s3_target("upload/a/b.jpg")
        self.assertIs(s3, prod)
        self.assertEqual(bucket, "prod-bucket")

    def test_storage_presigned_put_signs_for_overlay(self):
        """url_signed(method='PUT') signs for the writable layer, GET for the layer with the file."""
        from django_fsspec import FsspecStorage

        overlay, _dev, _prod = self._overlay(in_base=["prod-bucket/a/b.jpg"])
        storage = FsspecStorage(storage_config={"fs": overlay}, on_collision="overwrite")

        self.assertIn("dev-bucket", storage.url_signed("a/b.jpg", method="PUT", expires=60))
        self.assertNotIn("prod-bucket", storage.url_signed("a/b.jpg", method="PUT", expires=60))
        self.assertIn("prod-bucket", storage.url_signed("a/b.jpg", expires=60))
