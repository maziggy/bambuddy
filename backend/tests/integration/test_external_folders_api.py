"""Integration tests for External Folder API endpoints."""

import os
import tempfile
from pathlib import Path

import pytest
from httpx import AsyncClient


@pytest.fixture(autouse=True)
def _enable_external_roots(monkeypatch, tmp_path):
    """Permit pytest's ``tmp_path`` tree as a valid external root.

    After the GHSA-r2qv I1 fix, external folders are opt-in via the
    ``BAMBUDDY_EXTERNAL_ROOTS`` env var (empty by default → feature
    disabled). The test suite's external dirs live under pytest's
    per-session ``tmp_path`` root, which is a subtree of the OS tmp
    dir, so allowlisting the parent of ``tmp_path`` lets every test
    folder fixture pass the new validator. Autouse so individual tests
    don't have to know the env var exists.
    """
    monkeypatch.setenv("BAMBUDDY_EXTERNAL_ROOTS", str(tmp_path.parent))


class TestExternalFolderCreation:
    """Tests for POST /library/folders/external."""

    @pytest.fixture
    def external_dir(self, tmp_path):
        """Create a temporary directory to act as an external folder."""
        ext_dir = tmp_path / "nas_share"
        ext_dir.mkdir()
        # Add some test files
        (ext_dir / "benchy.3mf").write_bytes(b"fake3mf")
        (ext_dir / "bracket.stl").write_bytes(b"fakestl")
        (ext_dir / "print.gcode").write_text("G28\nG1 X10 Y10")
        (ext_dir / "readme.txt").write_text("not a print file")
        (ext_dir / ".hidden.3mf").write_bytes(b"hidden")
        return ext_dir

    @pytest.fixture
    def nested_external_dir(self, external_dir):
        """Create a nested subdirectory in the external folder."""
        sub = external_dir / "subfolder"
        sub.mkdir()
        (sub / "nested_part.stl").write_bytes(b"nestedstl")
        return external_dir

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_external_folder(self, async_client: AsyncClient, db_session, external_dir):
        """Verify external folder can be created with valid path."""
        data = {
            "name": "NAS Prints",
            "external_path": str(external_dir),
            "readonly": True,
            "show_hidden": False,
        }
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 200
        result = response.json()
        assert result["name"] == "NAS Prints"
        assert result["is_external"] is True
        assert result["external_readonly"] is True
        assert result["external_show_hidden"] is False
        assert result["external_path"] == str(external_dir.resolve())

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_external_folder_nonexistent_path(self, async_client: AsyncClient, db_session, tmp_path):
        """Verify 400 for non-existent path within an allowed root.

        After GHSA-r2qv I1 the allowlist check runs before the existence
        check, so the test path must be inside ``BAMBUDDY_EXTERNAL_ROOTS``
        (= ``tmp_path.parent`` per ``_enable_external_roots``) to actually
        exercise the existence branch rather than the allowlist branch.
        """
        bad_path = tmp_path / "nonexistent" / "subdir"
        data = {
            "name": "Bad Path",
            "external_path": str(bad_path),
        }
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 400
        assert "does not exist" in response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_external_folder_outside_allowlist_blocked(self, async_client: AsyncClient, db_session):
        """Paths outside ``BAMBUDDY_EXTERNAL_ROOTS`` are rejected (GHSA-r2qv I1).

        Prior behaviour was a denylist (``/proc``, ``/sys``, ``/dev``, etc);
        anything not enumerated passed, including ``/data`` containing
        other users' archives. The allowlist replacement defaults to the
        empty set; this test confirms that a path outside the (tmp-path)
        allowlist set up by ``_enable_external_roots`` is rejected.
        ``/proc`` is the canonical example of a system directory that
        any operator allowlist would never legitimately include.
        """
        data = {
            "name": "System",
            "external_path": "/proc",
        }
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 400
        assert "not within an allowed external root" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_external_folder_file_not_dir(self, async_client: AsyncClient, db_session, tmp_path):
        """Verify 400 when path is a file, not directory."""
        file_path = tmp_path / "not_a_dir.txt"
        file_path.write_text("hello")
        data = {
            "name": "Not A Dir",
            "external_path": str(file_path),
        }
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 400
        assert "not a directory" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_create_external_folder_duplicate_path(self, async_client: AsyncClient, db_session, external_dir):
        """Verify 409 when same path already linked."""
        data = {
            "name": "First",
            "external_path": str(external_dir),
        }
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 200

        data["name"] = "Duplicate"
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 409
        assert "already exists" in response.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_external_folder_appears_in_tree(self, async_client: AsyncClient, db_session, external_dir):
        """Verify external folder shows up in folder tree with external fields."""
        data = {
            "name": "My NAS",
            "external_path": str(external_dir),
            "readonly": True,
        }
        await async_client.post("/api/v1/library/folders/external", json=data)

        response = await async_client.get("/api/v1/library/folders")
        assert response.status_code == 200
        folders = response.json()
        ext_folder = next((f for f in folders if f["name"] == "My NAS"), None)
        assert ext_folder is not None
        assert ext_folder["is_external"] is True
        assert ext_folder["external_readonly"] is True


def find_folder_in_tree(folders: list, name: str) -> dict | None:
    """Recursively search a folder tree for a folder by name."""
    for f in folders:
        if f["name"] == name:
            return f
        result = find_folder_in_tree(f.get("children", []), name)
        if result:
            return result
    return None


def collect_folder_names(folders: list) -> list[str]:
    """Recursively collect all folder names from a tree."""
    names = []
    for f in folders:
        names.append(f["name"])
        names.extend(collect_folder_names(f.get("children", [])))
    return names


class TestExternalFolderScan:
    """Tests for POST /library/folders/{id}/scan."""

    @pytest.fixture
    def external_dir(self, tmp_path):
        """Create a temporary directory with test files."""
        ext_dir = tmp_path / "prints"
        ext_dir.mkdir()
        (ext_dir / "benchy.3mf").write_bytes(b"fake3mf")
        (ext_dir / "bracket.stl").write_bytes(b"fakestl")
        (ext_dir / "print.gcode").write_text("G28\nG1 X10 Y10")
        (ext_dir / "readme.txt").write_text("not a print file")
        (ext_dir / ".hidden.3mf").write_bytes(b"hidden")
        sub = ext_dir / "subfolder"
        sub.mkdir()
        (sub / "nested.stl").write_bytes(b"nested")
        return ext_dir

    @pytest.fixture
    async def external_folder(self, async_client, db_session, external_dir):
        """Create an external folder via API."""
        data = {
            "name": "Scan Test",
            "external_path": str(external_dir),
            "readonly": True,
            "show_hidden": False,
        }
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        return response.json()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_discovers_files(self, async_client: AsyncClient, db_session, external_folder):
        """Verify scan discovers supported files and creates subfolders."""
        response = await async_client.post(f"/api/v1/library/folders/{external_folder['id']}/scan")
        assert response.status_code == 200
        result = response.json()
        # Should find: benchy.3mf, bracket.stl, print.gcode (root) + subfolder/nested.stl
        # Should skip: readme.txt (unsupported), .hidden.3mf (hidden)
        assert result["added"] == 4
        assert result["removed"] == 0

        # Root folder should have 3 files (nested.stl is in subfolder)
        response = await async_client.get(f"/api/v1/library/files?folder_id={external_folder['id']}")
        root_files = response.json()
        assert len(root_files) == 3
        root_filenames = {f["filename"] for f in root_files}
        assert root_filenames == {"benchy.3mf", "bracket.stl", "print.gcode"}

        # Subfolder should exist in the tree and contain nested.stl
        response = await async_client.get("/api/v1/library/folders")
        folders = response.json()
        subfolder = find_folder_in_tree(folders, "subfolder")
        assert subfolder is not None
        assert subfolder["is_external"] is True
        assert subfolder["parent_id"] == external_folder["id"]

        response = await async_client.get(f"/api/v1/library/files?folder_id={subfolder['id']}")
        sub_files = response.json()
        assert len(sub_files) == 1
        assert sub_files[0]["filename"] == "nested.stl"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_skips_hidden_files(self, async_client: AsyncClient, db_session, external_folder):
        """Verify hidden files are skipped by default."""
        await async_client.post(f"/api/v1/library/folders/{external_folder['id']}/scan")

        # List files in root folder
        response = await async_client.get(f"/api/v1/library/files?folder_id={external_folder['id']}")
        assert response.status_code == 200
        files = response.json()
        filenames = [f["filename"] for f in files]
        assert ".hidden.3mf" not in filenames

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_shows_hidden_when_enabled(self, async_client: AsyncClient, db_session, external_dir):
        """Verify hidden files found when show_hidden=True."""
        data = {
            "name": "Show Hidden Test",
            "external_path": str(external_dir),
            "show_hidden": True,
        }
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        folder = response.json()

        response = await async_client.post(f"/api/v1/library/folders/{folder['id']}/scan")
        result = response.json()
        # Now should also find .hidden.3mf → 5 total
        assert result["added"] == 5

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_idempotent(self, async_client: AsyncClient, db_session, external_folder):
        """Verify scanning twice doesn't duplicate files."""
        response1 = await async_client.post(f"/api/v1/library/folders/{external_folder['id']}/scan")
        assert response1.json()["added"] == 4

        response2 = await async_client.post(f"/api/v1/library/folders/{external_folder['id']}/scan")
        assert response2.json()["added"] == 0
        assert response2.json()["removed"] == 0

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_removes_deleted_files(
        self, async_client: AsyncClient, db_session, external_folder, external_dir
    ):
        """Verify scan removes entries for files no longer on disk."""
        await async_client.post(f"/api/v1/library/folders/{external_folder['id']}/scan")

        # Delete a file from disk
        (external_dir / "bracket.stl").unlink()

        response = await async_client.post(f"/api/v1/library/folders/{external_folder['id']}/scan")
        result = response.json()
        assert result["removed"] == 1
        assert result["added"] == 0

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_indexes_pre_existing_markdown(
        self, async_client: AsyncClient, db_session, external_folder, external_dir
    ):
        """Scan should index a README.md already on disk (#2520 item 1).

        Markdown dropped into the folder by external tools (not the Upload
        dialog) must be picked up so the Folder Readme panel can show it.
        """
        (external_dir / "README.md").write_text("# Fishing Floats\n\nDescription.")

        response = await async_client.post(f"/api/v1/library/folders/{external_folder['id']}/scan")
        assert response.status_code == 200
        # 4 supported files from the fixture + the new README.md
        assert response.json()["added"] == 5

        response = await async_client.get(f"/api/v1/library/files?folder_id={external_folder['id']}")
        root_filenames = {f["filename"] for f in response.json()}
        assert "README.md" in root_filenames

        # Readme panel can now resolve it.
        response = await async_client.get(f"/api/v1/library/folders/{external_folder['id']}/readme")
        assert response.status_code == 200
        assert response.json()["filename"] == "README.md"
        assert "Fishing Floats" in response.json()["content"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_preserves_uploaded_markdown(self, async_client: AsyncClient, db_session, tmp_path):
        """Scanning must not delete an uploaded README.md (#2520 destructive-cleanup bug).

        Before the fix, .md was absent from _SCANNABLE_EXTENSIONS, so an
        uploaded markdown record was never re-found during the walk and the
        cleanup pass purged it — the Readme panel then 404'd and hid.
        """
        import io

        writable_dir = tmp_path / "writable"
        writable_dir.mkdir()
        response = await async_client.post(
            "/api/v1/library/folders/external",
            json={"name": "Writable", "external_path": str(writable_dir), "readonly": False},
        )
        folder = response.json()

        upload = await async_client.post(
            f"/api/v1/library/files?folder_id={folder['id']}",
            files={"file": ("README.md", io.BytesIO(b"# Model\n\nHello"), "text/markdown")},
        )
        assert upload.status_code in (200, 201)

        # Panel works before the scan.
        readme = await async_client.get(f"/api/v1/library/folders/{folder['id']}/readme")
        assert readme.status_code == 200

        # The scan that used to nuke the record.
        scan = await async_client.post(f"/api/v1/library/folders/{folder['id']}/scan")
        assert scan.status_code == 200
        assert scan.json()["removed"] == 0

        # Record and panel survive.
        readme = await async_client.get(f"/api/v1/library/folders/{folder['id']}/readme")
        assert readme.status_code == 200
        assert readme.json()["filename"] == "README.md"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_preserves_non_scannable_file_on_disk(self, async_client: AsyncClient, db_session, tmp_path):
        """Cleanup must gate on disk presence, not scannable-extension membership (#2520).

        Any uploaded file whose extension is outside _SCANNABLE_EXTENSIONS
        (here a .txt) stays on disk, so its DB record must survive a scan
        rather than being treated as deleted.
        """
        import io

        writable_dir = tmp_path / "writable_txt"
        writable_dir.mkdir()
        response = await async_client.post(
            "/api/v1/library/folders/external",
            json={"name": "Writable Txt", "external_path": str(writable_dir), "readonly": False},
        )
        folder = response.json()

        upload = await async_client.post(
            f"/api/v1/library/files?folder_id={folder['id']}",
            files={"file": ("notes.txt", io.BytesIO(b"keep me"), "text/plain")},
        )
        assert upload.status_code in (200, 201)

        scan = await async_client.post(f"/api/v1/library/folders/{folder['id']}/scan")
        assert scan.status_code == 200
        assert scan.json()["removed"] == 0

        files = await async_client.get(f"/api/v1/library/files?folder_id={folder['id']}")
        assert "notes.txt" in {f["filename"] for f in files.json()}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_non_external_folder_fails(self, async_client: AsyncClient, db_session):
        """Verify scan fails on regular (non-external) folder."""
        # Create a regular folder
        data = {"name": "Regular Folder"}
        response = await async_client.post("/api/v1/library/folders", json=data)
        folder = response.json()

        response = await async_client.post(f"/api/v1/library/folders/{folder['id']}/scan")
        assert response.status_code == 400
        assert "not an external" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_files_marked_external(self, async_client: AsyncClient, db_session, external_folder):
        """Verify scanned files have is_external=True in root and subfolders."""
        await async_client.post(f"/api/v1/library/folders/{external_folder['id']}/scan")

        # Check root folder files
        response = await async_client.get(f"/api/v1/library/files?folder_id={external_folder['id']}")
        files = response.json()
        assert len(files) > 0
        for f in files:
            assert f["is_external"] is True

        # Check subfolder files
        response = await async_client.get("/api/v1/library/folders")
        folders = response.json()
        subfolder = find_folder_in_tree(folders, "subfolder")
        assert subfolder is not None
        response = await async_client.get(f"/api/v1/library/files?folder_id={subfolder['id']}")
        sub_files = response.json()
        for f in sub_files:
            assert f["is_external"] is True

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_creates_nested_subfolders(self, async_client: AsyncClient, db_session, external_dir):
        """Verify deeply nested directories create correct folder hierarchy."""
        # Create nested structure: deep/nested/dir/model.stl
        deep = external_dir / "deep" / "nested" / "dir"
        deep.mkdir(parents=True)
        (deep / "model.stl").write_bytes(b"deepstl")

        data = {
            "name": "Nested Test",
            "external_path": str(external_dir),
            "readonly": True,
            "show_hidden": False,
        }
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        root = response.json()

        response = await async_client.post(f"/api/v1/library/folders/{root['id']}/scan")
        assert response.status_code == 200

        # Verify folder chain: root -> deep -> nested -> dir
        response = await async_client.get("/api/v1/library/folders")
        all_folders = response.json()

        deep = find_folder_in_tree(all_folders, "deep")
        assert deep is not None
        assert deep["parent_id"] == root["id"]
        assert deep["is_external"] is True

        nested = find_folder_in_tree(all_folders, "nested")
        assert nested is not None
        assert nested["parent_id"] == deep["id"]

        dir_folder = find_folder_in_tree(all_folders, "dir")
        assert dir_folder is not None
        assert dir_folder["parent_id"] == nested["id"]

        # model.stl should be in the "dir" folder
        response = await async_client.get(f"/api/v1/library/files?folder_id={dir_folder['id']}")
        files = response.json()
        assert len(files) == 1
        assert files[0]["filename"] == "model.stl"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_skips_hidden_directories(self, async_client: AsyncClient, db_session, external_dir):
        """Verify hidden directories are skipped when show_hidden=False."""
        hidden_dir = external_dir / ".hidden_dir"
        hidden_dir.mkdir()
        (hidden_dir / "secret.stl").write_bytes(b"secret")

        data = {
            "name": "Hidden Dir Test",
            "external_path": str(external_dir),
            "readonly": True,
            "show_hidden": False,
        }
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        root = response.json()

        response = await async_client.post(f"/api/v1/library/folders/{root['id']}/scan")
        result = response.json()
        # Should find 4 files (root 3 + subfolder/nested.stl) but NOT .hidden_dir/secret.stl
        assert result["added"] == 4

        # No ".hidden_dir" folder should be created
        response = await async_client.get("/api/v1/library/folders")
        folder_names = collect_folder_names(response.json())
        assert ".hidden_dir" not in folder_names

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_removes_deleted_subfolder(
        self, async_client: AsyncClient, db_session, external_folder, external_dir
    ):
        """Verify scan removes empty subfolder entries when directory deleted from disk."""
        await async_client.post(f"/api/v1/library/folders/{external_folder['id']}/scan")

        # Verify subfolder exists
        response = await async_client.get("/api/v1/library/folders")
        subfolder = find_folder_in_tree(response.json(), "subfolder")
        assert subfolder is not None

        # Delete the subfolder from disk
        import shutil

        shutil.rmtree(external_dir / "subfolder")

        # Re-scan
        response = await async_client.post(f"/api/v1/library/folders/{external_folder['id']}/scan")
        result = response.json()
        assert result["removed"] == 1  # nested.stl removed

        # Subfolder should be cleaned up (empty + directory gone)
        response = await async_client.get("/api/v1/library/folders")
        subfolder = find_folder_in_tree(response.json(), "subfolder")
        assert subfolder is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_subfolder_inherits_readonly(
        self, async_client: AsyncClient, db_session, external_folder, external_dir
    ):
        """Verify created subfolders inherit external_readonly from parent."""
        await async_client.post(f"/api/v1/library/folders/{external_folder['id']}/scan")

        response = await async_client.get("/api/v1/library/folders")
        subfolder = find_folder_in_tree(response.json(), "subfolder")
        assert subfolder is not None
        assert subfolder["external_readonly"] is True


class TestExternalFolderModifiedTime:
    """Filesystem mtime capture + recursive activity sort (#2680).

    The folder tree's "sort by recent activity" and the file pane's date sort
    must track the real on-disk mtime (``ls -t``), not the DB ``updated_at`` (the
    scan instant, identical across a bulk scan).
    """

    @staticmethod
    def _set_mtime(path: Path, epoch: float) -> None:
        os.utime(path, (epoch, epoch))

    @pytest.fixture
    async def make_folder(self, async_client, db_session):
        async def _make(ext_dir: Path, name: str = "MTime Test") -> dict:
            data = {
                "name": name,
                "external_path": str(ext_dir),
                "readonly": True,
                "show_hidden": False,
            }
            resp = await async_client.post("/api/v1/library/folders/external", json=data)
            assert resp.status_code == 200
            return resp.json()

        return _make

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_captures_file_fs_mtime(self, async_client, db_session, tmp_path, make_folder):
        """Each scanned file carries its real on-disk mtime, not the scan time."""
        ext = tmp_path / "prints"
        ext.mkdir()
        old = ext / "old.3mf"
        new = ext / "new.3mf"
        old.write_bytes(b"a")
        new.write_bytes(b"b")
        # old.3mf modified 2021-01-01, new.3mf modified 2024-01-01.
        self._set_mtime(old, 1609459200.0)  # 2021-01-01T00:00:00Z
        self._set_mtime(new, 1704067200.0)  # 2024-01-01T00:00:00Z

        folder = await make_folder(ext)
        await async_client.post(f"/api/v1/library/folders/{folder['id']}/scan")

        resp = await async_client.get(f"/api/v1/library/files?folder_id={folder['id']}")
        files = {f["filename"]: f for f in resp.json()}
        assert files["old.3mf"]["fs_modified_at"] is not None
        assert files["new.3mf"]["fs_modified_at"] is not None
        # The real mtime, not "now": the 2021 file must predate the 2024 file.
        assert files["old.3mf"]["fs_modified_at"] < files["new.3mf"]["fs_modified_at"]
        assert files["old.3mf"]["fs_modified_at"].startswith("2021")
        assert files["new.3mf"]["fs_modified_at"].startswith("2024")

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_rescan_refreshes_changed_file_mtime(self, async_client, db_session, tmp_path, make_folder):
        """A file edited over the mount re-sorts on the next scan (#2680)."""
        ext = tmp_path / "prints"
        ext.mkdir()
        f = ext / "part.3mf"
        f.write_bytes(b"a")
        self._set_mtime(f, 1609459200.0)  # 2021

        folder = await make_folder(ext)
        await async_client.post(f"/api/v1/library/folders/{folder['id']}/scan")

        # File touched later (samba edit); re-scan must pick up the new mtime.
        self._set_mtime(f, 1704067200.0)  # 2024
        await async_client.post(f"/api/v1/library/folders/{folder['id']}/scan")

        resp = await async_client.get(f"/api/v1/library/files?folder_id={folder['id']}")
        got = resp.json()[0]
        assert got["fs_modified_at"].startswith("2024")

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_recursive_activity_bubbles_deep_file_to_root(self, async_client, db_session, tmp_path, make_folder):
        """A freshly-added deep file lifts every ancestor's activity (#2680).

        ``a`` holds only an OLD file directly but a NEW file three levels down;
        ``b`` holds a MIDDLE-aged file directly. Recursive bubble must rank ``a``
        (newest descendant) ahead of ``b`` even though a's own direct file and
        directory are older.
        """
        root = tmp_path / "root"
        deep = root / "a" / "x" / "y"
        deep.mkdir(parents=True)
        (root / "b").mkdir()

        a_direct = root / "a" / "shallow.3mf"
        deep_file = deep / "deep.3mf"
        b_direct = root / "b" / "mid.3mf"
        for p, data in ((a_direct, b"1"), (deep_file, b"2"), (b_direct, b"3")):
            p.write_bytes(data)

        self._set_mtime(a_direct, 1609459200.0)  # 2021 (oldest)
        self._set_mtime(b_direct, 1656633600.0)  # 2022-07 (middle)
        self._set_mtime(deep_file, 1704067200.0)  # 2024 (newest, deep under a)
        # Directory mtimes are all old so only the deep FILE can lift branch a.
        for d in (root, root / "a", root / "a" / "x", deep, root / "b"):
            self._set_mtime(d, 1609459200.0)

        folder = await make_folder(root)
        await async_client.post(f"/api/v1/library/folders/{folder['id']}/scan")

        tree = (await async_client.get("/api/v1/library/folders")).json()
        top = find_folder_in_tree(tree, folder["name"])
        assert top is not None
        children = {c["name"]: c for c in top["children"]}
        assert "a" in children and "b" in children
        # Branch a's activity == the deep 2024 file; b's == its 2022 file.
        assert children["a"]["latest_activity_at"] > children["b"]["latest_activity_at"]
        assert children["a"]["latest_activity_at"].startswith("2024")
        # The root itself bubbles up to the newest descendant anywhere inside it.
        assert top["latest_activity_at"].startswith("2024")

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_scan_captures_folder_fs_mtime(self, async_client, db_session, tmp_path, make_folder):
        """An empty-but-recently-touched subfolder still carries a real mtime."""
        root = tmp_path / "root"
        sub = root / "sub"
        sub.mkdir(parents=True)
        # A file so the subfolder survives the empty-subfolder cleanup.
        (sub / "keep.3mf").write_bytes(b"a")
        self._set_mtime(sub / "keep.3mf", 1609459200.0)  # 2021
        self._set_mtime(sub, 1704067200.0)  # dir touched 2024

        folder = await make_folder(root)
        await async_client.post(f"/api/v1/library/folders/{folder['id']}/scan")

        tree = (await async_client.get("/api/v1/library/folders")).json()
        subfolder = find_folder_in_tree(tree, "sub")
        assert subfolder is not None
        # Dir mtime (2024) beats the single 2021 file → folder activity is 2024.
        assert subfolder["latest_activity_at"].startswith("2024")


class TestExternalFolderProtections:
    """Tests for read-only protections on external folders."""

    @pytest.fixture
    def external_dir(self, tmp_path):
        ext_dir = tmp_path / "readonly_share"
        ext_dir.mkdir()
        (ext_dir / "test.stl").write_bytes(b"fakestl")
        return ext_dir

    @pytest.fixture
    async def readonly_folder(self, async_client, db_session, external_dir):
        """Create a read-only external folder with files scanned."""
        data = {
            "name": "Read Only",
            "external_path": str(external_dir),
            "readonly": True,
        }
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        folder = response.json()
        await async_client.post(f"/api/v1/library/folders/{folder['id']}/scan")
        return folder

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_to_readonly_folder_blocked(self, async_client: AsyncClient, db_session, readonly_folder):
        """Verify uploads to read-only external folders are blocked."""
        import io

        file_content = io.BytesIO(b"test content")
        response = await async_client.post(
            f"/api/v1/library/files?folder_id={readonly_folder['id']}",
            files={"file": ("test.gcode", file_content, "application/octet-stream")},
        )
        assert response.status_code == 403
        assert "read-only" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_move_to_readonly_folder_blocked(self, async_client: AsyncClient, db_session, readonly_folder):
        """Verify moving files to read-only external folder is blocked."""
        from backend.app.models.library import LibraryFile

        # Create a regular file
        lib_file = LibraryFile(
            filename="regular.3mf",
            file_path="/test/regular.3mf",
            file_size=1024,
            file_type="3mf",
        )
        db_session.add(lib_file)
        await db_session.commit()
        await db_session.refresh(lib_file)

        data = {"file_ids": [lib_file.id], "folder_id": readonly_folder["id"]}
        response = await async_client.post("/api/v1/library/files/move", json=data)
        assert response.status_code == 403
        assert "read-only" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_external_files_cannot_be_moved_out(self, async_client: AsyncClient, db_session, readonly_folder):
        """Verify external files can't be moved to other folders."""
        # Get the external file ID
        response = await async_client.get(f"/api/v1/library/files?folder_id={readonly_folder['id']}")
        files = response.json()
        assert len(files) > 0
        ext_file_id = files[0]["id"]

        # Try to move to root
        data = {"file_ids": [ext_file_id], "folder_id": None}
        response = await async_client.post("/api/v1/library/files/move", json=data)
        assert response.status_code == 200
        # File should be skipped, not moved
        result = response.json()
        assert result["moved"] == 0

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_external_file_removes_db_only(
        self, async_client: AsyncClient, db_session, readonly_folder, external_dir
    ):
        """Verify deleting an external file only removes DB entry, not the file on disk."""
        response = await async_client.get(f"/api/v1/library/files?folder_id={readonly_folder['id']}")
        files = response.json()
        ext_file_id = files[0]["id"]
        ext_filename = files[0]["filename"]

        # Delete via API
        response = await async_client.delete(f"/api/v1/library/files/{ext_file_id}")
        assert response.status_code == 200

        # File should still exist on disk
        assert (external_dir / ext_filename).exists()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_delete_external_folder_preserves_files(
        self, async_client: AsyncClient, db_session, readonly_folder, external_dir
    ):
        """Verify deleting an external folder doesn't delete files from disk."""
        response = await async_client.delete(f"/api/v1/library/folders/{readonly_folder['id']}")
        assert response.status_code == 200

        # Files should still exist on disk
        assert (external_dir / "test.stl").exists()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_zip_to_readonly_folder_blocked(self, async_client: AsyncClient, db_session, readonly_folder):
        """Verify ZIP extraction to read-only external folder is blocked."""
        import io
        import zipfile

        # Create a minimal zip
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("test.stl", b"fakestl")
        buf.seek(0)

        response = await async_client.post(
            f"/api/v1/library/files/extract-zip?folder_id={readonly_folder['id']}",
            files={"file": ("test.zip", buf, "application/zip")},
        )
        assert response.status_code == 403
        assert "read-only" in response.json()["detail"].lower()


class TestExternalFolderWritableUpload:
    """Tests for upload write-through to writable external folders (#1112).

    Before the fix, uploads to writable external folders silently landed in the
    internal library dir while the DB row pointed at the external folder —
    files were invisible when the mount was viewed from another machine.
    """

    @pytest.fixture
    def external_dir(self, tmp_path):
        ext_dir = tmp_path / "writable_share"
        ext_dir.mkdir()
        return ext_dir

    @pytest.fixture
    async def writable_folder(self, async_client, db_session, external_dir):
        data = {
            "name": "Writable NAS",
            "external_path": str(external_dir),
            "readonly": False,
        }
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 200
        return response.json()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_lands_on_external_mount(
        self, async_client: AsyncClient, db_session, writable_folder, external_dir
    ):
        """Bytes are written to ``<external_path>/<filename>``, not the internal library dir."""
        import io

        content = b"hello-external-world"
        response = await async_client.post(
            f"/api/v1/library/files?folder_id={writable_folder['id']}",
            files={"file": ("upload.stl", io.BytesIO(content), "application/octet-stream")},
        )
        assert response.status_code == 200, response.text

        on_disk = external_dir / "upload.stl"
        assert on_disk.exists(), "file must be written to the external mount"
        assert on_disk.read_bytes() == content

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_persists_correct_db_shape(
        self, async_client: AsyncClient, db_session, writable_folder, external_dir
    ):
        """DB row must have ``is_external=True`` and ``file_path`` = absolute external path,
        so scan-dedupe and deletion behaviour match scanned files."""
        import io
        import zipfile

        from backend.app.models.library import LibraryFile

        # #1401 hardened the library upload route to reject .3mf files that
        # aren't valid ZIP containers. This test asserts external-folder
        # DB shape, not the upload validator, so feed it a minimal real zip
        # rather than placeholder bytes.
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("placeholder.txt", "")
        zip_buf.seek(0)

        response = await async_client.post(
            f"/api/v1/library/files?folder_id={writable_folder['id']}",
            files={"file": ("model.3mf", zip_buf, "application/octet-stream")},
        )
        assert response.status_code == 200
        file_id = response.json()["id"]

        row = await db_session.get(LibraryFile, file_id)
        await db_session.refresh(row)
        assert row.is_external is True
        assert row.file_path == str((external_dir / "model.3mf").resolve())

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_filename_collision_returns_409(
        self, async_client: AsyncClient, db_session, writable_folder, external_dir
    ):
        """Re-uploading a filename that already exists on the mount must 409,
        not silently overwrite — matches scan's treatment of external files as
        externally-owned bytes."""
        import io

        (external_dir / "already.stl").write_bytes(b"prior")
        response = await async_client.post(
            f"/api/v1/library/files?folder_id={writable_folder['id']}",
            files={"file": ("already.stl", io.BytesIO(b"new"), "application/octet-stream")},
        )
        assert response.status_code == 409
        assert (external_dir / "already.stl").read_bytes() == b"prior"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_to_missing_external_path_returns_400(
        self, async_client: AsyncClient, db_session, writable_folder, external_dir
    ):
        """If the external mount has gone away between folder-create and
        upload, fail loud rather than silently misroute to internal storage."""
        import io
        import shutil

        shutil.rmtree(external_dir)

        response = await async_client.post(
            f"/api/v1/library/files?folder_id={writable_folder['id']}",
            files={"file": ("x.stl", io.BytesIO(b"x"), "application/octet-stream")},
        )
        assert response.status_code == 400
        assert "not accessible" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_upload_rejects_path_traversal_filename(
        self, async_client: AsyncClient, db_session, writable_folder, external_dir
    ):
        """A malicious filename like ``../escape.stl`` must not write outside
        the external folder. Defence-in-depth — FastAPI already strips these
        on parse, but the resolve-and-relative_to guard is the final gate."""
        import io

        response = await async_client.post(
            f"/api/v1/library/files?folder_id={writable_folder['id']}",
            files={"file": ("../escape.stl", io.BytesIO(b"x"), "application/octet-stream")},
        )
        # Either a 400 from our traversal guard or a 200 with basename-stripped
        # filename inside the external dir — both prove nothing escaped.
        if response.status_code == 200:
            assert not (external_dir.parent / "escape.stl").exists()
            assert (external_dir / "escape.stl").exists() or (external_dir / "..escape.stl").exists()
        else:
            assert response.status_code in (400, 422)
            assert not (external_dir.parent / "escape.stl").exists()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_zip_to_writable_external_folder_rejected(
        self, async_client: AsyncClient, db_session, writable_folder
    ):
        """Extract-zip into writable external folders isn't supported (nested
        subfolder creation on the mount is a separate design). Users are
        pointed at the Scan flow instead."""
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a/b/c.stl", b"x")
        buf.seek(0)

        response = await async_client.post(
            f"/api/v1/library/files/extract-zip?folder_id={writable_folder['id']}",
            files={"file": ("test.zip", buf, "application/zip")},
        )
        assert response.status_code == 400
        assert "scan" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_non_external_upload_unchanged(self, async_client: AsyncClient, db_session):
        """Uploads with no folder_id (root) keep the existing internal-storage behaviour."""
        import io

        from backend.app.models.library import LibraryFile

        response = await async_client.post(
            "/api/v1/library/files",
            files={"file": ("root.stl", io.BytesIO(b"x"), "application/octet-stream")},
        )
        assert response.status_code == 200
        file_id = response.json()["id"]
        row = await db_session.get(LibraryFile, file_id)
        await db_session.refresh(row)
        assert row.is_external is False
        # Internal storage: file_path is UUID-scoped, stored as a relative path.
        assert not row.file_path.startswith("/")


class TestCrossBoundaryMove:
    """#1112 follow-up: moving files between managed and external folders
    must physically relocate the bytes, not just shuffle the DB ``folder_id``.

    Pre-fix symptom (reported by @Carter3DP after testing 0.2.4b1): a file
    moved from a managed folder to a NAS-backed external folder showed up
    in Bambuddy's UI under the external folder but was never written to
    the NAS — so the SMB mount and Bambuddy disagreed about what was
    actually there.
    """

    @pytest.fixture
    def external_dir(self, tmp_path):
        ext_dir = tmp_path / "writable_share"
        ext_dir.mkdir()
        return ext_dir

    @pytest.fixture
    async def writable_folder(self, async_client, db_session, external_dir):
        data = {"name": "Writable NAS", "external_path": str(external_dir), "readonly": False}
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 200
        return response.json()

    @pytest.fixture
    async def readonly_folder(self, async_client, db_session, tmp_path):
        ro_dir = tmp_path / "ro_share"
        ro_dir.mkdir()
        (ro_dir / "stranded.gcode").write_text("G28")
        data = {"name": "Read-only NAS", "external_path": str(ro_dir), "readonly": True}
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 200
        # Populate via scan so the file gets a DB row with is_external=True.
        scan = await async_client.post(f"/api/v1/library/folders/{response.json()['id']}/scan")
        assert scan.status_code == 200
        return response.json()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_managed_to_external_relocates_bytes(
        self, async_client: AsyncClient, db_session, writable_folder, external_dir
    ):
        """The actual #1112 fix: managed → external must write the bytes
        to the NAS mount AND drop them from internal storage. Pre-fix the
        DB row flipped to the new folder but the bytes stayed put."""
        import io

        from backend.app.api.routes.library import to_absolute_path
        from backend.app.models.library import LibraryFile

        upload = await async_client.post(
            "/api/v1/library/files",
            files={"file": ("ship_me.stl", io.BytesIO(b"original-bytes"), "application/octet-stream")},
        )
        assert upload.status_code == 200
        file_id = upload.json()["id"]

        # Snapshot the pre-move on-disk path so we can verify it's gone after.
        pre = await db_session.get(LibraryFile, file_id)
        await db_session.refresh(pre)
        managed_disk_path = to_absolute_path(pre.file_path)
        assert managed_disk_path is not None and managed_disk_path.exists()

        response = await async_client.post(
            "/api/v1/library/files/move",
            json={"file_ids": [file_id], "folder_id": writable_folder["id"]},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["moved"] == 1
        assert body["skipped"] == 0

        # Bytes are on the NAS mount.
        on_nas = external_dir / "ship_me.stl"
        assert on_nas.exists()
        assert on_nas.read_bytes() == b"original-bytes"

        # Internal copy is gone.
        assert not managed_disk_path.exists(), "managed source must be removed after the move"

        # DB row matches reality.
        await db_session.refresh(pre)
        assert pre.is_external is True
        assert pre.folder_id == writable_folder["id"]
        assert pre.file_path == str(on_nas.resolve())

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_external_to_managed_relocates_bytes(
        self, async_client: AsyncClient, db_session, writable_folder, external_dir
    ):
        """Symmetric direction: external → managed copies the bytes into
        internal storage with a UUID name, deletes the source on the
        mount, and recomputes the file hash (since scan stores
        ``file_hash=None`` for external rows)."""
        import io

        from backend.app.models.library import LibraryFile

        # Plant a file on the writable mount and let upload give it a row.
        upload = await async_client.post(
            f"/api/v1/library/files?folder_id={writable_folder['id']}",
            files={"file": ("relocate_me.stl", io.BytesIO(b"nas-bytes"), "application/octet-stream")},
        )
        assert upload.status_code == 200
        file_id = upload.json()["id"]
        ext_disk = external_dir / "relocate_me.stl"
        assert ext_disk.exists()

        response = await async_client.post(
            "/api/v1/library/files/move",
            json={"file_ids": [file_id], "folder_id": None},
        )
        assert response.status_code == 200
        assert response.json()["moved"] == 1

        db_session.expire_all()
        row = await db_session.get(LibraryFile, file_id)
        assert row.is_external is False
        assert row.folder_id is None
        assert not row.file_path.startswith("/"), "managed file_path must be relative"
        assert not ext_disk.exists(), "external source must be removed after the move"
        # Hash filled in for the now-managed row so future dedup works.
        assert row.file_hash is not None and len(row.file_hash) == 64

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_managed_to_external_collision_skips_with_reason(
        self, async_client: AsyncClient, db_session, writable_folder, external_dir
    ):
        """A name collision on the target external mount must skip the
        move with a structured reason — not silently overwrite a file
        that's already on the NAS."""
        import io

        # Pre-existing file on the mount with the same name as the upload.
        (external_dir / "duplicate.stl").write_bytes(b"pre-existing")

        upload = await async_client.post(
            "/api/v1/library/files",
            files={"file": ("duplicate.stl", io.BytesIO(b"new-bytes"), "application/octet-stream")},
        )
        assert upload.status_code == 200
        file_id = upload.json()["id"]

        response = await async_client.post(
            "/api/v1/library/files/move",
            json={"file_ids": [file_id], "folder_id": writable_folder["id"]},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["moved"] == 0
        assert body["skipped"] == 1
        reasons = body["skipped_reasons"]
        assert len(reasons) == 1
        assert reasons[0]["file_id"] == file_id
        assert reasons[0]["code"] == "name_collision"
        # Pre-existing target file is intact.
        assert (external_dir / "duplicate.stl").read_bytes() == b"pre-existing"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_external_readonly_source_skips(self, async_client: AsyncClient, db_session, readonly_folder):
        """A read-only mount allows reading but not deletes, and a move
        is semantically a delete on the source. Skip with
        ``source_readonly`` so the file isn't duplicated by half-moving."""
        listing = await async_client.get(f"/api/v1/library/files?folder_id={readonly_folder['id']}")
        assert listing.status_code == 200
        ext_file_id = listing.json()[0]["id"]

        response = await async_client.post(
            "/api/v1/library/files/move",
            json={"file_ids": [ext_file_id], "folder_id": None},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["moved"] == 0
        assert body["skipped"] == 1
        assert body["skipped_reasons"][0]["code"] == "source_readonly"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_managed_to_managed_remains_db_only(self, async_client: AsyncClient, db_session):
        """Same-boundary moves (managed → managed) keep the existing
        DB-only fast path — no shutil.copy, no UUID rename. The original
        file_path stays the same, only ``folder_id`` changes."""
        import io

        from backend.app.models.library import LibraryFile

        sub = await async_client.post(
            "/api/v1/library/folders",
            json={"name": "subfolder", "parent_id": None},
        )
        assert sub.status_code == 200
        target_id = sub.json()["id"]

        upload = await async_client.post(
            "/api/v1/library/files",
            files={"file": ("part.stl", io.BytesIO(b"x"), "application/octet-stream")},
        )
        assert upload.status_code == 200
        file_id = upload.json()["id"]
        pre = await db_session.get(LibraryFile, file_id)
        await db_session.refresh(pre)
        original_path = pre.file_path

        response = await async_client.post(
            "/api/v1/library/files/move",
            json={"file_ids": [file_id], "folder_id": target_id},
        )
        assert response.status_code == 200
        assert response.json()["moved"] == 1

        db_session.expire_all()
        post = await db_session.get(LibraryFile, file_id)
        assert post.folder_id == target_id
        assert post.is_external is False
        assert post.file_path == original_path  # bytes never moved

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_skipped_reasons_field_present_even_when_empty(self, async_client: AsyncClient, db_session):
        """Backwards-compatible response shape: ``skipped_reasons`` is
        always present (empty list when nothing skipped) so frontend
        code can treat it as the source of truth without optional-chain
        gymnastics."""
        import io

        upload = await async_client.post(
            "/api/v1/library/files",
            files={"file": ("trivial.stl", io.BytesIO(b"x"), "application/octet-stream")},
        )
        assert upload.status_code == 200
        file_id = upload.json()["id"]

        response = await async_client.post(
            "/api/v1/library/files/move",
            json={"file_ids": [file_id], "folder_id": None},
        )
        assert response.status_code == 200
        body = response.json()
        assert "skipped_reasons" in body
        assert body["skipped_reasons"] == []


class TestHiddenSystemFiles:
    """Hidden system files: global presets and patterns, per-folder show hidden (#3142)."""

    @staticmethod
    def _make_share(root: Path) -> Path:
        """A Synology-style share: real folders with housekeeping next to them."""
        (root / "#recycle").mkdir(parents=True)
        (root / "#recycle" / "deleted.stl").write_bytes(b"old")
        banana = root / "Banana"
        (banana / "@eaDir" / "part.stl").mkdir(parents=True)
        (banana / "@eaDir" / "part.stl" / "thumb.stl").write_bytes(b"stl")
        (banana / "banana.stl").write_bytes(b"stl")
        (root / ".cache").mkdir()
        (root / ".cache" / "cached.stl").write_bytes(b"stl")
        (root / ".dot.stl").write_bytes(b"stl")
        (root / "old_part.stl").write_bytes(b"stl")
        (root / "part.stl").write_bytes(b"stl")
        return root

    @pytest.fixture
    def nas_dir(self, tmp_path):
        # A dotted parent: only names below the linked root may hide anything.
        return self._make_share(tmp_path / ".volume" / "toys")

    @pytest.fixture
    def plain_nas_dir(self, tmp_path):
        # No dotted part anywhere: the dotfile LIKE does not make every file a
        # candidate, so each glob's own LIKE decides in SQL.
        root = self._make_share(tmp_path / "nas" / "toys")
        assert "/." not in root.as_posix()
        return root

    async def _link(self, client: AsyncClient, path: Path, **extra) -> dict:
        data = {"name": "Toys", "external_path": str(path), "readonly": True, "show_hidden": False, **extra}
        response = await client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 200, response.text
        return response.json()

    async def _scan(self, client: AsyncClient, folder_id: int) -> dict:
        response = await client.post(f"/api/v1/library/folders/{folder_id}/scan")
        assert response.status_code == 200, response.text
        return response.json()

    async def _settings(self, client: AsyncClient, **values) -> dict:
        response = await client.put("/api/v1/settings/", json=values)
        assert response.status_code == 200, response.text
        return response.json()

    async def _show_hidden(self, client: AsyncClient, folder_id: int, show: bool):
        return await client.patch(f"/api/v1/library/folders/{folder_id}/external", json={"show_hidden": show})

    async def _tree(self, client: AsyncClient) -> list:
        return (await client.get("/api/v1/library/folders")).json()

    async def _folder_names(self, client: AsyncClient) -> set[str]:
        return set(collect_folder_names(await self._tree(client)))

    async def _filenames(self, client: AsyncClient, folder_id: int) -> set[str]:
        files = (await client.get(f"/api/v1/library/files?folder_id={folder_id}&recursive=true")).json()
        return {f["filename"] for f in files}

    async def _file_ids(self, client: AsyncClient, folder_id: int) -> dict[str, int]:
        files = (await client.get(f"/api/v1/library/files?folder_id={folder_id}&recursive=true")).json()
        return {f["filename"]: f["id"] for f in files}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_presets_endpoint(self, async_client: AsyncClient, db_session):
        response = await async_client.get("/api/v1/library/hidden-file-presets")
        assert response.status_code == 200
        presets = {p["id"]: p for p in response.json()}
        assert set(presets) == {"synology", "qnap", "windows", "macos"}
        assert "@eaDir" in presets["synology"]["patterns"]
        assert presets["synology"]["label"] == "Synology DSM"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_system_files_are_hidden_by_default(self, async_client: AsyncClient, db_session, nas_dir):
        root = await self._link(async_client, nas_dir)
        result = await self._scan(async_client, root["id"])

        assert result["added"] == 3
        assert await self._filenames(async_client, root["id"]) == {"banana.stl", "old_part.stl", "part.stl"}
        assert await self._folder_names(async_client) == {"Toys", "Banana"}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_show_hidden_indexes_everything(self, async_client: AsyncClient, db_session, nas_dir):
        await self._settings(async_client, library_hidden_patterns='["old_*"]')
        root = await self._link(async_client, nas_dir, show_hidden=True)
        result = await self._scan(async_client, root["id"])

        assert result["added"] == 7
        assert {"@eaDir", "#recycle", ".cache"} <= await self._folder_names(async_client)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_custom_pattern_and_disabled_presets(self, async_client: AsyncClient, db_session, nas_dir):
        saved = await self._settings(
            async_client, library_hidden_presets="[]", library_hidden_patterns='["OLD_*", "banana"]'
        )
        assert saved["library_hidden_presets"] == "[]"
        assert saved["library_hidden_patterns"] == '["OLD_*", "banana"]'

        root = await self._link(async_client, nas_dir)
        await self._scan(async_client, root["id"])

        # Banana is pruned as a directory; dotfiles stay hidden without presets.
        assert await self._filenames(async_client, root["id"]) == {"deleted.stl", "part.stl"}
        assert await self._folder_names(async_client) == {"Toys", "#recycle"}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_settings_hide_and_show_at_once_without_a_scan(self, async_client: AsyncClient, db_session, nas_dir):
        await self._settings(async_client, library_hidden_presets="[]")
        root = await self._link(async_client, nas_dir)
        await self._scan(async_client, root["id"])
        before = await self._file_ids(async_client, root["id"])
        assert {"thumb.stl", "deleted.stl", "old_part.stl"} <= set(before)
        assert await self._folder_names(async_client) == {"Toys", "Banana", "@eaDir", "part.stl", "#recycle"}

        await self._settings(async_client, library_hidden_presets='["synology"]', library_hidden_patterns='["old_*"]')
        assert await self._filenames(async_client, root["id"]) == {"banana.stl", "part.stl"}
        assert await self._folder_names(async_client) == {"Toys", "Banana"}
        # A scan keeps the rows of hidden files still on disk.
        assert await self._scan(async_client, root["id"]) == {"status": "success", "added": 0, "removed": 0}
        assert (nas_dir / "Banana" / "@eaDir" / "part.stl" / "thumb.stl").exists()

        await self._settings(async_client, library_hidden_presets="[]", library_hidden_patterns="")
        assert await self._file_ids(async_client, root["id"]) == before
        assert (await self._scan(async_client, root["id"]))["added"] == 0

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_files_gone_from_disk_are_removed_in_batches(
        self, async_client: AsyncClient, db_session, nas_dir, monkeypatch
    ):
        import shutil

        from backend.app.api.routes import library

        root = await self._link(async_client, nas_dir, show_hidden=True)
        await self._scan(async_client, root["id"])
        await self._show_hidden(async_client, root["id"], False)
        # Hidden or not, a file gone from disk leaves the library.
        for name in ("#recycle", "Banana", ".cache"):
            shutil.rmtree(nas_dir / name)
        (nas_dir / ".dot.stl").unlink()
        (nas_dir / "old_part.stl").unlink()

        monkeypatch.setattr(library, "_SCAN_REMOVAL_BATCH", 4)
        assert (await self._scan(async_client, root["id"]))["removed"] == 6
        await self._show_hidden(async_client, root["id"], True)
        assert await self._filenames(async_client, root["id"]) == {"part.stl"}
        assert await self._folder_names(async_client) == {"Toys"}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_an_empty_hidden_directory_keeps_its_row_while_on_disk(
        self, async_client: AsyncClient, db_session, nas_dir
    ):
        (nas_dir / "#recycle" / "deleted.stl").unlink()
        root = await self._link(async_client, nas_dir, show_hidden=True)
        await self._scan(async_client, root["id"])
        assert "#recycle" in await self._folder_names(async_client)

        await self._show_hidden(async_client, root["id"], False)
        await self._scan(async_client, root["id"])
        assert "#recycle" not in await self._folder_names(async_client)
        await self._show_hidden(async_client, root["id"], True)
        assert "#recycle" in await self._folder_names(async_client)

        await self._show_hidden(async_client, root["id"], False)
        (nas_dir / "#recycle").rmdir()
        await self._scan(async_client, root["id"])
        await self._show_hidden(async_client, root["id"], True)
        assert "#recycle" not in await self._folder_names(async_client)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_hiding_keeps_the_file_and_what_referenced_it(
        self, async_client: AsyncClient, db_session, printer_factory, archive_factory, nas_dir
    ):
        """Notes, tags, archive links and queued jobs survive hiding and showing."""
        from backend.app.models.archive import PrintArchive
        from backend.app.models.library import LibraryFile, LibraryFileTag, LibraryTag
        from backend.app.models.print_queue import PrintQueueItem

        root = await self._link(async_client, nas_dir)
        await self._scan(async_client, root["id"])
        file_id = (await self._file_ids(async_client, root["id"]))["old_part.stl"]
        printer = await printer_factory()
        archive = await archive_factory(printer.id, library_file_id=file_id, with_run=False)
        item = PrintQueueItem(printer_id=printer.id, library_file_id=file_id, position=1, status="pending")
        tag = LibraryTag(name="keep", name_key="keep")
        db_session.add_all([item, tag])
        await db_session.flush()
        db_session.add(LibraryFileTag(file_id=file_id, tag_id=tag.id))
        (await db_session.get(LibraryFile, file_id)).notes = "first layer at 0.3"
        await db_session.commit()
        archive_id, item_id, tag_id = archive.id, item.id, tag.id

        await self._settings(async_client, library_hidden_patterns='["old_*"]')
        assert "old_part.stl" not in await self._filenames(async_client, root["id"])
        tagged = (await async_client.get(f"/api/v1/library/files?tag_ids={tag_id}")).json()
        assert tagged == []
        assert (await self._scan(async_client, root["id"]))["removed"] == 0

        db_session.expire_all()
        assert (await db_session.get(PrintArchive, archive_id)).library_file_id == file_id
        kept = await db_session.get(PrintQueueItem, item_id)
        assert kept.library_file_id == file_id
        assert kept.status == "pending"

        await self._settings(async_client, library_hidden_patterns="")
        files = (await async_client.get(f"/api/v1/library/files?folder_id={root['id']}")).json()
        shown = next(f for f in files if f["filename"] == "old_part.stl")
        assert shown["id"] == file_id
        assert shown["has_notes"] is True
        assert [t["name"] for t in shown["tags"]] == ["keep"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_file_added_under_a_hidden_name_is_kept_and_not_listed(
        self, async_client: AsyncClient, db_session, nas_dir
    ):
        """An upload into a mount under a hidden name is not listed and keeps its row on a scan."""
        await self._settings(async_client, library_hidden_patterns='["old_*"]')
        root = await self._link(async_client, nas_dir, readonly=False)
        await self._scan(async_client, root["id"])
        response = await async_client.post(
            f"/api/v1/library/files?folder_id={root['id']}",
            files={"file": ("old_bracket.stl", b"solid x\nendsolid x\n", "application/octet-stream")},
        )
        assert response.status_code == 200, response.text
        file_id = response.json()["id"]

        assert "old_bracket.stl" not in await self._filenames(async_client, root["id"])
        assert (await self._scan(async_client, root["id"]))["removed"] == 0
        # Still there by id.
        assert (await async_client.get(f"/api/v1/library/files/{file_id}")).status_code == 200
        await self._settings(async_client, library_hidden_patterns="")
        assert (await self._file_ids(async_client, root["id"]))["old_bracket.stl"] == file_id

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_hidden_readme_is_not_the_folder_description(self, async_client: AsyncClient, db_session, nas_dir):
        (nas_dir / "old_readme.md").write_text("# Old")
        root = await self._link(async_client, nas_dir)
        await self._scan(async_client, root["id"])
        assert (await async_client.get(f"/api/v1/library/folders/{root['id']}/readme")).status_code == 200

        await self._settings(async_client, library_hidden_patterns='["old_*"]')
        assert (await async_client.get(f"/api/v1/library/folders/{root['id']}/readme")).status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_project_folders_and_export_leave_hidden_entries_out(
        self, async_client: AsyncClient, db_session, nas_dir
    ):
        from backend.app.models.library import LibraryFolder

        root = await self._link(async_client, nas_dir, show_hidden=True)
        await self._scan(async_client, root["id"])
        response = await async_client.post("/api/v1/projects/", json={"name": "Toys project"})
        assert response.status_code == 200, response.text
        project_id = response.json()["id"]
        tree = await self._tree(async_client)
        for name in ("Toys", "Banana", "#recycle"):
            (await db_session.get(LibraryFolder, find_folder_in_tree(tree, name)["id"])).project_id = project_id
        await db_session.commit()

        async def listed() -> tuple[dict[str, int], dict[str, set[str]]]:
            folders = (await async_client.get(f"/api/v1/library/folders/by-project/{project_id}")).json()
            response = await async_client.get(f"/api/v1/projects/{project_id}/export?format=json")
            assert response.status_code == 200, response.text
            export = response.json()
            return (
                {f["name"]: f["file_count"] for f in folders},
                {f["name"]: {file["filename"] for file in f["files"]} for f in export["linked_folders"]},
            )

        counts, exported = await listed()
        assert counts == {"Toys": 3, "Banana": 1, "#recycle": 1}
        assert exported["Toys"] == {".dot.stl", "old_part.stl", "part.stl"}

        await self._settings(async_client, library_hidden_patterns='["old_*"]')
        await self._show_hidden(async_client, root["id"], False)
        counts, exported = await listed()
        assert counts == {"Toys": 1, "Banana": 1}
        assert exported == {"Toys": {"part.stl"}, "Banana": {"banana.stl"}}

    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize("share", ["plain_nas_dir", "nas_dir"])
    async def test_counts_and_stats_leave_hidden_entries_out(
        self, async_client: AsyncClient, db_session, request, share
    ):
        root = await self._link(async_client, request.getfixturevalue(share), show_hidden=True)
        await self._scan(async_client, root["id"])
        stats = (await async_client.get("/api/v1/library/stats")).json()
        assert stats["total_files"] == 7
        assert find_folder_in_tree(await self._tree(async_client), "Toys")["file_count"] == 3

        await self._settings(async_client, library_hidden_patterns='["old_*"]')
        await self._show_hidden(async_client, root["id"], False)
        stats = (await async_client.get("/api/v1/library/stats")).json()
        assert stats["total_files"] == 2
        assert stats["files_by_type"] == {"stl": 2}
        assert stats["total_folders"] == 2
        assert find_folder_in_tree(await self._tree(async_client), "Toys")["file_count"] == 1

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_folder_by_id_follows_the_tree(self, async_client: AsyncClient, db_session, plain_nas_dir):
        root = await self._link(async_client, plain_nas_dir, show_hidden=True)
        await self._scan(async_client, root["id"])
        tree = await self._tree(async_client)
        ea_dir = find_folder_in_tree(tree, "@eaDir")["id"]
        assert (await async_client.get(f"/api/v1/library/folders/{ea_dir}")).status_code == 200
        assert (await async_client.get(f"/api/v1/library/folders/{root['id']}")).json()["file_count"] == 3

        await self._settings(async_client, library_hidden_patterns='["old_*"]')
        await self._show_hidden(async_client, root["id"], False)
        assert (await async_client.get(f"/api/v1/library/folders/{ea_dir}")).status_code == 404
        response = await async_client.get(f"/api/v1/library/folders/{root['id']}")
        assert response.status_code == 200
        assert response.json()["file_count"] == 1
        assert find_folder_in_tree(await self._tree(async_client), "Toys")["file_count"] == 1

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_stats_survive_a_hidden_file_added_between_their_queries(
        self, async_client: AsyncClient, db_session, plain_nas_dir, monkeypatch
    ):
        from backend.app.services.library_hidden import HiddenEntries

        root = await self._link(async_client, plain_nas_dir)
        await self._scan(async_client, root["id"])
        real = HiddenEntries.hidden_file_rows

        async def with_late_files(self, db, columns, *filters):
            # Committed after the totals were read: not counted in them.
            return [*(await real(self, db, columns, *filters)), ("gcode", 10**9, 9), ("stl", 10**9, 9)]

        monkeypatch.setattr(HiddenEntries, "hidden_file_rows", with_late_files)
        response = await async_client.get("/api/v1/library/stats")
        assert response.status_code == 200, response.text
        stats = response.json()
        assert "gcode" not in stats["files_by_type"]
        assert stats["total_files"] == 2
        assert stats["total_size_bytes"] == 0
        assert stats["total_prints"] == 0

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_toggle_show_hidden_after_linking(self, async_client: AsyncClient, db_session, nas_dir):
        root = await self._link(async_client, nas_dir)
        await self._scan(async_client, root["id"])

        response = await self._show_hidden(async_client, root["id"], True)
        assert response.status_code == 200, response.text
        tree = await self._tree(async_client)
        assert find_folder_in_tree(tree, "Toys")["external_show_hidden"] is True
        assert find_folder_in_tree(tree, "Banana")["external_show_hidden"] is True
        assert (await self._scan(async_client, root["id"]))["added"] == 4
        shown = await self._file_ids(async_client, root["id"])
        assert len(shown) == 7

        # Off again: hidden at once, no scan needed, and nothing removed.
        assert (await self._show_hidden(async_client, root["id"], False)).status_code == 200
        assert await self._filenames(async_client, root["id"]) == {"banana.stl", "old_part.stl", "part.stl"}
        assert await self._folder_names(async_client) == {"Toys", "Banana"}
        assert (await self._scan(async_client, root["id"]))["removed"] == 0

        # On again: the same rows, before any scan.
        await self._show_hidden(async_client, root["id"], True)
        assert await self._file_ids(async_client, root["id"]) == shown

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_subfolder_rescan_follows_the_root(self, async_client: AsyncClient, db_session, nas_dir):
        from sqlalchemy import update

        from backend.app.models.library import LibraryFolder

        root = await self._link(async_client, nas_dir)
        await self._scan(async_client, root["id"])
        banana = find_folder_in_tree(await self._tree(async_client), "Banana")
        await self._show_hidden(async_client, root["id"], True)
        # A copy on the subfolder that disagrees with the root does not count.
        await db_session.execute(
            update(LibraryFolder).where(LibraryFolder.id == banana["id"]).values(external_show_hidden=False)
        )
        await db_session.commit()
        assert (await self._scan(async_client, banana["id"]))["added"] == 1

        # A subfolder that is hidden itself is neither indexed nor emptied.
        ea_dir = find_folder_in_tree(await self._tree(async_client), "@eaDir")
        await self._show_hidden(async_client, root["id"], False)
        assert await self._scan(async_client, ea_dir["id"]) == {"status": "success", "added": 0, "removed": 0}
        await self._show_hidden(async_client, root["id"], True)
        assert "thumb.stl" in await self._filenames(async_client, ea_dir["id"])

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_folder_linked_inside_a_mount_is_its_own_root(self, async_client: AsyncClient, db_session, nas_dir):
        linked = nas_dir / ".cache" / "linked"
        linked.mkdir()
        (linked / ".secret.stl").write_bytes(b"stl")
        root = await self._link(async_client, nas_dir)
        nested = await self._link(async_client, linked, name="Nested", parent_id=root["id"], show_hidden=True)
        await self._scan(async_client, root["id"])
        assert (await self._scan(async_client, nested["id"]))["added"] == 1

        tree = await self._tree(async_client)
        assert find_folder_in_tree(tree, "Toys")["is_external_root"] is True
        assert find_folder_in_tree(tree, "Nested")["is_external_root"] is True
        assert find_folder_in_tree(tree, "Banana")["is_external_root"] is False

        # The outer scan removes none of its files, though the outer folder
        # hides their path, and the outer toggle leaves its flag alone.
        assert (await self._scan(async_client, root["id"]))["removed"] == 0
        await self._show_hidden(async_client, root["id"], False)
        assert await self._filenames(async_client, nested["id"]) == {".secret.stl"}
        nested = find_folder_in_tree(await self._tree(async_client), "Nested")
        assert nested["external_show_hidden"] is True

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_folder_linked_in_a_hidden_directory_stays_while_empty(
        self, async_client: AsyncClient, db_session, nas_dir
    ):
        (nas_dir / "#recycle" / "keep").mkdir()
        root = await self._link(async_client, nas_dir)
        await self._link(async_client, nas_dir / "#recycle" / "keep", name="Keep", parent_id=root["id"])

        await self._scan(async_client, root["id"])

        assert await self._folder_names(async_client) == {"Toys", "Banana", "Keep"}

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_directory_directly_in_the_parent_mount_cannot_be_linked(
        self, async_client: AsyncClient, db_session, nas_dir, tmp_path
    ):
        """It is the mount's own subfolder, hidden or not scanned yet."""
        root = await self._link(async_client, nas_dir)
        data = {"name": "Cache", "external_path": str(nas_dir / ".cache"), "parent_id": root["id"]}
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 400
        assert "directly inside the parent external folder 'Toys'" in response.json()["detail"]

        # The same below a subfolder the scan made.
        await self._scan(async_client, root["id"])
        banana = find_folder_in_tree(await self._tree(async_client), "Banana")
        data = {"name": "Ea", "external_path": str(nas_dir / "Banana" / "@eaDir"), "parent_id": banana["id"]}
        response = await async_client.post("/api/v1/library/folders/external", json=data)
        assert response.status_code == 400

        # A path elsewhere, a managed parent or no parent is fine.
        other = tmp_path / "other"
        other.mkdir()
        await self._link(async_client, other, name="Other", parent_id=root["id"])
        managed = (await async_client.post("/api/v1/library/folders", json={"name": "Managed"})).json()
        await self._link(async_client, nas_dir / ".cache", name="Cache", parent_id=managed["id"])
        await self._link(async_client, nas_dir / "#recycle", name="Recycle")

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_toggle_is_refused_below_the_root(self, async_client: AsyncClient, db_session, nas_dir):
        root = await self._link(async_client, nas_dir)
        await self._scan(async_client, root["id"])
        banana = find_folder_in_tree(await self._tree(async_client), "Banana")
        managed = (await async_client.post("/api/v1/library/folders", json={"name": "Managed"})).json()

        assert (await self._show_hidden(async_client, banana["id"], True)).status_code == 400
        assert (await self._show_hidden(async_client, managed["id"], True)).status_code == 400
        assert (await self._show_hidden(async_client, 999999, True)).status_code == 404
        response = await async_client.patch(f"/api/v1/library/folders/{root['id']}/external", json={})
        assert response.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize(
        "values",
        [
            {"library_hidden_presets": '["amiga"]'},
            {"library_hidden_presets": "synology"},
            {"library_hidden_patterns": '["archive/old"]'},
            {"library_hidden_patterns": '["' + "x" * 256 + '"]'},
            {"library_hidden_patterns": '["old\\u0000.stl"]'},
            {"library_hidden_patterns": '["old\\t.stl"]'},
        ],
    )
    async def test_bad_settings_are_refused(self, async_client: AsyncClient, db_session, values):
        response = await async_client.put("/api/v1/settings/", json=values)
        assert response.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_null_settings_reset_to_the_defaults(self, async_client: AsyncClient, db_session):
        await self._settings(async_client, library_hidden_presets="[]", library_hidden_patterns='["*.bak"]')
        saved = await self._settings(async_client, library_hidden_presets=None, library_hidden_patterns=None)
        assert saved["library_hidden_presets"] == ""
        assert saved["library_hidden_patterns"] == ""
