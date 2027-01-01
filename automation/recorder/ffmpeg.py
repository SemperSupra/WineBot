import logging
import os
import subprocess
from typing import Any

from api.utils.config import config

logger = logging.getLogger(__name__)


class FFMpegRecorder:
    def __init__(self, display: str, resolution: str, fps: int, output_file: str):
        self.display = display
        self.resolution = resolution
        self.fps = fps
        self.output_file = output_file
        self.process: subprocess.Popen | None = None

    def start(self, metadata: dict[Any, Any] | None = None):
        cmd = [
            "ffmpeg",
            "-y",
            "-nostats",
            "-loglevel",
            "error",
            "-f",
            "x11grab",
            "-draw_mouse",
            "1",
            "-r",
            str(self.fps),
            "-s",
            self.resolution,
            "-i",
            self.display,
            "-c:v",
            "libx264",
            "-preset",
            config.RECORDER_PRESET,
            "-crf",
            str(config.RECORDER_CRF),
            "-pix_fmt",
            config.RECORDER_PIX_FMT,
        ]

        if metadata:
            for key, value in metadata.items():
                if value:
                    cmd.extend(["-metadata", f"{key}={value}"])

        # Static desktops can fill the default output buffer more slowly than
        # the recording heartbeat. Commit short Matroska clusters as they close.
        if self.output_file.lower().endswith(".mkv"):
            cmd.extend(["-cluster_time_limit", "1000", "-flush_packets", "1"])
        cmd.append(self.output_file)

        logger.info(f"Starting ffmpeg: {' '.join(cmd)}")

        self.process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            # No reader drains this long-running process. Never block capture on stderr.
            stderr=subprocess.DEVNULL,
        )

    def stop(self):
        if not self.process:
            return

        logger.info("Stopping ffmpeg...")
        try:
            self.process.terminate()
        except ProcessLookupError:
            self.process = None
            return

        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            logger.warning("ffmpeg didn't stop, killing...")
            self.process.kill()
            self.process.wait()

        self.process = None

    def mux_subtitles(
        self, ass_file: str, vtt_file: str, metadata: dict[Any, Any] | None = None,
        chapters_file: str | None = None,
    ) -> bool:
        """Embeds external subtitle and chapter files into the MKV container."""
        if not os.path.exists(self.output_file):
            logger.error(f"Cannot mux: {self.output_file} not found.")
            return False

        temp_output = self.output_file + ".muxed.mkv"

        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            self.output_file,
            "-i",
            ass_file,
            "-i",
            vtt_file,
        ]

        if chapters_file and os.path.exists(chapters_file):
            cmd.extend(["-f", "ffmetadata", "-i", chapters_file])
            # Map: 0=video, 1=ASS, 2=VTT, 3=chapters (not a stream, handled below)
            cmd.extend(["-map", "0:v", "-map", "1:s", "-map", "2:s"])
            cmd.extend(["-map_metadata", "3"])
            cmd.extend(["-map_chapters", "3"])
        else:
            cmd.extend(["-map", "0:v", "-map", "1:s", "-map", "2:s"])

        cmd.extend([
            "-c", "copy",
            "-metadata:s:s:0", "title=Overlays (ASS)",
            "-metadata:s:s:1", "title=Events (VTT)",
            "-disposition:s:0", "default",
        ])

        if metadata:
            for key, value in metadata.items():
                if value:
                    cmd.extend(["-metadata", f"{key}={value}"])

        cmd.append(temp_output)

        logger.info(f"Muxing subtitles and metadata: {' '.join(cmd)}")
        try:
            subprocess.run(
                cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
            os.replace(temp_output, self.output_file)
            logger.info("Subtitles successfully embedded in MKV.")
            return True
        except subprocess.CalledProcessError as e:
            err = e.stderr.decode()
            logger.error(f"Failed to mux subtitles: {err}")
            if os.path.exists(temp_output):
                os.remove(temp_output)
            return False
