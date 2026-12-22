# -*- coding: utf-8 -*-
"""
run_cloud.py - chay tren GitHub Actions (khong can MT5).
Lay gia tu Twelve Data -> chay dung chien luoc theo symbol
(XAU=breakout, FX=trend pullback) -> gui mail. Chong gui trung bang cloud_state.json.
"""
import os
import re
import json
from datetime import datetime

from src.core.config import Config
from src.data.webdata import WebData
from src.signal.signal_service import SignalService
from src.signal.trend import TrendService, higher_tf
from src.signal.strategy import strategy_for
from src.signal.constants import BUY, SELL
from src.ai_review.recommender import Recommender
from src.trade.trade_service import TradeService
from src.notifier.factory import create_notifier
from src.notifier.messages import (build_signal_email, build_supertrend_email,
                                   build_ema_cross_email, build_ema_trend_email)
from src.signal.supertrend import supertrend
from src.signal.ema_cross_watcher import EmaCrossWatcher
from src.signal.ema_trend_watcher import EmaTrendWatcher
from src.signal.ema_pullback_engine import EmaPullbackEngine
from src.signal.ema_trend_tracker import record_event, evaluate_pending, compute_stats
from src.indicators.indicator_service import IndicatorService
from src.trade.outcome import OutcomeEvaluator, OPEN, WIN, LOSS
from src.trade.costs import spread_of, spread_r

STATE_PATH = "cloud_state.json"


def load_state():
    try:
        return json.load(open(STATE_PATH, encoding="utf-8"))
    except Exception:
        return {}


def save_state(s):
    json.dump(s, open(STATE_PATH, "w", encoding="utf-8"), indent=2, ensure_ascii=False)


def _rr_of(r):
    """Uoc luong R:R muc tieu cua 1 lenh da luu. Dung Y HET thu tu uu tien cua
    ham rrOf() ben dashboard/index.html (JS) de 2 phia LUON cho cung 1 ket qua,
    khong lech nhau: (1) field "rr" (so) neu co; (2) khong thi doc so cuoi
    chuoi "risk_reward" (vd "1 : 2.5" -> 2.5); (3) khong thi tu tinh tu
    entry/sl/tp. Tra ve None neu khong co du du lieu nao trong 3 cach tren."""
    rr = r.get("rr")
    if isinstance(rr, (int, float)):
        return rr
    rr_txt = r.get("risk_reward")
    if isinstance(rr_txt, str):
        m = re.search(r"([\d.]+)\s*$", rr_txt)
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                pass
    try:
        entry, sl, tp = float(r.get("entry")), float(r.get("sl")), float(r.get("tp"))
        if abs(entry - sl) > 0:
            return abs(tp - entry) / abs(entry - sl)
    except (TypeError, ValueError):
        pass
    return None


def _fill_r_result(r, res):
    """Ghi r_result khi 1 lenh vua duoc cham WIN/LOSS qua OutcomeEvaluator (cham
    theo gia SL/TP that, dung cho breakout/bollinger/london va phan supertrend
    dong som truoc khi lat huong). TRUOC BAN VA (2026-09-17): cac cho goi
    OutcomeEvaluator.evaluate() chi set outcome ma KHONG set r_result, khien
    r_result = null cho 100% lenh breakout/bollinger/london da dong va ~28%
    lenh supertrend da dong - dashboard JS (`realR()` trong dashboard/index.html)
    dang phai TU DOAN lai bang WIN=rr cau hinh/LOSS=-1 (dung nhung khong luu vao
    du lieu goc). Ham nay ghi truc tiep vao du lieu goc, dung DUNG quy uoc ma
    dashboard dang gia dinh: WIN -> _rr_of(r) (R:R muc tieu, vi WIN nghia la da
    cham TP = entry +/- rr*risk); LOSS -> -1.0 (SL da chan). KHONG ghi de neu
    r_result da co san (vd supertrend dong qua lat huong da tu tinh r_result
    rieng, chinh xac hon vi dung gia dao chieu that)."""
    if r.get("r_result") is not None:
        return
    # TU 2026-10-11: R THAT = R tren giay - spread/risk (xem src/trade/costs.py).
    # SELL: spread da nam trong cach cham SL/TP (gia Ask) -> KHONG tru them (2026-11-19).
    cost = 0.0 if r.get("action") == SELL else spread_r(r.get("symbol"), r.get("entry"), r.get("sl"))
    if res == WIN:
        rr_val = _rr_of(r)
        r["r_result"] = round(rr_val - cost, 3) if isinstance(rr_val, (int, float)) else None
    elif res == LOSS:
        r["r_result"] = round(-1.0 - cost, 3)
    if r.get("r_result") is not None:
        r["r_net"] = True          # danh dau: r_result DA tru spread
        r["sell_spread_fixed"] = True   # lenh moi da dung cach tinh dung


def _close_if_done(r, fut):
    """Cham WIN/LOSS (co tinh spread) cho 1 lenh OPEN; ghi outcome + r_result."""
    res = OutcomeEvaluator.evaluate(r["action"], r.get("sl"), r.get("tp"), fut,
                                    spread=spread_of(r.get("symbol")))
    if res != OPEN:
        r["outcome"] = res
        _fill_r_result(r, res)


# So lenh "ao" (R = 0) them vao khi tinh edge -> keo edge ve 0 khi con it du lieu,
# tranh 3-4 lenh thang dau tien da bao "edge rat cao".
EDGE_PRIOR_N = int(os.getenv("EDGE_PRIOR_N", "10"))
EDGE_MIN_N = int(os.getenv("EDGE_MIN_N", "10"))


def _hist_edge(signals_log, strategy, sym, tf):
    """Thay "Do tin cay" cu (diem ky thuat EMA/ADX/RSI - thuc te KHONG du bao duoc
    thang/thua, xem phan tich 2026-10-11) bang KET QUA THAT cua chinh to hop
    strategy + symbol + khung trong qua khu:
        n      = so lenh da dong
        wr     = ty le thang (%)
        edge_r = Tong R / (n + EDGE_PRIOR_N)  (R ky vong moi lenh, da co lam muot)
    Tra (n, wr, edge_r, nhan)."""
    rs = [r.get("r_result") for r in signals_log
          if r.get("strategy") == strategy and r.get("symbol") == sym
          and r.get("timeframe") == tf and r.get("outcome") in (WIN, LOSS)
          and isinstance(r.get("r_result"), (int, float))]
    n = len(rs)
    wins = sum(1 for x in rs if x > 0)
    wr = round(100.0 * wins / n) if n else 0
    edge = round(sum(rs) / (n + EDGE_PRIOR_N), 2)
    if n < EDGE_MIN_N:
        label = "CHUA DU DU LIEU"
    elif edge >= 0.15:
        label = "TOT"
    elif edge > 0:
        label = "MONG"
    else:
        label = "AM"
    return {"n": n, "wr": wr, "edge_r": edge, "label": label}


SIGNALS_PATH = "cloud_signals.json"


def load_signals():
    try:
        return json.load(open(SIGNALS_PATH, encoding="utf-8"))
    except Exception:
        return []


def save_signals(sig):
    json.dump(sig, open(SIGNALS_PATH, "w", encoding="utf-8"), indent=2, ensure_ascii=False)


# Lich su + thong ke "dung/sai" cho tin hieu EMA Trend Watch (rieng, KHONG dung chung
# voi cloud_signals.json vi day khong phai lenh co Entry/SL/TP - xem
# src/signal/ema_trend_tracker.py).
EMATREND_HISTORY_PATH = "ematrend_history.json"


def load_ematrend_history():
    try:
        return json.load(open(EMATREND_HISTORY_PATH, encoding="utf-8"))
    except Exception:
        return {}


def save_ematrend_history(h):
    json.dump(h, open(EMATREND_HISTORY_PATH, "w", encoding="utf-8"), indent=2, ensure_ascii=False)


def _parse_ct(ts):
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


_TF_MIN = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H2": 120, "H4": 240, "D1": 1440}


def _future_candles(r, candles):
    """Nen dung de cham WIN/LOSS cho 1 lenh.

    Truoc 2026-11-19 chi lay nen SAU nen tin hieu. Nhung phan lon tin hieu ban ra
    KHI NEN CHUA DONG (vd London 63/74 lenh) -> phan con lai cua nen tin hieu bi bo
    qua, gia cham SL trong do khong bi tinh -> ket qua dep hon that. Nay: neu tin
    hieu ban truoc khi nen dong thi tinh CA nen tin hieu (bao thu: phan truoc luc
    vao lenh cung bi xet, co the bao LOSS som hon thuc te)."""
    st = _parse_ct(r.get("candle_time", ""))
    if not st:
        return []
    include_signal_candle = False
    try:
        sig_t = datetime.strptime((r.get("time") or "")[:16], "%Y-%m-%d %H:%M")
        mins = _TF_MIN.get(str(r.get("timeframe", "")).upper(), 0)
        include_signal_candle = mins > 0 and (sig_t - st).total_seconds() < mins * 60
    except Exception:
        pass
    return [c for c in candles if c.time > st or (include_signal_candle and c.time == st)]


def _fix_sell_spread_once(signals_log):
    """Lenh SELL da bi tru spread 2 LAN (1 lan khi cham SL/TP theo gia Ask trong
    OutcomeEvaluator, 1 lan nua trong r_result). Cong lai 1 lan cho lich su, danh
    dau `sell_spread_fixed` de khong cong lap lai o lan chay sau."""
    n = 0
    for r in signals_log:
        if (r.get("action") == SELL and r.get("r_net") and not r.get("sell_spread_fixed")
                and isinstance(r.get("r_result"), (int, float))):
            r["r_result"] = round(r["r_result"] + spread_r(r.get("symbol"), r.get("entry"), r.get("sl")), 3)
            r["sell_spread_fixed"] = True
            n += 1
    return n


def _fetch_cached(cache, sym, tf, cfg):
    """Nen dung chung trong 1 lan chay: nhieu khu vuc (watchlist chinh, HTF filter,
    Bollinger/London, EMA Cross Watch) hay trung cap-khung nhau -> chi goi API 1 lan
    cho moi (symbol, tf), tiet kiem quota Twelve Data (free tier gioi han request/ngay)."""
    key = (sym, tf)
    if key not in cache:
        cache[key] = WebData.get_candles(sym, tf, cfg.candle_count)
    return cache[key]


def _send_test_mail(cfg, notifier):
    from src.signal.signal import Signal
    from src.trade.trade_plan import TradePlan
    class _C:
        close = 1.0850
    sig = Signal(action=BUY, trend="UP", strength="STRONG",
                 reason="MAIL THU - kiem tra he thong cloud",
                 ema20=1.0855, ema50=1.0840, ema200=1.0790,
                 adx=28.0, atr=0.0025, rsi=46.0, pattern="Test")
    plan = TradePlan(action=BUY, entry_type="limit", entry_price=1.0838,
                     stop_loss=1.0808, take_profit=1.0898, risk_reward="1 : 2",
                     reason=sig.reason, rr_ratio=2.0, risk_points=0.003,
                     reward_points=0.006, risk_percent=1.0, sl_source="swing-ATR",
                     tp_source="cau truc", trail_distance=0.0038, risk_amount=100.0,
                     lot_size=0.4, expected_profit=200.0)
    class _Rec:
        action = "BUY"; confidence = 68.0; label = "Kha manh"
        reasons = ["MAIL THU"]
    subject, body = build_signal_email(sig, "EURUSD", "M30", _C(),
                                       recommendation=_Rec(), trade_plan=plan)
    subject = "[CLOUD TEST] " + subject
    ok = notifier.send(subject, body) if notifier else False
    print("MAIL THU (tin hieu chinh) -> {}".format("DA GUI OK" if ok else "THAT BAI/khong co notifier"))

    # Mail thu rieng cho EMA Cross Watch (mau minh hoa, khong phai du lieu that)
    from src.signal.constants import EMACROSS_EMA_FAST, EMACROSS_EMA_SLOW
    ev = {
        "type": "crossed", "direction": "up", "price": 4482.38,
        "candle_time": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "gap_atr": 0.085, "angle_fast": 34.2, "angle_slow": 6.1,
        "ema_fast": EMACROSS_EMA_FAST, "ema_slow": EMACROSS_EMA_SLOW,
    }
    subj2, body2 = build_ema_cross_email("XAUUSD", "M15", ev)
    subj2 = "[CLOUD TEST] " + subj2
    ok2 = notifier.send(subj2, body2) if notifier else False
    print("MAIL THU (EMA Cross Watch) -> {}".format("DA GUI OK" if ok2 else "THAT BAI/khong co notifier"))

    # Mail thu rieng cho EMA Trend Watch (mau minh hoa, khong phai du lieu that)
    from src.signal.constants import EMATREND_EMA_FAST, EMATREND_EMA_MID, EMATREND_EMA_SLOW
    ev3 = {
        "type": "crossed", "direction": "down", "price": 4271.95,
        "candle_time": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "gap_atr": -0.09,
        "ema_fast": 4290.2, "ema_mid": 4308.3, "ema_slow": 4340.9,
        "ef": EMATREND_EMA_FAST, "em": EMATREND_EMA_MID, "es": EMATREND_EMA_SLOW,
    }
    subj3, body3 = build_ema_trend_email("XAUUSD", "M15", ev3)
    subj3 = "[CLOUD TEST] " + subj3
    ok3 = notifier.send(subj3, body3) if notifier else False
    print("MAIL THU (EMA Trend Watch - cross) -> {}".format("DA GUI OK" if ok3 else "THAT BAI/khong co notifier"))

    ev4 = {
        "type": "triple", "direction": "up", "price": 4271.95,
        "candle_time": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "ema_fast": 4292.1, "ema_mid": 4290.4, "ema_slow": 4288.7, "confirm_bars": 3,
        "ef": EMATREND_EMA_FAST, "em": EMATREND_EMA_MID, "es": EMATREND_EMA_SLOW,
    }
    subj4, body4 = build_ema_trend_email("XAUUSD", "M15", ev4)
    subj4 = "[CLOUD TEST] " + subj4
    ok4 = notifier.send(subj4, body4) if notifier else False
    print("MAIL THU (EMA Trend Watch - triple) -> {}".format("DA GUI OK" if ok4 else "THAT BAI/khong co notifier"))


def _flag_mail_failure(notifier):
    """Mail loi -> dat MAIL_FAILED=1 de buoc cuoi workflow bao DO (GitHub tu gui mail
    bao loi). Truoc 2026-12-22 bot van bao xanh khi Gmail tu choi dang nhap -> mat tin
    hieu hon 1 thang (tu 17/11) ma khong ai biet. Khong exit(1) ngay tai day vi buoc
    "Luu trang thai" con phai chay."""
    failed = 1 if notifier is None else getattr(notifier, "failed", 0)
    if not failed:
        return False
    print("::error::KHONG GUI DUOC MAIL - kiem tra secret GMAIL_APP_PASSWORD "
          "(App Password co the da bi Google thu hoi)")
    env_file = os.getenv("GITHUB_ENV")
    if env_file:
        with open(env_file, "a", encoding="utf-8") as f:
            f.write("MAIL_FAILED=1\n")
    return True


def write_dashboard(snapshot, signals_log, path="dashboard/data.js", ematrend_stats=None):
    """Ghi dashboard/data.js: trang thai hien tai + lich su lenh (Win/Loss + ke hoach)
    + thong ke "dung/sai" cho EMA Trend Watch (ematrend_stats, xem
    src/signal/ema_trend_tracker.py) neu co."""
    hist = []
    for r in signals_log:
        rr = r.get("rr")
        rr_txt = r.get("risk_reward")
        if not rr_txt:
            rr_txt = "1 : {:g}".format(rr) if isinstance(rr, (int, float)) else "—"
        hist.append({
            "time": r.get("time"), "candle_time": r.get("candle_time"),
            "symbol": r.get("symbol"), "timeframe": r.get("timeframe"),
            "action": r.get("action"), "price": r.get("entry"),
            "strategy": r.get("strategy"),
            "confidence": r.get("confidence"), "notified": True,
            "outcome": r.get("outcome"), "r_result": r.get("r_result"),
            "trade_plan": {
                "entry": r.get("entry"), "stop_loss": r.get("sl"),
                "take_profit": r.get("tp"),
                "risk_reward": rr_txt,
                "risk_percent": r.get("risk_percent", 1),
                "lot_size": r.get("lot_size"), "expected_profit": r.get("expected_profit"),
            },
        })
    data = {
        "updated": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
        "symbol": snapshot[0]["symbol"] if snapshot else "XAUUSD",
        "signals": snapshot + hist,
        "ematrend": ematrend_stats,
    }
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("window.TA_DATA = " + json.dumps(data, ensure_ascii=False, indent=2) + ";\n")
    except Exception as e:
        print("[WARN] ghi dashboard loi:", e)


def _handle_supertrend(sym, tf, candles, cfg, state, signals_log, notifier):
    """Supertrend flip -> gui mail dao chieu, dong lenh cu (stop-and-reverse)."""
    direction, st_line = supertrend(candles, cfg.supertrend_period, cfg.supertrend_mult)
    if len(direction) < 5 or direction[-1] == direction[-2]:
        return 0
    last = candles[-1]
    ts = str(last.time)
    key = "ST {} {}".format(sym, tf)
    if state.get(key) == ts:
        return 0
    action = BUY if direction[-1] == 1 else SELL
    entry = round(last.close, 2)
    sl = round(st_line[-1], 2)
    # Chong lenh rac: neu da co lenh Supertrend CUNG CHIEU dang mo -> khong phai dao chieu that
    # (do Supertrend repaint gan diem lat) -> bo qua, khong ban trung.
    if any(r.get("strategy") == "supertrend" and r.get("symbol") == sym
           and r.get("timeframe") == tf and r.get("outcome") == "OPEN"
           and r.get("action") == action for r in signals_log):
        state[key] = ts
        print("  {} {} [supertrend] {} da mo san -> bo qua (chong ban trung)".format(sym, tf, action))
        return 0
    # dong lenh Supertrend cu (dao chieu that - nguoc huong)
    # Luat: con duong khi dao -> WIN R that (cap +NR); ve/qua entry -> LOSS -1R (SL da chan)
    for r in signals_log:
        if (r.get("strategy") == "supertrend" and r.get("symbol") == sym
                and r.get("timeframe") == tf and r.get("outcome") == "OPEN"):
            pnl = (entry - r["entry"]) if r["action"] == BUY else (r["entry"] - entry)
            risk = abs(r["entry"] - r.get("sl", entry)) or 1e-9
            if pnl > 0:
                r["outcome"] = "WIN"
                r["r_result"] = round(min(pnl / risk, cfg.supertrend_rr), 3)   # thang: R that, cap +NR
            else:
                r["outcome"] = "LOSS"
                r["r_result"] = round(max(pnl / risk, -1.0), 3)                 # thua: R that luc dao, san -1R (SL chan)
            r["exit"] = entry
    subject, body = build_supertrend_email(sym, tf, action, entry, sl)
    subject = "[CLOUD] " + subject
    ok = notifier.send(subject, body) if notifier else False
    print("  {} {} [supertrend] FLIP {} -> GUI MAIL: {}".format(sym, tf, action, "OK" if ok else "FAIL"))
    if ok:
        state[key] = ts
        risk = abs(entry - sl) or 1e-9
        n = cfg.supertrend_rr
        tp = round(entry + n * risk, 2) if action == BUY else round(entry - n * risk, 2)
        signals_log.append({
            "time": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
            "candle_time": ts, "symbol": sym, "timeframe": tf,
            "action": action, "strategy": "supertrend",
            "entry": entry, "sl": sl, "tp": tp, "rr": n, "risk_reward": "1 : {:g}".format(n),
            "confidence": None, "outcome": "OPEN",
        })
        return 1
    return 0


def _scan_discrete(sym, tf, strategy, cfg, state, signals_log, snapshot, notifier, cache):
    """Tin hieu roi rac (Bollinger/London): quet DOC LAP, khong thuoc watchlist chinh.
    Gui mail dung kieu Trend/Breakout (Entry/SL/TP/RR qua build_signal_email), KHONG loc
    them MIN_CONFIDENCE/ADX vi cap/khung da duoc chon loc san qua backtest (chi giu to hop
    co Profit Factor > 1)."""
    try:
        candles = _fetch_cached(cache, sym, tf, cfg)
    except Exception as e:
        print("[WARN] {} {} [{}] fetch loi: {}".format(sym, tf, strategy, e))
        return 0
    if not candles or len(candles) < 200:
        print("[WARN] {} {} [{}] khong du nen ({})".format(
            sym, tf, strategy, len(candles) if candles else 0))
        return 0

    # Cham WIN/LOSS cho tin hieu OPEN cua chinh strategy + cap-khung nay
    for r in signals_log:
        if (r.get("outcome") == "OPEN" and r.get("symbol") == sym
                and r.get("timeframe") == tf and r.get("strategy") == strategy):
            try:
                st = _parse_ct(r.get("candle_time", ""))
                fut = _future_candles(r, candles)
                if fut:
                    _close_if_done(r, fut)
            except Exception as e:
                print("[WARN] cham outcome {} {} [{}] loi: {}".format(sym, tf, strategy, e))

    try:
        signal = SignalService.analyze(candles, htf_trend=None, strategy=strategy)
    except Exception as e:
        print("[WARN] {} {} [{}] analyze loi: {}".format(sym, tf, strategy, e))
        return 0
    last = candles[-1]
    ts = str(last.time)
    print("  {} {} [{}] | {} | close={:.5g} | ADX={:.1f}".format(
        sym, tf, strategy, signal.action, last.close, signal.adx))

    snapshot.append({
        "time": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "symbol": sym, "timeframe": tf, "action": signal.action,
        "strategy": strategy,
        "trend": signal.trend, "strength": signal.strength,
        "price": round(last.close, 5),
        "ema20": round(signal.ema20, 5), "ema50": round(signal.ema50, 5),
        "ema200": round(signal.ema200, 5), "adx": round(signal.adx, 2),
        "atr": round(getattr(signal, "atr", 0.0), 5),
        "rsi": round(getattr(signal, "rsi", 0.0), 2),
        "pattern": getattr(signal, "pattern", ""), "reason": signal.reason,
        "notified": False,
    })

    if signal.action not in (BUY, SELL):
        return 0

    skey = "{} {} {}".format(strategy, sym, tf)
    if state.get(skey) == ts:
        print("     -> [{}] da bao cho nen nay -> bo qua".format(strategy))
        return 0

    # Chong ban trung: da co lenh CUNG CHIEU dang mo o cap-khung-strategy nay -> bo qua
    if any(r.get("outcome") == "OPEN" and r.get("symbol") == sym
           and r.get("timeframe") == tf and r.get("strategy") == strategy
           and r.get("action") == signal.action for r in signals_log):
        print("     -> [{}] da co lenh {} dang mo o {} {} -> bo qua (chong ban trung)".format(
            strategy, signal.action, sym, tf))
        return 0

    try:
        rec = Recommender.evaluate(signal, candles)
    except Exception as e:
        print("[WARN] {} {} [{}] recommender loi: {}".format(sym, tf, strategy, e))
        return 0

    try:
        # Edge = ket qua THAT cua to hop nay (thay "Do tin cay" cu). Rui ro moi lenh
        # co dinh = RISK_MIN (confidence=50): diem cu cang cao lai cang thua nhieu, khong
        # dung de tang lot nua (phan tich 2026-10-11).
        edge = _hist_edge(signals_log, strategy, sym, tf)
        plan = TradeService.create(
            signal, candles, symbol=sym, balance=cfg.account_balance or None,
            confidence=50.0, risk_min=cfg.risk_min_percent,
            risk_max=cfg.risk_max_percent, strategy=strategy, entry_mode=cfg.entry_mode)
        subject, body = build_signal_email(signal, sym, tf, last,
                                           recommendation=rec, trade_plan=plan, edge=edge)
        subject = "[CLOUD][{}] ".format(strategy.upper()) + subject
        ok = notifier.send(subject, body) if notifier else False
        print("     -> [{}] GUI MAIL: {} (conf {:.0f})".format(
            strategy, "OK" if ok else "FAIL/none", rec.confidence))
        if ok:
            state[skey] = ts
            signals_log.append({
                "time": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
                "candle_time": ts, "symbol": sym, "timeframe": tf,
                "action": signal.action, "strategy": strategy,
                "entry": plan.entry_price, "sl": plan.stop_loss, "tp": plan.take_profit,
                "rr": plan.rr_ratio, "risk_reward": plan.risk_reward,
                "risk_percent": plan.risk_percent, "lot_size": plan.lot_size,
                "expected_profit": plan.expected_profit,
                "confidence": round(rec.confidence, 1), "outcome": "OPEN",
                "edge_r": edge["edge_r"], "edge_n": edge["n"],
            })
            return 1
    except Exception as e:
        print("[WARN] {} {} [{}] tao/gui lenh loi: {}".format(sym, tf, strategy, e))
    return 0


STRATEGY_EMAPULLBACK = "ema_pullback"


def _scan_ema_pullback(sym, tf, cfg, state, signals_log, notifier, cache):
    """EMA Pullback: chien luoc VAO LENH THAT (khac EMA Trend Watch/EMA Cross Watch
    o duoi la canh bao khong vao lenh) - xem docstring src/signal/ema_pullback_engine.py.
    Quet DOC LAP nhu Bollinger/London, nhung can CA 2 khung: `tf` (vd M15, diem vao) va
    khung H1 (xu huong, lay qua higher_tf(tf)) - dung chung cache nen voi watchlist
    chinh nen KHONG ton them request API (XAUUSD H1 da duoc quet san cho breakout)."""
    strategy = STRATEGY_EMAPULLBACK
    try:
        candles = _fetch_cached(cache, sym, tf, cfg)
        h1_candles = _fetch_cached(cache, sym, higher_tf(tf), cfg)
    except Exception as e:
        print("[WARN] {} {} [{}] fetch loi: {}".format(sym, tf, strategy, e))
        return 0
    if not candles or len(candles) < 200:
        print("[WARN] {} {} [{}] khong du nen M15 ({})".format(
            sym, tf, strategy, len(candles) if candles else 0))
        return 0

    # Cham WIN/LOSS cho tin hieu OPEN cua chinh strategy + cap-khung nay
    for r in signals_log:
        if (r.get("outcome") == "OPEN" and r.get("symbol") == sym
                and r.get("timeframe") == tf and r.get("strategy") == strategy):
            try:
                st = _parse_ct(r.get("candle_time", ""))
                fut = _future_candles(r, candles)
                if fut:
                    _close_if_done(r, fut)
            except Exception as e:
                print("[WARN] cham outcome {} {} [{}] loi: {}".format(sym, tf, strategy, e))

    try:
        ema20 = IndicatorService.ema(candles, 20)
        ema50 = IndicatorService.ema(candles, 50)
        ema200 = IndicatorService.ema(candles, 200)
        adx = IndicatorService.adx(candles)
        atr = IndicatorService.atr(candles)
        rsi = IndicatorService.rsi(candles)
        signal = EmaPullbackEngine.analyze(candles, h1_candles, ema20, ema50, ema200, adx, atr, rsi)
    except Exception as e:
        print("[WARN] {} {} [{}] analyze loi: {}".format(sym, tf, strategy, e))
        return 0
    last = candles[-1]
    ts = str(last.time)
    print("  {} {} [{}] | {} | close={:.5g} | {}".format(
        sym, tf, strategy, signal.action, last.close, signal.reason))

    if signal.action not in (BUY, SELL):
        return 0

    skey = "{} {} {}".format(strategy, sym, tf)
    if state.get(skey) == ts:
        print("     -> [{}] da bao cho nen nay -> bo qua".format(strategy))
        return 0

    # Chong ban trung: da co lenh CUNG CHIEU dang mo o cap-khung-strategy nay -> bo qua
    if any(r.get("outcome") == "OPEN" and r.get("symbol") == sym
           and r.get("timeframe") == tf and r.get("strategy") == strategy
           and r.get("action") == signal.action for r in signals_log):
        print("     -> [{}] da co lenh {} dang mo o {} {} -> bo qua (chong ban trung)".format(
            strategy, signal.action, sym, tf))
        return 0

    try:
        rec = Recommender.evaluate(signal, candles)
    except Exception as e:
        print("[WARN] {} {} [{}] recommender loi: {}".format(sym, tf, strategy, e))
        return 0

    try:
        # Edge = ket qua THAT cua to hop nay (thay "Do tin cay" cu). Rui ro moi lenh
        # co dinh = RISK_MIN (confidence=50): diem cu cang cao lai cang thua nhieu, khong
        # dung de tang lot nua (phan tich 2026-10-11).
        edge = _hist_edge(signals_log, strategy, sym, tf)
        plan = TradeService.create(
            signal, candles, symbol=sym, balance=cfg.account_balance or None,
            confidence=50.0, risk_min=cfg.risk_min_percent,
            risk_max=cfg.risk_max_percent, strategy=strategy, entry_mode=cfg.entry_mode)
        subject, body = build_signal_email(signal, sym, tf, last,
                                           recommendation=rec, trade_plan=plan, edge=edge)
        subject = "[CLOUD][{}] ".format(strategy.upper()) + subject
        ok = notifier.send(subject, body) if notifier else False
        print("     -> [{}] GUI MAIL: {} (conf {:.0f})".format(
            strategy, "OK" if ok else "FAIL/none", rec.confidence))
        if ok:
            state[skey] = ts
            signals_log.append({
                "time": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
                "candle_time": ts, "symbol": sym, "timeframe": tf,
                "action": signal.action, "strategy": strategy,
                "entry": plan.entry_price, "sl": plan.stop_loss, "tp": plan.take_profit,
                "rr": plan.rr_ratio, "risk_reward": plan.risk_reward,
                "risk_percent": plan.risk_percent, "lot_size": plan.lot_size,
                "expected_profit": plan.expected_profit,
                "confidence": round(rec.confidence, 1), "outcome": "OPEN",
                "edge_r": edge["edge_r"], "edge_n": edge["n"],
            })
            return 1
    except Exception as e:
        print("[WARN] {} {} [{}] tao/gui lenh loi: {}".format(sym, tf, strategy, e))
    return 0


def _scan_ema_cross(sym, tf, cfg, state, notifier, cache):
    """EMA Cross Watch: CANH BAO rieng (KHONG phai chien luoc vao lenh) khi EMA nhanh/cham
    (mac dinh 20/100) SAP hoac VUA cat cheo nhau. Quet DOC LAP, dung chung cache nen voi
    cac khu vuc khac trong lan chay nay de tiet kiem quota API."""
    try:
        candles = _fetch_cached(cache, sym, tf, cfg)
    except Exception as e:
        print("[WARN] {} {} [emacross] fetch loi: {}".format(sym, tf, e))
        return 0
    if not candles or len(candles) < 150:
        print("[WARN] {} {} [emacross] khong du nen ({})".format(
            sym, tf, len(candles) if candles else 0))
        return 0

    key = "EMACROSS {} {}".format(sym, tf)
    try:
        ev = EmaCrossWatcher.check(candles, state, key)
    except Exception as e:
        print("[WARN] {} {} [emacross] check loi: {}".format(sym, tf, e))
        return 0
    if not ev:
        return 0

    subject, body = build_ema_cross_email(sym, tf, ev)
    subject = "[CLOUD][EMA-CROSS] " + subject
    ok = notifier.send(subject, body) if notifier else False
    print("  {} {} [emacross] {} {} (gap {}xATR) -> GUI MAIL: {}".format(
        sym, tf, ev["type"], ev["direction"], ev["gap_atr"], "OK" if ok else "FAIL"))
    if ok:
        st = state.setdefault(key, {})
        if ev["type"] == "crossed":
            st["crossed_ts"] = ev["_ts"]
            st["about_ts"] = None
        else:
            st["about_ts"] = ev["_ts"]
        return 1
    return 0


def _scan_ema_trend(sym, tf, cfg, state, notifier, cache, ematrend_history):
    """EMA Trend Watch: thay the EMA Cross Watch cu, dua tren EMA20/50/200 loc theo
    che do EMA200 (xem src/signal/ema_trend_watcher.py). Quet DOC LAP, dung chung
    cache nen voi cac khu vuc khac trong lan chay nay.

    Ngoai gui mail, con: (1) cham diem "dung/sai" cho cac tin hieu CU da ban truoc
    do (evaluate_pending - dung lai candles vua fetch, khong ton them request), va
    (2) ghi lai tin hieu MOI vua ban vao ematrend_history (record_event) de sau nay
    cham diem - xem src/signal/ema_trend_tracker.py va thong ke tren dashboard."""
    try:
        candles = _fetch_cached(cache, sym, tf, cfg)
    except Exception as e:
        print("[WARN] {} {} [ematrend] fetch loi: {}".format(sym, tf, e))
        return 0
    if not candles or len(candles) < 210:
        print("[WARN] {} {} [ematrend] khong du nen ({})".format(
            sym, tf, len(candles) if candles else 0))
        return 0

    # Cham diem cac tin hieu cu (khong ton request - dung lai candles vua fetch)
    try:
        n_eval = evaluate_pending(ematrend_history, candles, sym, tf)
        if n_eval:
            print("  {} {} [ematrend] da cham diem {} moc tin hieu cu".format(sym, tf, n_eval))
    except Exception as e:
        print("[WARN] {} {} [ematrend] evaluate_pending loi: {}".format(sym, tf, e))

    try:
        atr = IndicatorService.atr(candles)
    except Exception:
        atr = None

    sent = 0
    key_triple = "EMATREND-TRIPLE {} {}".format(sym, tf)
    key_cross = "EMATREND-CROSS {} {}".format(sym, tf)

    try:
        ev = EmaTrendWatcher.check_triple(candles, state, key_triple)
    except Exception as e:
        print("[WARN] {} {} [ematrend-triple] check loi: {}".format(sym, tf, e))
        ev = None
    if ev:
        ev["atr"] = atr
        subject, body = build_ema_trend_email(sym, tf, ev)
        subject = "[CLOUD][EMA-TREND] " + subject
        ok = (notifier.send(subject, body) if notifier else False) if cfg.ematrend_mail else True
        print("  {} {} [ematrend-triple] {} -> {}".format(
            sym, tf, ev["direction"], ("MAIL OK" if ok else "FAIL") if cfg.ematrend_mail else "DASHBOARD (khong mail)"))
        if ok:
            record_event(ematrend_history, sym, tf, ev, candles)
            sent += 1

    try:
        ev = EmaTrendWatcher.check_cross(candles, state, key_cross)
    except Exception as e:
        print("[WARN] {} {} [ematrend-cross] check loi: {}".format(sym, tf, e))
        ev = None
    if ev:
        ev["atr"] = atr
        subject, body = build_ema_trend_email(sym, tf, ev)
        subject = "[CLOUD][EMA-TREND] " + subject
        ok = (notifier.send(subject, body) if notifier else False) if cfg.ematrend_mail else True
        print("  {} {} [ematrend-cross] {} {} -> {}".format(
            sym, tf, ev["type"], ev["direction"], ("MAIL OK" if ok else "FAIL") if cfg.ematrend_mail else "DASHBOARD (khong mail)"))
        if ok:
            st = state.setdefault(key_cross, {})
            if ev["type"] == "crossed":
                st["crossed_ts"] = ev["_ts"]
                st["about_ts"] = None
                # Chi ghi vao ematrend_history (de sau nay cham diem dung/sai) khi
                # DA CAT HAN ("crossed") - theo yeu cau CuongNT (2026-09-22): 1 lan
                # cat EMA thuc te thuong sinh ra nhieu tin hieu "about" bao som lien
                # tiep (gap hep dan qua nhieu nen) TRUOC KHI den 1 tin hieu "crossed"
                # xac nhan - neu ghi ca "about" thi 1 su kien thi truong bi dem thanh
                # nhieu mau, lam ty le dung/sai mat y nghia thong ke (khong con doc
                # lap). Mail "about" van gui binh thuong ben tren, chi khong tao
                # ban ghi cham diem rieng nua. Xem compute_stats() trong
                # ema_trend_tracker.py (cung loc "about" phong khi con ban ghi cu).
                record_event(ematrend_history, sym, tf, ev, candles)
            else:
                st["about_ts"] = ev["_ts"]
            sent += 1

    return sent


def main():
    cfg = Config()
    notifier = create_notifier(cfg)
    state = load_state()
    signals_log = load_signals()
    _n_fixed = _fix_sell_spread_once(signals_log)
    if _n_fixed:
        print("Da sua R cho {} lenh SELL bi tru spread 2 lan".format(_n_fixed))
    ematrend_history = load_ematrend_history()

    # Reset 1 lan (do chinh cloud thuc hien -> khong bi race/merge de len):
    # neu co file RESET_SIGNALS.flag -> xoa sach lich su + trang thai, roi xoa co.
    if os.path.exists("RESET_SIGNALS.flag"):
        signals_log = []
        state = {}
        ematrend_history = {}
        try:
            os.remove("RESET_SIGNALS.flag")
        except Exception:
            pass
        print(">>> RESET_SIGNALS.flag: da xoa sach toan bo lich su tin hieu + trang thai <<<")

    if os.getenv("FORCE_TEST_MAIL", "").strip().lower() in ("1", "true"):
        _send_test_mail(cfg, notifier)
        _flag_mail_failure(notifier)
        return

    min_conf = cfg.min_confidence
    print("Cloud run {} | watchlist={} | +bollinger={} +london={} +ema_pullback={} +emacross={} | MIN_CONF={}".format(
        datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"), len(cfg.watchlist),
        len(cfg.bollinger_pairs) if cfg.bollinger_enabled else 0,
        len(cfg.london_pairs) if cfg.london_enabled else 0,
        len(cfg.emapullback_pairs) if cfg.emapullback_enabled else 0,
        len(cfg.emacross_pairs) if cfg.emacross_enabled else 0, min_conf))

    cache = {}       # (symbol, tf) -> candles, dung chung ca lan chay de do goi API trung
    htf_cache = {}
    snapshot = []
    sent = 0
    # Cron chay moi 5 phut (cho khung M5). Khung KHONG nam trong FAST_TFS chi quet o
    # lan chay roi vao moc 15 phut (phut 0-4, 15-19, ...) de giu quota Twelve Data
    # (~545 request/ngay thay vi ~1.090 neu quet du moi lan).
    fast_tfs = {t.strip().upper() for t in os.getenv("FAST_TFS", "").split(",") if t.strip()}
    slow_tick = (datetime.utcnow().minute % 15) < 5
    for sym, tf in cfg.watchlist:
        if fast_tfs and tf.upper() not in fast_tfs and not slow_tick:
            continue
        strat = strategy_for(sym)
        try:
            candles = _fetch_cached(cache, sym, tf, cfg)
        except Exception as e:
            print("[WARN] {} {} fetch loi: {}".format(sym, tf, e))
            continue
        if not candles or len(candles) < 200:
            print("[WARN] {} {} khong du nen ({})".format(sym, tf, len(candles) if candles else 0))
            continue

        # Cham WIN/LOSS cho tin hieu OPEN cua cap-khung nay
        for r in signals_log:
            if r.get("outcome") == "OPEN" and r.get("symbol") == sym and r.get("timeframe") == tf:
                try:
                    st = _parse_ct(r.get("candle_time", ""))
                    fut = _future_candles(r, candles)
                    if fut:
                        _close_if_done(r, fut)
                except Exception as e:
                    print("[WARN] cham outcome {} {} loi: {}".format(sym, tf, e))

        htf_trend = None
        if cfg.use_mtf:
            htf = higher_tf(tf)
            ck = (sym, htf)
            if ck not in htf_cache:
                try:
                    hc = _fetch_cached(cache, sym, htf, cfg)
                    htf_cache[ck] = (TrendService.direction(hc)
                                     if hc and len(hc) >= 60 else None)
                except Exception:
                    htf_cache[ck] = None
            htf_trend = htf_cache[ck]

        try:
            signal = SignalService.analyze(candles, htf_trend=htf_trend, strategy=strat)
        except Exception as e:
            print("[WARN] {} {} analyze loi: {}".format(sym, tf, e))
            continue
        last = candles[-1]
        ts = str(last.time)
        print("  {} {} [{}] | {} | close={:.5g} | ADX={:.1f}".format(
            sym, tf, strat, signal.action, last.close, signal.adx))

        snapshot.append({
            "time": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
            "symbol": sym, "timeframe": tf, "action": signal.action,
            "strategy": strat,
            "trend": signal.trend, "strength": signal.strength,
            "price": round(last.close, 5),
            "ema20": round(signal.ema20, 5), "ema50": round(signal.ema50, 5),
            "ema200": round(signal.ema200, 5), "adx": round(signal.adx, 2),
            "atr": round(getattr(signal, "atr", 0.0), 5),
            "rsi": round(getattr(signal, "rsi", 0.0), 2),
            "pattern": getattr(signal, "pattern", ""), "reason": signal.reason,
            "notified": False,
        })

        # Supertrend (he dao chieu) cho XAU M30/H1 - chay song song
        if (cfg.supertrend_enabled and sym in cfg.supertrend_symbols
                and tf in cfg.supertrend_tfs):
            try:
                sent += _handle_supertrend(sym, tf, candles, cfg, state, signals_log, notifier)
            except Exception as e:
                print("[WARN] supertrend {} {}: {}".format(sym, tf, e))

        if signal.action not in (BUY, SELL):
            continue

        # Trend da tat -> khong gui/khong ghi (van quet de hien snapshot)
        if strat == "trend" and not cfg.trend_enabled:
            print("     -> [trend] da TAT (TREND_ENABLED=0) -> bo qua")
            continue

        try:
            rec = Recommender.evaluate(signal, candles)
        except Exception as e:
            print("[WARN] {} {} recommender loi: {}".format(sym, tf, e))
            continue
        # Loc chat luong: trend dung MIN_CONFIDENCE; breakout dung nguong rieng + ADX
        if strat == "trend" and rec.confidence < min_conf:
            print("     -> [trend] conf {:.0f} < {} -> bo qua".format(rec.confidence, min_conf))
            continue
        if strat == "breakout":
            if rec.confidence < cfg.breakout_min_confidence:
                print("     -> [breakout] conf {:.0f} < {} -> bo qua".format(
                    rec.confidence, cfg.breakout_min_confidence))
                continue
            if cfg.breakout_min_adx and signal.adx < cfg.breakout_min_adx:
                print("     -> [breakout] ADX {:.1f} < {} (thi truong yeu/sideways) -> bo qua".format(
                    signal.adx, cfg.breakout_min_adx))
                continue

        skey = "{} {}".format(sym, tf)
        if state.get(skey) == ts:
            print("     -> da bao cho nen nay -> bo qua")
            continue

        # Chong ban trung: da co lenh CUNG CHIEU dang mo o cap nay -> bo qua. Tu 2026-10-11
        # xet MOI KHUNG (khong chi khung hien tai): 1 cu breakout hay bao cung luc ca
        # M15/M30/H1 = 3x rui ro cho 1 y tuong (vd 28/9 ca 3 cung thua). Backtest 4 thang
        # (sau spread): 94 lenh +32.1R MaxDD 12.6R chuoi thua 10 -> 45 lenh +23.4R
        # MaxDD 3.8R chuoi thua 5, PF 1.57 -> 1.98. Watchlist quet M15 truoc nen M15 duoc uu tien.
        if any(r.get("outcome") == "OPEN" and r.get("symbol") == sym
               and r.get("strategy") == strat and r.get("action") == signal.action
               for r in signals_log):
            print("     -> da co lenh {} {} dang mo o {} (khung bat ky) -> bo qua (chong ban trung)".format(
                strat, signal.action, sym))
            continue

        try:
            # Edge = ket qua THAT cua to hop nay (thay "Do tin cay" cu). Rui ro moi lenh
            # co dinh = RISK_MIN (confidence=50): diem cu cang cao lai cang thua nhieu, khong
            # dung de tang lot nua (phan tich 2026-10-11).
            edge = _hist_edge(signals_log, strat, sym, tf)
            plan = TradeService.create(
                signal, candles, symbol=sym, balance=cfg.account_balance or None,
                confidence=50.0, risk_min=cfg.risk_min_percent,
                risk_max=cfg.risk_max_percent, strategy=strat, entry_mode=cfg.entry_mode)
            subject, body = build_signal_email(signal, sym, tf, last,
                                               recommendation=rec, trade_plan=plan, edge=edge)
            subject = "[CLOUD] " + subject
            ok = notifier.send(subject, body) if notifier else False
            print("     -> GUI MAIL: {} (conf {:.0f})".format("OK" if ok else "FAIL/none", rec.confidence))
            if ok:
                state[skey] = ts
                sent += 1
                signals_log.append({
                    "time": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
                    "candle_time": ts, "symbol": sym, "timeframe": tf,
                    "action": signal.action, "strategy": strat,
                    "entry": plan.entry_price, "sl": plan.stop_loss, "tp": plan.take_profit,
                    "rr": plan.rr_ratio, "risk_reward": plan.risk_reward,
                    "risk_percent": plan.risk_percent, "lot_size": plan.lot_size,
                    "expected_profit": plan.expected_profit,
                    "confidence": round(rec.confidence, 1), "outcome": "OPEN",
                "edge_r": edge["edge_r"], "edge_n": edge["n"],
                })
        except Exception as e:
            print("[WARN] {} {} tao/gui lenh loi: {}".format(sym, tf, e))
            continue

    # ----- Bollinger + London: tin hieu roi rac, quet DOC LAP ngoai watchlist chinh -----
    if cfg.bollinger_enabled:
        for sym, tf in cfg.bollinger_pairs:
            try:
                sent += _scan_discrete(sym, tf, "bollinger", cfg, state, signals_log, snapshot, notifier, cache)
            except Exception as e:
                print("[WARN] bollinger {} {}: {}".format(sym, tf, e))
    if cfg.london_enabled:
        for sym, tf in cfg.london_pairs:
            try:
                sent += _scan_discrete(sym, tf, "london", cfg, state, signals_log, snapshot, notifier, cache)
            except Exception as e:
                print("[WARN] london {} {}: {}".format(sym, tf, e))

    # ----- EMA Pullback: chien luoc VAO LENH THAT (H1 xu huong + M15 hoi ve EMA20/50/100
    # + xac nhan nen dao chieu) - xem docstring src/signal/ema_pullback_engine.py. Quet
    # DOC LAP nhu Bollinger/London, dung chung cache nen (khong ton them request API). -----
    if cfg.emapullback_enabled:
        for sym, tf in cfg.emapullback_pairs:
            try:
                sent += _scan_ema_pullback(sym, tf, cfg, state, signals_log, notifier, cache)
            except Exception as e:
                print("[WARN] ema_pullback {} {}: {}".format(sym, tf, e))

    # ----- EMA Cross Watch: CANH BAO rieng (khong phai chien luoc vao lenh), quet DOC LAP.
    # Symbol trong emacross_slow_symbols (vd EURUSD/GBPUSD/USDJPY) CHI duoc quet khi phut
    # UTC hien tai la :00 hoac :30 (~moi 30 phut) de tiet kiem quota Twelve Data - xem
    # giai thich trong config.py. Symbol khac (XAUUSD) van quet moi lan chay (moi 15 phut). -----
    if cfg.emacross_enabled:
        now_min = datetime.utcnow().minute
        slow_ok = now_min in (0, 30)
        for sym, tf in cfg.emacross_pairs:
            if sym in cfg.emacross_slow_symbols and not slow_ok:
                continue
            try:
                sent += _scan_ema_cross(sym, tf, cfg, state, notifier, cache)
            except Exception as e:
                print("[WARN] emacross {} {}: {}".format(sym, tf, e))

    # ----- EMA Trend Watch: thay the EMA Cross Watch (khi EMACROSS_ENABLED=0), dua
    # tren EMA20/50/200 loc theo che do EMA200 - xem src/signal/ema_trend_watcher.py.
    # Mac dinh chi XAUUSD M15 (EMATREND_PAIRS). -----
    if cfg.ematrend_enabled:
        for sym, tf in cfg.ematrend_pairs:
            try:
                sent += _scan_ema_trend(sym, tf, cfg, state, notifier, cache, ematrend_history)
            except Exception as e:
                print("[WARN] ematrend {} {}: {}".format(sym, tf, e))

    try:
        save_state(state)
        save_signals(signals_log)
        save_ematrend_history(ematrend_history)
    except Exception as e:
        print("[WARN] luu state/signals loi:", e)
    ematrend_stats = None
    try:
        ematrend_stats = compute_stats(ematrend_history)
    except Exception as e:
        print("[WARN] tinh thong ke ematrend loi:", e)
    try:
        write_dashboard(snapshot, signals_log, cfg.dashboard_data, ematrend_stats=ematrend_stats)
    except Exception as e:
        print("[WARN] ghi dashboard loi:", e)
    _flag_mail_failure(notifier)
    print("Xong. Da gui {} tin hieu.".format(sent))


if __name__ == "__main__":
    main()
