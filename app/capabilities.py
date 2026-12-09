# -*- coding: utf-8 -*-
"""Честная матрица возможностей платформы и компонентов DOCXдодыр.

Предоставляет прозрачную сводку доступности форматов (DOCX, XLSX, Text PDF, Scan PDF/OCR),
конвертации и локальных моделей.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any, Dict

import app_paths
import audio_sidecar
import ocr_backend
import pdf_convert
import version


AUDIO_PROTOCOL = 1
_AUDIO_VERSION_CACHE: Dict[Any, Dict[str, Any]] = {}


def _platform() -> str:
    return sys.platform


def _expected_isolation() -> str:
    """Ожидаемый режим сетевой изоляции по платформе; фактический приходит событием сайдкара."""
    platform = _platform()
    if platform == "darwin":
        return "sandbox-exec"
    if platform == "win32":
        return "appcontainer"
    return "none"


def _query_sidecar_version(command: list) -> Dict[str, Any]:
    """`--version` сайдкара; результат кэшируется по команде и признакам файла."""
    key = tuple(command)
    try:
        stat = os.stat(command[0])
        key = (tuple(command), stat.st_mtime_ns, stat.st_size)
    except OSError:
        pass
    cached = _AUDIO_VERSION_CACHE.get(key)
    if cached is not None:
        return cached
    proc = subprocess.run([*command, "--version"], capture_output=True, timeout=15, check=False,
                          stdin=subprocess.DEVNULL, **audio_sidecar.hidden_window_kwargs())
    info = json.loads(proc.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    if not isinstance(info, dict):
        raise ValueError("bad version payload")
    _AUDIO_VERSION_CACHE[key] = info
    return info


def _manifest_present() -> bool:
    try:
        return (app_paths.get_audio_dir() / "manifest.json").is_file()
    except OSError:
        return False


def get_audio_capability() -> Dict[str, Any]:
    """Запись `audio_protocol` (6.9): доступность вкладки «Аудио и видео». Проверяются сайдкар и
    целостность ассетов по манифесту (результат кэшируется по stat файлов, как в задаче)."""
    record: Dict[str, Any] = {
        "available": False, "sidecar_version": "", "protocol": AUDIO_PROTOCOL,
        "isolation": _expected_isolation(), "reason": None,
    }
    try:
        command = audio_sidecar._base_command()
    except audio_sidecar.SidecarError:
        record["reason"] = "sidecar_missing"
        return record
    try:
        info = _query_sidecar_version(command)
    except Exception:
        record["reason"] = "sidecar_unusable"
        return record
    record["sidecar_version"] = str(info.get("version") or "")
    if info.get("name") != audio_sidecar.SIDECAR_NAME or info.get("protocol") != AUDIO_PROTOCOL:
        record["reason"] = "protocol_mismatch"
        return record
    # Та же проверка, что у реальной задачи (audio_sidecar.check_sidecar): манифест и SHA-256 файлов.
    try:
        app_paths.verify_audio_manifest()
    except app_paths.AudioManifestError:
        record["reason"] = "assets_missing" if not _manifest_present() else "assets_mismatch"
        return record
    except OSError:
        record["reason"] = "assets_mismatch"
        return record
    record["available"] = True
    return record


def get_system_capability_matrix(backend_instance: Any = None) -> Dict[str, Any]:
    """Возвращает структурированную матрицу возможностей системы."""
    # 1. OCR возможности
    ocr_backends = ocr_backend.available_backend_names()
    ocr_available = ocr_backend.pdf_ocr_dependencies_available()
    primary_ocr = ocr_backends[0] if ocr_backends else None

    if sys.platform == "darwin":
        ocr_desc = "Apple Vision Framework (нативно, русский/английский, оффлайн)"
    elif sys.platform == "win32":
        ocr_desc = "Indra OCR (нейросеть ONNX, русский/английский, оффлайн)"
    else:
        ocr_desc = "Indra OCR (оффлайн)"

    # 2. PDF конвертация
    pdf_conv = pdf_convert.get_pdf_conversion_status()

    # 3. Локальная модель Qwen
    try:
        import qwen_offline
        qwen_info = qwen_offline.get_installed_model_info()
        qwen_installed = bool(qwen_info.get("installed", False))
        qwen_size = qwen_info.get("total_size_formatted", "0 МБ")
    except Exception:
        qwen_installed = False
        qwen_size = "0 МБ"

    matrix = {
        "version": getattr(version, "__version__", "3.0.0"),
        "platform": sys.platform,
        "capabilities": {
            "docx": {
                "name": "Документы Word (.docx, .docm)",
                "status": "full",
                "engine": "python-docx",
                "offline": True,
                "notes": "Полное локальное чтение, разметка сущностей, очистка метаданных и сохранение.",
            },
            "xlsx": {
                "name": "Таблицы Excel (.xlsx, .xlsm)",
                "status": "full",
                "engine": "openpyxl",
                "offline": True,
                "notes": "Полное локальное чтение всех листов, формул и значений, маскирование и сохранение.",
            },
            "text_pdf": {
                "name": "Текстовые PDF-документы",
                "status": "full",
                "engine": "PyMuPDF (fitz) + pypdf",
                "offline": True,
                "notes": "Извлечение текстового слоя, удаление метаданных, аннотаций и скрытых объектов.",
            },
            "scan_pdf_ocr": {
                "name": "Сканированные PDF / Изображения (OCR)",
                "status": "available" if ocr_available else "limited",
                "engine": primary_ocr or "none",
                "offline": True,
                "description": ocr_desc,
                "notes": (
                    "Распознавание текста со сканов работает полностью локально без отправки изображений в сеть."
                    if ocr_available
                    else "Для распознавания сканов требуется локальный OCR-бэкенд."
                ),
            },
            "pdf_conversion": {
                "name": "Прямой экспорт DOCX/XLSX в PDF",
                "status": "available" if pdf_conv.get("conversion_available") else "limited",
                "engine": pdf_conv.get("engine") or "none",
                "offline": True,
                "requires_office": not pdf_conv.get("libreoffice_available", False),
                "notes": pdf_conv.get("message", ""),
            },
            "pdf_preserve_layout": {
                "name": "Сохранение структуры PDF",
                "status": "full",
                "engine": "PyMuPDF (правка на месте) + OCR системы для сканов",
                "offline": True,
                "notes": "Опционально. Таблицы, подписи и оформление сохраняются; при сомнении — откат на текстовый режим.",
            },
            "irreversible_pdf": {
                "name": "Необратимый графический PDF",
                "status": "full",
                "engine": "PyMuPDF (растеризация в растровые изображения)",
                "offline": True,
                "notes": "Удаляет текстовый слой и векторные объекты, предотвращая восстановление текста.",
            },
            "qwen_offline": {
                "name": "Локальная нейросеть Qwen (согласование падежей)",
                "status": "installed" if qwen_installed else "not_installed",
                "installed": qwen_installed,
                "size": qwen_size,
                "offline": True,
                "notes": (
                    "Установлена в каталог данных пользователя. Работает полностью локально."
                    if qwen_installed
                    else "Опциональный компонент (~1.75 ГБ). Базовое ядро работает без модели."
                ),
            },
            "audio_protocol": get_audio_capability(),
        },
    }
    return matrix


__all__ = ["get_audio_capability", "get_system_capability_matrix"]
