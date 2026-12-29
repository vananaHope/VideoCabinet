import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

from . import startup_timing


def main():
    startup_timing.mark('python')
    # Qt, 단일 인스턴스, 데이터 복원보다 먼저 격리된 자식 명령을 분기한다.
    if sys.argv[1:2] == ["transcription"]:
        from .transcription import main as transcription_main
        return transcription_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description="개인 영상 라이브러리")
    from .app_version import DISPLAY_NAME, current_version
    parser.add_argument('--version', action='version', version=current_version())
    parser.add_argument("--data-dir", type=Path, help="데이터를 저장할 폴더 (기본: 사용자 프로필/.my-video-manager)")
    args = parser.parse_args()
    from PySide6.QtWidgets import QApplication, QMessageBox
    from .adapters import FFmpegMediaReader
    from .core import AppCore, default_data_directory
    from .transcription import FasterWhisperTranscriber
    from .trash import RecycleBin
    from .windows_ocr import WindowsOcrEngine
    from .translation_cli import SubscriptionCLITranslator
    from .ui import MainWindow
    from .single_instance import SingleInstance

    from .web_thumbnail import register_thumbnail_scheme
    startup_timing.mark('imports')
    register_thumbnail_scheme()
    app = QApplication(sys.argv[:1])
    from PySide6.QtGui import QIcon
    icon = Path(__file__).with_name('app.ico')
    if icon.is_file():
        app.setWindowIcon(QIcon(str(icon)))
    from .theme import apply_theme
    apply_theme(app)
    app.setQuitOnLastWindowClosed(False)
    startup_timing.mark('qt_app')
    instance = cover = None
    try:
        data_directory = args.data_dir or default_data_directory()
        instance = SingleInstance(data_directory, app)
        if not instance.start():
            return 0
        from .app_logging import configure_app_logging
        configure_app_logging(data_directory)
        from .backup_recovery import open_with_backup_recovery
        translator = SubscriptionCLITranslator(data_directory)
        core = open_with_backup_recovery(data_directory / "library.sqlite3", instance,
            lambda: AppCore(media=FFmpegMediaReader(), clock=lambda: datetime.now(timezone.utc),
                       transcriber=FasterWhisperTranscriber(data_directory / "models"),
                       translator=translator,
                       ocr_engine=WindowsOcrEngine(), trash=RecycleBin(),
                       database=args.data_dir / "library.sqlite3" if args.data_dir else None))
        if core is None:
            instance.close()
            return 1
        # 출처 모드는 코어의 설정에 있어 코어를 연 뒤에 연결한다.
        translator.resolve = core.subscription_clis.resolve
        startup_timing.mark('core')
        # 웹 셸을 기다리는 동안 지난 목록 그림을 먼저 보인다(#518). 백업 복원 안내 창을 가리지 않게 코어를 연 뒤에 띄운다.
        from . import last_screen
        if core.backup_restore_status() is None:
            cover = last_screen.show_cover(data_directory)
        window = MainWindow(core)
        startup_timing.mark('window')
        startup_timing.watch(window)
        last_screen.restore_geometry(window, data_directory)
        window.tray.instance = instance
        instance.activated.connect(window.tray.open)
    except Exception as error:
        import logging
        logging.getLogger(__name__).exception('앱 시작 실패')
        if cover is not None:
            cover.finish()
        message = str(error)
        QMessageBox.critical(None, DISPLAY_NAME, f"시작하지 못했습니다.\n{message}")
        if instance is not None:
            instance.close()
        return 1
    window.show()
    startup_timing.mark('shown')
    if cover is not None:
        cover.follow(window)
    if getattr(sys, 'frozen', False):
        from .cuda_runtime import SubtitlePreparation
        SubtitlePreparation(data_directory).start_cleanup_if_ready()
    status = app.exec()
    # WAL을 DB 파일에 합쳐 끄면 파일 하나만 남게 하고, 다시 시작할 프로세스가 DB를 혼자 쓸 수 있게 한다.
    core.close()
    instance.close()
    if app.property('backupRestartRequested'):
        from PySide6.QtCore import QProcess
        from .backup_recovery import restart_command
        program, arguments = restart_command(data_directory)
        if not QProcess.startDetached(program, arguments)[0]:
            QMessageBox.critical(None, DISPLAY_NAME,
                                 '다시 시작하지 못했습니다. 앱을 다시 실행해 주세요. 백업 복원 예약은 그대로 남아 있습니다.')
            return 1
    return status


def exit_process(status):
    """앱 창을 띄운 프로세스를 끝낸다. DB와 단일 실행 잠금은 main이 이미 닫았다.

    보통 종료는 Qt와 웹 엔진을 해체하는데, 그 도중 Chromium 스레드가 가끔 프로세스를 0x80000003으로 죽인다.
    페이지나 창을 먼저 지워도 남으므로, 해체가 하던 일(클립보드 넘기기, 일반 스레드 기다리기, 로그 비우기)만 하고 끝낸다.
    """
    import logging
    import os
    import threading
    try:
        if sys.platform == 'win32':
            # 복사한 내용은 붙여넣을 때 이 프로세스에서 가져간다. Windows에 넘겨 두지 않으면 종료와 함께 사라진다.
            import ctypes
            ctypes.windll.ole32.OleFlushClipboard()
        threading._shutdown()  # 인터프리터가 끝날 때 하는 것과 같은 대기. 쉬고 있는 executor 스레드도 끝낸다.
        logging.shutdown()
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.flush()
    finally:
        os._exit(status)


def run():
    status = main()
    if 'PySide6.QtWidgets' in sys.modules:
        exit_process(status)
    raise SystemExit(status)


if __name__ == "__main__":
    run()
