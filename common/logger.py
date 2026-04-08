"""asyncio 친화적 로깅: QueueHandler로 핸들러 I/O를 워커 스레드로 넘겨 이벤트 루프 블로킹을 줄인다."""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from pathlib import Path
from queue import Queue
from typing import Optional

from .env_util import load_project_env
from .redacting_formatter import RedactingFormatter


def setup_logging(
    name: str = "miji_metrix",
    level: int = logging.INFO,
    log_path: Optional[Path] = None,
) -> logging.handlers.QueueListener:
    """
    QueueListener를 시작하고, 동일한 이름의 Logger를 구성한다.
    앱 종료 시 listener.stop()을 호출하는 것을 권장한다.

    `log_path`가 None이면 환경 변수 ``MIJI_LOG_FILE`` 이 비어 있지 않을 때 해당 경로에
    RotatingFileHandler(최대 10MB×5개)로 추가 기록한다. 미설정 시 **파일은 쓰지 않고**
    stderr만 사용한다.
    """
    if log_path is None:
        load_project_env()
        raw = os.environ.get("MIJI_LOG_FILE", "").strip()
        if raw:
            log_path = Path(raw)

    log_queue: Queue = Queue(-1)
    queue_handler = logging.handlers.QueueHandler(log_queue)

    root = logging.getLogger(name)
    root.handlers.clear()
    root.setLevel(level)
    root.addHandler(queue_handler)
    root.propagate = False

    fmt = RedactingFormatter(
        "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream = logging.StreamHandler(sys.stderr)
    stream.setLevel(level)
    stream.setFormatter(fmt)
    handlers: list[logging.Handler] = [stream]

    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.handlers.RotatingFileHandler(
                log_path,
                maxBytes=10 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
            file_handler.setLevel(level)
            file_handler.setFormatter(fmt)
            handlers.append(file_handler)
        except OSError as e:
            # 권한 없음·/logs 등 루트 경로 실패 시 stderr만 사용
            print(
                f"miji_metrix: MIJI_LOG_FILE={log_path!s} 파일 로그 실패({e}); stderr만 사용합니다. "
                f"Docker면 예: MIJI_LOG_FILE=/app/data/miji.log",
                file=sys.stderr,
            )

    listener = logging.handlers.QueueListener(
        log_queue,
        *handlers,
        respect_handler_level=True,
    )
    listener.start()
    return listener


def get_logger(name: str = "miji_metrix") -> logging.Logger:
    return logging.getLogger(name)
