# YouTube Tool

A standalone local YouTube downloader tool for content you own or are authorized to download.

## Features

- Download a single YouTube video as MP4 or MP3
- Pick MP4 quality caps from best down to 360p
- Fetch metadata for a single video
- List videos from a YouTube channel or playlist
- Queue multiple downloads as MP4 or MP3 with progress, retry, cancel, import, and export
- Browse and delete local downloads
- Export completed MP4 downloads as a `.tar.gz` bundle

## Requirements

- Python 3.9+
- `yt-dlp` available in `PATH`
- `ffmpeg` available in `PATH` for MP3 extraction and MP4 merging

macOS install example:

```bash
brew install yt-dlp ffmpeg
```

## Run

```bash
./run.sh
```

Then open:

```text
http://localhost:8000
```

You can change the host or port:

```bash
YOUTUBE_TOOL_HOST=localhost YOUTUBE_TOOL_PORT=8010 ./run.sh
```

Downloads are saved to `./downloads`; queue bundles are saved to `./bundles`.
