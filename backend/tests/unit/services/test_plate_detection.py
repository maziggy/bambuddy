"""Unit tests for plate detection service."""

from unittest.mock import MagicMock, patch

import pytest

# Mock cv2 and numpy before importing the module
cv2_mock = MagicMock()
np_mock = MagicMock()


class TestPlateDetectionResult:
    """Tests for PlateDetectionResult class."""

    def test_result_to_dict(self):
        """Verify PlateDetectionResult.to_dict() returns correct structure."""
        with patch.dict("sys.modules", {"cv2": cv2_mock, "numpy": np_mock}):
            import importlib

            import backend.app.services.plate_detection as pd_module

            importlib.reload(pd_module)
            PlateDetectionResult = pd_module.PlateDetectionResult

            result = PlateDetectionResult(
                is_empty=True,
                confidence=0.95,
                difference_percent=0.5,
                message="Test message",
                debug_image=None,
                needs_calibration=False,
            )

            d = result.to_dict()

            assert d["is_empty"] is True
            assert d["confidence"] == 0.95
            assert d["difference_percent"] == 0.5
            assert d["message"] == "Test message"
            assert d["has_debug_image"] is False
            assert d["needs_calibration"] is False

    def test_result_with_debug_image(self):
        """Verify has_debug_image is True when debug_image is provided."""
        with patch.dict("sys.modules", {"cv2": cv2_mock, "numpy": np_mock}):
            import importlib

            import backend.app.services.plate_detection as pd_module

            importlib.reload(pd_module)
            PlateDetectionResult = pd_module.PlateDetectionResult

            result = PlateDetectionResult(
                is_empty=False,
                confidence=0.8,
                difference_percent=5.0,
                message="Objects detected",
                debug_image=b"fake_image_data",
                needs_calibration=False,
            )

            d = result.to_dict()
            assert d["has_debug_image"] is True

    def test_result_needs_calibration(self):
        """Verify needs_calibration flag is preserved."""
        with patch.dict("sys.modules", {"cv2": cv2_mock, "numpy": np_mock}):
            import importlib

            import backend.app.services.plate_detection as pd_module

            importlib.reload(pd_module)
            PlateDetectionResult = pd_module.PlateDetectionResult

            result = PlateDetectionResult(
                is_empty=True,
                confidence=0.0,
                difference_percent=0.0,
                message="No calibration",
                needs_calibration=True,
            )

            d = result.to_dict()
            assert d["needs_calibration"] is True


class TestPlateDetector:
    """Tests for PlateDetector class."""

    def test_detector_initialization(self):
        """Verify PlateDetector initializes with default values."""
        with patch.dict("sys.modules", {"cv2": cv2_mock, "numpy": np_mock}):
            # Re-import to get fresh module
            import importlib

            import backend.app.services.plate_detection as pd_module

            importlib.reload(pd_module)

            # Mock OPENCV_AVAILABLE
            pd_module.OPENCV_AVAILABLE = True

            detector = pd_module.PlateDetector()
            assert detector.roi == (0.15, 0.35, 0.70, 0.55)
            assert detector.difference_threshold == 1.0

    def test_detector_custom_roi(self):
        """Verify PlateDetector accepts custom ROI."""
        with patch.dict("sys.modules", {"cv2": cv2_mock, "numpy": np_mock}):
            import importlib

            import backend.app.services.plate_detection as pd_module

            importlib.reload(pd_module)

            pd_module.OPENCV_AVAILABLE = True

            custom_roi = (0.1, 0.2, 0.8, 0.6)
            detector = pd_module.PlateDetector(roi=custom_roi)
            assert detector.roi == custom_roi

    def test_detector_raises_without_opencv(self):
        """Verify PlateDetector raises when OpenCV not available."""
        with patch.dict("sys.modules", {"cv2": cv2_mock, "numpy": np_mock}):
            import importlib

            import backend.app.services.plate_detection as pd_module

            importlib.reload(pd_module)

            pd_module.OPENCV_AVAILABLE = False

            with pytest.raises(RuntimeError, match="OpenCV is not installed"):
                pd_module.PlateDetector()


class TestCalibrationStatus:
    """Tests for calibration status functions."""

    def test_get_calibration_status_no_opencv(self):
        """Verify calibration status when OpenCV not available."""
        with patch.dict("sys.modules", {"cv2": cv2_mock, "numpy": np_mock}):
            import importlib

            import backend.app.services.plate_detection as pd_module

            importlib.reload(pd_module)

            pd_module.OPENCV_AVAILABLE = False

            status = pd_module.get_calibration_status(1)

            assert status["available"] is False
            assert status["calibrated"] is False
            assert status["reference_count"] == 0
            assert "OpenCV not available" in status["message"]

    def test_is_plate_detection_available_true(self):
        """Verify is_plate_detection_available returns True when OpenCV available."""
        with patch.dict("sys.modules", {"cv2": cv2_mock, "numpy": np_mock}):
            import importlib

            import backend.app.services.plate_detection as pd_module

            importlib.reload(pd_module)

            pd_module.OPENCV_AVAILABLE = True
            assert pd_module.is_plate_detection_available() is True

    def test_is_plate_detection_available_false(self):
        """Verify is_plate_detection_available returns False when OpenCV not available."""
        with patch.dict("sys.modules", {"cv2": cv2_mock, "numpy": np_mock}):
            import importlib

            import backend.app.services.plate_detection as pd_module

            importlib.reload(pd_module)

            pd_module.OPENCV_AVAILABLE = False
            assert pd_module.is_plate_detection_available() is False


class TestReferencesPerCamera:
    """Reference photos are matched per live-view camera (#3870)."""

    @pytest.fixture
    def detector(self, tmp_path):
        np = pytest.importorskip("numpy")
        cv2 = pytest.importorskip("cv2")
        from backend.app.services import plate_detection

        rng = np.random.default_rng(1)
        ok, buf = cv2.imencode(".jpg", rng.integers(0, 255, (240, 320, 3), dtype=np.uint8))
        assert ok
        self.jpeg = buf.tobytes()
        with (
            patch.object(plate_detection, "_get_calibration_dir", return_value=tmp_path),
            patch.object(plate_detection, "OPENCV_AVAILABLE", True),
            patch.object(plate_detection, "cv2", cv2, create=True),
            patch.object(plate_detection, "np", np, create=True),
        ):
            yield plate_detection.PlateDetector()

    def _untag(self, detector, printer_id=1):
        meta = detector._load_metadata(printer_id)
        for ref in meta.get("references", {}).values():
            ref.pop("camera", None)
        detector._save_metadata(printer_id, meta)

    def test_calibrate_stores_camera_tag(self, detector):
        ok, _, idx = detector.calibrate(self.jpeg, 1, camera="birdseye")
        assert ok
        assert detector.get_references(1)[idx]["camera"] == "birdseye"

    def test_calibrate_without_camera_writes_no_key(self, detector):
        ok, _, idx = detector.calibrate(self.jpeg, 1)
        assert ok
        assert "camera" not in detector._load_metadata(1)["references"][str(idx)]
        assert detector.get_references(1)[idx]["camera"] is None

    def test_other_camera_has_no_reference(self, detector):
        detector.calibrate(self.jpeg, 1)
        self._untag(detector)
        result = detector.analyze_frame(self.jpeg, 1, camera="birdseye")
        assert result.needs_calibration is True
        assert result.failure_reason == "no_reference_for_camera"
        assert "birdseye" in result.message

    def test_untagged_reference_counts_as_chamber(self, detector):
        detector.calibrate(self.jpeg, 1)
        self._untag(detector)
        result = detector.analyze_frame(self.jpeg, 1, camera="chamber")
        assert result.failure_reason is None
        assert result.needs_calibration is False

    def test_camera_none_uses_every_reference(self, detector):
        detector.calibrate(self.jpeg, 1, camera="birdseye")
        assert len(detector._get_reference_paths(1)) == 1
        assert len(detector._get_reference_paths(1, camera="chamber")) == 0
        assert len(detector._get_reference_paths(1, camera="birdseye")) == 1
        assert detector.analyze_frame(self.jpeg, 1).failure_reason is None

    def test_no_references_at_all_still_not_calibrated(self, detector):
        result = detector.analyze_frame(self.jpeg, 1, camera="birdseye")
        assert result.needs_calibration is True
        assert result.failure_reason is None

    def test_delete_keeps_tag_with_image(self, detector):
        detector.calibrate(self.jpeg, 1, label="a", camera="chamber")
        detector.calibrate(self.jpeg, 1, label="b", camera="birdseye")
        assert detector.delete_reference(1, 0)
        refs = detector.get_references(1)
        assert [(r["label"], r["camera"]) for r in refs] == [("b", "birdseye")]

    def test_rotation_keeps_tag_with_image(self, detector):
        for i in range(detector.MAX_REFERENCES + 1):
            detector.calibrate(
                self.jpeg, 1, label=str(i), camera="birdseye" if i == detector.MAX_REFERENCES else "chamber"
            )
        refs = detector.get_references(1)
        assert refs[-1]["label"] == str(detector.MAX_REFERENCES)
        assert refs[-1]["camera"] == "birdseye"
        assert refs[0]["camera"] == "chamber"


class TestReferencesOfAnotherSize:
    """A reference of another size is another camera's picture, untagged from
    before the upgrade: stretched over this camera's frame it can only fail
    the check, so it is left out when the check names its camera (#3870)."""

    @pytest.fixture
    def detector(self, tmp_path):
        np = pytest.importorskip("numpy")
        cv2 = pytest.importorskip("cv2")
        from backend.app.services import plate_detection

        def jpeg(height, width, seed):
            rng = np.random.default_rng(seed)
            ok, buf = cv2.imencode(".jpg", rng.integers(0, 255, (height, width, 3), dtype=np.uint8))
            assert ok
            return buf.tobytes()

        self.frame = jpeg(240, 320, 1)
        self.other_size = jpeg(300, 320, 2)
        with (
            patch.object(plate_detection, "_get_calibration_dir", return_value=tmp_path),
            patch.object(plate_detection, "OPENCV_AVAILABLE", True),
            patch.object(plate_detection, "cv2", cv2, create=True),
            patch.object(plate_detection, "np", np, create=True),
        ):
            yield plate_detection.PlateDetector()

    def test_only_another_size_means_no_reference_for_the_camera(self, detector):
        detector.calibrate(self.other_size, 1)  # untagged: counts as chamber
        result = detector.analyze_frame(self.frame, 1, camera="chamber")
        assert result.needs_calibration is True
        assert result.failure_reason == "no_reference_for_camera"

    def test_a_reference_of_the_same_size_is_still_used(self, detector):
        detector.calibrate(self.other_size, 1)
        detector.calibrate(self.frame, 1)
        result = detector.analyze_frame(self.frame, 1, camera="chamber")
        assert result.failure_reason is None
        assert result.is_empty
        assert result.message.endswith("ref 2/2)")

    def test_without_a_camera_it_is_resized_as_before(self, detector):
        """A single-camera printer: no other camera's picture to mistake it for."""
        detector.calibrate(self.other_size, 1)
        result = detector.analyze_frame(self.frame, 1)
        assert result.failure_reason is None
        assert result.needs_calibration is False


class TestLiveCameraFor:
    def test_single_camera_unknown_and_missing_state(self):
        from backend.app.utils.printer_cameras import live_camera_for

        assert live_camera_for(None) is None
        assert live_camera_for(MagicMock(liveview_camera=4, liveview_cameras=[4])) is None
        assert live_camera_for(MagicMock(liveview_camera=None, liveview_cameras=[4, 5])) is None

    def test_two_cameras(self):
        from backend.app.utils.printer_cameras import live_camera_for

        assert live_camera_for(MagicMock(liveview_camera=5, liveview_cameras=[1, 4, 5])) == "birdseye"
        assert live_camera_for(MagicMock(liveview_camera=4, liveview_cameras=[4, 5])) == "chamber"


class TestEvictionAndCountsPerCamera:
    @pytest.fixture
    def detector(self, tmp_path):
        np = pytest.importorskip("numpy")
        cv2 = pytest.importorskip("cv2")
        from backend.app.services import plate_detection

        rng = np.random.default_rng(2)
        ok, buf = cv2.imencode(".jpg", rng.integers(0, 255, (240, 320, 3), dtype=np.uint8))
        assert ok
        self.jpeg = buf.tobytes()
        with (
            patch.object(plate_detection, "_get_calibration_dir", return_value=tmp_path),
            patch.object(plate_detection, "OPENCV_AVAILABLE", True),
            patch.object(plate_detection, "cv2", cv2, create=True),
            patch.object(plate_detection, "np", np, create=True),
        ):
            yield plate_detection.PlateDetector()

    def _labels(self, detector):
        return [(r["label"], r["camera"]) for r in detector.get_references(1)]

    def test_birdseye_recalibration_keeps_chamber_references(self, detector):
        for i in range(4):
            detector.calibrate(self.jpeg, 1, label=f"c{i}", camera="chamber")
        detector.calibrate(self.jpeg, 1, label="b0", camera="birdseye")
        for i in range(1, 4):
            detector.calibrate(self.jpeg, 1, label=f"b{i}", camera="birdseye")
        refs = self._labels(detector)
        assert refs[:4] == [(f"c{i}", "chamber") for i in range(4)]
        assert refs[4] == ("b3", "birdseye")
        assert len(refs) == 5

    def test_full_chamber_set_evicts_oldest_chamber_as_fallback(self, detector):
        for i in range(5):
            detector.calibrate(self.jpeg, 1, label=f"c{i}", camera="chamber")
        detector.calibrate(self.jpeg, 1, label="b0", camera="birdseye")
        assert self._labels(detector) == [(f"c{i}", "chamber") for i in range(1, 5)] + [("b0", "birdseye")]

    def test_untagged_counts_as_chamber_for_eviction(self, detector):
        detector.calibrate(self.jpeg, 1, label="old")  # untagged
        detector.calibrate(self.jpeg, 1, label="b0", camera="birdseye")
        for i in range(3):
            detector.calibrate(self.jpeg, 1, label=f"c{i}", camera="chamber")
        detector.calibrate(self.jpeg, 1, label="c3", camera="chamber")
        assert [r[0] for r in self._labels(detector)] == ["b0", "c0", "c1", "c2", "c3"]

    def test_camera_none_evicts_overall_oldest(self, detector):
        for i in range(5):
            detector.calibrate(self.jpeg, 1, label=str(i), camera="birdseye" if i else "chamber")
        detector.calibrate(self.jpeg, 1, label="n")
        assert [r[0] for r in self._labels(detector)] == ["1", "2", "3", "4", "n"]

    def test_counts_per_camera(self, detector):
        from backend.app.services import plate_detection

        get_calibration_status = plate_detection.get_calibration_status
        detector.calibrate(self.jpeg, 1, camera="chamber")
        detector.calibrate(self.jpeg, 1, camera="chamber")
        detector.calibrate(self.jpeg, 1, camera="birdseye")
        assert detector.get_calibration_count(1) == 3
        assert detector.get_calibration_count(1, "chamber") == 2
        assert get_calibration_status(1, camera="birdseye")["reference_count"] == 1
        assert get_calibration_status(1)["reference_count"] == 3
        assert get_calibration_status(1, camera="birdseye")["max_references"] == 5
