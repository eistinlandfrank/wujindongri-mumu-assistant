"""Nonblocking update checks and verified downloads in the About page."""

from collections import deque
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread
import zlib

from PySide6.QtCore import QIODevice, QLocale, QSaveFile, QStandardPaths, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import QCheckBox, QFileDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout

from wjdr_portable_delta import apply_delta, file_sha256
from wjdr_portable_restart import STAGE_PREFIX, portable_launcher, stage_worker, verify_launcher
from wjdr_stable_update import DOWNLOAD_MIRROR, LATEST_RELEASE, PortableVerification, StableRelease, read_stable_release
from wjdr_ui_components import Card


class StableUpdateCard(Card):
    available_changed = Signal(bool)
    _prepared = Signal(bool, str)
    _metadata_limit = 1024 * 1024

    def __init__(self, current_version: str, restart_binding=None, close_for_update=None) -> None:
        super().__init__()
        self._current_version = current_version
        self._release: StableRelease | None = None
        self._saved_path: Path | None = None
        self._launcher = portable_launcher() if restart_binding and close_for_update else None
        self._restart_binding = restart_binding
        self._close_for_update = close_for_update
        self._stage: Path | None = None
        self._handoff = None
        self._preparing = False
        self._closing = False
        self._attempts = deque()
        self._prepared.connect(self._prepare_finished)
        self._restart_poll = QTimer(self)
        self._restart_poll.setInterval(500)
        self._restart_poll.timeout.connect(self._poll_restart)
        self._reply: QNetworkReply | None = None
        self._manager = QNetworkAccessManager(self)
        self._manager.setRedirectPolicy(QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy)
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(self._stop_reply)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 22, 28, 22)
        title = QLabel("稳定版更新")
        title.setObjectName("sectionTitle")
        layout.addWidget(title)
        self._status = QLabel(os.environ.pop("WJDR_UPDATE_FAILURE", "正在等待首次检查…"))
        self._status.setObjectName("aboutText")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.hide()
        layout.addWidget(self._progress)

        actions = QHBoxLayout()
        self._check_button = QPushButton("检查更新")
        self._check_button.setObjectName("secondaryButton")
        self._check_button.clicked.connect(lambda: self._check(manual=True))
        actions.addWidget(self._check_button)
        self._download_button = QPushButton("更新并重启" if self._launcher else "下载更新")
        self._download_button.setObjectName("primaryButton")
        self._download_button.clicked.connect(self._download)
        self._download_button.hide()
        actions.addWidget(self._download_button)
        self._folder_button = QPushButton("打开保存位置")
        self._folder_button.setObjectName("secondaryButton")
        self._folder_button.clicked.connect(self._open_folder)
        self._folder_button.hide()
        actions.addWidget(self._folder_button)
        self._mirror = QCheckBox("国内下载加速")
        self._mirror.setChecked(QLocale.system().name().endswith("_CN"))
        self._mirror.setToolTip("通过 GHFast 下载公开附件，并按 GitHub Release 校验；失败时使用 GitHub。")
        self._mirror.setVisible(self._launcher is not None)
        actions.addWidget(self._mirror)
        actions.addStretch()
        layout.addLayout(actions)

        self._poll = QTimer(self)
        self._poll.timeout.connect(self._check)
        self._poll.start(60 * 60 * 1000)
        QTimer.singleShot(4000, self, self._check)

    def _request(self, url: str) -> QNetworkReply:
        request = QNetworkRequest(QUrl(url))
        request.setRawHeader(b"User-Agent", b"WJDRMuMuAssistant-StableUpdate")
        request.setTransferTimeout(15000)
        reply = self._manager.get(request)
        reply.setReadBufferSize(256 * 1024)
        self._reply = reply
        self._check_button.setEnabled(False)
        self._download_button.setEnabled(False)
        return reply

    def _stop_reply(self) -> None:
        if self._reply is not None:
            self._reply.abort()

    def _finish_reply(self, reply: QNetworkReply) -> None:
        self._deadline.stop()
        self._reply = None
        self._check_button.setEnabled(True)
        self._download_button.setEnabled(True)
        reply.deleteLater()

    def _clear_release(self) -> None:
        self._release = None
        self._saved_path = None
        self._download_button.hide()
        self._folder_button.hide()
        self.available_changed.emit(False)

    def _check(self, *, manual: bool = False) -> None:
        if self._reply is not None or self._stage is not None or self._closing:
            return
        reply = self._request(LATEST_RELEASE)
        data = bytearray()
        self._deadline.start(25000)
        self._status.setText("正在检查稳定版…")

        def receive() -> None:
            data.extend(bytes(reply.readAll()))
            if len(data) > self._metadata_limit:
                reply.abort()

        def finished() -> None:
            data.extend(bytes(reply.readAll()))
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            try:
                if status == 404:
                    release = None
                elif reply.error() != QNetworkReply.NetworkError.NoError or len(data) > self._metadata_limit:
                    raise ValueError("Unavailable release metadata")
                else:
                    release = read_stable_release(data, self._current_version)
            except ValueError:
                self._clear_release()
                self._status.setText("暂时无法检查更新。请稍后重试或检查 GitHub 连接。")
            else:
                if release is None:
                    self._clear_release()
                    self._status.setText("当前没有可用的稳定版更新。")
                elif release == self._release and self._saved_path is not None:
                    self._show_saved()
                else:
                    self._saved_path = None
                    self._release = release
                    self._folder_button.hide()
                    self._download_button.show()
                    asset = release.delta if self._launcher and release.delta else release
                    self._status.setText(f"稳定版 {release.version} 可下载（{asset.size / 1024**2:.1f} MB）。")
                    self.available_changed.emit(True)
            self._finish_reply(reply)

        reply.readyRead.connect(receive)
        reply.finished.connect(finished)

    def _download(self) -> None:
        release = self._release
        if release is None or self._reply is not None or self._stage is not None or self._closing:
            return
        if self._launcher:
            self._start_install(release)
            return
        directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        chosen, _ = QFileDialog.getSaveFileName(
            self, "保存新版便携包", str(Path(directory) / release.filename), "便携程序 (*.exe)"
        )
        if not chosen or release != self._release or self._reply is not None:
            return
        path = Path(chosen)
        self._saved_path = None
        self._folder_button.hide()
        self._status.setText(f"正在下载稳定版 {release.version}…")

        def saved(ok: bool) -> None:
            if ok:
                self._saved_path = path
                self._show_saved()
            else:
                self._status.setText("下载未完成或校验失败。请重试下载。")

        self._transfer(release, release.url, path, saved)

    def _transfer(self, asset, url: str, path: Path, done) -> None:
        output = QSaveFile(str(path), self)
        if not output.open(QIODevice.OpenModeFlag.WriteOnly):
            output.deleteLater()
            done(False)
            return
        verifier = PortableVerification(asset)
        reply = self._request(url)
        self._progress.setValue(0)
        self._progress.show()
        failed = False

        def receive() -> None:
            nonlocal failed
            chunk = bytes(reply.readAll())
            try:
                verifier.add(chunk)
                if output.write(chunk) != len(chunk):
                    raise OSError("Cannot write portable download")
            except (OSError, ValueError):
                failed = True
                reply.abort()
                return
            self._progress.setValue(verifier.size * 100 // asset.size)

        def finished() -> None:
            if not failed and reply.error() == QNetworkReply.NetworkError.NoError and reply.bytesAvailable():
                receive()
            ok = (not failed and reply.error() == QNetworkReply.NetworkError.NoError
                  and verifier.complete() and output.commit())
            if not ok:
                if output.isOpen():
                    output.cancelWriting()
                    output.commit()
            output.deleteLater()
            self._progress.hide()
            self._finish_reply(reply)
            done(ok)

        reply.readyRead.connect(receive)
        reply.finished.connect(finished)

    def _start_install(self, release: StableRelease) -> None:
        try:
            self._base_hash = file_sha256(self._launcher)
            self._stage = Path(tempfile.mkdtemp(prefix=STAGE_PREFIX, dir=self._launcher.parent))
        except OSError:
            self._status.setText("无法在便携包所在目录准备更新。请确认该目录可写。")
            return
        self._mirror.setEnabled(False)
        self._attempts.clear()
        for asset in (release.delta, release):
            if asset is None:
                continue
            if self._mirror.isChecked():
                self._attempts.append((asset, DOWNLOAD_MIRROR + asset.url))
            self._attempts.append((asset, asset.url))
        self._try_install()

    def _try_install(self) -> None:
        if self._closing or not self._attempts:
            self._abort_install("下载或校验失败。请重试更新。")
            return
        asset, url = self._attempts.popleft()
        release = self._release
        stage = self._stage
        delta = asset is release.delta
        path = stage / ("update.delta" if delta else "candidate.exe")
        source = "国内加速" if url.startswith(DOWNLOAD_MIRROR) else "GitHub"
        package = "增量包" if delta else "完整包"
        self._status.setText(f"正在通过 {source} 下载{package}（{asset.size / 1024**2:.1f} MB）…")

        def downloaded(ok: bool) -> None:
            if not ok or self._closing:
                self._try_install()
                return
            self._status.setText("正在校验新版便携包…")
            self._preparing = True
            self._check_button.setEnabled(False)
            self._download_button.setEnabled(False)

            def prepare() -> None:
                candidate = stage / "candidate.exe"
                error = ""
                try:
                    if delta:
                        apply_delta(self._launcher, path, candidate, release.size, release.sha256)
                    verify_launcher(candidate)
                except (OSError, ValueError, EOFError, zlib.error, subprocess.SubprocessError) as exc:
                    error = str(exc) or type(exc).__name__
                    try:
                        candidate.unlink(missing_ok=True)
                    except OSError:
                        pass
                if self._closing:
                    shutil.rmtree(stage, ignore_errors=True)
                else:
                    self._prepared.emit(delta, error)

            Thread(target=prepare, daemon=True).start()

        self._transfer(asset, url, path, downloaded)

    def _prepare_finished(self, delta: bool, error: str) -> None:
        self._preparing = False
        if error:
            if delta:
                # Invalid patch/base cannot improve by retrying the same patch.
                self._attempts = deque(item for item in self._attempts if item[0] is self._release)
                self._try_install()
            else:
                self._abort_install("新版启动校验失败。原便携包可继续使用。")
            return
        self._status.setText("更新已准备好。当前窗口空闲后会自动重启。")
        self._restart_poll.start()
        self._poll_restart()

    def _poll_restart(self) -> None:
        stage = self._stage
        if stage is None or self._closing:
            return
        binding = self._restart_binding()
        if self._handoff is None:
            if binding is None:
                return
            try:
                self._handoff = stage_worker(stage, self._launcher, self._base_hash, self._release.sha256, binding)
                self._handoff_device = binding
            except OSError:
                self._abort_install("无法启动更新进程。原便携包可继续使用。")
            return
        if self._handoff.poll() is not None:
            self._abort_install("更新交接未完成。请在窗口空闲时重试。")
        elif binding is not None and binding == self._handoff_device and (stage / "ready").is_file():
            try:
                (stage / "apply").touch()
            except OSError:
                self._abort_install("无法保存更新交接。原便携包可继续使用。")
                return
            self._close_for_update()

    def _abort_install(self, message: str) -> None:
        self._restart_poll.stop()
        if self._stage and (self._handoff is None or self._handoff.poll() is not None):
            shutil.rmtree(self._stage, ignore_errors=True)
        self._stage = None
        self._handoff = None
        self._mirror.setEnabled(True)
        self._check_button.setEnabled(True)
        self._download_button.setEnabled(True)
        self._status.setText(message)

    def _show_saved(self) -> None:
        self._status.setText("下载已校验。请在当前任务结束后双击新版便携包。")
        self._folder_button.show()

    def _open_folder(self) -> None:
        if self._saved_path is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._saved_path.parent)))

    def cancel(self) -> None:
        self._closing = True
        self._poll.stop()
        self._deadline.stop()
        self._restart_poll.stop()
        self._stop_reply()
        if self._stage and not self._preparing and self._handoff is None:
            shutil.rmtree(self._stage, ignore_errors=True)
