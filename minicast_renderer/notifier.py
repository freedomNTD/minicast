# Finds the title and artwork for an audio track and shows the slide-in card.
import logging
import os
import subprocess
import sys
import tempfile
import threading
import urllib.request

logger = logging.getLogger("Notifier")
MAX_ART = 10 * 1024 * 1024


def _is_http(url):
    return bool(url) and url.lower().startswith(('http://', 'https://'))


class NowPlayingNotifier:
    def __init__(self, mpv_path, env=None):
        self.mpv_path = mpv_path
        self.env = env
        self.lock = threading.Lock()
        self.generation = 0
        self.proc = None
        self.art_path = os.path.join(tempfile.gettempdir(),
                                     'minicast_art_{}'.format(os.getpid()))

    def show(self, title, url, art_url=None):
        with self.lock:
            self.generation += 1
            generation = self.generation
        threading.Thread(target=self._show, daemon=True,
                         args=(generation, title, url, art_url)).start()

    def close(self):
        with self.lock:
            self.generation += 1
            self._kill()

    def _kill(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        self.proc = None

    def _show(self, generation, title, url, art_url):
        base = '{}_{}'.format(self.art_path, generation)
        art = self._download(art_url, base) or self._embedded(url, base + '.png')
        with self.lock:
            if generation != self.generation:
                return  # a newer track (or stop) got there first
            self._kill()
            if getattr(sys, 'frozen', False):
                cmd = [sys.executable, '--toast']
            else:
                script = os.path.join(os.path.dirname(os.path.dirname(
                    os.path.abspath(__file__))), 'minicast_toast.py')
                cmd = [sys.executable, script]
            try:
                self.proc = subprocess.Popen(cmd + [title, art or ''])
            except OSError as e:
                logger.error("cannot show notification: %s", e)
                return
            proc = self.proc
        proc.wait()
        if art:
            try:
                os.remove(art)
            except OSError:
                pass

    def _download(self, art_url, path):
        """Artwork advertised by the casting app (upnp:albumArtURI)."""
        if not _is_http(art_url):
            return None
        try:
            with urllib.request.urlopen(art_url, timeout=4) as res:
                data = res.read(MAX_ART + 1)
            if not data or len(data) > MAX_ART:
                return None
            with open(path, 'wb') as f:
                f.write(data)
            return path
        except Exception as e:
            logger.info("album art download failed: %s", e)
            return None

    def _embedded(self, url, path):
        """Cover embedded in the audio file, saved with a windowless mpv."""
        if not _is_http(url):
            return None
        try:
            subprocess.run(
                [self.mpv_path, '--no-config', '--no-terminal', '--no-audio',
                 '--audio-display=embedded-first', '--frames=1', '--ovc=png',
                 '--of=image2', '--ofopts=update=1', '--o=' + path, '--', url],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10, env=self.env,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except Exception as e:
            logger.info("embedded art extraction failed: %s", e)
        return path if os.path.isfile(path) and os.path.getsize(path) else None
