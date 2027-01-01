#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Birleşik BIST Tarama Sistemi — Tarama 1 (ZigZag %4) + Tarama 2 (ZZBG) + MOST
============================================================================

Tek veri indirmesiyle aynı seriden iki tarama profili çalıştırır:

* Tarama 1: klasik ZigZag %4 + MOST EMA(8, %1.5)
* Tarama 2: ZZBG (1d D9/Dev60/B9, 1h D27/Dev135/B4) + MOST EMA(8, %1.5)

Ortak canlı ayarlar: AUTO_ADJUST=True.

Sinyal tanımı (backtest ile birebir aynıdır)
--------------------------------------------
1) Yeni tepe onayı: Close, onaylı ZigZag/ZZBG tepesini (last_high) yukarı keser
   ve kırılım aktif olur.
2) MOST aşağı kesmesi beklenir (exmov < most; geri çekilme başlar).
3) Geri çekilme sonrası MOST yukarı kesişimi (exmov > most) giriş sinyalidir;
   sinyal barı kapanışının onaylı tepenin (last_high) üzerinde olması gerekmez.
4) SL seviyesi, onaylı tepeyi (last_high) oluşturan yükselişin onaylı dibidir
   (tepe onayı anında eşleşen last_low) ve girişin (sinyal barı kapanışı)
   altında olmalıdır. Hacim koşulu yoktur. Giriş kuralları zaman dilimine
   göre değişir (STRATEGY_BY_TF):
   * 1d (1d_high52__be_1.5__equal): Tarama 1+2, 52 hafta zirvesine yakınlık
     Close / 252g High >= %90; çıkış Close < SL, MOST aşağı veya +1.5R
     sonrası kapanış <= giriş (BE; stop girişe taşınır); eşit ağırlık.
   * 1h (scan1__atr_trail_2.5__score_exp_045): yalnızca Tarama 1 (trend/52H
     giriş filtresi yok); +1R sonrası 2.5xATR(14) iz takip stopu
     (stop = max(SL, giriş, en yüksek - 2.5*ATR14)); çıkış Close < SL,
     stop altı (TRAIL) veya MOST aşağı; boyut exp(0.45 * skor) = 5 ikili
     koşulun toplamı (trend, hacim/SMA20 < 3, 52H >= 90, 60 <= RSI14 < 70,
     2.5 <= ATR14% < 6). Giriş sinyal barı kapanışından yapılır.
Tüm indikatörler nedenseldir; yalnızca kapanmış barlar kullanılır
(kapanmamış son bar düşürülür).

Çıktı
-----
YYYYMMDD_HHMM_tarama.html (kök dizin) : güncel birleşik rapor; tek dosya,
    inline CSS/JS, Tarama 1 / Tarama 2 ana sekmeleri, 1d / 1h alt sekmeleri,
    tarayıcı özeti, ortak/farklı hisse özeti, sinyal tabloları, son sinyaller,
    izleme listesi, taranamayanlar. Gömülü JSON scans={tarama1, tarama2}.
Taramalar/ : önceki raporların arşivi (eski _tarama1/_tarama2/_tarama ve
    tarama_raporu dosyaları dahil; hiçbiri silinmez).
Ad çakışırsa rapor _2, _3... ekiyle saklanır.
Veri/veri_1d.pkl, Veri/veri_1h.pkl : OHLCV disk önbelleği. İlk çalıştırmada tam
    geçmiş indirilir; sonraki çalıştırmalarda yalnızca kısa kuyruk (1d: 1mo,
    1h: 5d) indirilip önbellekle karşılaştırılır. Temettü/bölünme düzeltmesi
    ortak kapanışları değiştirirse ilgili hisse tam geçmişle tazelenir.
Tarama bitince rapor Chrome ile açılır.

Akış
----
1) Günlük (1d) tarama her zaman yapılır; ardından saatlik (1h) tarama da
   varsayılan olarak yapılır. Her zaman dilimi bir kez indirilir, iki motor
   aynı seriden değerlendirir.
2) İlerleme yüzdesi tek bir satırda güncellenir (TTY'de yerinde, değilse %1'lik adımlarla).
3) İndirme: ticker listesi CHUNK_SIZE'lık parçalara bölünüp DOWNLOAD_WORKERS
   kadar işçiyle paralel indirilir; toplu indirmede gelmeyen hisseler için
   sıradaki periyotlarla toplu yedek indirme yapılır.

Çalıştırma
----------
    python Tarama.py
    python Tarama.py --limit 20           # hızlı deneme
    python Tarama.py --tickers THYAO.IS,GARAN.IS
    python Tarama.py --out baska.html     # arşiv dışına özel dosya adı
    python Tarama.py --skip-1h            # yalnızca 1d tara (1h atlanır)
    python Tarama.py --no-open            # raporu Chrome ile açma
    python Tarama.py --only tarama1       # sadece bir profili çalıştır (test)
    python Tarama.py --no-cache           # Veri/ önbelleğini kullanmadan tam indir
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import html as _html
import json
import logging
import os
import pickle
import re
import shutil
import subprocess
import sys
import warnings
import webbrowser
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np
import pandas as pd
import yfinance as yf

try:  # pandas 3.x + yfinance "inplace" uyarıları konsolu boğmasın
    from pandas.errors import Pandas4Warning

    warnings.filterwarnings("ignore", category=Pandas4Warning)
except Exception:
    pass

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import BistLinks  # noqa: E402

EXCHANGE_TZ = "Europe/Istanbul"
REQUIRED_COLUMNS: tuple[str, ...] = ("Open", "High", "Low", "Close", "Volume")
INTRADAY_FALLBACK_PERIODS: tuple[str, ...] = ("1y", "6mo", "3mo")

# Disk önbelleği: geçmiş barlar Veri/veri_<tf>.pkl içinde tutulur; sonraki
# çalıştırmalarda yalnızca kısa kuyruk indirilir ve ortak barlar karşılaştırılır.
# Temettü/bölünme gibi düzeltme değişikliklerinde ortak kapanışlar tutmazsa
# ilgili hisse için tam geçmiş yeniden indirilir.
CACHE_VERSION = 1
CACHE_DEFAULT_DIR = "Veri"
CACHE_TAIL_PERIODS: dict[str, str] = {"1d": "1mo", "1h": "5d"}
CACHE_OVERLAP_REL_TOL = 1e-3

# Her zaman dilimi kendi backtest kombinasyonuyla değerlendirilir:
#   1d: 1d_high52__be_1.5__equal   → iki tarama + 52H >= %90; +1.5R sonrası BE.
#   1h: scan1__atr_trail_2.5__score_exp_045
#       → yalnızca Tarama 1 (trend/52H giriş filtresi yok);
#         +1R sonrası 2.5xATR(14) iz takip; boyut exp(0.45 x skor).
STRATEGY_BY_TF: dict[str, dict[str, Any]] = {
    "1d": {
        "entry_scans": ["tarama1", "tarama2"],
        "entry_high52_min": 90.0,
        "entry_trend_long": False,
        "exit": "be",
        "breakeven_trigger_r": 1.5,
        "atr_trail_trigger_r": None,
        "atr_trail_k": None,
        "sizing": "equal",
        "score_exp_coef": None,
    },
    "1h": {
        "entry_scans": ["tarama1"],
        "entry_high52_min": None,
        "entry_trend_long": False,
        "exit": "atr_trail",
        "breakeven_trigger_r": None,
        "atr_trail_trigger_r": 1.0,
        "atr_trail_k": 2.5,
        "sizing": "score_exp",
        "score_exp_coef": 0.45,
    },
}


def tf_strategy(cfg: dict[str, Any], tf: str) -> dict[str, Any]:
    """Zaman dilimine ait giriş/çıkış/boyutlandırma kuralını döndürür."""
    strat = cfg.get("STRATEGY")
    if not isinstance(strat, dict):
        strat = STRATEGY_BY_TF
    rules = strat.get(tf)
    if not isinstance(rules, dict):
        return {}
    return rules


COMMON_CFG: dict[str, Any] = {
    "MOST_PERIOD": 8,
    "MOST_PERCENT": 1.5,
    "VOL_MA_PERIOD": 20,
    # 1d kuralının kısa yolları (geriye dönük uyumluluk için korunur; asıl
    # zaman dilimi kuralları STRATEGY_BY_TF içindedir).
    "ENTRY_TF": "1d",
    "ENTRY_HIGH52_MIN": 90.0,
    "HIGH52_LOOKBACK": 252,
    "HIGH52_MIN_PERIODS": 60,
    "BREAKEVEN_TRIGGER_R": 1.5,
    "STRATEGY": STRATEGY_BY_TF,
    "AUTO_ADJUST": True,
    "CHUNK_SIZE": 80,
    "DOWNLOAD_WORKERS": 4,
    "MAX_CONSECUTIVE_FAILURES": 20,
    "TIMEFRAMES": {
        "1d": {"interval": "1d", "period": "max", "recent_bars": 10},
        "1h": {"interval": "1h", "period": "730d", "recent_bars": 24},
    },
    "ARCHIVE_DIR": "Taramalar",
    "USE_CACHE": True,
    "CACHE_DIR": CACHE_DEFAULT_DIR,
    "CACHE_TAIL_PERIOD": dict(CACHE_TAIL_PERIODS),
}

ZZBG_PARAMS: dict[str, dict[str, float | int]] = {
    "1d": {"depth": 9, "deviation_ticks": 60.0, "backstep": 9},
    "1h": {"depth": 27, "deviation_ticks": 135.0, "backstep": 4},
}

SCANS: dict[str, dict[str, Any]] = {
    "tarama1": {
        **COMMON_CFG,
        "SCAN_ID": "tarama1",
        "SCAN_LABEL": "Tarama 1",
        "ENGINE": "classic_pct",
        "ZIGZAG_DEV": 4.0,
    },
    "tarama2": {
        **COMMON_CFG,
        "SCAN_ID": "tarama2",
        "SCAN_LABEL": "Tarama 2",
        "ENGINE": "zzbg",
        "ZZBG_PARAMS": {tf: dict(p) for tf, p in ZZBG_PARAMS.items()},
    },
}
SCAN_IDS: tuple[str, ...] = tuple(SCANS.keys())
CFG: dict[str, Any] = SCANS["tarama1"]
REPORT_SUFFIX = "_tarama.html"
LEGACY_HTML_NAME = "tarama_raporu.html"

# BIST'in tamamı — 625 sembol (.IS uzantılı, yfinance).
BIST_TICKERS: list[str] = [
    "A1CAP.IS", "A1YEN.IS", "AAGYO.IS", "ACSEL.IS", "ADEL.IS", "ADESE.IS", "ADGYO.IS", "AEFES.IS", "AFYON.IS", "AGESA.IS",
    "AGHOL.IS", "AGROT.IS", "AGYO.IS", "AHGAZ.IS", "AHSGY.IS", "AKBNK.IS", "AKCNS.IS", "AKENR.IS", "AKFGY.IS", "AKFIS.IS",
    "AKFYE.IS", "AKGRT.IS", "AKHAN.IS", "AKMGY.IS", "AKSA.IS", "AKSEN.IS", "AKSGY.IS", "AKSUE.IS", "AKYHO.IS", "ALARK.IS",
    "ALBRK.IS", "ALBTN.IS", "ALCAR.IS", "ALCTL.IS", "ALFAS.IS", "ALGYO.IS", "ALKA.IS", "ALKIM.IS", "ALKLC.IS", "ALTNY.IS",
    "ALVES.IS", "ANELE.IS", "ANGEN.IS", "ANHYT.IS", "ANSGR.IS", "ARASE.IS", "ARCLK.IS", "ARDYZ.IS", "ARENA.IS", "ARFYE.IS",
    "ARMGD.IS", "ARSAN.IS", "ARTMS.IS", "ARZUM.IS", "ASELS.IS", "ASGYO.IS", "ASTOR.IS", "ASUZU.IS", "ATAGY.IS", "ATAKP.IS",
    "ATATP.IS", "ATATR.IS", "ATEKS.IS", "ATLAS.IS", "ATSYH.IS", "AVGYO.IS", "AVHOL.IS", "AVOD.IS", "AVPGY.IS", "AVTUR.IS",
    "AYCES.IS", "AYDEM.IS", "AYEN.IS", "AYES.IS", "AYGAZ.IS", "AZTEK.IS", "BAGFS.IS", "BAHKM.IS", "BAKAB.IS", "BALAT.IS",
    "BALSU.IS", "BANVT.IS", "BARMA.IS", "BASCM.IS", "BASGZ.IS", "BAYRK.IS", "BEGYO.IS", "BERA.IS", "BESLR.IS", "BESTE.IS",
    "BETAE.IS", "BEYAZ.IS", "BFREN.IS", "BIENY.IS", "BIGCH.IS", "BIGEN.IS", "BIGTK.IS", "BIMAS.IS", "BINBN.IS", "BINHO.IS",
    "BIOEN.IS", "BIZIM.IS", "BJKAS.IS", "BKRGY.IS", "BLCYT.IS", "BLUME.IS", "BMSCH.IS", "BMSTL.IS", "BNTAS.IS", "BOBET.IS",
    "BORLS.IS", "BORSK.IS", "BOSSA.IS", "BRISA.IS", "BRKO.IS", "BRKSN.IS", "BRKVY.IS", "BRLSM.IS", "BRMEN.IS", "BRSAN.IS",
    "BRYAT.IS", "BSOKE.IS", "BTCIM.IS", "BUCIM.IS", "BULGS.IS", "BURCE.IS", "BURVA.IS", "BVSAN.IS", "BYDNR.IS", "CANTE.IS",
    "CASA.IS", "CATES.IS", "CCOLA.IS", "CELHA.IS", "CEMAS.IS", "CEMTS.IS", "CEMZY.IS", "CEOEM.IS", "CGCAM.IS", "CIMSA.IS",
    "CITAS.IS", "CLEBI.IS", "CMBTN.IS", "CMENT.IS", "CONSE.IS", "COSMO.IS", "CRDFA.IS", "CRFSA.IS", "CUSAN.IS", "CVKMD.IS",
    "CWENE.IS", "DAGI.IS", "DAPGM.IS", "DARDL.IS", "DCTTR.IS", "DENGE.IS", "DERHL.IS", "DERIM.IS", "DESA.IS", "DESPC.IS",
    "DEVA.IS", "DGATE.IS", "DGGYO.IS", "DGNMO.IS", "DIRIT.IS", "DITAS.IS", "DMRGD.IS", "DMSAS.IS", "DNISI.IS", "DOAS.IS",
    "DOCO.IS", "DOFER.IS", "DOFRB.IS", "DOGUB.IS", "DOHOL.IS", "DOKTA.IS", "DSTKF.IS", "DUNYH.IS", "DURDO.IS", "DURKN.IS",
    "DYOBY.IS", "DZGYO.IS", "EBEBK.IS", "ECILC.IS", "ECOGR.IS", "ECZYT.IS", "EDATA.IS", "EDIP.IS", "EFOR.IS", "EGEEN.IS",
    "EGEGY.IS", "EGEPO.IS", "EGGUB.IS", "EGPRO.IS", "EGSER.IS", "EKDMR.IS", "EKGYO.IS", "EKIM.IS", "EKIZ.IS", "EKOS.IS",
    "EKSUN.IS", "ELITE.IS", "EMKEL.IS", "EMNIS.IS", "EMPAE.IS", "ENDAE.IS", "ENERY.IS", "ENJSA.IS", "ENKAI.IS", "ENPRA.IS",
    "ENSRI.IS", "ENTRA.IS", "EPLAS.IS", "ERBOS.IS", "ERCB.IS", "EREGL.IS", "ERSU.IS", "ESCAR.IS", "ESCOM.IS", "ESEN.IS",
    "ETILR.IS", "ETYAT.IS", "EUHOL.IS", "EUKYO.IS", "EUPWR.IS", "EUREN.IS", "EUYO.IS", "EYGYO.IS", "FADE.IS", "FENER.IS",
    "FLAP.IS", "FMIZP.IS", "FONET.IS", "FORMT.IS", "FORTE.IS", "FRIGO.IS", "FRMPL.IS", "FROTO.IS", "FZLGY.IS", "GARAN.IS",
    "GARFA.IS", "GATEG.IS", "GEDIK.IS", "GEDZA.IS", "GENIL.IS", "GENKM.IS", "GENTS.IS", "GEREL.IS", "GESAN.IS", "GIPTA.IS",
    "GLBMD.IS", "GLCVY.IS", "GLRMK.IS", "GLRYH.IS", "GLYHO.IS", "GMTAS.IS", "GOKNR.IS", "GOLDA.IS", "GOLTS.IS", "GOODY.IS",
    "GOZDE.IS", "GRNYO.IS", "GRSEL.IS", "GRTHO.IS", "GSDDE.IS", "GSDHO.IS", "GSRAY.IS", "GUBRF.IS", "GUNDG.IS", "GWIND.IS",
    "GZNMI.IS", "HALKB.IS", "HATEK.IS", "HATSN.IS", "HDFGS.IS", "HEDEF.IS", "HEKTS.IS", "HKTM.IS", "HLGYO.IS", "HOROZ.IS",
    "HRKET.IS", "HTTBT.IS", "HUBVC.IS", "HUNER.IS", "HURGZ.IS", "ICBCT.IS", "ICUGS.IS", "IDGYO.IS", "IEYHO.IS", "IHAAS.IS",
    "IHEVA.IS", "IHGZT.IS", "IHLAS.IS", "IHLGM.IS", "IHYAY.IS", "IMASM.IS", "INDES.IS", "INFO.IS", "INGRM.IS", "INTEK.IS",
    "INTEM.IS", "INTET.IS", "INVEO.IS", "INVES.IS", "ISBIR.IS", "ISCTR.IS", "ISDMR.IS", "ISFIN.IS", "ISGSY.IS", "ISGYO.IS",
    "ISKPL.IS", "ISMEN.IS", "ISSEN.IS", "ISVEA.IS", "ISYAT.IS", "IZENR.IS", "IZFAS.IS", "IZINV.IS", "IZMDC.IS", "JANTS.IS",
    "KAPLM.IS", "KARCL.IS", "KAREL.IS", "KARSN.IS", "KARTN.IS", "KATMR.IS", "KAYSE.IS", "KBORU.IS", "KCAER.IS", "KCHOL.IS",
    "KENT.IS", "KERVN.IS", "KFEIN.IS", "KGYO.IS", "KIMMR.IS", "KLGYO.IS", "KLKIM.IS", "KLMSN.IS", "KLNMA.IS", "KLRHO.IS",
    "KLSER.IS", "KLSYN.IS", "KLYPV.IS", "KMPUR.IS", "KNFRT.IS", "KOCMT.IS", "KONKA.IS", "KONTR.IS", "KONYA.IS", "KOPOL.IS",
    "KORDS.IS", "KOTON.IS", "KPEKS.IS", "KRDMD.IS", "KRGYO.IS", "KRONT.IS", "KRPLS.IS", "KRSTL.IS", "KRTEK.IS", "KRVGD.IS",
    "KSTUR.IS", "KTLEV.IS", "KTSKR.IS", "KUTPO.IS", "KUVVA.IS", "KUYAS.IS", "KZBGY.IS", "KZGYO.IS", "LIDER.IS", "LIDFA.IS",
    "LILAK.IS", "LINK.IS", "LKMNH.IS", "LMKDC.IS", "LOGO.IS", "LRSHO.IS", "LUKSK.IS", "LXGYO.IS", "LYDHO.IS", "LYDYE.IS",
    "MAALT.IS", "MACKO.IS", "MAGEN.IS", "MAKIM.IS", "MAKTK.IS", "MANAS.IS", "MARBL.IS", "MARMR.IS", "MARTI.IS", "MASFN.IS",
    "MAVI.IS", "MCARD.IS", "MEDTR.IS", "MEGAP.IS", "MEGMT.IS", "MEKAG.IS", "MEPET.IS", "MERCN.IS", "MERIT.IS", "MERKO.IS",
    "METEN.IS", "METRO.IS", "MEYSU.IS", "MGROS.IS", "MHRGY.IS", "MIATK.IS", "MMCAS.IS", "MNDRS.IS", "MNDTR.IS", "MOBTL.IS",
    "MOGAN.IS", "MOPAS.IS", "MPARK.IS", "MRGYO.IS", "MRSHL.IS", "MSGYO.IS", "MTRKS.IS", "MTRYO.IS", "MZHLD.IS", "NATEN.IS",
    "NETAS.IS", "NETCD.IS", "NETGL.IS", "NIBAS.IS", "NTGAZ.IS", "NTHOL.IS", "NUGYO.IS", "NUHCM.IS", "OBAMS.IS", "OBASE.IS",
    "ODAS.IS", "ODINE.IS", "OFSYM.IS", "ONCSM.IS", "ONRYT.IS", "ORCAY.IS", "ORGE.IS", "ORMA.IS", "ORZAX.IS", "OSMEN.IS",
    "OSTIM.IS", "OTKAR.IS", "OTTO.IS", "OYAKC.IS", "OYAYO.IS", "OYLUM.IS", "OYYAT.IS", "OZATD.IS", "OZGYO.IS", "OZKGY.IS",
    "OZRDN.IS", "OZSUB.IS", "OZYSR.IS", "PAGYO.IS", "PAHOL.IS", "PAMEL.IS", "PAPIL.IS", "PARSN.IS", "PASEU.IS", "PATEK.IS",
    "PCILT.IS", "PEKGY.IS", "PENGD.IS", "PENTA.IS", "PETKM.IS", "PETUN.IS", "PGSUS.IS", "PINSU.IS", "PKART.IS", "PKENT.IS",
    "PLTUR.IS", "PNLSN.IS", "PNSUT.IS", "POLHO.IS", "POLTK.IS", "PRDGS.IS", "PRKAB.IS", "PRKME.IS", "PRZMA.IS", "PSDTC.IS",
    "PSGYO.IS", "QNBFK.IS", "QNBTR.IS", "QUAGR.IS", "QUICK.IS", "RALYH.IS", "RAYSG.IS", "REEDR.IS", "RGYAS.IS", "RNPOL.IS",
    "RODRG.IS", "RTALB.IS", "RUBNS.IS", "RUZYE.IS", "RYGYO.IS", "RYSAS.IS", "SAFKR.IS", "SAHOL.IS", "SAMAT.IS", "SANEL.IS",
    "SANFM.IS", "SANKO.IS", "SARAE.IS", "SARKY.IS", "SASA.IS", "SAYAS.IS", "SDTTR.IS", "SEGMN.IS", "SEGYO.IS", "SEKFK.IS",
    "SEKUR.IS", "SELEC.IS", "SELVA.IS", "SERNT.IS", "SEYKM.IS", "SILVR.IS", "SISE.IS", "SKBNK.IS", "SKTAS.IS", "SKYLP.IS",
    "SKYMD.IS", "SMART.IS", "SMRTG.IS", "SMRVA.IS", "SNGYO.IS", "SNICA.IS", "SNPAM.IS", "SODSN.IS", "SOHOE.IS", "SOKE.IS",
    "SOKM.IS", "SONME.IS", "SRVGY.IS", "SSAAT.IS", "SUMAS.IS", "SUNTK.IS", "SURGY.IS", "SUWEN.IS", "SVGYO.IS", "TABGD.IS",
    "TARKM.IS", "TATEN.IS", "TATGD.IS", "TAVHL.IS", "TBORG.IS", "TCELL.IS", "TCKRC.IS", "TDGYO.IS", "TEHOL.IS", "TEKTU.IS",
    "TERA.IS", "TEZOL.IS", "TGSAS.IS", "THYAO.IS", "TKFEN.IS", "TKNKA.IS", "TKNSA.IS", "TLMAN.IS", "TMPOL.IS", "TMSN.IS",
    "TNZTP.IS", "TOASO.IS", "TRALT.IS", "TRCAS.IS", "TRENJ.IS", "TRGYO.IS", "TRHOL.IS", "TRILC.IS", "TRMET.IS", "TSGYO.IS",
    "TSKB.IS", "TSPOR.IS", "TTKOM.IS", "TTRAK.IS", "TUCLK.IS", "TUKAS.IS", "TUPRS.IS", "TUREX.IS", "TURGG.IS", "TURSG.IS",
    "UCAYM.IS", "UFUK.IS", "ULAS.IS", "ULKER.IS", "ULUFA.IS", "ULUSE.IS", "ULUUN.IS", "UNLU.IS", "USAK.IS", "USHOL.IS",
    "VAKBN.IS", "VAKFA.IS", "VAKFN.IS", "VAKKO.IS", "VANGD.IS", "VBTYZ.IS", "VERTU.IS", "VERUS.IS", "VESBE.IS", "VESTL.IS",
    "VEYAS.IS", "VKFYO.IS", "VKGYO.IS", "VKING.IS", "VRGYO.IS", "VSNMD.IS", "YAPRK.IS", "YATAS.IS", "YAYLA.IS", "YBTAS.IS",
    "YEOTK.IS", "YESIL.IS", "YGGYO.IS", "YIGIT.IS", "YKBNK.IS", "YKSLN.IS", "YONGA.IS", "YUNSA.IS", "YYAPI.IS", "YYLGD.IS",
    "ZEDUR.IS", "ZERGY.IS", "ZGYO.IS", "ZOREN.IS", "ZRGYO.IS",
]


# =============================================================================
# 1) YARDIMCILAR — veri çekme ve temizleme
# =============================================================================

def _extract_ticker_frame(raw: Optional[pd.DataFrame], ticker: str) -> Optional[pd.DataFrame]:
    """yfinance toplu/tekil çıktısından tek ticker'ın OHLCV tablosunu çıkarır."""
    if raw is None or not isinstance(raw, pd.DataFrame) or raw.empty:
        return None
    cols = raw.columns
    df: Optional[pd.DataFrame] = None
    if isinstance(cols, pd.MultiIndex):
        level0 = cols.get_level_values(0)
        level1 = cols.get_level_values(1)
        if ticker in set(level0):
            df = raw[ticker]
        elif ticker in set(level1):
            df = raw.xs(ticker, axis=1, level=1)
        else:
            return None
    else:
        df = raw
    if df is None or df.empty:
        return None
    df = df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    rename: dict[Any, str] = {}
    for c in df.columns:
        key = str(c).strip().lower()
        for want in REQUIRED_COLUMNS:
            if key == want.lower():
                rename[c] = want
                break
    df = df.rename(columns=rename)
    if any(c not in df.columns for c in REQUIRED_COLUMNS):
        return None
    df = df.loc[:, list(REQUIRED_COLUMNS)].copy()
    if not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index, errors="coerce")
    df = df[df.index.notna()]
    if df.empty:
        return None
    for c in REQUIRED_COLUMNS:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    df["Volume"] = df["Volume"].fillna(0.0)
    df = df[(df[["Open", "High", "Low", "Close"]] > 0).all(axis=1)]
    df = df[df["Volume"] > 0]
    return df if not df.empty else None


def _drop_partial_last_bar(df: pd.DataFrame, interval: str) -> pd.DataFrame:
    """Kapanmamış güncel barı düşürür (repaint önlemi)."""
    if df.empty:
        return df
    now = pd.Timestamp.now(tz=EXCHANGE_TZ)
    last_ts = pd.Timestamp(df.index[-1])
    ts = last_ts.tz_localize(EXCHANGE_TZ) if last_ts.tzinfo is None else last_ts.tz_convert(EXCHANGE_TZ)
    if ts.date() != now.date():
        return df
    if interval == "1d":
        cutoff = now.normalize() + pd.Timedelta(hours=18, minutes=15)
        return df.iloc[:-1] if now < cutoff else df
    if now < ts + pd.Timedelta(hours=1, minutes=5):
        return df.iloc[:-1]
    return df


def _download_chunk(
    tickers: list[str],
    period: str,
    interval: str,
    cfg: dict[str, Any],
    logger: logging.Logger,
) -> tuple[Optional[pd.DataFrame], Optional[str]]:
    try:
        raw = yf.download(
            tickers=tickers,
            period=period,
            interval=interval,
            auto_adjust=bool(cfg["AUTO_ADJUST"]),
            actions=False,
            group_by="ticker",
            threads=len(tickers) > 1,
            progress=False,
        )
        return raw, None
    except Exception as exc:
        logger.warning("Toplu indirme hatası (%d ticker, period=%s): %s", len(tickers), period, exc)
        return None, str(exc)


def _batch_download(
    tickers: list[str],
    period: str,
    interval: str,
    cfg: dict[str, Any],
    logger: logging.Logger,
) -> Optional[pd.DataFrame]:
    raw, _err = _download_chunk(tickers, period, interval, cfg, logger)
    return raw


def _download_chunks(
    tickers: list[str],
    period: str,
    interval: str,
    cfg: dict[str, Any],
    logger: logging.Logger,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    """Ticker listesini CHUNK_SIZE'lık parçalara bölüp paralel indirir.

    Dönen: (ticker -> OHLCV çerçevesi, istisna alan ticker -> hata metni).
    Sonuçlar parça tamamlanma sırasından bağımsız olarak ticker anahtarıyla birleştirilir.
    """
    chunk_size = max(1, int(cfg["CHUNK_SIZE"]))
    workers = max(1, int(cfg.get("DOWNLOAD_WORKERS", 4)))
    chunks = [list(tickers[i:i + chunk_size]) for i in range(0, len(tickers), chunk_size)]
    frames: dict[str, pd.DataFrame] = {}
    errors: dict[str, str] = {}
    if not chunks:
        return frames, errors

    total = len(tickers)
    done = 0
    with ThreadPoolExecutor(max_workers=min(workers, len(chunks))) as pool:
        future_map = {
            pool.submit(_download_chunk, part, period, interval, cfg, logger): part
            for part in chunks
        }
        for fut in as_completed(future_map):
            part = future_map[fut]
            raw, err = fut.result()
            done += len(part)
            if progress_cb is not None:
                progress_cb(done, total)
            if err is not None:
                for t in part:
                    errors[t] = err
                continue
            if raw is None or raw.empty:
                continue
            for t in part:
                df = _extract_ticker_frame(raw, t)
                if df is not None and not df.empty:
                    frames[t] = df
                    errors.pop(t, None)
    return frames, errors


def _cache_file(tf: str, cfg: dict[str, Any]) -> Path:
    cache_dir = Path(str(cfg.get("CACHE_DIR") or CACHE_DEFAULT_DIR))
    if not cache_dir.is_absolute():
        cache_dir = _HERE / cache_dir
    return cache_dir / f"veri_{tf}.pkl"


def _load_cache(tf: str, cfg: dict[str, Any], logger: logging.Logger) -> dict[str, pd.DataFrame]:
    """Disk önbelleğini okur; yoksa, bozuksa veya sürüm uyumsuzsa boş sözlük döner."""
    path = _cache_file(tf, cfg)
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as f:
            obj = pickle.load(f)
    except Exception as exc:
        logger.warning("[%s] önbellek okunamadı (%s): %s — yok sayılıyor.", tf, path.name, exc)
        return {}
    if not isinstance(obj, dict) or obj.get("version") != CACHE_VERSION:
        logger.warning("[%s] önbellek sürümü uyumsuz (%s) — yeniden indirilecek.", tf, path.name)
        return {}
    raw_frames = obj.get("frames")
    if not isinstance(raw_frames, dict):
        return {}
    frames: dict[str, pd.DataFrame] = {}
    for t, df in raw_frames.items():
        if (
            isinstance(df, pd.DataFrame)
            and not df.empty
            and all(c in df.columns for c in REQUIRED_COLUMNS)
        ):
            frames[str(t)] = df.loc[:, list(REQUIRED_COLUMNS)]
    logger.info("[%s] önbellek yüklendi: %d hisse (%s)", tf, len(frames), path.name)
    return frames


def _save_cache(
    tf: str, frames: dict[str, pd.DataFrame], cfg: dict[str, Any], logger: logging.Logger
) -> None:
    """Önbelleği atomik biçimde diske yazar (önce .tmp, sonra replace)."""
    path = _cache_file(tf, cfg)
    payload = {
        "version": CACHE_VERSION,
        "updated_at": pd.Timestamp.now(tz=EXCHANGE_TZ).strftime("%Y-%m-%d %H:%M:%S %z"),
        "frames": frames,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("wb") as f:
            pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, path)
        logger.info("[%s] önbellek yazıldı: %d hisse (%s)", tf, len(frames), path.name)
    except Exception as exc:
        logger.warning("[%s] önbellek yazılamadı (%s): %s", tf, path, exc)


def _overlap_consistent(old_df: pd.DataFrame, new_df: pd.DataFrame) -> bool:
    """Önbellekteki geçmiş ile yeni kuyruğun ortak kapanışları uyumlu mu?"""
    if old_df.empty or new_df.empty:
        return False
    common = old_df.index.intersection(new_df.index)
    if len(common) == 0:
        return False
    a = pd.to_numeric(old_df.loc[common, "Close"], errors="coerce").to_numpy(dtype=np.float64)
    b = pd.to_numeric(new_df.loc[common, "Close"], errors="coerce").to_numpy(dtype=np.float64)
    if not (np.all(np.isfinite(a)) and np.all(np.isfinite(b))):
        return False
    denom = np.maximum(np.abs(a), 1e-12)
    return bool(np.all(np.abs(a - b) / denom <= CACHE_OVERLAP_REL_TOL))


def _merge_cached_tail(old_df: pd.DataFrame, tail_df: pd.DataFrame) -> Optional[pd.DataFrame]:
    """Geçmiş önbelleği yeni kuyrukla birleştirir; ortak barlar uyumsuzsa None döner.

    None, temettü/bölünme düzeltmesi ya da önbelleğin kuyruk penceresinden eski
    olması anlamına gelir; çağıran bu hisse için tam geçmiş indirir.
    """
    if tail_df.empty or not _overlap_consistent(old_df, tail_df):
        return None
    old_only = old_df[~old_df.index.isin(tail_df.index)]
    merged = pd.concat([old_only, tail_df]).sort_index()
    merged = merged[~merged.index.duplicated(keep="last")]
    return merged.loc[:, list(REQUIRED_COLUMNS)]


def _download_full_with_fallbacks(
    todo: list[str],
    tf: str,
    interval: str,
    period: str,
    cfg: dict[str, Any],
    logger: logging.Logger,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    """Tam geçmiş indirme + eksik kalanlar için 1h yedek periyotları."""
    frames: dict[str, pd.DataFrame] = {}
    chunk_errors: dict[str, str] = {}
    if not todo:
        return frames, chunk_errors

    def _bulk(part: list[str], p: str, cb: Optional[Callable[[int, int], None]]) -> tuple[int, int]:
        got, errs = _download_chunks(part, p, interval, cfg, logger, progress_cb=cb)
        chunk_errors.update(errs)
        frames.update(got)
        return len(got), len(errs)

    _bulk(list(todo), period, progress_cb)
    missing = [t for t in todo if t not in frames]
    if missing:
        logger.info("[%s] toplu indirmede gelmeyen %d ticker için toplu yedek deneme...", tf, len(missing))
    fallback_periods = (
        [p for p in INTRADAY_FALLBACK_PERIODS if p != period] if interval != "1d" else []
    )
    # Başarılı yanıtta dönmeyen ticker o periyotta veri yok demektir; aynı periyot
    # yalnızca istisna alan (geçici hata) ticker'lar için bir kez daha denenir.
    passes: list[str] = [period] if any(t in chunk_errors for t in missing) else []
    passes.extend(fallback_periods)
    for p_try in passes:
        todo2 = [
            t for t in missing
            if t not in frames and (p_try != period or t in chunk_errors)
        ]
        if not todo2:
            continue
        got_count, err_count = _bulk(todo2, p_try, None)
        if got_count == 0 and err_count >= int(cfg["MAX_CONSECUTIVE_FAILURES"]):
            logger.warning(
                "[%s] yedek deneme (%s) başarısız — kalan %d ticker atlandı.",
                tf, p_try, len(todo2),
            )
            break
    return frames, chunk_errors


def _new_dl_stats() -> dict[str, Any]:
    return {
        "requested": 0,
        "cached_tail": 0,       # önbellekten tazelenen (kuyruk indirildi)
        "cached_fallback": 0,   # kuyruk indirilemedi, önbellekteki veri kullanıldı
        "full_downloaded": 0,   # önbellekte yoktu, tam indirildi
        "full_refreshed": 0,    # düzeltme/bayatlık nedeniyle tam yeniden indirildi
        "cache_used": False,
    }


def download_frames_with_cache(
    tickers: list[str],
    tf: str,
    cfg: dict[str, Any],
    logger: logging.Logger,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    use_cache: bool = True,
    stats_out: Optional[dict[str, Any]] = None,
) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    """Ticker listesi için OHLCV çerçevelerini disk önbelleğiyle indirir.

    * Önbellekte olan hisseler: yalnızca kısa kuyruk indirilir, ortak kapanışlar
      önbellekle karşılaştırılır; uyumluysa birleştirilir, değilse tam indirilir.
    * Önbellekte olmayan hisseler: tam geçmiş (1d max / 1h 730d + yedekler).
    * Önbellek yazımı çağrı sonunda tek seferde atomik yapılır.
    """
    tickers = list(tickers)
    stats = _new_dl_stats()
    stats["requested"] = len(tickers)
    if not tickers:
        if stats_out is not None:
            stats_out.update(stats)
        return {}, {}

    spec = cfg["TIMEFRAMES"][tf]
    interval = str(spec["interval"])
    period = str(spec["period"])
    cache_on = bool(use_cache and cfg.get("USE_CACHE", True))
    stats["cache_used"] = cache_on
    cache: dict[str, pd.DataFrame] = _load_cache(tf, cfg, logger) if cache_on else {}
    tail_period = str((cfg.get("CACHE_TAIL_PERIOD") or {}).get(tf) or CACHE_TAIL_PERIODS.get(tf, ""))
    cached_tickers = [t for t in tickers if cache_on and t in cache and tail_period]
    uncached = [t for t in tickers if t not in cached_tickers]
    result: dict[str, pd.DataFrame] = {}
    errors: dict[str, str] = {}
    total = max(1, len(tickers))
    done = 0

    def _report(extra: int = 0) -> None:
        if progress_cb is not None:
            progress_cb(min(total, done + extra), total)

    # 1) Önbellek dışı hisseler: tam geçmiş indirme (yedek periyotlarla)
    if uncached:
        def _full_cb(d: int, count: int) -> None:
            _report(min(d, len(uncached)))

        got, errs = _download_full_with_fallbacks(
            uncached, tf, interval, period, cfg, logger, progress_cb=_full_cb,
        )
        errors.update(errs)
        for t, raw_df in got.items():
            df = _drop_partial_last_bar(raw_df, interval)
            if df.empty:
                continue
            result[t] = df
            stats["full_downloaded"] += 1
            if cache_on:
                cache[t] = df
        done += len(uncached)
        _report()
        logger.info(
            "[%s] önbellek dışı tam indirme: %d/%d",
            tf, sum(1 for t in uncached if t in result), len(uncached),
        )

    # 2) Önbellekteki hisseler: kısa kuyruk indir + ortak barlarla doğrula
    needs_full: list[str] = []
    if cached_tickers:
        tail_len = len(cached_tickers)

        def _tail_cb(d: int, count: int) -> None:
            _report(min(d, tail_len))

        tail_raw, tail_errs = _download_chunks(
            cached_tickers, tail_period, interval, cfg, logger, progress_cb=_tail_cb,
        )
        for t in cached_tickers:
            if t in tail_raw:
                tail_df = _drop_partial_last_bar(tail_raw[t], interval)
                merged = _merge_cached_tail(cache[t], tail_df) if not tail_df.empty else None
                if merged is not None:
                    cache[t] = merged
                    result[t] = merged
                    stats["cached_tail"] += 1
                else:
                    needs_full.append(t)
            elif t in tail_errs:
                logger.warning(
                    "[%s] %s kuyruk indirilemedi (%s) — önbellekteki veri kullanılıyor.",
                    tf, t, tail_errs[t],
                )
                result[t] = cache[t]
                stats["cached_fallback"] += 1
            else:
                # Yanıt başarılı ama ticker yok: işlem görmüyor olabilir, tam indirmeyle doğrula.
                needs_full.append(t)
        done += tail_len
        _report()

    # 3) Düzeltme/bayatlık/eksik kuyruk: tam yeniden indirme
    if needs_full:
        logger.info(
            "[%s] %d hisse için tam yeniden indirme (düzeltme/bayatlık): %s",
            tf, len(needs_full),
            ", ".join(_short_ticker(t) for t in needs_full[:8]) + ("..." if len(needs_full) > 8 else ""),
        )
        got, errs = _download_full_with_fallbacks(
            needs_full, tf, interval, period, cfg, logger, progress_cb=None,
        )
        errors.update(errs)
        for t in needs_full:
            raw_df = got.get(t)
            if raw_df is None:
                cache.pop(t, None)
                continue
            df = _drop_partial_last_bar(raw_df, interval)
            if df.empty:
                cache.pop(t, None)
                continue
            result[t] = df
            stats["full_refreshed"] += 1
            cache[t] = df

    if cache_on:
        _save_cache(tf, cache, cfg, logger)

    result = {t: result[t] for t in tickers if t in result}
    logger.info(
        "[%s] veri hazır: %d/%d | kuyruk taze %d | tam indirilen %d | tam yenilenen %d | önbellekten %d",
        tf, len(result), len(tickers), stats["cached_tail"], stats["full_downloaded"],
        stats["full_refreshed"], stats["cached_fallback"],
    )
    if stats_out is not None:
        stats_out.update(stats)
    return result, errors


def _format_ts(ts: Any, tf: str) -> str:
    t = pd.Timestamp(ts)
    if t.tzinfo is not None:
        t = t.tz_convert(EXCHANGE_TZ)
    return t.strftime("%Y-%m-%d") if tf == "1d" else t.strftime("%Y-%m-%d %H:%M")


# =============================================================================
# 2) İNDİKATÖR KATMANI — nedensel MOST + ZigZag + sinyal durum makinesi
# =============================================================================

def bist_tick_sizes(prices: np.ndarray) -> np.ndarray:
    """BIST pay fiyat adımları (TL): fiyat kademesine göre tick boyutu."""
    p = np.asarray(prices, dtype=np.float64)
    tick = np.full(p.shape[0], 0.01, dtype=np.float64)
    tick = np.where(p >= 20.0, 0.02, tick)
    tick = np.where(p >= 50.0, 0.05, tick)
    tick = np.where(p >= 100.0, 0.10, tick)
    tick = np.where(p >= 250.0, 0.25, tick)
    tick = np.where(p >= 500.0, 0.50, tick)
    tick = np.where(p >= 1000.0, 1.00, tick)
    tick = np.where(p >= 2500.0, 2.50, tick)
    return tick


def _rolling_extrema_offsets(high: np.ndarray, low: np.ndarray, depth: int) -> tuple[np.ndarray, np.ndarray]:
    """ta.lowestbars / ta.highestbars karşılığı: offset 0 = güncel bar."""
    n = low.shape[0]
    p_lw = np.full(n, -1, dtype=np.int64)
    p_hg = np.full(n, -1, dtype=np.int64)
    if depth >= 1 and n >= depth:
        low_w = np.lib.stride_tricks.sliding_window_view(low, depth)
        high_w = np.lib.stride_tricks.sliding_window_view(high, depth)
        p_lw[depth - 1:] = np.argmin(low_w[:, ::-1], axis=1)
        p_hg[depth - 1:] = np.argmax(high_w[:, ::-1], axis=1)
    return p_lw, p_hg


def compute_zigzag_zzbg(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    depth: int,
    deviation_ticks: float,
    backstep: int,
    tick_sizes: Optional[np.ndarray] = None,
    extrema: Optional[tuple[np.ndarray, np.ndarray]] = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """ZZBG onaylı pivot serileri: (last_high, last_low, paired_low).

    paired_low[i], last_high[i] tepe onayıyla eşleşen ve o tepeyi oluşturan
    yükselişin başladığı onaylı diptir. Pine v6 ZZBG portu; yalnızca kapanmış
    bar verisi kullanılır, Deviation tick cinsindendir ve BIST fiyat
    kademeleriyle çarpılır.
    """
    high = np.asarray(high, dtype=np.float64)
    low = np.asarray(low, dtype=np.float64)
    close = np.asarray(close, dtype=np.float64)
    n = high.shape[0]
    depth = int(depth)
    backstep = int(backstep)
    dev_ticks = float(deviation_ticks)
    if depth < 1:
        raise ValueError("ZZBG_DEPTH >= 1 olmalı.")
    if backstep < 1:
        raise ValueError("ZZBG_BACKSTEP >= 1 olmalı.")
    if dev_ticks < 0:
        raise ValueError("ZZBG_DEVIATION_TICKS >= 0 olmalı.")

    if extrema is None:
        p_lw, p_hg = _rolling_extrema_offsets(high, low, depth)
    else:
        p_lw, p_hg = extrema
    ticks = bist_tick_sizes(close) if tick_sizes is None else np.asarray(tick_sizes, dtype=np.float64)

    last_high = np.full(n, np.nan, dtype=np.float64)
    last_low = np.full(n, np.nan, dtype=np.float64)
    paired_low = np.full(n, np.nan, dtype=np.float64)
    max_lookback = 4900
    lw = 1
    hg = 1
    lh: Optional[int] = None
    ll: Optional[int] = None
    down_bs: Optional[int] = None
    down_prev: Optional[bool] = None
    prev_highing: Optional[bool] = None
    prev_lowing: Optional[bool] = None
    cur_high = float("nan")
    cur_low = float("nan")
    cur_pair_low = float("nan")

    for i in range(n):
        lw += 1
        hg += 1
        if lw > max_lookback:
            lw = max_lookback
        if hg > max_lookback:
            hg = max_lookback

        pi_low = int(p_lw[i])
        pi_high = int(p_hg[i])

        if pi_low < 0:
            lowing: Optional[bool] = None
        else:
            lowing = (lw == pi_low) or (low[i] - low[i - pi_low] > dev_ticks * ticks[i])
        if pi_high < 0:
            highing: Optional[bool] = None
        else:
            highing = (hg == pi_high) or (high[i - pi_high] - high[i] > dev_ticks * ticks[i])

        if prev_highing is None:
            lh = None
        elif not prev_highing:
            lh = 0
        else:
            lh = (lh + 1) if lh is not None else None
        if prev_lowing is None:
            ll = None
        elif not prev_lowing:
            ll = 0
        else:
            ll = (ll + 1) if ll is not None else None

        if lh is None or ll is None:
            cond: Optional[bool] = None
        else:
            cond = not (lh > ll)
        if cond is None:
            down_bs = None
        elif cond:
            down_bs = 0
        else:
            down_bs = (down_bs + 1) if down_bs is not None else None
        down_now: Optional[bool] = None if down_bs is None else (down_bs >= backstep)

        lower = False
        j_lw = i - min(lw, max_lookback)
        if pi_low >= 0 and j_lw >= 0:
            lower = bool(low[j_lw] > low[i - pi_low])
        higher = False
        j_hg = i - min(hg, max_lookback)
        if pi_high >= 0 and j_hg >= 0:
            higher = bool(high[j_hg] < high[i - pi_high])

        prev_down_bool = bool(down_prev) if down_prev is not None else False
        if pi_low >= 0 and lw != pi_low and ((not prev_down_bool) or lower):
            lw = pi_low if pi_low < hg else 0
            if lw > max_lookback:
                lw = max_lookback
        if pi_high >= 0 and hg != pi_high and (prev_down_bool or higher):
            hg = pi_high if pi_high < lw else 0
            if hg > max_lookback:
                hg = max_lookback

        if down_prev is not None and down_now is not None and down_now != down_prev:
            if down_now:
                off = min(hg, max_lookback)
                k = i - off
                if 0 <= k < n:
                    cur_high = high[k]
                    cur_pair_low = cur_low
            else:
                off = min(lw, max_lookback)
                k = i - off
                if 0 <= k < n:
                    cur_low = low[k]

        last_high[i] = cur_high
        last_low[i] = cur_low
        paired_low[i] = cur_pair_low
        prev_highing = highing
        prev_lowing = lowing
        down_prev = down_now

    return last_high, last_low, paired_low


def compute_most(close: np.ndarray, period: int, percent: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """MOST: dönüş (exmov, most, cross_up). Tamamen nedensel."""
    close = np.asarray(close, dtype=np.float64)
    n = close.shape[0]
    pct = float(percent) / 100.0
    period = int(period)
    exmov = (
        pd.Series(close, dtype="float64")
        .ewm(span=period, adjust=False, min_periods=period)
        .mean()
        .to_numpy(dtype=np.float64)
    )
    most = np.full(n, np.nan, dtype=np.float64)
    cross_up = np.zeros(n, dtype=bool)
    start = period - 1
    if n <= start:
        return exmov, most, cross_up
    most[start] = exmov[start] * (1.0 - pct)
    for i in range(start + 1, n):
        ex = exmov[i]
        prev = most[i - 1]
        if ex > prev:
            lower = ex * (1.0 - pct)
            most[i] = lower if lower > prev else prev
        else:
            most[i] = ex * (1.0 + pct)
    cross_up[1:] = (exmov[1:] > most[1:]) & (exmov[:-1] <= most[:-1])
    return exmov, most, cross_up


def compute_high52_pos(
    high: np.ndarray,
    close: np.ndarray,
    lookback: int = 252,
    min_periods: int = 60,
) -> np.ndarray:
    """Close / son N bar en yüksek High * 100 (52 hafta zirvesine yakınlık, %)."""
    high = np.asarray(high, dtype=np.float64)
    close = np.asarray(close, dtype=np.float64)
    if close.shape[0] == 0:
        return np.zeros(0, dtype=np.float64)
    hi = (
        pd.Series(high, dtype="float64")
        .rolling(int(lookback), min_periods=int(min_periods))
        .max()
        .to_numpy(dtype=np.float64)
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        return close / hi * 100.0


def compute_trend_long(
    close: np.ndarray, fast: int = 50, slow: int = 200
) -> np.ndarray:
    """SMA(fast) > SMA(slow) ise 1, değilse 0; yetersiz geçmişte NaN."""
    cs = pd.Series(np.asarray(close, dtype=np.float64), dtype="float64")
    sma_fast = cs.rolling(int(fast), min_periods=int(fast)).mean().to_numpy(dtype=np.float64)
    sma_slow = cs.rolling(int(slow), min_periods=int(slow)).mean().to_numpy(dtype=np.float64)
    return np.where(
        np.isfinite(sma_fast) & np.isfinite(sma_slow),
        (sma_fast > sma_slow).astype(float),
        np.nan,
    )


def compute_rsi(close: np.ndarray, period: int = 14) -> np.ndarray:
    """Wilder RSI (ewm alpha=1/period); yetersiz geçmişte NaN."""
    close = np.asarray(close, dtype=np.float64)
    n = close.shape[0]
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    delta = pd.Series(close, dtype="float64").diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    ag = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean().to_numpy(dtype=np.float64)
    al = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean().to_numpy(dtype=np.float64)
    rsi = np.full(n, np.nan, dtype=np.float64)
    valid = np.isfinite(ag) & np.isfinite(al)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = ag / al
        val = 100.0 - 100.0 / (1.0 + rs)
    rsi[valid] = val[valid]
    rsi[valid & (al <= 0) & (ag > 0)] = 100.0
    rsi[valid & (ag <= 0) & (al > 0)] = 0.0
    rsi[valid & (ag <= 0) & (al <= 0)] = 50.0
    return rsi


def compute_atr(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14
) -> np.ndarray:
    """Wilder ATR (fiyat birimi); yetersiz geçmişte NaN."""
    high = np.asarray(high, dtype=np.float64)
    low = np.asarray(low, dtype=np.float64)
    close = np.asarray(close, dtype=np.float64)
    n = close.shape[0]
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    hs = pd.Series(high, dtype="float64")
    ls = pd.Series(low, dtype="float64")
    prev_c = pd.Series(close, dtype="float64").shift(1)
    tr = pd.concat([hs - ls, (hs - prev_c).abs(), (ls - prev_c).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean().to_numpy(dtype=np.float64)


def compute_score(
    trend_long: np.ndarray,
    vol_ratio: np.ndarray,
    high52_pos: np.ndarray,
    rsi14: np.ndarray,
    atr_pct: np.ndarray,
) -> np.ndarray:
    """0-5 skor: trend + hacim + 52H + RSI + ATR koşullarının toplamı."""
    tl = np.asarray(trend_long, dtype=np.float64)
    vr = np.asarray(vol_ratio, dtype=np.float64)
    h52 = np.asarray(high52_pos, dtype=np.float64)
    rsi = np.asarray(rsi14, dtype=np.float64)
    atr = np.asarray(atr_pct, dtype=np.float64)
    with np.errstate(invalid="ignore"):
        return (
            (tl == 1.0).astype(np.int64)
            + (vr < 3.0).astype(np.int64)
            + (h52 >= 90.0).astype(np.int64)
            + ((rsi >= 60.0) & (rsi < 70.0)).astype(np.int64)
            + ((atr >= 2.5) & (atr < 6.0)).astype(np.int64)
        )


def compute_zigzag(
    high: np.ndarray, low: np.ndarray, dev_pct: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Parametrik yüzde ZigZag (repaint yok): onaylı last_high, last_low, paired_low.

    paired_low[i], last_high[i] tepe onayıyla eşleşen ve o tepeyi oluşturan
    yükselişin başladığı onaylı diptir.
    """
    high = np.asarray(high, dtype=np.float64)
    low = np.asarray(low, dtype=np.float64)
    n = high.shape[0]
    frac = float(dev_pct) / 100.0
    if not (0.0 < frac < 1.0):
        raise ValueError("ZIGZAG_DEV 0-100 arasında olmalı.")
    last_high = np.full(n, np.nan, dtype=np.float64)
    last_low = np.full(n, np.nan, dtype=np.float64)
    paired_low = np.full(n, np.nan, dtype=np.float64)
    direction = 0
    cand_high = np.nan
    cand_low = np.nan
    lh = np.nan
    ll = np.nan
    cur_pair_low = np.nan
    for i in range(n):
        h = high[i]
        l = low[i]
        if np.isnan(h) or np.isnan(l):
            last_high[i], last_low[i] = lh, ll
            paired_low[i] = cur_pair_low
            continue
        if direction == 0:
            if np.isnan(cand_high):
                cand_high, cand_low = h, l
            else:
                if h > cand_high:
                    cand_high = h
                if l < cand_low:
                    cand_low = l
            hit_high = l <= cand_high * (1.0 - frac)
            hit_low = h >= cand_low * (1.0 + frac)
            if hit_high and hit_low:
                if (cand_high - l) / cand_high >= (h - cand_low) / cand_low:
                    hit_low = False
                else:
                    hit_high = False
            if hit_high:
                lh = cand_high
                cur_pair_low = ll
                direction = -1
                cand_low = l
            elif hit_low:
                ll = cand_low
                direction = 1
                cand_high = h
        elif direction == 1:
            if h > cand_high:
                cand_high = h
            if l <= cand_high * (1.0 - frac):
                lh = cand_high
                cur_pair_low = ll
                direction = -1
                cand_low = l
        else:
            if l < cand_low:
                cand_low = l
            if h >= cand_low * (1.0 + frac):
                ll = cand_low
                direction = 1
                cand_high = h
        last_high[i], last_low[i] = lh, ll
        paired_low[i] = cur_pair_low
    return last_high, last_low, paired_low


def compute_signal_state(
    close: np.ndarray,
    last_high: np.ndarray,
    cross_up: np.ndarray,
    cross_down: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Yeni tepe onayı → MOST aşağı kesişimi → MOST yukarı kesişimi durum makinesi.

    Dönüş:
      signal_entry : giriş sinyali (geri çekilme sonrası MOST yukarı kesişimi)
      armed_active : tepe onayı aktif ve sinyal henüz üretilmemiş (izleme)
      armed_age    : tepe onayından (close > last_high ilk bar) bu yana geçen bar
      pullback_age : MOST aşağı kesişiminden bu yana geçen bar; geri çekilme yoksa -1
    """
    close = np.asarray(close, dtype=np.float64)
    last_high = np.asarray(last_high, dtype=np.float64)
    cross_up = np.asarray(cross_up, dtype=bool)
    cross_down = np.asarray(cross_down, dtype=bool)
    n = close.shape[0]
    signal_entry = np.zeros(n, dtype=bool)
    armed_active = np.zeros(n, dtype=bool)
    armed_age = np.full(n, -1, dtype=np.int64)
    pullback_age = np.full(n, -1, dtype=np.int64)
    armed = False
    pulled = False
    above_prev = False
    a = -1
    pb = -1
    for i in range(n):
        lh = last_high[i]
        above = (not np.isnan(lh)) and (close[i] > lh)
        if not armed:
            if above and not above_prev:
                armed = True
                pulled = False
                a = 0
                pb = -1
        else:
            a += 1
            if cross_down[i] and not pulled:
                pulled = True
                pb = 0
            elif pulled:
                pb += 1
            if pulled and bool(cross_up[i]):
                signal_entry[i] = True
                armed_age[i] = a
                pullback_age[i] = pb
                armed = False
                pulled = False
                a = -1
                pb = -1
        if armed:
            armed_active[i] = True
            armed_age[i] = a
            if pulled:
                pullback_age[i] = pb
        above_prev = above
    return signal_entry, armed_active, armed_age, pullback_age


def evaluate_ticker(
    df: pd.DataFrame, ticker: str, tf: str, cfg: dict[str, Any]
) -> Optional[dict[str, Any]]:
    """Bir hissenin son kapanmış barı için sinyal durumunu değerlendirir."""
    n = len(df)
    if n == 0:
        return None
    close = df["Close"].to_numpy(dtype=np.float64)
    high = df["High"].to_numpy(dtype=np.float64)
    low = df["Low"].to_numpy(dtype=np.float64)
    volume = df["Volume"].to_numpy(dtype=np.float64)

    exmov, most, cross_up = compute_most(close, int(cfg["MOST_PERIOD"]), float(cfg["MOST_PERCENT"]))
    engine = str(cfg.get("ENGINE", "classic_pct")).lower()
    if engine == "zzbg":
        zp = cfg["ZZBG_PARAMS"][tf]
        last_high, _last_low, paired_low = compute_zigzag_zzbg(
            high, low, close,
            int(zp["depth"]), float(zp["deviation_ticks"]), int(zp["backstep"]),
        )
    elif engine == "classic_pct":
        last_high, _last_low, paired_low = compute_zigzag(high, low, float(cfg["ZIGZAG_DEV"]))
    else:
        raise ValueError(f"Bilinmeyen ENGINE: {engine}")

    vol_p = int(cfg["VOL_MA_PERIOD"])
    vol_sma = (
        pd.Series(volume, dtype="float64")
        .rolling(window=vol_p, min_periods=vol_p)
        .mean()
        .to_numpy(dtype=np.float64)
    )
    cross_down = np.zeros(n, dtype=bool)
    if n > 1:
        cross_down[1:] = (exmov[1:] < most[1:]) & (exmov[:-1] >= most[:-1])
    signal_entry, bos_active, bos_age_arr, pullback_age_arr = compute_signal_state(
        close, last_high, cross_up, cross_down
    )
    rules = tf_strategy(cfg, tf)
    scan_id = str(cfg.get("SCAN_ID", "tarama1"))
    entry_scans = tuple(str(x) for x in (rules.get("entry_scans") or ()))
    hmin_raw = rules.get("entry_high52_min")
    high52_min = float(hmin_raw) if hmin_raw is not None else None
    high52_pos = compute_high52_pos(
        high, close,
        int(cfg.get("HIGH52_LOOKBACK", 252)),
        int(cfg.get("HIGH52_MIN_PERIODS", 60)),
    )
    trend_long = compute_trend_long(close)
    rsi14 = compute_rsi(close)
    atr14 = compute_atr(high, low, close)
    with np.errstate(divide="ignore", invalid="ignore"):
        vol_ratio_arr = volume / vol_sma
        atr_pct_arr = atr14 / close * 100.0
    score_arr = compute_score(trend_long, vol_ratio_arr, high52_pos, rsi14, atr_pct_arr)

    def entry_filter_ok(i: int) -> bool:
        if not rules or scan_id not in entry_scans:
            return False
        if high52_min is not None:
            pos_i = high52_pos[i] if 0 <= i < n else float("nan")
            if not (np.isfinite(pos_i) and pos_i >= high52_min):
                return False
        if bool(rules.get("entry_trend_long")):
            tl_i = trend_long[i] if 0 <= i < n else float("nan")
            if not (np.isfinite(tl_i) and tl_i == 1.0):
                return False
        return True

    def valid_signal_at(i: int) -> tuple[bool, float]:
        if not bool(signal_entry[i]):
            return False, float("nan")
        # Yapısal SL şartı: tepeyi oluşturan yükselişin onaylı dibi mevcut ve
        # girişin (sinyal kapanışı) altında olmalı.
        ll_i = paired_low[i]
        if not (np.isfinite(ll_i) and np.isfinite(close[i]) and close[i] > 0.0 and ll_i < close[i]):
            return False, float("nan")
        # Zaman dilimine özel giriş filtresi (tarama + 52H + gerekirse trend).
        if not entry_filter_ok(i):
            return False, float("nan")
        lh_i = last_high[i]
        rr = (lh_i - close[i]) / (close[i] - ll_i) if (np.isfinite(lh_i) and lh_i > close[i]) else float("nan")
        return True, float(rr)

    i = n - 1
    now_valid, now_rr = valid_signal_at(i)
    vol_ratio = float(volume[i] / vol_sma[i]) if (np.isfinite(vol_sma[i]) and vol_sma[i] > 0) else float("nan")
    risk_pct = (
        float((close[i] - paired_low[i]) / close[i] * 100.0)
        if np.isfinite(paired_low[i]) and close[i] > 0 else float("nan")
    )
    ext_pct = (
        float((close[i] / last_high[i] - 1.0) * 100.0)
        if np.isfinite(last_high[i]) and last_high[i] > 0 and close[i] > 0 else float("nan")
    )
    dist_most = (
        float((close[i] / most[i] - 1.0) * 100.0)
        if np.isfinite(most[i]) and most[i] > 0 else float("nan")
    )

    lookback = int(cfg["TIMEFRAMES"][tf].get("recent_bars", 10))
    recent: list[dict[str, Any]] = []
    start = max(0, n - lookback)
    for j in range(start, n):
        ok, rr_j = valid_signal_at(j)
        if ok:
            recent.append({
                "ticker": ticker,
                "signal_time": _format_ts(df.index[j], tf),
                "bars_ago": int(n - 1 - j),
                "close": float(close[j]),
                "sl": float(paired_low[j]) if np.isfinite(paired_low[j]) else None,
                "ref_high": float(last_high[j]) if np.isfinite(last_high[j]) else None,
                "ref_rr": float(rr_j) if np.isfinite(rr_j) else None,
                "vol_ratio": float(volume[j] / vol_sma[j]) if np.isfinite(vol_sma[j]) and vol_sma[j] > 0 else None,
                "pullback_age": int(pullback_age_arr[j]) if int(pullback_age_arr[j]) >= 0 else None,
                "ext_pct": float((close[j] / last_high[j] - 1.0) * 100.0)
                if np.isfinite(last_high[j]) and last_high[j] > 0 else None,
                "high52_pos": float(high52_pos[j]) if np.isfinite(high52_pos[j]) else None,
                "trend_long": int(trend_long[j]) if np.isfinite(trend_long[j]) else None,
                "rsi_14": float(rsi14[j]) if np.isfinite(rsi14[j]) else None,
                "atr_pct": float(atr_pct_arr[j]) if np.isfinite(atr_pct_arr[j]) else None,
                "score": int(score_arr[j]) if np.isfinite(score_arr[j]) else None,
            })

    status = "SIGNAL" if now_valid else ("WATCH" if bool(bos_active[i]) else "NEUTRAL")
    bos_age = int(bos_age_arr[i]) if int(bos_age_arr[i]) >= 0 else 0
    pb_age = int(pullback_age_arr[i]) if int(pullback_age_arr[i]) >= 0 else None
    row = {
        "ticker": ticker,
        "timeframe": tf,
        "status": status,
        "signal_time": _format_ts(df.index[i], tf),
        "close": float(close[i]),
        "volume": float(volume[i]),
        "vol_sma": float(vol_sma[i]) if np.isfinite(vol_sma[i]) else None,
        "vol_ratio": vol_ratio if np.isfinite(vol_ratio) else None,
        "exmov": float(exmov[i]) if np.isfinite(exmov[i]) else None,
        "most": float(most[i]) if np.isfinite(most[i]) else None,
        "sl": float(paired_low[i]) if np.isfinite(paired_low[i]) else None,
        "ref_high": float(last_high[i]) if np.isfinite(last_high[i]) else None,
        "ref_rr": float(now_rr) if np.isfinite(now_rr) else None,
        "risk_pct": risk_pct if np.isfinite(risk_pct) else None,
        "ext_pct": ext_pct if np.isfinite(ext_pct) else None,
        "high52_pos": float(high52_pos[i]) if np.isfinite(high52_pos[i]) else None,
        "trend_long": int(trend_long[i]) if np.isfinite(trend_long[i]) else None,
        "rsi_14": float(rsi14[i]) if np.isfinite(rsi14[i]) else None,
        "atr_pct": float(atr_pct_arr[i]) if np.isfinite(atr_pct_arr[i]) else None,
        "score": int(score_arr[i]) if np.isfinite(score_arr[i]) else None,
        "entry_scan_ok": bool(rules and scan_id in entry_scans),
        "entry_filter_ok": bool(entry_filter_ok(i)),
        "dist_most_pct": dist_most if np.isfinite(dist_most) else None,
        "bos_active": bool(bos_active[i]),
        "bos_age": int(bos_age),
        "pullback_age": pb_age,
        "cross_up": bool(cross_up[i]),
        "cross_down": bool(cross_down[i]),
        "signal_entry_raw": bool(signal_entry[i]),
        "bars": int(n),
        "data_start": _format_ts(df.index[0], tf),
        "recent": recent,
    }
    return row


# =============================================================================
# 3) TARAMA MOTORU
# =============================================================================

class _ProgressLine:
    """Tek satırda güncellenen yüzde göstergesi.

    TTY'de aynı satırı '\\r' ile yerinde günceller; TTY değilse (çıktı yönlendirildiyse)
    yalnızca yüzde tam sayısı değiştikçe satır basar. Gösterge her zaman tek satırdır.
    """

    def __init__(self, stream: Any = None, width: int = 110) -> None:
        self.stream = stream if stream is not None else sys.stdout
        self._width = int(width)
        self._last_len = 0
        self._last_plain_pct = -1
        self._plain_last = ""
        self._finished = False
        try:
            self._tty = bool(self.stream.isatty())
        except Exception:
            self._tty = False

    def _fmt(self, pct: float, text: str) -> str:
        line = f"[%{pct:5.1f}] {text}"
        if len(line) > self._width:
            line = line[: self._width - 1] + "…"
        return line

    def update(self, pct: float, text: str) -> None:
        if self._finished:
            return
        pct = max(0.0, min(100.0, float(pct)))
        line = self._fmt(pct, text)
        if self._tty:
            pad = max(0, self._last_len - len(line))
            self.stream.write("\r" + line + (" " * pad))
            self.stream.flush()
            self._last_len = len(line)
            return
        ipct = int(pct)
        if ipct != self._last_plain_pct:
            self._last_plain_pct = ipct
            self._plain_last = line
            self.stream.write(line + "\n")
            self.stream.flush()

    def finish(self, text: str) -> None:
        if self._finished:
            return
        line = self._fmt(100.0, text)
        if self._tty:
            pad = max(0, self._last_len - len(line))
            self.stream.write("\r" + line + (" " * pad) + "\n")
        elif line != self._plain_last:
            self.stream.write(line + "\n")
        self.stream.flush()
        self._finished = True


def scan_timeframe(
    tickers: list[str],
    tf: str,
    scan_cfgs: dict[str, dict[str, Any]],
    logger: logging.Logger,
    progress: Optional[_ProgressLine] = None,
) -> dict[str, dict[str, Any]]:
    """Bir zaman dilimini tek sefer indirir, tüm profilleri aynı seriden değerlendirir.

    Dönen: {scan_id: {"rows": ..., "failures": ..., "info": ...}}.
    """
    first_cfg = next(iter(scan_cfgs.values()))
    spec = first_cfg["TIMEFRAMES"][tf]
    interval = str(spec["interval"])
    period = str(spec["period"])
    dl_stats: dict[str, Any] = {}

    def _tick(pct: float, msg: str) -> None:
        if progress is not None:
            progress.update(pct, f"{tf} tarama ? {msg}")

    def _dl_cb(done: int, total: int) -> None:
        _tick(85.0 * done / max(1, total), f"indirme {done}/{total}")

    logger.info(
        "[%s] veri haz?rlan?yor: %d ticker | ?nbellek=%s | period=%s",
        tf, len(tickers), bool(first_cfg.get("USE_CACHE", True)), period,
    )
    raw_frames, chunk_errors = download_frames_with_cache(
        list(tickers), tf, first_cfg, logger,
        progress_cb=_dl_cb, use_cache=bool(first_cfg.get("USE_CACHE", True)),
        stats_out=dl_stats,
    )

    # De?erlendirme s?ras? ticker listesiyle ayn? kals?n (paralel indirme s?ras?ndan ba??ms?z).
    raw_frames = {t: raw_frames[t] for t in tickers if t in raw_frames}

    cache_info = {
        "cached_tail": int(dl_stats.get("cached_tail", 0)),
        "cached_fallback": int(dl_stats.get("cached_fallback", 0)),
        "full_downloaded": int(dl_stats.get("full_downloaded", 0)),
        "full_refreshed": int(dl_stats.get("full_refreshed", 0)),
    }
    out: dict[str, dict[str, Any]] = {}
    for sid, cfg in scan_cfgs.items():
        failures: dict[str, str] = {}
        for t in tickers:
            if t in raw_frames:
                continue
            err = chunk_errors.get(t)
            failures[t] = f"indirme hatas?: {err}" if err else "veri yok"
        out[sid] = {
            "rows": {},
            "failures": failures,
            "info": {
                "ran": True,
                "requested": len(tickers),
                "downloaded": len(raw_frames),
                "evaluated": 0,
                "insufficient": 0,
                "failed": len(failures),
                "cache": dict(cache_info),
            },
        }

    eval_total = max(1, len(raw_frames))
    for k, (t, raw_df) in enumerate(raw_frames.items(), start=1):
        df = _drop_partial_last_bar(raw_df, interval)
        for sid, cfg in scan_cfgs.items():
            state = out[sid]
            info = state["info"]
            if len(df) == 0:
                state["failures"][t] = "veri yok"
                info["insufficient"] += 1
                continue
            try:
                row = evaluate_ticker(df, t, tf, cfg)
            except Exception as exc:
                state["failures"][t] = f"değerlendirme hatası: {exc}"
                row = None
            if row is None:
                state["failures"].setdefault(t, "değerlendirme başarısız")
                info["insufficient"] += 1
            else:
                state["rows"][t] = row
                info["evaluated"] += 1
        _tick(90.0 + 10.0 * k / eval_total, f"değerlendirme {k}/{len(raw_frames)}")

    summary_parts: list[str] = []
    for sid, cfg in scan_cfgs.items():
        state = out[sid]
        info = state["info"]
        info["failed"] = len(state["failures"])
        n_sig = sum(1 for r in state["rows"].values() if r["status"] == "SIGNAL")
        logger.info(
            "[%s][%s] tarama bitti: %d/%d değerlendirildi, %d sinyal, %d izleme, %d elenen",
            cfg.get("SCAN_LABEL", sid), tf, info["evaluated"], len(tickers), n_sig,
            sum(1 for r in state["rows"].values() if r["status"] == "WATCH"),
            len(state["failures"]),
        )
        summary_parts.append(
            f"{cfg.get('SCAN_LABEL', sid)}: {info['evaluated']}/{len(tickers)} · {n_sig} sinyal · {len(state['failures'])} elenen"
        )
    if progress is not None:
        progress.finish(f"{tf} tarama bitti · " + " | ".join(summary_parts))
    return out


# =============================================================================
# 4) HTML RAPOR
# =============================================================================

def _esc(v: Any) -> str:
    return _html.escape(str(v), quote=True)


def _num(v: Any, d: int = 2, suffix: str = "") -> str:
    if v is None:
        return "—"
    try:
        f = float(v)
    except Exception:
        return "—"
    if not np.isfinite(f):
        return "—"
    return f"{f:,.{d}f}{suffix}"


def _table(headers: list[str], rows: list[list[Any]], table_id: str = "") -> str:
    if not rows:
        return '<div class="empty">Kayıt yok.</div>'
    id_attr = f' id="{_esc(table_id)}"' if table_id else ""
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = []
    for r in rows:
        cells = "".join(f"<td>{c}</td>" for c in r)
        body.append(f"<tr>{cells}</tr>")
    return (
        f'<div class="tbl-wrap"><table{id_attr} class="sortable">'
        f"<thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table></div>"
    )


def _short_ticker(ticker: str) -> str:
    """Görüntüleme için borsa uzantısını (.IS) atar: 'FENER.IS' → 'FENER'."""
    return BistLinks.short_ticker(ticker)


def _ticker_link(ticker: str) -> str:
    """Ticker kodunu Investing.com BIST grafik sayfasına bağlayan HTML linki üretir."""
    code = _short_ticker(ticker)
    href = BistLinks.investing_chart_url(code)
    return (
        f'<a class="tick" href="{_esc(href)}" target="_blank" '
        f'rel="noopener noreferrer">{_esc(code)}</a>'
    )


def _signal_cell(row: dict[str, Any]) -> str:
    return _ticker_link(row["ticker"])


def _scan_desc(rules: dict[str, Any]) -> str:
    scans = [str(x) for x in (rules.get("entry_scans") or ())]
    if set(scans) >= {"tarama1", "tarama2"}:
        return "Tarama 1+2"
    if scans == ["tarama1"]:
        return "Tarama 1"
    if scans == ["tarama2"]:
        return "Tarama 2"
    return "—"


def _entry_desc(rules: dict[str, Any]) -> str:
    parts = [_scan_desc(rules)]
    if bool(rules.get("entry_trend_long")):
        parts.append("SMA50 > SMA200")
    hmin = rules.get("entry_high52_min")
    if hmin is not None:
        parts.append(f"52H ≥ %{float(hmin):g}")
    return " + ".join(parts)


def _exit_desc(rules: dict[str, Any]) -> str:
    if str(rules.get("exit", "be")) == "atr_trail":
        return (
            f"Close < SL · MOST aşağı · +{float(rules.get('atr_trail_trigger_r', 1.0)):g}R sonrası "
            f"{float(rules.get('atr_trail_k', 2.5)):g}×ATR(14) iz takip"
        )
    return f"Close < SL · MOST aşağı · +{float(rules.get('breakeven_trigger_r', 1.5)):g}R sonrası BE"


def _sizing_desc(rules: dict[str, Any]) -> str:
    if str(rules.get("sizing", "equal")) == "score_exp":
        return f"exp({float(rules.get('score_exp_coef', 0.45)):g} × skor)"
    return "eşit ağırlık"


def _strategy_pills(cfg: dict[str, Any]) -> list[str]:
    r1 = tf_strategy(cfg, "1d")
    rh = tf_strategy(cfg, "1h")
    return [
        f'<span class="pill ok">Giriş filtresi <b>1d: {_esc(_entry_desc(r1))} · 1h: {_esc(_entry_desc(rh))}</b></span>',
        f'<span class="pill ok">Çıkış <b>1d: {_esc(_exit_desc(r1))} · 1h: {_esc(_exit_desc(rh))}</b></span>',
        f'<span class="pill">Boyutlandırma <b>1d: {_esc(_sizing_desc(r1))} · 1h: {_esc(_sizing_desc(rh))}</b></span>',
    ]


def _render_tf_tab(
    scan_id: str,
    tf: str,
    rows: dict[str, dict[str, Any]],
    failures: dict[str, str],
    info: dict[str, Any],
    cfg: dict[str, Any],
    active: bool = False,
) -> str:
    tf_rows = [r for r in rows.values() if r["timeframe"] == tf]
    is_zzbg_engine = str(cfg.get("ENGINE", "classic_pct")).lower() == "zzbg"
    dip_label = "ZZBG Dip" if is_zzbg_engine else "ZigZag Dip"
    engine_label = "ZZBG" if is_zzbg_engine else "ZigZag"
    signals = sorted(
        [r for r in tf_rows if r["status"] == "SIGNAL"],
        key=lambda r: (-(r.get("vol_ratio") or 0.0), r["ticker"]),
    )
    watch = sorted(
        [r for r in tf_rows if r["status"] == "WATCH"],
        key=lambda r: (r.get("bos_age", 0), -(r.get("vol_ratio") or 0.0), r["ticker"]),
    )
    recent_all: list[dict[str, Any]] = []
    for r in tf_rows:
        recent_all.extend(r.get("recent", []))
    recent_all.sort(key=lambda x: (x["signal_time"], x["ticker"]), reverse=True)

    sig_rows = []
    for r in signals:
        sig_rows.append([
            _signal_cell(r),
            _num(r["close"], 2),
            _esc(r["signal_time"]),
            _num(r["vol_ratio"], 2, "x"),
            _num(r.get("high52_pos"), 1, "%"),
            _num(r.get("trend_long"), 0),
            _num(r.get("score"), 0),
            _num(r["most"], 2),
            _num(r["exmov"], 2),
            _num(r["sl"], 2),
            _num(r["ref_high"], 2),
            _num(r["ext_pct"], 2, "%"),
            _num(r.get("pullback_age"), 0),
            _num(r["risk_pct"], 2, "%"),
            _num(r["dist_most_pct"], 2, "%"),
            _num(r["bars"], 0),
        ])
    sig_headers = ["Hisse", "Kapanış", "Sinyal Barı", "Hacim/SMA", "52H %", "Trend", "Skor", "MOST", "Exmov", f"SL ({dip_label})", "Ref Tepe", "Tepe Aşım %", "Geri Çekilme (bar)", "SL Mesafe %", "MOST Mesafe %", "Bar"]

    recent_rows = []
    for x in recent_all:
        recent_rows.append([
            _ticker_link(x["ticker"]),
            _esc(x["signal_time"]),
            f'{int(x["bars_ago"])} bar önce',
            _num(x["close"], 2),
            _num(x.get("sl"), 2),
            _num(x.get("ref_high"), 2),
            _num(x.get("ext_pct"), 2, "%"),
            _num(x.get("high52_pos"), 1, "%"),
            _num(x.get("score"), 0),
            _num(x.get("pullback_age"), 0),
            _num(x.get("vol_ratio"), 2, "x"),
        ])
    recent_headers = ["Hisse", "Sinyal Zamanı", "Tazelik", "Sinyal Kapanışı", f"SL ({dip_label})", "Ref Tepe", "Tepe Aşım %", "52H %", "Skor", "Geri Çekilme (bar)", "Hacim/SMA"]

    watch_rows = []
    for r in watch:
        last_sig = None
        if r.get("recent"):
            last_sig = r["recent"][-1]["signal_time"]
        watch_rows.append([
            _signal_cell(r),
            _num(r["close"], 2),
            _num(r["most"], 2),
            _num(r["exmov"], 2),
            _num(r["dist_most_pct"], 2, "%"),
            _num(r["vol_ratio"], 2, "x"),
            _num(r.get("high52_pos"), 1, "%"),
            _num(r.get("bos_age"), 0),
            _num(r.get("pullback_age"), 0),
            _esc(last_sig) if last_sig else "—",
            _num(r["bars"], 0),
        ])
    watch_headers = ["Hisse", "Kapanış", "MOST", "Exmov", "MOST Mesafe %", "Hacim/SMA", "52H %", "Kırılım Yaşı (bar)", "Geri Çekilme (bar)", "Son Sinyal", "Bar"]

    tf_label = "Günlük (1d)" if tf == "1d" else "Saatlik (1h)"
    recent_note = f"son {int(cfg['TIMEFRAMES'][tf].get('recent_bars', 10))} bar"
    rules = tf_strategy(cfg, tf)
    scan_key = str(cfg.get("SCAN_ID", scan_id))
    scan_allowed = bool(rules) and scan_key in tuple(str(x) for x in (rules.get("entry_scans") or ()))
    if scan_allowed:
        sig_hint = (
            f"Sinyal barı = son kapanmış {tf_label.lower()} mumu · Giriş filtresi: {_entry_desc(rules)} · "
            f"Çıkış: {_exit_desc(rules)} · Boyutlandırma: {_sizing_desc(rules)}. Sıralama hacim/SMA oranına göre."
        )
        watch_entry_hint = f"Giriş için ayrıca {_entry_desc(rules)} şartı aranır."
    else:
        sig_hint = (
            f"Sinyal barı = son kapanmış {tf_label.lower()} mumu. Bu dilimin giriş kuralı ({_entry_desc(rules)}) "
            "bu tarama profilinde geçerli değildir; güncel giriş sinyali üretilmez."
        )
        watch_entry_hint = "Bu dilimin giriş kuralı bu tarama profilinde geçerli değildir."
    panel_class = "tf-panel on" if active else "tf-panel"
    return f"""
    <section class="{panel_class}" id="tf-panel-{scan_id}-{tf}">
      <div class="mini-kpis">
        <div class="mini"><b>{info['evaluated']}</b><span>taranan hisse</span></div>
        <div class="mini accent"><b>{len(signals)}</b><span>güncel sinyal</span></div>
        <div class="mini"><b>{len(recent_all)}</b><span>{recent_note} sinyal</span></div>
        <div class="mini"><b>{len(watch)}</b><span>izleme (kırılım aktif)</span></div>
        <div class="mini"><b>{len(failures)}</b><span>elenen / veri yok</span></div>
      </div>

      <h2>{tf_label} — Güncel Giriş Sinyali Veren Hisseler <span class="badge">{len(signals)}</span></h2>
      <p class="hint">{_esc(sig_hint)}</p>
      {_table(sig_headers, sig_rows, f"signals-{scan_id}-{tf}")}

      <h2>{tf_label} — Son Sinyaller ({recent_note}) <span class="badge muted">{len(recent_all)}</span></h2>
      <p class="hint">Son {recent_note} içinde geçerli sinyal üretmiş tüm hisseler (güncel bar sinyali olmasa da).</p>
      {_table(recent_headers, recent_rows, f"recent-{scan_id}-{tf}")}

      <h2>{tf_label} — İzleme Listesi (Kırılım Aktif, MOST Aşağı Kesmesi / Yukarı Kesişimi Bekleniyor) <span class="badge muted">{len(watch)}</span></h2>
      <p class="hint">Close onaylı {engine_label} tepesini yukarı kırdı; MOST aşağı kesmesi (geri çekilme) sonrası MOST yukarı kesişimi giriş sinyalini tetikler (kapanışın tepe üzerinde olması gerekmez). {_esc(watch_entry_hint)}</p>
      {_table(watch_headers, watch_rows, f"watch-{scan_id}-{tf}")}

      <details class="fail-box">
        <summary>Taranamayan / elenen hisseler ({len(failures)})</summary>
        <div class="chips">
          {''.join(f'<span class="chip">{_esc(_short_ticker(t))} <small>{_esc(reason)}</small></span>' for t, reason in sorted(failures.items())) or '—'}
        </div>
      </details>
    </section>
    """


def _engine_desc(cfg: dict[str, Any], tf: Optional[str] = None) -> str:
    """Tarama motoru + ayarlarının kısa metni."""
    engine = str(cfg.get("ENGINE", "classic_pct")).lower()
    if engine == "zzbg":
        params = cfg.get("ZZBG_PARAMS") or {}
        if tf is not None:
            zp = params.get(tf) or {}
            return (
                f"ZZBG D{int(zp.get('depth', 0))}/Dev{float(zp.get('deviation_ticks', 0)):g}"
                f"/B{int(zp.get('backstep', 0))}"
            )
        return " · ".join(f"{t}: {_engine_desc(cfg, t)}" for t in ("1d", "1h"))
    return f"ZigZag %{float(cfg.get('ZIGZAG_DEV', 0)):g}"


def _engine_short(cfg: dict[str, Any]) -> str:
    return "ZZBG" if str(cfg.get("ENGINE", "classic_pct")).lower() == "zzbg" else "ZigZag"


def _ticker_chips(tickers: list[str]) -> str:
    if not tickers:
        return '<span class="muted">—</span>'
    return "".join(f'<span class="tk-chip">{_ticker_link(t)}</span>' for t in tickers)


def _scan_param_pills(cfg: dict[str, Any]) -> str:
    is_zzbg = str(cfg.get("ENGINE", "classic_pct")).lower() == "zzbg"
    pills: list[str] = []
    if is_zzbg:
        for _tf in ("1d", "1h"):
            _zp = (cfg.get("ZZBG_PARAMS") or {}).get(_tf) or {}
            pills.append(
                f'<span class="pill">ZZBG <b>{_tf}: D{int(_zp.get("depth", 0))} · '
                f'Dev{float(_zp.get("deviation_ticks", 0)):g} tick · B{int(_zp.get("backstep", 0))}</b></span>'
            )
    else:
        pills.append(f'<span class="pill">ZigZag <b>%{float(cfg["ZIGZAG_DEV"]):g}</b></span>')
    pills.append(f'<span class="pill">MOST <b>EMA({int(cfg["MOST_PERIOD"])}, %{float(cfg["MOST_PERCENT"]):g})</b></span>')
    pills.append('<span class="pill ok">Giriş: tepe onayı → MOST aşağı kesişimi → MOST yukarı kesişimi (sinyal barı kapanışı)</span>')
    pills.extend(_strategy_pills(cfg))
    return "\n      ".join(pills)


def _rule_note(cfg: dict[str, Any]) -> str:
    is_zzbg = str(cfg.get("ENGINE", "classic_pct")).lower() == "zzbg"
    engine_label = "ZZBG" if is_zzbg else "ZigZag"
    dip_label = "ZZBG Dip" if is_zzbg else "ZigZag Dip"
    r1 = tf_strategy(cfg, "1d")
    rh = tf_strategy(cfg, "1h")
    return (
        f"<b>Sinyal kuralı:</b> Close, onaylı {engine_label} tepesini (last_high) yukarı kırar → tepe onaylanır. "
        "MOST aşağı kesmesi (exmov &lt; most) beklenir; geri çekilme sonrası MOST yukarı kesişimi (exmov &gt; most) "
        "giriş sinyalidir; sinyal barı kapanışının onaylı tepenin üzerinde olması gerekmez. "
        "SL, onaylı tepeyi oluşturan yükselişin dibidir "
        f"(tepe onayıyla eşleşen {dip_label}) ve girişin altında olmalıdır; "
        "hacim koşulu ve ek eleme filtresi (geri çekilme yaşı, tepe aşımı, risk sınırı, min bar) yoktur. "
        "Giriş sinyal barı kapanışından yapılır. "
        f"<b>1d:</b> giriş {_esc(_entry_desc(r1))}; çıkış {_esc(_exit_desc(r1))}; boyut {_esc(_sizing_desc(r1))}. "
        f"<b>1h:</b> giriş {_esc(_entry_desc(rh))}; çıkış {_esc(_exit_desc(rh))} "
        f"(stop = max(SL, giriş, en yüksek − {float(rh.get('atr_trail_k', 2.5)):g}×ATR(14)), iz takip "
        f"+{float(rh.get('atr_trail_trigger_r', 1.0)):g}R'de devreye girer); boyut {_esc(_sizing_desc(rh))}; "
        "skor = (SMA50 > SMA200) + (Hacim/SMA20 < 3) + (52H ≥ %90) + (60 ≤ RSI14 < 70) + (2.5 ≤ ATR14% < 6). "
        "1h girişi yalnızca Tarama 1 kayıtlarında aranır."
    )


def _signal_details(
    rows: dict[str, dict[str, Any]], scan_id: str, scan_label: str
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in sorted(rows):
        r = rows[t]
        if r["status"] != "SIGNAL":
            continue
        out.append({
            "scan_id": scan_id,
            "scan_label": scan_label,
            "ticker": _short_ticker(t),
            "signal_time": r["signal_time"],
            "close": r["close"],
            "sl": r.get("sl"),
            "ref_high": r.get("ref_high"),
            "ref_rr": r.get("ref_rr"),
            "vol_ratio": r.get("vol_ratio"),
            "risk_pct": r.get("risk_pct"),
            "ext_pct": r.get("ext_pct"),
            "high52_pos": r.get("high52_pos"),
            "trend_long": r.get("trend_long"),
            "rsi_14": r.get("rsi_14"),
            "atr_pct": r.get("atr_pct"),
            "score": r.get("score"),
            "pullback_age": r.get("pullback_age"),
            "bos_age": r.get("bos_age"),
            "most": r.get("most"),
            "exmov": r.get("exmov"),
            "bars": r.get("bars"),
        })
    return out


def _recent_details(
    rows: dict[str, dict[str, Any]], scan_id: str, scan_label: str
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in sorted(rows):
        for x in rows[t].get("recent", []):
            item = dict(x)
            item["scan_id"] = scan_id
            item["scan_label"] = scan_label
            item["ticker"] = _short_ticker(str(item.get("ticker", t)))
            out.append(item)
    out.sort(key=lambda x: (x["signal_time"], x["ticker"]), reverse=True)
    return out


def _build_scan_payload(
    sid: str,
    cfg: dict[str, Any],
    res_1d: dict[str, Any],
    res_1h: dict[str, Any],
    generated_at: str,
) -> dict[str, Any]:
    rows_1d, rows_1h = res_1d["rows"], res_1h["rows"]
    ran_1d = bool(res_1d.get("info", {}).get("ran", False))
    ran_1h = bool(res_1h.get("info", {}).get("ran", False))
    scan_id = str(cfg.get("SCAN_ID", sid))
    scan_label = str(cfg.get("SCAN_LABEL", sid))
    engine = str(cfg.get("ENGINE", "classic_pct")).lower()
    is_zzbg = engine == "zzbg"

    sig_1d = {t: r for t, r in rows_1d.items() if r["status"] == "SIGNAL"} if ran_1d else {}
    sig_1h = {t: r for t, r in rows_1h.items() if r["status"] == "SIGNAL"} if ran_1h else {}
    both = sorted(set(sig_1d) & set(sig_1h))
    only_1d = sorted(set(sig_1d) - set(sig_1h))
    only_1h = sorted(set(sig_1h) - set(sig_1d))

    payload_params: dict[str, Any] = {
        k: cfg[k]
        for k in (
            "MOST_PERIOD", "MOST_PERCENT", "VOL_MA_PERIOD",
            "ENTRY_TF", "ENTRY_HIGH52_MIN", "HIGH52_LOOKBACK",
            "HIGH52_MIN_PERIODS", "BREAKEVEN_TRIGGER_R",
        )
        if k in cfg
    }
    payload_params["STRATEGY"] = {
        tf: dict(tf_strategy(cfg, tf)) for tf in ("1d", "1h")
    }
    if is_zzbg:
        payload_params["ENGINE"] = "zzbg"
        payload_params["params_by_tf"] = {
            tf: dict((cfg.get("ZZBG_PARAMS") or {}).get(tf) or {}) for tf in ("1d", "1h")
        }
    else:
        payload_params["ENGINE"] = "classic_pct"
        payload_params["ZIGZAG_DEV"] = cfg["ZIGZAG_DEV"]

    return {
        "generated_at": generated_at,
        "scan_id": scan_id,
        "scan_label": scan_label,
        "engine": engine,
        "params": payload_params,
        "params_by_tf": (
            {tf: dict((cfg.get("ZZBG_PARAMS") or {}).get(tf) or {}) for tf in ("1d", "1h")}
            if is_zzbg else {}
        ),
        "info": {"1d": res_1d["info"], "1h": res_1h["info"]},
        "signals": {
            "1d": [_short_ticker(t) for t in sorted(sig_1d)],
            "1h": [_short_ticker(t) for t in sorted(sig_1h)],
            "both": [_short_ticker(t) for t in both],
            "only_1d": [_short_ticker(t) for t in only_1d],
            "only_1h": [_short_ticker(t) for t in only_1h],
        },
        "signal_details": {
            "1d": _signal_details(rows_1d, scan_id, scan_label),
            "1h": _signal_details(rows_1h, scan_id, scan_label),
        },
        "recent_signals": {
            "1d": _recent_details(rows_1d, scan_id, scan_label),
            "1h": _recent_details(rows_1h, scan_id, scan_label) if ran_1h else [],
        },
    }


def _comparison_summary(results: dict[str, dict[str, dict[str, Any]]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for tf in ("1d", "1h"):
        sets: dict[str, set[str]] = {}
        ran_ids: list[str] = []
        for sid in SCAN_IDS:
            res = results[sid][tf]
            if bool(res.get("info", {}).get("ran", False)):
                ran_ids.append(sid)
                sets[sid] = {
                    _short_ticker(t) for t, r in res["rows"].items() if r["status"] == "SIGNAL"
                }
        both_ran = len(ran_ids) == len(SCAN_IDS) and len(SCAN_IDS) >= 2
        s1 = sets.get("tarama1", set())
        s2 = sets.get("tarama2", set())
        out[tf] = {
            "ran": both_ran,
            "common": sorted(s1 & s2) if both_ran else [],
            "only_tarama1": sorted(s1 - s2) if both_ran else [],
            "only_tarama2": sorted(s2 - s1) if both_ran else [],
        }
    return out


def _render_comparison_html(comparison: dict[str, Any]) -> str:
    cards: list[str] = []
    for tf in ("1d", "1h"):
        label = "Günlük (1d)" if tf == "1d" else "Saatlik (1h)"
        comp = comparison.get(tf) or {}
        if not comp.get("ran"):
            if tf == "1h":
                body = '<div class="empty">Saatlik (1h) taraması bu çalıştırmada yapılmadığı için karşılaştırma yok.</div>'
            else:
                body = '<div class="empty">Karşılaştırma için iki tarama da bu dilimde çalıştırılmalı.</div>'
        else:
            common = comp.get("common") or []
            only1 = comp.get("only_tarama1") or []
            only2 = comp.get("only_tarama2") or []
            body = (
                f'<div class="cmp-row"><span class="badge">Ortak · {len(common)}</span>'
                f'<div>{_ticker_chips(common)}</div></div>'
                f'<div class="cmp-row"><span class="badge">Sadece Tarama 1 · {len(only1)}</span>'
                f'<div>{_ticker_chips(only1)}</div></div>'
                f'<div class="cmp-row"><span class="badge">Sadece Tarama 2 · {len(only2)}</span>'
                f'<div>{_ticker_chips(only2)}</div></div>'
            )
        cards.append(f'<div class="cmp-card"><h3>{label}</h3>{body}</div>')
    return '<div class="cmp-grid">' + "".join(cards) + "</div>"


def _scan_summary_rows(results: dict[str, dict[str, dict[str, Any]]]) -> list[list[str]]:
    rows: list[list[str]] = []
    for sid in SCAN_IDS:
        cfg = SCANS[sid]
        label = str(cfg.get("SCAN_LABEL", sid))
        for tf in ("1d", "1h"):
            res = results[sid][tf]
            info = res.get("info", {})
            if not bool(info.get("ran", False)):
                rows.append([
                    f'<span class="badge">{_esc(label)}</span>',
                    _esc(tf), _esc(_engine_desc(cfg, tf)),
                    "—", "—", "—", "—", "—",
                ])
                continue
            tf_rows = res["rows"]
            n_sig = sum(1 for r in tf_rows.values() if r["status"] == "SIGNAL")
            n_watch = sum(1 for r in tf_rows.values() if r["status"] == "WATCH")
            n_recent = sum(len(r.get("recent", [])) for r in tf_rows.values())
            rows.append([
                f'<span class="badge">{_esc(label)}</span>',
                _esc(tf), _esc(_engine_desc(cfg, tf)),
                str(info.get("evaluated", 0)), str(n_sig), str(n_recent),
                str(n_watch), str(len(res["failures"])),
            ])
    return rows


def _render_scan_panel(
    sid: str,
    cfg: dict[str, Any],
    res: dict[str, dict[str, Any]],
    panel_on: bool = False,
) -> str:
    res_1d, res_1h = res["1d"], res["1h"]
    rows_1d, rows_1h = res_1d["rows"], res_1h["rows"]
    ran_1d = bool(res_1d.get("info", {}).get("ran", False))
    ran_1h = bool(res_1h.get("info", {}).get("ran", False))
    pills = _scan_param_pills(cfg)
    rule_note = _rule_note(cfg)
    panel_class = "scan-panel on" if panel_on else "scan-panel"
    if not ran_1d and not ran_1h:
        return f'''
  <section class="{panel_class}" id="scan-panel-{sid}">
    <div class="params">{pills}</div>
    <div class="note">{rule_note}</div>
    <div class="empty">Bu tarama bu çalıştırmada çalıştırılmadı.</div>
  </section>'''
    sig_1d = sum(1 for r in rows_1d.values() if r["status"] == "SIGNAL") if ran_1d else 0
    recent_1d = sum(len(r.get("recent", [])) for r in rows_1d.values()) if ran_1d else 0
    sig_1h = sum(1 for r in rows_1h.values() if r["status"] == "SIGNAL") if ran_1h else 0
    recent_1h = sum(len(r.get("recent", [])) for r in rows_1h.values()) if ran_1h else 0
    bars_1d = int(cfg["TIMEFRAMES"]["1d"].get("recent_bars", 10))
    bars_1h = int(cfg["TIMEFRAMES"]["1h"].get("recent_bars", 24))
    if ran_1d:
        panel_1d = _render_tf_tab(sid, "1d", rows_1d, res_1d["failures"], res_1d["info"], cfg, active=True)
        tab_1d = f'<button type="button" class="on" data-tf="1d">Günlük (1d) · {sig_1d} güncel / {recent_1d} son {bars_1d} bar</button>'
    else:
        panel_1d = f'<section class="tf-panel on" id="tf-panel-{sid}-1d"><div class="empty">Günlük (1d) taraması bu çalıştırmada yapılmadı.</div></section>'
        tab_1d = '<button type="button" class="on" data-tf="1d">Günlük (1d) · atlandı</button>'
    if ran_1h:
        panel_1h = _render_tf_tab(sid, "1h", rows_1h, res_1h["failures"], res_1h["info"], cfg, active=False)
        tab_1h = f'<button type="button" data-tf="1h">Saatlik (1h) · {sig_1h} güncel / {recent_1h} son {bars_1h} bar</button>'
    else:
        panel_1h = f'<section class="tf-panel" id="tf-panel-{sid}-1h"><div class="empty">Saatlik (1h) taraması bu çalıştırmada yapılmadı. Rapor yalnızca günlük (1d) sonuçlarını içerir.</div></section>'
        tab_1h = '<button type="button" data-tf="1h" disabled title="Bu çalıştırmada 1h taraması yapılmadı">Saatlik (1h) · atlandı</button>'
    return f'''
  <section class="{panel_class}" id="scan-panel-{sid}">
    <div class="params">{pills}</div>
    <div class="note">{rule_note}</div>
    <div class="tabs sub-tabs">
      {tab_1d}
      {tab_1h}
    </div>
    {panel_1d}
    {panel_1h}
  </section>'''


_REPORT_CSS = """
:root { --bg:#0f1216; --card:#171c23; --card2:#1c232c; --line:#26303b; --txt:#e6edf3; --muted:#8b98a5; --acc:#4ea1ff; --good:#3fb950; --warn:#d29922; --bad:#f85149; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--txt); font:14px/1.5 system-ui,Segoe UI,Roboto,sans-serif; }
.wrap { max-width:1500px; margin:0 auto; padding:26px 20px 60px; }
h1 { font-size:26px; margin:0 0 4px; }
h2 { font-size:17px; margin:28px 0 6px; display:flex; align-items:center; gap:8px; }
h3 { font-size:14px; margin:0 0 8px; color:#cfe0f5; }
.sub { color:var(--muted); font-size:13px; }
.params { display:flex; flex-wrap:wrap; gap:8px; margin:14px 0 6px; }
.pill { background:#1b2531; border:1px solid var(--line); border-radius:999px; padding:4px 11px; font-size:12px; color:#cfe0f5; }
.pill b { color:var(--acc); }
.pill.ok { border-color:rgba(63,185,80,.5); color:#b9ecc1; }
.kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(175px,1fr)); gap:12px; margin:18px 0 6px; }
.kpi { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:13px 15px; }
.kpi b { display:block; font-size:24px; line-height:1.2; }
.kpi span { color:var(--muted); font-size:12px; }
.kpi.acc b { color:var(--good); }
.kpi.warn b { color:var(--warn); }
.tabs { display:flex; gap:8px; margin:22px 0 6px; flex-wrap:wrap; }
.tabs button { background:var(--card); border:1px solid var(--line); color:var(--txt); border-radius:8px; padding:8px 16px; cursor:pointer; font-size:13.5px; }
.tabs button.on { background:var(--acc); color:#07131f; border-color:var(--acc); font-weight:700; }
.tabs button:disabled { opacity:.45; cursor:not-allowed; }
.scan-tabs { margin:18px 0 8px; }
.scan-tabs button { font-size:14.5px; padding:10px 20px; font-weight:600; }
.sub-tabs { margin:14px 0 6px; }
.scan-panel { display:none; }
.scan-panel.on { display:block; }
.tf-panel { display:none; }
.tf-panel.on { display:block; }
.mini-kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; margin:14px 0 4px; }
.mini { background:var(--card); border:1px solid var(--line); border-radius:9px; padding:10px 12px; }
.mini b { display:block; font-size:19px; }
.mini span { color:var(--muted); font-size:11.5px; }
.mini.accent b { color:var(--good); }
.badge { background:#223042; color:#bcd7f7; border-radius:999px; padding:1px 9px; font-size:12px; font-weight:600; }
.badge.muted { background:#232a33; color:var(--muted); }
.hint { color:var(--muted); font-size:12px; margin:0 0 8px; }
.tbl-wrap { overflow-x:auto; border:1px solid var(--line); border-radius:10px; background:var(--card); }
table { border-collapse:collapse; width:100%; font-size:12.8px; white-space:nowrap; }
th, td { padding:7px 9px; border-bottom:1px solid var(--line); text-align:right; }
th { background:#1e2630; color:#c9d4df; font-weight:600; cursor:pointer; position:sticky; top:0; user-select:none; }
th:first-child, td:first-child { text-align:left; }
tr:hover td { background:rgba(255,255,255,.03); }
.tick { font-weight:700; color:#dbeafe; text-decoration:none; border-bottom:1px dotted rgba(124,196,255,.45); }
.tick:hover { color:#7cc4ff; border-bottom-color:#7cc4ff; }
.empty { background:var(--card); border:1px dashed var(--line); border-radius:10px; padding:18px; color:var(--muted); text-align:center; }
.fail-box { margin-top:18px; background:var(--card); border:1px solid var(--line); border-radius:10px; padding:10px 14px; }
.fail-box summary { cursor:pointer; color:#c9d4df; }
.chips { display:flex; flex-wrap:wrap; gap:6px; margin-top:10px; max-height:260px; overflow:auto; }
.chip { background:#1e2630; border:1px solid var(--line); border-radius:7px; padding:3px 8px; font-size:11.5px; }
.chip small { color:var(--muted); }
.controls { display:flex; align-items:center; gap:10px; margin:10px 0 0; flex-wrap:wrap; }
.controls input { background:var(--card); border:1px solid var(--line); color:var(--txt); border-radius:8px; padding:7px 11px; min-width:230px; }
.controls span { color:var(--muted); font-size:12px; }
.note { background:var(--card); border:1px solid var(--line); border-left:3px solid var(--acc); border-radius:8px; padding:11px 14px; color:#c6d1dc; font-size:12.5px; margin:16px 0; }
.cmp-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:12px; }
.cmp-card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px 14px; }
.cmp-row { margin:10px 0 0; display:flex; flex-direction:column; gap:6px; }
.cmp-row .badge { align-self:flex-start; }
.tk-chip { display:inline-block; background:#1e2630; border:1px solid var(--line); border-radius:7px; padding:2px 8px; margin:2px 4px 2px 0; font-size:12px; }
.muted { color:var(--muted); }
footer { color:var(--muted); font-size:12px; margin-top:28px; }
@media (max-width:700px) { .wrap { padding:18px 10px 40px; } h1 { font-size:21px; } }
"""


_REPORT_JS = r"""
(function () {
  var scanBtns = document.querySelectorAll('.scan-tabs button');
  var scanPanels = document.querySelectorAll('.scan-panel');
  var q = document.getElementById('q');
  var activeTf = {};
  function applyFilter() {
    var s = (q && q.value ? q.value : '').toUpperCase();
    var active = document.querySelector('.scan-panel.on .tf-panel.on');
    if (!active) return;
    active.querySelectorAll('table tbody tr').forEach(function (tr) {
      var cell = tr.children[0];
      var txt = cell ? cell.textContent.toUpperCase() : '';
      tr.style.display = !s || txt.indexOf(s) !== -1 ? '' : 'none';
    });
  }
  function showTf(panel, tf) {
    panel.querySelectorAll('.sub-tabs button').forEach(function (b) {
      b.classList.toggle('on', b.getAttribute('data-tf') === tf && !b.disabled);
    });
    var prefix = panel.id.replace('scan-panel-', 'tf-panel-') + '-';
    panel.querySelectorAll('.tf-panel').forEach(function (p) {
      p.classList.toggle('on', p.id === prefix + tf);
    });
  }
  function showScan(scan) {
    scanBtns.forEach(function (b) { b.classList.toggle('on', b.getAttribute('data-scan') === scan); });
    scanPanels.forEach(function (p) { p.classList.toggle('on', p.id === 'scan-panel-' + scan); });
    var panel = document.getElementById('scan-panel-' + scan);
    if (panel && !activeTf[scan]) {
      var first = panel.querySelector('.sub-tabs button:not([disabled])');
      activeTf[scan] = first ? first.getAttribute('data-tf') : '1d';
      showTf(panel, activeTf[scan]);
    }
    applyFilter();
  }
  scanBtns.forEach(function (b) {
    if (b.disabled) return;
    b.addEventListener('click', function () { showScan(b.getAttribute('data-scan')); });
  });
  scanPanels.forEach(function (panel) {
    var sid = panel.id.replace('scan-panel-', '');
    panel.querySelectorAll('.sub-tabs button').forEach(function (b) {
      if (b.disabled) return;
      b.addEventListener('click', function () {
        activeTf[sid] = b.getAttribute('data-tf');
        showTf(panel, activeTf[sid]);
        applyFilter();
      });
    });
  });
  if (q) q.addEventListener('input', applyFilter);

  document.querySelectorAll('table.sortable th').forEach(function (th) {
    th.addEventListener('click', function () {
      var table = th.closest('table');
      var tbody = table.querySelector('tbody');
      var rows = Array.from(tbody.querySelectorAll('tr'));
      var idx = Array.prototype.indexOf.call(th.parentNode.children, th);
      var asc = !(th.dataset.asc === '1');
      th.dataset.asc = asc ? '1' : '0';
      rows.sort(function (a, b) {
        var x = a.children[idx].textContent.trim();
        var y = b.children[idx].textContent.trim();
        var nx = parseFloat(x.replace(/[^0-9.,-]/g, '').replace(/,/g, ''));
        var ny = parseFloat(y.replace(/[^0-9.,-]/g, '').replace(/,/g, ''));
        var both = isFinite(nx) && isFinite(ny) && /[0-9]/.test(x) && /[0-9]/.test(y);
        if (both) return asc ? nx - ny : ny - nx;
        return asc ? x.localeCompare(y, 'tr') : y.localeCompare(x, 'tr');
      });
      rows.forEach(function (r) { tbody.appendChild(r); });
    });
  });

  var firstBtn = document.querySelector('.scan-tabs button:not([disabled])');
  if (firstBtn) showScan(firstBtn.getAttribute('data-scan'));
})();
"""


def build_html_report(
    results: dict[str, dict[str, dict[str, Any]]],
    generated_at: str,
) -> str:
    """Birleşik tek HTML raporu: Tarama 1 / Tarama 2 × 1d / 1h."""
    scans_payload: dict[str, Any] = {}
    for sid in SCAN_IDS:
        scans_payload[sid] = _build_scan_payload(
            sid, SCANS[sid], results[sid]["1d"], results[sid]["1h"], generated_at,
        )
    comparison = _comparison_summary(results)
    active_scans = [
        sid for sid in SCAN_IDS
        if bool(results[sid]["1d"].get("info", {}).get("ran", False))
        or bool(results[sid]["1h"].get("info", {}).get("ran", False))
    ]
    first_active = active_scans[0] if active_scans else SCAN_IDS[0]
    any_1h = any(bool(results[sid]["1h"].get("info", {}).get("ran", False)) for sid in SCAN_IDS)
    requested_vals = [
        int(results[sid][tf].get("info", {}).get("requested", 0))
        for sid in active_scans for tf in ("1d", "1h")
        if bool(results[sid][tf].get("info", {}).get("ran", False))
    ]
    symbol_count = max(requested_vals) if requested_vals else len(BIST_TICKERS)

    # Üst parametre rozetleri (tüm profiller)
    param_pills_list: list[str] = []
    for sid in SCAN_IDS:
        cfg = SCANS[sid]
        label = str(cfg.get("SCAN_LABEL", sid))
        if str(cfg.get("ENGINE", "classic_pct")).lower() == "zzbg":
            for _tf in ("1d", "1h"):
                _zp = (cfg.get("ZZBG_PARAMS") or {}).get(_tf) or {}
                param_pills_list.append(
                    f'<span class="pill">{_esc(label)} · ZZBG {_tf} <b>D{int(_zp.get("depth", 0))}'
                    f'/Dev{float(_zp.get("deviation_ticks", 0)):g}/B{int(_zp.get("backstep", 0))}</b></span>'
                )
        else:
            param_pills_list.append(
                f'<span class="pill">{_esc(label)} · ZigZag <b>%{float(cfg["ZIGZAG_DEV"]):g}</b></span>'
            )
    c0 = SCANS[SCAN_IDS[0]]
    param_pills_list.append(f'<span class="pill">MOST <b>EMA({int(c0["MOST_PERIOD"])}, %{float(c0["MOST_PERCENT"]):g})</b></span>')
    param_pills_list.append('<span class="pill ok">Giriş: tepe onayı → MOST aşağı kesişimi → MOST yukarı kesişimi (sinyal barı kapanışı)</span>')
    param_pills_list.extend(_strategy_pills(c0))
    param_pills = "\n    ".join(param_pills_list)

    # Üst KPI kartları
    kpi_cards: list[str] = [
        f'<div class="kpi"><b>{symbol_count}</b><span>taranan sembol</span></div>',
    ]
    for sid in SCAN_IDS:
        cfg = SCANS[sid]
        label = str(cfg.get("SCAN_LABEL", sid))
        n1 = sum(1 for r in results[sid]["1d"]["rows"].values() if r["status"] == "SIGNAL") if results[sid]["1d"]["info"].get("ran") else 0
        n2 = sum(1 for r in results[sid]["1h"]["rows"].values() if r["status"] == "SIGNAL") if results[sid]["1h"]["info"].get("ran") else 0
        val = f"{n1} / {n2}" if any_1h else f"{n1} / —"
        kpi_cards.append(
            f'<div class="kpi acc"><b>{val}</b><span>{_esc(label)} · 1d / 1h güncel sinyal</span></div>'
        )
    for tf in ("1d", "1h"):
        comp = comparison.get(tf) or {}
        if comp.get("ran"):
            kpi_cards.append(
                f'<div class="kpi"><b>{len(comp.get("common") or [])}</b><span>{tf} ortak sinyal</span></div>'
            )
    kpis_html = "\n    ".join(kpi_cards)

    scan_summary_table = _table(
        ["Tarama", "Dilim", "Motor / Ayarlar", "Değerlendirilen", "Güncel Sinyal", "Son Sinyaller", "İzleme", "Elenen"],
        _scan_summary_rows(results), "scan-summary",
    )
    comparison_html = _render_comparison_html(comparison)

    scan_buttons: list[str] = []
    for sid in SCAN_IDS:
        cfg = SCANS[sid]
        label = str(cfg.get("SCAN_LABEL", sid))
        is_active = sid in active_scans
        cls = "on" if sid == first_active else ""
        dis = "" if is_active else " disabled"
        if not is_active:
            txt = f"{label} · çalıştırılmadı"
        else:
            n1 = sum(1 for r in results[sid]["1d"]["rows"].values() if r["status"] == "SIGNAL")
            n2 = sum(1 for r in results[sid]["1h"]["rows"].values() if r["status"] == "SIGNAL") if results[sid]["1h"]["info"].get("ran") else None
            eng = _engine_short(cfg)
            if n2 is not None:
                txt = f"{label} · {eng} · 1d {n1} / 1h {n2} sinyal"
            else:
                txt = f"{label} · {eng} · 1d {n1} sinyal"
        scan_buttons.append(
            f'<button type="button" class="{cls}" data-scan="{sid}"{dis}>{_esc(txt)}</button>'
        )
    scan_buttons_html = "\n    ".join(scan_buttons)

    scan_panels_html = "\n".join(
        _render_scan_panel(sid, SCANS[sid], results[sid], panel_on=(sid == first_active))
        for sid in SCAN_IDS
    )

    payload = {
        "generated_at": generated_at,
        "report_type": "unified",
        "scan_ids": list(SCAN_IDS),
        "scans": scans_payload,
        "comparison": comparison,
    }
    payload_json = json.dumps(payload, ensure_ascii=False, allow_nan=False).replace("</", "<\\/")

    report_title = "ZigZag + ZZBG + MOST — BIST Tarama Sistemi"
    return f"""<!DOCTYPE html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(report_title)}</title>
<style>{_REPORT_CSS}</style>
</head>
<body>
<div class="wrap">
  <h1>{_esc(report_title)}</h1>
  <div class="sub">Üretim: {_esc(generated_at)} · Tarama 1 + Tarama 2 · BIST: {symbol_count} sembol · {'günlük + saatlik' if any_1h else 'günlük (1h atlandı)'} · maliyet modeli yok</div>
  <div class="params">
    {param_pills}
  </div>

  <div class="kpis">
    {kpis_html}
  </div>

  <h2>Tarayıcı Özeti</h2>
  <p class="hint">Her tarama profili aynı indirilen seriden kendi motoruyla değerlendirilir; 1d ve 1h ayrı satırlardır.</p>
  {scan_summary_table}

  <h2>Ortak / Farklı Hisseler</h2>
  <p class="hint">Tarama 1 ve Tarama 2'nin güncel giriş sinyali verdiği hisselerin dilim bazında karşılaştırması.</p>
  {comparison_html}

  <h2>Tarama Sonuçları</h2>
  <div class="tabs scan-tabs">
    {scan_buttons_html}
  </div>
  <div class="controls">
    <input type="search" id="q" placeholder="Hisse ara (örn. THYAO) — aktif sekmede filtreler">
    <span>Sütun başlığına tıklayarak sıralayabilirsin.</span>
  </div>

  {scan_panels_html}

  <footer>Bu rapor tek dosyadır; harici kaynak/CDN kullanmaz. Veriler yfinance üzerinden alınmıştır, bölünme/temettü düzeltmeli (auto_adjust) fiyatlarla hesaplanır. Yatırım tavsiyesi değildir.</footer>
</div>
<script>
window.__SCREENER__ = {payload_json};
</script>
<script>
{_REPORT_JS}
</script>
</body>
</html>
"""

# =============================================================================
# 5) ORKESTRASYON
# =============================================================================

def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Birleşik ZigZag + ZZBG + MOST BIST tarama sistemi (Tarama 1 + Tarama 2; varsayılan 1d + 1h)"
    )
    p.add_argument("--limit", type=int, default=None, help="İlk N ticker ile tara (hızlı test).")
    p.add_argument("--tickers", type=str, default=None, help="Virgülle ayrılmış özel ticker listesi.")
    p.add_argument("--out", type=str, default=None, help="HTML çıktı dosyası (varsayılan kökte YYYYMMDD_HHMM_tarama.html).")
    p.add_argument("--only", choices=list(SCANS.keys()), default=None, help="Sadece belirtilen tarama profilini çalıştır (varsayılan: iki profil).")
    p.add_argument("--verbose", action="store_true", help="Ayrıntılı log (stderr).")
    p.add_argument("--no-open", action="store_true", help="Raporu tarama sonunda Chrome ile açma.")
    p.add_argument("--no-cache", action="store_true", help="Disk önbelleğini (Veri/) okuma ve yazma; tam geçmiş indir.")
    p.add_argument("--skip-1h", action="store_true", help="Saatlik (1h) taramayı atla; yalnızca 1d tara.")
    return p.parse_args(argv)


def _find_chrome() -> Optional[str]:
    """Windows/Linux/macOS üzerinde Chrome çalıştırılabilirini arar."""
    candidates: list[str] = []
    for env_key, rel in (
        ("PROGRAMFILES", ("Google", "Chrome", "Application", "chrome.exe")),
        ("PROGRAMFILES(X86)", ("Google", "Chrome", "Application", "chrome.exe")),
        ("LOCALAPPDATA", ("Google", "Chrome", "Application", "chrome.exe")),
    ):
        base = os.environ.get(env_key)
        if base:
            candidates.append(str(Path(base).joinpath(*rel)))
    candidates.extend([
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
    ])
    for name in ("chrome.exe", "chrome", "google-chrome"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for c in candidates:
        if Path(c).is_file():
            return c
    return None


def _open_in_chrome(path: Path) -> bool:
    """Raporu Chrome ile açar; Chrome bulunamazsa varsayılan tarayıcıya düşer."""
    uri = path.resolve().as_uri()
    chrome = _find_chrome()
    if chrome:
        try:
            subprocess.Popen(
                [chrome, uri],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
            return True
        except OSError:
            pass
    try:
        return bool(webbrowser.open(uri))
    except Exception:
        return False


_GENERATED_AT_RE = re.compile(r'"generated_at":\s*"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})')


def _report_stamp(path: Path) -> tuple[str, str]:
    """Raporun (YYYYMMDD, HHMM) damgası: önce gömülü generated_at, yoksa dosya zamanı."""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        text = ""
    m = _GENERATED_AT_RE.search(text)
    if m:
        y, mo, d, hh, mm = m.groups()
        return f"{y}{mo}{d}", f"{hh}{mm}"
    try:
        dt = pd.Timestamp(path.stat().st_mtime, unit="s", tz="UTC").tz_convert(EXCHANGE_TZ)
    except OSError:
        dt = pd.Timestamp.now(tz=EXCHANGE_TZ)
    return dt.strftime("%Y%m%d"), dt.strftime("%H%M")


_DATED_REPORT_RE = re.compile(
    r"^\d{8}(?:_\d{4})?_(?:tarama1|tarama2|tarama)(?:_\d+)?\.html$", re.I
)
_REPORT_FAMILY_RE = re.compile(
    r"^(?:\d{8}(?:_\d{4})?_(?:tarama1|tarama2|tarama)(?:_\d+)?|tarama_raporu)\.html$", re.I
)


def _archive_stale_reports(
    archive_dir: Path, target_name: str, logger: logging.Logger
) -> list[tuple[Path, Path]]:
    """Kök dizindeki önceki tarama raporlarını arşive taşır (hiçbiri silinmez).

    Birleşik aile _tarama.html'dir; eski _tarama1.html, _tarama2.html,
    _tarama.html ve tarama_raporu.html dosyaları da ilk çalıştırmada arşive
    taşınır. Arşivde aynı isim varsa rapor gömülü zaman damgasıyla saklanır.
    """
    candidates: list[Path] = []
    for p in sorted(Path.cwd().iterdir()):
        if p.is_file() and _REPORT_FAMILY_RE.match(p.name):
            candidates.append(p)
    moved: list[tuple[Path, Path]] = []
    if not candidates:
        return moved
    archive_dir.mkdir(parents=True, exist_ok=True)
    for src in candidates:
        date_str, time_str = _report_stamp(src)
        dest = archive_dir / src.name
        keep_name = (
            bool(_DATED_REPORT_RE.match(src.name))
            and src.name != target_name
            and not dest.exists()
        )
        if not keep_name:
            base = f"{date_str}_{time_str}"
            dest = archive_dir / f"{base}{REPORT_SUFFIX}"
            seq = 2
            while dest.exists():
                dest = archive_dir / f"{base}_{seq}{REPORT_SUFFIX}"
                seq += 1
        src.replace(dest)
        logger.info("Eski rapor arşive taşındı: %s → %s", src.name, dest.name)
        moved.append((src, dest))
    return moved


def _empty_result(ran: bool = False) -> dict[str, Any]:
    return {
        "rows": {},
        "failures": {},
        "info": {
            "ran": bool(ran),
            "requested": 0,
            "downloaded": 0,
            "evaluated": 0,
            "insufficient": 0,
            "failed": 0,
        },
    }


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
    logger = logging.getLogger("zigzag_screener")
    for noisy in ("yfinance", "peewee", "urllib3", "websockets"):
        logging.getLogger(noisy).setLevel(logging.CRITICAL)

    active_ids = [args.only] if args.only else list(SCAN_IDS)
    scan_cfgs: dict[str, dict[str, Any]] = {}
    for sid in active_ids:
        base = SCANS[sid]
        cfg_copy = dict(base)
        cfg_copy["TIMEFRAMES"] = {k: dict(v) for k, v in base["TIMEFRAMES"].items()}
        if "ZZBG_PARAMS" in base:
            cfg_copy["ZZBG_PARAMS"] = {k: dict(v) for k, v in base["ZZBG_PARAMS"].items()}
        if args.no_cache:
            cfg_copy["USE_CACHE"] = False
        scan_cfgs[sid] = cfg_copy

    tickers = list(BIST_TICKERS)
    if args.tickers:
        custom = [s.strip().upper() for s in args.tickers.split(",") if s.strip()]
        tickers = [s if "." in s else f"{s}.IS" for s in custom]
    if args.limit is not None:
        tickers = tickers[: max(0, int(args.limit))]
    if not tickers:
        logger.error("Ticker listesi boş.")
        return 1

    archive_dir = Path(SCANS[SCAN_IDS[0]]["ARCHIVE_DIR"])

    # Varsayılan: 1d + 1h birlikte; --skip-1h ile yalnızca günlük taranır.
    run_1h = not args.skip_1h

    now = pd.Timestamp.now(tz=EXCHANGE_TZ)
    generated = now.strftime("%Y-%m-%d %H:%M %Z")
    report_date = now.strftime("%Y%m%d")
    report_time = now.strftime("%H%M")
    results: dict[str, dict[str, dict[str, Any]]] = {
        sid: {"1d": _empty_result(False), "1h": _empty_result(False)} for sid in SCAN_IDS
    }

    # 2) Günlük tarama her zaman yapılır; indirme tek, değerlendirme her aktif profil için.
    res_1d = scan_timeframe(tickers, "1d", scan_cfgs, logger, progress=_ProgressLine())
    for sid in active_ids:
        results[sid]["1d"] = res_1d[sid]

    # 3) Günlük taramanın ardından saatlik tarama yapılır (varsayılan).
    if run_1h:
        res_1h = scan_timeframe(tickers, "1h", scan_cfgs, logger, progress=_ProgressLine())
        for sid in active_ids:
            results[sid]["1h"] = res_1h[sid]

    html_doc = build_html_report(results, generated)
    archived: list[tuple[Path, Path]] = []
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        out_path = Path(f"{report_date}_{report_time}{REPORT_SUFFIX}")
        archived = _archive_stale_reports(archive_dir, out_path.name, logger)
    out_path.write_text(html_doc, encoding="utf-8")

    print("\n=== Birleşik BIST Tarama: Tarama 1 (ZigZag) + Tarama 2 (ZZBG) + MOST ===")
    for tf, tf_ran in (("1d", True), ("1h", run_1h)):
        if not tf_ran:
            continue
        cinfo = results[active_ids[0]][tf].get("info", {}).get("cache") or {}
        print(
            f"Önbellek {tf}: kuyruk taze {cinfo.get('cached_tail', 0)} | "
            f"tam indirilen {cinfo.get('full_downloaded', 0)} | "
            f"tam yenilenen {cinfo.get('full_refreshed', 0)} | "
            f"önbellekten {cinfo.get('cached_fallback', 0)}"
        )
    for sid in active_ids:
        scfg = scan_cfgs[sid]
        label = str(scfg.get("SCAN_LABEL", sid))
        print(
            f"\n[{label}] {_engine_desc(scfg, '1d')} | 1h {_engine_desc(scfg, '1h')} | "
            f"MOST EMA({int(scfg['MOST_PERIOD'])}, %{float(scfg['MOST_PERCENT']):g})"
        )
        for tf in ("1d", "1h"):
            if tf == "1h" and not run_1h:
                continue
            res = results[sid][tf]
            sigs = sorted(t for t, r in res["rows"].items() if r["status"] == "SIGNAL")
            print(
                f"  {tf}: {res['info']['evaluated']}/{len(tickers)} tarandı | "
                f"{len(sigs)} sinyal | {len(res['failures'])} elenen"
            )
            print(f"     {tf} sinyaller:", ", ".join(_short_ticker(t) for t in sigs) if sigs else "—")
    if not run_1h:
        print("\n1h: atlandı (kullanıcı tercihi) — rapor yalnızca günlük sonuçları içeriyor")
    elif len(active_ids) == len(SCAN_IDS):
        for tf in ("1d", "1h"):
            s1 = {
                _short_ticker(t) for t, r in results["tarama1"][tf]["rows"].items()
                if r["status"] == "SIGNAL"
            }
            s2 = {
                _short_ticker(t) for t, r in results["tarama2"][tf]["rows"].items()
                if r["status"] == "SIGNAL"
            }
            common = sorted(s1 & s2)
            only1 = sorted(s1 - s2)
            only2 = sorted(s2 - s1)
            print(
                f"{tf} karşılaştırma: ortak {len(common)} ({', '.join(common) or '—'}) | "
                f"sadece Tarama 1: {', '.join(only1) or '—'} | sadece Tarama 2: {', '.join(only2) or '—'}"
            )
    for _src, dest in archived:
        print(f"Eski rapor arşive taşındı → {dest.resolve()}")
    print(f"HTML rapor → {out_path.resolve()} ({out_path.stat().st_size / 1024:.1f} KB)")
    if not args.no_open:
        if _open_in_chrome(out_path):
            print("Rapor Chrome ile açılıyor...")
        else:
            print("Rapor tarayıcı ile açılamadı; dosyayı elle açabilirsin.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
