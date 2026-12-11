"""360Viewer HTTPアプリの純Python部分を検証する退行テスト。"""

import importlib.util
import base64
import csv
import json
import os
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
APP_PATH = REPO_ROOT / "360viewer" / "app.py"


def read_exif_gps_tags(jpeg_bytes):
    """テスト用にJPEG APP1 EXIFからGPS IFDタグを読む。"""
    offset = 2
    while offset + 4 <= len(jpeg_bytes):
        marker = jpeg_bytes[offset:offset + 2]
        if marker == b"\xff\xe1":
            length = struct.unpack(">H", jpeg_bytes[offset + 2:offset + 4])[0]
            payload = jpeg_bytes[offset + 4:offset + 2 + length]
            if not payload.startswith(b"Exif\x00\x00II*\x00"):
                return {}
            tiff = payload[6:]
            ifd0_offset = struct.unpack("<I", tiff[4:8])[0]
            ifd0_count = struct.unpack("<H", tiff[ifd0_offset:ifd0_offset + 2])[0]
            gps_offset = None
            cursor = ifd0_offset + 2
            for _index in range(ifd0_count):
                tag, field_type, count = struct.unpack("<HHI", tiff[cursor:cursor + 8])
                value = tiff[cursor + 8:cursor + 12]
                if tag == 0x8825 and field_type == 4 and count == 1:
                    gps_offset = struct.unpack("<I", value)[0]
                    break
                cursor += 12
            if gps_offset is None:
                return {}
            gps_count = struct.unpack("<H", tiff[gps_offset:gps_offset + 2])[0]
            tags = {}
            cursor = gps_offset + 2
            for _index in range(gps_count):
                tag, field_type, count = struct.unpack("<HHI", tiff[cursor:cursor + 8])
                value = tiff[cursor + 8:cursor + 12]
                tags[tag] = (field_type, count, value)
                cursor += 12
            return tags
        if not marker.startswith(b"\xff"):
            break
        length = struct.unpack(">H", jpeg_bytes[offset + 2:offset + 4])[0]
        offset += 2 + length
    return {}


def load_viewer_app(temp_dir):
    """一時設定ファイルを使って360viewer/app.pyを読み込む。"""
    config = {
        "host": "127.0.0.1",
        "port": 8181,
        "video_dir": str(temp_dir / "videos"),
        "session_json_path": str(temp_dir / "viewer_session.json"),
        "viewer_cache_dir": str(temp_dir / "viewer_cache"),
        "viewer_jpeg_quality": 70,
        "viewer_progressive_jpeg": True,
        "viewer_max_width": 3072,
        "viewer_camera_height_m": 1.5,
        "viewer_hud_height_scale": 1.0,
    }
    config_path = temp_dir / "viewer_config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    module_name = f"viewer_app_test_{os.getpid()}_{id(temp_dir)}"
    spec = importlib.util.spec_from_file_location(module_name, APP_PATH)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"VIEWER_CONFIG": str(config_path)}):
        spec.loader.exec_module(module)
    return module


class ViewerAppValidationTests(unittest.TestCase):
    """外部HTTP入力を安全に正規化できることを確認する。"""

    def setUp(self):
        """各テストで独立したviewer設定を使う。"""
        self.temp_context = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.temp_context.name)
        self.app = load_viewer_app(self.temp_dir)

    def tearDown(self):
        """一時ディレクトリを破棄する。"""
        self.temp_context.cleanup()

    def test_diagnostic_endpoint_collects_the_viewer_process_environment(self):
        handler = object.__new__(self.app.ViewerHandler)
        handler.path = "/api/diagnostics"
        handler.send_json = mock.Mock()
        with mock.patch.object(self.app, "collect_environment", return_value={"pid": 123}) as collect:
            handler.do_GET()
        collect.assert_called_once_with()
        handler.send_json.assert_called_once_with({"pid": 123})

    def test_viewer_failed_thread_limited_open_reports_422_without_retry(self):
        video_dir = self.temp_dir / "videos"
        video_dir.mkdir()
        (video_dir / "sample.mp4").write_bytes(b"video")
        cap = mock.Mock()
        cap.isOpened.return_value = False
        cv2 = SimpleNamespace(VideoCapture=mock.Mock(return_value=cap),
                              CAP_FFMPEG=1900, CAP_PROP_N_THREADS=70)
        with mock.patch.dict(sys.modules, {"cv2": cv2}):
            with self.assertRaises(self.app.ApiError) as caught:
                self.app.extract_frame_jpeg("sample.mp4", 9571)
        self.assertEqual(caught.exception.status, 422)
        self.assertIn("8 decoder threads", caught.exception.message)
        cv2.VideoCapture.assert_called_once_with(str(video_dir / "sample.mp4"), 1900, [70, 8])
        cap.read.assert_not_called()
        cap.release.assert_called_once()

    def test_extract_frame_beyond_video_end_reports_range_without_decoding(self):
        video_dir = self.temp_dir / "videos"
        video_dir.mkdir()
        (video_dir / "sample.mp4").write_bytes(b"video")
        cap = mock.Mock()
        cap.isOpened.return_value = True
        cap.get.return_value = 53497.0
        cv2 = SimpleNamespace(VideoCapture=mock.Mock(return_value=cap), CAP_PROP_FRAME_COUNT=7,
                              CAP_PROP_POS_FRAMES=1)
        with mock.patch.dict(sys.modules, {"cv2": cv2}):
            with self.assertRaises(self.app.ApiError) as caught:
                self.app.extract_frame_jpeg("sample.mp4", 53671)
        self.assertEqual(caught.exception.status, 422)
        self.assertIn("0-53496", caught.exception.message)
        cap.set.assert_not_called()
        cap.read.assert_not_called()
        cap.release.assert_called_once()

    def test_valid_last_frame_read_failure_remains_a_decode_error(self):
        video_dir = self.temp_dir / "videos"
        video_dir.mkdir()
        (video_dir / "sample.mp4").write_bytes(b"video")
        cap = mock.Mock()
        cap.isOpened.return_value = True
        cap.get.return_value = 53497.0
        cap.read.return_value = (False, None)
        cap.get.side_effect = lambda prop: {7: 53497.0, 1: 53496.0, 5: 29.97}[prop]
        cv2 = SimpleNamespace(VideoCapture=mock.Mock(return_value=cap), CAP_PROP_FRAME_COUNT=7,
                              CAP_PROP_POS_FRAMES=1, CAP_PROP_FPS=5)
        with mock.patch.dict(sys.modules, {"cv2": cv2}), mock.patch("video_frames.shutil.which", return_value=None):
            with self.assertRaises(self.app.ApiError) as caught:
                self.app.extract_frame_jpeg("sample.mp4", 53496)
        self.assertEqual(caught.exception.status, 422)
        self.assertIn("Failed to read frame_index=53496", caught.exception.message)
        cap.set.assert_called_once_with(1, 53496)
        cap.read.assert_called_once()
        self.assertEqual(cap.release.call_count, 1)

    def test_viewer_cache_uses_validated_reader_generation(self):
        cfg = self.app.load_config()
        cache = self.app.viewer_cache_path("sample.mp4", 9571, cfg)
        self.assertIn("frame_009571_seek-v2_view_", cache.name)

    def test_viewer_rejects_bad_seek_without_ffmpeg_or_wrong_cache(self):
        video_dir = self.temp_dir / "videos"
        video_dir.mkdir()
        (video_dir / "sample.mp4").write_bytes(b"video")
        cap = mock.Mock()
        cap.isOpened.return_value = True
        cap.get.side_effect = lambda prop: {7: 53497.0, 1: -3071382977204209, 5: 29.97}[prop]
        cv2 = SimpleNamespace(VideoCapture=mock.Mock(return_value=cap), CAP_PROP_FRAME_COUNT=7,
                              CAP_PROP_POS_FRAMES=1, CAP_PROP_FPS=5, IMWRITE_JPEG_QUALITY=1,
                              imencode=mock.Mock(return_value=(True, SimpleNamespace(tobytes=lambda: b"correct jpeg"))))
        with mock.patch.dict(sys.modules, {"cv2": cv2}), \
                mock.patch("video_frames._ffmpeg_frame") as fallback:
            with self.assertRaises(self.app.ApiError) as caught:
                self.app.extract_frame_jpeg("sample.mp4", 9571)
            self.assertEqual(caught.exception.status, 422)
            self.assertIn("OpenCV seek position", caught.exception.message)
            fallback.assert_not_called()
        cap.read.assert_not_called()
        cv2.imencode.assert_not_called()
        self.assertFalse(self.app.viewer_cache_path("sample.mp4", 9571, self.app.load_config()).exists())
        cv2.VideoCapture.assert_called_once()

    def test_safe_video_name_rejects_paths_and_non_mp4(self):
        """動画名はvideo_dir直下のMP4ファイル名だけを許可する。"""
        self.assertEqual(self.app.safe_video_name("abc.mp4"), "abc.mp4")

        for value in ("../abc.mp4", "sub/abc.mp4", r"C:\tmp\abc.mp4", "abc.mov"):
            with self.subTest(value=value):
                with self.assertRaises(self.app.ApiError):
                    self.app.safe_video_name(value)

    def test_normalize_viewer_engine_accepts_psv_aliases(self):
        """Photo Sphere Viewer検証用engine名を安全に正規化する。"""
        self.assertEqual(self.app.normalize_viewer_engine("psv"), "psv")
        self.assertEqual(self.app.normalize_viewer_engine("photo-sphere-viewer"), "psv")
        self.assertEqual(self.app.normalize_viewer_engine("unknown"), "krpano")

    def test_photo_sphere_viewer_is_unavailable_without_vendor_files(self):
        """PSV本体を同梱しない状態では明示的に利用不可になる。"""
        missing_root = self.temp_dir / "missing_psv_vendor"
        self.app.PSV_CORE_JS_PATH = missing_root / "core" / "index.module.js"
        self.app.PSV_CORE_CSS_PATH = missing_root / "core" / "index.css"
        self.app.PSV_MARKERS_JS_PATH = missing_root / "markers-plugin" / "index.module.js"
        self.app.PSV_MARKERS_CSS_PATH = missing_root / "markers-plugin" / "index.css"
        self.app.PSV_THREE_JS_PATH = missing_root / "three" / "three.module.js"
        self.app.PSV_THREE_CORE_JS_PATH = missing_root / "three" / "three.core.js"

        self.assertFalse(self.app.photo_sphere_viewer_available())

    def test_build_viewer_html_can_select_psv_script(self):
        """krpano版と並走できるようPSV用JSを選択できる。"""
        html = self.app.build_viewer_html(
            {"state": {"video": "abc.mp4", "frame_index": 1}},
            krpano_available=True,
            frame_url="/frames/abc.mp4/1.jpg",
            viewer_engine="psv",
            psv_available=False,
        ).decode("utf-8")

        self.assertIn('/static/psv_viewer.js', html)
        self.assertNotIn('/static/viewer.js"></script>', html)

    def test_validate_state_payload_normalizes_view_and_target(self):
        """ビューア状態とクリックtargetを範囲内へ正規化する。"""
        state = self.app.validate_state_payload({
            "video": "abc.mp4",
            "frame_index": "12",
            "yaw_to_camera_heading": "370",
            "pitch": "-3.5",
            "zoom": "2",
            "viewer_camera_height_m": "1.2",
            "viewer_hud_height_scale": "1.3",
            "target": {
                "x_ratio": "1.5",
                "y_ratio": "-0.5",
                "yaw_delta_deg": "190",
                "pitch_delta_deg": "120",
                "target_yaw_to_camera_heading": "-10",
                "view_yaw_to_camera_heading": "725",
                "view_pitch": "-95",
                "view_zoom": "0",
                "projection": "unknown",
                "ground_distance_m": "3.4",
                "quality": "trusted",
            },
        })

        self.assertEqual(state["frame_index"], 12)
        self.assertEqual(state["yaw_to_camera_heading"], 10.0)
        self.assertEqual(state["pitch"], -3.5)
        self.assertEqual(state["zoom"], 2.0)
        self.assertEqual(state["viewer_camera_height_m"], 1.2)
        self.assertEqual(state["viewer_hud_height_scale"], 1.3)
        self.assertEqual(state["target"]["x_ratio"], 1.0)
        self.assertEqual(state["target"]["y_ratio"], 0.0)
        self.assertEqual(state["target"]["yaw_delta_deg"], -170.0)
        self.assertEqual(state["target"]["pitch_delta_deg"], 90.0)
        self.assertEqual(state["target"]["target_yaw_to_camera_heading"], 350.0)
        self.assertEqual(state["target"]["target_pitch_deg"], 0.0)
        self.assertEqual(state["target"]["view_yaw_to_camera_heading"], 5.0)
        self.assertEqual(state["target"]["view_pitch"], -90.0)
        self.assertEqual(state["target"]["view_zoom"], 0.01)
        self.assertEqual(state["target"]["projection"], "ground_plane")
        self.assertEqual(state["target"]["ground_distance_m"], 3.4)
        self.assertEqual(state["target"]["quality"], "trusted")

    def test_validate_state_payload_accepts_multiple_targets(self):
        """ダブルクリック複数点は順序ID付きtargetsとして保存する。"""
        state = self.app.validate_state_payload({
            "video": "abc.mp4",
            "frame_index": 12,
            "yaw_to_camera_heading": 10,
            "pitch": 0,
            "zoom": 1,
            "targets": [
                {
                    "x_ratio": 0.25,
                    "y_ratio": 0.5,
                    "yaw_delta_deg": -3,
                    "target_pitch_deg": 6,
                    "target_yaw_to_camera_heading": 7,
                    "view_zoom": 1,
                    "target_source": "viewer_marking",
                },
                {
                    "id": 8,
                    "order": 8,
                    "x_ratio": 0.75,
                    "y_ratio": 0.5,
                    "yaw_delta_deg": 4,
                    "target_yaw_to_camera_heading": 14,
                    "view_zoom": 1,
                },
            ],
        })

        self.assertEqual(len(state["targets"]), 2)
        self.assertEqual(state["targets"][0]["id"], 1)
        self.assertEqual(state["targets"][0]["order"], 1)
        self.assertEqual(state["targets"][0]["target_pitch_deg"], 6.0)
        self.assertEqual(state["targets"][0]["target_source"], "viewer_marking")
        self.assertEqual(state["targets"][1]["id"], 8)
        self.assertEqual(state["targets"][1]["order"], 8)
        self.assertEqual(state["target"], state["targets"][1])

    def test_validate_target_payload_accepts_restored_target_without_screen_ratio(self):
        """QGIS側で復元したtargetは画面クリック比率が無くても受け取れる。"""
        state = self.app.validate_state_payload({
            "video": "abc.mp4",
            "frame_index": 12,
            "yaw_to_camera_heading": 10,
            "pitch": 0,
            "zoom": 1,
            "targets": [
                {
                    "id": 3,
                    "order": 3,
                    "yaw_delta_deg": 4,
                    "target_yaw_to_camera_heading": 14,
                    "target_pitch_deg": -2,
                    "view_yaw_to_camera_heading": 10,
                    "view_pitch": 0,
                    "view_zoom": 1.2,
                },
            ],
        })

        self.assertEqual(len(state["targets"]), 1)
        self.assertEqual(state["targets"][0]["x_ratio"], 0.5)
        self.assertEqual(state["targets"][0]["y_ratio"], 0.5)
        self.assertEqual(state["targets"][0]["target_yaw_to_camera_heading"], 14.0)

    def test_write_session_is_atomic_json_write(self):
        """viewer_session.jsonは一時ファイルから置換され、有効なJSONとして残る。"""
        state = self.app.write_session({
            "video": "abc.mp4",
            "frame_index": 3,
            "yaw_to_camera_heading": 45.0,
            "pitch": 0.0,
            "zoom": 1.0,
        })

        session_path = self.app.load_config()["session_json_path"]
        self.assertTrue(session_path.is_file())
        self.assertFalse(session_path.with_name(f"{session_path.name}.tmp").exists())
        stored = json.loads(session_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["video"], "abc.mp4")
        self.assertEqual(stored["frame_index"], 3)
        self.assertEqual(stored["viewer_camera_height_m"], 1.5)
        self.assertEqual(stored["viewer_hud_height_scale"], 1.0)
        self.assertIn("updated_at", stored)
        self.assertEqual(state, stored)

    def test_request_args_accepts_camera_height_from_url(self):
        """初回表示URLのカメラ高さをviewer_session.jsonへ引き渡す。"""
        state = self.app.state_from_request_args({
            "viewer_camera_height_m": ["2.3"],
            "viewer_hud_height_scale": ["1.3"],
        }, "abc.mp4", 8)

        self.assertEqual(state["video"], "abc.mp4")
        self.assertEqual(state["frame_index"], 8)
        self.assertEqual(state["viewer_camera_height_m"], 2.3)
        self.assertEqual(state["viewer_hud_height_scale"], 1.3)

    def test_request_args_preserves_camera_height_from_existing_session(self):
        """既存ジョブsessionのカメラ高さを初回表示状態へ復元する。"""
        self.app.write_session({
            "video": "abc.mp4",
            "frame_index": 7,
            "yaw_to_camera_heading": 0.0,
            "pitch": 0.0,
            "zoom": 1.0,
            "viewer_camera_height_m": 1.9,
            "viewer_hud_height_scale": 1.25,
        })

        state = self.app.state_from_request_args({}, "abc.mp4", 8)

        self.assertEqual(state["viewer_camera_height_m"], 1.9)
        self.assertEqual(state["viewer_hud_height_scale"], 1.25)

    def test_navigation_payload_preserves_existing_view_when_omitted(self):
        """QGISナビゲーションpayloadが視点値やカメラ高を省略した場合は直近値を継承する。"""
        self.app.write_session({
            "video": "abc.mp4",
            "frame_index": 10,
            "yaw_to_camera_heading": 88.0,
            "pitch": -12.0,
            "zoom": 1.5,
            "viewer_camera_height_m": 1.8,
            "viewer_hud_height_scale": 1.2,
        })

        state = self.app.state_from_navigation_payload({
            "video": "abc.mp4",
            "frame_index": 11,
        })

        self.assertEqual(state["frame_index"], 11)
        self.assertEqual(state["yaw_to_camera_heading"], 88.0)
        self.assertEqual(state["pitch"], -12.0)
        self.assertEqual(state["zoom"], 1.5)
        self.assertEqual(state["viewer_camera_height_m"], 1.8)
        self.assertEqual(state["viewer_hud_height_scale"], 1.2)

    def test_navigation_payload_accepts_camera_height_from_qgis(self):
        """QGISから渡されたカメラ高さをviewer_session.jsonへ保存する。"""
        state = self.app.state_from_navigation_payload({
            "video": "abc.mp4",
            "frame_index": 11,
            "viewer_camera_height_m": "2.4",
            "viewer_hud_height_scale": "1.3",
        })

        self.assertEqual(state["viewer_camera_height_m"], 2.4)
        self.assertEqual(state["viewer_hud_height_scale"], 1.3)

    def test_navigation_payload_accepts_frame_position_from_qgis(self):
        """QGISから渡された現在フレーム座標をviewer_session.jsonへ保存する。"""
        state = self.app.state_from_navigation_payload({
            "video": "abc.mp4",
            "frame_index": 11,
            "frame_position": {
                "latitude": "35.1",
                "longitude": "136.2",
                "source": "qgis_frame_position",
            },
        })

        self.assertEqual(state["frame_position"]["latitude"], 35.1)
        self.assertEqual(state["frame_position"]["longitude"], 136.2)
        self.assertEqual(state["frame_position"]["source"], "qgis_frame_position")

    def test_navigation_payload_accepts_restored_targets_from_qgis(self):
        """QGISから渡された保存済みクリック点をviewer_session.jsonへ復元する。"""
        state = self.app.state_from_navigation_payload({
            "video": "abc.mp4",
            "frame_index": 11,
            "targets": [
                {
                    "id": 2,
                    "order": 2,
                    "yaw_delta_deg": -6,
                    "target_yaw_to_camera_heading": 82,
                    "target_pitch_deg": -4,
                    "view_yaw_to_camera_heading": 88,
                    "view_pitch": -2,
                    "view_zoom": 1.5,
                },
            ],
        })

        self.assertEqual(len(state["targets"]), 1)
        self.assertEqual(state["target"], state["targets"][0])
        self.assertEqual(state["targets"][0]["id"], 2)
        self.assertEqual(state["targets"][0]["x_ratio"], 0.5)

    def test_navigation_payload_preserves_detection_candidate_metadata(self):
        """YOLO候補targetの確認用メタデータをviewer_session.jsonへ残す。"""
        state = self.app.state_from_navigation_payload({
            "video": "abc.mp4",
            "frame_index": 11,
            "targets": [
                {
                    "id": 1,
                    "order": 1,
                    "yaw_delta_deg": 0,
                    "target_yaw_to_camera_heading": 82,
                    "target_pitch_deg": -4,
                    "view_yaw_to_camera_heading": 82,
                    "view_pitch": -4,
                    "view_zoom": 1.35,
                    "projection": "direction_only",
                    "quality": "direction_only",
                    "target_source": "yolo_candidate",
                    "viewer_marker": "target_point",
                    "candidate_id": "target_001",
                    "semantic_class": "traffic_sign",
                    "confidence": "0.87",
                    "review_status": "candidate",
                },
            ],
        })

        target = state["targets"][0]
        self.assertEqual(target["projection"], "direction_only")
        self.assertEqual(target["quality"], "direction_only")
        self.assertEqual(target["target_source"], "yolo_candidate")
        self.assertEqual(target["viewer_marker"], "target_point")
        self.assertEqual(target["candidate_id"], "target_001")
        self.assertEqual(target["semantic_class"], "traffic_sign")
        self.assertEqual(target["confidence"], 0.87)
        self.assertEqual(target["review_status"], "candidate")

    def test_navigation_payload_includes_reference_record(self):
        """matched_frames CSVがある場合、現在フレームのReference情報を返す。"""
        video_dir = self.temp_dir / "videos"
        video_dir.mkdir()
        matched_csv = video_dir / "abc_matched_frames.csv"
        matched_csv.write_text(
            "frame_index,kp,kp_distance_m,latitude,longitude\n"
            "11,P35,2.4,35.1,136.2\n",
            encoding="utf-8",
        )
        self.app.CONFIG_PATH = self.temp_dir / "viewer_config_runtime.json"
        self.app.CONFIG_PATH.write_text(json.dumps({
            "host": "127.0.0.1",
            "port": 8181,
            "video_dir": str(video_dir),
            "session_json_path": str(self.temp_dir / "viewer_session.json"),
            "viewer_cache_dir": str(self.temp_dir / "viewer_cache"),
        }), encoding="utf-8")

        payload = self.app.navigation_payload("abc.mp4", 11)

        self.assertEqual(payload["reference"]["label"], "P35")
        self.assertEqual(payload["reference"]["distance_m"], 2.4)
        self.assertEqual(payload["reference"]["latitude"], 35.1)
        self.assertEqual(payload["reference"]["longitude"], 136.2)

    def test_navigation_payload_prefers_reference_label(self):
        """新しいReference列がある場合は表示ラベルとしてreference_labelを優先する。"""
        video_dir = self.temp_dir / "videos"
        video_dir.mkdir()
        matched_csv = video_dir / "abc_matched_frames.csv"
        matched_csv.write_text(
            "frame_index,kp,reference_id,reference_name,reference_label,kp_distance_m,latitude,longitude\n"
            "11,北陸道上り KP:1991,1991,北陸道上り KP:1991,北陸道上り KP:1991,2.4,35.1,136.2\n",
            encoding="utf-8",
        )
        self.app.CONFIG_PATH = self.temp_dir / "viewer_config_runtime.json"
        self.app.CONFIG_PATH.write_text(json.dumps({
            "host": "127.0.0.1",
            "port": 8181,
            "video_dir": str(video_dir),
            "session_json_path": str(self.temp_dir / "viewer_session.json"),
            "viewer_cache_dir": str(self.temp_dir / "viewer_cache"),
        }), encoding="utf-8")

        payload = self.app.navigation_payload("abc.mp4", 11)

        self.assertEqual(payload["reference"]["label"], "北陸道上り KP:1991")
        self.assertEqual(payload["reference"]["reference_id"], "1991")
        self.assertEqual(payload["reference"]["reference_name"], "北陸道上り KP:1991")
        self.assertEqual(payload["reference"]["kp"], "北陸道上り KP:1991")

    def test_navigation_payload_includes_frame_position_record(self):
        """frames CSVがある場合、現在フレームの撮影点座標を返す。"""
        video_dir = self.temp_dir / "videos"
        video_dir.mkdir()
        frames_csv = self.temp_dir / "abc_frames.csv"
        frames_csv.write_text(
            "frame,latitude,longitude,aligned_latitude,aligned_longitude\n"
            "11,35.1,136.2,35.3,136.4\n",
            encoding="utf-8",
        )
        self.app.CONFIG_PATH = self.temp_dir / "viewer_config_runtime.json"
        self.app.CONFIG_PATH.write_text(json.dumps({
            "host": "127.0.0.1",
            "port": 8181,
            "video_dir": str(video_dir),
            "session_json_path": str(self.temp_dir / "viewer_session.json"),
            "viewer_cache_dir": str(self.temp_dir / "viewer_cache"),
        }), encoding="utf-8")

        payload = self.app.navigation_payload("abc.mp4", 11)

        self.assertEqual(payload["frame_position"]["latitude"], 35.3)
        self.assertEqual(payload["frame_position"]["longitude"], 136.4)
        self.assertEqual(payload["frame_position"]["source"], "frames_csv")

    def test_navigation_payload_finds_frame_csv_from_navigation_json(self):
        """navigation JSONのframes_csvから、動画stem以外のCSV名も解決する。"""
        video_dir = self.temp_dir / "videos"
        video_dir.mkdir()
        frames_csv = self.temp_dir / "route_walk_frames.csv"
        frames_csv.write_text(
            "frame,latitude,longitude\n"
            "11,35.1,136.2\n",
            encoding="utf-8",
        )
        navigation_json = self.temp_dir / "route_walk_navigation.json"
        navigation_json.write_text(json.dumps({
            "video": str(video_dir / "abc.mp4"),
            "frames_csv": "route_walk_frames.csv",
        }), encoding="utf-8")
        self.app.CONFIG_PATH = self.temp_dir / "viewer_config_runtime.json"
        self.app.CONFIG_PATH.write_text(json.dumps({
            "host": "127.0.0.1",
            "port": 8181,
            "video_dir": str(video_dir),
            "session_json_path": str(self.temp_dir / "viewer_session.json"),
            "viewer_cache_dir": str(self.temp_dir / "viewer_cache"),
        }), encoding="utf-8")

        payload = self.app.navigation_payload("abc.mp4", 11)

        self.assertEqual(payload["frame_position"]["latitude"], 35.1)
        self.assertEqual(payload["frame_position"]["longitude"], 136.2)

    def test_navigation_resolves_gpx_details_for_current_video_and_frame(self):
        timestamp = "2026-12-11T01:00:00.000Z"
        path = self.temp_dir / "survey_frames.csv"
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["frame", "timestamp", "gpx_details", "video"])
            writer.writerow([11, timestamp, json.dumps({
                "ele": "0",
                "name": "橋",
                "speed_kmh": 0,
                "events": [
                    {"kind": "observation", "code": "3"},
                    {"kind": "acceleration", "id": "e1", "axis": "z", "peak_g": "-1.3", "threshold_g": 1.2},
                    {"kind": "acceleration", "id": "e2", "axis": "z", "peak_g": "NaN"},
                ],
                "waypoints": [{"cmt": "北側", "ele": "NaN"}],
                "extensions": {"event": "hidden"},
            }), "survey 現場.mp4"])
            writer.writerow([12, timestamp, "{broken", "survey 現場.mp4"])
        expected = {
            "timestamp": timestamp, "ele": 0.0, "name": "橋", "waypoints": [{"cmt": "北側"}],
            "speed_kmh": 0.0, "events": [
                {"kind": "observation", "code": "3"},
                {"kind": "acceleration", "id": "e1", "axis": "z", "peak_g": -1.3, "threshold_g": 1.2},
            ],
        }
        self.assertEqual(self.app.navigation_payload("survey 現場.mp4", 11)["gpx_info"], expected)
        self.assertEqual(self.app.navigation_payload("survey 現場.mp4", 12)["gpx_info"], {"timestamp": timestamp})
        self.assertIsNone(self.app.navigation_payload("survey 現場.mp4", 13)["gpx_info"])
        self.assertIsNone(self.app.navigation_payload("survey 別現場.mp4", 11)["gpx_info"])

        command = self.app.state_from_navigation_payload({
            "video": "survey 現場.mp4", "frame_index": 11, "gpx_info": {"name": "GPKG"},
        })
        self.app.write_command(command)
        self.assertEqual(self.app.navigation_payload("survey 現場.mp4", 11)["gpx_info"], {"name": "GPKG"})
        self.assertIsNone(self.app.navigation_payload("other.mp4", 11)["gpx_info"])
        self.assertEqual(self.app.navigation_payload("survey 現場.mp4", 12)["gpx_info"], {"timestamp": timestamp})

    def test_snapshot_exif_keeps_only_gpx_info_sent_with_snapshot(self):
        jpeg = b"\xff\xd8\xff\xdb\x00C\x00" + b"\x00" * 64 + b"\xff\xd9"
        payload = {
            "video": "abc.mp4", "frame_index": 1,
            "image_data": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii"),
        }
        saved = self.app.save_snapshot({**payload, "gpx_info": {"ele": 12.5}})
        self.assertIn(b'"gpx_info":{"ele":12.5}', Path(saved["path"]).read_bytes())
        saved = self.app.save_snapshot({**payload, "gpx_info": None})
        self.assertNotIn(b'"gpx_info"', Path(saved["path"]).read_bytes())

    def test_save_snapshot_writes_jpeg_with_exif(self):
        """ブラウザから送られたJPEGをsnapshotsへ保存し、EXIF APP1を付与する。"""
        tiny_jpeg = base64.b64encode(
            b"\xff\xd8\xff\xdb\x00C\x00" + b"\x00" * 64 + b"\xff\xd9"
        ).decode("ascii")

        result = self.app.save_snapshot({
            "video": "abc.mp4",
            "frame_index": 11,
            "image_data": f"data:image/jpeg;base64,{tiny_jpeg}",
            "yaw_to_camera_heading": 90,
            "pitch": -5,
            "zoom": 1.2,
            "viewer_projection": "sphere",
            "reference": {
                "label": "P35",
                "distance_m": 2.4,
                "latitude": 35.1,
                "longitude": 136.2,
            },
            "frame_position": {
                "latitude": 35.3,
                "longitude": 136.4,
                "source": "frames_csv",
            },
        })

        path = Path(result["path"])
        self.assertTrue(path.is_file())
        data = path.read_bytes()
        self.assertTrue(data.startswith(b"\xff\xd8\xff\xe1"))
        self.assertIn(b"Exif\x00\x00", data[:32])
        gps_tags = read_exif_gps_tags(data)
        self.assertIn(0x0000, gps_tags)
        self.assertIn(0x0001, gps_tags)
        self.assertIn(0x0002, gps_tags)
        self.assertIn(0x0003, gps_tags)
        self.assertIn(0x0004, gps_tags)
        self.assertIn(0x0012, gps_tags)
        self.assertTrue(result["gps_written"])
        self.assertEqual(result["gps_source"], "frames_csv")

    def test_save_snapshot_uses_frame_csv_without_reference_match(self):
        """Reference未マッチでも、元フレームCSVの撮影点座標をGPS EXIFへ使う。"""
        video_dir = self.temp_dir / "videos"
        video_dir.mkdir()
        frames_csv = self.temp_dir / "abc_frames.csv"
        frames_csv.write_text(
            "frame,latitude,longitude\n"
            "11,35.1,136.2\n",
            encoding="utf-8",
        )
        self.app.CONFIG_PATH = self.temp_dir / "viewer_config_runtime.json"
        self.app.CONFIG_PATH.write_text(json.dumps({
            "host": "127.0.0.1",
            "port": 8181,
            "video_dir": str(video_dir),
            "session_json_path": str(self.temp_dir / "viewer_session.json"),
            "viewer_cache_dir": str(self.temp_dir / "viewer_cache"),
        }), encoding="utf-8")
        tiny_jpeg = base64.b64encode(
            b"\xff\xd8\xff\xdb\x00C\x00" + b"\x00" * 64 + b"\xff\xd9"
        ).decode("ascii")

        result = self.app.save_snapshot({
            "video": "abc.mp4",
            "frame_index": 11,
            "image_data": f"data:image/jpeg;base64,{tiny_jpeg}",
        })

        self.assertTrue(Path(result["path"]).is_file())
        self.assertTrue(result["gps_written"])
        self.assertEqual(result["gps_source"], "frames_csv")
        self.assertIsNone(result["reference"])
        self.assertEqual(result["frame_position"]["latitude"], 35.1)
        self.assertEqual(result["frame_position"]["longitude"], 136.2)


if __name__ == "__main__":
    unittest.main()
