#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ZigZag + ZZBG + MOST — Sinyal Sonuç Değerlendirici (sonuç paneli)
================================================================

Kök dizindeki birleşik tarama raporlarını (YYYYMMDD_HHMM_tarama.html; gömülü
JSON scans={tarama1, tarama2}) ve Taramalar/ klasöründeki eski raporları
(YYYYMMDD_HHMM_tarama1.html, YYYYMMDD_HHMM_tarama2.html, YYYYMMDD_HHMM_tarama.html,
tarama_raporu.html) okur. YALNIZCA raporlardaki güncel sinyalleri
(signal_details / signals-1d / signals-1h) tarayıcı kimliğiyle birlikte
tekilleştirir; recent_signals / recent-* listelerini kapsam dışı bırakır,
yfinance'ten taze düzeltilmiş (auto_adjust) veriyi indirir (Tarama.py'nin
Veri/ disk önbelleğini kullanır; ilk çalıştırmada tam geçmiş, sonra kısa kuyruk)
ve her sinyali kendi tarayıcısının motoruyla değerlendirir: Tarama 1 klasik
ZigZag %4 + MOST EMA(8, %1.5),
Tarama 2 ZZBG (1d D9/Dev60/B9, 1h D27/Dev135/B4) + MOST EMA(8, %1.5).
Günlük (1d) ve saatlik (1h) sonuçlar dashboard'da ayrı bölümlerde gösterilir;
Tarama 1 / Tarama 2 karşılaştırması ve Tarama filtresi sunulur.

Değerlendirme
-------------
* Sinyal barı ve seviyeler taze seride Tarama.py'nin indikatörleriyle
  (compute_most / compute_zigzag / compute_signal_state) yeniden hesaplanır;
  split/temettü sonrası rapor değeriyle fark varsa kayıtta not edilir.
* Strateji sonucu zaman dilimine göre iki backtest kombinasyonuyla aynıdır
  (STRATEGY_BY_TF: 1d_high52__be_1.5__equal ve
  scan1__atr_trail_2.5__score_exp_045):
  1d → giriş iki taramada 52 hafta zirvesine yakınlık Close / 252g High >= %90;
       High >= giriş + 1.5R olunca stop girişe taşınır (BE), sonra Close < SL →
       SL, BE tetiklendiyse Close <= giriş → BE, ya da MOST aşağı → MOST_DOWN.
  1h → giriş yalnızca Tarama 1'de (trend/52H giriş filtresi yok); +1R sonrası
       stop = max(SL, giriş, en yüksek - 2.5*ATR(14)) iz takibi devreye girer,
       Close < SL → SL, stop altı → TRAIL, MOST aşağı → MOST_DOWN; boyutlandırma
       exp(0.45 * skor), skor 5 ikili koşulun toplamıdır (0-5).
  Giriş sinyal barının kapanışından (close); yapısal SL, onaylı tepeyi oluşturan
  yükselişin dibi olmalıdır. Sabit kâr hedefi ve maliyet yoktur. Kapanmayan
  pozisyon son kapanmış barın kapanışıyla "AÇIK" olarak işaretlenir.
* Ufuk getirileri: giriş barından itibaren +1, +3, +5, +10, +20 bar (1h'de
  +1, +3, +5, +10, +24 bar) kapanışa göre; ayrıca MFE (% en yüksek lehte) ve
  MAE (% en düşük aleyhte) hesaplanır.
* Hiçbir durumda uydurma fiyat üretilmez; veri/sinyal barı yoksa kayıt
  "VERI_YOK" olarak kalır.

Çıktılar
--------
Sonuçlar.html : kök dizinde güncel dashboard (tek dosya, çevrimdışı); tarama
                sonunda Chrome ile açılır. Zaman damgalı kopya üretilmez.

Çalıştırma
----------
    python Sonuc.py
    python Sonuc.py --limit 20 --no-open
    python Sonuc.py --rapor-dizini Taramalar --verbose
    python Sonuc.py --no-cache            # Veri/ önbelleğini kullanmadan tam indir
"""

from __future__ import annotations

import argparse
import html as _html
import json
import logging
import math
import re
import statistics
import sys
import warnings
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote as _url_quote

import numpy as np
import pandas as pd
import yfinance as yf  # noqa: F401  (Tarama ile aynı indirme katmanı)

try:  # pandas 3.x + yfinance "inplace" uyarıları konsolu boğmasın
    from pandas.errors import Pandas4Warning

    warnings.filterwarnings("ignore", category=Pandas4Warning)
except Exception:
    pass

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import BistLinks  # noqa: E402  (BIST → Investing.com grafik bağlantıları)
import Tarama  # noqa: E402  (birleşik tarama motoru + profiller)

EXCHANGE_TZ = Tarama.EXCHANGE_TZ
SCANNER_CONFIGS: dict[str, dict[str, Any]] = {}
for _sid, _scfg in Tarama.SCANS.items():
    _cfg_copy = {k: (dict(v) if isinstance(v, dict) else v) for k, v in _scfg.items()}
    _cfg_copy["TIMEFRAMES"] = {k: dict(v) for k, v in _scfg["TIMEFRAMES"].items()}
    if "ZZBG_PARAMS" in _scfg:
        _cfg_copy["ZZBG_PARAMS"] = {k: dict(v) for k, v in _scfg["ZZBG_PARAMS"].items()}
    SCANNER_CONFIGS[_sid] = _cfg_copy
SCAN_LABELS: dict[str, str] = {
    sid: str(scfg.get("SCAN_LABEL", sid)) for sid, scfg in SCANNER_CONFIGS.items()
}
CFG: dict[str, Any] = SCANNER_CONFIGS["tarama1"]

CURRENT_NAME = "Sonuçlar.html"
OUT_PATH = _HERE / CURRENT_NAME
REPORT_RE = re.compile(r"(?:_tarama(?:1|2)?\.html|tarama_raporu\.html)$", re.I)
HORIZONS: dict[str, tuple[int, ...]] = {"1d": (1, 3, 5, 10, 20), "1h": (1, 3, 5, 10, 24)}
HORIZON_KEYS: tuple[str, ...] = ("h1", "h3", "h5", "h10", "h20")
STATUS_LABELS: dict[str, str] = {
    "ACIK": "Açık",
    "SL": "SL",
    "MOST_DOWN": "MOST Aşağı",
    "BE": "BE (Başabaş)",
    "TRAIL": "ATR İz Takip",
    "BEKLIYOR": "Bekliyor",
    "GECERSIZ": "Geçersiz",
    "VERI_YOK": "Veri yok",
}

# =============================================================================
# 1) RAPOR OKUMA — JSON payload + HTML tablo yedeği
# =============================================================================

_NUM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _esc(v: Any) -> str:
    return _html.escape(str(v), quote=True)


def _to_float(v: Any) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, (int, float, np.floating, np.integer)):
        f = float(v)
        return f if math.isfinite(f) else None
    s = str(v).strip()
    if not s or s in ("—", "-", "–", "None", "nan", "NaN"):
        return None
    s = s.replace("%", "").replace("x", "").replace("X", "").replace(",", "").strip()
    if not _NUM_RE.match(s):
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def _strip_tags(s: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _dt_key(s: Any) -> pd.Timestamp:
    txt = str(s or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return pd.Timestamp(pd.to_datetime(txt, format=fmt))
        except Exception:
            pass
    try:
        ts = pd.to_datetime(txt, errors="coerce")
        if pd.notna(ts):
            return pd.Timestamp(ts)
    except Exception:
        pass
    return pd.Timestamp("1970-01-01")


def _short_ticker(ticker: Any) -> str:
    return Tarama._short_ticker(str(ticker or "").strip())


def _display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(_HERE).as_posix()
    except Exception:
        return str(path)


def _source_href(path: Any) -> str:
    """Rapor yolunu sonuç sayfasından açılabilir göreli URL'ye çevirir."""
    return _url_quote(str(path or "").strip().replace("\\", "/"), safe="/")


def _extract_json_payload(text: str) -> Optional[dict[str, Any]]:
    marker = "window.__SCREENER__"
    i = text.find(marker)
    if i < 0:
        return None
    j = text.find("{", i)
    if j < 0:
        return None
    try:
        obj, _end = json.JSONDecoder().raw_decode(text[j:])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _parse_table(text: str, table_id: str) -> list[dict[str, str]]:
    """HTML'deki <table id="..."> satırlarını başlık -> hücre metni sözlüğüne çevirir."""
    m = re.search(
        r'<table[^>]*\bid="' + re.escape(table_id) + r'"[^>]*>(.*?)</table>',
        text,
        flags=re.S | re.I,
    )
    if not m:
        return []
    table_html = m.group(1)
    headers = [_strip_tags(h) for h in re.findall(r"<th[^>]*>(.*?)</th>", table_html, flags=re.S | re.I)]
    if not headers:
        return []
    out: list[dict[str, str]] = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", table_html, flags=re.S | re.I):
        if re.search(r"<th[\s>]", tr, flags=re.I):
            continue
        cells = [_strip_tags(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S | re.I)]
        if not cells:
            continue
        row = {headers[i]: cells[i] if i < len(cells) else "" for i in range(len(headers))}
        out.append(row)
    return out


_SIGNAL_TABLE_FIELDS: dict[str, str] = {
    "Hisse": "ticker",
    "Kapanış": "close",
    "Sinyal Barı": "signal_time",
    "Hacim/SMA": "vol_ratio",
    "MOST": "most",
    "Exmov": "exmov",
    "SL (ZigZag Dip)": "sl",
    "SL (ZZBG Dip)": "sl",
    "Ref Tepe": "ref_high",
    "Ref R:R": "ref_rr",
    "Tepe Aşım %": "ext_pct",
    "Geri Çekilme (bar)": "pullback_age",
    "SL Mesafe %": "risk_pct",
    "MOST Mesafe %": "dist_most_pct",
    "Bar": "bars",
}
_FLOAT_FIELDS: tuple[str, ...] = (
    "close", "sl", "ref_high", "ref_rr", "vol_ratio", "risk_pct", "ext_pct", "pullback_age",
    "most", "exmov", "dist_most_pct", "bars",
)


def _canonical_scan_id(raw: Any, path: Optional[Path] = None) -> str:
    sid = str(raw or "").strip().lower()
    if sid in SCANNER_CONFIGS:
        return sid
    if path is not None and "_tarama2" in path.name.lower():
        return "tarama2"
    return "tarama1"


def _detect_scan(path: Path, payload: Optional[dict[str, Any]]) -> tuple[str, str, str]:
    """Raporun tarayıcı kimliğini (scan_id, scan_label, engine) belirler."""
    sid = _canonical_scan_id((payload or {}).get("scan_id"), path)
    engine = str((payload or {}).get("engine") or SCANNER_CONFIGS[sid].get("ENGINE") or "classic_pct").lower()
    label = str((payload or {}).get("scan_label") or SCAN_LABELS.get(sid, sid))
    return sid, label, engine


def _scan_params_from_payload(sp: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if isinstance(sp.get("params"), dict):
        params = dict(sp["params"])
    if isinstance(sp.get("params_by_tf"), dict) and sp["params_by_tf"]:
        params["params_by_tf"] = dict(sp["params_by_tf"])
    return params


def _normalize_item(
    item: dict[str, Any],
    tf: str,
    generated_at: str,
    report_name: str,
    params: dict[str, Any],
    scan_id: str = "tarama1",
    scan_label: str = "Tarama 1",
    engine: str = "classic_pct",
    report_path: str = "",
) -> Optional[dict[str, Any]]:
    ticker = _short_ticker(item.get("ticker"))
    sig_time = str(item.get("signal_time") or "").strip()
    if not ticker or not sig_time:
        return None
    rec: dict[str, Any] = {
        "ticker": ticker,
        "tf": tf,
        "kind": "signal",
        "signal_time": sig_time,
        "scan_id": scan_id,
        "scan_label": scan_label,
        "engine": engine,
        "report_generated_at": generated_at,
        "report_name": report_name,
        "report_path": report_path or report_name,
        "report_params": dict(params or {}),
    }
    for fld in _FLOAT_FIELDS:
        rec[fld] = _to_float(item.get(fld))
    if rec["bars"] is not None:
        rec["bars"] = int(round(rec["bars"]))
    return rec


def _report_generated_at(payload: Optional[dict[str, Any]], path: Path) -> str:
    if payload and payload.get("generated_at"):
        return str(payload["generated_at"])
    date_str, time_str = Tarama._report_stamp(path)
    return f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]} {time_str[:2]}:{time_str[2:4]}"


def _make_meta(
    path: Path,
    generated_at: str,
    scan_id: str,
    scan_label: str,
    engine: str,
    params: dict[str, Any],
    counts: dict[str, int],
    parse_mode: str,
    error: Optional[str] = None,
) -> dict[str, Any]:
    return {
        "name": path.name,
        "path": _display_path(path),
        "generated_at": generated_at,
        "scan_id": scan_id,
        "scan_label": scan_label,
        "engine": engine,
        "params": params,
        "counts": counts,
        "parse_mode": parse_mode,
        "error": error,
    }


def _details_to_records(
    details: Any,
    tf: str,
    path: Path,
    generated_at: str,
    params: dict[str, Any],
    scan_id: str,
    scan_label: str,
    engine: str,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(details, list):
        return out
    report_path = _display_path(path)
    for item in details:
        if not isinstance(item, dict):
            continue
        rec = _normalize_item(
            item, tf, generated_at, path.name, params,
            scan_id=scan_id, scan_label=scan_label, engine=engine,
            report_path=report_path,
        )
        if rec:
            out.append(rec)
    return out


def _html_signals_to_records(
    text: str,
    table_ids: list[str],
    tf: str,
    path: Path,
    generated_at: str,
    params: dict[str, Any],
    scan_id: str,
    scan_label: str,
    engine: str,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    report_path = _display_path(path)
    for table_id in table_ids:
        for row in _parse_table(text, table_id):
            item: dict[str, Any] = {}
            for col, value in row.items():
                fld = _SIGNAL_TABLE_FIELDS.get(col)
                if fld:
                    item[fld] = value
            rec = _normalize_item(
                item, tf, generated_at, path.name, params,
                scan_id=scan_id, scan_label=scan_label, engine=engine,
                report_path=report_path,
            )
            if rec:
                out.append(rec)
    return out


def extract_report(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Bir tarama raporundan güncel sinyal kayıtlarını çıkarır.

    Dönen: (meta listesi, kayıtlar). Birleşik raporda (gömülü JSON
    scans={tarama1, tarama2}) her profil için ayrı meta üretilir. Eski tekil
    raporlar (_tarama1 / _tarama2 / _tarama / tarama_raporu) tek meta üretir.
    Yalnızca güncel sinyaller (signal_details / signals-1d / signals-1h)
    okunur; recent_signals / recent-* listeleri kapsam dışıdır.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        meta = _make_meta(
            path, "", "tarama1", "Tarama 1", "classic_pct", {},
            {"1d_signal": 0, "1h_signal": 0}, "hata", f"okunamadı: {exc}",
        )
        return [meta], []
    payload = _extract_json_payload(text)
    generated_at = _report_generated_at(payload, path)
    empty_counts = {"1d_signal": 0, "1h_signal": 0}

    # 1) Birleşik rapor: gömülü JSON scans={scan_id: {...}}
    scans = payload.get("scans") if isinstance(payload, dict) else None
    if isinstance(scans, dict) and scans:
        metas: list[dict[str, Any]] = []
        records: list[dict[str, Any]] = []
        for sid_raw, sp in scans.items():
            if not isinstance(sp, dict):
                continue
            info = sp.get("info") if isinstance(sp.get("info"), dict) else {}
            if info and not any(
                bool((info.get(tf) or {}).get("ran")) for tf in ("1d", "1h")
            ):
                continue
            sid = _canonical_scan_id(sp.get("scan_id") or sid_raw, path)
            engine = str(
                sp.get("engine") or SCANNER_CONFIGS[sid].get("ENGINE") or "classic_pct"
            ).lower()
            label = str(sp.get("scan_label") or SCAN_LABELS.get(sid, sid))
            params = _scan_params_from_payload(sp)
            details = sp.get("signal_details") if isinstance(sp.get("signal_details"), dict) else {}
            counts = dict(empty_counts)
            for tf in ("1d", "1h"):
                recs = _details_to_records(
                    details.get(tf), tf, path, generated_at, params, sid, label, engine,
                )
                records.extend(recs)
                counts[f"{tf}_signal"] = len(recs)
            metas.append(_make_meta(
                path, generated_at, sid, label, engine, params, counts, "json",
            ))
        if metas:
            return metas, records

    # 2) Eski tekil rapor (JSON signal_details): scan_id rapordan veya dosya adından
    scan_id, scan_label, engine = _detect_scan(path, payload)
    params = _scan_params_from_payload(payload) if isinstance(payload, dict) else {}
    if isinstance(payload, dict) and isinstance(payload.get("signal_details"), dict):
        counts = dict(empty_counts)
        records = []
        for tf in ("1d", "1h"):
            recs = _details_to_records(
                payload["signal_details"].get(tf), tf, path, generated_at, params,
                scan_id, scan_label, engine,
            )
            records.extend(recs)
            counts[f"{tf}_signal"] = len(recs)
        meta = _make_meta(path, generated_at, scan_id, scan_label, engine, params, counts, "json")
        return [meta], records

    # 3) JSON'suz eski HTML: güncel sinyal tabloları (tekil veya birleşik tablo kimlikleri)
    metas = []
    all_records: list[dict[str, Any]] = []
    for sid in SCANNER_CONFIGS:
        s_cfg = SCANNER_CONFIGS[sid]
        s_label = str(s_cfg.get("SCAN_LABEL", sid))
        s_engine = str(s_cfg.get("ENGINE", "classic_pct")).lower()
        counts = dict(empty_counts)
        s_recs: list[dict[str, Any]] = []
        for tf in ("1d", "1h"):
            ids = [f"signals-{sid}-{tf}"]
            if sid == "tarama1":
                ids.append(f"signals-{tf}")
            recs = _html_signals_to_records(
                text, ids, tf, path, generated_at, {}, sid, s_label, s_engine,
            )
            s_recs.extend(recs)
            counts[f"{tf}_signal"] = len(recs)
        if s_recs or sid == scan_id:
            metas.append(_make_meta(
                path, generated_at, sid, s_label, s_engine, {}, counts, "html",
            ))
            all_records.extend(s_recs)
    if not metas:
        meta = _make_meta(
            path, generated_at, scan_id, scan_label, engine, params, dict(empty_counts), "boş",
        )
        return [meta], []
    return metas, all_records


def discover_reports(dirs: list[Path]) -> list[Path]:
    found: dict[str, Path] = {}
    for d in dirs:
        if d.is_file():
            if d.suffix.lower() in (".html", ".htm"):
                found[str(d.resolve())] = d
            continue
        if not d.is_dir():
            continue
        for p in sorted(d.iterdir()):
            if p.is_file() and REPORT_RE.search(p.name):
                found[str(p.resolve())] = p
    files = list(found.values())
    files.sort(key=lambda p: (Tarama._report_stamp(p), p.name))
    return files


def _dedupe_records(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(
        raw,
        key=lambda r: (str(r.get("report_generated_at") or ""), str(r.get("report_name") or "")),
    )
    by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for rec in ordered:
        key = (rec.get("scan_id", "tarama1"), rec["tf"], rec["ticker"], rec["signal_time"])
        src_name = str(rec.get("report_name") or "")
        src_path = str(rec.get("report_path") or src_name)
        ex = by_key.get(key)
        if ex is None:
            new = dict(rec)
            new["sources"] = [src_name]
            new["source_links"] = [{"name": src_name, "path": src_path}]
            new["conflicts"] = []
            by_key[key] = new
            continue
        if src_name not in ex["sources"]:
            ex["sources"].append(src_name)
            ex.setdefault("source_links", []).append({"name": src_name, "path": src_path})
        for fld in ("close", "sl"):
            a, b = ex.get(fld), rec.get(fld)
            if a is not None and b is not None and a != 0:
                if abs(b - a) / abs(a) > 0.005:
                    msg = f"{fld} raporlar arası fark: {a:.4f} → {b:.4f} ({rec['report_name']})"
                    if msg not in ex["conflicts"]:
                        ex["conflicts"].append(msg)
        if rec["kind"] == "signal" and ex["kind"] != "signal":
            srcs, links, confs = ex["sources"], ex.get("source_links", []), ex["conflicts"]
            new = dict(rec)
            new["sources"] = srcs
            new["source_links"] = links
            new["conflicts"] = confs
            by_key[key] = new
        elif rec["kind"] == ex["kind"]:
            for fld, val in rec.items():
                if fld in ("sources", "source_links", "conflicts"):
                    continue
                if val is not None:
                    ex[fld] = val
        else:
            for fld, val in rec.items():
                if fld in ("sources", "source_links", "conflicts", "kind"):
                    continue
                if ex.get(fld) is None and val is not None:
                    ex[fld] = val
    out = list(by_key.values())
    for r in out:
        r["conflicts"] = list(r.get("conflicts", []))
        r["source_links"] = [dict(s) for s in r.get("source_links", [])]
    out.sort(key=lambda r: (_dt_key(r["signal_time"]), r["tf"], r["ticker"]))
    return out


# =============================================================================
# 2) VERİ İNDİRME + DEĞERLENDİRME MOTORU
# =============================================================================

def _download_for_tf(
    tf: str,
    tickers: list[str],
    cfg: dict[str, Any],
    logger: logging.Logger,
    progress_cb: Optional[Any] = None,
) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    if not tickers:
        return {}, {}
    return Tarama.download_frames_with_cache(
        list(tickers), tf, cfg, logger,
        progress_cb=progress_cb, use_cache=bool(cfg.get("USE_CACHE", True)),
    )


def _build_context(df: pd.DataFrame, tf: str, cfg: dict[str, Any]) -> dict[str, Any]:
    n = len(df)
    close = df["Close"].to_numpy(dtype=np.float64)
    high = df["High"].to_numpy(dtype=np.float64)
    low = df["Low"].to_numpy(dtype=np.float64)
    open_ = df["Open"].to_numpy(dtype=np.float64)
    volume = df["Volume"].to_numpy(dtype=np.float64)

    exmov, most, cross_up = Tarama.compute_most(
        close, int(cfg["MOST_PERIOD"]), float(cfg["MOST_PERCENT"])
    )
    cross_down = np.zeros(n, dtype=bool)
    if n > 1:
        cross_down[1:] = (exmov[1:] < most[1:]) & (exmov[:-1] >= most[:-1])
    engine = str(cfg.get("ENGINE", "classic_pct")).lower()
    if engine == "zzbg":
        zp = cfg["ZZBG_PARAMS"][tf]
        last_high, last_low, paired_low = Tarama.compute_zigzag_zzbg(
            high, low, close,
            int(zp["depth"]), float(zp["deviation_ticks"]), int(zp["backstep"]),
        )
    elif engine == "classic_pct":
        last_high, last_low, paired_low = Tarama.compute_zigzag(high, low, float(cfg["ZIGZAG_DEV"]))
    else:
        raise ValueError(f"Bilinmeyen ENGINE: {engine}")
    vol_sma = (
        pd.Series(volume, dtype="float64")
        .rolling(window=int(cfg["VOL_MA_PERIOD"]), min_periods=int(cfg["VOL_MA_PERIOD"]))
        .mean()
        .to_numpy(dtype=np.float64)
    )
    signal_entry, bos_active, bos_age_arr, pullback_age_arr = Tarama.compute_signal_state(
        close, last_high, cross_up, cross_down
    )
    high52_pos = Tarama.compute_high52_pos(
        high, close,
        int(cfg.get("HIGH52_LOOKBACK", 252)),
        int(cfg.get("HIGH52_MIN_PERIODS", 60)),
    )
    trend_long = Tarama.compute_trend_long(close)
    rsi14 = Tarama.compute_rsi(close)
    atr14 = Tarama.compute_atr(high, low, close)
    with np.errstate(divide="ignore", invalid="ignore"):
        vol_ratio_arr = volume / vol_sma
        atr_pct = atr14 / close * 100.0
    score = Tarama.compute_score(trend_long, vol_ratio_arr, high52_pos, rsi14, atr_pct)

    idx_str = [Tarama._format_ts(ts, tf) for ts in df.index]
    idx_map: dict[str, int] = {}
    for pos, s in enumerate(idx_str):
        idx_map.setdefault(s, pos)
    return {
        "n": n, "open": open_, "high": high, "low": low, "close": close, "volume": volume,
        "exmov": exmov, "most": most, "cross_up": cross_up, "cross_down": cross_down,
        "last_high": last_high, "last_low": last_low, "sl_low": paired_low,
        "vol_sma": vol_sma,
        "signal_entry": signal_entry, "bos_active": bos_active,
        "bos_age": bos_age_arr, "pullback_age": pullback_age_arr,
        "high52_pos": high52_pos,
        "trend_long": trend_long, "rsi_14": rsi14, "atr": atr14, "atr_pct": atr_pct,
        "vol_ratio": vol_ratio_arr, "score": score,
        "idx_str": idx_str, "idx_map": idx_map,
    }


def _f(x: Any) -> Optional[float]:
    if x is None:
        return None
    try:
        v = float(x)
    except Exception:
        return None
    return v if math.isfinite(v) else None


def _fmt_ts_at(ctx: dict[str, Any], i: int) -> str:
    if 0 <= i < ctx["n"]:
        return ctx["idx_str"][i]
    return ""


def _evaluate_one(rec: dict[str, Any], ctx: Optional[dict[str, Any]], data_error: Optional[str], cfg: dict[str, Any]) -> dict[str, Any]:
    source_links = [dict(s) for s in rec.get("source_links", []) if isinstance(s, dict)]
    if not source_links:
        source_links = [
            {"name": str(name), "path": str(name)}
            for name in rec.get("sources", [])
        ]
    out: dict[str, Any] = {
        "ticker": rec["ticker"], "tf": rec["tf"], "signal_time": rec["signal_time"], "kind": rec.get("kind", "recent"),
        "scan_id": rec.get("scan_id", "tarama1"),
        "scan_label": rec.get("scan_label", SCAN_LABELS.get(rec.get("scan_id", "tarama1"), "Tarama 1")),
        "engine": rec.get("engine", str(cfg.get("ENGINE", "classic_pct")).lower()),
        "status": "VERI_YOK", "is_open": False, "is_closed": False, "is_filled": False,
        "report_close": _f(rec.get("close")), "report_sl": _f(rec.get("sl")),
        "report_ref_high": _f(rec.get("ref_high")), "report_ref_rr": _f(rec.get("ref_rr")),
        "report_vol_ratio": _f(rec.get("vol_ratio")), "report_risk_pct": _f(rec.get("risk_pct")),
        "eval_close": None, "eval_sl": None, "eval_ref_high": None, "eval_ref_rr": None,
        "eval_vol_ratio": None, "eval_risk_pct": None, "eval_signal_valid": None,
        "eval_high52_pos": None, "entry_filter_ok": None, "high52_pos": None,
        "eval_trend_long": None, "trend_long": None, "eval_rsi_14": None,
        "eval_atr_pct": None, "eval_score": None, "score": None,
        "entry_time": None, "entry_price": None, "sl_used": None, "risk_pct": None,
        "exit_time": None, "exit_price": None, "exit_reason": None,
        "pnl_pct": None, "r_mult": None, "holding_bars": None, "mfe_pct": None, "mae_pct": None,
        "h1": None, "h3": None, "h5": None, "h10": None, "h20": None,
        "vol_ratio": _f(rec.get("vol_ratio")), "ref_rr": _f(rec.get("ref_rr")),
        "ref_high": _f(rec.get("ref_high")), "sources": list(rec.get("sources", [])),
        "source_links": source_links,
        "note": "", "data_error": data_error, "bars_available": None,
        "data_start": None, "data_end": None,
    }
    notes: list[str] = list(rec.get("conflicts", []))
    engine = str(cfg.get("ENGINE", "classic_pct")).lower()
    param_cur: dict[str, float] = {
        "MOST_PERIOD": float(cfg["MOST_PERIOD"]),
        "MOST_PERCENT": float(cfg["MOST_PERCENT"]),
    }
    if engine == "zzbg":
        zp = cfg["ZZBG_PARAMS"][rec["tf"]]
        param_cur.update({
            "ZZBG_DEPTH": float(zp["depth"]),
            "ZZBG_DEVIATION_TICKS": float(zp["deviation_ticks"]),
            "ZZBG_BACKSTEP": float(zp["backstep"]),
        })
    else:
        param_cur["ZIGZAG_DEV"] = float(cfg["ZIGZAG_DEV"])
    rp = rec.get("report_params") or {}
    mism = []
    for k, cur in param_cur.items():
        if k in rp:
            try:
                if abs(float(rp[k]) - cur) > 1e-9:
                    mism.append(f"{k}={rp[k]} (güncel {cur:g})")
            except Exception:
                pass
    if engine == "zzbg":
        by_tf = rp.get("params_by_tf")
        if isinstance(by_tf, dict) and isinstance(by_tf.get(rec["tf"]), dict):
            for rk, cur_k in (
                ("depth", "ZZBG_DEPTH"), ("deviation_ticks", "ZZBG_DEVIATION_TICKS"),
                ("backstep", "ZZBG_BACKSTEP"),
            ):
                if rk in by_tf[rec["tf"]]:
                    try:
                        if abs(float(by_tf[rec["tf"]][rk]) - param_cur[cur_k]) > 1e-9:
                            mism.append(f"{rk}={by_tf[rec['tf']][rk]} (güncel {param_cur[cur_k]:g})")
                    except Exception:
                        pass
    if mism:
        notes.append("Rapor farklı parametrelerle üretilmiş: " + ", ".join(mism))

    if ctx is None:
        out["note"] = "; ".join(notes + [data_error or "veri yok"])
        return out

    out["bars_available"] = ctx["n"]
    out["data_start"] = ctx["idx_str"][0] if ctx["n"] else None
    out["data_end"] = ctx["idx_str"][-1] if ctx["n"] else None
    j = ctx["idx_map"].get(rec["signal_time"])
    if j is None:
        msg = f"sinyal barı veri penceresinde bulunamadı (veri: {out['data_start']} – {out['data_end']})"
        out["note"] = "; ".join(notes + [msg])
        return out

    params = cfg
    close_j = float(ctx["close"][j])
    sl_j = _f(ctx["sl_low"][j])
    ref_j = _f(ctx["last_high"][j])
    vol_sma_j = _f(ctx["vol_sma"][j])
    vol_ratio_j = float(ctx["volume"][j] / vol_sma_j) if (vol_sma_j and vol_sma_j > 0) else None
    # Yapısal SL şartı: onaylı tepeyi oluşturan yükselişin dibi mevcut ve
    # girişin altında (başka eleme filtresi yok).
    levels_ok_close = bool(sl_j is not None and close_j > 0.0 and sl_j < close_j)
    rr_close = (
        (ref_j - close_j) / (close_j - sl_j)
        if (levels_ok_close and ref_j is not None and ref_j > close_j)
        else float("nan")
    )
    risk_close = ((close_j - sl_j) / close_j * 100.0) if (sl_j is not None and close_j > 0) else None
    ext_close = ((close_j / ref_j - 1.0) * 100.0) if (ref_j is not None and ref_j > 0 and close_j > 0) else None
    high52_j = _f(ctx["high52_pos"][j]) if "high52_pos" in ctx else None
    rules = Tarama.tf_strategy(params, rec["tf"])
    scan_id = str(rec.get("scan_id", "tarama1"))
    entry_scans = tuple(str(x) for x in (rules.get("entry_scans") or ()))
    entry_scan_ok = bool(rules) and scan_id in entry_scans
    hmin_raw = rules.get("entry_high52_min")
    high52_min = float(hmin_raw) if hmin_raw is not None else None
    trend_j = _f(ctx["trend_long"][j]) if "trend_long" in ctx else None
    rsi_j = _f(ctx["rsi_14"][j]) if "rsi_14" in ctx else None
    atr_pct_j = _f(ctx["atr_pct"][j]) if "atr_pct" in ctx else None
    score_arr = ctx.get("score")
    score_j = int(score_arr[j]) if (score_arr is not None and j < len(score_arr)) else None
    high52_ok = (high52_min is None) or (high52_j is not None and high52_j >= high52_min)
    filter_ok = bool(
        entry_scan_ok
        and high52_ok
        and (not bool(rules.get("entry_trend_long")) or (trend_j is not None and trend_j == 1.0))
    )
    signal_valid_now = bool(ctx["signal_entry"][j] and levels_ok_close and filter_ok)

    out.update({
        "eval_close": close_j, "eval_sl": sl_j, "eval_ref_high": ref_j,
        "eval_ref_rr": _f(rr_close), "eval_vol_ratio": _f(vol_ratio_j),
        "eval_risk_pct": _f(risk_close), "eval_signal_valid": signal_valid_now,
        "eval_high52_pos": high52_j, "entry_filter_ok": filter_ok, "high52_pos": high52_j,
        "eval_trend_long": trend_j, "trend_long": trend_j,
        "eval_rsi_14": rsi_j, "eval_atr_pct": atr_pct_j,
        "eval_score": score_j, "score": score_j,
    })

    # Rapor değerleriyle karşılaştırma notları (fiyat düzeltmesi / revizyon)
    rc = out["report_close"]
    if rc is not None and rc > 0 and close_j > 0:
        diff = abs(close_j - rc) / rc * 100.0
        if diff > 0.5:
            notes.append(f"Rapor kapanışı {rc:.2f}, güncel seri {close_j:.2f} (fark %{diff:.2f}; fiyat düzeltmesi olabilir)")
    rs = out["report_sl"]
    if rs is not None and sl_j is not None and rs > 0:
        diff = abs(sl_j - rs) / rs * 100.0
        if diff > 1.0:
            notes.append(f"Rapor SL {rs:.2f}, güncel seri SL {sl_j:.2f} (fark %{diff:.2f})")
    rh = out["report_ref_high"]
    if rh is not None and ref_j is not None and rh > 0:
        diff = abs(ref_j - rh) / rh * 100.0
        if diff > 1.0:
            notes.append(f"Rapor Ref Tepe {rh:.2f}, güncel seri {ref_j:.2f} (fark %{diff:.2f})")
    if not filter_ok:
        filt_reasons: list[str] = []
        if not entry_scan_ok:
            filt_reasons.append(
                f"bu dilimde giriş yalnızca {Tarama._scan_desc(rules)} kayıtlarında (bu kayıt {scan_id})"
            )
        if high52_min is not None:
            if high52_j is None:
                filt_reasons.append("52H % hesaplanamadı (yeterli geçmiş yok)")
            elif high52_j < high52_min:
                filt_reasons.append(f"52H %{high52_j:.1f} < %{high52_min:g}")
        if bool(rules.get("entry_trend_long")) and not (trend_j is not None and trend_j == 1.0):
            if trend_j is None:
                filt_reasons.append("SMA50/SMA200 hesaplanamadı (yeterli geçmiş yok)")
            else:
                filt_reasons.append("SMA50 ≤ SMA200 (trend_long=0)")
        notes.append("Giriş filtresi dışı: " + "; ".join(filt_reasons or ["kural sağlanmıyor"]))
    if not signal_valid_now:
        reason = []
        if not bool(ctx["signal_entry"][j]):
            reason.append("signal_entry yok")
        if not levels_ok_close:
            reason.append("SL seviyesi geçersiz (tepeyi oluşturan yükselişin onaylı dibi yok veya girişin altında değil)")
        if not filter_ok:
            reason.append("giriş filtresi sağlanmıyor (" + Tarama._entry_desc(rules) + ")")
        notes.append("Güncel seride sinyal doğrulanamadı (" + ", ".join(reason) + ")")

    # Değerlendirmede kullanılacak seviyeler: güncel seri; yoksa rapor (ölçek uyuyorsa)
    sl_used = sl_j
    ref_used = ref_j
    if sl_used is None:
        if rs is not None and (rc is None or rc <= 0 or abs(close_j - rc) / rc <= 0.02):
            sl_used = rs
            notes.append("SL güncel seride yok; rapor SL değeri kullanıldı")
    if ref_used is None and rh is not None and (rc is None or rc <= 0 or abs(close_j - rc) / rc <= 0.02):
        ref_used = rh
    out["sl_used"] = sl_used

    n = ctx["n"]
    # Giriş: sinyal barının kapanışından (close).
    entry_idx = j
    fill = close_j
    out["entry_time"] = _fmt_ts_at(ctx, entry_idx)
    out["entry_price"] = _f(fill)
    out["risk_pct"] = _f((fill - sl_used) / fill * 100.0) if (sl_used is not None and fill > 0) else None

    if sl_used is None:
        out["status"] = "GECERSIZ"
        notes.append("SL seviyesi yok; giriş geçersiz")
        out["note"] = "; ".join(notes)
        return out
    if not (sl_used < fill):
        out["status"] = "GECERSIZ"
        notes.append(f"Giriş seviyeleri geçersiz: giriş {fill:.2f} ≤ SL {sl_used:.2f}")
        out["note"] = "; ".join(notes)
        return out

    # Strateji sonucu: giriş sinyal barı kapanışından; çıkış kuralı zaman
    # dilimine göre değişir (backtest _sim_be / _sim_atr_trail ile aynı):
    #   1d (be): High >= giriş + 1.5R olunca BE tetiklenir; sonra Close < SL → SL,
    #            BE tetiklendiyse Close <= giriş → BE, MOST aşağı → MOST_DOWN.
    #   1h (atr_trail): +1R'de iz takip devreye girer; stop = max(SL, giriş,
    #            en yüksek - 2.5×ATR(14)); sonra Close < SL → SL, stop altı → TRAIL,
    #            MOST aşağı → MOST_DOWN.
    close = ctx["close"]
    high = ctx["high"]
    cross_down = ctx["cross_down"]
    risk = fill - sl_used
    exit_idx: Optional[int] = None
    reason: Optional[str] = None
    mode = str(rules.get("exit", "be"))
    if mode == "atr_trail":
        trigger_r = float(rules.get("atr_trail_trigger_r", 1.0))
        k_atr = float(rules.get("atr_trail_k", 2.5))
        atr_arr = ctx.get("atr")
        if atr_arr is None:
            atr_arr = np.full(n, np.nan, dtype=np.float64)
        armed = False
        highest = float(high[entry_idx]) if np.isfinite(high[entry_idx]) else fill
        stop = sl_used
        for i in range(entry_idx + 1, n):
            hi_i = float(high[i]) if np.isfinite(high[i]) else fill
            if hi_i > highest:
                highest = hi_i
            if not armed and hi_i >= fill + trigger_r * risk:
                armed = True
            if armed:
                a_i = float(atr_arr[i]) if (np.isfinite(atr_arr[i]) and atr_arr[i] > 0) else 0.0
                stop = max(stop, fill, highest - k_atr * a_i)
            c_i = float(close[i])
            if c_i < sl_used:
                exit_idx, reason = i, "SL"
                break
            if armed and c_i <= stop:
                exit_idx, reason = i, "TRAIL"
                break
            if bool(cross_down[i]):
                exit_idx, reason = i, "MOST_DOWN"
                break
    else:
        trigger_r = float(rules.get("breakeven_trigger_r", 1.5))
        be_trigger = fill + trigger_r * risk
        armed = False
        for i in range(entry_idx + 1, n):
            if not armed and float(high[i]) >= be_trigger:
                armed = True
            c_i = float(close[i])
            if c_i < sl_used:
                exit_idx, reason = i, "SL"
                break
            if armed and c_i <= fill:
                exit_idx, reason = i, "BE"
                break
            if bool(cross_down[i]):
                exit_idx, reason = i, "MOST_DOWN"
                break
    is_open = exit_idx is None
    if is_open:
        status = "ACIK"
        end_idx = n - 1
        exit_price = float(close[end_idx])
    else:
        status = reason or "ACIK"
        end_idx = int(exit_idx)
        exit_price = float(close[end_idx])
    out["status"] = status
    out["is_open"] = bool(status == "ACIK")
    out["is_closed"] = bool(status in ("SL", "MOST_DOWN", "BE", "TRAIL"))
    out["is_filled"] = bool(out["is_open"] or out["is_closed"])
    out["exit_reason"] = "ACIK" if out["is_open"] else status
    out["exit_time"] = _fmt_ts_at(ctx, end_idx)
    out["exit_price"] = _f(exit_price)
    out["holding_bars"] = int(end_idx - entry_idx)
    out["pnl_pct"] = _f((exit_price / fill - 1.0) * 100.0)
    out["r_mult"] = _f((exit_price - fill) / (fill - sl_used)) if (fill - sl_used) > 0 else None

    hi_slice = ctx["high"][entry_idx + 1:end_idx + 1]
    lo_slice = ctx["low"][entry_idx + 1:end_idx + 1]
    if hi_slice.size:
        out["mfe_pct"] = _f((float(np.max(hi_slice)) / fill - 1.0) * 100.0)
        out["mae_pct"] = _f((float(np.min(lo_slice)) / fill - 1.0) * 100.0)
    h_list = HORIZONS[rec["tf"]]
    for key, k in zip(HORIZON_KEYS, h_list):
        pos = entry_idx + k
        if pos < n:
            out[key] = _f((float(close[pos]) / fill - 1.0) * 100.0)
        else:
            out[key] = None
    if out["is_open"]:
        notes.append("Pozisyon açık; P/L son kapanmış barın kapanışına göre")
    out["note"] = "; ".join(notes)
    return out


def evaluate_records(
    records: list[dict[str, Any]], cfg: dict[str, Any], logger: logging.Logger
) -> list[dict[str, Any]]:
    progress = Tarama._ProgressLine()
    tfs = [tf for tf in ("1d", "1h") if any(r["tf"] == tf for r in records)]
    frames_by_tf: dict[str, dict[str, pd.DataFrame]] = {}
    errors_by_tf: dict[str, dict[str, str]] = {}

    stage_download_end = 72.0
    tfs_sorted = list(tfs)
    for idx_tf, tf in enumerate(tfs_sorted):
        tickers = sorted({r["ticker"] + ".IS" if not r["ticker"].endswith(".IS") else r["ticker"] for r in records if r["tf"] == tf})
        lo = stage_download_end * idx_tf / max(1, len(tfs_sorted))
        hi = stage_download_end * (idx_tf + 1) / max(1, len(tfs_sorted))

        def _cb(done: int, total: int, _tf: str = tf, _lo: float = lo, _hi: float = hi) -> None:
            progress.update(_lo + (_hi - _lo) * (done / max(1, total)), f"{_tf} veri indirme {done}/{total}")

        logger.info("[%s] veri indiriliyor: %d ticker", tf, len(tickers))
        frames, errs = _download_for_tf(tf, tickers, cfg, logger, progress_cb=_cb)
        frames_by_tf[tf] = frames
        errors_by_tf[tf] = errs
        logger.info("[%s] indirilen: %d/%d", tf, len(frames), len(tickers))

    # Bağlamları kur (indikatörler + zaman haritası) — tarayıcı ailesi başına ayrı motor
    contexts: dict[tuple[str, str, str], tuple[Optional[dict[str, Any]], Optional[str]]] = {}
    all_scans = sorted({
        (r.get("scan_id", "tarama1"), r["tf"], r["ticker"]) for r in records
    })
    n_ctx = len(all_scans)
    for k, (scan_id, tf, ticker) in enumerate(all_scans, start=1):
        scan_cfg = SCANNER_CONFIGS.get(scan_id, SCANNER_CONFIGS["tarama1"])
        full = ticker if ticker.endswith(".IS") else ticker + ".IS"
        frames = frames_by_tf.get(tf, {})
        errs = errors_by_tf.get(tf, {})
        raw_df = frames.get(full)
        if raw_df is None:
            err = errs.get(full)
            msg = f"indirme hatası: {err}" if err else "veri yok"
            contexts[(scan_id, tf, ticker)] = (None, msg)
        else:
            interval = str(scan_cfg["TIMEFRAMES"][tf]["interval"])
            try:
                df = Tarama._drop_partial_last_bar(raw_df, interval)
                if len(df) == 0:
                    contexts[(scan_id, tf, ticker)] = (None, "veri yok")
                else:
                    contexts[(scan_id, tf, ticker)] = (_build_context(df, tf, scan_cfg), None)
            except Exception as exc:
                contexts[(scan_id, tf, ticker)] = (None, f"değerlendirme hazırlık hatası: {exc}")
        if k % 10 == 0 or k == n_ctx:
            progress.update(stage_download_end + 8.0 * k / max(1, n_ctx), f"indikatörler {k}/{n_ctx}")

    results: list[dict[str, Any]] = []
    total = max(1, len(records))
    for k, rec in enumerate(records, start=1):
        scan_id = rec.get("scan_id", "tarama1")
        scan_cfg = SCANNER_CONFIGS.get(scan_id, SCANNER_CONFIGS["tarama1"])
        ctx, derr = contexts.get((scan_id, rec["tf"], rec["ticker"]), (None, "veri yok"))
        try:
            out = _evaluate_one(rec, ctx, derr, scan_cfg)
        except Exception as exc:
            logger.warning("Değerlendirme hatası %s %s %s: %s", rec["tf"], rec["ticker"], rec["signal_time"], exc)
            out = _evaluate_one(rec, None, f"değerlendirme hatası: {exc}", scan_cfg)
        results.append(out)
        if k % 5 == 0 or k == total:
            progress.update(80.0 + 20.0 * k / total, f"sinyaller değerlendiriliyor {k}/{total}")
    for out in results:
        if out.get("vol_ratio") is None:
            out["vol_ratio"] = out.get("eval_vol_ratio")
        if out.get("risk_pct") is None:
            out["risk_pct"] = out.get("eval_risk_pct") if out.get("eval_risk_pct") is not None else out.get("report_risk_pct")
        if out.get("ref_rr") is None:
            out["ref_rr"] = out.get("eval_ref_rr")
        if out.get("ref_high") is None:
            out["ref_high"] = out.get("eval_ref_high")
    progress.finish(f"değerlendirme bitti · {len(results)} sinyal")
    return results


# =============================================================================
# 3) ÖZET METRİKLER + TABLO VERİLERİ
# =============================================================================

def _finite(vals: list[Optional[float]]) -> list[float]:
    return [float(v) for v in vals if v is not None and math.isfinite(float(v))]


def _mean(vals: list[Optional[float]]) -> Optional[float]:
    xs = _finite(vals)
    return float(sum(xs) / len(xs)) if xs else None


def _median(vals: list[Optional[float]]) -> Optional[float]:
    xs = _finite(vals)
    return float(statistics.median(xs)) if xs else None


def _tf_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    filled = [r for r in records if r.get("is_filled")]
    closed = [r for r in filled if r.get("is_closed")]
    opened = [r for r in filled if r.get("is_open")]
    pnls = _finite([r.get("pnl_pct") for r in filled])
    winners = [r for r in filled if r.get("pnl_pct") is not None and r["pnl_pct"] > 0]
    losers = [r for r in filled if r.get("pnl_pct") is not None and r["pnl_pct"] < 0]
    best = max(filled, key=lambda r: r.get("pnl_pct") if r.get("pnl_pct") is not None else -1e18) if filled else None
    worst = min(filled, key=lambda r: r.get("pnl_pct") if r.get("pnl_pct") is not None else 1e18) if filled else None

    def _brief(r: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if r is None:
            return None
        return {
            "ticker": r["ticker"], "tf": r["tf"], "signal_time": r["signal_time"],
            "pnl_pct": r.get("pnl_pct"), "status": r.get("status"),
        }

    denom = len(winners) + len(losers)
    return {
        "total": len(records),
        "filled": len(filled),
        "closed": len(closed),
        "open": len(opened),
        "pending": sum(1 for r in records if r.get("status") == "BEKLIYOR"),
        "invalid": sum(1 for r in records if r.get("status") == "GECERSIZ"),
        "nodata": sum(1 for r in records if r.get("status") == "VERI_YOK"),
        "winners": len(winners),
        "losers": len(losers),
        "flat": len(filled) - len(winners) - len(losers),
        "win_rate": (len(winners) / denom * 100.0) if denom else None,
        "avg_return": (sum(pnls) / len(pnls)) if pnls else None,
        "median_return": float(statistics.median(pnls)) if pnls else None,
        "avg_r": _mean([r.get("r_mult") for r in filled]),
        "median_r": _median([r.get("r_mult") for r in filled]),
        "exit_sl": sum(1 for r in filled if r.get("status") == "SL"),
        "exit_most": sum(1 for r in filled if r.get("status") == "MOST_DOWN"),
        "exit_be": sum(1 for r in filled if r.get("status") == "BE"),
        "exit_trail": sum(1 for r in filled if r.get("status") == "TRAIL"),
        "best": _brief(best),
        "worst": _brief(worst),
    }


def compute_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    overall = _tf_metrics(records)
    by_tf = {
        tf: _tf_metrics([r for r in records if r["tf"] == tf])
        for tf in ("1d", "1h")
    }
    by_scan: dict[str, Any] = {}
    for scan_id in ("tarama1", "tarama2"):
        srecs = [r for r in records if r.get("scan_id", "tarama1") == scan_id]
        by_scan[scan_id] = {
            "label": SCAN_LABELS.get(scan_id, scan_id),
            "engine": SCANNER_CONFIGS.get(scan_id, {}).get("ENGINE", "classic_pct"),
            "overall": _tf_metrics(srecs),
            "by_tf": {
                tf: _tf_metrics([r for r in srecs if r["tf"] == tf])
                for tf in ("1d", "1h")
            },
        }
    return {"overall": overall, "by_tf": by_tf, "by_scan": by_scan}


def ticker_summary(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    agg: dict[str, dict[str, Any]] = {}
    for r in records:
        a = agg.setdefault(r["ticker"], {
            "ticker": r["ticker"], "n": 0, "filled": 0, "closed": 0, "open": 0,
            "winners": 0, "losers": 0, "pnls": [], "rs": [], "td": 0, "th": 0,
        })
        a["n"] += 1
        if r["tf"] == "1d":
            a["td"] += 1
        else:
            a["th"] += 1
        if r.get("is_filled"):
            a["filled"] += 1
            if r.get("is_closed"):
                a["closed"] += 1
            if r.get("is_open"):
                a["open"] += 1
            if r.get("pnl_pct") is not None:
                a["pnls"].append(r["pnl_pct"])
                if r["pnl_pct"] > 0:
                    a["winners"] += 1
                elif r["pnl_pct"] < 0:
                    a["losers"] += 1
            if r.get("r_mult") is not None:
                a["rs"].append(r["r_mult"])
    out = []
    for a in agg.values():
        denom = a["winners"] + a["losers"]
        out.append({
            "ticker": a["ticker"], "n": a["n"], "filled": a["filled"], "closed": a["closed"],
            "open": a["open"], "winners": a["winners"], "losers": a["losers"],
            "win_rate": (a["winners"] / denom * 100.0) if denom else None,
            "avg_pnl": _mean(a["pnls"]), "avg_r": _mean(a["rs"]),
            "best_pnl": max(a["pnls"]) if a["pnls"] else None,
            "worst_pnl": min(a["pnls"]) if a["pnls"] else None,
            "td": a["td"], "th": a["th"],
        })
    out.sort(key=lambda x: (-(x["avg_pnl"] if x["avg_pnl"] is not None else -1e18), -x["n"], x["ticker"]))
    return out


# =============================================================================
# 4) GRAFİKLER — tek dosya, inline SVG (harici CDN yok)
# =============================================================================

def _svg(w: int, h: int, body: str) -> str:
    return (
        f'<svg class="chart-svg" viewBox="0 0 {w} {h}" preserveAspectRatio="xMidYMid meet" '
        f'role="img" xmlns="http://www.w3.org/2000/svg">{body}</svg>'
    )


def _chart_empty(msg: str = "Veri yok") -> str:
    return f'<div class="chart-empty">{_esc(msg)}</div>'


def _fmt(v: Any, d: int = 2) -> str:
    if v is None:
        return "—"
    try:
        f = float(v)
    except Exception:
        return "—"
    if not math.isfinite(f):
        return "—"
    return f"{f:,.{d}f}"


def _fmt_signed(v: Any, d: int = 2, suffix: str = "") -> str:
    if v is None:
        return "—"
    try:
        f = float(v)
    except Exception:
        return "—"
    if not math.isfinite(f):
        return "—"
    return f"{f:+.{d}f}{suffix}"


def _range(vals: list[Any], include_zero: bool = False, pad_frac: float = 0.08) -> tuple[float, float]:
    xs: list[float] = []
    for v in vals:
        if v is None:
            continue
        try:
            f = float(v)
        except Exception:
            continue
        if math.isfinite(f):
            xs.append(f)
    if not xs:
        return (-1.0, 1.0)
    lo, hi = min(xs), max(xs)
    if include_zero:
        lo = min(lo, 0.0)
        hi = max(hi, 0.0)
    if hi - lo < 1e-9:
        d = max(abs(hi) * 0.1, 1.0)
        lo, hi = lo - d, hi + d
    span = hi - lo
    return lo - span * pad_frac, hi + span * pad_frac


def _chart_cumulative(records: list[dict[str, Any]]) -> str:
    W, H = 720, 270
    pl, pr, pt, pb = 58, 18, 30, 38
    colors = {"1d": "var(--acc)", "1h": "var(--warn)"}
    groups: list[tuple[str, list[tuple[pd.Timestamp, float, dict[str, Any]]]]] = []
    all_ts: list[pd.Timestamp] = []
    for tf in ("1d", "1h"):
        pts = sorted(
            [r for r in records if r["tf"] == tf and r.get("is_filled") and r.get("pnl_pct") is not None],
            key=lambda r: _dt_key(r["signal_time"]),
        )
        if not pts:
            continue
        acc = 0.0
        series: list[tuple[pd.Timestamp, float, dict[str, Any]]] = []
        for i, r in enumerate(pts):
            acc += float(r["pnl_pct"])
            y = acc / (i + 1)
            ts = _dt_key(r["signal_time"])
            all_ts.append(ts)
            series.append((ts, y, r))
        groups.append((tf, series))
    if not groups:
        return _chart_empty()
    tmin, tmax = min(all_ts), max(all_ts)
    ys = [y for _, s in groups for _, y, _ in s]
    lo, hi = _range(ys)
    plot_w = W - pl - pr
    plot_h = H - pt - pb

    def X(ts: pd.Timestamp) -> float:
        if tmax == tmin:
            return pl + plot_w / 2.0
        return pl + (ts - tmin).total_seconds() / (tmax - tmin).total_seconds() * plot_w

    def Y(v: float) -> float:
        return pt + (hi - v) / (hi - lo) * plot_h

    parts: list[str] = []
    for k in range(5):
        v = lo + (hi - lo) * k / 4.0
        y = Y(v)
        parts.append(f'<line x1="{pl}" y1="{y:.1f}" x2="{W - pr}" y2="{y:.1f}" stroke="var(--svg-grid)" stroke-width="1"/>')
        parts.append(f'<text x="{pl - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="10" fill="var(--svg-muted)">{v:.2f}%</text>')
    if lo < 0 < hi:
        y0 = Y(0.0)
        parts.append(f'<line x1="{pl}" y1="{y0:.1f}" x2="{W - pr}" y2="{y0:.1f}" stroke="var(--svg-zero)" stroke-dasharray="3 3"/>')
    for frac, anchor in ((0.0, "start"), (0.5, "middle"), (1.0, "end")):
        if tmax == tmin:
            label = tmin.strftime("%Y-%m-%d")
        else:
            label = (tmin + (tmax - tmin) * frac).strftime("%Y-%m-%d")
        x = pl + plot_w * frac
        parts.append(f'<text x="{x:.1f}" y="{H - pb + 18}" text-anchor="{anchor}" font-size="10" fill="var(--svg-muted)">{label}</text>')
    lx = pl
    for tf, series in groups:
        col = colors[tf]
        if len(series) > 1:
            pts_str = " ".join(f"{X(ts):.1f},{Y(y):.1f}" for ts, y, _ in series)
            parts.append(f'<polyline fill="none" stroke="{col}" stroke-width="2" points="{pts_str}"/>')
        for ts, y, r in series:
            cx, cy = X(ts), Y(y)
            title = f'{r["ticker"]} {tf} · {r["signal_time"]} · ort {y:.2f}%'
            parts.append(
                f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3" fill="{col}" stroke="var(--bg)" stroke-width="0.6">'
                f'<title>{_esc(title)}</title></circle>'
            )
        parts.append(f'<rect x="{lx}" y="8" width="10" height="10" rx="2" fill="{col}"/>')
        parts.append(f'<text x="{lx + 15}" y="17" font-size="11" fill="var(--svg-text)">{tf} ({len(series)})</text>')
        lx += 82
    return _svg(W, H, "".join(parts))


def _chart_hist(records: list[dict[str, Any]]) -> str:
    vals = [float(r["pnl_pct"]) for r in records if r.get("is_filled") and r.get("pnl_pct") is not None]
    if not vals:
        return _chart_empty()
    W, H = 720, 250
    pl, pr, pt, pb = 54, 16, 24, 38
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-9:
        lo, hi = lo - 1.0, hi + 1.0
    nb = max(5, min(12, int(math.sqrt(len(vals))) + 4))
    counts, edges = np.histogram(vals, bins=nb)
    maxc = int(max(counts)) if counts.size else 1
    if maxc <= 0:
        maxc = 1
    plot_w = W - pl - pr
    plot_h = H - pt - pb

    def Y(c: float) -> float:
        return pt + (maxc - c) / maxc * plot_h

    parts: list[str] = []
    yticks = sorted(set(int(round(maxc * k / 4.0)) for k in range(5)))
    for t in yticks:
        y = Y(t)
        parts.append(f'<line x1="{pl}" y1="{y:.1f}" x2="{W - pr}" y2="{y:.1f}" stroke="var(--svg-grid)" stroke-width="1"/>')
        parts.append(f'<text x="{pl - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="10" fill="var(--svg-muted)">{t}</text>')
    bw = plot_w / nb
    for i in range(nb):
        c = int(counts[i])
        a, b = float(edges[i]), float(edges[i + 1])
        center = (a + b) / 2.0
        col = "var(--good)" if center >= 0 else "var(--bad)"
        x = pl + i * bw + 1.0
        w = max(1.0, bw - 2.0)
        y_top = Y(c)
        y_zero = Y(0.0)
        h = max(0.0, y_zero - y_top)
        if c > 0:
            title = f"{a:.2f}% ile {b:.2f}% arası: {c} sinyal"
            parts.append(
                f'<rect x="{x:.1f}" y="{y_top:.1f}" width="{w:.1f}" height="{h:.1f}" rx="2" fill="{col}" fill-opacity="0.82">'
                f'<title>{_esc(title)}</title></rect>'
            )
            if c == maxc or bw > 26:
                parts.append(f'<text x="{x + w / 2:.1f}" y="{y_top - 4:.1f}" text-anchor="middle" font-size="9.5" fill="var(--svg-text)">{c}</text>')
    for val, anchor in ((lo, "start"), (0.0, "middle"), (hi, "end")):
        if lo <= val <= hi:
            if val == 0.0 and not (lo < 0 < hi):
                continue
            x = pl + (val - lo) / (hi - lo) * plot_w
            parts.append(f'<text x="{x:.1f}" y="{H - pb + 18}" text-anchor="{anchor}" font-size="10" fill="var(--svg-muted)">{val:.1f}%</text>')
    return _svg(W, H, "".join(parts))


def _chart_donut(records: list[dict[str, Any]]) -> str:
    filled = [r for r in records if r.get("is_filled")]
    cats = [
        ("Kârla kapanan", sum(1 for r in filled if r.get("is_closed") and (r.get("pnl_pct") or 0) > 0), "var(--good)"),
        ("Zararla kapanan", sum(1 for r in filled if r.get("is_closed") and (r.get("pnl_pct") or 0) < 0), "var(--bad)"),
        ("Açık (kârda)", sum(1 for r in filled if r.get("is_open") and (r.get("pnl_pct") or 0) > 0), "var(--acc)"),
        ("Açık (zararda)", sum(1 for r in filled if r.get("is_open") and (r.get("pnl_pct") or 0) < 0), "var(--warn)"),
        ("Başabaş", sum(1 for r in filled if (r.get("pnl_pct") or 0) == 0), "var(--svg-flat)"),
        ("Bekliyor", sum(1 for r in records if r.get("status") == "BEKLIYOR"), "var(--svg-muted)"),
        ("Geçersiz / veri yok", sum(1 for r in records if r.get("status") in ("GECERSIZ", "VERI_YOK")), "var(--svg-faint)"),
    ]
    total = sum(c for _, c, _ in cats)
    if total <= 0:
        return _chart_empty()
    W, H = 520, 252
    cx, cy, r, sw = 128, 126, 78, 28
    C = 2.0 * math.pi * r
    parts: list[str] = []
    offset = 0.0
    for label, count, col in cats:
        if count <= 0:
            continue
        frac = count / total
        seg = frac * C
        title = f"{label}: {count} (%{frac * 100:.1f})"
        parts.append(
            f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{col}" stroke-width="{sw}" '
            f'stroke-dasharray="{seg:.3f} {C - seg:.3f}" stroke-dashoffset="{-offset:.3f}" '
            f'transform="rotate(-90 {cx} {cy})"><title>{_esc(title)}</title></circle>'
        )
        offset += seg
    parts.append(f'<text x="{cx}" y="{cy - 2}" text-anchor="middle" font-size="28" font-weight="700" fill="var(--svg-strong)">{total}</text>')
    parts.append(f'<text x="{cx}" y="{cy + 19}" text-anchor="middle" font-size="11" fill="var(--svg-muted)">sinyal</text>')
    ly = 44
    for label, count, col in cats:
        if count <= 0:
            continue
        parts.append(f'<rect x="272" y="{ly - 9}" width="11" height="11" rx="2" fill="{col}"/>')
        parts.append(f'<text x="290" y="{ly}" font-size="11.5" fill="var(--svg-text)">{_esc(label)}</text>')
        parts.append(f'<text x="{W - 16}" y="{ly}" text-anchor="end" font-size="11.5" fill="var(--svg-strong)" font-weight="600">{count}</text>')
        ly += 24
    return _svg(W, H, "".join(parts))


def _chart_horizons(records: list[dict[str, Any]]) -> str:
    W, H = 720, 260
    pl, pr, pt, pb = 54, 16, 34, 38
    keys = list(HORIZON_KEYS)
    labels = ["+1 bar", "+3 bar", "+5 bar", "+10 bar", "+20b (1h:+24)"]
    colors = {"1d": "var(--acc)", "1h": "var(--warn)"}
    tfs: list[str] = []
    means: dict[str, list[Optional[float]]] = {}
    for tf in ("1d", "1h"):
        filled = [r for r in records if r["tf"] == tf and r.get("is_filled")]
        vals: list[Optional[float]] = []
        for k in keys:
            xs = _finite([r.get(k) for r in filled])
            vals.append(sum(xs) / len(xs) if xs else None)
        if any(v is not None for v in vals):
            tfs.append(tf)
            means[tf] = vals
    if not tfs:
        return _chart_empty()
    flat = [v for tf in tfs for v in means[tf] if v is not None]
    lo, hi = _range(flat, include_zero=True)
    plot_w = W - pl - pr
    plot_h = H - pt - pb

    def Y(v: float) -> float:
        return pt + (hi - v) / (hi - lo) * plot_h

    parts: list[str] = []
    for k in range(5):
        v = lo + (hi - lo) * k / 4.0
        y = Y(v)
        parts.append(f'<line x1="{pl}" y1="{y:.1f}" x2="{W - pr}" y2="{y:.1f}" stroke="var(--svg-grid)" stroke-width="1"/>')
        parts.append(f'<text x="{pl - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="10" fill="var(--svg-muted)">{v:.2f}%</text>')
    zero_y = Y(0.0)
    parts.append(f'<line x1="{pl}" y1="{zero_y:.1f}" x2="{W - pr}" y2="{zero_y:.1f}" stroke="var(--svg-zero)" stroke-dasharray="3 3"/>')
    group_w = plot_w / len(keys)
    bar_w = min(28.0, group_w * 0.34)
    for gi, label in enumerate(labels):
        gx = pl + gi * group_w
        parts.append(f'<text x="{gx + group_w / 2:.1f}" y="{H - pb + 18}" text-anchor="middle" font-size="10" fill="var(--svg-muted)">{_esc(label)}</text>')
        for ti, tf in enumerate(tfs):
            v = means[tf][gi]
            if v is None:
                continue
            if len(tfs) == 1:
                offset = 0.0
            else:
                offset = (-bar_w / 2.0) if ti == 0 else (bar_w / 2.0)
            cx = gx + group_w / 2.0 + offset
            yv = Y(v)
            y_top = min(yv, zero_y)
            h = abs(yv - zero_y)
            if h < 1.0:
                h = 1.0
            title = f"{tf} {label}: ort {v:+.2f}%"
            parts.append(
                f'<rect x="{cx - bar_w / 2:.1f}" y="{y_top:.1f}" width="{bar_w:.1f}" height="{h:.1f}" rx="2" '
                f'fill="{colors[tf]}" fill-opacity="0.85"><title>{_esc(title)}</title></rect>'
            )
            ty = yv - 4 if v >= 0 else yv + 12
            parts.append(f'<text x="{cx:.1f}" y="{ty:.1f}" text-anchor="middle" font-size="9.5" fill="var(--svg-text)">{v:+.1f}</text>')
    lx = pl
    for tf in tfs:
        parts.append(f'<rect x="{lx}" y="8" width="10" height="10" rx="2" fill="{colors[tf]}"/>')
        parts.append(f'<text x="{lx + 15}" y="17" font-size="11" fill="var(--svg-text)">{tf} ort. ufuk getirisi</text>')
        lx += 138
    return _svg(W, H, "".join(parts))


def _chart_movers(records: list[dict[str, Any]]) -> str:
    agg: dict[str, list[float]] = {}
    for r in records:
        if not r.get("is_filled") or r.get("pnl_pct") is None:
            continue
        a = agg.setdefault(r["ticker"], [0.0, 0.0])
        a[0] += float(r["pnl_pct"])
        a[1] += 1.0
    items = sorted(((t, a[0] / a[1], int(a[1])) for t, a in agg.items()), key=lambda x: x[1])
    if not items:
        return _chart_empty()
    if len(items) <= 10:
        sel = items
    else:
        sel = items[-5:] + items[:5]
    uniq = {t: (t, v, n) for t, v, n in sel}
    chosen = sorted(uniq.values(), key=lambda x: -x[1])
    W = 720
    label_w = 110.0
    left = label_w + 8.0
    right = W - 18.0
    row_h = 26.0
    H = int(28 + len(chosen) * row_h + 16)
    zero_x = (left + right) / 2.0
    max_abs = max(abs(v) for _, v, _ in chosen) or 1.0
    scale = (right - left) / 2.0 - 56.0
    scale = max(10.0, scale) / max_abs
    parts: list[str] = []
    parts.append(f'<line x1="{zero_x:.1f}" y1="18" x2="{zero_x:.1f}" y2="{H - 8}" stroke="var(--svg-zero)" stroke-dasharray="3 3"/>')
    for i, (t, v, n) in enumerate(chosen):
        y = 22.0 + i * row_h
        bar_h = 16.0
        w = max(1.0, abs(v) * scale)
        col = "var(--good)" if v >= 0 else "var(--bad)"
        title = f"{t}: ort {v:+.2f}% ({n} sinyal)"
        parts.append(f'<text x="{label_w:.1f}" y="{y + 12:.1f}" text-anchor="end" font-size="11" fill="var(--svg-text)">{_esc(t)} ({n})</text>')
        if v >= 0:
            parts.append(f'<rect x="{zero_x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{bar_h:.1f}" rx="2" fill="{col}" fill-opacity="0.85"><title>{_esc(title)}</title></rect>')
            parts.append(f'<text x="{zero_x + w + 4:.1f}" y="{y + 12:.1f}" font-size="10.5" fill="var(--svg-text)">{v:+.2f}%</text>')
        else:
            parts.append(f'<rect x="{zero_x - w:.1f}" y="{y:.1f}" width="{w:.1f}" height="{bar_h:.1f}" rx="2" fill="{col}" fill-opacity="0.85"><title>{_esc(title)}</title></rect>')
            parts.append(f'<text x="{zero_x - w - 4:.1f}" y="{y + 12:.1f}" text-anchor="end" font-size="10.5" fill="var(--svg-text)">{v:+.2f}%</text>')
    return _svg(W, H, "".join(parts))


def _chart_scatter(records: list[dict[str, Any]], mode: str) -> str:
    pts: list[tuple[float, float, dict[str, Any]]] = []
    for r in records:
        if not r.get("is_filled") or r.get("pnl_pct") is None:
            continue
        raw_x = r.get("risk_pct") if mode == "risk" else r.get("vol_ratio")
        if raw_x is None:
            continue
        try:
            x = float(raw_x)
            y = float(r["pnl_pct"])
        except Exception:
            continue
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        pts.append((x, y, r))
    if not pts:
        return _chart_empty()
    W, H = 720, 270
    pl, pr, pt, pb = 56, 18, 18, 44
    xlo, xhi = _range([p[0] for p in pts], pad_frac=0.06)
    ylo, yhi = _range([p[1] for p in pts], include_zero=True)
    plot_w = W - pl - pr
    plot_h = H - pt - pb

    def X(v: float) -> float:
        return pl + (v - xlo) / (xhi - xlo) * plot_w

    def Y(v: float) -> float:
        return pt + (yhi - v) / (yhi - ylo) * plot_h

    parts: list[str] = []
    for k in range(5):
        v = ylo + (yhi - ylo) * k / 4.0
        y = Y(v)
        parts.append(f'<line x1="{pl}" y1="{y:.1f}" x2="{W - pr}" y2="{y:.1f}" stroke="var(--svg-grid)" stroke-width="1"/>')
        parts.append(f'<text x="{pl - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="10" fill="var(--svg-muted)">{v:.1f}%</text>')
        xv = xlo + (xhi - xlo) * k / 4.0
        x = X(xv)
        parts.append(f'<line x1="{x:.1f}" y1="{pt}" x2="{x:.1f}" y2="{H - pb}" stroke="var(--svg-axis)" stroke-width="1"/>')
        xlab = f"{xv:.1f}" if mode == "risk" else f"{xv:.2f}"
        parts.append(f'<text x="{x:.1f}" y="{H - pb + 16}" text-anchor="middle" font-size="10" fill="var(--svg-muted)">{xlab}</text>')
    if ylo < 0 < yhi:
        y0 = Y(0.0)
        parts.append(f'<line x1="{pl}" y1="{y0:.1f}" x2="{W - pr}" y2="{y0:.1f}" stroke="var(--svg-zero)" stroke-dasharray="3 3"/>')
    for x, y, r in pts:
        col = "var(--good)" if y > 0 else ("var(--bad)" if y < 0 else "var(--svg-muted)")
        title = f'{r["ticker"]} {r["tf"]} · {r["signal_time"]} · x={x:.2f} · P/L {y:+.2f}%'
        parts.append(
            f'<circle cx="{X(x):.1f}" cy="{Y(y):.1f}" r="4" fill="{col}" fill-opacity="0.78" '
            f'stroke="var(--bg)" stroke-width="0.6"><title>{_esc(title)}</title></circle>'
        )
    xlabel = "SL mesafe % (girişe göre)" if mode == "risk" else "Hacim / SMA(20) (sinyal barı)"
    parts.append(f'<text x="{pl + plot_w / 2:.1f}" y="{H - 8}" text-anchor="middle" font-size="11" fill="var(--svg-muted)">{_esc(xlabel)}</text>')
    return _svg(W, H, "".join(parts))


# =============================================================================
# 5) DASHBOARD HTML + JS
# =============================================================================

_DASHBOARD_CSS = """
:root {
  color-scheme:dark;
  --bg:#0f1216; --card:#171c23; --card2:#1c232c; --line:#26303b;
  --txt:#e6edf3; --muted:#8b98a5; --faint:#6e7b8a;
  --acc:#4ea1ff; --good:#3fb950; --warn:#d29922; --bad:#f85149;
  --on-acc:#07131f; --heading:#dbe7f3; --soft:#c6d1dc; --cell-soft:#b8c4d0;
  --pill-bg:#1b2531; --pill-txt:#cfe0f5; --pill-ok-line:rgba(63,185,80,.5); --pill-ok-txt:#b9ecc1;
  --btn-bg:#1b2c42; --btn-line:#2e4a6b; --btn-txt:#cfe4ff; --btn-hover:#243a57;
  --th-bg:#1e2630; --th-txt:#c9d4df;
  --link:#7cc4ff; --link-hover:#b6ddff; --tick:#dbeafe;
  --badge-bg:#223042; --badge-txt:#bcd7f7; --badge-muted-bg:#232a33;
  --row-hover:rgba(255,255,255,.035);
  --shadow:0 10px 26px rgba(0,0,0,.28);
  --pos:#56d364; --neg:#ff7b72;
  --svg-text:#c9d4df; --svg-strong:#e6edf3; --svg-muted:#8b98a5; --svg-grid:#26303b; --svg-axis:#1c232c; --svg-zero:#6e7b8a; --svg-flat:#6e7681; --svg-faint:#5b6673;
  --st-acik-txt:#9ecbff; --st-acik-bg:rgba(78,161,255,.12); --st-acik-line:rgba(78,161,255,.35);
  --st-sl-txt:#ff9a92; --st-sl-bg:rgba(248,81,73,.12); --st-sl-line:rgba(248,81,73,.35);
  --st-most-txt:#f0c36d; --st-most-bg:rgba(210,153,34,.12); --st-most-line:rgba(210,153,34,.35);
  --st-be-txt:#9be9c9; --st-be-bg:rgba(63,185,80,.12); --st-be-line:rgba(63,185,80,.35);
  --st-trail-txt:#8fe3ff; --st-trail-bg:rgba(56,189,248,.12); --st-trail-line:rgba(56,189,248,.35);
  --st-bek-txt:#c9d4df; --st-bek-bg:rgba(139,152,165,.12);
  --st-gec-txt:#c9a7ff; --st-gec-bg:rgba(163,113,247,.12); --st-gec-line:rgba(163,113,247,.3);
  --st-veri-txt:#8b98a5; --st-veri-bg:rgba(110,123,138,.12);
}
[data-theme="light"] {
  color-scheme:light;
  --bg:#f2f5f8; --card:#ffffff; --card2:#f6f8fa; --line:#d5dde6;
  --txt:#1c2430; --muted:#5a6978; --faint:#7c8b9a;
  --acc:#0969da; --good:#1a7f37; --warn:#9a6700; --bad:#cf222e;
  --on-acc:#ffffff; --heading:#1c2430; --soft:#2b3643; --cell-soft:#3d4a58;
  --pill-bg:#e9eef3; --pill-txt:#2b3643; --pill-ok-line:rgba(26,127,55,.35); --pill-ok-txt:#1a7f37;
  --btn-bg:#e9eef3; --btn-line:#c3cfdb; --btn-txt:#1c2430; --btn-hover:#dde6ee;
  --th-bg:#eef2f6; --th-txt:#3d4a58;
  --link:#0969da; --link-hover:#0550ae; --tick:#0969da;
  --badge-bg:#e4ecf5; --badge-txt:#1f4e8c; --badge-muted-bg:#e9eef3;
  --row-hover:#f2f6fa;
  --shadow:0 10px 26px rgba(15,23,42,.10);
  --pos:#1a7f37; --neg:#cf222e;
  --svg-text:#2b3643; --svg-strong:#1c2430; --svg-muted:#5a6978; --svg-grid:#d5dde6; --svg-axis:#e6ecf2; --svg-zero:#7c8b9a; --svg-flat:#8c959f; --svg-faint:#9aa5b1;
  --st-acik-txt:#0550ae; --st-acik-bg:rgba(9,105,218,.10); --st-acik-line:rgba(9,105,218,.30);
  --st-sl-txt:#b42318; --st-sl-bg:rgba(207,34,46,.10); --st-sl-line:rgba(207,34,46,.30);
  --st-most-txt:#8a5a00; --st-most-bg:rgba(154,103,0,.12); --st-most-line:rgba(154,103,0,.30);
  --st-be-txt:#1a7f37; --st-be-bg:rgba(26,127,55,.10); --st-be-line:rgba(26,127,55,.30);
  --st-trail-txt:#0b6e99; --st-trail-bg:rgba(14,165,233,.10); --st-trail-line:rgba(14,165,233,.30);
  --st-bek-txt:#3d4a58; --st-bek-bg:rgba(110,123,138,.12);
  --st-gec-txt:#6639ba; --st-gec-bg:rgba(130,80,223,.12); --st-gec-line:rgba(130,80,223,.30);
  --st-veri-txt:#5a6978; --st-veri-bg:rgba(110,123,138,.10);
}
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--txt); font:14px/1.5 system-ui,Segoe UI,Roboto,sans-serif; transition:background .2s ease,color .2s ease; }
.wrap { max-width:1500px; margin:0 auto; padding:26px 20px 60px; }
header.top { display:flex; justify-content:space-between; align-items:flex-start; gap:18px; flex-wrap:wrap; }
header.top > div:first-child { flex:1 1 auto; min-width:0; }
h1 { font-size:26px; margin:0 0 4px; }
h2 { font-size:17px; margin:30px 0 8px; display:flex; align-items:center; gap:8px; }
h3 { font-size:13.5px; margin:0 0 2px; font-weight:600; color:var(--heading); }
.sub { color:var(--muted); font-size:13px; }
button.theme { flex:0 0 auto; cursor:pointer; background:var(--card); color:var(--txt); border:1px solid var(--line); border-radius:10px; padding:9px 14px; font-size:13px; font-weight:600; display:inline-flex; align-items:center; gap:8px; transition:border-color .15s ease,background .15s ease; }
button.theme:hover { border-color:var(--acc); background:var(--card2); }
button.theme .dot { width:10px; height:10px; border-radius:50%; background:var(--warn); box-shadow:0 0 0 3px rgba(210,153,34,.14); }
[data-theme="light"] button.theme .dot { background:var(--acc); box-shadow:0 0 0 3px rgba(9,105,218,.12); }
.params { display:flex; flex-wrap:wrap; gap:8px; margin:14px 0 6px; }
.pill { background:var(--pill-bg); border:1px solid var(--line); border-radius:999px; padding:4px 11px; font-size:12px; color:var(--pill-txt); }
.pill b { color:var(--acc); }
.pill.ok { border-color:var(--pill-ok-line); color:var(--pill-ok-txt); }
.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:12px; margin:18px 0 6px; }
.cards-block { margin: 4px 0 10px; }
.cards-block h2 { margin: 18px 0 2px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:15px 16px; box-shadow:var(--shadow); min-width:0; }
.card .k { color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.05em; font-weight:600; }
.card .v { font-size:27px; font-weight:700; margin-top:4px; font-variant-numeric:tabular-nums; line-height:1.15; }
.card .n { color:var(--faint); font-size:12px; margin-top:4px; }
.card.green .v { color:var(--good); }
.card.amber .v { color:var(--warn); }
.card.blue .v { color:var(--acc); }
.note { background:var(--card); border:1px solid var(--line); border-left:3px solid var(--acc); border-radius:8px; padding:11px 14px; color:var(--soft); font-size:12.5px; margin:16px 0; }
.note b { color:var(--txt); }
.charts { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; margin:14px 0 4px; }
.chart-card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:13px 14px 10px; min-width:0; }
.chart-card.wide { grid-column:span 2; }
.ch-sub { color:var(--muted); font-size:11.5px; margin:0 0 6px; }
.chart-svg { display:block; width:100%; height:auto; overflow:visible; }
.chart-empty { color:var(--muted); font-size:12.5px; padding:26px 0; text-align:center; }
.toolbar { display:flex; align-items:center; gap:9px; flex-wrap:wrap; margin:10px 0 10px; }
.tftabs { display:flex; gap:6px; }
.tftabs button { background:var(--card); border:1px solid var(--line); color:var(--txt); border-radius:8px; padding:6px 13px; cursor:pointer; font-size:12.5px; }
.tftabs button.on { background:var(--acc); color:var(--on-acc); border-color:var(--acc); font-weight:700; }
.toolbar select, .toolbar input[type="search"], .toolbar input[type="date"] { background:var(--card); border:1px solid var(--line); color:var(--txt); border-radius:8px; padding:6px 9px; font-size:12.5px; }
.toolbar input[type="search"] { min-width:150px; }
.toolbar label { color:var(--muted); font-size:11.5px; display:flex; align-items:center; gap:5px; }
.btn { background:var(--btn-bg); border:1px solid var(--btn-line); color:var(--btn-txt); border-radius:8px; padding:6px 12px; cursor:pointer; font-size:12.5px; }
.btn:hover { background:var(--btn-hover); }
.count { color:var(--muted); font-size:12px; margin-left:auto; white-space:nowrap; }
.tbl-wrap { overflow:auto; border:1px solid var(--line); border-radius:10px; background:var(--card); max-height:78vh; }
table { border-collapse:collapse; width:100%; font-size:12.4px; white-space:nowrap; }
th, td { padding:7px 9px; border-bottom:1px solid var(--line); text-align:right; }
th { background:var(--th-bg); color:var(--th-txt); font-weight:600; cursor:pointer; position:sticky; top:0; user-select:none; z-index:1; }
th:hover { color:var(--txt); }
th:first-child, td:first-child { text-align:left; }
tbody tr:hover td { background:var(--row-hover); }
td.num { font-variant-numeric:tabular-nums; }
td.note-cell { text-align:left; white-space:normal; min-width:220px; max-width:420px; color:var(--cell-soft); font-size:11.5px; }
.pos { color:var(--pos); }
.neg { color:var(--neg); }
.flat { color:var(--cell-soft); }
.tick { font-weight:700; color:var(--tick); text-decoration:none; border-bottom:1px dotted var(--link); }
.tick:hover { color:var(--link-hover); border-bottom-color:var(--link-hover); }
.src-link { color:var(--link); text-decoration:none; border-bottom:1px dotted var(--link); }
.src-link:hover { color:var(--link-hover); border-bottom-color:var(--link-hover); }
.st { display:inline-block; border-radius:999px; padding:1px 8px; font-size:11px; font-weight:600; border:1px solid var(--line); }
.st-ACIK { color:var(--st-acik-txt); background:var(--st-acik-bg); border-color:var(--st-acik-line); }
.st-SL { color:var(--st-sl-txt); background:var(--st-sl-bg); border-color:var(--st-sl-line); }
.st-MOST_DOWN { color:var(--st-most-txt); background:var(--st-most-bg); border-color:var(--st-most-line); }
.st-BE { color:var(--st-be-txt); background:var(--st-be-bg); border-color:var(--st-be-line); }
.st-TRAIL { color:var(--st-trail-txt); background:var(--st-trail-bg); border-color:var(--st-trail-line); }
.st-BEKLIYOR { color:var(--st-bek-txt); background:var(--st-bek-bg); }
.st-GECERSIZ { color:var(--st-gec-txt); background:var(--st-gec-bg); border-color:var(--st-gec-line); }
.st-VERI_YOK { color:var(--st-veri-txt); background:var(--st-veri-bg); }
.empty { background:var(--card); border:1px dashed var(--line); border-radius:10px; padding:18px; color:var(--muted); text-align:center; }
.badge { background:var(--badge-bg); color:var(--badge-txt); border-radius:999px; padding:1px 9px; font-size:12px; font-weight:600; }
.badge.muted { background:var(--badge-muted-bg); color:var(--muted); }
.hint { color:var(--muted); font-size:12px; margin:0 0 8px; }
details.issues { margin-top:22px; background:var(--card); border:1px solid var(--line); border-radius:10px; padding:10px 14px; }
details.issues summary { cursor:pointer; color:var(--th-txt); }
details.issues .tbl-wrap { margin-top:10px; }
footer { color:var(--muted); font-size:12px; margin-top:28px; }
@media (max-width:900px) { .charts { grid-template-columns:1fr; } .chart-card.wide { grid-column:auto; } }
@media (max-width:700px) { .wrap { padding:18px 10px 40px; } h1 { font-size:21px; } .count { margin-left:0; } .card .v { font-size:23px; } }
"""

def _ticker_link(ticker: str) -> str:
    code = _short_ticker(ticker)
    href = BistLinks.investing_chart_url(code)
    return (
        f'<a class="tick" href="{_esc(href)}" target="_blank" '
        f'rel="noopener noreferrer">{_esc(code)}</a>'
    )


def _source_link(label: str, path: str) -> str:
    href = _source_href(path or label)
    return (
        f'<a class="src-link" href="{_esc(href)}" target="_blank" '
        f'rel="noopener noreferrer">{_esc(label or path)}</a>'
    )


def _status_badge(status: str) -> str:
    label = STATUS_LABELS.get(status, status)
    return f'<span class="st st-{_esc(status)}">{_esc(label)}</span>'


def _static_table(headers: list[str], rows: list[list[str]], table_id: str) -> str:
    if not rows:
        return '<div class="empty">Kayıt yok.</div>'
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = []
    for r in rows:
        body.append("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>")
    return (
        f'<div class="tbl-wrap"><table id="{_esc(table_id)}" class="static-sort">'
        f"<thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table></div>"
    )


def _equal_weight_total(rets: list[float]) -> Optional[float]:
    """Eşit ağırlıklı portföy getirisi: Σ (1/N) · r_i.

    Açık pozisyonlar aynı sermayeyle eşzamanlı tutulduğunda toplam portföy
    getirisi budur; yüzde getirilerin düz toplamı portföy getirisi değildir.
    """
    xs = _finite(rets)
    if not xs:
        return None
    w = 1.0 / len(xs)
    return sum(w * x for x in xs)


def _card_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    closed = [r for r in records if r.get("is_closed") and r.get("pnl_pct") is not None]
    open_ = [r for r in records if r.get("is_open")]
    wins = [r for r in closed if r["pnl_pct"] > 0]
    losses = [r for r in closed if r["pnl_pct"] < 0]
    gains = sum(r["pnl_pct"] for r in wins)
    loss_abs = abs(sum(r["pnl_pct"] for r in losses))
    closed_rets = [r["pnl_pct"] for r in closed]
    open_rets = [r["pnl_pct"] for r in open_ if r.get("pnl_pct") is not None]
    return {
        "total": len(records),
        "open": len(open_),
        "closed": len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": (len(wins) / len(closed) * 100.0) if closed else None,
        "avg_closed": _mean(closed_rets),
        "median_closed": _median(closed_rets),
        "best": max(closed_rets) if closed_rets else None,
        "worst": min(closed_rets) if closed_rets else None,
        "pf": (gains / loss_abs) if (closed and loss_abs > 0) else (None if not closed else float("inf")),
        "open_rets": len(open_rets),
        "open_total": _equal_weight_total(open_rets),
        "open_median": _median(open_rets),
        "open_pos": sum(1 for v in open_rets if v > 0),
        "open_neg": sum(1 for v in open_rets if v < 0),
        "open_flat": sum(1 for v in open_rets if v == 0),
        "open_best": max(open_rets) if open_rets else None,
        "open_worst": min(open_rets) if open_rets else None,
        "most_exits": sum(1 for r in closed if r.get("status") == "MOST_DOWN"),
        "stop_exits": sum(1 for r in closed if r.get("status") == "SL"),
        "be_exits": sum(1 for r in closed if r.get("status") == "BE"),
        "trail_exits": sum(1 for r in closed if r.get("status") == "TRAIL"),
    }


def _card_pct(value: Optional[float]) -> str:
    if value is None or not math.isfinite(float(value)):
        return "-"
    return f"{value:+.2f}%".replace(".", ",")


def _card_pf(value: Optional[float]) -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and not np.isfinite(value):
        return "∞"
    return f"{value:.2f}".replace(".", ",")


def _card_tone(value: Optional[float]) -> str:
    if value is None or not math.isfinite(float(value)):
        return ""
    return "green" if value >= 0 else "amber"


def _cards_html(records: list[dict[str, Any]]) -> str:
    st = _card_stats(records)
    win_rate = f"{st['win_rate']:.1f}%".replace(".", ",") if st["win_rate"] is not None else "—"
    win_cls = "green" if (st["win_rate"] is not None and st["win_rate"] >= 50.0) else ""
    return (
        '<div class="cards">'
        f'<div class="card"><div class="k">Toplam Sinyal</div><div class="v">{st["total"]}</div>'
        '<div class="n">Tüm tarama raporları, tekilleştirilmiş</div></div>'
        f'<div class="card blue"><div class="k">Açık Pozisyon</div><div class="v">{st["open"]}</div>'
        '<div class="n">Hâlâ devam eden sinyaller</div></div>'
        f'<div class="card"><div class="k">Kapanan İşlem</div><div class="v">{st["closed"]}</div>'
        f'<div class="n">MOST {st["most_exits"]} · Stop {st["stop_exits"]} · BE {st["be_exits"]} · İz Takip {st["trail_exits"]}</div></div>'
        f'<div class="card {win_cls}"><div class="k">Kazanma Oranı (Kapanan)</div>'
        f'<div class="v">{win_rate}</div>'
        f'<div class="n">{st["wins"]} kazanan / {st["losses"]} kaybeden</div></div>'
        f'<div class="card {_card_tone(st["avg_closed"])}"><div class="k">Ort. Getiri (Kapanan)</div>'
        f'<div class="v">{_card_pct(st["avg_closed"])}</div>'
        f'<div class="n">Medyan {_card_pct(st["median_closed"])}</div></div>'
        f'<div class="card"><div class="k">Profit Factor</div><div class="v">{_card_pf(st["pf"])}</div>'
        f'<div class="n">En iyi {_card_pct(st["best"])} · En kötü {_card_pct(st["worst"])}</div></div>'
        f'<div class="card {_card_tone(st["open_total"])}"><div class="k">Toplam Getiri (Açık)</div>'
        f'<div class="v">{_card_pct(st["open_total"])}</div>'
        f'<div class="n">Eşit ağırlıklı portföy (ağırlık 1/{st["open_rets"] or 1}) · Medyan {_card_pct(st["open_median"])} · {st["open_rets"]} açık</div></div>'
        '<div class="card"><div class="k">Kârda / Zararda (AÇIK)</div>'
        f'<div class="v">{st["open_pos"]} / {st["open_neg"]}</div>'
        f'<div class="n">{st["open_flat"]} başabaş · En iyi {_card_pct(st["open_best"])} · En kötü {_card_pct(st["open_worst"])}</div></div>'
        "</div>"
    )


_DASHBOARD_JS = r"""
(function () {
  'use strict';
  var root = document.documentElement;
  var themeBtn = document.getElementById('themeToggle');
  function syncTheme() {
    var light = root.getAttribute('data-theme') === 'light';
    if (themeBtn) {
      themeBtn.setAttribute('aria-pressed', light ? 'true' : 'false');
      var lbl = themeBtn.querySelector('.lbl');
      if (lbl) lbl.textContent = light ? 'Karanlık Tema' : 'Aydınlık Tema';
    }
  }
  if (themeBtn) {
    themeBtn.addEventListener('click', function () {
      var light = root.getAttribute('data-theme') === 'light';
      if (light) { root.removeAttribute('data-theme'); }
      else { root.setAttribute('data-theme', 'light'); }
      try { localStorage.setItem('zzmost-theme', light ? 'dark' : 'light'); } catch (e) {}
      syncTheme();
    });
  }
  syncTheme();
  var D = window.__SONUC__ || {};
  var recs = D.records || [];
  var statusLabels = {ACIK:'Açık', SL:'SL', MOST_DOWN:'MOST Aşağı', BE:'BE (Başabaş)', TRAIL:'ATR İz Takip', BEKLIYOR:'Bekliyor', GECERSIZ:'Geçersiz', VERI_YOK:'Veri yok'};
  function esc(s) {
    return String(s === null || s === undefined ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function isNum(v) { return typeof v === 'number' && isFinite(v); }
  function fmt(v, d) { return isNum(v) ? v.toFixed(d === undefined ? 2 : d) : '—'; }
  function fmtSigned(v, d, suffix) {
    if (!isNum(v)) return '—';
    return (v > 0 ? '+' : '') + v.toFixed(d === undefined ? 2 : d) + (suffix || '');
  }
  function pnlClass(v) { return !isNum(v) ? '' : (v > 0 ? 'pos' : (v < 0 ? 'neg' : 'flat')); }
  function pctCell(v) {
    if (!isNum(v)) return '<td class="num">—</td>';
    return '<td class="num ' + pnlClass(v) + '">' + fmtSigned(v, 2, '%') + '</td>';
  }
  function numCell(v, d, suffix) {
    return '<td class="num">' + (isNum(v) ? fmt(v, d) + (suffix || '') : '—') + '</td>';
  }
  var COLS = [
    {key:'ticker', label:'Hisse', type:'text', render:function(r){
      var url = r.chart_url || ('https://tr.investing.com/search/?q=' + encodeURIComponent(r.ticker));
      return '<td><a class="tick" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + esc(r.ticker) + '</a></td>';
    }},
    {key:'scan_label', label:'Tarama', type:'text', render:function(r){
      return '<td><span class="badge">' + esc(r.scan_label || 'Tarama 1') + '</span></td>';
    }, sort:function(r){ return r.scan_label || ''; }},
    {key:'signal_time', label:'Sinyal Zamanı', type:'text', render:function(r){ return '<td>' + esc(r.signal_time) + '</td>'; }},
    {key:'status', label:'Durum', type:'text', render:function(r){
      return '<td><span class="st st-' + esc(r.status) + '">' + esc(statusLabels[r.status] || r.status) + '</span></td>';
    }, sort:function(r){ return statusLabels[r.status] || r.status; }},
    {key:'entry_price', label:'Giriş', type:'num', render:function(r){ return numCell(r.entry_price, 2); }},
    {key:'sl_used', label:'SL', type:'num', render:function(r){ return numCell(r.sl_used, 2); }},
    {key:'exit_price', label:'Çıkış / Son', type:'num', render:function(r){ return numCell(r.exit_price, 2); }},
    {key:'pnl_pct', label:'P/L %', type:'num', render:function(r){ return pctCell(r.pnl_pct); }},
    {key:'r_mult', label:'R', type:'num', render:function(r){
      return '<td class="num ' + pnlClass(r.r_mult) + '">' + fmtSigned(r.r_mult, 2) + '</td>';
    }},
    {key:'holding_bars', label:'Tutma (bar)', type:'num', render:function(r){
      return '<td class="num">' + (isNum(r.holding_bars) ? String(r.holding_bars) : '—') + '</td>';
    }},
    {key:'h1', label:'+1b', type:'num', render:function(r){ return pctCell(r.h1); }},
    {key:'h3', label:'+3b', type:'num', render:function(r){ return pctCell(r.h3); }},
    {key:'h5', label:'+5b', type:'num', render:function(r){ return pctCell(r.h5); }},
    {key:'h10', label:'+10b', type:'num', render:function(r){ return pctCell(r.h10); }},
    {key:'h20', label:'+20b (1h:+24)', type:'num', render:function(r){ return pctCell(r.h20); }},
    {key:'mfe_pct', label:'MFE %', type:'num', render:function(r){ return pctCell(r.mfe_pct); }},
    {key:'mae_pct', label:'MAE %', type:'num', render:function(r){ return pctCell(r.mae_pct); }},
    {key:'vol_ratio', label:'Hacim/SMA', type:'num', render:function(r){ return numCell(r.vol_ratio, 2, 'x'); }},
    {key:'risk_pct', label:'SL Mesafe %', type:'num', render:function(r){ return numCell(r.risk_pct, 2, '%'); }},
    {key:'high52_pos', label:'52H %', type:'num', render:function(r){ return numCell(r.high52_pos, 1, '%'); }},
    {key:'trend_long', label:'Trend', type:'num', render:function(r){ return numCell(r.trend_long, 0); }},
    {key:'score', label:'Skor', type:'num', render:function(r){ return numCell(r.score, 0); }},
    {key:'ref_rr', label:'Ref R:R', type:'num', render:function(r){ return numCell(r.ref_rr, 2); }},
    {key:'ref_high', label:'Ref Tepe', type:'num', render:function(r){ return numCell(r.ref_high, 2); }},
    {key:'report_close', label:'Rapor Kapanış', type:'num', render:function(r){ return numCell(r.report_close, 2); }},
    {key:'eval_close', label:'Güncel Kapanış', type:'num', render:function(r){ return numCell(r.eval_close, 2); }},
    {key:'note', label:'Not', type:'text', render:function(r){ return '<td class="note-cell">' + esc(r.note || '—') + '</td>'; }},
    {key:'sources', label:'Kaynak', type:'text', render:function(r){
      var links = Array.isArray(r.source_links) ? r.source_links : [];
      if (!links.length) {
        links = (r.sources || []).map(function(n){ return {name:n, path:n}; });
      }
      if (!links.length) return '<td class="note-cell">—</td>';
      return '<td class="note-cell">' + links.map(function(s){
        var href = String(s.path || s.name || '');
        var label = String(s.name || href);
        return '<a class="src-link" href="' + esc(encodeURI(href)) + '" target="_blank" rel="noopener noreferrer">' + esc(label) + '</a>';
      }).join(', ') + '</td>';
    }, sort:function(r){ return (r.sources || []).join(','); }}
  ];
  function sortVal(c, r) {
    var v = c.sort ? c.sort(r) : r[c.key];
    if (v === null || v === undefined) return null;
    if (typeof v === 'number' && !isFinite(v)) return null;
    return v;
  }
  function csvCell(v) {
    var s = (v === null || v === undefined) ? '' : String(v);
    return '"' + s.replace(/"/g, '""') + '"';
  }
  function initSection(tf, rowsAll) {
    var sec = document.getElementById('sec-' + tf);
    if (!sec) return;
    var table = sec.querySelector('table.signals');
    if (!table) return;
    var thead = table.querySelector('thead');
    var tbody = table.querySelector('tbody');
    var countEl = sec.querySelector('[data-role="count"]');
    var fScan = sec.querySelector('[data-role="scan"]');
    var fStatus = sec.querySelector('[data-role="status"]');
    var fResult = sec.querySelector('[data-role="result"]');
    var fQ = sec.querySelector('[data-role="q"]');
    var fFrom = sec.querySelector('[data-role="from"]');
    var fTo = sec.querySelector('[data-role="to"]');
    var btnCsv = sec.querySelector('[data-role="csv"]');
    var state = {scan:'', status:'', result:'', q:'', from:'', to:'', sortKey:'signal_time', sortDir:-1};
    var currentRows = [];
    thead.innerHTML = '<tr>' + COLS.map(function (c, i) {
      return '<th data-idx="' + i + '" title="Sıralamak için tıkla">' + esc(c.label) + '</th>';
    }).join('') + '</tr>';
    function filtered() {
      var q = state.q.trim().toUpperCase();
      return rowsAll.filter(function (r) {
        if (state.scan && (r.scan_id || 'tarama1') !== state.scan) return false;
        if (state.status && r.status !== state.status) return false;
        if (state.result) {
          var p = r.pnl_pct;
          if (state.result === 'win' && !(r.is_filled && isNum(p) && p > 0)) return false;
          if (state.result === 'lose' && !(r.is_filled && isNum(p) && p < 0)) return false;
          if (state.result === 'filled' && !r.is_filled) return false;
          if (state.result === 'closed' && !r.is_closed) return false;
          if (state.result === 'open' && !r.is_open) return false;
          if (state.result === 'pending' && r.status !== 'BEKLIYOR') return false;
          if (state.result === 'invalid' && r.status !== 'GECERSIZ') return false;
          if (state.result === 'nodata' && r.status !== 'VERI_YOK') return false;
        }
        if (q && String(r.ticker || '').toUpperCase().indexOf(q) === -1) return false;
        if (state.from && String(r.signal_time || '').slice(0, 10) < state.from) return false;
        if (state.to && String(r.signal_time || '').slice(0, 10) > state.to) return false;
        return true;
      });
    }
    function sortedRows(rows) {
      var col = null;
      for (var i = 0; i < COLS.length; i++) { if (COLS[i].key === state.sortKey) { col = COLS[i]; break; } }
      if (!col) col = COLS[0];
      var dir = state.sortDir;
      return rows.slice().sort(function (a, b) {
        var va = sortVal(col, a), vb = sortVal(col, b);
        if (va === null && vb === null) return 0;
        if (va === null) return 1;
        if (vb === null) return -1;
        if (typeof va === 'number' && typeof vb === 'number') return (va - vb) * dir;
        return String(va).localeCompare(String(vb), 'tr', {numeric: true}) * dir;
      });
    }
    function render() {
      var rows = sortedRows(filtered());
      currentRows = rows;
      tbody.innerHTML = rows.map(function (r) {
        return '<tr>' + COLS.map(function (c) { return c.render(r); }).join('') + '</tr>';
      }).join('');
      if (countEl) countEl.textContent = rows.length + ' / ' + rowsAll.length + ' kayıt';
      var ths = thead.querySelectorAll('th');
      for (var i = 0; i < ths.length; i++) {
        var isSorted = COLS[i].key === state.sortKey;
        ths[i].textContent = COLS[i].label + (isSorted ? (state.sortDir > 0 ? ' ▲' : ' ▼') : '');
        ths[i].classList.toggle('sorted', isSorted);
      }
    }
    thead.addEventListener('click', function (ev) {
      var th = ev.target.closest ? ev.target.closest('th') : null;
      if (!th) return;
      var idx = parseInt(th.getAttribute('data-idx'), 10);
      var col = COLS[idx];
      if (!col) return;
      if (state.sortKey === col.key) state.sortDir = -state.sortDir;
      else { state.sortKey = col.key; state.sortDir = col.type === 'num' ? -1 : 1; }
      render();
    });
    function bind(el, prop, evt) {
      if (!el) return;
      el.addEventListener(evt || 'change', function () { state[prop] = el.value; render(); });
    }
    bind(fScan, 'scan');
    bind(fStatus, 'status');
    bind(fResult, 'result');
    bind(fQ, 'q', 'input');
    bind(fFrom, 'from');
    bind(fTo, 'to');
    if (btnCsv) {
      btnCsv.addEventListener('click', function () {
        var lines = [COLS.map(function (c) { return csvCell(c.label); }).join(',')];
        currentRows.forEach(function (r) {
          lines.push(COLS.map(function (c) {
            var v = c.sort ? c.sort(r) : r[c.key];
            return csvCell(v);
          }).join(','));
        });
        var blob = new Blob(['\ufeff' + lines.join('\r\n')], {type: 'text/csv;charset=utf-8'});
        var url = URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = url;
        a.download = 'sonuc_sinyaller_' + tf + '.csv';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(url); }, 500);
      });
    }
    render();
  }
  initSection('1d', recs.filter(function (r) { return r.tf === '1d'; }));
  initSection('1h', recs.filter(function (r) { return r.tf === '1h'; }));
  Array.prototype.forEach.call(document.querySelectorAll('table.static-sort'), function (tbl) {
    var ths = tbl.querySelectorAll('thead th');
    Array.prototype.forEach.call(ths, function (th, idx) {
      th.addEventListener('click', function () {
        var tb = tbl.querySelector('tbody');
        var rows = Array.prototype.slice.call(tb.querySelectorAll('tr'));
        var asc = !(th.dataset.asc === '1');
        th.dataset.asc = asc ? '1' : '0';
        rows.sort(function (a, b) {
          var x = (a.children[idx].textContent || '').trim();
          var y = (b.children[idx].textContent || '').trim();
          var nx = parseFloat(x.replace(/[^0-9.,-]/g, '').replace(/,/g, ''));
          var ny = parseFloat(y.replace(/[^0-9.,-]/g, '').replace(/,/g, ''));
          var both = isFinite(nx) && isFinite(ny) && /[0-9]/.test(x) && /[0-9]/.test(y);
          if (both) return asc ? nx - ny : ny - nx;
          return asc ? x.localeCompare(y, 'tr') : y.localeCompare(x, 'tr');
        });
        rows.forEach(function (r) { tb.appendChild(r); });
      });
    });
  });
})();
"""


def build_dashboard(
    records: list[dict[str, Any]],
    summary: dict[str, Any],
    sources: list[dict[str, Any]],
    cfg: dict[str, Any],
    generated_at: str,
) -> str:
    def _pct(v: Optional[float], signed: bool = True, d: int = 2) -> str:
        if v is None:
            return "—"
        return _fmt_signed(v, d, "%") if signed else f"{float(v):.{d}f}%"

    def _section(tf: str) -> str:
        recs = [r for r in records if r["tf"] == tf]
        m = summary["by_tf"][tf]
        title = "Günlük (1d)" if tf == "1d" else "Saatlik (1h)"
        if not recs:
            return f"""
  <section class="tfsec" id="sec-{tf}">
    <h2>{title} Sonuçları <span class="badge muted">0 sinyal</span></h2>
    <div class="empty">Bu dilimde güncel sinyal yok. Yeni tarama raporunda {tf} güncel sinyali çıkarsa burada değerlendirilir.</div>
  </section>"""

        h_txt = "+1, +3, +5, +10, +20 bar" if tf == "1d" else "+1, +3, +5, +10, +24 bar"
        charts_html = f"""
  <div class="charts">
    <div class="chart-card wide">
      <h3>Kümülatif ortalama getiri eğrisi ({tf})</h3>
      <p class="ch-sub">Sinyal tarihine göre sıralı; her nokta o ana kadarki {tf} sinyallerinin ortalama P/L'si (girişe göre, %).</p>
      {_chart_cumulative(recs)}
    </div>
    <div class="chart-card">
      <h3>Kâr / zarar dağılımı ({tf})</h3>
      <p class="ch-sub">Değerlendirilen {tf} sinyallerinin P/L (%) histogramı.</p>
      {_chart_hist(recs)}
    </div>
    <div class="chart-card">
      <h3>Sonuç dağılımı ({tf})</h3>
      <p class="ch-sub">Kapanan, açık, bekleyen ve geçersiz kayıtların dağılımı.</p>
      {_chart_donut(recs)}
    </div>
    <div class="chart-card wide">
      <h3>Ufuk getirileri — {tf} (ortalama %)</h3>
      <p class="ch-sub">Giriş barından itibaren {h_txt} kapanışa göre ortalama getiri.</p>
      {_chart_horizons(recs)}
    </div>
    <div class="chart-card wide">
      <h3>En çok kazandıran / kaybettiren hisseler ({tf})</h3>
      <p class="ch-sub">Hisse başına ortalama P/L (%), sinyal sayısı parantez içinde; en iyi 5 ve en kötü 5.</p>
      {_chart_movers(recs)}
    </div>
    <div class="chart-card">
      <h3>Risk (SL mesafe %) ↔ getiri ({tf})</h3>
      <p class="ch-sub">Girişe göre SL mesafesi (%) ile gerçekleşen/anlık P/L (%) saçılımı.</p>
      {_chart_scatter(recs, "risk")}
    </div>
    <div class="chart-card">
      <h3>Hacim/SMA ↔ getiri ({tf})</h3>
      <p class="ch-sub">Sinyal barındaki Hacim/SMA(20) oranı ile P/L (%) saçılımı.</p>
      {_chart_scatter(recs, "vol")}
    </div>
  </div>"""

        tsum = ticker_summary(recs)
        sum_rows: list[list[str]] = []
        for a in tsum:
            pnl_cls = "pos" if (a["avg_pnl"] or 0) > 0 else ("neg" if (a["avg_pnl"] or 0) < 0 else "")
            sum_rows.append([
                _ticker_link(a["ticker"]),
                str(a["n"]), str(a["filled"]), str(a["closed"]), str(a["open"]),
                str(a["winners"]), str(a["losers"]),
                (f'%{a["win_rate"]:.1f}' if a["win_rate"] is not None else "—"),
                f'<span class="{pnl_cls}">{_fmt_signed(a["avg_pnl"], 2, "%")}</span>',
                _fmt_signed(a["avg_r"], 2),
                _fmt_signed(a["best_pnl"], 2, "%"),
                _fmt_signed(a["worst_pnl"], 2, "%"),
            ])
        sum_table = _static_table(
            ["Hisse", "Sinyal", "Değerlendirilen", "Kapanan", "Açık", "Kazanan", "Kaybeden",
             "Win %", "Ort. P/L %", "Ort. R", "En İyi %", "En Kötü %"],
            sum_rows, f"ticker-summary-{tf}",
        )
        return f"""
  <section class="tfsec" id="sec-{tf}">
    <h2>{title} Sonuçları <span class="badge">{len(recs)} güncel sinyal</span></h2>
    {charts_html}
    <h2>Sonuç Tablosu — {title} <span class="badge">{len(recs)}</span></h2>
    <p class="hint">Sütun başlığına tıklayarak sırala; durum/sonuç seçicileri, arama ve tarih aralığıyla filtrele. CSV indir butonu görünen satırları indirir.</p>
    <div class="toolbar">
      <select data-role="scan" title="Tarama filtresi">
        <option value="">Tüm taramalar</option>
        <option value="tarama1">Tarama 1 (ZigZag)</option>
        <option value="tarama2">Tarama 2 (ZZBG)</option>
      </select>
      <select data-role="status" title="Durum filtresi">
        <option value="">Tüm durumlar</option>
        <option value="ACIK">Açık</option>
        <option value="SL">SL</option>
        <option value="MOST_DOWN">MOST Aşağı</option>
        <option value="BE">BE (Başabaş)</option>
        <option value="TRAIL">ATR İz Takip</option>
        <option value="BEKLIYOR">Bekliyor</option>
        <option value="GECERSIZ">Geçersiz</option>
        <option value="VERI_YOK">Veri yok</option>
      </select>
      <select data-role="result" title="Sonuç filtresi">
        <option value="">Tüm sonuçlar</option>
        <option value="win">Kazananlar</option>
        <option value="lose">Kaybedenler</option>
        <option value="filled">Değerlendirilen (giriş var)</option>
        <option value="closed">Kapananlar</option>
        <option value="open">Açık olanlar</option>
        <option value="pending">Bekleyenler</option>
        <option value="invalid">Geçersizler</option>
        <option value="nodata">Veri yok</option>
      </select>
      <input type="search" data-role="q" placeholder="Hisse ara (örn. MEDTR)">
      <label>Tarih <input type="date" data-role="from"></label>
      <label>– <input type="date" data-role="to"></label>
      <button class="btn" data-role="csv" type="button">CSV indir</button>
      <span class="count" data-role="count"></span>
    </div>
    <div class="tbl-wrap">
      <table id="signals-{tf}" class="signals">
        <thead></thead>
        <tbody></tbody>
      </table>
    </div>
    <h2>Hisse Özeti — {title} <span class="badge muted">{len(tsum)} hisse</span></h2>
    <p class="hint">Hisse başına sinyal sayısı, kazanan/kaybeden dağılımı ve ortalama getiri. Sütun başlığına tıklayarak sırala.</p>
    {sum_table}
  </section>"""

    sections_html = _section("1d") + _section("1h")

    scan_cmp_rows: list[list[str]] = []
    for sid in ("tarama1", "tarama2"):
        sinfo = summary.get("by_scan", {}).get(sid, {})
        for tf in ("1d", "1h"):
            m = sinfo.get("by_tf", {}).get(tf) or {}
            sid_cfg = SCANNER_CONFIGS.get(sid, {})
            if sid_cfg.get("ENGINE") == "zzbg":
                zp = (sid_cfg.get("ZZBG_PARAMS") or {}).get(tf, {})
                eng_txt = (
                    f"ZZBG D{int(zp.get('depth', 0))}/Dev{float(zp.get('deviation_ticks', 0)):g}"
                    f"/B{int(zp.get('backstep', 0))}"
                )
            else:
                eng_txt = f"ZigZag %{float(sid_cfg.get('ZIGZAG_DEV', 0)):g}"
            wr = f'%{m["win_rate"]:.1f}' if m.get("win_rate") is not None else "—"
            ar = _fmt_signed(m.get("avg_return"), 2, "%")
            rr = _fmt_signed(m.get("avg_r"), 2)
            scan_cmp_rows.append([
                f'<span class="badge">{_esc(SCAN_LABELS.get(sid, sid))}</span>',
                _esc(tf),
                _esc(eng_txt),
                str(m.get("total", 0)),
                str(m.get("filled", 0)),
                str(m.get("closed", 0)),
                str(m.get("open", 0)),
                _esc(wr),
                f'<span class="{"pos" if (m.get("avg_return") or 0) > 0 else ("neg" if (m.get("avg_return") or 0) < 0 else "")}">{ar}</span>',
                _esc(rr),
            ])
    scan_cmp_table = _static_table(
        ["Tarama", "Dilim", "Motor / Ayarlar", "Sinyal", "Değerlendirilen", "Kapanan", "Açık",
         "Win %", "Ort. P/L %", "Ort. R"],
        scan_cmp_rows, "scan-compare",
    )

    src_rows: list[list[str]] = []
    for s in sources:
        c = s.get("counts", {})
        src_name = str(s.get("name") or "")
        src_path = str(s.get("path") or src_name)
        src_rows.append([
            f'<span class="badge">{_esc(s.get("scan_label") or SCAN_LABELS.get(s.get("scan_id", "tarama1"), "Tarama 1"))}</span>',
            f'<b>{_source_link(src_name, src_path)}</b>',
            _esc(s.get("generated_at") or "—"),
            str(c.get("1d_signal", 0)), str(c.get("1h_signal", 0)),
            _esc(s.get("parse_mode") or "—"),
            _source_link(src_path, src_path) if src_path else "—",
        ])
    src_table = _static_table(
        ["Tarama", "Rapor", "Üretim", "1d güncel sinyal", "1h güncel sinyal", "Mod", "Yol"],
        src_rows, "sources-table",
    )

    issue_recs = [r for r in records if (r.get("note") or "").strip()]
    issue_recs.sort(key=lambda r: (_dt_key(r["signal_time"]), r["ticker"]), reverse=True)
    issue_rows: list[list[str]] = []
    for r in issue_recs:
        issue_rows.append([
            _ticker_link(r["ticker"]), _esc(r.get("scan_label") or "Tarama 1"),
            _esc(r["tf"]), _esc(r["signal_time"]),
            _status_badge(r["status"]),
            f'<span class="note-cell">{_esc(r.get("note") or "")}</span>',
        ])
    issue_table = _static_table(
        ["Hisse", "Tarama", "TF", "Sinyal Zamanı", "Durum", "Not"], issue_rows, "issues-table"
    )

    total_records = len(records)
    b1, bh = summary["by_tf"]["1d"], summary["by_tf"]["1h"]
    c1 = SCANNER_CONFIGS["tarama1"]
    c2 = SCANNER_CONFIGS["tarama2"]
    z2_1d = c2["ZZBG_PARAMS"]["1d"]
    z2_1h = c2["ZZBG_PARAMS"]["1h"]
    r1 = Tarama.tf_strategy(c1, "1d")
    rh = Tarama.tf_strategy(c1, "1h")
    params_pills = "".join([
        f'<span class="pill">Tarama 1 · ZigZag <b>%{float(c1["ZIGZAG_DEV"]):g}</b></span>',
        f'<span class="pill">Tarama 2 · ZZBG 1d <b>D{int(z2_1d["depth"])}/Dev{float(z2_1d["deviation_ticks"]):g}/B{int(z2_1d["backstep"])}</b></span>',
        f'<span class="pill">Tarama 2 · ZZBG 1h <b>D{int(z2_1h["depth"])}/Dev{float(z2_1h["deviation_ticks"]):g}/B{int(z2_1h["backstep"])}</b></span>',
        f'<span class="pill">MOST <b>EMA({int(c1["MOST_PERIOD"])}, %{float(c1["MOST_PERCENT"]):g})</b></span>',
        '<span class="pill">Giriş <b>tepe onayı → MOST aşağı → MOST yukarı kesişimi</b></span>',
        f'<span class="pill ok">Giriş filtresi <b>1d: {_esc(Tarama._entry_desc(r1))} · 1h: {_esc(Tarama._entry_desc(rh))}</b></span>',
        '<span class="pill">Emir <b>sinyal barı kapanışı</b></span>',
        f'<span class="pill">Çıkış <b>1d: {_esc(Tarama._exit_desc(r1))} · 1h: {_esc(Tarama._exit_desc(rh))}</b></span>',
        f'<span class="pill ok">Boyutlandırma <b>1d: {_esc(Tarama._sizing_desc(r1))} · 1h: {_esc(Tarama._sizing_desc(rh))}</b></span>',
        '<span class="pill">Maliyet modeli yok</span>',
    ])
    rules_note = (
        "Zaman dilimine özel kurallar: "
        f"<b>1d</b> girişi <b>{_esc(Tarama._entry_desc(r1))}</b>, çıkış {_esc(Tarama._exit_desc(r1))}, "
        f"boyutlandırma {_esc(Tarama._sizing_desc(r1))}. "
        f"<b>1h</b> girişi <b>{_esc(Tarama._entry_desc(rh))}</b> (Tarama 2 saatlik kayıtları giriş filtresi dışıdır), "
        f"çıkış {_esc(Tarama._exit_desc(rh))} "
        f"(stop = max(SL, giriş, en yüksek − {float(rh.get('atr_trail_k', 2.5)):g}×ATR(14)); iz takip "
        f"+{float(rh.get('atr_trail_trigger_r', 1.0)):g}R'de devreye girer), boyutlandırma {_esc(Tarama._sizing_desc(rh))}; "
        "skor = (SMA50 &gt; SMA200) + (Hacim/SMA20 &lt; 3) + (52H ≥ %90) + (60 ≤ RSI14 &lt; 70) + (2.5 ≤ ATR14% &lt; 6)."
    )
    overall_cards = _cards_html(records)
    cards_1d = _cards_html([r for r in records if r["tf"] == "1d"])
    cards_1h = _cards_html([r for r in records if r["tf"] == "1h"])
    top_cards = (
        f"{overall_cards}"
        '<div class="cards-block">'
        f'<h2>Günlük (1d) Özet Kartları <span class="badge">{b1["total"]} güncel sinyal</span></h2>'
        f"{cards_1d}"
        f'<h2>Saatlik (1h) Özet Kartları <span class="badge">{bh["total"]} güncel sinyal</span></h2>'
        f"{cards_1h}"
        "</div>"
    )

    payload_records = [
        dict(r, chart_url=BistLinks.investing_chart_url(r.get("ticker", "")))
        for r in records
    ]
    payload = {
        "generated_at": generated_at,
        "params": {
            "ZIGZAG_DEV": cfg["ZIGZAG_DEV"], "MOST_PERIOD": cfg["MOST_PERIOD"],
            "MOST_PERCENT": cfg["MOST_PERCENT"],
            "VOL_MA_PERIOD": cfg["VOL_MA_PERIOD"],
            "ENTRY_TF": cfg.get("ENTRY_TF", "1d"),
            "ENTRY_HIGH52_MIN": cfg.get("ENTRY_HIGH52_MIN", 90.0),
            "HIGH52_LOOKBACK": cfg.get("HIGH52_LOOKBACK", 252),
            "HIGH52_MIN_PERIODS": cfg.get("HIGH52_MIN_PERIODS", 60),
            "BREAKEVEN_TRIGGER_R": cfg.get("BREAKEVEN_TRIGGER_R", 1.5),
            "STRATEGY": {tf: dict(Tarama.tf_strategy(cfg, tf)) for tf in ("1d", "1h")},
        },
        "scanners": {
            sid: {
                "label": SCAN_LABELS.get(sid, sid),
                "engine": scfg.get("ENGINE", "classic_pct"),
                "zigzag_dev": scfg.get("ZIGZAG_DEV"),
                "zzbg_params": scfg.get("ZZBG_PARAMS") or {},
            }
            for sid, scfg in SCANNER_CONFIGS.items()
        },
        "summary": summary,
        "sources": sources,
        "records": payload_records,
    }
    payload_json = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("</", "<\\/")

    header = f"""<!DOCTYPE html>
<html lang="tr" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ZigZag + ZZBG + MOST — Sinyal Sonuç Paneli</title>
<script>(function(){{try{{if(localStorage.getItem('zzmost-theme')==='light'){{document.documentElement.setAttribute('data-theme','light');}}}}catch(e){{}}}})();</script>
<style>{_DASHBOARD_CSS}</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div>
      <h1>ZigZag + ZZBG + MOST — Sinyal Sonuç Paneli</h1>
      <div class="sub">Üretim: {_esc(generated_at)} · {len(sources)} tarama raporu · {total_records} güncel sinyal (1d: {b1["total"]} · 1h: {bh["total"]}) · Tarama 1 + Tarama 2 · değerlendirme taze auto_adjust veriyle</div>
    </div>
    <button class="theme" id="themeToggle" type="button" aria-label="Tema değiştir">
      <span class="dot" aria-hidden="true"></span><span class="lbl">Aydınlık Tema</span>
    </button>
  </header>
  <div class="params">{params_pills}</div>
  {top_cards}

  <div class="note">
    <b>Yöntem:</b> Yalnızca tarama raporlarındaki <b>güncel sinyaller</b> (signals-1d ve signals-1h) değerlendirilir; raporlardaki
    eski sinyal listeleri (son 10/24 bar) kapsam dışıdır. Günlük (1d) ve saatlik (1h) sonuçlar ayrı bölümlerde gösterilir.
    <b>Tarama 1</b> klasik ZigZag %4 + MOST EMA(8, %1.5), <b>Tarama 2</b> ZZBG (1d D9/Dev60/B9, 1h D27/Dev135/B4) + MOST EMA(8, %1.5)
    kurallarıyla değerlendirilir. Aynı sinyal aynı taramada birden çok raporda geçiyorsa tekilleştirilir; Tarama 1 ve Tarama 2 kayıtları
    ayrı tutulur. Her hisse için yfinance'ten taze düzeltilmiş (auto_adjust) veri indirilir. Sinyal barı ve seviyeler (SL, referans tepe,
    MOST) raporun tarayıcı motoruyla güncel seride yeniden hesaplanır; rapor değeriyle fark varsa Not sütununda gösterilir. Strateji girişi: onaylı tepenin
    yukarı kırılması (tepe onayı) → MOST aşağı kesişimi (geri çekilme) → MOST yukarı kesişimi (kapanışın tepe üzerinde olması gerekmez);
    hacim koşulu, geri çekilme yaşı, tepe aşımı, risk sınırı ve min bar filtresi yoktur. SL, onaylı tepeyi oluşturan yükselişin dibidir.
    {rules_note}
    Strateji sonucu backtest ile aynı kuralları kullanır: giriş sinyal barının kapanışından yapılır;
    1d'de High ≥ giriş + <b>1.5R</b> olduğunda stop girişe taşınır (BE), 1h'de +1R sonrası 2.5×ATR(14) iz takip stopu devreye girer.
    Sabit kâr hedefi ve maliyet yoktur. Kapanmayan pozisyon son kapanmış barın
    kapanışıyla <b>Açık</b> olarak işaretlenir. Ufuk getirileri giriş barından itibaren +1/+3/+5/+10/+20 bar (1h'de +24 bar)
    kapanışa göre, MFE/MAE ise giriş sonrası en yüksek/en düşük fiyata göre hesaplanır. Yatırım tavsiyesi değildir.
  </div>

  <h2>Tarama 1 / Tarama 2 Karşılaştırma Özeti</h2>
  <p class="hint">Her tarayıcının kendi parametreleriyle değerlendirilen güncel sinyal özeti; iki tarama aynı sinyali üretse de kayıtlar ayrı kalır.</p>
  {scan_cmp_table}
{sections_html}

  <h2>Kaynak Raporlar <span class="badge muted">{len(sources)}</span></h2>
  <p class="hint">Değerlendirmeye alınan tarama raporları (kök + Taramalar klasörü). Her rapor tarayıcı kimliğine göre etiketlenir; yalnızca güncel sinyal sayıları gösterilir.</p>
  {src_table}

  <details class="issues">
    <summary>Notlar ve uyarılar ({len(issue_recs)} kayıt)</summary>
    {issue_table}
  </details>

  <footer>Bu dashboard tek dosyadır; harici kaynak/CDN kullanmaz. Veriler yfinance üzerinden alınmıştır (auto_adjust). Yatırım tavsiyesi değildir.</footer>
</div>
<script>
window.__SONUC__ = {payload_json};
</script>
<script>
{_DASHBOARD_JS}
</script>
</body>
</html>
"""
    return header


# =============================================================================
# 6) ORKESTRASYON
# =============================================================================

def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Tarama 1 (ZigZag) + Tarama 2 (ZZBG) sinyal sonuç değerlendirici (tarama raporlarından dashboard)")
    p.add_argument(
        "--rapor-dizini", dest="rapor_dizini", action="append", default=None,
        help="Rapor taranacak klasör veya dosya (birden çok verilebilir). Varsayılan: kök dizin + Taramalar.",
    )
    p.add_argument("--limit", type=int, default=None, help="En fazla N tekil sinyal değerlendir (hızlı test; en yeni sinyaller önce).")
    p.add_argument("--no-open", action="store_true", help="Dashboard'u Chrome ile açma.")
    p.add_argument("--no-cache", action="store_true", help="Disk önbelleğini (Veri/) okuma ve yazma; tam geçmiş indir.")
    p.add_argument("--verbose", action="store_true", help="Ayrıntılı log (stderr).")
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        stream=sys.stderr,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%H:%M:%S",
    )
    logger = logging.getLogger("zigzag_sonuc")
    for noisy in ("yfinance", "peewee", "urllib3", "websockets"):
        logging.getLogger(noisy).setLevel(logging.CRITICAL)

    cfg = dict(CFG)
    cfg["TIMEFRAMES"] = {k: dict(v) for k, v in CFG["TIMEFRAMES"].items()}
    cfg["USE_CACHE"] = not bool(args.no_cache)

    dirs = [Path(d) for d in args.rapor_dizini] if args.rapor_dizini else [Path("."), Path("Taramalar")]
    reports = discover_reports(dirs)
    if not reports:
        print("Tarama raporu bulunamadı (kök veya Taramalar klasöründe YYYYMMDD_HHMM_tarama.html ya da eski _tarama1/_tarama2/_tarama/tarama_raporu raporları olmalı).")
        return 1

    source_metas: list[dict[str, Any]] = []
    raw_records: list[dict[str, Any]] = []
    for p in reports:
        metas, recs = extract_report(p)
        source_metas.extend(metas)
        raw_records.extend(recs)
        for meta in metas:
            if meta.get("error"):
                logger.warning("%s: %s", p.name, meta["error"])
        logger.info(
            "%s: %d kayıt (%s; %s)",
            p.name, len(recs),
            ", ".join(f"{m.get('scan_label')}={m.get('counts', {}).get('1d_signal', 0)}+{m.get('counts', {}).get('1h_signal', 0)}" for m in metas),
            "+".join(sorted({str(m.get("parse_mode")) for m in metas})),
        )

    unique = _dedupe_records(raw_records)
    if args.limit is not None and args.limit >= 0:
        newest = sorted(
            unique,
            key=lambda r: (_dt_key(r["signal_time"]), r["ticker"], r.get("scan_id", "tarama1")),
            reverse=True,
        )
        unique = sorted(
            newest[: int(args.limit)],
            key=lambda r: (_dt_key(r["signal_time"]), r["tf"], r["ticker"], r.get("scan_id", "tarama1")),
        )
    logger.info("tekil sinyal: %d (ham %d)", len(unique), len(raw_records))

    records = evaluate_records(unique, cfg, logger) if unique else []
    summary = compute_summary(records)

    now = pd.Timestamp.now(tz=EXCHANGE_TZ)
    generated_at = now.strftime("%Y-%m-%d %H:%M %Z")
    html_doc = build_dashboard(records, summary, source_metas, cfg, generated_at)

    current_path = OUT_PATH
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_text(html_doc, encoding="utf-8")

    ov = summary["overall"]
    b1, bh = summary["by_tf"]["1d"], summary["by_tf"]["1h"]
    print("\n=== ZigZag + ZZBG + MOST — Sinyal Sonuç Değerlendirme (yalnızca güncel sinyaller) ===")
    print(f"Rapor: {len(source_metas)} | güncel tekil sinyal: {ov['total']} (1d: {b1['total']}, 1h: {bh['total']})")
    for tf, m in (("1d", b1), ("1h", bh)):
        if not m["total"]:
            print(f"{tf}: güncel sinyal yok")
            continue
        wr = f"%{m['win_rate']:.1f}" if m["win_rate"] is not None else "—"
        ar = f"{m['avg_return']:+.2f}%" if m["avg_return"] is not None else "—"
        rr = f"{m['avg_r']:+.2f}R" if m["avg_r"] is not None else "—"
        print(
            f"{tf}: {m['total']} sinyal | değerlendirilen: {m['filled']} | kapanan: {m['closed']} "
            f"(SL {m['exit_sl']}, MOST {m['exit_most']}, BE {m.get('exit_be', 0)}) | açık: {m['open']} | bekleyen: {m['pending']} "
            f"| geçersiz: {m['invalid']} | veri yok: {m['nodata']}"
        )
        print(f"   kazanan / kaybeden: {m['winners']} / {m['losers']} | win rate: {wr} | ort. getiri: {ar} | ort. R: {rr}")
        if m.get("best"):
            b = m["best"]
            print(f"   en iyi: {b['ticker']} {b['signal_time']} → {b['pnl_pct']:+.2f}%")
        if m.get("worst"):
            w = m["worst"]
            print(f"   en kötü: {w['ticker']} {w['signal_time']} → {w['pnl_pct']:+.2f}%")
    for sid in ("tarama1", "tarama2"):
        sinfo = summary.get("by_scan", {}).get(sid, {})
        label = SCAN_LABELS.get(sid, sid)
        for tf in ("1d", "1h"):
            sm = sinfo.get("by_tf", {}).get(tf) or {}
            print(
                f"[{label} · {tf}] {sm.get('total', 0)} sinyal | değerlendirilen: {sm.get('filled', 0)} "
                f"| kapanan: {sm.get('closed', 0)} | açık: {sm.get('open', 0)}"
            )
    print(f"Dashboard → {current_path.resolve()} ({current_path.stat().st_size / 1024:.1f} KB)")
    if not args.no_open:
        if Tarama._open_in_chrome(current_path):
            print("Dashboard Chrome ile açılıyor...")
        else:
            print("Dashboard tarayıcı ile açılamadı; dosyayı elle açabilirsin.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
