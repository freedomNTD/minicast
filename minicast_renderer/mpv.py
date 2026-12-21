# MiniCast - a lightweight DLNA media renderer.
#
# MPV Renderer and gui Setting
#

import os
import sys
import json
import time
import socket
import random
import subprocess
import logging
import threading
import cherrypy
import gettext
from enum import Enum

from minicast.utils import Setting
from minicast.renderer import Renderer, RendererSetting
from minicast.gui import App, MenuItem
from minicast_renderer.notifier import NowPlayingNotifier

if os.name == 'nt':
    import _winapi
    from multiprocessing.connection import PipeConnection

logger = logging.getLogger("MPVRenderer")
logger.setLevel(logging.INFO)


TRACKS_REQUEST = 1001


class ObserveProperty(Enum):
    volume = 1
    time_pos = 2
    pause = 3
    mute = 4
    duration = 5
    track_list = 6
    speed = 7
    sub = 8


class MPVRenderer(Renderer):
    """
      When the DLNA client accesses, MPVRenderer will returns the state value
    corresponding to "out" section in the action specified in the service XML
    file by default.
      When some "service_action" methods are implemented
    (such as "RenderingControl_SetVolume"), the DLNA client's access will be
    automatically directed to these methods
    """

    def __init__(self, lang=gettext.gettext, path="mpv"):
        super(MPVRenderer, self).__init__(lang)
        global _
        _ = lang
        mpv_rand = random.randint(0, 9999)
        if os.name == 'nt':
            # Windows 命名管道必须是 \\.\pipe\<name> 这种绝对路径，
            # 不能用 get_base_path / os.path.join 拼接 —— 那会把开头的
            # "\\" 当成驱动器相对路径，破坏成 "C:\.\pipe\..."，导致 mpv
            # 创建不出管道、IPC 永远连不上，表现为投屏后播放器无反应。
            self.mpv_sock = r"\\.\pipe\minicast_mpvsocket{}".format(mpv_rand)
        else:
            self.mpv_sock = '/tmp/minicast_mpvsocket{}'.format(mpv_rand)
        self.path = path
        self.proc = None
        self.title = Setting.get_friendly_name()
        self.mpv_thread = None
        self.ipc_thread = None
        self.ipc_sock = None
        self.pause = False  # changed with pause action
        self.playing = False  # changed with start and stop
        self.ipc_running = False
        self.ipc_once_connected = False
        # As long as IPC has been connected, the ipc_once_connected is True
        # When the ipc_once_connected is True, it shows that there is no error
        # in the starting parameters of MPV, and there is no need to wait for
        # one second to restart MPV.
        self.command_lock = threading.Lock()
        self.notifier = NowPlayingNotifier(path, Setting.get_system_env())
        self._metadata = {}  # uri -> info sent by the casting app
        self._announce_pending = False
        self.renderer_setting = MPVRendererSetting()
        # Back-reference so the setting's menu callbacks can reach the live
        # player (e.g. changing playback speed sends an mpv command without
        # needing to reload the whole renderer).
        self.renderer_setting.renderer = self
        # Progress throttling for the menu progress line (app.py subscribes to
        # 'mpv_update_progress'). We only publish at most once per ~1.2s so the
        # tray menu is not rebuilt every fraction of a second.
        self._last_progress_ts = 0.0
        self._progress_position = '00:00:00'
        self._progress_duration = '00:00:00'
        self._progress_playing = False

    def set_media_metadata(self, data):
        """ data : {'uri', 'title', 'art'} """
        self._metadata.pop(data['uri'], None)
        self._metadata[data['uri']] = data
        while len(self._metadata) > 20:
            self._metadata.pop(next(iter(self._metadata)))

    def _announce_if_audio(self, tracks):
        """Show the card when the file has no real video (cover art only)."""
        has_audio = any(t.get('type') == 'audio' for t in tracks)
        has_video = any(t.get('type') == 'video'
                        and not (t.get('albumart') or t.get('image'))
                        for t in tracks)
        if not has_audio or has_video:
            return
        uri = self.protocol.get_state_url()
        info = self._metadata.get(uri, {})
        title = info.get('title') or next(
            (t for t in [self.protocol.get_state_title()]
             if t and t != Setting.get_friendly_name()), None) \
            or uri.split('?')[0].rstrip('/').split('/')[-1] or 'Unknown track'
        self.notifier.show(title, uri, info.get('art'))

    def set_media_stop(self):
        self.send_command(['stop'])

    def set_media_pause(self):
        self.send_command(['set_property', 'pause', True])
        self.set_media_text('Pause')

    def set_media_resume(self):
        self.send_command(['set_property', 'pause', False])
        self.set_media_text('Resume')

    def set_media_volume(self, data):
        """ data : int, range from 0 to 100
        """
        self.send_command(['set_property', 'volume', data])
        self.set_media_text(f'Volume: {data}')

    def set_media_mute(self, data):
        """ data : bool
        """
        self.send_command(['set_property', 'mute', "yes" if data else "no"])
        self.set_media_text(f'Mute: {data}')

    def set_media_url(self, url, start="0"):
        """ data : string
        """
        # mpv 0.41 及以后不再支持 loadfile 的第四个 options 参数
        # （传入 "start=0,fullscreen=yes" 之类会被拒绝为 invalid parameter，
        # 导致投屏后 mpv 毫无反应）。改为先 loadfile，再用独立命令设置选项。
        self.send_command(['loadfile', url, 'replace'])
        if start and start != "0":
            self.send_command(['set_property', 'start', start])
        player_size = Setting.get(SettingProperty.PlayerSize,
                                  default=SettingProperty.PlayerSize_Normal.value)
        if player_size == SettingProperty.PlayerSize_FullScreen.value:
            self.send_command(['set_property', 'fullscreen', 'yes'])

    def set_media_title(self, data):
        """ data : string
        """
        self.title = data
        self.send_command(['set_property', 'title', data])

    def set_media_position(self, data):
        """ data : position, 00:00:00
        """
        self.send_command(['seek', data, 'absolute'])

    def set_media_sub_file(self, data):
        self.send_command(['sub-add', data['url'], 'select', data['title']])

    def set_media_sub_show(self, data: bool):
        self.send_command(['set_property', 'sub-visibility', "yes" if data else "no"])

    def set_media_text(self, data: str, duration: int = 1000):
        self.send_command(['show-text', data, duration])

    def set_media_speed(self, data: float = 1):
        """
        :param data: range(0.01 - 100)
        :return:
        """
        self.send_command(['set_property', 'speed', data])

    def set_media_screenshot(self, path: str = ""):
        """Save a screenshot of the current frame via mpv.

        mpv's ``screenshot-to-file`` takes an absolute path and a flags value
        where ``0`` = video, ``1`` = window. We always grab the video and let
        mpv pick the format from the extension (.png / .jpg). When ``path``
        is empty we fall back to a timestamped file under SETTING_DIR so it
        works in frozen (PyInstaller) builds where the CWD is not reliable.

        No-ops (returning ``None``) when nothing is playing, so callers don't
        need to repeat the guard.
        """
        if not self.playing:
            logger.debug("screenshot skipped: nothing is playing")
            return None
        if not path:
            from minicast.utils import SETTING_DIR
            ts = time.strftime('%Y%m%d_%H%M%S')
            path = os.path.join(SETTING_DIR, 'minicast_{}.png'.format(ts))
        # Flag must be the integer 0 (video), not a string — mpv rejects
        # 'video' with "invalid argument".
        self.send_command(['screenshot-to-file', path, 0])
        cherrypy.engine.publish('app_notify',
                                "MiniCast", _("Screenshot saved"))
        return path

    def set_media_play_mode(self, mode: str):
        """Map a DLNA play mode to mpv loop properties.

        - REPEAT_ONE -> loop-file=inf
        - REPEAT_ALL -> loop-playlist=inf (best single-item approximation)
        - everything else (NORMAL / SHUFFLE*) -> both loop properties off

        SHUFFLE has no meaningful effect on a single item; we log it at debug
        instead of silently dropping it, so misbehaviour is traceable.
        """
        if mode == 'REPEAT_ONE':
            self.send_command(['set_property', 'loop-file', 'inf'])
            self.send_command(['set_property', 'loop-playlist', 'no'])
        elif mode == 'REPEAT_ALL':
            self.send_command(['set_property', 'loop-file', 'no'])
            self.send_command(['set_property', 'loop-playlist', 'inf'])
        else:
            if mode.startswith('SHUFFLE'):
                logger.debug("play mode %s treated as NORMAL (no shuffle for "
                             "a single item)", mode)
            self.send_command(['set_property', 'loop-file', 'no'])
            self.send_command(['set_property', 'loop-playlist', 'no'])

    def set_observe(self):
        """Set several property that needed observe
        """
        self.send_command(
            ['observe_property', ObserveProperty.volume.value, 'volume'])
        self.send_command(
            ['observe_property', ObserveProperty.time_pos.value, 'time-pos'])
        self.send_command(
            ['observe_property', ObserveProperty.pause.value, 'pause'])
        self.send_command(
            ['observe_property', ObserveProperty.mute.value, 'mute'])
        self.send_command(
            ['observe_property', ObserveProperty.duration.value, 'duration'])
        self.send_command(
            ['observe_property', ObserveProperty.track_list.value,
             'track-list'])
        self.send_command(
            ['observe_property', ObserveProperty.speed.value,
             'speed'])
        self.send_command(
            ['observe_property', ObserveProperty.sub.value,
             'sub-visibility'])

        # Restore the saved volume / mute preference on (re)start so mpv
        # does not always come up at the hard-coded 100%.
        saved_volume = Setting.get(SettingProperty.PlayerVolume, 100)
        if saved_volume not in MPVRendererSetting.VOLUME_OPTIONS:
            saved_volume = 100
        self.set_media_volume(saved_volume)
        self.set_state_volume(saved_volume)
        if Setting.get(SettingProperty.PlayerMute,
                       SettingProperty.PlayerMute_Off.value) == \
                SettingProperty.PlayerMute_On.value:
            self.set_media_mute(True)

    def _publish_progress(self, force=False, playing=None):
        """Publish a throttled progress update to the bus.

        Carries (title, position, duration, playing). Throttled to one event
        per ~1.2s unless ``force`` is True (used to clear the line on stop).
        """
        now = time.time()
        if playing is not None:
            self._progress_playing = playing
        if not force and (now - self._last_progress_ts) < 1.2:
            return
        self._last_progress_ts = now
        try:
            title = self.protocol.get_state_title() or ''
        except Exception:
            title = ''
        cherrypy.engine.publish('mpv_update_progress',
                                title,
                                self._progress_position,
                                self._progress_duration,
                                self._progress_playing)

    def update_state(self, res):
        """Update player state from mpv
        """
        res = json.loads(res)
        if res.get('request_id') == TRACKS_REQUEST:
            self._announce_if_audio(res.get('data') or [])
        elif 'id' in res:
            if res['id'] == ObserveProperty.volume.value:
                logger.debug(res)
                if 'data' in res and res['data'] is not None:
                    self.set_state_volume(int(res['data']))
            elif res['id'] == ObserveProperty.time_pos.value:
                if 'data' not in res or res['data'] is None:
                    position = '00:00:00'
                else:
                    sec = int(res['data'])
                    position = '%d:%02d:%02d' % (sec // 3600, (sec % 3600) // 60, sec % 60)
                self._progress_position = position
                self._publish_progress()
                self.set_state_position(position)
            elif res['id'] == ObserveProperty.pause.value:
                logger.info(res)
                if self.playing is False:
                    return
                if res['data'] and res['data'] is not None:
                    self.pause = True
                    self.set_state_pause()
                    self._publish_progress(force=True, playing=not self.pause)
                else:
                    self.pause = False
                    self.set_state_play()
                    self._publish_progress(force=True, playing=not self.pause)
            elif res['id'] == ObserveProperty.mute.value:
                self.set_state_mute(res['data'])
            elif res['id'] == ObserveProperty.duration.value:
                if 'data' not in res or res['data'] is None:
                    duration = '00:00:00'
                else:
                    sec = int(res['data'])
                    duration = '%d:%02d:%02d' % (sec // 3600, (sec % 3600) // 60, sec % 60)
                    cherrypy.engine.publish('mpv_update_duration', duration)
                    logger.info("update duration " + duration)
                    if self.protocol.get_state_transport_state() == 'PLAYING':
                        logger.debug("Living media")
                self._progress_duration = duration
                self._publish_progress()
                self.set_state_duration(duration)
            elif res['id'] == ObserveProperty.track_list.value:
                if res['data'] and res['data'] is not None:
                    tracks = len(res['data'])
                    self.set_state('CurrentTrack', 0 if tracks == 0 else 1)
                    self.set_state('NumberOfTracks', tracks)
            elif res['id'] == ObserveProperty.speed.value:
                data = res.get('data', None)
                if data is not None:
                    self.set_state_speed(data)
            elif res['id'] == ObserveProperty.sub.value:
                data = res.get('data', None)
                if data is not None:
                    self.set_state_subtitle(data)
        elif 'event' in res:
            logger.info(res)
            if res['event'] == 'end-file':
                self._announce_pending = False
                if res.get('reason') in ('stop', 'error', 'quit'):
                    self.notifier.close()
                cherrypy.engine.publish('renderer_av_stop')
                self.playing = False
                self._progress_position = '00:00:00'
                self._progress_duration = '00:00:00'
                self._publish_progress(force=True, playing=False)
                if 'reason' not in res:
                    self.set_state_stop()
                elif res['reason'] == 'error':
                    self.set_state_transport_error()
                elif res['reason'] == 'eof':
                    # NO_MEDIA_PRESENT
                    self.set_state_eof()
                else:
                    self.set_state_stop()
                if res.get('file_error', False):
                    cherrypy.engine.publish('app_notify',
                                            "File error",
                                            res['file_error'])
            elif res['event'] == 'start-file':
                self.playing = True
                self._announce_pending = True
                # self.set_state_transport('TRANSITIONING')
                cherrypy.engine.publish('renderer_av_uri', self.protocol.get_state_url())
            elif res['event'] == 'seek':
                pass
                # self.set_state_transport('TRANSITIONING')
            elif res['event'] == 'idle':
                # video comes to end
                self.playing = False
                self.set_state_stop()
            elif res['event'] == 'playback-restart':
                # video is ready to play
                if self._announce_pending:  # once per file, not per seek
                    self._announce_pending = False
                    self.send_command(['get_property', 'track-list'],
                                      request_id=TRACKS_REQUEST)
                if self.pause:
                    self.set_state_pause()
                else:
                    self.set_state_play()
                self._publish_progress(force=True, playing=True)
                # Re-apply the saved playback speed. mpv starts at 1x for every
                # new file / renderer reload, so the persisted preference must
                # be pushed here for it to take effect.
                try:
                    speed = self.renderer_setting.setting_player_speed
                    if speed and speed != 1:
                        self.set_media_speed(speed)
                        self.set_state_speed(str(speed))
                except Exception as e:
                    logger.debug("apply saved speed failed: %s", e)
        else:
            logger.debug(res)

    def send_command(self, command, request_id=None):
        """Sending command to mpv
        """
        logger.debug("send command: " + str(command))
        data = {"command": command}
        if request_id is not None:
            data["request_id"] = request_id
        msg = json.dumps(data) + '\n'
        with self.command_lock:
            try:
                if os.name == 'nt':
                    self.ipc_sock.send_bytes(msg.encode())
                else:
                    self.ipc_sock.sendall(msg.encode())
                return True
            except Exception as e:
                logger.error('sendCommand: ' + str(e))
                return False

    def start_ipc(self):
        """Start ipc thread
        Communicating with mpv
        """
        if self.ipc_running:
            logger.warning("mpv ipc is already running")
            return
        self.ipc_running = True
        while self.ipc_running and self.running and self.mpv_thread.is_alive():
            try:
                time.sleep(0.5)
                logger.debug("mpv ipc socket start connect")
                if os.name == 'nt':
                    handler = _winapi.CreateFile(
                        self.mpv_sock,
                        _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 0,
                        _winapi.NULL, _winapi.OPEN_EXISTING,
                        _winapi.FILE_FLAG_OVERLAPPED, _winapi.NULL)
                    self.ipc_sock = PipeConnection(handler)
                else:
                    self.ipc_sock = socket.socket(socket.AF_UNIX,
                                                  socket.SOCK_STREAM)
                    self.ipc_sock.connect(self.mpv_sock)
                cherrypy.engine.publish('mpvipc_start')
                cherrypy.engine.publish('renderer_start')
                self.ipc_once_connected = True
                self.set_observe()
            except Exception as e:
                logger.debug("mpv ipc socket reconnecting: %s", e)
                continue
            res = b''
            msgs = None
            while self.ipc_running:
                try:
                    if os.name == 'nt':
                        data = self.ipc_sock.recv_bytes(1048576)
                    else:
                        data = self.ipc_sock.recv(1048576)
                    if data == b'':
                        break
                    res += data
                    if data[-1] != 10:
                        continue
                except Exception as e:
                    logger.debug(e)
                    break
                try:
                    msgs = res.decode().strip().split('\n')
                    for msg in msgs:
                        self.update_state(msg)
                except Exception as e:
                    logger.error("decode error: {}".format(e))
                    logger.error(f"decode error data: {msg}")
                    logger.error(f"decode error data list: {msgs}")
                finally:
                    res = b''
            self.ipc_sock.close()
            logger.debug("mpv ipc stopped")

    def start_mpv(self):
        """Start mpv thread
        """
        error_time = 3
        while self.running and error_time > 0:
            self.set_state_speed('1')
            # mpv default params
            params = [
                self.path,
                '--input-ipc-server={}'.format(self.mpv_sock),
                '--image-display-duration=inf',
                '--idle=yes',
                # no window for music; video still opens one
                '--audio-display=no',
                '--force-window=no',
                '--no-terminal',
                '--on-all-workspaces',
                '--hwdec=yes',
                '--save-position-on-quit=yes',
                '--script-opts=osc-timetotal=yes,osc-layout=bottombar,' +
                'osc-title=${title},osc-showwindowed=yes,' +
                'osc-seekbarstyle=bar,osc-visibility=auto'
            ]

            ontop = Setting.get(SettingProperty.PlayerOntop,
                                default=SettingProperty.PlayerOntop_True.value)
            if ontop:
                params.append('--ontop')

            # set player position
            player_position = Setting.get(SettingProperty.PlayerPosition,
                                          default=SettingProperty.PlayerPosition_RightTop.value)
            player_position_data = [[2, 5], [2, 98], [98, 5], [98, 98], [50, 50]]
            x = player_position_data[player_position][0]
            y = player_position_data[player_position][1]
            params.append('--geometry={}%:{}%'.format(x, y))

            # set lua scripts
            scripts_path = Setting.get_base_path('scripts')
            if os.path.exists(scripts_path):
                scripts = os.listdir(scripts_path)
                scripts = filter(lambda s: s.endswith('.lua'), scripts)
                for script in scripts:
                    path = os.path.join(scripts_path, script)
                    params.append('--script={}'.format(path))

            # set player size
            player_size = Setting.get(SettingProperty.PlayerSize,
                                      default=SettingProperty.PlayerSize_Normal.value)
            if player_size <= SettingProperty.PlayerSize_Large.value:
                params.append('--autofit={}%'.format(
                    int(15 - 2.5 * player_size + 7.5 * player_size ** 2)))
            elif player_size == SettingProperty.PlayerSize_Auto.value:
                params.append('--autofit-larger=90%')
            elif player_size == SettingProperty.PlayerSize_FullScreen.value:
                params.append('--fullscreen')

            # set darwin only options
            if sys.platform == 'darwin':
                params += [
                    '--ontop-level=system',
                    '--on-all-workspaces',
                    '--macos-app-activation-policy=accessory',
                ]

            # set hardware
            hw = Setting.get(SettingProperty.PlayerHW,
                             default=SettingProperty.PlayerHW_Enable.value)
            if hw == SettingProperty.PlayerHW_Disable.value:
                params.remove('--hwdec=yes')
            elif hw == SettingProperty.PlayerHW_Force.value:
                params.append('--macos-force-dedicated-gpu=yes')

            # start mpv
            logger.info("mpv starting")
            cherrypy.engine.publish('mpv_start')
            try:
                self.proc = subprocess.Popen(
                    params,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.PIPE,
                    env=Setting.get_system_env())
                self.proc.communicate()
            except Exception as e:
                logger.error(e)
            logger.info("mpv stopped")
            if self.running and not self.ipc_once_connected:
                # There should be a problem with the MPV startup parameters
                time.sleep(1)
                error_time -= 1
                logger.info("mpv restarting")
        if error_time <= 0:
            # some thing wrong with mpv
            cherrypy.engine.publish("app_notify", "MiniCast", "MPV Can't start")
            logger.error("mpv cannot start")
            threading.Thread(target=lambda: Setting.stop_service(), name="MPV_STOP_SERVICE").start()

    def start(self):
        """Start mpv and mpv ipc
        """
        super(MPVRenderer, self).start()
        logger.info("starting mpv and mpv ipc")
        self.mpv_thread = threading.Thread(target=self.start_mpv, name="MPV_THREAD")
        self.mpv_thread.start()
        self.ipc_thread = threading.Thread(target=self.start_ipc, name="MPV_IPC_THREAD")
        self.ipc_thread.start()

    def stop(self):
        """Stop mpv and mpv ipc
        """
        super(MPVRenderer, self).stop()
        self.notifier.close()
        logger.info("stopping mpv and mpv ipc")
        # stop mpv
        self.send_command(['quit'])
        if self.proc is not None:
            self.proc.terminate()
        if os.name != 'nt' and self.proc is not None:
            # Reap *our* mpv child only (not -1, which would reap any child
            # process of this program). WNOHANG returns immediately if the
            # process is still around; Windows has no zombie concept.
            try:
                os.waitpid(self.proc.pid, os.WNOHANG)
            except ChildProcessError:
                # Already reaped, or the pid is no longer our child.
                pass
            except Exception as e:
                logger.error(e)
        self.mpv_thread.join()
        # stop mpv ipc
        self.ipc_running = False
        self.ipc_thread.join()

    def reload(self):
        """Reload MPV
        If the MPV is playing content before reloading the player,
        then continue playing the previous content after the reload
        """
        uri = self.protocol.get_state_url()

        def loadfile():
            logger.debug("mpv loadfile")
            protocols = cherrypy.engine.publish('get_protocol')
            if len(protocols) > 0:
                protocol = protocols.pop()
                position = protocol.get_state_position()
                # mpv 0.41+ rejects the 4th loadfile argument (options), so
                # load the file first, then set the start position separately.
                self.send_command(['loadfile', uri, 'replace'])
                if position and position != '00:00:00':
                    self.send_command(['set_property', 'start', position])
            else:
                self.send_command(['loadfile', uri, 'replace'])
            self.send_command(['set_property', 'title', self.title])
            cherrypy.engine.unsubscribe('mpvipc_start', loadfile)

        def restart():
            self.stop()
            self.start()

        if self.protocol.get_state_transport_state() == 'PLAYING':
            cherrypy.engine.subscribe('mpvipc_start', loadfile)

        threading.Thread(target=restart, args=()).start()


class SettingProperty(Enum):
    PlayerHW = 100
    PlayerHW_Disable = 0
    PlayerHW_Enable = 1
    PlayerHW_Force = 2

    PlayerSize = 200
    PlayerSize_Small = 0
    PlayerSize_Normal = 1
    PlayerSize_Large = 2
    PlayerSize_Auto = 3
    PlayerSize_FullScreen = 4

    PlayerPosition = 300
    PlayerPosition_LeftTop = 0
    PlayerPosition_LeftBottom = 1
    PlayerPosition_RightTop = 2
    PlayerPosition_RightBottom = 3
    PlayerPosition_Center = 4

    PlayerSpeed = 400

    PlayerOntop = 400
    PlayerOntop_False = 0
    PlayerOntop_True = 1

    PlayerDefaultVolume = 500

    PlayerMute = 600
    PlayerMute_Off = 0
    PlayerMute_On = 1

    PlayerVolume = 700


class MPVRendererSetting(RendererSetting):
    # Available playback speeds; index is used as the menu item data and the
    # value stored in settings (PlayerSpeed).
    SPEED_OPTIONS = [0.5, 0.75, 1, 1.25, 1.5, 2]
    # Available volume presets (percent). Index doubles as the menu data.
    VOLUME_OPTIONS = [0, 25, 50, 75, 100]

    def __init__(self):
        self.playerPositionItem = None
        self.playerSizeItem = None
        self.playerHWItem = None
        self.playerSpeedItem = None
        self.playerVolumeItem = None
        self.playerMuteItem = None
        self.playerScreenshotItem = None
        self.renderer = None  # set by MPVRenderer after creation
        Setting.load()
        self.setting_player_size = Setting.get(SettingProperty.PlayerSize,
                                               SettingProperty.PlayerSize_Normal.value)
        self.setting_player_position = Setting.get(SettingProperty.PlayerPosition,
                                                   SettingProperty.PlayerPosition_RightTop.value)
        self.setting_player_hw = Setting.get(SettingProperty.PlayerHW,
                                             SettingProperty.PlayerHW_Enable.value)
        self.setting_player_ontop = Setting.get(SettingProperty.PlayerOntop,
                                                SettingProperty.PlayerOntop_True.value)
        # Default playback speed: 1x (normal). Stored as the value itself so it
        # is human-readable in the JSON settings file.
        self.setting_player_speed = Setting.get(SettingProperty.PlayerSpeed, 1)
        if self.setting_player_speed not in MPVRendererSetting.SPEED_OPTIONS:
            self.setting_player_speed = 1
        # Volume / mute. Volume defaults to 100 (full); mute defaults to off.
        self.setting_player_volume = Setting.get(SettingProperty.PlayerVolume, 100)
        if self.setting_player_volume not in MPVRendererSetting.VOLUME_OPTIONS:
            self.setting_player_volume = 100
        self.setting_player_mute = Setting.get(SettingProperty.PlayerMute,
                                               SettingProperty.PlayerMute_Off.value)

    def build_menu(self):
        self.playerPositionItem = MenuItem(_("Player Position"),
                                           children=App.build_menu_item_group([
                                               _("LeftTop"),
                                               _("LeftBottom"),
                                               _("RightTop"),
                                               _("RightBottom"),
                                               _("Center")
                                           ], self.on_renderer_position_clicked))
        self.playerSizeItem = MenuItem(_("Player Size"),
                                       children=App.build_menu_item_group([
                                           _("Small"),
                                           _("Normal"),
                                           _("Large"),
                                           _("Auto"),
                                           _("Fullscreen")
                                       ], self.on_renderer_size_clicked))
        self.playerOntopItem = MenuItem(_("Player Ontop"), self.on_renderer_ontop_clicked)

        # Playback speed submenu. Items are labelled like "0.5x / 0.75x / 1x".
        self.playerSpeedItem = MenuItem(
            _("Playback Speed"),
            children=App.build_menu_item_group(
                ["{}x".format(s) for s in MPVRendererSetting.SPEED_OPTIONS],
                self.on_renderer_speed_clicked))
        for i in self.playerSpeedItem.items():
            i.data = MPVRendererSetting.SPEED_OPTIONS[i.data]
            if i.data == self.setting_player_speed:
                i.checked = True

        has_dedicated_gpu = False
        # Force dedicated GPU only works on MacOS
        if sys.platform == 'darwin':
            try:
                res, gpu_info = Setting.system_shell(
                    ['system_profiler', '-json', '-timeout', '10', 'SPDisplaysDataType'])
                if res == 0:
                    gpu_info = json.loads(gpu_info)
                    has_dedicated_gpu = len(gpu_info['SPDisplaysDataType']) > 1
                    logger.debug("GPU list:")
                    for gpu in gpu_info['SPDisplaysDataType']:
                        logger.debug('GPU:' + gpu['sppci_model'])
            except Exception as e:
                logger.error("Error get gpu info")

        if has_dedicated_gpu:
            self.playerHWItem = MenuItem(_("Hardware Decode"),
                                         children=App.build_menu_item_group([
                                             _("Hardware Decode"),
                                             _("Force Dedicated GPU")
                                         ], self.on_renderer_hw_clicked))
            if self.setting_player_hw == SettingProperty.PlayerHW_Disable.value:
                self.playerHWItem.items()[1].enabled = False
            else:
                self.playerHWItem.items()[0].checked = True
            self.playerHWItem.items()[1].checked = (
                    self.setting_player_hw == SettingProperty.PlayerHW_Force.value)
        else:
            self.playerHWItem = MenuItem(_("Hardware Decode"),
                                         self.on_renderer_hw_toggled)
            if self.setting_player_hw != SettingProperty.PlayerHW_Disable:
                self.playerHWItem.checked = True
        self.playerPositionItem.items()[self.setting_player_position].checked = True
        self.playerSizeItem.items()[self.setting_player_size].checked = True
        self.playerOntopItem.checked = True if self.setting_player_ontop == 1 else False

        # Volume submenu: presets 0 / 25 / 50 / 75 / 100. Data carries the
        # actual volume value (not the index), matching how Speed does it.
        self.playerVolumeItem = MenuItem(
            _("Volume"),
            children=App.build_menu_item_group(
                ["{}%".format(v) for v in MPVRendererSetting.VOLUME_OPTIONS],
                self.on_renderer_volume_clicked))
        for i in self.playerVolumeItem.items():
            i.data = MPVRendererSetting.VOLUME_OPTIONS[i.data]
            if i.data == self.setting_player_volume:
                i.checked = True

        # Mute toggle.
        self.playerMuteItem = MenuItem(_("Mute"), self.on_renderer_mute_clicked)
        self.playerMuteItem.checked = (self.setting_player_mute ==
                                       SettingProperty.PlayerMute_On.value)

        # Screenshot: saves the current frame to SETTING_DIR. Only meaningful
        # while casting, but the menu item is always shown (it no-ops when
        # nothing is playing).
        self.playerScreenshotItem = MenuItem(_("Screenshot"),
                                             self.on_renderer_screenshot_clicked)

        return [
            self.playerPositionItem,
            self.playerSizeItem,
            self.playerHWItem,
            self.playerOntopItem,
            self.playerSpeedItem,
            self.playerVolumeItem,
            self.playerMuteItem,
            self.playerScreenshotItem,
        ]

    def reloadPlayer(self):
        cherrypy.engine.publish('app_notify',
                                _("Reload Player"),
                                _("please wait"),
                                sound=False)
        cherrypy.engine.publish('reload_renderer')

    def on_renderer_ontop_clicked(self, item):
        item.checked = not item.checked
        Setting.set(SettingProperty.PlayerOntop, 1 if item.checked else 0)
        self.reloadPlayer()

    def on_renderer_position_clicked(self, item):
        for i in self.playerPositionItem.items():
            i.checked = False
        item.checked = True
        Setting.set(SettingProperty.PlayerPosition, item.data)
        self.reloadPlayer()

    def on_renderer_hw_toggled(self, item):
        item.checked = not item.checked
        Setting.set(SettingProperty.PlayerHW, 1 if item.checked else 0)
        self.reloadPlayer()

    def on_renderer_hw_clicked(self, item):
        item.checked = not item.checked
        if item.data == 0:
            # click Hardware Decode
            if item.checked:
                # Change to Default Hardware Decode
                Setting.set(SettingProperty.PlayerHW, SettingProperty.PlayerHW_Enable.value)
                self.playerHWItem.items()[1].enabled = True
            else:
                # Change to Software Decode
                Setting.set(SettingProperty.PlayerHW, SettingProperty.PlayerHW_Disable.value)
                self.playerHWItem.items()[1].checked = False
                self.playerHWItem.items()[1].enabled = False
        else:
            # click Force Dedicated GPU Decode
            if item.checked:
                # Change to Force Dedicated GPU Decode
                Setting.set(SettingProperty.PlayerHW, SettingProperty.PlayerHW_Force.value)
            else:
                # Change to Default Hardware Decode
                Setting.set(SettingProperty.PlayerHW, SettingProperty.PlayerHW_Enable.value)
        self.reloadPlayer()

    def on_renderer_size_clicked(self, item):
        for i in self.playerSizeItem.items():
            i.checked = False
        item.checked = True
        Setting.set(SettingProperty.PlayerSize, item.data)
        if item.data == SettingProperty.PlayerSize_Auto.value:
            # set player position to center
            for i in self.playerPositionItem.items():
                i.checked = False
            self.playerPositionItem.items()[4].checked = True
            Setting.set(SettingProperty.PlayerPosition, SettingProperty.PlayerPosition_Center.value)
        self.reloadPlayer()

    def on_renderer_speed_clicked(self, item):
        # Radio-style selection: clear siblings, mark this one.
        for i in self.playerSpeedItem.items():
            i.checked = False
        item.checked = True
        speed = item.data
        self.setting_player_speed = speed
        Setting.set(SettingProperty.PlayerSpeed, speed)
        # Apply live — no reload needed, speed is a runtime mpv property.
        if self.renderer is not None and self.renderer.playing:
            try:
                self.renderer.set_media_speed(speed)
                self.renderer.set_state_speed(str(speed))
            except Exception as e:
                logger.error("set playback speed failed: %s", e)

    def on_renderer_volume_clicked(self, item):
        # Radio-style selection of a volume preset.
        for i in self.playerVolumeItem.items():
            i.checked = False
        item.checked = True
        volume = item.data
        self.setting_player_volume = volume
        Setting.set(SettingProperty.PlayerVolume, volume)
        # Apply live — volume is a runtime mpv property, no reload needed.
        if self.renderer is not None and self.renderer.playing:
            try:
                self.renderer.set_media_volume(volume)
                self.renderer.set_state_volume(volume)
            except Exception as e:
                logger.error("set volume failed: %s", e)
        # Turning the volume up implicitly un-mutes.
        if volume > 0 and self.playerMuteItem.checked:
            self.playerMuteItem.checked = False
            self.setting_player_mute = SettingProperty.PlayerMute_Off.value
            Setting.set(SettingProperty.PlayerMute,
                        SettingProperty.PlayerMute_Off.value)

    def on_renderer_mute_clicked(self, item):
        item.checked = not item.checked
        mute = item.checked
        self.setting_player_mute = (SettingProperty.PlayerMute_On.value if mute
                                    else SettingProperty.PlayerMute_Off.value)
        Setting.set(SettingProperty.PlayerMute, self.setting_player_mute)
        if self.renderer is not None and self.renderer.playing:
            try:
                self.renderer.set_media_mute(mute)
                self.renderer.set_state_mute(mute)
            except Exception as e:
                logger.error("set mute failed: %s", e)

    def on_renderer_screenshot_clicked(self, item):
        if self.renderer is None or not self.renderer.playing:
            cherrypy.engine.publish('app_notify',
                                    "MiniCast", _("Nothing is playing"))
            return
        try:
            self.renderer.set_media_screenshot()
        except Exception as e:
            logger.error("screenshot failed: %s", e)
            cherrypy.engine.publish('app_notify',
                                    "MiniCast", _("Screenshot failed"))
