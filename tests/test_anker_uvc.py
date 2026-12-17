"""Testes unitários ao protocolo UVC XU 6 e V4L2 da Anker PowerConf C200 (sem hardware)."""

from __future__ import annotations

import ctypes
import errno
import os
import tempfile
import unittest
from unittest import mock

import anker_uvc
from tests.helpers import isolate_state


class StructAbiAndConstantsTest(unittest.TestCase):
    def test_ctypes_struct_sizes_and_ioctl_numbers_match_linux_x86_64(self):
        self.assertEqual(ctypes.sizeof(anker_uvc.UvcXuControlQuery), 16)
        self.assertEqual(ctypes.sizeof(anker_uvc.V4L2QueryCtrl), 68)
        self.assertEqual(ctypes.sizeof(anker_uvc.V4L2QueryMenu), 44)
        self.assertEqual(ctypes.sizeof(anker_uvc.V4L2Control), 8)
        self.assertEqual(ctypes.sizeof(anker_uvc.V4L2FmtDesc), 64)
        self.assertEqual(ctypes.sizeof(anker_uvc.V4L2FrmSizeEnum), 44)
        self.assertEqual(ctypes.sizeof(anker_uvc.V4L2FrmIvalEnum), 52)
        self.assertEqual(ctypes.sizeof(anker_uvc.V4L2Format), 208)
        self.assertEqual(ctypes.sizeof(anker_uvc.V4L2StreamParm), 204)
        self.assertEqual(anker_uvc.UVCIOC_CTRL_QUERY, 0xC0107521)
        self.assertEqual(anker_uvc.VIDIOC_ENUM_FMT, 0xC0405602)
        self.assertEqual(anker_uvc.VIDIOC_G_FMT, 0xC0D05604)
        self.assertEqual(anker_uvc.VIDIOC_S_FMT, 0xC0D05605)
        self.assertEqual(anker_uvc.VIDIOC_G_PARM, 0xC0CC5615)
        self.assertEqual(anker_uvc.VIDIOC_S_PARM, 0xC0CC5616)
        self.assertEqual(anker_uvc.VIDIOC_QUERYCTRL, 0xC0445624)
        self.assertEqual(anker_uvc.VIDIOC_QUERYMENU, 0xC02C5625)
        self.assertEqual(anker_uvc.VIDIOC_G_CTRL, 0xC008561B)
        self.assertEqual(anker_uvc.VIDIOC_S_CTRL, 0xC008561C)
        self.assertEqual(anker_uvc.VIDIOC_ENUM_FRAMESIZES, 0xC02C564A)
        self.assertEqual(anker_uvc.VIDIOC_ENUM_FRAMEINTERVALS, 0xC034564B)


class PayloadCodecTest(unittest.TestCase):
    def test_parse_and_pack_frame_payload_preserves_other_field(self):
        # Payload real capturado da C200: FOV 65 (0x41), mic 90 (0x5a)
        raw = bytearray(60)
        raw[2] = 0x41
        raw[5] = 0x5A
        self.assertEqual(anker_uvc.parse_frame_payload(raw), (65, 90))

        # Alterar FOV para 95 tem de preservar mic=90
        updated_fov = anker_uvc.pack_fov_payload(raw, 95)
        self.assertEqual(updated_fov[0], 0x00)
        self.assertEqual(updated_fov[1], 0x01)
        self.assertEqual(anker_uvc.parse_frame_payload(updated_fov), (95, 90))

        # Alterar mic para 0 (omnidirecional) tem de preservar FOV=95
        updated_mic = anker_uvc.pack_mic_payload(updated_fov, 0)
        self.assertEqual(anker_uvc.parse_frame_payload(updated_mic), (95, 0))

        # Alterar mic para 90 novamente
        updated_mic_90 = anker_uvc.pack_mic_payload(updated_mic, 90)
        self.assertEqual(anker_uvc.parse_frame_payload(updated_mic_90), (95, 90))

    def test_short_frame_payload_raises_value_error(self):
        with self.assertRaises(ValueError):
            anker_uvc.parse_frame_payload(b"\x00" * 6)
        with self.assertRaises(ValueError):
            anker_uvc.pack_fov_payload(b"\x00" * 6, 78)
        with self.assertRaises(ValueError):
            anker_uvc.pack_mic_payload(b"\x00" * 6, 90)

    def test_pack_bool_and_restore_payloads(self):
        buf = bytearray([0, 2, 3, 4])
        on_buf = anker_uvc.pack_bool_payload(buf, True)
        self.assertEqual(list(on_buf), [1, 2, 3, 4])
        off_buf = anker_uvc.pack_bool_payload(on_buf, False)
        self.assertEqual(list(off_buf), [0, 2, 3, 4])

        rst = anker_uvc.pack_restore_payload(60)
        self.assertEqual(len(rst), 60)
        self.assertEqual(rst[0], 1)
        self.assertEqual(rst[1], 1)
        self.assertEqual(sum(rst[2:]), 0)

    def test_format_v4l2_value_and_menu_fallback(self):
        self.assertEqual(anker_uvc.format_v4l2_value(anker_uvc.V4L2_CID_PAN_ABSOLUTE, -36000), "-10°")
        self.assertEqual(anker_uvc.format_v4l2_value(anker_uvc.V4L2_CID_TILT_ABSOLUTE, 7200), "2°")
        self.assertEqual(anker_uvc.format_v4l2_value(anker_uvc.V4L2_CID_EXPOSURE_ABSOLUTE, 166), "16.6 ms")
        self.assertEqual(anker_uvc.format_v4l2_value(anker_uvc.V4L2_CID_ZOOM_ABSOLUTE, 250), "2.50×")
        self.assertEqual(anker_uvc.format_v4l2_value(anker_uvc.V4L2_CID_WHITE_BALANCE_TEMPERATURE, 4600), "4600 K")
        self.assertEqual(anker_uvc.format_v4l2_value(anker_uvc.V4L2_CID_BRIGHTNESS, 128), "128")

        self.assertEqual(anker_uvc.v4l2_menu_fallback_name(anker_uvc.V4L2_CID_EXPOSURE_AUTO, 0), "Automático")
        self.assertEqual(anker_uvc.v4l2_menu_fallback_name(anker_uvc.V4L2_CID_POWER_LINE_FREQUENCY, 2), "2")

    def test_fourcc_and_video_mode_label(self):
        pf = anker_uvc.str_to_fourcc("MJPG")
        self.assertEqual(anker_uvc.fourcc_to_str(pf), "MJPG")
        with self.assertRaises(ValueError):
            anker_uvc.str_to_fourcc("BAD")

        self.assertEqual(
            anker_uvc.format_video_mode_label(anker_uvc.VideoMode(2560, 1440, "MJPG", 30)),
            "2560×1440 (2K) · MJPG · 30 fps",
        )
        self.assertEqual(
            anker_uvc.format_video_mode_label(anker_uvc.VideoMode(1920, 1080, "H264", 60)),
            "1920×1080 (Full HD) · H264 · 60 fps",
        )
        self.assertEqual(
            anker_uvc.format_video_mode_label(anker_uvc.VideoMode(640, 480, "YUYV", 0)),
            "640×480 · YUYV",
        )

    def test_filter_primary_video_modes_keeps_3_mjpg_and_2_60fps_h264(self):
        all_modes = [
            anker_uvc.VideoMode(2560, 1440, "MJPG", 30),
            anker_uvc.VideoMode(1920, 1080, "MJPG", 30),
            anker_uvc.VideoMode(1280, 720, "MJPG", 30),
            anker_uvc.VideoMode(640, 480, "MJPG", 30),
            anker_uvc.VideoMode(640, 360, "MJPG", 30),
            anker_uvc.VideoMode(320, 240, "MJPG", 30),
            anker_uvc.VideoMode(640, 480, "YUYV", 30),
            anker_uvc.VideoMode(640, 360, "YUYV", 30),
            anker_uvc.VideoMode(320, 240, "YUYV", 30),
            anker_uvc.VideoMode(2560, 1440, "H264", 30),
            anker_uvc.VideoMode(1920, 1080, "H264", 60),
            anker_uvc.VideoMode(1280, 720, "H264", 60),
            anker_uvc.VideoMode(640, 480, "H264", 60),
            anker_uvc.VideoMode(640, 360, "H264", 60),
            anker_uvc.VideoMode(320, 240, "H264", 60),
        ]
        filtered = anker_uvc.filter_primary_video_modes(all_modes)
        self.assertEqual(
            filtered,
            [
                anker_uvc.VideoMode(2560, 1440, "MJPG", 30),
                anker_uvc.VideoMode(1920, 1080, "H264", 60),
                anker_uvc.VideoMode(1920, 1080, "MJPG", 30),
                anker_uvc.VideoMode(1280, 720, "H264", 60),
                anker_uvc.VideoMode(1280, 720, "MJPG", 30),
            ],
        )

        # Fallback quando nenhum modo passa o filtro
        only_sd = [anker_uvc.VideoMode(640, 480, "YUYV", 30)]
        self.assertEqual(anker_uvc.filter_primary_video_modes(only_sd), only_sd)


class WebcamStatePersistenceTest(unittest.TestCase):
    def test_load_and_save_webcam_state(self):
        isolate_state(self)
        default_st = anker_uvc.load_webcam_state()
        self.assertEqual((default_st.fov, default_st.mic_pickup, default_st.hdr), (78, 0, None))

        st = anker_uvc.WebcamState(
            fov=65,
            mic_pickup=90,
            horizontal_flip=True,
            hdr=False,
            device_path="/dev/video0",
        )
        anker_uvc.save_webcam_state(st)
        loaded = anker_uvc.load_webcam_state()
        self.assertEqual(loaded, st)


class FakeC200IoctlBackend:
    """Simula um descritor `/dev/video0` para `UVCIOC_CTRL_QUERY` e controlos V4L2."""

    def __init__(self) -> None:
        self.xu_buffers: dict[int, bytearray] = {
            anker_uvc.SEL_FRAME: bytearray(60),
            anker_uvc.SEL_FLIP: bytearray(60),
            anker_uvc.SEL_HDR: bytearray([1] + [0] * 59),
            anker_uvc.SEL_RESTORE: bytearray(60),
        }
        self.xu_buffers[anker_uvc.SEL_FRAME][2] = 78
        self.xu_buffers[anker_uvc.SEL_FRAME][5] = 0
        self.v4l2_defs = [
            {
                "id": anker_uvc.V4L2_CID_BRIGHTNESS,
                "type": anker_uvc.V4L2_CTRL_TYPE_INTEGER,
                "name": b"Brightness",
                "min": 0,
                "max": 255,
                "step": 1,
                "default": 128,
                "flags": 0,
                "value": 120,
            },
            {
                "id": anker_uvc.V4L2_CID_EXPOSURE_AUTO,
                "type": anker_uvc.V4L2_CTRL_TYPE_MENU,
                "name": b"Auto Exposure",
                "min": 1,
                "max": 1,
                "step": 1,
                "default": 1,
                "flags": 0,
                "value": 0,
                "menu": {1: b"Manual Mode"},
            },
            {
                "id": anker_uvc.V4L2_CID_EXPOSURE_ABSOLUTE,
                "type": anker_uvc.V4L2_CTRL_TYPE_INTEGER,
                "name": b"Exposure Time, Absolute",
                "min": 1,
                "max": 5000,
                "step": 1,
                "default": 156,
                "flags": anker_uvc.V4L2_CTRL_FLAG_INACTIVE,
                "value": 156,
            },
        ]
        self.ioctl_calls: list[tuple[int, int]] = []
        self.busy_on_s_fmt = False
        self.fmt_defs = [
            (
                "MJPG",
                b"Motion-JPEG",
                [
                    (2560, 1440, [30]),
                    (1920, 1080, [30]),
                    (1280, 720, [30]),
                ],
            ),
            (
                "H264",
                b"H.264",
                [
                    (1920, 1080, [60]),
                ],
            ),
        ]
        self.current_fmt = (1280, 720, anker_uvc.str_to_fourcc("MJPG"), 30)

    def ioctl(self, fd: int, request: int, arg) -> int:
        if request == anker_uvc.UVCIOC_CTRL_QUERY:
            sel = int(arg.selector)
            qry = int(arg.query)
            self.ioctl_calls.append((request, sel))
            if sel not in self.xu_buffers:
                raise OSError(errno.EINVAL, "selector inválido")
            buf = self.xu_buffers[sel]
            raw_ptr = (ctypes.c_uint8 * arg.size).from_address(arg.data)
            if qry == anker_uvc.UVC_GET_LEN:
                raw_ptr[0] = len(buf) & 0xFF
                raw_ptr[1] = (len(buf) >> 8) & 0xFF
            elif qry == anker_uvc.UVC_GET_CUR:
                for i in range(arg.size):
                    raw_ptr[i] = buf[i]
            elif qry == anker_uvc.UVC_SET_CUR:
                for i in range(arg.size):
                    buf[i] = raw_ptr[i]
                # A C200 real devolve sempre 1 na leitura de HDR
                if sel == anker_uvc.SEL_HDR:
                    self._last_hdr_written = bool(raw_ptr[0])
                    buf[0] = 1
            return 0

        if request == anker_uvc.VIDIOC_QUERYCTRL:
            self.ioctl_calls.append((request, int(arg.id)))
            want_next = bool(arg.id & anker_uvc.V4L2_CTRL_FLAG_NEXT_CTRL)
            base_id = arg.id & ~anker_uvc.V4L2_CTRL_FLAG_NEXT_CTRL
            if want_next:
                candidates = [d for d in self.v4l2_defs if d["id"] > base_id]
                if not candidates:
                    raise OSError(errno.EINVAL, "fim dos controlos")
                d = candidates[0]
            else:
                matches = [d for d in self.v4l2_defs if d["id"] == base_id]
                if not matches:
                    raise OSError(errno.EINVAL, "controlo inexistente")
                d = matches[0]
            arg.id = d["id"]
            arg.type = d["type"]
            arg.name = d["name"]
            arg.minimum = d["min"]
            arg.maximum = d["max"]
            arg.step = d["step"]
            arg.default_value = d["default"]
            arg.flags = d["flags"]
            return 0

        if request == anker_uvc.VIDIOC_QUERYMENU:
            self.ioctl_calls.append((request, int(arg.id)))
            for d in self.v4l2_defs:
                if d["id"] == arg.id:
                    menu = d.get("menu", {})
                    if arg.index in menu:
                        arg.name = menu[arg.index]
                        return 0
            raise OSError(errno.EINVAL, "entrada de menu inexistente")

        if request == anker_uvc.VIDIOC_G_CTRL:
            self.ioctl_calls.append((request, int(arg.id)))
            for d in self.v4l2_defs:
                if d["id"] == arg.id:
                    arg.value = d["value"]
                    return 0
            raise OSError(errno.EINVAL, "controlo inexistente")

        if request == anker_uvc.VIDIOC_S_CTRL:
            self.ioctl_calls.append((request, int(arg.id)))
            for d in self.v4l2_defs:
                if d["id"] == arg.id:
                    d["value"] = int(arg.value)
                    if d["id"] == anker_uvc.V4L2_CID_EXPOSURE_AUTO and arg.value == 1:
                        for other in self.v4l2_defs:
                            if other["id"] == anker_uvc.V4L2_CID_EXPOSURE_ABSOLUTE:
                                other["flags"] = 0
                    return 0
            raise OSError(errno.EINVAL, "controlo inexistente")

        if request == anker_uvc.VIDIOC_ENUM_FMT:
            if arg.index >= len(self.fmt_defs):
                raise OSError(errno.EINVAL, "fim dos formatos")
            code, desc, _sizes = self.fmt_defs[arg.index]
            arg.description = desc
            arg.pixelformat = anker_uvc.str_to_fourcc(code)
            return 0

        if request == anker_uvc.VIDIOC_ENUM_FRAMESIZES:
            pf_str = anker_uvc.fourcc_to_str(arg.pixel_format)
            for code, _desc, sizes in self.fmt_defs:
                if code == pf_str:
                    if arg.index >= len(sizes):
                        raise OSError(errno.EINVAL, "fim dos tamanhos")
                    arg.type = anker_uvc.V4L2_FRMSIZE_TYPE_DISCRETE
                    arg.discrete.width, arg.discrete.height, _ = sizes[arg.index]
                    return 0
            raise OSError(errno.EINVAL, "formato desconhecido")

        if request == anker_uvc.VIDIOC_ENUM_FRAMEINTERVALS:
            pf_str = anker_uvc.fourcc_to_str(arg.pixel_format)
            for code, _desc, sizes in self.fmt_defs:
                if code == pf_str:
                    for w, h, fps_list in sizes:
                        if w == arg.width and h == arg.height:
                            if arg.index >= len(fps_list):
                                raise OSError(errno.EINVAL, "fim dos intervalos")
                            arg.type = anker_uvc.V4L2_FRMIVAL_TYPE_DISCRETE
                            arg.discrete.numerator = 1
                            arg.discrete.denominator = fps_list[arg.index]
                            return 0
            raise OSError(errno.EINVAL, "intervalo desconhecido")

        if request == anker_uvc.VIDIOC_G_FMT:
            w, h, pf, _fps = self.current_fmt
            arg.pix.width = w
            arg.pix.height = h
            arg.pix.pixelformat = pf
            return 0

        if request == anker_uvc.VIDIOC_S_FMT:
            if self.busy_on_s_fmt:
                raise OSError(errno.EBUSY, "dispositivo ocupado")
            _w, _h, _pf, fps = self.current_fmt
            self.current_fmt = (int(arg.pix.width), int(arg.pix.height), int(arg.pix.pixelformat), fps)
            return 0

        if request == anker_uvc.VIDIOC_G_PARM:
            arg.capture.timeperframe.numerator = 1
            arg.capture.timeperframe.denominator = self.current_fmt[3]
            return 0

        if request == anker_uvc.VIDIOC_S_PARM:
            w, h, pf, _fps = self.current_fmt
            fps = int(arg.capture.timeperframe.denominator // max(arg.capture.timeperframe.numerator, 1))
            self.current_fmt = (w, h, pf, fps)
            return 0

        raise OSError(errno.ENOTTY, "ioctl desconhecido")


class AnkerDeviceAndDiscoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        isolate_state(self)
        self.backend = FakeC200IoctlBackend()

    def test_device_operations_open_and_close_fd_per_call(self):
        opened: list[int] = []
        closed: list[int] = []
        real_open = os.open
        real_close = os.close

        def fake_open(path: str, *args) -> int:
            if path != "/dev/video0":
                return real_open(path, *args)
            opened.append(1)
            return 42

        def fake_close(fd: int) -> None:
            if fd != 42:
                real_close(fd)
                return
            closed.append(1)

        with (
            mock.patch.object(anker_uvc, "find_anker_c200_device", return_value="/dev/video0"),
            mock.patch.object(anker_uvc.os.path, "exists", return_value=True),
            mock.patch.object(anker_uvc.os, "open", side_effect=fake_open),
            mock.patch.object(anker_uvc.os, "close", side_effect=fake_close),
            mock.patch.object(anker_uvc.fcntl, "ioctl", side_effect=self.backend.ioctl),
        ):
            dev = anker_uvc.AnkerC200Device()
            snap = dev.read_all()
            self.assertEqual(snap["fov"], 78)
            self.assertEqual(snap["mic_pickup"], 0)
            self.assertFalse(snap["horizontal_flip"])
            self.assertEqual(len(snap["v4l2_controls"]), 3)  # type: ignore[arg-type]
            self.assertEqual(
                snap["current_video_mode"],
                anker_uvc.VideoMode(1280, 720, "MJPG", 30),
            )
            self.assertEqual(len(snap["video_modes"]), 4)  # type: ignore[arg-type]

            dev.set_fov(65)
            dev.set_mic_pickup(90)
            dev.set_horizontal_flip(True)
            dev.set_hdr(False)
            self.assertFalse(self.backend._last_hdr_written)

            # read_vendor() não pode executar nenhum ioctl V4L2
            self.backend.ioctl_calls.clear()
            vendor = dev.read_vendor()
            self.assertEqual((vendor["fov"], vendor["mic_pickup"], vendor["horizontal_flip"]), (65, 90, True))
            self.assertTrue(all(req == anker_uvc.UVCIOC_CTRL_QUERY for req, _ in self.backend.ioctl_calls))

            dev.set_v4l2_control(anker_uvc.V4L2_CID_BRIGHTNESS, 200)
            dev.set_v4l2_control(anker_uvc.V4L2_CID_EXPOSURE_AUTO, 1)

            # refresh_v4l2_controls() não repete VIDIOC_QUERYMENU
            self.backend.ioctl_calls.clear()
            refreshed = dev.refresh_v4l2_controls(snap["v4l2_controls"])  # type: ignore[arg-type]
            self.assertEqual(refreshed[0].value, 200)
            self.assertEqual(refreshed[2].flags, 0)
            self.assertFalse(any(req == anker_uvc.VIDIOC_QUERYMENU for req, _ in self.backend.ioctl_calls))

            # set_video_mode() sucesso e EBUSY
            new_mode = anker_uvc.VideoMode(2560, 1440, "MJPG", 30)
            self.assertEqual(dev.set_video_mode(new_mode), new_mode)
            self.backend.busy_on_s_fmt = True
            with self.assertRaises(OSError) as ctx:
                dev.set_video_mode(anker_uvc.VideoMode(1920, 1080, "H264", 60))
            self.assertEqual(ctx.exception.errno, errno.EBUSY)
            self.assertTrue(dev.connected)
            self.backend.busy_on_s_fmt = False

            dev.apply_quick_profile(95, 0, True, False)
            snap3 = dev.read_all()
            self.assertEqual((snap3["fov"], snap3["mic_pickup"], snap3["horizontal_flip"]), (95, 0, False))
            self.assertEqual(snap3["v4l2_controls"][0].value, 200)  # type: ignore[index]

            dev.factory_reset()
            self.assertFalse(dev.connected)
            self.assertEqual(self.backend.xu_buffers[anker_uvc.SEL_RESTORE][:2], bytearray([1, 1]))
            self.assertEqual(len(opened), len(closed))

    def test_find_anker_c200_device_skips_metadata_node(self):
        # Simula /dev/video0 (metadados que rejeita XU) e /dev/video2 (captura válida)
        def fake_open(path: str, flags: int) -> int:
            return 10 if path == "/dev/video0" else 20

        def fake_ioctl(fd: int, req: int, arg) -> int:
            if fd == 10:
                raise OSError(errno.ENOTTY, "metadata node")
            return self.backend.ioctl(fd, req, arg)

        with (
            mock.patch.object(anker_uvc, "find_anker_c200_nodes", return_value=["/dev/video0", "/dev/video2"]),
            mock.patch.object(anker_uvc.os, "open", side_effect=fake_open),
            mock.patch.object(anker_uvc.os, "close"),
            mock.patch.object(anker_uvc.fcntl, "ioctl", side_effect=fake_ioctl),
        ):
            self.assertEqual(anker_uvc.find_anker_c200_device(), "/dev/video2")


if __name__ == "__main__":
    unittest.main()
