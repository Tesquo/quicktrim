# QuickTrim

A china bot 1-shot cus I couldn't be bothered to redownload plugins for virtualdub.

A small video trimmer for Windows, built on FFmpeg and PyAV.
Open a video, scrub to a frame, mark **In** and **Out**, and save a trimmed
clip without fighting VirtualDub's AVI-only input.

## Features

- Open MP4, MOV, MKV, AVI, WebM, TS, and other FFmpeg-supported formats
- Frame stepping, a scrub slider, and a clickable in/out range bar
- Drag and drop a video file onto the window
- **Re-encode** for frame-accurate cuts and smaller files (H.264 or H.265)
- **Fast copy** for instant, lossless, keyframe-aligned cuts
- MP4 and MKV output with quality presets and a live size estimate
- Persistent PyAV preview decoder for responsive scrubbing
- Simple command-line interface for batch or scripted trims

## Requirements

- Windows 10/11 (tested there; macOS/Linux may work but are not the primary target)
- Python 3.10 or newer, including tkinter
- **ffmpeg** available on `PATH`, or selected in the app
- Python packages installed by the setup script:
  `av`, `numpy`, `pillow`, `tkinterdnd2`

FFmpeg is used for probing and encoding. PyAV provides the in-process decoder
for the live preview, so previewing still works even if ffmpeg is not on PATH.

## Install

1. Install [Python](https://www.python.org/downloads/) and enable
   **Add Python to PATH**.
2. Install ffmpeg using one of these:
   - `winget install Gyan.FFmpeg`
   - `choco install ffmpeg`
   - Download a build from <https://ffmpeg.org/download.html> and add its
     `bin` folder to `PATH`.
3. Download or clone this repository.
4. Run **`setup.cmd`**. It creates a local `.venv` and installs the Python
   dependencies.
5. Run **`QuickTrim.cmd`**.

If `ffmpeg` is not on `PATH`, start QuickTrim and use
**File → Locate ffmpeg...** to pick `ffmpeg.exe`. The chosen path is saved in
`%APPDATA%\QuickTrim\settings.json`. You can also set the `FFMPEG` environment
variable to the full path.

### Manual setup

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe quicktrim.py
```

## Using QuickTrim

1. **Browse...** or drag a video onto the window.
2. Scrub with the slider, click the blue range bar, or step frame by frame.
3. Set the in/out points, either with the buttons or by typing timecodes.
4. Choose a mode, format, and quality.
5. Pick the output file and press **Trim**.

### Keyboard shortcuts

| Key | Action |
| --- | --- |
| Left / Right | Previous / next frame |
| Shift + Left / Right | Back / forward 1 second |
| Home / End | Jump to start / end |
| I / O | Set in / out at the current frame |
| Ctrl + O | Open a video |
| Ctrl + Enter | Start trimming |

Arrow keys are ignored while typing in a timecode field.

## Output formats

| Format | Codec | Notes |
| --- | --- | --- |
| MP4 | H.264 + AAC | Most compatible |
| MP4 | H.265 + AAC | Smaller files; less compatible with old players |
| MKV | H.264 or H.265 | Flexible container |

Quality presets are **High**, **Balanced**, **Small**, and **Custom**.
Choosing a preset sets the CRF; moving the CRF slider switches to **Custom**.
Lower CRF means better quality and a larger file.

The **Estimate** readout is a fast heuristic based on resolution, frame rate,
CRF, preset, and audio bitrate. Actual size depends on the content, so treat it
as a comparison tool rather than a guarantee.

## Command line

```bat
quicktrim-cli.cmd input.mp4 -s 00:00:10 -e 00:00:25 -o out.mp4
quicktrim-cli.cmd input.mp4 -s 10 -e 25 --copy
quicktrim-cli.cmd input.mp4 -s 00:00:10 -e 00:02:00 --format mp4-h265 --max-width 1280
```

Options:

- `--copy` - stream copy (keyframe-accurate)
- `--format mp4-h264|mp4-h265|mkv-h264|mkv-h265`
- `--crf N` - default depends on the format
- `--preset ultrafast..slower`
- `--max-width N`
- `--audio-bitrate 96k..256k`

You can also run the script directly:

```bat
.venv\Scripts\python.exe quicktrim.py input.mp4 -s 0:10 -e 0:25
```

The CLI needs ffmpeg to be found the same way as the GUI.

## Preview performance

Preview frames are decoded in-process with PyAV instead of launching ffmpeg for
every frame. A persistent decoder and a short frame cache keep scrubbing
responsive: sequential frame steps are typically a few milliseconds, and
seeking to a new position is usually well under 50 ms.

If PyAV is unavailable, QuickTrim falls back to a single-frame ffmpeg path. It
still works, but is much slower.

## Notes and limitations

- **Fast copy** cannot create keyframes. If a cut is not where you want it,
  switch to **Re-encode**.
- **Re-encode** converts audio to AAC. H.265 in MP4 is tagged `hvc1` for player
  compatibility.
- H.265 is smaller but may not play on older hardware or software.
- Rotated phone videos are auto-rotated during re-encode, and the preview uses
  the same rotation metadata.
- The first preview after opening a file may take a moment while the decoder
  warms up.
- If double-clicking a `.cmd` file does nothing on your machine, run it from a
  terminal or create a shortcut to
  `.venv\Scripts\pythonw.exe` with `quicktrim.py` as the argument.

## License

MIT. See [LICENSE](LICENSE).
