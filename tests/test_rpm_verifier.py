"""Test rpm_verifier.py end-to-end"""

# pylint: disable=too-many-lines

import gzip
import hashlib
import json
import tarfile
from io import BytesIO
from pathlib import Path
from subprocess import CalledProcessError, run
from textwrap import dedent
from typing import Any, Callable
from unittest.mock import MagicMock, create_autospec

import pytest
from pytest import MonkeyPatch
from tenacity import wait_none

from verify_rpms import rpm_verifier
from verify_rpms.rpm_verifier import (
    ImageProcessor,
    ProcessedImage,
    _extract_rpmdb_from_layers,
    _format_run_summary,
    _has_rpmdb_files,
    _inspect_image_labels,
    _is_ostree_image,
    _is_transient_error,
    _log_retry,
    _rpmdb_tar_members,
    _scan_layer_for_rpmdb,
    aggregate_results,
    compute_layer_selectors,
    detect_ostree_images,
    generate_image_output,
    generate_image_results,
    generate_processed_image_digests,
    get_images_from_inspection,
    get_rpmdb,
    get_rpmdb_layer_indices,
    get_rpms_data,
    get_signed_rpms_keys,
    get_unsigned_rpms,
    inspect_image_ref,
    inspect_raw_manifest,
    set_output_and_status,
)

MODELCAR_MANIFEST: dict[str, Any] = {
    "schemaVersion": 2,
    "mediaType": "application/vnd.oci.image.manifest.v1+json",
    "config": {
        "mediaType": "application/vnd.oci.image.config.v1+json",
        "size": 5580,
        "digest": "sha256:configdigest",
    },
    "layers": [
        {
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "size": 7241176,
            "digest": "sha256:baselayerdigest",
        },
        {
            "mediaType": "application/vnd.oci.image.layer.v1.tar",
            "size": 10240,
            "digest": "sha256:modellayer1",
            "annotations": {
                "org.opencontainers.image.title": "config.json",
                "olot.layer.content.inlayerpath": "/models/config.json",
                "olot.layer.content.type": "file",
            },
        },
        {
            "mediaType": "application/vnd.oci.image.layer.v1.tar",
            "size": 378880,
            "digest": "sha256:modellayer2",
            "annotations": {
                "org.opencontainers.image.title": "pytorch_model.bin",
                "olot.layer.content.inlayerpath": "/models/pytorch_model.bin",
                "olot.layer.content.type": "file",
            },
        },
    ],
}

IMAGE_INDEX_MANIFEST: dict[str, Any] = {
    "schemaVersion": 2,
    "mediaType": "application/vnd.oci.image.index.v1+json",
    "manifests": [
        {
            "digest": "sha256:amd64digest",
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "platform": {"architecture": "amd64", "os": "linux"},
        },
        {
            "digest": "sha256:arm64digest",
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "platform": {"architecture": "arm64", "os": "linux"},
        },
    ],
}

REGULAR_MANIFEST: dict[str, Any] = {
    "schemaVersion": 2,
    "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
    "config": {
        "mediaType": "application/vnd.docker.container.image.v1+json",
        "size": 13889,
        "digest": "sha256:configdigest",
    },
    "layers": [
        {
            "mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
            "size": 39307955,
            "digest": "sha256:layer1",
        },
        {
            "mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
            "size": 123637579,
            "digest": "sha256:layer2",
        },
    ],
}


def _make_runner_that_creates_db(
    target_dir: Path, subdir: str = "var_lib_rpm"
) -> MagicMock:
    """Return a mock runner that creates a dummy rpmdb file in a subdirectory.

    The ``subdir`` parameter controls which extraction subdirectory gets
    populated, simulating oc image extract writing DB files to that path.
    """
    mock_runner = create_autospec(run)

    def _side_effect(*_args: Any, **_kwargs: Any) -> MagicMock:
        db_dir = target_dir / subdir
        db_dir.mkdir(exist_ok=True)
        (db_dir / "rpmdb.sqlite").touch()
        return MagicMock()

    mock_runner.side_effect = _side_effect
    return mock_runner


def test_get_rpmdb(tmp_path: Path) -> None:
    """Test get_rpmdb finds DB at legacy path with single multi-path oc call"""
    image = "my-image"
    mock_runner = _make_runner_that_creates_db(tmp_path, "var_lib_rpm")
    out = get_rpmdb(
        container_image=image,
        target_dir=tmp_path,
        runner=mock_runner,
    )
    mock_runner.assert_called_once()
    cmd = mock_runner.call_args.args[0]
    assert cmd[0:3] == ["oc", "image", "extract"]
    assert "my-image" in cmd
    path_indices = [i for i, arg in enumerate(cmd) if arg == "--path"]
    assert len(path_indices) == 2
    assert out == tmp_path / "var_lib_rpm"


def test_get_rpmdb_with_layer_selector(tmp_path: Path) -> None:
    """Test get_rpmdb with layer selectors"""
    image = "my-image@sha256:abc123"
    mock_runner = _make_runner_that_creates_db(tmp_path, "var_lib_rpm")
    out = get_rpmdb(
        container_image=image,
        target_dir=tmp_path,
        runner=mock_runner,
        layer_selectors=["[0]"],
    )
    mock_runner.assert_called_once()
    cmd = mock_runner.call_args.args[0]
    assert "my-image@sha256:abc123[0]" in cmd
    assert out == tmp_path / "var_lib_rpm"


def test_get_rpmdb_with_multiple_layer_selectors(tmp_path: Path) -> None:
    """Test get_rpmdb with multiple layer selectors produces multiple image args"""
    image = "my-image@sha256:abc123"
    mock_runner = _make_runner_that_creates_db(tmp_path, "var_lib_rpm")
    out = get_rpmdb(
        container_image=image,
        target_dir=tmp_path,
        runner=mock_runner,
        layer_selectors=["[0]", "[3]", "[9]"],
    )
    mock_runner.assert_called_once()
    cmd = mock_runner.call_args.args[0]
    assert "my-image@sha256:abc123[0]" in cmd
    assert "my-image@sha256:abc123[3]" in cmd
    assert "my-image@sha256:abc123[9]" in cmd
    assert out == tmp_path / "var_lib_rpm"


def test_get_rpmdb_rhel10_sysimage_path(tmp_path: Path) -> None:
    """Test get_rpmdb returns sysimage subdir when legacy path is empty.

    Simulates RHEL 10 where /var/lib/rpm is a symlink that oc image extract
    does not follow, so only /usr/lib/sysimage/rpm has real files.
    Both paths are extracted in a single oc call.
    """
    image = "my-rhel10-image"
    mock_runner = _make_runner_that_creates_db(tmp_path, "usr_lib_sysimage_rpm")
    out = get_rpmdb(
        container_image=image,
        target_dir=tmp_path,
        runner=mock_runner,
    )
    mock_runner.assert_called_once()
    assert out == tmp_path / "usr_lib_sysimage_rpm"


def test_get_rpmdb_multi_path_command_format(tmp_path: Path) -> None:
    """Verify the exact oc image extract command format with multiple --path flags."""
    image = "my-image"
    mock_runner = _make_runner_that_creates_db(tmp_path, "var_lib_rpm")
    get_rpmdb(
        container_image=image,
        target_dir=tmp_path,
        runner=mock_runner,
    )
    cmd = mock_runner.call_args.args[0]
    legacy_dir = tmp_path / "var_lib_rpm"
    sysimage_dir = tmp_path / "usr_lib_sysimage_rpm"
    assert cmd == [
        "oc",
        "image",
        "extract",
        "my-image",
        "--path",
        f"/var/lib/rpm/:{legacy_dir}",
        "--path",
        f"/usr/lib/sysimage/rpm/:{sysimage_dir}",
    ]


def test_get_rpmdb_symlink_only_is_not_a_real_db(tmp_path: Path) -> None:
    """Test that a directory containing only a symlink is not treated as a valid DB."""
    (tmp_path / "rpm").symlink_to("/usr/lib/sysimage/rpm")
    assert not _has_rpmdb_files(tmp_path)


def test_has_rpmdb_files_with_real_files(tmp_path: Path) -> None:
    """Test _has_rpmdb_files returns True when real files exist."""
    (tmp_path / "rpmdb.sqlite").touch()
    assert _has_rpmdb_files(tmp_path)


def test_has_rpmdb_files_empty_dir(tmp_path: Path) -> None:
    """Test _has_rpmdb_files returns False for an empty directory."""
    assert not _has_rpmdb_files(tmp_path)


def test_has_rpmdb_files_nonexistent(tmp_path: Path) -> None:
    """Test _has_rpmdb_files returns False for a nonexistent path."""
    assert not _has_rpmdb_files(tmp_path / "does-not-exist")


# ============================================================
# OSTree / tarfile fallback tests
# ============================================================


def _build_layer_tar(
    files: dict[str, bytes],
    hardlinks: dict[str, str] | None = None,
    compress: bool = True,
) -> bytes:
    """Build a tar (optionally gzipped) containing the given files/hardlinks."""
    buf = BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path, data in files.items():
            info = tarfile.TarInfo(name=path)
            info.size = len(data)
            tar.addfile(info, BytesIO(data))
        for link_path, target_path in (hardlinks or {}).items():
            info = tarfile.TarInfo(name=link_path)
            info.type = tarfile.LNKTYPE
            info.linkname = target_path
            tar.addfile(info)
    raw = buf.getvalue()
    if compress:
        return gzip.compress(raw)
    return raw


def _build_oci_layout(
    oci_dir: Path,
    layers: list[bytes],
) -> None:
    """Write a minimal OCI image layout with the given layer blobs."""
    blobs = oci_dir / "blobs" / "sha256"
    blobs.mkdir(parents=True, exist_ok=True)

    layer_descriptors = []
    for layer_data in layers:
        digest = hashlib.sha256(layer_data).hexdigest()
        (blobs / digest).write_bytes(layer_data)
        layer_descriptors.append(
            {
                "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                "digest": f"sha256:{digest}",
                "size": len(layer_data),
            }
        )

    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": "sha256:deadbeef",
            "size": 0,
        },
        "layers": layer_descriptors,
    }
    manifest_bytes = json.dumps(manifest).encode()
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    (blobs / manifest_digest).write_bytes(manifest_bytes)

    index = {
        "schemaVersion": 2,
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": f"sha256:{manifest_digest}",
                "size": len(manifest_bytes),
            }
        ],
    }
    (oci_dir / "index.json").write_text(json.dumps(index))


def test_scan_layer_for_rpmdb_regular_file(tmp_path: Path) -> None:
    """Test _scan_layer_for_rpmdb extracts a regular RPM DB file."""
    layer = _build_layer_tar(
        {"usr/lib/sysimage/rpm/rpmdb.sqlite": b"fake-rpmdb-content"}
    )
    blob_path = tmp_path / "layer.tar.gz"
    blob_path.write_bytes(layer)

    rpmdb_dir = tmp_path / "out"
    rpmdb_dir.mkdir()
    result = _scan_layer_for_rpmdb(blob_path, _rpmdb_tar_members(), rpmdb_dir)
    assert result == rpmdb_dir
    assert (rpmdb_dir / "rpmdb.sqlite").read_bytes() == b"fake-rpmdb-content"


def test_scan_layer_for_rpmdb_hardlink(tmp_path: Path) -> None:
    """Test _scan_layer_for_rpmdb resolves hardlinks (OSTree scenario)."""
    layer = _build_layer_tar(
        files={
            "sysroot/ostree/repo/objects/ab/cd1234.file": b"rpmdb-via-hardlink",
        },
        hardlinks={
            "usr/share/rpm/rpmdb.sqlite": "sysroot/ostree/repo/objects/ab/cd1234.file",
        },
    )
    blob_path = tmp_path / "layer.tar.gz"
    blob_path.write_bytes(layer)

    rpmdb_dir = tmp_path / "out"
    rpmdb_dir.mkdir()
    result = _scan_layer_for_rpmdb(blob_path, _rpmdb_tar_members(), rpmdb_dir)
    assert result == rpmdb_dir
    assert (rpmdb_dir / "rpmdb.sqlite").read_bytes() == b"rpmdb-via-hardlink"


def test_scan_layer_for_rpmdb_no_match(tmp_path: Path) -> None:
    """Test _scan_layer_for_rpmdb returns None when no DB files found."""
    layer = _build_layer_tar({"etc/some-config": b"data"})
    blob_path = tmp_path / "layer.tar.gz"
    blob_path.write_bytes(layer)

    rpmdb_dir = tmp_path / "out"
    rpmdb_dir.mkdir()
    result = _scan_layer_for_rpmdb(blob_path, _rpmdb_tar_members(), rpmdb_dir)
    assert result is None


def test_extract_rpmdb_from_layers(tmp_path: Path) -> None:
    """Test _extract_rpmdb_from_layers finds DB in OCI layout."""
    oci_dir = tmp_path / "_oci"
    layer = _build_layer_tar({"usr/share/rpm/rpmdb.sqlite": b"ostree-rpmdb"})
    _build_oci_layout(oci_dir, [layer])

    mock_runner = create_autospec(run)

    result = _extract_rpmdb_from_layers("my-ostree-image", tmp_path, mock_runner)
    assert result is not None
    assert (result / "rpmdb.sqlite").read_bytes() == b"ostree-rpmdb"
    mock_runner.assert_called_once()
    cmd = mock_runner.call_args.args[0]
    assert cmd[0] == "skopeo"


def test_extract_rpmdb_from_layers_no_db(tmp_path: Path) -> None:
    """Test _extract_rpmdb_from_layers returns None when no DB found."""
    oci_dir = tmp_path / "_oci"
    layer = _build_layer_tar({"etc/passwd": b"root:x:0:0"})
    _build_oci_layout(oci_dir, [layer])

    mock_runner = create_autospec(run)

    result = _extract_rpmdb_from_layers("my-custom-image", tmp_path, mock_runner)
    assert result is None


def test_extract_rpmdb_from_layers_malformed_oci(tmp_path: Path) -> None:
    """Test _extract_rpmdb_from_layers handles malformed OCI layout gracefully."""
    oci_dir = tmp_path / "_oci"
    oci_dir.mkdir()
    (oci_dir / "index.json").write_text("not valid json")

    mock_runner = create_autospec(run)

    result = _extract_rpmdb_from_layers("my-broken-image", tmp_path, mock_runner)
    assert result is None


def test_extract_rpmdb_from_layers_missing_index(tmp_path: Path) -> None:
    """Test _extract_rpmdb_from_layers handles missing index.json gracefully."""
    oci_dir = tmp_path / "_oci"
    oci_dir.mkdir()

    mock_runner = create_autospec(run)

    result = _extract_rpmdb_from_layers("my-broken-image", tmp_path, mock_runner)
    assert result is None


def test_get_rpmdb_no_db_returns_target_dir(tmp_path: Path) -> None:
    """Test get_rpmdb returns target_dir when oc finds nothing (no tarfile fallback)."""
    mock_runner = create_autospec(run)
    mock_runner.return_value = MagicMock()

    result = get_rpmdb(
        container_image="my-empty-image",
        target_dir=tmp_path,
        runner=mock_runner,
    )
    mock_runner.assert_called_once()
    assert result == tmp_path


def test_get_rpmdb_ostree_skips_oc(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """Test that ostree=True skips oc image extract and goes to tarfile scanner."""
    mock_runner = create_autospec(run)

    fallback_dir = tmp_path / "_rpmdb"
    fallback_dir.mkdir()
    (fallback_dir / "rpmdb.sqlite").write_bytes(b"ostree-db")

    mock_extract = MagicMock(return_value=fallback_dir)
    monkeypatch.setattr(rpm_verifier, "_extract_rpmdb_from_layers", mock_extract)

    result = get_rpmdb(
        container_image="my-ostree-image",
        target_dir=tmp_path,
        runner=mock_runner,
        ostree=True,
    )
    mock_runner.assert_not_called()
    mock_extract.assert_called_once_with("my-ostree-image", tmp_path, mock_runner)
    assert result == fallback_dir


def test_get_rpmdb_ostree_no_db(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """Test ostree=True returns target_dir when tarfile scanner finds nothing."""
    mock_runner = create_autospec(run)
    mock_extract = MagicMock(return_value=None)
    monkeypatch.setattr(rpm_verifier, "_extract_rpmdb_from_layers", mock_extract)

    result = get_rpmdb(
        container_image="my-ostree-image",
        target_dir=tmp_path,
        runner=mock_runner,
        ostree=True,
    )
    mock_runner.assert_not_called()
    assert result == tmp_path


# ============================================================
# OSTree label detection tests
# ============================================================


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        pytest.param({"ostree.bootable": "true"}, True, id="true-lowercase"),
        pytest.param({"ostree.bootable": "True"}, True, id="true-titlecase"),
        pytest.param({"ostree.bootable": "TRUE"}, True, id="true-uppercase"),
        pytest.param({"ostree.bootable": "1"}, True, id="one"),
        pytest.param({"ostree.bootable": "false"}, False, id="false"),
        pytest.param({"ostree.bootable": ""}, False, id="empty"),
        pytest.param({}, False, id="missing"),
        pytest.param({"other.label": "true"}, False, id="wrong-label"),
    ],
)
def test_is_ostree_image(labels: dict[str, str], expected: bool) -> None:
    """Test _is_ostree_image label detection."""
    assert _is_ostree_image(labels) == expected


def test_inspect_image_labels() -> None:
    """Test _inspect_image_labels calls skopeo inspect (non-raw)."""
    mock_runner = create_autospec(run)
    mock_runner.return_value.stdout = json.dumps(
        {"Labels": {"ostree.bootable": "true", "version": "10"}}
    )
    result = _inspect_image_labels("registry/repo@sha256:abc", runner=mock_runner)
    mock_runner.assert_called_once()
    cmd = mock_runner.call_args.args[0]
    assert cmd == [
        "skopeo",
        "inspect",
        "--no-tags",
        "docker://registry/repo@sha256:abc",
    ]
    assert "--raw" not in cmd
    assert result == {"ostree.bootable": "true", "version": "10"}


def test_inspect_image_labels_no_labels() -> None:
    """Test _inspect_image_labels handles missing Labels field."""
    mock_runner = create_autospec(run)
    mock_runner.return_value.stdout = json.dumps({"Name": "test"})
    result = _inspect_image_labels("registry/repo@sha256:abc", runner=mock_runner)
    assert result == {}


def test_detect_ostree_images() -> None:
    """Test detect_ostree_images identifies OSTree images."""
    mock_runner = create_autospec(run)

    def _side_effect(*args: Any, **_kwargs: Any) -> MagicMock:
        img_arg = args[0][-1]
        result = MagicMock()
        if "ostree" in img_arg:
            result.stdout = json.dumps({"Labels": {"ostree.bootable": "true"}})
        else:
            result.stdout = json.dumps({"Labels": {"version": "9"}})
        return result

    mock_runner.side_effect = _side_effect
    result = detect_ostree_images(
        ["registry/ostree@sha256:a", "registry/standard@sha256:b"],
        runner=mock_runner,
    )
    assert result == {"registry/ostree@sha256:a"}


def test_detect_ostree_images_inspect_failure() -> None:
    """Test detect_ostree_images skips images that fail inspection."""
    mock_runner = create_autospec(run)
    mock_runner.side_effect = CalledProcessError(1, "skopeo", stderr="error")
    result = detect_ostree_images(["registry/repo@sha256:a"], runner=mock_runner)
    assert result == set()


def test_detect_ostree_images_skopeo_not_found() -> None:
    """Test detect_ostree_images handles missing skopeo binary (OSError)."""
    mock_runner = create_autospec(run)
    mock_runner.side_effect = FileNotFoundError("skopeo")
    result = detect_ostree_images(["registry/repo@sha256:a"], runner=mock_runner)
    assert result == set()


@pytest.mark.parametrize(
    ("test_input", "expected"),
    [
        pytest.param(
            dedent("""
                libssh-config-0.9.6-10.el8_8 RSA/SHA256, Tue 6 May , Key ID 1234567890
                python39-twisted-23.10.0-1.el8ap (none)
                libmodulemd-2.13.0-1.el8 RSA/SHA256, Wed 18 Aug , Key ID 1234567890
                gpg-pubkey-d4082792-5b32db75 (none)
                """).strip(),
            [
                "libssh-config-0.9.6-10.el8_8 RSA/SHA256, Tue 6 May , Key ID 1234567890",
                "python39-twisted-23.10.0-1.el8ap (none)",
                "libmodulemd-2.13.0-1.el8 RSA/SHA256, Wed 18 Aug , Key ID 1234567890",
                "gpg-pubkey-d4082792-5b32db75 (none)",
            ],
            id="Mix of signed and unsigned",
        ),
        pytest.param("", [], id="Empty list"),
    ],
)
def test_get_rpms_data(test_input: list[str], expected: list[str]) -> None:
    """Test get_rpms_data"""
    mock_runner = create_autospec(run)
    mock_runner.return_value.stdout = test_input
    result = get_rpms_data(rpmdb=Path("rpmdb_folder"), runner=mock_runner)
    mock_runner.assert_called_once()
    assert mock_runner.call_args.args[0] == [
        "rpm",
        "-qa",
        "--qf",
        (
            "%{NAME}-%{VERSION}-%{RELEASE} "
            + "%|DSAHEADER?{%{DSAHEADER:pgpsig}}:{%|RSAHEADER?{%{RSAHEADER:pgpsig}}:{(none)}|}|\n"
        ),
        "--dbpath",
        "rpmdb_folder",
    ]
    assert result == expected


@pytest.mark.parametrize(
    ("test_input", "expected"),
    [
        pytest.param(
            [
                "libssh-config-0.9.6-10.el8_8 RSA/SHA256, Tue 6 May , Key ID 1234567890",
                "python39-twisted-23.10.0-1.el8ap (none)",
                "libmodulemd-2.13.0-1.el8 RSA/SHA256, Wed 18 Aug , Key ID 1234567890",
                "gpg-pubkey-d4082792-5b32db75 (none)",
            ],
            ["python39-twisted-23.10.0-1.el8ap"],
            id="Mix of signed and unsigned",
        ),
        pytest.param(
            [
                "libssh-config-0.9.6-10.el8_8 RSA/SHA256, Tue 6 May , Key ID 1234567890",
                "libmodulemd-2.13.0-1.el8 RSA/SHA256, Wed 18 Aug , Key ID 1234567890",
            ],
            [],
            id="All signed",
        ),
        pytest.param(
            [
                "libssh-config-0.9.6-10.el8_8 (none)",
                "python39-twisted-23.10.0-1.el8ap (none)",
                "libmodulemd-2.13.0-1.el8 (none)",
            ],
            [
                "libssh-config-0.9.6-10.el8_8",
                "python39-twisted-23.10.0-1.el8ap",
                "libmodulemd-2.13.0-1.el8",
            ],
            id="All unsigned",
        ),
        pytest.param([], [], id="Empty list"),
    ],
)
def test_get_unsigned_rpms(test_input: list[str], expected: list[str]) -> None:
    """Test get_unsigned_rpms"""
    result = get_unsigned_rpms(rpms=test_input)
    assert result == expected


@pytest.mark.parametrize(
    ("test_input", "expected"),
    [
        pytest.param(
            [
                "libssh-config-0.9.6-10.el8_8 RSA/SHA256, Tue 6 May , Key ID 1234567890",
                "python39-twisted-23.10.0-1.el8ap (none)",
                "libmodulemd-2.13.0-1.el8 RSA/SHA256, Wed 18 Aug , Key ID 1234567890",
                "gpg-pubkey-d4082792-5b32db75 (none)",
                "libtest1-2.13.0-1.el8 RSA/SHA256, Wed 18 Aug , Key ID 0987654321",
            ],
            ["1234567890", "1234567890", "0987654321"],
            id="Mix of signed and unsigned",
        ),
        pytest.param(
            [
                "python39-twisted-23.10.0-1.el8ap (none)",
                "gpg-pubkey-d4082792-5b32db75 (none)",
            ],
            [],
            id="All unsigned",
        ),
        pytest.param([], [], id="Empty list"),
    ],
)
def test_get_signed_rpms_keys(test_input: list[str], expected: list[str]) -> None:
    """Test get_signed_rpms_keys"""
    result = get_signed_rpms_keys(rpms=test_input)
    assert result == expected


@pytest.mark.parametrize(
    ("error", "signed_rpms_keys", "unsigned_rpms", "expected_results"),
    [
        pytest.param(
            "",
            ["1234", "1234", "5678"],
            [],
            {"keys": {"1234": 2, "5678": 1, "unsigned": 0}},
            id="No unsigned RPMs + no errors",
        ),
        pytest.param(
            "",
            [],
            ["my-rpm", "another-rpm"],
            {"keys": {"unsigned": 2}},
            id="An image with multiple unsigned RPMs",
        ),
        pytest.param(
            "Failed to run command",
            [],
            [],
            {"error": "Failed to run command"},
            id="Error when running command, return error",
        ),
    ],
)
def test_generate_image_results(
    error: str,
    signed_rpms_keys: list[str],
    unsigned_rpms: list[str],
    expected_results: dict[str, Any],
) -> None:
    """Test generate_results"""
    results = generate_image_results(
        error=error, signed_rpms_keys=signed_rpms_keys, unsigned_rpms=unsigned_rpms
    )
    assert results == expected_results


def test_inspect_image_ref() -> None:
    """Test inspect_image_ref"""
    mock_runner = create_autospec(run)
    mock_runner.return_value.stdout = '{"inspect": "success"}'
    image_url = "quay.io/test/image:tag"
    image_digest = "sha256:1234567890"
    inspect_image_ref(
        image_url=image_url, image_digest=image_digest, runner=mock_runner
    )
    mock_runner.assert_called_once()
    assert mock_runner.call_args.args[0] == [
        "skopeo",
        "inspect",
        "--raw",
        f"docker://{image_url.rsplit(':', 1)[0]}@{image_digest}",
    ]
    assert mock_runner.call_count == 1


@pytest.mark.parametrize(
    ("image", "unsigned_rpms", "error", "expected_print"),
    [
        pytest.param(
            "image1",
            [],
            "",
            dedent("""
                Image: image1
                No unsigned RPMs found
                """).strip(),
            id="No unsigned RPMs + no errors. Do not report failures",
        ),
        pytest.param(
            "image1",
            ["my-rpm"],
            "",
            dedent("""
                Image: image1
                Found unsigned RPMs:
                ['my-rpm']
                """).strip(),
            id="Unsigned RPM + no errors. Report failures",
        ),
        pytest.param(
            "image1",
            ["my-rpm", "another-rpm"],
            "",
            dedent("""
                Image: image1
                Found unsigned RPMs:
                ['my-rpm', 'another-rpm']
                """).strip(),
            id="An image with multiple unsigned RPMs Report failure",
        ),
        pytest.param(
            "image1",
            [],
            "Failed to run command",
            dedent("""
                Image: image1
                Error occurred:
                Failed to run command
                """).strip(),
            id="Error when running command, Report failure",
        ),
    ],
)
def test_generate_image_output(
    image: str,
    unsigned_rpms: list[str],
    error: str,
    expected_print: str,
) -> None:
    """Test generate_output"""
    print_out = generate_image_output(
        image=image, unsigned_rpms=unsigned_rpms, error=error
    )
    assert print_out == f"{expected_print}\n"


@pytest.mark.parametrize(
    ("inspect_results", "image_url", "image_digest", "expected_output"),
    [
        pytest.param(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                "config": {
                    "mediaType": "application/vnd.docker.container.image.v1+json",
                    "size": 13889,
                    "digest": "sha256:001122334455",
                },
                "layers": [
                    {
                        "mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
                        "size": 39307955,
                        "digest": "sha256:554433221100",
                    },
                    {
                        "mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
                        "size": 123637579,
                        "digest": "sha256:9876543210",
                    },
                ],
            },
            "quay.io/image:5000/test:tag",
            "sha256:1234567890",
            ["quay.io/image:5000/test@sha256:1234567890"],
            id="Not an image index, image with port number, return image reference",
        ),
        pytest.param(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                "config": {
                    "mediaType": "application/vnd.docker.container.image.v1+json",
                    "size": 13889,
                    "digest": "sha256:001122334455",
                },
                "layers": [
                    {
                        "mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
                        "size": 39307955,
                        "digest": "sha256:554433221100",
                    },
                    {
                        "mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
                        "size": 123637579,
                        "digest": "sha256:9876543210",
                    },
                ],
            },
            "quay.io/image/test:tag",
            "sha256:1234567890",
            ["quay.io/image/test@sha256:1234567890"],
            id="Not an image index, image without port number, return image reference",
        ),
        pytest.param(
            {
                "manifests": [
                    {
                        "digest": "sha256:amd64123456789",
                        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                        "platform": {"architecture": "amd64", "os": "linux"},
                        "size": 429,
                    },
                    {
                        "digest": "sha256:arm64123456789",
                        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                        "platform": {"architecture": "arm64", "os": "linux"},
                        "size": 429,
                    },
                    {
                        "digest": "sha256:ppc64le123456789",
                        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                        "platform": {"architecture": "ppc64le", "os": "linux"},
                        "size": 429,
                    },
                    {
                        "digest": "sha256:s390x123456789",
                        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                        "platform": {"architecture": "s390x", "os": "linux"},
                        "size": 429,
                    },
                ],
                "mediaType": "application/vnd.docker.distribution.manifest.list.v2+json",
                "schemaVersion": 2,
            },
            "quay.io/test/image:tag",
            "sha256:1234567890",
            [
                "quay.io/test/image@sha256:amd64123456789",
                "quay.io/test/image@sha256:arm64123456789",
                "quay.io/test/image@sha256:ppc64le123456789",
                "quay.io/test/image@sha256:s390x123456789",
            ],
            id="Image index, return list of images from manifests",
        ),
    ],
)
def test_get_images_from_inspection(
    inspect_results: dict[str, str],
    image_url: str,
    image_digest: str,
    expected_output: list[str],
) -> None:
    """Test get_images_from_inspection"""
    result = get_images_from_inspection(
        inspect_results=inspect_results, image_url=image_url, image_digest=image_digest
    )
    assert result == expected_output


@pytest.mark.parametrize(
    ("processed_image_list", "expected_output", "expected_failures"),
    [
        pytest.param(
            [
                ProcessedImage(
                    image="image1",
                    signed_rpms_keys=["123", "456"],
                    unsigned_rpms=[],
                    error="",
                    output="image1 output",
                    results={"keys": {"123": 1, "456": 1, "unsigned": 0}},
                ),
                ProcessedImage(
                    image="image2",
                    signed_rpms_keys=["321", "654"],
                    unsigned_rpms=[],
                    error="",
                    output="image2 output",
                    results={"keys": {"321": 1, "654": 1, "unsigned": 0}},
                ),
            ],
            dedent("""
         image1 output
         {'keys': {'123': 1, '456': 1, 'unsigned': 0}}
         ====================================
         image2 output
         {'keys': {'321': 1, '654': 1, 'unsigned': 0}}
         ====================================
         """).strip(),
            False,
            id="no errors, no unsigned",
        ),
        pytest.param(
            [
                ProcessedImage(
                    image="image1",
                    signed_rpms_keys=["123", "456"],
                    unsigned_rpms=["unsigned1", "unsigned2"],
                    error="",
                    output="image1 output",
                    results={"keys": {"123": 1, "456": 1, "unsigned": 2}},
                ),
                ProcessedImage(
                    image="image2",
                    signed_rpms_keys=["321", "654"],
                    unsigned_rpms=[],
                    error="",
                    output="image2 output",
                    results={"keys": {"321": 1, "654": 1, "unsigned": 0}},
                ),
            ],
            dedent("""
         image1 output
         {'keys': {'123': 1, '456': 1, 'unsigned': 2}}
         ====================================
         image2 output
         {'keys': {'321': 1, '654': 1, 'unsigned': 0}}
         ====================================
         """).strip(),
            False,
            id="no errors, image with unsigned, should not expect failure",
        ),
        pytest.param(
            [
                ProcessedImage(
                    image="image1",
                    signed_rpms_keys=[],
                    unsigned_rpms=[],
                    error="Error message",
                    output="image1 output",
                    results={"error": "Error message"},
                ),
                ProcessedImage(
                    image="image2",
                    signed_rpms_keys=["321", "654"],
                    unsigned_rpms=[],
                    error="",
                    output="image2 output",
                    results={"keys": {"321": 1, "654": 1, "unsigned": 0}},
                ),
            ],
            dedent("""
         image1 output
         {'error': 'Error message'}
         ====================================
         image2 output
         {'keys': {'321': 1, '654': 1, 'unsigned': 0}}
         ====================================
         """).strip(),
            True,
            id="image with error, should expect failure",
        ),
    ],
)
def test_set_output_and_status(
    processed_image_list: list[ProcessedImage],
    expected_output: str,
    expected_failures: bool,
) -> None:
    """Test set_output_and _status"""
    out, failures = set_output_and_status(processed_image_list=processed_image_list)
    assert failures == expected_failures
    assert out == f"{expected_output}\n"


@pytest.mark.parametrize(
    ("processed_image_list", "expected_output"),
    [
        pytest.param(
            [
                ProcessedImage(
                    image="image1",
                    signed_rpms_keys=["123", "456"],
                    unsigned_rpms=[],
                    error="",
                    output="image1 output",
                    results={},
                ),
                ProcessedImage(
                    image="image2",
                    signed_rpms_keys=["123", "654"],
                    unsigned_rpms=[],
                    error="",
                    output="image2 output",
                    results={},
                ),
            ],
            {"keys": {"123": 2, "456": 1, "654": 1, "unsigned": 0}},
            id="no errors, no unsigned",
        ),
        pytest.param(
            [
                ProcessedImage(
                    image="image1",
                    signed_rpms_keys=["123", "456"],
                    unsigned_rpms=["unsigned1", "unsigned2"],
                    error="",
                    output="image1 output",
                    results={},
                ),
                ProcessedImage(
                    image="image2",
                    signed_rpms_keys=["123", "654"],
                    unsigned_rpms=["unsigned1"],
                    error="",
                    output="image2 output",
                    results={},
                ),
            ],
            {"keys": {"123": 2, "456": 1, "654": 1, "unsigned": 3}},
            id="no errors, with unsigned",
        ),
        pytest.param(
            [
                ProcessedImage(
                    image="image1",
                    signed_rpms_keys=["123", "456"],
                    unsigned_rpms=["unsigned1", "unsigned2"],
                    error="",
                    output="image1 output",
                    results={},
                ),
                ProcessedImage(
                    image="image2",
                    signed_rpms_keys=["123", "654"],
                    unsigned_rpms=["unsigned1"],
                    error="This is an error",
                    output="image2 output",
                    results={},
                ),
            ],
            {"error": "This is an error"},
            id="with error",
        ),
    ],
)
def test_aggregate_results(
    processed_image_list: list[ProcessedImage],
    expected_output: dict[str, Any],
) -> None:
    """Test aggregate_results"""
    result = aggregate_results(processed_image_list=processed_image_list)
    assert result == expected_output


@pytest.mark.parametrize(
    ("processed_images_list", "image_url", "image_digest", "expected_output"),
    [
        pytest.param(
            [
                ProcessedImage(
                    image="image1@sha256:1234567890",
                    signed_rpms_keys=["123", "456"],
                    unsigned_rpms=[],
                    error="",
                    output="image1 output",
                    results={},
                ),
            ],
            "image1:tag",
            "sha256:1234567890",
            {
                "image": {
                    "pullspec": "image1:tag",
                    "digests": [
                        "sha256:1234567890",
                    ],
                }
            },
            id="image reference is not an image digest (has only one image)",
        ),
        pytest.param(
            [
                ProcessedImage(
                    image="image1@sha256:0987654321",
                    signed_rpms_keys=["123", "456"],
                    unsigned_rpms=[],
                    error="",
                    output="image1 output",
                    results={},
                ),
                ProcessedImage(
                    image="image1@sha256:1122334455",
                    signed_rpms_keys=["123", "456"],
                    unsigned_rpms=[],
                    error="",
                    output="image1 output",
                    results={},
                ),
                ProcessedImage(
                    image="image1@sha256:5544332211",
                    signed_rpms_keys=["123", "456"],
                    unsigned_rpms=[],
                    error="",
                    output="image1 output",
                    results={},
                ),
            ],
            "image1:tag",
            "sha256:1234567890",
            {
                "image": {
                    "pullspec": "image1:tag",
                    "digests": [
                        "sha256:1234567890",
                        "sha256:0987654321",
                        "sha256:1122334455",
                        "sha256:5544332211",
                    ],
                }
            },
            id="image reference is of image digest kind (has few images in manifest)",
        ),
    ],
)
def test_generate_images_processed_result(
    processed_images_list: list[ProcessedImage],
    image_url: str,
    image_digest: str,
    expected_output: dict[str, Any],
) -> None:
    """test generate_images_processed_result"""
    result: dict[str, Any] = generate_processed_image_digests(
        processed_images=processed_images_list,
        image_url=image_url,
        image_digest=image_digest,
    )
    # use set to ignore the order inside the list
    assert set(result["image"]["digests"]) == set(expected_output["image"]["digests"])


class TestImageProcessor:
    """Test ImageProcessor's callable"""

    @pytest.fixture()
    def mock_db_getter(self) -> MagicMock:
        """mocked db_getter function"""
        return MagicMock()

    @pytest.fixture()
    def mock_rpms_getter(self) -> MagicMock:
        """mocked rpms_getter function"""
        return MagicMock()

    @pytest.fixture()
    def mock_unsigned_rpms_getter(self) -> MagicMock:
        """mocked unsigned_rpms_getter function"""
        return MagicMock()

    @pytest.fixture()
    def mock_signed_rpms_keys_getter(self) -> MagicMock:
        """mocked signed_rpms_keys_getter function"""
        return MagicMock()

    @pytest.fixture()
    def mock_generate_image_output(self) -> MagicMock:
        """mocked generate_image_output function"""
        return MagicMock()

    @pytest.fixture()
    def mock_generate_image_results(self) -> MagicMock:
        """mocked generate_image_output function"""
        return MagicMock()

    @pytest.mark.parametrize(
        (
            "rpms_data",
            "expected_unsigned",
            "expected_signed_keys",
            "expected_output",
            "expected_results",
        ),
        [
            # pytest.param([], [], [], id="No RPMs"),
            pytest.param(
                [
                    "libssh-config-0.9.6-10.el8_8 RSA/SHA256, Tue 6 May , Key ID 1234567890",
                    "python39-twisted-23.10.0-1.el8ap (none)",
                    "libmodulemd-2.13.0-1.el8 RSA/SHA256, Wed 18 Aug , Key ID 1234567890",
                    "gpg-pubkey-d4082792-5b32db75 (none)",
                ],
                ["python39-twisted-23.10.0-1.el8ap"],
                ["1234567890", "1234567890"],
                dedent("""
                Image: my-img
                Found unsigned RPMs:
                ['python39-twisted-23.10.0-1.el8ap']
                """).strip(),
                {"keys": {"1234567890": 2, "unsigned": 1}},
                id="one unsigned, two signed",
            ),
        ],
    )
    def test_call(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_db_getter: MagicMock,
        expected_unsigned: list[str],
        expected_signed_keys: list[str],
        expected_output: str,
        expected_results: dict[str, Any],
        mock_rpms_getter: MagicMock,
        tmp_path: Path,
        rpms_data: list[str],
    ) -> None:
        """Test ImageProcessor's callable"""
        mock_rpms_getter.return_value = rpms_data
        instance = ImageProcessor(
            workdir=tmp_path,
            db_getter=mock_db_getter,
            rpms_getter=mock_rpms_getter,
        )
        img = "my-img"
        out = instance(img)
        assert out == ProcessedImage(
            image=img,
            unsigned_rpms=expected_unsigned,
            signed_rpms_keys=expected_signed_keys,
            error="",
            output=f"{expected_output}\n",
            results=expected_results,
        )

    def test_call_db_getter_exception(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_db_getter: MagicMock,
        mock_rpms_getter: MagicMock,
        mock_unsigned_rpms_getter: MagicMock,
        mock_signed_rpms_keys_getter: MagicMock,
        mock_generate_image_output: MagicMock,
        mock_generate_image_results: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test ImageProcessor exception in db_getter"""
        stderr = "Failed to run command"
        mock_db_getter.side_effect = CalledProcessError(
            stderr=stderr, returncode=1, cmd=""
        )
        mock_generate_image_results.return_value = {"results": "results"}
        mock_generate_image_output.return_value = "output"
        instance = ImageProcessor(
            workdir=tmp_path,
            db_getter=mock_db_getter,
            rpms_getter=mock_rpms_getter,
            unsigned_rpms_getter=mock_unsigned_rpms_getter,
            signed_rpms_keys_getter=mock_signed_rpms_keys_getter,
            generate_image_output=mock_generate_image_output,
            generate_image_results=mock_generate_image_results,
        )
        img = "my-img"
        out = instance(img)
        mock_db_getter.assert_called_once()
        mock_generate_image_output.assert_called_once()
        mock_generate_image_results.assert_called_once()
        mock_rpms_getter.assert_not_called()
        mock_unsigned_rpms_getter.assert_not_called()
        mock_signed_rpms_keys_getter.assert_not_called()
        assert out == ProcessedImage(
            image=img,
            unsigned_rpms=[],
            signed_rpms_keys=[],
            error=stderr,
            output="output",
            results={"results": "results"},
        )

    def test_call_rpm_getter_exception(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_db_getter: MagicMock,
        mock_rpms_getter: MagicMock,
        mock_unsigned_rpms_getter: MagicMock,
        mock_signed_rpms_keys_getter: MagicMock,
        mock_generate_image_output: MagicMock,
        mock_generate_image_results: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test ImageProcessor exception in rpms_getter"""
        stderr = "Failed to run command"
        mock_rpms_getter.side_effect = CalledProcessError(
            stderr=stderr, returncode=1, cmd=""
        )
        mock_generate_image_results.return_value = {"results": "results"}
        mock_generate_image_output.return_value = "output"
        instance = ImageProcessor(
            workdir=tmp_path,
            db_getter=mock_db_getter,
            rpms_getter=mock_rpms_getter,
            unsigned_rpms_getter=mock_unsigned_rpms_getter,
            signed_rpms_keys_getter=mock_signed_rpms_keys_getter,
            generate_image_output=mock_generate_image_output,
            generate_image_results=mock_generate_image_results,
        )
        img = "my-img"
        out = instance(img)
        mock_db_getter.assert_called_once()
        mock_rpms_getter.assert_called_once()
        mock_generate_image_output.assert_called_once()
        mock_generate_image_results.assert_called_once()
        mock_unsigned_rpms_getter.assert_not_called()
        mock_signed_rpms_keys_getter.assert_not_called()
        assert out == ProcessedImage(
            image=img,
            unsigned_rpms=[],
            signed_rpms_keys=[],
            error=stderr,
            output="output",
            results={"results": "results"},
        )

    def test_call_unsigned_rpms_getter_exception(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_db_getter: MagicMock,
        mock_rpms_getter: MagicMock,
        mock_unsigned_rpms_getter: MagicMock,
        mock_signed_rpms_keys_getter: MagicMock,
        mock_generate_image_output: MagicMock,
        mock_generate_image_results: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test ImageProcessor exception in unsigned_rpms_getter"""
        stderr = "Failed to run command"
        mock_unsigned_rpms_getter.side_effect = CalledProcessError(
            stderr=stderr, returncode=1, cmd=""
        )
        mock_generate_image_results.return_value = {"results": "results"}
        mock_generate_image_output.return_value = "output"
        instance = ImageProcessor(
            workdir=tmp_path,
            db_getter=mock_db_getter,
            rpms_getter=mock_rpms_getter,
            unsigned_rpms_getter=mock_unsigned_rpms_getter,
            signed_rpms_keys_getter=mock_signed_rpms_keys_getter,
            generate_image_output=mock_generate_image_output,
            generate_image_results=mock_generate_image_results,
        )
        img = "my-img"
        out = instance(img)
        mock_db_getter.assert_called_once()
        mock_rpms_getter.assert_called_once()
        mock_generate_image_output.assert_called_once()
        mock_generate_image_results.assert_called_once()
        mock_unsigned_rpms_getter.assert_called_once()
        mock_signed_rpms_keys_getter.assert_not_called()
        assert out == ProcessedImage(
            image=img,
            unsigned_rpms=[],
            signed_rpms_keys=[],
            error=stderr,
            output="output",
            results={"results": "results"},
        )

    def test_call_signed_rpms_keys_getter_exception(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_db_getter: MagicMock,
        mock_rpms_getter: MagicMock,
        mock_unsigned_rpms_getter: MagicMock,
        mock_signed_rpms_keys_getter: MagicMock,
        mock_generate_image_output: MagicMock,
        mock_generate_image_results: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test ImageProcessor exception in unsigned_rpms_getter"""
        stderr = "Failed to run command"
        mock_signed_rpms_keys_getter.side_effect = CalledProcessError(
            stderr=stderr, returncode=1, cmd=""
        )
        mock_generate_image_results.return_value = {"results": "results"}
        mock_generate_image_output.return_value = "output"
        instance = ImageProcessor(
            workdir=tmp_path,
            db_getter=mock_db_getter,
            rpms_getter=mock_rpms_getter,
            unsigned_rpms_getter=mock_unsigned_rpms_getter,
            signed_rpms_keys_getter=mock_signed_rpms_keys_getter,
            generate_image_output=mock_generate_image_output,
            generate_image_results=mock_generate_image_results,
        )
        img = "my-img"
        out = instance(img)
        mock_db_getter.assert_called_once()
        mock_rpms_getter.assert_called_once()
        mock_generate_image_output.assert_called_once()
        mock_generate_image_results.assert_called_once()
        mock_unsigned_rpms_getter.assert_called_once()
        mock_signed_rpms_keys_getter.assert_called_once()
        assert out == ProcessedImage(
            image=img,
            unsigned_rpms=[],
            signed_rpms_keys=[],
            error=stderr,
            output="output",
            results={"results": "results"},
        )


def test_format_run_summary() -> None:
    """Test _format_run_summary produces the expected output format"""
    result = _format_run_summary(
        output="Image: img1\nNo unsigned RPMs found\n",
        results={"keys": {"abc123": 2, "unsigned": 0}},
        images_processed={"image": {"pullspec": "img1:tag", "digests": ["sha256:abc"]}},
    )
    assert result == (
        "Image: img1\nNo unsigned RPMs found\n\n"
        "Final results:\n"
        '{"keys": {"abc123": 2, "unsigned": 0}}\n'
        "Images processed:\n"
        '{"image": {"pullspec": "img1:tag", "digests": ["sha256:abc"]}}'
    )


class TestMain:  # pylint: disable=too-many-public-methods
    """Testing main"""

    @pytest.fixture()
    def mock_image_processor(self, monkeypatch: MonkeyPatch) -> MagicMock:
        """Mock ImageProcessor"""
        mock = create_autospec(ImageProcessor, instance=False)
        mock.return_value = MagicMock(return_value="some output")
        monkeypatch.setattr(rpm_verifier, ImageProcessor.__name__, mock)
        return mock

    @pytest.fixture()
    def mock_aggregate_results(self, monkeypatch: MonkeyPatch) -> MagicMock:
        """Mock aggregate_results"""
        mock: MagicMock = create_autospec(
            aggregate_results, return_value={"results": "res"}
        )
        monkeypatch.setattr(rpm_verifier, aggregate_results.__name__, mock)
        return mock

    @pytest.fixture()
    def mock_generate_images_processed_result(
        self, monkeypatch: MonkeyPatch
    ) -> MagicMock:
        """Mock generate_images_processed_result"""
        mock: MagicMock = create_autospec(
            generate_processed_image_digests, return_value={"image": "image_processed"}
        )
        monkeypatch.setattr(
            rpm_verifier, generate_processed_image_digests.__name__, mock
        )
        return mock

    @pytest.fixture()
    def mock_inspect_image_ref(self, monkeypatch: MonkeyPatch) -> MagicMock:
        """Mock inspect_image_ref"""
        mock: MagicMock = create_autospec(
            inspect_image_ref,
            return_value={
                "schemaVersion": 2,
                "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                "config": {
                    "mediaType": "application/vnd.docker.container.image.v1+json",
                    "size": 13889,
                    "digest": "sha256:001122334455",
                },
                "layers": [
                    {
                        "mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
                        "size": 39307955,
                        "digest": "sha256:554433221100",
                    },
                    {
                        "mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
                        "size": 123637579,
                        "digest": "sha256:9876543210",
                    },
                ],
            },
        )
        monkeypatch.setattr(rpm_verifier, inspect_image_ref.__name__, mock)
        return mock

    @pytest.fixture()
    def mock_get_images_from_inspection(self, monkeypatch: MonkeyPatch) -> MagicMock:
        """Mock get_images_from_inspection"""
        mock: MagicMock = create_autospec(
            get_images_from_inspection,
            return_value=["quay.io/test/image@sha256:1234567890"],
        )
        monkeypatch.setattr(rpm_verifier, get_images_from_inspection.__name__, mock)
        return mock

    @pytest.fixture()
    def mock_compute_layer_selectors(self, monkeypatch: MonkeyPatch) -> MagicMock:
        """Mock compute_layer_selectors to return no selectors (regular image)"""
        mock: MagicMock = create_autospec(
            compute_layer_selectors,
            return_value={},
        )
        monkeypatch.setattr(rpm_verifier, compute_layer_selectors.__name__, mock)
        return mock

    @pytest.fixture(autouse=True)
    def mock_detect_ostree_images(self, monkeypatch: MonkeyPatch) -> MagicMock:
        """Mock detect_ostree_images to return empty set by default."""
        mock: MagicMock = create_autospec(
            detect_ostree_images,
            return_value=set(),
        )
        monkeypatch.setattr(rpm_verifier, detect_ostree_images.__name__, mock)
        return mock

    @pytest.fixture()
    def create_set_output_and_status_mock(
        self, monkeypatch: MonkeyPatch
    ) -> Callable[[bool], MagicMock]:
        """Create a generate_output mock with different results according to
        the `fail_unsigned` flag"""

        def _mock_set_output_and_status(with_failures: bool = False) -> MagicMock:
            """Monkey-patched generate_output"""
            mock = create_autospec(
                set_output_and_status, return_value=("some output", with_failures)
            )
            monkeypatch.setattr(rpm_verifier, set_output_and_status.__name__, mock)
            return mock

        return _mock_set_output_and_status

    @pytest.fixture()
    def mock_generate_image_output(self, monkeypatch: MonkeyPatch) -> MagicMock:
        """Mock get_images_from_inspection"""
        mock: MagicMock = create_autospec(
            generate_image_output,
            return_value=MagicMock(return_value="some output"),
        )
        monkeypatch.setattr(rpm_verifier, generate_image_output.__name__, mock)
        return mock

    def test_main(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_image_processor: MagicMock,
        mock_inspect_image_ref: MagicMock,
        mock_get_images_from_inspection: MagicMock,
        mock_compute_layer_selectors: MagicMock,
        create_set_output_and_status_mock: MagicMock,
        mock_aggregate_results: MagicMock,
        mock_generate_images_processed_result: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test call to rpm_verifier.py main function"""
        status_path = tmp_path / "status"
        results_path = tmp_path / "results"
        images_processed_path: Path = tmp_path / "images_processed"

        set_output_and_status_mock = create_set_output_and_status_mock(
            with_failures=False
        )

        rpm_verifier.main(  # pylint: disable=no-value-for-parameter
            args=[
                "--image-url",
                "quay.io/test/image:tag",
                "--image-digest",
                "sha256:1234567890",
                "--workdir",
                tmp_path,
            ],
            obj={},
            standalone_mode=False,
        )
        assert status_path.read_text() == "SUCCESS"
        assert results_path.read_text() == json.dumps(
            mock_aggregate_results.return_value
        )
        assert images_processed_path.read_text() == json.dumps(
            mock_generate_images_processed_result.return_value
        )
        mock_inspect_image_ref.assert_called_once()
        mock_get_images_from_inspection.assert_called_once()
        mock_compute_layer_selectors.assert_called_once()
        call_kwargs = mock_image_processor.call_args.kwargs
        assert call_kwargs["workdir"] == tmp_path
        assert "db_getter" in call_kwargs
        set_output_and_status_mock.assert_called_once()
        mock_aggregate_results.assert_called_once()
        mock_generate_images_processed_result.assert_called_once()

    def test_main_fail_with_errors(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        create_set_output_and_status_mock: MagicMock,
        mock_image_processor: MagicMock,  # pylint: disable=unused-argument
        mock_inspect_image_ref: MagicMock,  # pylint: disable=unused-argument
        mock_get_images_from_inspection: MagicMock,  # pylint: disable=unused-argument
        mock_compute_layer_selectors: MagicMock,  # pylint: disable=unused-argument
        mock_aggregate_results: MagicMock,
        mock_generate_images_processed_result: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test call to rpm_verifier.py main function fails
        when whe 'fail-unsigned' flag is used and there are unsigned RPMs
        """
        status_path = tmp_path / "status"
        results_path = tmp_path / "results"
        images_processed_path: Path = tmp_path / "images_processed"

        set_output_and_status_mock = create_set_output_and_status_mock(
            with_failures=True
        )

        with pytest.raises(SystemExit) as err:
            rpm_verifier.main(  # pylint: disable=no-value-for-parameter
                args=[
                    "--image-url",
                    "quay.io/test/image:tag",
                    "--image-digest",
                    "sha256:1234567890",
                    "--workdir",
                    tmp_path,
                ],
                obj={},
                standalone_mode=False,
            )
        assert status_path.read_text() == "ERROR"
        assert results_path.read_text() == json.dumps(
            mock_aggregate_results.return_value
        )
        assert images_processed_path.read_text() == json.dumps(
            mock_generate_images_processed_result.return_value
        )
        call_kwargs = mock_image_processor.call_args.kwargs
        assert call_kwargs["workdir"] == tmp_path
        assert "db_getter" in call_kwargs
        set_output_and_status_mock.assert_called_once()

        assert (
            err.value.code == f"{set_output_and_status_mock.return_value[0]}\n"
            f"Final results:\n"
            f"{json.dumps(mock_aggregate_results.return_value)}\n"
            f"Images processed:\n"
            f"{json.dumps(mock_generate_images_processed_result.return_value)}"
        )

    def test_main_inspect_image_ref_exception(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_image_processor: MagicMock,
        mock_inspect_image_ref: MagicMock,
        mock_get_images_from_inspection: MagicMock,
        mock_compute_layer_selectors: MagicMock,
        create_set_output_and_status_mock: MagicMock,
        mock_generate_image_output: MagicMock,
        mock_aggregate_results: MagicMock,
        mock_generate_images_processed_result: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test call to rpm_verifier.py main function"""
        status_path = tmp_path / "status"
        results_path = tmp_path / "results"
        images_processed_path: Path = tmp_path / "images_processed"
        set_output_and_status_mock = create_set_output_and_status_mock(
            with_failures=False
        )
        mock_inspect_image_ref.side_effect = CalledProcessError(
            stderr="error", returncode=1, cmd=""
        )
        with pytest.raises(SystemExit):
            rpm_verifier.main(  # pylint: disable=no-value-for-parameter
                args=[
                    "--image-url",
                    "quay.io/test/image:tag",
                    "--image-digest",
                    "sha256:1234567890",
                    "--workdir",
                    tmp_path,
                ],
                obj={},
                standalone_mode=False,
            )

        assert status_path.read_text() == "ERROR"
        assert results_path.read_text() == json.dumps({"error": "error"})
        assert images_processed_path.read_text() == json.dumps(
            {
                "image": {
                    "pullspec": "quay.io/test/image:tag",
                    "digests": ["sha256:1234567890"],
                }
            }
        )
        mock_inspect_image_ref.assert_called_once()
        mock_get_images_from_inspection.assert_not_called()
        mock_image_processor.assert_not_called()
        set_output_and_status_mock.assert_not_called()
        mock_generate_image_output.assert_called_once()
        mock_aggregate_results.assert_not_called()
        mock_generate_images_processed_result.assert_not_called()

    def test_main_get_images_from_inspection_exception(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_image_processor: MagicMock,
        mock_inspect_image_ref: MagicMock,
        mock_get_images_from_inspection: MagicMock,
        mock_compute_layer_selectors: MagicMock,
        create_set_output_and_status_mock: MagicMock,
        mock_generate_image_output: MagicMock,
        mock_aggregate_results: MagicMock,
        mock_generate_images_processed_result: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test call to rpm_verifier.py main function"""
        status_path = tmp_path / "status"
        results_path = tmp_path / "results"
        images_processed_path: Path = tmp_path / "images_processed"

        set_output_and_status_mock = create_set_output_and_status_mock(
            with_failures=False
        )
        mock_get_images_from_inspection.side_effect = CalledProcessError(
            stderr="error", returncode=1, cmd=""
        )
        with pytest.raises(SystemExit):
            rpm_verifier.main(  # pylint: disable=no-value-for-parameter
                args=[
                    "--image-url",
                    "quay.io/test/image:tag",
                    "--image-digest",
                    "sha256:1234567890",
                    "--workdir",
                    tmp_path,
                ],
                obj={},
                standalone_mode=False,
            )

        assert status_path.read_text() == "ERROR"
        assert results_path.read_text() == json.dumps({"error": "error"})
        assert images_processed_path.read_text() == json.dumps(
            {
                "image": {
                    "pullspec": "quay.io/test/image:tag",
                    "digests": ["sha256:1234567890"],
                }
            }
        )
        mock_inspect_image_ref.assert_called_once()
        mock_get_images_from_inspection.assert_called_once()
        mock_image_processor.assert_not_called()
        set_output_and_status_mock.assert_not_called()
        mock_generate_image_output.assert_called_once()
        mock_aggregate_results.assert_not_called()
        mock_generate_images_processed_result.assert_not_called()

    def test_main_with_selective_extraction(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_image_processor: MagicMock,
        mock_inspect_image_ref: MagicMock,
        mock_get_images_from_inspection: MagicMock,
        create_set_output_and_status_mock: MagicMock,
        mock_aggregate_results: MagicMock,
        mock_generate_images_processed_result: MagicMock,
        monkeypatch: MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Test main enables selective extraction for ModelCar images"""
        mock_selectors = create_autospec(
            compute_layer_selectors,
            return_value={
                "quay.io/test/image@sha256:1234567890": ["[0]"],
            },
        )
        monkeypatch.setattr(
            rpm_verifier, compute_layer_selectors.__name__, mock_selectors
        )

        create_set_output_and_status_mock(with_failures=False)

        rpm_verifier.main(  # pylint: disable=no-value-for-parameter
            args=[
                "--image-url",
                "quay.io/test/image:tag",
                "--image-digest",
                "sha256:1234567890",
                "--workdir",
                tmp_path,
            ],
            obj={},
            standalone_mode=False,
        )
        mock_selectors.assert_called_once()
        call_kwargs = mock_image_processor.call_args.kwargs
        assert "db_getter" in call_kwargs
        assert call_kwargs["workdir"] == tmp_path

    def test_db_getter_closure_passes_selectors_to_get_rpmdb(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_image_processor: MagicMock,
        mock_inspect_image_ref: MagicMock,
        mock_get_images_from_inspection: MagicMock,
        create_set_output_and_status_mock: MagicMock,
        mock_aggregate_results: MagicMock,
        mock_generate_images_processed_result: MagicMock,
        monkeypatch: MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Test that the db_getter closure passes layer_selectors to get_rpmdb"""
        expected_selectors = ["[0]"]
        image_ref = "quay.io/test/image@sha256:1234567890"
        mock_selectors = create_autospec(
            compute_layer_selectors,
            return_value={image_ref: expected_selectors},
        )
        monkeypatch.setattr(
            rpm_verifier, compute_layer_selectors.__name__, mock_selectors
        )
        mock_get_rpmdb = create_autospec(get_rpmdb, return_value=tmp_path)
        monkeypatch.setattr(rpm_verifier, "get_rpmdb", mock_get_rpmdb)

        create_set_output_and_status_mock(with_failures=False)

        rpm_verifier.main(  # pylint: disable=no-value-for-parameter
            args=[
                "--image-url",
                "quay.io/test/image:tag",
                "--image-digest",
                "sha256:1234567890",
                "--workdir",
                tmp_path,
            ],
            obj={},
            standalone_mode=False,
        )

        db_getter = mock_image_processor.call_args.kwargs["db_getter"]
        target_dir = Path("/tmp/test")
        db_getter(image_ref, target_dir)

        mock_get_rpmdb.assert_called_once_with(
            container_image=image_ref,
            target_dir=target_dir,
            runner=run,
            layer_selectors=expected_selectors,
            ostree=False,
        )

    def test_db_getter_closure_passes_none_for_unknown_image(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_image_processor: MagicMock,
        mock_inspect_image_ref: MagicMock,
        mock_get_images_from_inspection: MagicMock,
        create_set_output_and_status_mock: MagicMock,
        mock_aggregate_results: MagicMock,
        mock_generate_images_processed_result: MagicMock,
        monkeypatch: MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Test that the db_getter closure passes None when image has no selectors"""
        mock_selectors = create_autospec(
            compute_layer_selectors,
            return_value={},
        )
        monkeypatch.setattr(
            rpm_verifier, compute_layer_selectors.__name__, mock_selectors
        )
        mock_get_rpmdb = create_autospec(get_rpmdb, return_value=tmp_path)
        monkeypatch.setattr(rpm_verifier, "get_rpmdb", mock_get_rpmdb)

        create_set_output_and_status_mock(with_failures=False)

        rpm_verifier.main(  # pylint: disable=no-value-for-parameter
            args=[
                "--image-url",
                "quay.io/test/image:tag",
                "--image-digest",
                "sha256:1234567890",
                "--workdir",
                tmp_path,
            ],
            obj={},
            standalone_mode=False,
        )

        db_getter = mock_image_processor.call_args.kwargs["db_getter"]
        target_dir = Path("/tmp/test")
        db_getter("quay.io/other/image@sha256:unknown", target_dir)

        mock_get_rpmdb.assert_called_once_with(
            container_image="quay.io/other/image@sha256:unknown",
            target_dir=target_dir,
            runner=run,
            layer_selectors=None,
            ostree=False,
        )

    def test_db_getter_closure_passes_ostree_true(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_image_processor: MagicMock,
        mock_inspect_image_ref: MagicMock,
        mock_get_images_from_inspection: MagicMock,
        mock_detect_ostree_images: MagicMock,
        create_set_output_and_status_mock: MagicMock,
        mock_aggregate_results: MagicMock,
        mock_generate_images_processed_result: MagicMock,
        monkeypatch: MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Test that the db_getter closure passes ostree=True for OSTree images"""
        image_ref = "quay.io/test/image@sha256:1234567890"
        mock_detect_ostree_images.return_value = {image_ref}

        mock_get_rpmdb = create_autospec(get_rpmdb, return_value=tmp_path)
        monkeypatch.setattr(rpm_verifier, "get_rpmdb", mock_get_rpmdb)

        create_set_output_and_status_mock(with_failures=False)

        rpm_verifier.main(  # pylint: disable=no-value-for-parameter
            args=[
                "--image-url",
                "quay.io/test/image:tag",
                "--image-digest",
                "sha256:1234567890",
                "--workdir",
                tmp_path,
            ],
            obj={},
            standalone_mode=False,
        )

        db_getter = mock_image_processor.call_args.kwargs["db_getter"]
        target_dir = Path("/tmp/test")
        db_getter(image_ref, target_dir)

        mock_get_rpmdb.assert_called_once_with(
            container_image=image_ref,
            target_dir=target_dir,
            runner=run,
            layer_selectors=None,
            ostree=True,
        )

    def test_main_image_index_with_modelcar_selectors(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_image_processor: MagicMock,
        mock_inspect_image_ref: MagicMock,
        mock_get_images_from_inspection: MagicMock,
        create_set_output_and_status_mock: MagicMock,
        mock_aggregate_results: MagicMock,
        mock_generate_images_processed_result: MagicMock,
        monkeypatch: MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Test full path: image index -> multi-arch resolution -> ModelCar selectors"""
        mock_inspect_image_ref.return_value = IMAGE_INDEX_MANIFEST

        arch_images = [
            "quay.io/test/image@sha256:amd64digest",
            "quay.io/test/image@sha256:arm64digest",
        ]
        mock_get_images_from_inspection.return_value = arch_images

        mock_inspect_raw = create_autospec(
            inspect_raw_manifest, return_value=MODELCAR_MANIFEST
        )
        monkeypatch.setattr(rpm_verifier, "inspect_raw_manifest", mock_inspect_raw)

        mock_get_rpmdb = create_autospec(get_rpmdb, return_value=tmp_path)
        monkeypatch.setattr(rpm_verifier, "get_rpmdb", mock_get_rpmdb)

        create_set_output_and_status_mock(with_failures=False)

        rpm_verifier.main(  # pylint: disable=no-value-for-parameter
            args=[
                "--image-url",
                "quay.io/test/image:tag",
                "--image-digest",
                "sha256:indexdigest",
                "--workdir",
                tmp_path,
            ],
            obj={},
            standalone_mode=False,
        )

        assert mock_inspect_raw.call_count == 2
        mock_inspect_raw.assert_any_call(arch_images[0], run)
        mock_inspect_raw.assert_any_call(arch_images[1], run)

        db_getter = mock_image_processor.call_args.kwargs["db_getter"]
        target_dir = Path("/tmp/test")

        for img in arch_images:
            mock_get_rpmdb.reset_mock()
            db_getter(img, target_dir)
            mock_get_rpmdb.assert_called_once_with(
                container_image=img,
                target_dir=target_dir,
                runner=run,
                layer_selectors=["[0]"],
                ostree=False,
            )

    def test_prefetch_single_image_manifest(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_image_processor: MagicMock,
        mock_get_images_from_inspection: MagicMock,
        create_set_output_and_status_mock: MagicMock,
        mock_aggregate_results: MagicMock,  # pylint: disable=unused-argument
        mock_generate_images_processed_result: MagicMock,  # pylint: disable=unused-argument
        monkeypatch: MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Single-image manifest (has layers, no manifests) prefetches to avoid redundant call"""
        manifest = REGULAR_MANIFEST
        mock_inspect = create_autospec(inspect_image_ref, return_value=manifest)
        monkeypatch.setattr(rpm_verifier, inspect_image_ref.__name__, mock_inspect)

        mock_selectors = create_autospec(compute_layer_selectors, return_value={})
        monkeypatch.setattr(
            rpm_verifier, compute_layer_selectors.__name__, mock_selectors
        )

        create_set_output_and_status_mock(with_failures=False)

        rpm_verifier.main(  # pylint: disable=no-value-for-parameter
            args=[
                "--image-url",
                "quay.io/test/image:tag",
                "--image-digest",
                "sha256:1234567890",
                "--workdir",
                tmp_path,
            ],
            obj={},
            standalone_mode=False,
        )

        mock_selectors.assert_called_once()
        _, call_kwargs = mock_selectors.call_args
        assert call_kwargs["manifests"] == {
            "quay.io/test/image@sha256:1234567890": manifest
        }

    def test_prefetch_skipped_for_image_index(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_image_processor: MagicMock,
        mock_get_images_from_inspection: MagicMock,
        create_set_output_and_status_mock: MagicMock,
        mock_aggregate_results: MagicMock,  # pylint: disable=unused-argument
        mock_generate_images_processed_result: MagicMock,  # pylint: disable=unused-argument
        monkeypatch: MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Image index manifest (has manifests, no layers) does not prefetch"""
        mock_inspect = create_autospec(
            inspect_image_ref, return_value=IMAGE_INDEX_MANIFEST
        )
        monkeypatch.setattr(rpm_verifier, inspect_image_ref.__name__, mock_inspect)

        mock_selectors = create_autospec(compute_layer_selectors, return_value={})
        monkeypatch.setattr(
            rpm_verifier, compute_layer_selectors.__name__, mock_selectors
        )

        create_set_output_and_status_mock(with_failures=False)

        rpm_verifier.main(  # pylint: disable=no-value-for-parameter
            args=[
                "--image-url",
                "quay.io/test/image:tag",
                "--image-digest",
                "sha256:indexdigest",
                "--workdir",
                tmp_path,
            ],
            obj={},
            standalone_mode=False,
        )

        mock_selectors.assert_called_once()
        _, call_kwargs = mock_selectors.call_args
        assert call_kwargs["manifests"] is None

    def test_prefetch_skipped_for_non_conforming_manifest(
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mock_image_processor: MagicMock,
        mock_get_images_from_inspection: MagicMock,
        create_set_output_and_status_mock: MagicMock,
        mock_aggregate_results: MagicMock,  # pylint: disable=unused-argument
        mock_generate_images_processed_result: MagicMock,  # pylint: disable=unused-argument
        monkeypatch: MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Non-conforming manifest with both layers and manifests does not prefetch"""
        non_conforming = {
            "schemaVersion": 2,
            "layers": [{"digest": "sha256:abc"}],
            "manifests": [{"digest": "sha256:def"}],
        }
        mock_inspect = create_autospec(inspect_image_ref, return_value=non_conforming)
        monkeypatch.setattr(rpm_verifier, inspect_image_ref.__name__, mock_inspect)

        mock_selectors = create_autospec(compute_layer_selectors, return_value={})
        monkeypatch.setattr(
            rpm_verifier, compute_layer_selectors.__name__, mock_selectors
        )

        create_set_output_and_status_mock(with_failures=False)

        rpm_verifier.main(  # pylint: disable=no-value-for-parameter
            args=[
                "--image-url",
                "quay.io/test/image:tag",
                "--image-digest",
                "sha256:1234567890",
                "--workdir",
                tmp_path,
            ],
            obj={},
            standalone_mode=False,
        )

        mock_selectors.assert_called_once()
        _, call_kwargs = mock_selectors.call_args
        assert call_kwargs["manifests"] is None


# ============================================================
# Retry logic tests
# ============================================================


class TestIsTransientError:
    """Test _is_transient_error helper"""

    @pytest.mark.parametrize(
        "stderr",
        [
            "HTTP 502 Bad Gateway",
            "503 Service Unavailable",
            "rate limit exceeded 429",
            "connection reset by peer",
            "connection refused",
            "Could not resolve host: quay.io",
            "unexpected end of JSON input",
            "unexpected EOF",
            "dial tcp: lookup quay.io: ETIMEDOUT",
            "TLS handshake timeout",
        ],
    )
    def test_transient_errors_detected(self, stderr: str) -> None:
        """Test that known transient error patterns are detected"""
        err = CalledProcessError(1, "cmd", stderr=stderr)
        assert _is_transient_error(err) is True

    @pytest.mark.parametrize(
        "stderr",
        [
            "image not found",
            "manifest unknown",
            "unauthorized: access denied",
            "invalid reference format",
        ],
    )
    def test_permanent_errors_not_detected(self, stderr: str) -> None:
        """Test that permanent errors are not classified as transient"""
        err = CalledProcessError(1, "cmd", stderr=stderr)
        assert _is_transient_error(err) is False

    def test_no_stderr(self) -> None:
        """Test that errors with no stderr are not transient"""
        err = CalledProcessError(1, "cmd", stderr=None)
        assert _is_transient_error(err) is False

    def test_non_called_process_error(self) -> None:
        """Test that non-CalledProcessError exceptions are not transient"""
        assert _is_transient_error(RuntimeError("something")) is False

    def test_log_retry_prefers_stderr_over_exception_str(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Retry logs should show oc/skopeo stderr (the matched failure reason)"""
        retry_state = MagicMock()
        retry_state.next_action.sleep = 5.0
        retry_state.attempt_number = 1
        retry_state.outcome.exception.return_value = CalledProcessError(
            1,
            ["oc", "image", "extract", "my-image"],
            stderr="error: unable to extract layer sha256:abc: unexpected EOF",
        )

        _log_retry(retry_state)

        err = capsys.readouterr().err
        assert "attempt 1/4" in err
        assert "unexpected EOF" in err
        assert "['oc'" not in err

    def test_log_retry_decodes_bytes_stderr(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Retry logs decode bytes stderr the same way as string stderr"""
        retry_state = MagicMock()
        retry_state.next_action.sleep = 5.0
        retry_state.attempt_number = 2
        retry_state.outcome.exception.return_value = CalledProcessError(
            1,
            "oc",
            stderr=b"unexpected EOF",
        )

        _log_retry(retry_state)

        err = capsys.readouterr().err
        assert "attempt 2/4" in err
        assert "unexpected EOF" in err

    def test_log_retry_falls_back_without_stderr(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Retry logs fall back to str(exception) when stderr is missing"""
        retry_state = MagicMock()
        retry_state.next_action.sleep = 5.0
        retry_state.attempt_number = 1
        retry_state.outcome.exception.return_value = RuntimeError("boom")

        _log_retry(retry_state)

        err = capsys.readouterr().err
        assert "attempt 1/4" in err
        assert "boom" in err


class TestGetRpmdbRetry:
    """Test retry behavior of get_rpmdb"""

    @pytest.fixture(autouse=True)
    def _disable_wait(self, monkeypatch: MonkeyPatch) -> None:
        """Disable retry wait for fast tests"""
        monkeypatch.setattr(
            get_rpmdb.retry,  # type: ignore[attr-defined]
            "wait",
            wait_none(),
        )

    def test_retries_on_transient_error(self, tmp_path: Path) -> None:
        """Test that transient errors trigger a retry"""
        mock_runner = create_autospec(run)
        transient_error = CalledProcessError(1, "oc", stderr="HTTP 502 Bad Gateway")
        call_count = 0

        def _side_effect(*_args: Any, **_kwargs: Any) -> MagicMock:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise transient_error
            legacy_dir = tmp_path / "var_lib_rpm"
            legacy_dir.mkdir(exist_ok=True)
            (legacy_dir / "rpmdb.sqlite").touch()
            return MagicMock()

        mock_runner.side_effect = _side_effect

        result = get_rpmdb(
            container_image="my-image",
            target_dir=tmp_path,
            runner=mock_runner,
        )
        assert mock_runner.call_count == 2
        assert result == tmp_path / "var_lib_rpm"

    def test_no_retry_on_permanent_error(self, tmp_path: Path) -> None:
        """Test that permanent errors fail immediately without retry"""
        mock_runner = create_autospec(run)
        permanent_error = CalledProcessError(1, "oc", stderr="image not found")
        mock_runner.side_effect = permanent_error

        with pytest.raises(CalledProcessError):
            get_rpmdb(
                container_image="my-image",
                target_dir=tmp_path,
                runner=mock_runner,
            )
        assert mock_runner.call_count == 1

    def test_exhausts_retries(self, tmp_path: Path) -> None:
        """Test that retries are exhausted after max attempts"""
        mock_runner = create_autospec(run)
        transient_error = CalledProcessError(1, "oc", stderr="503 Service Unavailable")
        mock_runner.side_effect = transient_error

        with pytest.raises(CalledProcessError):
            get_rpmdb(
                container_image="my-image",
                target_dir=tmp_path,
                runner=mock_runner,
            )
        assert mock_runner.call_count == 4

    def test_retry_clears_partial_extract_dirs(self, tmp_path: Path) -> None:
        """Retry after a partial extract must start from empty destination dirs.

        A transient mid-extract failure can leave files behind; without
        clearing those dirs, oc fails the retry with 'directory must be empty'
        even when the pull would succeed.
        """
        mock_runner = create_autospec(run)
        call_count = 0

        def _extract_dirs_nonempty() -> bool:
            for name in ("var_lib_rpm", "usr_lib_sysimage_rpm"):
                directory = tmp_path / name
                if directory.exists() and any(directory.iterdir()):
                    return True
            return False

        def _side_effect(*_args: Any, **_kwargs: Any) -> MagicMock:
            nonlocal call_count
            call_count += 1
            legacy_dir = tmp_path / "var_lib_rpm"
            if _extract_dirs_nonempty():
                raise CalledProcessError(
                    1, "oc", stderr="error: directory must be empty"
                )
            if call_count == 1:
                # First attempt: leave a partial DB, then fail transiently.
                (legacy_dir / "rpmdb.sqlite").write_bytes(b"partial")
                raise CalledProcessError(1, "oc", stderr="unexpected EOF")
            # Later attempt with empty dirs: succeed.
            (legacy_dir / "rpmdb.sqlite").touch()
            return MagicMock()

        mock_runner.side_effect = _side_effect

        result = get_rpmdb(
            container_image="my-image",
            target_dir=tmp_path,
            runner=mock_runner,
        )
        assert mock_runner.call_count == 2
        assert result == tmp_path / "var_lib_rpm"


def test_inspect_raw_manifest() -> None:
    """Test inspect_raw_manifest calls skopeo correctly"""
    mock_runner = create_autospec(run)
    mock_runner.return_value.stdout = '{"schemaVersion": 2}'
    image_ref = "quay.io/test/image@sha256:abc123"
    result = inspect_raw_manifest(image_ref=image_ref, runner=mock_runner)
    mock_runner.assert_called_once()
    assert mock_runner.call_args.args[0] == [
        "skopeo",
        "inspect",
        "--raw",
        f"docker://{image_ref}",
    ]
    assert result == {"schemaVersion": 2}


class TestGetRpmdbLayerIndices:
    """Test get_rpmdb_layer_indices"""

    def test_modelcar_manifest_skips_model_layers(self) -> None:
        """Test that model layers with olot annotations are skipped"""
        result = get_rpmdb_layer_indices(MODELCAR_MANIFEST)
        assert result == [0]

    def test_regular_manifest_keeps_all_layers(self) -> None:
        """Test that layers without annotations are all kept"""
        result = get_rpmdb_layer_indices(REGULAR_MANIFEST)
        assert result == [0, 1]

    def test_empty_manifest(self) -> None:
        """Test manifest with no layers"""
        result = get_rpmdb_layer_indices({"layers": []})
        assert not result

    def test_olot_layer_with_rpm_path_is_kept(self) -> None:
        """Test that an olot layer pointing to RPM DB path is not skipped"""
        manifest: dict[str, Any] = {
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "size": 100,
                    "digest": "sha256:rpmlayer",
                    "annotations": {
                        "olot.layer.content.inlayerpath": "/var/lib/rpm/db.sqlite",
                    },
                },
            ]
        }
        result = get_rpmdb_layer_indices(manifest)
        assert result == [0]

    def test_olot_layer_with_rpm_path_no_trailing_slash_is_kept(self) -> None:
        """Test that inlayerpath pointing to /var/lib/rpm (no slash) is kept"""
        manifest: dict[str, Any] = {
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "size": 100,
                    "digest": "sha256:rpmlayer",
                    "annotations": {
                        "olot.layer.content.inlayerpath": "/var/lib/rpm",
                        "olot.layer.content.type": "directory",
                    },
                },
            ]
        }
        result = get_rpmdb_layer_indices(manifest)
        assert result == [0]

    def test_olot_layer_with_usr_share_rpm_is_kept(self) -> None:
        """Test that inlayerpath pointing to /usr/share/rpm (OSTree) is kept"""
        manifest: dict[str, Any] = {
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "size": 100,
                    "digest": "sha256:rpmlayer",
                    "annotations": {
                        "olot.layer.content.inlayerpath": "/usr/share/rpm/rpmdb.sqlite",
                        "olot.layer.content.type": "file",
                    },
                },
            ]
        }
        result = get_rpmdb_layer_indices(manifest)
        assert result == [0]

    def test_non_olot_annotations_are_ignored(self) -> None:
        """Test that non-olot annotations don't trigger skipping"""
        manifest: dict[str, Any] = {
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "size": 100,
                    "digest": "sha256:layer1",
                    "annotations": {
                        "org.opencontainers.image.title": "some-file",
                    },
                },
            ]
        }
        result = get_rpmdb_layer_indices(manifest)
        assert result == [0]

    def test_olot_annotation_missing_inlayerpath_is_included(self) -> None:
        """Test that olot layer without inlayerpath is included for safety"""
        manifest: dict[str, Any] = {
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "size": 100,
                    "digest": "sha256:mystery",
                    "annotations": {
                        "olot.layer.content.type": "unknown",
                    },
                },
            ]
        }
        result = get_rpmdb_layer_indices(manifest)
        assert result == [0]

    def test_null_annotations_treated_as_absent(self) -> None:
        """Test that annotations: null doesn't crash"""
        manifest: dict[str, Any] = {
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "size": 100,
                    "digest": "sha256:layer1",
                    "annotations": None,
                },
            ]
        }
        result = get_rpmdb_layer_indices(manifest)
        assert result == [0]


class TestComputeLayerSelectors:
    """Test compute_layer_selectors"""

    def test_modelcar_image_gets_selector(self) -> None:
        """Test ModelCar image gets a layer selector"""
        mock_runner = create_autospec(run)
        mock_runner.return_value.stdout = json.dumps(MODELCAR_MANIFEST)
        result = compute_layer_selectors(
            ["registry/repo@sha256:abc"], runner=mock_runner
        )
        assert result == {"registry/repo@sha256:abc": ["[0]"]}

    def test_regular_image_gets_no_selector(self) -> None:
        """Test regular image produces no selector"""
        mock_runner = create_autospec(run)
        mock_runner.return_value.stdout = json.dumps(REGULAR_MANIFEST)
        result = compute_layer_selectors(
            ["registry/repo@sha256:abc"], runner=mock_runner
        )
        assert not result

    def test_inspect_failure_is_skipped(self) -> None:
        """Test that inspect failures are silently skipped"""
        mock_runner = create_autospec(run)
        mock_runner.side_effect = CalledProcessError(1, "skopeo", stderr="error")
        result = compute_layer_selectors(
            ["registry/repo@sha256:abc"], runner=mock_runner
        )
        assert not result

    def test_non_dict_manifest_is_skipped(self) -> None:
        """Test that a non-dict manifest (e.g. JSON array) is silently skipped"""
        mock_runner = create_autospec(run)
        mock_runner.return_value.stdout = json.dumps([{"not": "a manifest"}])
        result = compute_layer_selectors(
            ["registry/repo@sha256:abc"], runner=mock_runner
        )
        assert not result

    def test_non_json_manifest_is_skipped(self) -> None:
        """Test that invalid JSON from inspect is silently skipped"""
        mock_runner = create_autospec(run)
        mock_runner.return_value.stdout = "not valid json"
        result = compute_layer_selectors(
            ["registry/repo@sha256:abc"], runner=mock_runner
        )
        assert not result

    def test_non_contiguous_layer_selectors(self) -> None:
        """Test that non-contiguous skippable layers produce correct selectors"""
        manifest: dict[str, Any] = {
            "schemaVersion": 2,
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "size": 100,
                    "digest": "sha256:base",
                },
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "size": 200,
                    "digest": "sha256:model1",
                    "annotations": {
                        "olot.layer.content.inlayerpath": "/models/a.bin",
                        "olot.layer.content.type": "file",
                    },
                },
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "size": 300,
                    "digest": "sha256:mid",
                },
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "size": 400,
                    "digest": "sha256:model2",
                    "annotations": {
                        "olot.layer.content.inlayerpath": "/models/b.bin",
                        "olot.layer.content.type": "file",
                    },
                },
            ],
        }
        mock_runner = create_autospec(run)
        mock_runner.return_value.stdout = json.dumps(manifest)
        result = compute_layer_selectors(
            ["registry/repo@sha256:abc"], runner=mock_runner
        )
        assert result == {"registry/repo@sha256:abc": ["[0]", "[2]"]}

    def test_all_layers_skippable_returns_no_selector(self) -> None:
        """Test that an image where all layers are OLOT-annotated gets no selector"""
        manifest: dict[str, Any] = {
            "schemaVersion": 2,
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "size": 200,
                    "digest": "sha256:model1",
                    "annotations": {
                        "olot.layer.content.inlayerpath": "/models/a.bin",
                        "olot.layer.content.type": "file",
                    },
                },
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "size": 400,
                    "digest": "sha256:model2",
                    "annotations": {
                        "olot.layer.content.inlayerpath": "/models/b.bin",
                        "olot.layer.content.type": "file",
                    },
                },
            ],
        }
        mock_runner = create_autospec(run)
        mock_runner.return_value.stdout = json.dumps(manifest)
        result = compute_layer_selectors(
            ["registry/repo@sha256:abc"], runner=mock_runner
        )
        assert not result

    def test_mixed_images(self) -> None:
        """Test mix of ModelCar and regular images"""
        mock_runner = create_autospec(run)
        mock_runner.return_value.stdout = json.dumps(MODELCAR_MANIFEST)

        def side_effect(*args, **kwargs):  # pylint: disable=unused-argument
            img_arg = args[0][3]
            result = MagicMock()
            if "modelcar" in img_arg:
                result.stdout = json.dumps(MODELCAR_MANIFEST)
            else:
                result.stdout = json.dumps(REGULAR_MANIFEST)
            return result

        mock_runner.side_effect = side_effect
        result = compute_layer_selectors(
            ["registry/modelcar@sha256:a", "registry/regular@sha256:b"],
            runner=mock_runner,
        )
        assert "registry/modelcar@sha256:a" in result
        assert "registry/regular@sha256:b" not in result


class TestInspectRawManifestRetry:
    """Test retry behavior of inspect_raw_manifest"""

    @pytest.fixture(autouse=True)
    def _disable_wait(self, monkeypatch: MonkeyPatch) -> None:
        """Disable retry wait for fast tests"""
        monkeypatch.setattr(
            inspect_raw_manifest.retry,  # type: ignore[attr-defined]
            "wait",
            wait_none(),
        )

    def test_retries_on_transient_error(self) -> None:
        """Test that transient errors trigger a retry"""
        mock_runner = create_autospec(run)
        transient_error = CalledProcessError(
            1, "skopeo", stderr="connection reset by peer"
        )
        success_result = MagicMock()
        success_result.stdout = '{"schemaVersion": 2}'
        mock_runner.side_effect = [transient_error, success_result]

        result = inspect_raw_manifest(
            image_ref="quay.io/test/image@sha256:abc",
            runner=mock_runner,
        )
        assert mock_runner.call_count == 2
        assert result == {"schemaVersion": 2}

    def test_no_retry_on_permanent_error(self) -> None:
        """Test that permanent errors fail immediately"""
        mock_runner = create_autospec(run)
        permanent_error = CalledProcessError(1, "skopeo", stderr="manifest unknown")
        mock_runner.side_effect = permanent_error

        with pytest.raises(CalledProcessError):
            inspect_raw_manifest(
                image_ref="quay.io/test/image@sha256:abc",
                runner=mock_runner,
            )
        assert mock_runner.call_count == 1

    def test_exhausts_retries(self) -> None:
        """Test that retries are exhausted after max attempts"""
        mock_runner = create_autospec(run)
        transient_error = CalledProcessError(
            1, "skopeo", stderr="503 Service Unavailable"
        )
        mock_runner.side_effect = transient_error

        with pytest.raises(CalledProcessError):
            inspect_raw_manifest(
                image_ref="quay.io/test/image@sha256:abc",
                runner=mock_runner,
            )
        assert mock_runner.call_count == 4
