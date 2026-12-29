#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BIST açık günlerde saatlik zamanlanmış tarama çalıştırıcısı.

Windows Görev Zamanlayıcı tarafından ``TaramaGizli.vbs`` üzerinden hafta içi
10:30–18:30 arasında saat başı çağrılır. Önce Borsa İstanbul'un o gün açık
olup olmadığını denetler; açıksa sırasıyla:

1) ``python Tarama.py --no-open``  (1d + 1h, Veri/ önbelleğiyle)
2) ``python Sonuc.py --no-open``   (Sonuçlar.html)

çalıştırır. Tüm çıktılar ``Loglar/zamanli_YYYYMMDD.log`` dosyasına yazılır.
Pencere açılmaz; gerekirse test için ``--force`` / ``--dry-run`` kullanılır.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "Loglar"
ISTANBUL_TZ = timezone(timedelta(hours=3))

KNOWN_HOLIDAY_YEARS = {2026, 2027}

# Borsa İstanbul Pay Piyasası resmi tatil günleri (kapalı).
# Kaynak: https://www.borsaistanbul.com/resmi-tatil-gunleri
BIST_CLOSED: set[date] = {
    # 2026
    date(2026, 1, 1),    # Yılbaşı
    date(2026, 3, 20),   # Ramazan Bayramı
    date(2026, 3, 21),
    date(2026, 3, 22),
    date(2026, 4, 23),   # Ulusal Egemenlik ve Çocuk Bayramı
    date(2026, 5, 1),    # Emek ve Dayanışma Günü
    date(2026, 5, 19),   # Atatürk'ü Anma, Gençlik ve Spor Bayramı
    date(2026, 5, 27),   # Kurban Bayramı
    date(2026, 5, 28),
    date(2026, 5, 29),
    date(2026, 5, 30),
    date(2026, 7, 15),   # Demokrasi ve Milli Birlik Günü
    date(2026, 8, 30),   # Zafer Bayramı
    date(2026, 10, 29),  # Cumhuriyet Bayramı
    # 2027
    date(2027, 1, 1),    # Yılbaşı
    date(2027, 3, 9),    # Ramazan Bayramı
    date(2027, 3, 10),
    date(2027, 3, 11),
    date(2027, 4, 23),   # Ulusal Egemenlik ve Çocuk Bayramı
    date(2027, 5, 1),    # Emek ve Dayanışma Günü
    date(2027, 5, 15),   # Kurban Bayramı arifesi (hafta sonu)
    date(2027, 5, 16),   # Kurban Bayramı
    date(2027, 5, 17),
    date(2027, 5, 18),
    date(2027, 5, 19),   # Kurban Bayramı son günü + 19 Mayıs
    date(2027, 7, 15),   # Demokrasi ve Milli Birlik Günü
    date(2027, 8, 30),   # Zafer Bayramı
    date(2027, 10, 29),  # Cumhuriyet Bayramı
}

# Yarım gün seans yapılan günler (Pay Piyasası kapanışı 13:00).
BIST_HALF_DAYS: set[date] = {
    date(2026, 3, 19),   # Ramazan Bayramı arifesi
    date(2026, 5, 26),   # Kurban Bayramı arifesi
    date(2026, 10, 28),  # Cumhuriyet Bayramı arifesi
    date(2027, 3, 8),    # Ramazan Bayramı arifesi
    date(2027, 10, 28),  # Cumhuriyet Bayramı arifesi
}

TARAMA_TIMEOUT_SEC = 45 * 60
SONUC_TIMEOUT_SEC = 10 * 60


def market_state(day: date) -> str:
    """Günün BIST durumu: 'closed', 'half' veya 'open'."""
    if day.weekday() >= 5 or day in BIST_CLOSED:
        return "closed"
    if day in BIST_HALF_DAYS:
        return "half"
    return "open"


def should_run(now: datetime, force: bool = False) -> tuple[bool, str]:
    """Bu çalıştırmada tarama yapılmalı mı? (karar, gerekçe) döner."""
    if force:
        return True, "zorla çalıştırma (--force)"
    day = now.date()
    state = market_state(day)
    if state == "closed":
        reason = "hafta sonu" if day.weekday() >= 5 else "resmi tatil"
        return False, f"BIST kapalı ({reason})"
    if state == "half":
        hm = (now.hour, now.minute)
        # Yarım günde öğleden sonra seans yok; 18:30'daki kapanış sonrası
        # çalıştırma günlük barın kesinleşmesi için yine yapılır.
        if (13, 0) <= hm < (18, 15):
            return False, "BIST yarım gün; öğleden sonra seans kapalı"
    if day.year not in KNOWN_HOLIDAY_YEARS:
        return True, f"BIST açık (uyarı: {day.year} tatil takvimi tanımlı değil)"
    return True, "BIST yarım gün" if state == "half" else "BIST açık"


def _log_path(now: datetime) -> Path:
    return LOG_DIR / f"zamanli_{now:%Y%m%d}.log"


def _write_log(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text)
        if not text.endswith("\n"):
            fh.write("\n")


def _child_python() -> str:
    """Tarama/Sonuç için python.exe yolunu döner (pythonw altından çağrılsa bile)."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        candidate = exe.with_name("python.exe")
        if candidate.is_file():
            return str(candidate)
    return str(exe)


def _run_step(
    python_exe: str,
    args: list[str],
    log_path: Path,
    label: str,
    timeout: int,
) -> bool:
    _write_log(log_path, f"[{label}] başlıyor: {python_exe} {' '.join(args)}")
    started = time.monotonic()
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [python_exe, *args],
            cwd=str(HERE),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            creationflags=creationflags,
        )
        output = proc.stdout.decode("utf-8", errors="replace")
        output = output.replace("\r\n", "\n").replace("\r", "\n").rstrip()
        elapsed = time.monotonic() - started
        if output:
            _write_log(log_path, output)
        _write_log(log_path, f"[{label}] bitti: çıkış={proc.returncode} süre={elapsed:.1f}s")
        return proc.returncode == 0
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or b"").decode("utf-8", errors="replace")
        output = output.replace("\r\n", "\n").replace("\r", "\n").rstrip()
        elapsed = time.monotonic() - started
        if output:
            _write_log(log_path, output)
        _write_log(log_path, f"[{label}] ZAMAN AŞIMI ({timeout}s) süre={elapsed:.1f}s")
        return False
    except OSError as exc:
        _write_log(log_path, f"[{label}] başlatma hatası: {exc}")
        return False


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="BIST açık günlerde saatlik Tarama + Sonuç çalıştırıcısı")
    p.add_argument("--force", action="store_true", help="Hafta sonu/tatil kontrolünü atla (test için).")
    p.add_argument("--dry-run", action="store_true", help="Tarama çalıştırmadan kararı yazdır/logla.")
    return p.parse_args(argv)


def _safe_print(text: str) -> None:
    if sys.stdout is not None:
        try:
            print(text)
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    now = datetime.now(ISTANBUL_TZ)
    log_path = _log_path(now)
    run, reason = should_run(now, force=args.force)
    stamp = now.strftime("%Y-%m-%d %H:%M:%S %z")
    _write_log(log_path, f"\n===== {stamp} | {reason} =====")

    if not run:
        _safe_print(f"{stamp} | atlandı: {reason}")
        return 0

    if args.dry_run:
        _write_log(log_path, "dry-run: Tarama.py ve Sonuc.py çalıştırılmayacak.")
        _safe_print(f"{stamp} | çalıştırılır: {reason} (dry-run)")
        return 0

    python_exe = _child_python()
    _write_log(log_path, f"Python: {python_exe}")
    total_started = time.monotonic()

    if not _run_step(python_exe, ["Tarama.py", "--no-open"], log_path, "1/2 Tarama.py", TARAMA_TIMEOUT_SEC):
        _write_log(log_path, "Tarama.py başarısız; Sonuc.py çalıştırılmadı.")
        _safe_print(f"{stamp} | Tarama.py başarısız (ayrıntı: {log_path})")
        return 1

    if not _run_step(python_exe, ["Sonuc.py", "--no-open"], log_path, "2/2 Sonuc.py", SONUC_TIMEOUT_SEC):
        _write_log(log_path, "Sonuc.py başarısız.")
        _safe_print(f"{stamp} | Sonuc.py başarısız (ayrıntı: {log_path})")
        return 1

    _write_log(log_path, f"tamamlandı: toplam {time.monotonic() - total_started:.1f}s")
    _safe_print(f"{stamp} | tamamlandı")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
