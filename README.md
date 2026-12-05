<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-dark.png">
    <img src="docs/hero-light.png" alt="PhoneCam — the control panel for using an Android phone camera as a Linux webcam" width="100%">
  </picture>
</p>

**English** · [Русский](README.ru.md)

Built with [Claude Code](https://claude.com/claude-code) — Anthropic's AI coding agent is my pair programmer on this project.

# PhoneCam

Use your Android phone's camera as a webcam on Linux, with a proper control panel. PhoneCam drives
`scrcpy --video-source=camera` into a `v4l2loopback` device, so Discord, OBS, browsers and anything else that reads
a webcam see the phone as a regular camera.

The interface is in Russian for now.

## What it does

- pick the phone (USB or Wi‑Fi) and the virtual camera to stream into
- lens, resolution, FPS, high-speed 120/240 fps, zoom (below 1× = ultra-wide), flashlight
- rotation, mirroring, bitrate, codec, a buffer against stutter over Wi‑Fi
- optional scrcpy preview window
- change settings live: PhoneCam restarts scrcpy for you (the picture freezes for ~2 s)
- reconnects by itself when the phone drops off Wi‑Fi
- presets (the star in the header bar)
- clear errors: if another program (OBS and the like) holds the virtual camera, it tells you which one
- picks the codec automatically from what the phone can encode and what your PC can decode (Fedora's
  `ffmpeg-free` has only OpenH264, limited to H.264 level 5.2, so big resolutions switch to VP9)

## Requirements

- `scrcpy` 2.2+ and `adb`, `ffmpeg`
- the `v4l2loopback` kernel module
- Python 3 with GTK 4 and libadwaita 1.6+ (PyGObject); already there on Fedora 41+ Workstation
- a phone with Android 12+ and USB or wireless debugging enabled

Load the virtual camera (PhoneCam shows this command too when it finds none):

```
sudo modprobe v4l2loopback devices=1 video_nr=10 card_label="Phone Cam" exclusive_caps=1
```

To load it at every boot, put `v4l2loopback` into `/etc/modules-load.d/v4l2loopback.conf` and
`options v4l2loopback devices=1 video_nr=10 card_label="Phone Cam" exclusive_caps=1` into
`/etc/modprobe.d/v4l2loopback.conf`.

## Install

```
git clone https://github.com/konzumik/phonecam
cd phonecam
./install.sh
```

That copies the script to `~/.local/bin/phonecam` and adds **PhoneCam** to your app launcher. Or just run
`./phonecam.py` from the clone. Settings, presets and the camera cache live in `~/.config/phonecam/`.

## Troubleshooting

- **"Virtual camera is busy"**: a program (usually OBS) opened it before there was a stream. Turn that source off,
  start PhoneCam, turn the source back on.
- **The camera doesn't show up in Discord or the browser**: with `exclusive_caps=1` the device only looks like a
  camera while something writes into it, and Discord/Chromium cache the list. Start PhoneCam first, then reload
  the app (Ctrl+R).
- **Some video chat sites refuse the camera**: they block cameras by name ("Virtual", "OBS", "DroidCam"…).
  A neutral `card_label` like `Phone Cam` gets through.
- **The phone isn't found over Wi‑Fi**: wireless debugging over mDNS is flaky. `adb connect IP:PORT` (both are
  shown in Wireless debugging) or a cable is more reliable.

## License

MIT © konzumik
