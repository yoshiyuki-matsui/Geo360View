import tempfile
import unittest
from pathlib import Path

from TenkakuNinja.geo_util import gpx_overlay_details, interpolate_gpx_to_frames, read_gpx


class GpxOverlayTests(unittest.TestCase):
    def test_standard_details_follow_shifted_frames_and_ignore_extensions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "track.gpx"
            path.write_text(
                """<gpx xmlns="http://www.topografix.com/GPX/1/1" xmlns:vendor="urn:vendor">
                  <wpt lat="35" lon="136"><time>2026-12-11T01:00:01Z</time>
                    <name>点検地点</name><cmt>北側</cmt></wpt>
                  <wpt lat="35" lon="136"><name>時刻がない地点</name></wpt>
                  <trk><trkseg>
                    <trkpt lat="35" lon="136"><time>2026-12-11T01:00:00Z</time>
                      <ele>0</ele><extensions><name>Vendor event</name><ele>99</ele></extensions>
                    </trkpt>
                    <trkpt lat="35.01" lon="136"><time>2026-12-11T01:00:02Z</time>
                      <name>橋</name><vendor:cmt>Vendor comment</vendor:cmt>
                    </trkpt>
                    <trkpt lat="35.02" lon="136"><time>2026-12-11T01:00:04Z</time></trkpt>
                  </trkseg></trk>
                </gpx>""",
                encoding="utf-8",
            )
            points, info = read_gpx(path, diagnostics=True, include_overlay=True)
            self.assertEqual(read_gpx(path), points)

        fps = 2
        frames = interpolate_gpx_to_frames(points, fps)
        for shift in (-1, 3):
            with self.subTest(shift=shift):
                rows = [
                    (index + shift, index, *row)
                    for index, row in enumerate(frames)
                    if index + shift >= 0
                ]
                result = gpx_overlay_details(rows, points, info, fps)
                self.assertEqual(result[2 + shift], {
                    "ele": "0",
                    "waypoints": [{"name": "点検地点", "cmt": "北側"}],
                })
                self.assertEqual(result[4 + shift], {"name": "橋"})
                self.assertNotIn(7 + shift, result)

    def test_known_extension_speed_and_events_follow_shift(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "track.gpx"
            document = """<gpx xmlns="http://www.topografix.com/GPX/1/1" xmlns:r="nsc">
              <trk><trkseg>
              <trkpt lat="35" lon="136"><time>2026-12-11T01:00:00Z</time>
                <extensions><r:extension><r:serial>0001000</r:serial>
                  <r:imu><r:recording_id>record-1</r:recording_id><r:active id="active"/></r:imu>
                  <r:user><r:input>12</r:input></r:user><r:sensor><r:velocity>36</r:velocity></r:sensor>
                </r:extension></extensions>
              </trkpt>
              <trkpt lat="35.01" lon="136"><time>2026-12-11T01:00:02Z</time>
                <extensions><r:extension><r:serial>0003000</r:serial>
                  <r:imu><r:recording_id>record-1</r:recording_id></r:imu>
                  <r:sensor><r:velocity>0</r:velocity></r:sensor>
                </r:extension></extensions>
              </trkpt>
              <trkpt lat="35.02" lon="136"><time>2026-12-11T01:00:04Z</time>
                <extensions><r:velocity>NaN</r:velocity></extensions>
              </trkpt>
              <extensions><r:imu_summary recording_id="record-1"><r:state>finished</r:state>
                <r:acceleration_event id="event-1" axis="z" peak_g="-1.3" threshold_g="1.2">
                  <r:peak alignment_quality="host_receive_interpolated" gpx_recording_id="record-1"
                    gpx_serial_before="1000" gpx_serial_after="3000" gpx_serial_estimate_ms="2000"/>
                </r:acceleration_event>
                <r:acceleration_event id="event-other" axis="z" peak_g="2">
                  <r:peak alignment_quality="host_receive_interpolated" gpx_recording_id="other"
                    gpx_serial_before="1000" gpx_serial_after="3000" gpx_serial_estimate_ms="2000"/>
                </r:acceleration_event>
              </r:imu_summary></extensions>
              </trkseg></trk></gpx>"""
            path.write_text(document, encoding="utf-8")
            points, info = read_gpx(path, include_overlay=True)
            self.assertEqual(len(info["events"]), 3)
            fps, shift = 2, 3
            frames = interpolate_gpx_to_frames(points, fps)
            rows = [(index + shift, index, *row) for index, row in enumerate(frames)]
            details = gpx_overlay_details(rows, points, info, fps)
            self.assertEqual(details[3], {"speed_kmh": 36.0, "events": [
                {"kind": "observation", "code": "1"}, {"kind": "observation", "code": "2"},
            ]})
            self.assertEqual(details[5]["events"], [{
                "kind": "acceleration", "id": "event-1", "axis": "z",
                "peak_g": -1.3, "threshold_g": 1.2,
            }])
            self.assertEqual(details[7], {"speed_kmh": 0.0})
            self.assertNotIn(10, details)
            for replacement, count in (('xmlns:r="other"', 0), ('<r:state>unavailable', 2)):
                marker = 'xmlns:r="nsc"' if count == 0 else '<r:state>finished'
                path.write_text(document.replace(marker, replacement), encoding="utf-8")
                _, altered = read_gpx(path, include_overlay=True)
                self.assertEqual(len(altered["events"]), count)
                if count == 0:
                    self.assertTrue(all(not row for row in altered["sample_details"]))
