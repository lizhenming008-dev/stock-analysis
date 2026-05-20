"""
A股股票综合分析工具 - AI智能版
"""
import streamlit as st
import pandas as pd
import numpy as np
import baostock as bs
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import urllib.request
import re
import json
import threading
import atexit
from datetime import datetime, timedelta
from pathlib import Path
from streamlit_autorefresh import st_autorefresh

st.set_page_config(page_title="A股智能分析", page_icon="📈", layout="wide")

# ============================================================
# Baostock 全局连接管理（解决多用户并发时的连接冲突）
# ============================================================
_bs_lock = threading.Lock()
_bs_logged_in = False


def _bs_ensure_login():
    """确保 baostock 已登录（全局单例，线程安全）"""
    global _bs_logged_in
    with _bs_lock:
        if not _bs_logged_in:
            try:
                bs.login()
                _bs_logged_in = True
            except Exception:
                pass


def _bs_safe_logout():
    """安全登出 baostock"""
    global _bs_logged_in
    with _bs_lock:
        if _bs_logged_in:
            try:
                bs.logout()
            except Exception:
                pass
            _bs_logged_in = False


# 模块加载时登录一次
_bs_ensure_login()
# 进程退出时登出
atexit.register(_bs_safe_logout)

# ============================================================
# 股票名称映射
# ============================================================
STOCK_NAMES = {
    "000001": "平安银行", "000333": "美的集团", "000651": "格力电器",
    "000858": "五粮液", "002415": "海康威视", "002475": "立讯精密",
    "002594": "比亚迪", "300059": "东方财富", "300750": "宁德时代",
    "600030": "中信证券", "600036": "招商银行", "600276": "恒瑞医药",
    "600519": "贵州茅台", "600887": "伊利股份", "601012": "隆基绿能",
    "601318": "中国平安", "601398": "工商银行", "601857": "中国石油",
    "601888": "中国中免", "601899": "紫金矿业",
}

FAVORITES_FILE = Path(__file__).with_name("favorites.json")
NORTHBOUND_FILE = Path(__file__).with_name("northbound_holdings.csv")


def normalize_code(text):
    """提取并校验 6 位 A 股代码。"""
    if not text:
        return ""
    m = re.search(r"(\d{6})", str(text))
    return m.group(1) if m else ""


def stock_label(code):
    name = STOCK_NAMES.get(code, "")
    return f"{code} {name}".strip()


def load_favorites():
    try:
        if FAVORITES_FILE.exists():
            data = json.loads(FAVORITES_FILE.read_text(encoding="utf-8"))
            return [c for c in data if normalize_code(c)]
    except Exception:
        pass
    return []


def save_favorites(codes):
    cleaned = []
    for code in codes:
        code = normalize_code(code)
        if code and code not in cleaned:
            cleaned.append(code)
    FAVORITES_FILE.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")


def add_favorite(code):
    code = normalize_code(code)
    if not code:
        return False
    favs = load_favorites()
    if code not in favs:
        favs.append(code)
        save_favorites(favs)
    return True


def remove_favorite(code):
    code = normalize_code(code)
    favs = [c for c in load_favorites() if c != code]
    save_favorites(favs)

# ============================================================
# 数据获取
# ============================================================
def _fetch_tencent(symbol):
    """通用腾讯行情接口"""
    try:
        url = f'http://qt.gtimg.cn/q={symbol}'
        handler = urllib.request.ProxyHandler({})
        resp = urllib.request.build_opener(handler).open(url, timeout=8)
        data = resp.read().decode('gbk')
        m = re.search(r'="(.+)"', data)
        if not m: return None
        return m.group(1).split('~')
    except Exception:
        return None


def _fetch_tencent_batch(codes):
    """批量获取腾讯实时行情（用于全市场预筛）"""
    results = {}
    batch_size = 80
    for i in range(0, len(codes), batch_size):
        batch = codes[i:i+batch_size]
        symbols = []
        for code in batch:
            pfx = 'sh' if code.startswith('6') else 'sz'
            symbols.append(f'{pfx}{code}')
        try:
            url = f"http://qt.gtimg.cn/q={','.join(symbols)}"
            handler = urllib.request.ProxyHandler({})
            resp = urllib.request.build_opener(handler).open(url, timeout=15)
            data = resp.read().decode('gbk')
            for line in data.splitlines():
                m = re.search(r'="(.+)"', line)
                if m:
                    parts = m.group(1).split('~')
                    if len(parts) >= 50:
                        raw_code = parts[2]
                        if len(raw_code) == 6:
                            try:
                                results[raw_code] = {
                                    'price': float(parts[3] or 0),
                                    'chg_pct': float(parts[32] or 0),
                                    'vol_ratio': float(parts[49] or 0),
                                    'turn': float(parts[38] or 0),
                                    'pe': float(parts[39] or 0),
                                    'amount': float(parts[37] or 0) if parts[37] else 0,
                                }
                            except (ValueError, IndexError):
                                pass
        except Exception:
            pass
    return results


@st.cache_data(ttl=86400)
def _get_all_stock_codes():
    """获取全A股股票代码列表（缓存24小时）"""
    codes = []
    try:
        _bs_ensure_login()
        rs = bs.query_stock_basic()
        if rs is None:
            return codes
        while rs.next():
            row = rs.get_row_data()
            code = row[0] if row else ''
            # 格式: sh.600519 或 sz.000001
            m = re.search(r'[a-z]{2}\.(\d{6})', code)
            if m:
                raw_code = m.group(1)
                # 排除B股、三板等
                if raw_code.startswith(('0', '3', '6')):
                    # 排除ST/退市股票（通过名称判断，但basic接口不一定有名称）
                    codes.append(raw_code)
    except Exception:
        pass
    return list(dict.fromkeys(codes))


def get_index_data():
    """获取三大指数实时数据"""
    indices = {
        '上证指数': 'sh000001',
        '深证成指': 'sz399001',
        '创业板指': 'sz399006',
    }
    result = {}
    for name, symbol in indices.items():
        f = _fetch_tencent(symbol)
        if f and len(f) >= 50:
            result[name] = {
                'price': float(f[3] or 0),
                'chg': float(f[31] or 0),
                'chg_pct': float(f[32] or 0),
            }
    return result


@st.cache_data(ttl=3600, show_spinner=False)
def get_index_mini_kline_data(days=45):
    """获取三大指数近期K线，用于首页指数卡片。"""
    indices = {
        '上证指数': 'sh.000001',
        '深证成指': 'sz.399001',
        '创业板指': 'sz.399006',
    }
    result = {}
    end_date = datetime.now().strftime("%Y-%m-%d")
    start_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    try:
        _bs_ensure_login()
        for name, symbol in indices.items():
            rs = bs.query_history_k_data_plus(
                symbol,
                'date,open,close,high,low,volume,pctChg',
                start_date=start_date,
                end_date=end_date,
                frequency='d',
                adjustflag='2'
            )
            rows = []
            while rs.next():
                rows.append(rs.get_row_data())
            if rows:
                df_idx = pd.DataFrame(rows, columns=['date', 'open', 'close', 'high', 'low', 'vol', 'pct'])
                for col in ['open', 'close', 'high', 'low', 'vol', 'pct']:
                    df_idx[col] = pd.to_numeric(df_idx[col], errors='coerce')
                df_idx = df_idx.dropna(subset=['open', 'close', 'high', 'low'])
                if len(df_idx) >= 3:
                    result[name] = df_idx.tail(30)
    except Exception:
        pass
    return result


def get_rt(code):
    """获取个股实时行情（含五档盘面数据）"""
    pfx = 'sh' if code.startswith('6') else 'sz'
    f = _fetch_tencent(f'{pfx}{code}')
    if not f or len(f) < 70: return None

    def _f(i, typ='float'):
        try:
            v = f[i] if i < len(f) else '0'
            if typ == 'float': return float(v or 0)
            if typ == 'int': return int(float(v or 0))
            return str(v)
        except Exception:
            return 0 if typ != 'str' else ''

    return {
        # 基础行情
        'price': _f(3), 'pre_close': _f(4), 'open': _f(5),
        'high': _f(33), 'low': _f(34),
        'chg': _f(31), 'chg_pct': _f(32),
        'vol': _f(6, 'int'), 'amount': _f(37),
        'turn': _f(38), 'pe': _f(39), 'pe_dyn': _f(52), 'pb': _f(46),
        'time': f[30] if len(f) > 30 else '',
        # 五档买盘
        'buy_prices': [_f(9), _f(11), _f(13), _f(15), _f(17)],
        'buy_vols': [_f(10, 'int'), _f(12, 'int'), _f(14, 'int'), _f(16, 'int'), _f(18, 'int')],
        # 五档卖盘
        'sell_prices': [_f(19), _f(21), _f(23), _f(25), _f(27)],
        'sell_vols': [_f(20, 'int'), _f(22, 'int'), _f(24, 'int'), _f(26, 'int'), _f(28, 'int')],
        # 盘面指标
        'outer_disc': _f(7, 'int'),    # 外盘（主动买盘）
        'inner_disc': _f(8, 'int'),    # 内盘（主动卖盘）
        'vol_ratio': _f(49),            # 量比
        'bid_ask_diff': _f(50, 'int'),  # 委差
        'amplitude': _f(43),            # 振幅%
        'avg_price': _f(51),            # 均价
        'limit_up': _f(47),             # 涨停价
        'limit_down': _f(48),           # 跌停价
        # 涨跌幅统计
        'chg_5d': _f(69),              # 5日涨跌幅
        'chg_20d': _f(70),             # 20日涨跌幅
        'chg_ytd': _f(62),             # 年初至今涨跌幅
        'high_52w': _f(67),            # 52周最高
        'low_52w': _f(68),             # 52周最低
        # 市值（亿）
        'circ_mv': _f(44),             # 流通市值
        'total_mv': _f(45),            # 总市值
        'status': f[40] if len(f) > 40 else '',
    }


@st.cache_data(ttl=300)
def get_history(code, start, end, frequency='d'):
    """获取历史K线
    frequency: d(日K), w(周K), m(月K), 120/60/30/15/5/1(分钟K)
    分钟级数据直接从腾讯获取，日/周/月从Baostock获取
    """
    # 分钟级数据使用腾讯接口
    if frequency in ['120', '60', '30', '15', '5', '1']:
        period_map = {'60': 'm60', '30': 'm30', '15': 'm15', '5': 'm5', '1': 'm1'}
        period = period_map.get(frequency, 'm60' if frequency == '120' else 'm5')
        count_map = {'1': 240, '5': 240, '15': 240, '30': 240, '60': 240, '120': 240}
        count = count_map.get(frequency, 240)
        raw = get_minute_kline(code, period=period, count=count)
        if raw is None or raw.empty:
            return None
        # 分钟K必须保留完整时间戳，否则不同交易日的同一时间会叠在一起。
        if 'time' in raw.columns:
            raw['date'] = raw['time'].astype(str)
        if frequency == '120':
            raw = aggregate_minute_bars(raw, group_size=2)
        raw = raw.rename(columns={'amount': 'amt'})
        raw['pct'] = raw['close'].pct_change() * 100
        raw['turn'] = 0
        return raw.dropna(subset=['open', 'close', 'high', 'low'])
    try:
        _bs_ensure_login()
        pfx = 'sh' if code.startswith('6') else 'sz'
        freq_map = {'w': 'w', 'm': 'm', 'd': 'd'}
        freq = freq_map.get(frequency, 'd')
        rs = bs.query_history_k_data_plus(f'{pfx}.{code}',
            'date,open,close,high,low,volume,amount,turn,pctChg',
            start_date=start, end_date=end, frequency=freq, adjustflag='2')
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        if not rows: return None
        df = pd.DataFrame(rows, columns=['date','open','close','high','low','vol','amt','turn','pct'])
        for c in ['open','close','high','low','vol','amt','turn','pct']:
            df[c] = pd.to_numeric(df[c], errors='coerce')
        return df.dropna()
    except Exception:
        return None


def get_minute_kline(code, period='m5', count=240):
    """获取分钟K线数据（来自腾讯财经）
    period: m1(1分钟), m5(5分钟), m15(15分钟), m30(30分钟), m60(60分钟)
    count: 获取条数（默认240条）
    返回 DataFrame，列: time, open, close, high, low, vol, amount, date
    """
    try:
        pfx = 'sh' if code.startswith('6') else 'sz'
        url = f'http://ifzq.gtimg.cn/appstock/app/kline/mkline?param={pfx}{code},{period},,{count}'
        handler = urllib.request.ProxyHandler({})
        resp = urllib.request.build_opener(handler).open(url, timeout=10)
        data = json.loads(resp.read().decode('utf-8'))
        kdata = data.get('data', {}).get(f'{pfx}{code}', {}).get(period, [])
        if not kdata: return None
        rows = []
        for item in kdata:
            if len(item) >= 6:
                dt_str = str(item[0])
                # 解析日期和时间
                if len(dt_str) >= 12:
                    date_part = dt_str[:8]   # 20260520
                    time_part = dt_str[8:12]  # 0930
                elif len(dt_str) >= 8:
                    date_part = dt_str[:8]
                    time_part = dt_str[8:] if len(dt_str) > 8 else '0000'
                else:
                    date_part = ''
                    time_part = dt_str
                # 格式化时间为 HH:MM
                if len(time_part) >= 4:
                    time_label = f"{time_part[:2]}:{time_part[2:4]}"
                else:
                    time_label = time_part
                rows.append({
                    'time': dt_str,
                    'date': date_part,
                    'time_label': time_label,
                    'open': float(item[1] or 0),
                    'close': float(item[2] or 0),
                    'high': float(item[3] or 0),
                    'low': float(item[4] or 0),
                    'vol': int(float(item[5] or 0)),
                    'amount': float(item[6] or 0) if len(item) >= 7 else 0,
                })
        if not rows: return None
        df = pd.DataFrame(rows)
        return df[df['open'] > 0]
    except Exception:
        return None


def aggregate_minute_bars(df, group_size=2):
    """把腾讯60分钟K线聚合为120分钟K线。"""
    if df is None or df.empty:
        return df
    work = df.copy().sort_values('time' if 'time' in df.columns else 'date').reset_index(drop=True)
    work['trade_day'] = work['date'].astype(str).str[:8]
    work['bar_group'] = work.groupby('trade_day').cumcount() // group_size
    rows = []
    for _, g in work.groupby(['trade_day', 'bar_group'], sort=True):
        rows.append({
            'time': str(g['date'].iloc[-1]),
            'date': str(g['date'].iloc[-1]),
            'time_label': str(g['date'].iloc[-1])[-4:-2] + ':' + str(g['date'].iloc[-1])[-2:],
            'open': float(g['open'].iloc[0]),
            'close': float(g['close'].iloc[-1]),
            'high': float(g['high'].max()),
            'low': float(g['low'].min()),
            'vol': float(g['vol'].sum()),
            'amount': float(g['amount'].sum()) if 'amount' in g.columns else 0,
        })
    return pd.DataFrame(rows)


def _parse_rt_date(rt):
    """从腾讯行情时间里解析交易日期，失败则使用本地日期。"""
    if not rt:
        return datetime.now().strftime("%Y-%m-%d")
    raw = str(rt.get('time') or '')
    if len(raw) >= 8 and raw[:8].isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    return datetime.now().strftime("%Y-%m-%d")


def _normalize_rt_volume(rt_vol, hist_df):
    """腾讯成交量多为手，Baostock 日线 volume 多为股；按量级自动对齐。"""
    if rt_vol is None:
        return np.nan
    vol = float(rt_vol or 0)
    if hist_df is None or hist_df.empty or 'vol' not in hist_df:
        return vol
    hist_med = pd.to_numeric(hist_df['vol'], errors='coerce').tail(20).median()
    if pd.notna(hist_med) and hist_med > 0 and vol < hist_med / 20:
        return vol * 100
    return vol


def merge_realtime_bar(df, rt):
    """用腾讯实时行情追加/覆盖当日K线，解决 Baostock 收盘后延迟更新的问题。"""
    if df is None or df.empty or not rt:
        return df, False, ""

    rt_date = _parse_rt_date(rt)
    df = df.copy()
    df['date'] = df['date'].astype(str)
    last_date = str(df['date'].iloc[-1])
    if rt_date < last_date:
        return df, False, ""

    close = float(rt.get('price') or 0)
    if close <= 0:
        return df, False, ""

    pre_close = float(rt.get('pre_close') or 0)
    pct = float(rt.get('chg_pct') or 0)
    open_price = float(rt.get('open') or close)
    high = max(float(rt.get('high') or close), open_price, close)
    low = min(float(rt.get('low') or close), open_price, close)
    if pre_close > 0 and pct == 0:
        pct = (close - pre_close) / pre_close * 100

    rt_row = {
        'date': rt_date,
        'open': open_price,
        'close': close,
        'high': high,
        'low': low,
        'vol': _normalize_rt_volume(rt.get('vol'), df),
        'amt': float(rt.get('amount') or 0),
        'turn': float(rt.get('turn') or 0),
        'pct': pct,
    }

    if rt_date == last_date:
        for col, val in rt_row.items():
            df.loc[df.index[-1], col] = val
        return df, True, rt_date

    df = pd.concat([df, pd.DataFrame([rt_row])], ignore_index=True)
    return df, True, rt_date


# ============================================================
# 盘面分析 & 实时方向评分
# ============================================================
def analyze_market_depth(rt):
    """分析实时盘面数据，返回各维度评分和解读"""
    if not rt:
        return None

    result = {'scores': {}, 'notes': [], 'raw': {}}

    # ------ 1. 委托盘分析 (0-35分) ------
    buy_vols = rt['buy_vols']
    sell_vols = rt['sell_vols']
    total_buy_v = sum(buy_vols)
    total_sell_v = sum(sell_vols)

    if total_buy_v + total_sell_v > 0:
        bid_ask_ratio = (total_buy_v - total_sell_v) / (total_buy_v + total_sell_v) * 100
    else:
        bid_ask_ratio = 0

    result['raw']['bid_ask_ratio'] = bid_ask_ratio
    result['raw']['total_buy_vol'] = total_buy_v
    result['raw']['total_sell_vol'] = total_sell_v

    if bid_ask_ratio > 20:
        result['scores']['委托盘'] = 32
        result['notes'].append('买盘挂单明显多于卖盘，多头意愿强')
    elif bid_ask_ratio > 8:
        result['scores']['委托盘'] = 25
        result['notes'].append('买盘挂单多于卖盘，短线偏多')
    elif bid_ask_ratio > -8:
        result['scores']['委托盘'] = 18
        result['notes'].append('买卖盘挂单均衡，方向不明确')
    elif bid_ask_ratio > -20:
        result['scores']['委托盘'] = 10
        result['notes'].append('卖盘挂单多于买盘，短线偏空')
    else:
        result['scores']['委托盘'] = 5
        result['notes'].append('卖盘挂单明显多于买盘，空头压力大')

    # ------ 2. 资金流向（内外盘）(0-25分) ------
    outer = rt['outer_disc']
    inner = rt['inner_disc']
    result['raw']['outer'] = outer
    result['raw']['inner'] = inner

    if outer + inner > 0:
        outer_ratio = outer / (outer + inner) * 100
    else:
        outer_ratio = 50

    result['raw']['outer_ratio'] = outer_ratio

    if outer_ratio > 58:
        result['scores']['资金流向'] = 23
        result['notes'].append('主动性买盘占比高（{}%），资金积极进场'.format(int(outer_ratio)))
    elif outer_ratio > 52:
        result['scores']['资金流向'] = 18
        result['notes'].append('主动性买盘略多（{}%），资金偏向流入'.format(int(outer_ratio)))
    elif outer_ratio > 48:
        result['scores']['资金流向'] = 12
        result['notes'].append('主动性买卖盘接近（{}%），方向中性'.format(int(outer_ratio)))
    elif outer_ratio > 42:
        result['scores']['资金流向'] = 8
        result['notes'].append('主动性卖盘略多（{}%），资金偏向流出'.format(int(outer_ratio)))
    else:
        result['scores']['资金流向'] = 4
        result['notes'].append('主动性卖盘占比高（{}%），资金明显流出'.format(int(outer_ratio)))

    # ------ 3. 量能分析 (0-20分) ------
    vol_ratio = rt['vol_ratio']
    chg = rt['chg']
    result['raw']['vol_ratio'] = vol_ratio

    if vol_ratio > 2.0 and chg > 0:
        result['scores']['量能'] = 19
        result['notes'].append('量比{:.1f}，明显放量上涨，资金活跃'.format(vol_ratio))
    elif vol_ratio > 1.5 and chg > 0:
        result['scores']['量能'] = 16
        result['notes'].append('量比{:.1f}，放量上涨，有增量资金'.format(vol_ratio))
    elif vol_ratio > 2.0 and chg < 0:
        result['scores']['量能'] = 8
        result['notes'].append('量比{:.1f}，放量下跌需警惕'.format(vol_ratio))
    elif vol_ratio > 1.2:
        result['scores']['量能'] = 13
        result['notes'].append('量比{:.1f}，温和放量'.format(vol_ratio))
    elif vol_ratio > 0.7:
        result['scores']['量能'] = 10
        result['notes'].append('量比{:.1f}，正常交易量'.format(vol_ratio))
    else:
        result['scores']['量能'] = 8
        result['notes'].append('量比{:.1f}，交投清淡'.format(vol_ratio))

    # ------ 4. 价格位置 (0-20分) ------
    if rt['high'] != rt['low']:
        price_pos = (rt['price'] - rt['low']) / (rt['high'] - rt['low']) * 100
    else:
        price_pos = 50

    result['raw']['price_pos'] = price_pos

    if price_pos > 80 and chg > 0:
        result['scores']['价格位置'] = 18
        result['notes'].append('价格在今日高位区，走势强劲')
    elif price_pos > 60:
        result['scores']['价格位置'] = 14
        result['notes'].append('价格在今日中高区域，偏强势')
    elif price_pos > 40:
        result['scores']['价格位置'] = 11
        result['notes'].append('价格在今日中位，震荡格局')
    elif price_pos > 20:
        result['scores']['价格位置'] = 8
        result['notes'].append('价格在今日中低区域，偏弱势')
    else:
        result['scores']['价格位置'] = 5
        result['notes'].append('价格在今日低位区，走势疲软')

    # ------ 综合评分 ------
    total = sum(result['scores'].values())
    result['total'] = max(5, min(95, total))

    # 方向判断
    if result['total'] >= 70:
        result['direction'] = '强势看多'
        result['emoji'] = '🟢'
        result['color'] = '#00E676'
    elif result['total'] >= 55:
        result['direction'] = '短线偏多'
        result['emoji'] = '🟡'
        result['color'] = '#FFEE58'
    elif result['total'] >= 40:
        result['direction'] = '中性震荡'
        result['emoji'] = '⚪'
        result['color'] = '#BDBDBD'
    elif result['total'] >= 25:
        result['direction'] = '短线偏空'
        result['emoji'] = '🟠'
        result['color'] = '#FFA726'
    else:
        result['direction'] = '弱势看空'
        result['emoji'] = '🔴'
        result['color'] = '#EF5350'

    return result


def get_rt_summary(rt):
    """获取实时数据的文字摘要"""
    if not rt: return {}
    return {
        '涨幅': f"{rt['chg_pct']:+.2f}%",
        '量比': f"{rt['vol_ratio']:.2f}",
        '振幅': f"{rt['amplitude']:.2f}%",
        '换手': f"{rt['turn']:.2f}%",
        '市盈率': f"{rt['pe_dyn']:.1f}",
        '市净率': f"{rt['pb']:.2f}",
        '涨停': f"{rt['limit_up']:.2f}",
        '跌停': f"{rt['limit_down']:.2f}",
        '均价': f"{rt['avg_price']:.2f}",
        '52周高': f"{rt['high_52w']:.2f}",
        '52周低': f"{rt['low_52w']:.2f}",
        '5日涨幅': f"{rt['chg_5d']:+.2f}%",
        '20日涨幅': f"{rt['chg_20d']:+.2f}%",
    }


# ============================================================
# 价格区间分析（多周期位置判断）
# ============================================================
def price_zone_analysis(df, rt):
    """分析当前价格在各时间周期中的位置，识别高位/低位区"""
    current = df['close'].iloc[-1]
    all_results = {}

    timeframes = [
        ('5日', 5), ('10日', 10), ('20日', 20), ('60日', 60),
        ('120日', 120), ('250日', 250),
    ]
    if len(df) > 0:
        timeframes.append(('数据全期', len(df)))

    for name, period in timeframes:
        if len(df) >= period:
            seg = df.tail(period)
            seg_high = seg['high'].max()
            seg_low = seg['low'].min()
            rng = seg_high - seg_low
            position = (current - seg_low) / rng * 100 if rng > 0 else 50

            if position >= 90:
                zone, color = '🔴 极端高位', '#FF1744'
                advice = '短期严重超买，随时可能见顶回落'
            elif position >= 75:
                zone, color = '🟠 偏高区域', '#FFA726'
                advice = '价格处于中高位，追高风险较大'
            elif position >= 60:
                zone, color = '🟡 中高区域', '#FFEE58'
                advice = '略高于中位，上涨空间有限'
            elif position >= 40:
                zone, color = '⚪ 中间区域', '#BDBDBD'
                advice = '价格处于中间位置，方向不明确'
            elif position >= 25:
                zone, color = '🟢 中低区域', '#66BB6A'
                advice = '略低于中位，下跌空间有限'
            elif position >= 10:
                zone, color = '🟢 偏低区域', '#26A69A'
                advice = '价格处于中低位，可能存在支撑'
            else:
                zone, color = '🔵 极端低位', '#29B6F6'
                advice = '短期严重超卖，随时可能见底反弹'

            all_results[name] = {
                'high': seg_high, 'low': seg_low,
                'position': position, 'zone': zone,
                'color': color, 'advice': advice,
            }

    # 关键阻力位和支撑位
    last = df.iloc[-1]
    resistance = []  # 价格上方的关键位
    support = []     # 价格下方的关键位

    # 各周期最高/最低
    for p_label, p_days in [('5日', 5), ('10日', 10), ('20日', 20), ('60日', 60)]:
        if len(df) >= p_days:
            seg = df.tail(p_days)
            h, lo = seg['high'].max(), seg['low'].min()
            if h > current:
                resistance.append((f'{p_label}最高', h))
            if lo < current:
                support.append((f'{p_label}最低', lo))

    # BOLL
    if pd.notna(last['bup']) and last['bup'] > current:
        resistance.append(('BOLL上轨', last['bup']))
    if pd.notna(last['bdn']) and last['bdn'] < current:
        support.append(('BOLL下轨', last['bdn']))

    # MA均线
    for label, col in [('MA5', 'ma5'), ('MA10', 'ma10'), ('MA20', 'ma20'), ('MA60', 'ma60')]:
        val = last[col]
        if pd.notna(val):
            if val > current:
                resistance.append((label, val))
            else:
                support.append((label, val))

    # 涨停/跌停
    if rt:
        if rt['limit_up'] > current:
            resistance.append(('涨停价', rt['limit_up']))
        if rt['limit_down'] < current:
            support.append(('跌停价', rt['limit_down']))
        if rt['high_52w'] > current:
            resistance.append(('52周最高', rt['high_52w']))
        if rt['low_52w'] < current:
            support.append(('52周最低', rt['low_52w']))

    # 排序：阻力位从近到远，支撑位从近到远
    resistance.sort(key=lambda x: x[1])
    support.sort(key=lambda x: x[1], reverse=True)

    return all_results, resistance[:8], support[:8]


# ============================================================
# 技术指标 + 信号计算
# ============================================================
def calc_all(df):
    df = df.copy()
    c, h, l = df['close'], df['high'], df['low']

    # 均线
    df['ma5'] = c.rolling(5).mean()
    df['ma10'] = c.rolling(10).mean()
    df['ma20'] = c.rolling(20).mean()
    df['ma60'] = c.rolling(60).mean()

    # MACD
    e12 = c.ewm(span=12, adjust=False).mean()
    e26 = c.ewm(span=26, adjust=False).mean()
    df['dif'] = e12 - e26
    df['dea'] = df['dif'].ewm(span=9, adjust=False).mean()
    df['macd'] = 2 * (df['dif'] - df['dea'])

    # RSI
    d = c.diff()
    g = d.where(d > 0, 0.0)
    lo = -d.where(d < 0, 0.0)
    df['rsi'] = 100 - (100 / (1 + g.ewm(alpha=1/14, adjust=False).mean() / lo.ewm(alpha=1/14, adjust=False).mean()))

    # BOLL
    df['bmid'] = c.rolling(20).mean()
    s20 = c.rolling(20).std()
    df['bup'] = df['bmid'] + 2 * s20
    df['bdn'] = df['bmid'] - 2 * s20

    # KDJ
    l9, h9 = l.rolling(9).min(), h.rolling(9).max()
    rsv_val = (c - l9) / (h9 - l9) * 100
    df['k'] = rsv_val.ewm(alpha=1/3, adjust=False).mean()
    df['d'] = df['k'].ewm(alpha=1/3, adjust=False).mean()
    df['j'] = 3 * df['k'] - 2 * df['d']

    # 成交量均线
    df['vol_ma5'] = df['vol'].rolling(5).mean()
    df['vol_ma20'] = df['vol'].rolling(20).mean()

    # ====== 买卖信号 ======
    df['ma_signal'] = 0
    df['macd_signal'] = 0
    df['kdj_signal'] = 0
    df['boll_signal'] = 0
    df['bottom_divergence'] = 0
    df['top_divergence'] = 0
    df['divergence_note'] = ""

    for i in range(1, len(df)):
        # MA金叉死叉
        if pd.notna(df['ma5'].iloc[i]) and pd.notna(df['ma20'].iloc[i]) and \
           pd.notna(df['ma5'].iloc[i-1]) and pd.notna(df['ma20'].iloc[i-1]):
            if df['ma5'].iloc[i-1] <= df['ma20'].iloc[i-1] and df['ma5'].iloc[i] > df['ma20'].iloc[i]:
                df.loc[df.index[i], 'ma_signal'] = 1
            elif df['ma5'].iloc[i-1] >= df['ma20'].iloc[i-1] and df['ma5'].iloc[i] < df['ma20'].iloc[i]:
                df.loc[df.index[i], 'ma_signal'] = -1

        # MACD金叉死叉
        if pd.notna(df['dif'].iloc[i]) and pd.notna(df['dea'].iloc[i]) and \
           pd.notna(df['dif'].iloc[i-1]) and pd.notna(df['dea'].iloc[i-1]):
            if df['dif'].iloc[i-1] <= df['dea'].iloc[i-1] and df['dif'].iloc[i] > df['dea'].iloc[i]:
                df.loc[df.index[i], 'macd_signal'] = 1
            elif df['dif'].iloc[i-1] >= df['dea'].iloc[i-1] and df['dif'].iloc[i] < df['dea'].iloc[i]:
                df.loc[df.index[i], 'macd_signal'] = -1

        # KDJ金叉死叉
        if pd.notna(df['k'].iloc[i]) and pd.notna(df['d'].iloc[i]) and \
           pd.notna(df['k'].iloc[i-1]) and pd.notna(df['d'].iloc[i-1]):
            if df['k'].iloc[i-1] <= df['d'].iloc[i-1] and df['k'].iloc[i] > df['d'].iloc[i]:
                df.loc[df.index[i], 'kdj_signal'] = 1
            elif df['k'].iloc[i-1] >= df['d'].iloc[i-1] and df['k'].iloc[i] < df['d'].iloc[i]:
                df.loc[df.index[i], 'kdj_signal'] = -1

        # BOLL触轨
        if pd.notna(df['bdn'].iloc[i]) and df['low'].iloc[i] <= df['bdn'].iloc[i]:
            df.loc[df.index[i], 'boll_signal'] = 1
        if pd.notna(df['bup'].iloc[i]) and df['high'].iloc[i] >= df['bup'].iloc[i]:
            df.loc[df.index[i], 'boll_signal'] = -1

    df = detect_divergences(df)
    return df


def _append_divergence_note(df, idx, note):
    old = str(df.loc[idx, 'divergence_note'] or "")
    df.loc[idx, 'divergence_note'] = note if not old else f"{old} + {note}"


def _pivot_indices(series, mode='low', window=3):
    pivots = []
    values = series.reset_index(drop=True)
    for i in range(window, len(values) - window):
        seg = values.iloc[i-window:i+window+1]
        val = values.iloc[i]
        if pd.isna(val):
            continue
        if mode == 'low' and val == seg.min() and val < values.iloc[i-1] and val <= values.iloc[i+1]:
            pivots.append(i)
        elif mode == 'high' and val == seg.max() and val > values.iloc[i-1] and val >= values.iloc[i+1]:
            pivots.append(i)
    return pivots


def detect_divergences(df, window=3, min_gap=5):
    """检测价格与 MACD/RSI 的顶背离、底背离。"""
    df = df.copy()
    if len(df) < window * 2 + min_gap + 10:
        return df

    indicator_specs = [
        ('dif', 'MACD'),
        ('rsi', 'RSI'),
    ]

    lows = _pivot_indices(df['low'], 'low', window)
    highs = _pivot_indices(df['high'], 'high', window)

    for indicator, label in indicator_specs:
        if indicator not in df.columns:
            continue

        for prev_i, curr_i in zip(lows, lows[1:]):
            if curr_i - prev_i < min_gap:
                continue
            prev_val = df[indicator].iloc[prev_i]
            curr_val = df[indicator].iloc[curr_i]
            if pd.isna(prev_val) or pd.isna(curr_val):
                continue
            price_lower_low = df['low'].iloc[curr_i] < df['low'].iloc[prev_i] * 0.995
            indicator_higher_low = curr_val > prev_val
            if price_lower_low and indicator_higher_low:
                idx = df.index[curr_i]
                df.loc[idx, 'bottom_divergence'] = 1
                _append_divergence_note(df, idx, f"{label}底背离")

        for prev_i, curr_i in zip(highs, highs[1:]):
            if curr_i - prev_i < min_gap:
                continue
            prev_val = df[indicator].iloc[prev_i]
            curr_val = df[indicator].iloc[curr_i]
            if pd.isna(prev_val) or pd.isna(curr_val):
                continue
            price_higher_high = df['high'].iloc[curr_i] > df['high'].iloc[prev_i] * 1.005
            indicator_lower_high = curr_val < prev_val
            if price_higher_high and indicator_lower_high:
                idx = df.index[curr_i]
                df.loc[idx, 'top_divergence'] = -1
                _append_divergence_note(df, idx, f"{label}顶背离")

    return df


# ============================================================
# AI综合评分系统
# ============================================================
def calc_ai_score(row, df_recent):
    """综合多指标打分，返回 0-100 分 + 各维度明细"""
    detail = {}

    # 1. 均线趋势 (0-25)
    if pd.notna(row['ma5']) and pd.notna(row['ma20']) and pd.notna(row['ma60']):
        if row['close'] > row['ma5'] > row['ma20'] > row['ma60']:
            detail['均线'] = 25
        elif row['close'] > row['ma5'] > row['ma20']:
            detail['均线'] = 20
        elif row['ma5'] > row['ma20']:
            detail['均线'] = 15
        elif row['close'] > row['ma20']:
            detail['均线'] = 12
        elif row['close'] > row['ma60']:
            detail['均线'] = 8
        else:
            detail['均线'] = 4
    else:
        detail['均线'] = 12

    # 2. MACD (0-25)
    if pd.notna(row['dif']) and pd.notna(row['dea']):
        if row['dif'] > row['dea'] and row['dif'] > 0 and row['macd'] > 0:
            detail['MACD'] = 25
        elif row['dif'] > row['dea'] and row['dif'] > 0:
            detail['MACD'] = 20
        elif row['dif'] > row['dea']:
            detail['MACD'] = 15
        elif row['dif'] > 0:
            detail['MACD'] = 10
        else:
            detail['MACD'] = 5
    else:
        detail['MACD'] = 12

    # 3. RSI (0-20)
    if pd.notna(row['rsi']):
        rsi = row['rsi']
        if 40 <= rsi <= 65:
            detail['RSI'] = 18
        elif 30 <= rsi <= 70:
            detail['RSI'] = 14
        elif rsi < 30:
            detail['RSI'] = 12
        else:
            detail['RSI'] = 8
    else:
        detail['RSI'] = 10

    # 4. KDJ (0-15)
    if pd.notna(row['k']) and pd.notna(row['d']):
        if row['k'] > row['d'] and 20 < row['k'] < 80:
            detail['KDJ'] = 15
        elif row['k'] > row['d']:
            detail['KDJ'] = 10
        elif row['k'] < 20:
            detail['KDJ'] = 10
        else:
            detail['KDJ'] = 5
    else:
        detail['KDJ'] = 7

    # 5. BOLL位置 (0-15)
    if pd.notna(row['bup']) and pd.notna(row['bdn']):
        pos = (row['close'] - row['bdn']) / (row['bup'] - row['bdn']) * 100 if row['bup'] != row['bdn'] else 50
        if 20 <= pos <= 80:
            detail['布林'] = 12
        elif pos < 20:
            detail['布林'] = 10
        else:
            detail['布林'] = 8
    else:
        detail['布林'] = 8

    total = sum(detail.values())

    # 6. 信号确认加分 (0-10)
    recent_5 = df_recent.tail(5)
    confirm = 0
    buy_signals = ((recent_5['ma_signal'] == 1).sum() + (recent_5['macd_signal'] == 1).sum() +
                   (recent_5['kdj_signal'] == 1).sum() + (recent_5['boll_signal'] == 1).sum() +
                   (recent_5['bottom_divergence'] == 1).sum())
    sell_signals = ((recent_5['ma_signal'] == -1).sum() + (recent_5['macd_signal'] == -1).sum() +
                    (recent_5['kdj_signal'] == -1).sum() + (recent_5['boll_signal'] == -1).sum() +
                    (recent_5['top_divergence'] == -1).sum())
    if buy_signals >= 3:
        confirm = 8
    elif buy_signals >= 1:
        confirm = 4
    elif sell_signals >= 3:
        confirm = -5
    elif sell_signals >= 1:
        confirm = -2
    detail['信号确认'] = confirm

    total += confirm
    return max(0, min(100, total)), detail


def generate_commentary(score, detail, row, signals_summary):
    """AI风格的综合解读"""
    parts = []

    # 总评
    if score >= 75:
        parts.append("技术面综合评分 **{}分**，处于 **强势区间**，多项指标共振看多。".format(score))
    elif score >= 55:
        parts.append("技术面综合评分 **{}分**，处于 **偏强区间**，整体走势较为健康。".format(score))
    elif score >= 40:
        parts.append("技术面综合评分 **{}分**，处于 **中性区间**，方向尚不明确，建议观望。".format(score))
    elif score >= 25:
        parts.append("技术面综合评分 **{}分**，处于 **偏弱区间**，空方力量占优，注意风险。".format(score))
    else:
        parts.append("技术面综合评分 **{}分**，处于 **弱势区间**，多个指标发出警示信号。".format(score))

    # 均线
    if pd.notna(row['ma5']) and pd.notna(row['ma20']):
        if row['close'] > row['ma5'] > row['ma20']:
            parts.append("均线呈**多头排列**，价格站上所有短期均线，上升趋势较明确。")
        elif row['ma5'] > row['ma20']:
            parts.append("均线呈**金叉状态**，短期均线在长期均线上方，趋势偏多。")
        else:
            parts.append("均线呈**死叉状态**，短期均线在长期均线下方，趋势偏弱。")

    # MACD
    if pd.notna(row['dif']):
        if row['dif'] > row['dea']:
            parts.append("MACD处于**金叉状态**，多头动能占优。")
        else:
            parts.append("MACD处于**死叉状态**，空头动能占优。")

    # RSI
    if pd.notna(row['rsi']):
        rsi = row['rsi']
        if rsi > 70:
            parts.append("RSI={:.0f} 处于**超买区**，短期涨幅较大，追高需谨慎。".format(rsi))
        elif rsi < 30:
            parts.append("RSI={:.0f} 处于**超卖区**，短期跌幅较大，可能出现技术反弹。".format(rsi))
        elif rsi > 50:
            parts.append("RSI={:.0f} 处于**偏强区域**，市场情绪较为积极。".format(rsi))
        else:
            parts.append("RSI={:.0f} 处于**偏弱区域**，市场情绪较为低迷。".format(rsi))

    # KDJ
    if pd.notna(row['k']) and pd.notna(row['d']):
        if row['k'] > 80:
            parts.append("KDJ处于**高位区**（K={:.0f}），短期有回调压力。".format(row['k']))
        elif row['k'] < 20:
            parts.append("KDJ处于**低位区**（K={:.0f}），短期有反弹需求。".format(row['k']))

    # BOLL
    if pd.notna(row['bup']) and pd.notna(row['bdn']):
        pos = (row['close'] - row['bdn']) / (row['bup'] - row['bdn']) * 100 if row['bup'] != row['bdn'] else 50
        if pos > 80:
            parts.append("价格接近**布林带上轨**，短期压力较大。")
        elif pos < 20:
            parts.append("价格接近**布林带下轨**，获得支撑的可能性较大。")

    # 信号总结
    buy_cnt = signals_summary.get('buy', 0)
    sell_cnt = signals_summary.get('sell', 0)
    parts.append("近5日共出现{}个买入信号、{}个卖出信号。".format(buy_cnt, sell_cnt))

    bottom_cnt = signals_summary.get('bottom_divergence', 0)
    top_cnt = signals_summary.get('top_divergence', 0)
    if bottom_cnt:
        parts.append("近期出现**底背离**信号，说明价格创新低时动能指标没有同步走弱，可能进入反弹观察区。")
    if top_cnt:
        parts.append("近期出现**顶背离**信号，说明价格创新高时动能指标没有同步增强，需要防范冲高回落。")

    return "\n\n".join(parts)


def build_compare_data(codes, start, end):
    rows = []
    series = {}
    for code in codes:
        hist = get_history(code, start, end)
        if hist is None or len(hist) < 20:
            continue
        rt = get_rt(code)
        hist, _, _ = merge_realtime_bar(hist, rt)
        hist = calc_all(hist)
        latest = hist.iloc[-1]
        first = hist.iloc[0]
        score, _ = calc_ai_score(latest, hist)
        price = rt['price'] if rt and rt.get('price') else latest['close']
        chg_pct = rt['chg_pct'] if rt else latest.get('pct', np.nan)
        period_chg = (latest['close'] - first['close']) / first['close'] * 100 if first['close'] else np.nan
        vol_ratio = rt['vol_ratio'] if rt else np.nan
        bottom_recent = int((hist.tail(20)['bottom_divergence'] == 1).sum())
        top_recent = int((hist.tail(20)['top_divergence'] == -1).sum())
        rows.append({
            '代码': code,
            '名称': STOCK_NAMES.get(code, ''),
            '最新价': round(price, 2),
            '今日涨跌幅': f"{chg_pct:+.2f}%" if pd.notna(chg_pct) else "-",
            '区间涨跌幅': round(period_chg, 2),
            'AI评分': score,
            'RSI': round(latest['rsi'], 1) if pd.notna(latest['rsi']) else np.nan,
            '量比': round(vol_ratio, 2) if pd.notna(vol_ratio) else np.nan,
            '20日底背离': bottom_recent,
            '20日顶背离': top_recent,
        })
        norm = hist[['date', 'close']].copy()
        norm['涨跌幅'] = (norm['close'] / norm['close'].iloc[0] - 1) * 100
        series[stock_label(code)] = norm
    return pd.DataFrame(rows), series


def score_uptrend_candidate(hist, rt=None):
    """给单只股票做上涨趋势筛选评分。"""
    if hist is None or len(hist) < 60:
        return None
    hist = calc_all(hist.copy())
    latest = hist.iloc[-1]
    prev20 = hist.iloc[-20]
    close = float(latest['close'])
    ma5 = latest.get('ma5', np.nan)
    ma20 = latest.get('ma20', np.nan)
    ma60 = latest.get('ma60', np.nan)
    if pd.isna(ma5) or pd.isna(ma20) or pd.isna(ma60):
        return None

    period_chg = (close / hist['close'].iloc[0] - 1) * 100 if hist['close'].iloc[0] else np.nan
    chg_20 = (close / prev20['close'] - 1) * 100 if prev20['close'] else np.nan
    ma20_slope = (ma20 / hist['ma20'].iloc[-10] - 1) * 100 if pd.notna(hist['ma20'].iloc[-10]) and hist['ma20'].iloc[-10] else 0
    vol_ratio = rt['vol_ratio'] if rt and rt.get('vol_ratio') else (latest['vol'] / latest['vol_ma5'] if latest.get('vol_ma5') else np.nan)
    rsi = latest.get('rsi', np.nan)

    score = 0
    reasons = []
    risks = []

    if close > ma5 > ma20 > ma60:
        score += 35
        reasons.append("均线多头排列")
    elif close > ma20 and ma5 > ma20:
        score += 25
        reasons.append("短中期均线偏多")
    elif close > ma60:
        score += 12
        reasons.append("价格仍在MA60上方")

    if ma20_slope > 1.2:
        score += 18
        reasons.append("MA20向上")
    elif ma20_slope > 0:
        score += 10
        reasons.append("MA20小幅上行")

    if pd.notna(chg_20) and chg_20 > 8:
        score += 16
        reasons.append("20日涨幅强")
    elif pd.notna(chg_20) and chg_20 > 3:
        score += 10
        reasons.append("20日趋势向上")

    if pd.notna(latest.get('dif')) and pd.notna(latest.get('dea')) and latest['dif'] > latest['dea']:
        score += 12
        reasons.append("MACD偏多")

    if pd.notna(rsi):
        if 50 <= rsi <= 70:
            score += 10
            reasons.append("RSI强而未极端")
        elif rsi > 78:
            risks.append("RSI过热")
            score -= 8

    if pd.notna(vol_ratio):
        if 1.0 <= vol_ratio <= 2.8:
            score += 9
            reasons.append("量能配合")
        elif vol_ratio > 4:
            risks.append("短线放量过猛")
            score -= 5

    if int((hist.tail(10)['top_divergence'] == -1).sum()) > 0:
        risks.append("近期顶背离")
        score -= 10

    support = hist.tail(20)['low'].min()
    resistance = hist.tail(20)['high'].max()
    near_high = (resistance - close) / close * 100 if close else np.nan
    if pd.notna(near_high) and near_high < 1:
        risks.append("接近20日压力")

    return {
        'score': max(0, min(100, round(score))),
        'latest': latest,
        'period_chg': period_chg,
        'chg_20': chg_20,
        'ma20_slope': ma20_slope,
        'vol_ratio': vol_ratio,
        'support': support,
        'resistance': resistance,
        'reasons': reasons[:4],
        'risks': risks[:3] if risks else ["未见明显过热"],
    }


def scan_uptrend_candidates(codes, start, end, min_score=60):
    rows = []
    seen = []
    for raw_code in codes:
        code = normalize_code(raw_code)
        if not code or code in seen:
            continue
        seen.append(code)
        hist = get_history(code, start, end)
        if hist is None or len(hist) < 60:
            continue
        rt = get_rt(code)
        hist, _, _ = merge_realtime_bar(hist, rt)
        result = score_uptrend_candidate(hist, rt)
        if not result or result['score'] < min_score:
            continue
        latest = result['latest']
        rows.append({
            '代码': code,
            '名称': STOCK_NAMES.get(code, ''),
            '趋势分': result['score'],
            '最新价': round(float(rt['price'] if rt and rt.get('price') else latest['close']), 2),
            '今日涨跌幅': f"{(rt['chg_pct'] if rt else latest.get('pct', np.nan)):+.2f}%" if pd.notna(rt['chg_pct'] if rt else latest.get('pct', np.nan)) else "-",
            '20日涨幅': round(result['chg_20'], 2) if pd.notna(result['chg_20']) else np.nan,
            'MA20斜率': round(result['ma20_slope'], 2),
            '量比': round(result['vol_ratio'], 2) if pd.notna(result['vol_ratio']) else np.nan,
            '支撑': round(result['support'], 2),
            '压力': round(result['resistance'], 2),
            '上涨依据': "；".join(result['reasons']),
            '风险提示': "；".join(result['risks']),
        })
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).sort_values(['趋势分', '20日涨幅'], ascending=False).reset_index(drop=True)


@st.cache_data(ttl=900, show_spinner=False)
def cached_scan_uptrend_candidates(codes_tuple, start, end, min_score=60):
    """缓存自动趋势扫描结果，避免每次页面刷新都重新抓取整池股票。"""
    return scan_uptrend_candidates(list(codes_tuple), start, end, min_score=min_score)


def scan_all_market_trending(min_score=55, top_n=30):
    """全A股趋势扫描（约5000只股票，耗时2-4分钟）
    使用腾讯实时行情做预筛选，再对候选股做详细技术分析
    """
    import concurrent.futures

    all_codes = _get_all_stock_codes()
    if not all_codes:
        return pd.DataFrame(), "无法获取股票列表"

    st.info(f"获取到 {len(all_codes)} 只A股代码，正在用实时行情预筛...")

    # 第一步：批量获取实时行情做预筛选
    rt_data = _fetch_tencent_batch(all_codes)
    if not rt_data:
        return pd.DataFrame(), "实时行情获取失败，请稍后重试"

    # 预筛选：保留活跃交易、涨幅合理、非ST的股票
    candidates = []
    for code, data in rt_data.items():
        try:
            price = data.get('price', 0)
            chg = data.get('chg_pct', 0)
            vol_ratio = data.get('vol_ratio', 0)
            amount = data.get('amount', 0)

            # 过滤条件
            if price <= 2 or price > 500:
                continue  # 低价或高价股
            if abs(chg) > 9.5:
                continue  # 涨停或跌停
            if amount < 1000:
                continue  # 成交额太小（万元）
            if vol_ratio < 0.3:
                continue  # 极度缩量

            candidates.append((code, chg, vol_ratio))
        except Exception:
            pass

    # 按涨幅和量比初筛，优先涨幅适中+放量的
    candidates.sort(key=lambda x: (x[1] if -3 <= x[1] <= 8 else -99, x[2] if x[2] > 0.8 else 0), reverse=True)
    top_candidates = candidates[:300]  # 最多300只进入详细分析

    st.info(f"实时行情预筛后 {len(candidates)} 只候选，选取前 {len(top_candidates)} 只做详细分析...")

    end_date = datetime.now().strftime("%Y-%m-%d")
    start_date = (datetime.now() - timedelta(days=120)).strftime("%Y-%m-%d")

    results = []
    completed = 0
    total = len(top_candidates)

    progress_bar = st.progress(0)
    status_text = st.empty()

    for code, _, _ in top_candidates:
        try:
            hist = get_history(code, start_date, end_date)
            if hist is None or len(hist) < 60:
                completed += 1
                continue

            rt = get_rt(code)
            hist, _, _ = merge_realtime_bar(hist, rt)
            result = score_uptrend_candidate(hist, rt)

            if result and result['score'] >= min_score:
                latest = result['latest']
                results.append({
                    '代码': code,
                    '名称': STOCK_NAMES.get(code, ''),
                    '趋势分': result['score'],
                    '最新价': round(float(rt['price'] if rt and rt.get('price') else latest['close']), 2),
                    '今日涨跌幅': f"{(rt['chg_pct'] if rt else latest.get('pct', 0)):+.2f}%",
                    '20日涨幅': round(result['chg_20'], 2) if pd.notna(result['chg_20']) else 0,
                    'MA20斜率': round(result['ma20_slope'], 2),
                    '量比': round(result['vol_ratio'], 2) if pd.notna(result['vol_ratio']) else 1,
                    '支撑': round(result['support'], 2),
                    '压力': round(result['resistance'], 2),
                    '上涨依据': "；".join(result['reasons']),
                    '风险提示': "；".join(result['risks']),
                })

            completed += 1
            if completed % 10 == 0:
                progress_bar.progress(min(completed / total, 1.0))
                status_text.text(f"分析进度：{completed}/{total}")
        except Exception:
            completed += 1
            continue

    progress_bar.empty()
    status_text.empty()

    if not results:
        return pd.DataFrame(), f"扫描了 {total} 只候选股，未有满足趋势分 ≥ {min_score} 的标的"

    df = pd.DataFrame(results).sort_values('趋势分', ascending=False).reset_index(drop=True)
    return df.head(top_n), f"全市场扫描完成，用时约 {total//10} 秒"


@st.cache_data(ttl=3600, show_spinner=False)
def get_mini_kline_data(codes, days=45):
    """批量获取个股近期日K线数据，用于首页卡片小K线。"""
    result = {}
    end_date = datetime.now().strftime("%Y-%m-%d")
    start_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    try:
        _bs_ensure_login()
        for code in codes:
            code = normalize_code(code)
            if not code:
                continue
            pfx = 'sh' if code.startswith('6') else 'sz'
            rs = bs.query_history_k_data_plus(
                f'{pfx}.{code}',
                'date,open,close,high,low,volume,pctChg',
                start_date=start_date,
                end_date=end_date,
                frequency='d',
                adjustflag='2'
            )
            rows = []
            while rs.next():
                rows.append(rs.get_row_data())
            if rows:
                df_mini = pd.DataFrame(rows, columns=['date', 'open', 'close', 'high', 'low', 'vol', 'pct'])
                for col in ['open', 'close', 'high', 'low', 'vol', 'pct']:
                    df_mini[col] = pd.to_numeric(df_mini[col], errors='coerce')
                df_mini = df_mini.dropna(subset=['open', 'close', 'high', 'low'])
                if len(df_mini) >= 3:
                    result[code] = df_mini.tail(30)
    except Exception:
        pass
    return result


def render_mini_kline_chart(df_mini, title="", height=112):
    """渲染紧凑型K线图，适合指数/股票卡片。"""
    if df_mini is None or len(df_mini) < 2:
        st.caption("K线数据暂不可用")
        return
    chg = (df_mini['close'].iloc[-1] / df_mini['close'].iloc[0] - 1) * 100 if df_mini['close'].iloc[0] else 0
    line_color = '#e93030' if chg >= 0 else '#07936f'
    fig = go.Figure()
    fig.add_trace(go.Candlestick(
        x=df_mini['date'],
        open=df_mini['open'],
        high=df_mini['high'],
        low=df_mini['low'],
        close=df_mini['close'],
        increasing_line_color='#e93030',
        increasing_fillcolor='rgba(233,48,48,0.42)',
        decreasing_line_color='#07936f',
        decreasing_fillcolor='rgba(7,147,111,0.42)',
        name='K线',
        hovertemplate=f'<b>{title}</b><br>%{{x}}<br>开:%{{open:.2f}} 高:%{{high:.2f}} 低:%{{low:.2f}} 收:%{{close:.2f}}<extra></extra>'
    ))
    fig.add_trace(go.Scatter(
        x=df_mini['date'],
        y=df_mini['close'].rolling(5).mean(),
        mode='lines',
        line=dict(color=line_color, width=1),
        name='MA5',
        hoverinfo='skip'
    ))
    fig.update_layout(
        template='plotly_white',
        height=height,
        margin=dict(t=2, b=2, l=2, r=2),
        paper_bgcolor='rgba(0,0,0,0)',
        plot_bgcolor='rgba(0,0,0,0)',
        showlegend=False,
        dragmode=False,
        xaxis_rangeslider_visible=False,
    )
    fig.update_xaxes(showticklabels=False, showgrid=False, zeroline=False, fixedrange=True)
    fig.update_yaxes(showticklabels=False, showgrid=False, zeroline=False, fixedrange=True)
    st.plotly_chart(fig, use_container_width=True, config={'displayModeBar': False, 'staticPlot': False})


def get_score_level(score):
    if score >= 80:
        return "强势", "#e93030"
    if score >= 65:
        return "偏强", "#d97706"
    if score >= 50:
        return "中性偏强", "#1769e0"
    if score >= 40:
        return "中性观察", "#667085"
    if score >= 25:
        return "偏弱", "#07936f"
    return "弱势", "#07936f"


def get_risk_profile(row, score, signals_summary, zone_data):
    risks = []
    if score < 40:
        risks.append("技术评分偏低")
    if pd.notna(row.get('rsi')) and row['rsi'] > 70:
        risks.append("RSI超买")
    if pd.notna(row.get('k')) and row['k'] > 80:
        risks.append("KDJ高位")
    if signals_summary.get('top_divergence', 0) > 0:
        risks.append("近期顶背离")
    if zone_data and any(info['position'] >= 75 for info in zone_data.values()):
        risks.append("价格处于区间高位")
    if not risks:
        risks.append("未见极端风险")
    return risks


def build_structured_report(score, row, signals_summary, zone_data, resistance_levels, support_levels, rt):
    level, _ = get_score_level(score)
    if score >= 65:
        conclusion = f"技术评级为{level}，趋势结构相对健康，适合继续跟踪强弱变化。"
    elif score >= 40:
        conclusion = f"技术评级为{level}，多空信号并不一致，更适合等待方向确认。"
    else:
        conclusion = f"技术评级为{level}，当前技术面压力较重，应优先控制风险。"

    evidence = []
    if pd.notna(row.get('ma5')) and pd.notna(row.get('ma20')) and pd.notna(row.get('ma60')):
        if row['close'] > row['ma5'] > row['ma20'] > row['ma60']:
            evidence.append("均线呈多头排列，价格站上MA5/20/60。")
        elif row['close'] < row['ma5'] < row['ma20']:
            evidence.append("均线呈空头结构，价格仍在短中期均线下方。")
        elif row['ma5'] > row['ma20']:
            evidence.append("MA5在MA20上方，短期趋势仍有支撑。")
        else:
            evidence.append("MA5在MA20下方，短期趋势偏谨慎。")
    if pd.notna(row.get('dif')) and pd.notna(row.get('dea')):
        evidence.append("MACD处于多头状态。" if row['dif'] > row['dea'] else "MACD处于空头状态。")
    if pd.notna(row.get('rsi')):
        evidence.append(f"RSI={row['rsi']:.0f}，处于{'超买' if row['rsi'] > 70 else ('超卖' if row['rsi'] < 30 else '常态')}区间。")
    if rt:
        evidence.append(f"量比{rt['vol_ratio']:.2f}，振幅{rt['amplitude']:.2f}%，盘中活跃度{'较高' if rt['vol_ratio'] > 1.5 else '一般'}。")

    risks = get_risk_profile(row, score, signals_summary, zone_data)
    if signals_summary.get('bottom_divergence', 0) > 0:
        risks.append("底背离仅代表动能衰减，仍需成交量和价格确认。")

    watch_items = []
    if resistance_levels:
        watch_items.append("上方压力：" + " / ".join([f"{label}{price:.2f}" for label, price in resistance_levels[:3]]))
    if support_levels:
        watch_items.append("下方支撑：" + " / ".join([f"{label}{price:.2f}" for label, price in support_levels[:3]]))
    if signals_summary.get('buy', 0) or signals_summary.get('sell', 0):
        watch_items.append(f"近5日信号：买{signals_summary.get('buy', 0)}个，卖{signals_summary.get('sell', 0)}个。")
    else:
        watch_items.append("近5日暂无强确认信号，等待放量或关键位突破/跌破。")

    return {
        "结论": [conclusion],
        "证据": evidence[:4],
        "风险": risks[:4],
        "观察位": watch_items[:4],
    }


def render_html_list(items):
    return "".join([f"<li>{item}</li>" for item in items])


def render_risk_strip(risks):
    if not risks:
        risks = ["未见极端风险"]
    is_low_risk = len(risks) == 1 and risks[0] == "未见极端风险"
    cls = "risk-strip low-risk" if is_low_risk else "risk-strip"
    chips = "".join([f'<span class="risk-chip">{risk}</span>' for risk in risks])
    icon = "低风险" if is_low_risk else "风险标签"
    return f'<div class="{cls}"><span>{icon}：</span>{chips}</div>'


def analyze_volume_price(df):
    """生成量价关系说明，解释放量/缩量与价格方向的组合。"""
    if df is None or len(df) < 10:
        return {
            "status": "数据不足",
            "tone": "neutral",
            "summary": "历史数据不足，暂无法判断量价关系。",
            "details": ["至少需要10个交易日数据来比较价格和成交量变化。"],
        }

    recent = df.tail(5)
    prev = df.tail(10).head(5)
    latest = df.iloc[-1]
    price_chg_5 = (recent['close'].iloc[-1] / recent['close'].iloc[0] - 1) * 100 if recent['close'].iloc[0] else 0
    vol_recent = recent['vol'].mean()
    vol_prev = prev['vol'].mean()
    vol_change = (vol_recent / vol_prev - 1) * 100 if vol_prev else 0
    vol_vs_ma = latest['vol'] / latest['vol_ma5'] if pd.notna(latest.get('vol_ma5')) and latest['vol_ma5'] else np.nan

    details = [
        f"近5日价格变化 {price_chg_5:+.2f}%，近5日均量较前5日 {vol_change:+.1f}%。",
    ]

    if price_chg_5 > 3 and vol_change > 20:
        status = "价涨量增"
        tone = "positive"
        summary = "上涨同时成交量放大，说明资金参与度提升，趋势延续性相对更好。"
    elif price_chg_5 > 3 and vol_change < -15:
        status = "价涨量缩"
        tone = "warning"
        summary = "价格继续上涨但成交量回落，属于量价背离的一种，表示追涨资金开始变谨慎。"
        details.append("这不等于一定马上下跌，但如果随后跌破短期均线或出现放量阴线，回调风险会明显增加。")
    elif abs(price_chg_5) <= 3 and vol_change > 30:
        status = "放量滞涨"
        tone = "danger"
        summary = "成交量明显放大但价格没有同步上涨，可能存在高位换手或分歧加大。"
        details.append("如果处在区间高位，需要警惕冲高回落；如果处在低位，也可能是资金试探建仓。")
    elif price_chg_5 < -3 and vol_change > 20:
        status = "放量下跌"
        tone = "danger"
        summary = "价格下跌同时成交量放大，说明卖压释放较强，短线风险偏高。"
    elif price_chg_5 < -3 and vol_change < -15:
        status = "下跌缩量"
        tone = "neutral"
        summary = "价格回落但成交量萎缩，说明恐慌抛压不强，可能是弱势调整或观望。"
    else:
        status = "量价中性"
        tone = "neutral"
        summary = "价格与成交量没有出现明显背离，当前量价关系偏中性。"

    if pd.notna(vol_vs_ma):
        if vol_vs_ma >= 1.5:
            details.append(f"最新成交量约为5日均量的 {vol_vs_ma:.1f} 倍，属于明显放量。")
        elif vol_vs_ma <= 0.7:
            details.append(f"最新成交量约为5日均量的 {vol_vs_ma:.1f} 倍，属于缩量。")
        else:
            details.append(f"最新成交量约为5日均量的 {vol_vs_ma:.1f} 倍，量能处于常态。")

    details.append("量价背离只提示动能变化，不是单独的买卖结论，需要结合趋势位置、支撑压力和次日确认。")
    return {
        "status": status,
        "tone": tone,
        "summary": summary,
        "details": details,
    }


def render_indicator_analysis(title, status, tone, summary, details):
    return f"""
    <div class="indicator-analysis-card">
        <div class="indicator-analysis-head">
            <span class="volume-status {tone}">{status}</span>
            <strong style="color:#1f2633;">{title}</strong>
        </div>
        <p>{summary}</p>
        <ul>{render_html_list(details)}</ul>
    </div>
    """


def add_chart_badge(fig, text, xref="paper", yref="paper", x=0.995, y=0.98, tone="neutral", row=None, col=None):
    colors = {
        "positive": ("#05603a", "#dff7eb", "#a8e4c8"),
        "warning": ("#b54708", "#fff7ed", "#fed7aa"),
        "danger": ("#b42318", "#fff1f1", "#ffb4b4"),
        "neutral": ("#344054", "#f2f4f7", "#d0d5dd"),
    }
    font_color, bg_color, border_color = colors.get(tone, colors["neutral"])
    kwargs = dict(
        xref=xref, yref=yref, x=x, y=y, text=text, showarrow=False,
        align="left", xanchor="right", yanchor="top",
        font=dict(size=13, color=font_color),
        bgcolor=bg_color, bordercolor=border_color, borderwidth=1, borderpad=6,
    )
    if row is not None and col is not None and xref != "paper" and yref != "paper":
        fig.add_annotation(row=row, col=col, **kwargs)
    else:
        fig.add_annotation(**kwargs)


def analyze_ma_system(df):
    latest = df.iloc[-1]
    details = []
    if pd.isna(latest.get('ma5')) or pd.isna(latest.get('ma20')) or pd.isna(latest.get('ma60')):
        return "数据不足", "neutral", "均线数据不足，暂无法判断趋势结构。", ["至少需要60个交易日才能完整计算MA60。"]

    close, ma5, ma20, ma60 = latest['close'], latest['ma5'], latest['ma20'], latest['ma60']
    if close > ma5 > ma20 > ma60:
        status, tone = "多头排列", "positive"
        summary = "价格站上MA5/20/60，短中期趋势共振偏强。"
    elif close < ma5 < ma20:
        status, tone = "空头排列", "danger"
        summary = "价格跌破短中期均线，趋势结构偏弱。"
    elif ma5 > ma20:
        status, tone = "短线偏强", "positive"
        summary = "MA5位于MA20上方，短线趋势仍有支撑。"
    else:
        status, tone = "短线偏弱", "warning"
        summary = "MA5位于MA20下方，短线趋势需要重新修复。"

    last_signal = df[df['ma_signal'] != 0].tail(1)
    details.append(f"最新：收盘价{close:.2f}，MA5={ma5:.2f}，MA20={ma20:.2f}，MA60={ma60:.2f}。")
    if len(last_signal) > 0:
        sig = "金叉" if last_signal['ma_signal'].iloc[0] == 1 else "死叉"
        details.append(f"最近均线信号：{last_signal['date'].iloc[0]} 出现{sig}。")
    details.append("均线信号适合判断趋势方向，震荡行情中容易频繁假突破，需要结合成交量确认。")
    return status, tone, summary, details


def analyze_kline_trade_plan(df, period_label):
    """为当前K线周期生成可执行的观察型买卖提示。"""
    if df is None or len(df) < 25:
        return {
            "status": "数据不足",
            "tone": "neutral",
            "summary": "当前周期K线数量不足，暂时不生成买卖提示。",
            "details": ["至少需要25根K线来判断MA5/MA20、量能和最近支撑压力。"],
        }

    latest = df.iloc[-1]
    prev = df.iloc[-2]
    close = latest['close']
    ma5 = latest.get('ma5', np.nan)
    ma20 = latest.get('ma20', np.nan)
    vol = latest.get('vol', np.nan)
    vol_ma5 = latest.get('vol_ma5', np.nan)
    recent = df.tail(min(20, len(df)))
    support = recent['low'].min()
    resistance = recent['high'].max()
    support_gap = (close - support) / close * 100 if close else np.nan
    resistance_gap = (resistance - close) / close * 100 if close else np.nan
    recent_buy = int((df.tail(5)['ma_signal'] == 1).sum())
    recent_sell = int((df.tail(5)['ma_signal'] == -1).sum())
    is_volume_up = pd.notna(vol) and pd.notna(vol_ma5) and vol_ma5 > 0 and vol >= vol_ma5 * 1.2
    is_volume_down = pd.notna(vol) and pd.notna(vol_ma5) and vol_ma5 > 0 and vol <= vol_ma5 * 0.75
    price_up = close > prev['close']

    details = [
        f"当前{period_label}收盘 {close:.2f}，MA5={fmt_num(ma5)}，MA20={fmt_num(ma20)}。",
        f"近20根K线支撑约 {support:.2f}，压力约 {resistance:.2f}。",
    ]

    buy_conditions = []
    sell_conditions = []
    if pd.notna(ma5) and pd.notna(ma20):
        if close > ma5 > ma20:
            buy_conditions.append("价格站上MA5，且MA5在MA20上方，短线趋势偏多")
        if close < ma5 < ma20:
            sell_conditions.append("价格跌破MA5，且MA5在MA20下方，短线趋势偏弱")
        if latest.get('ma_signal', 0) == 1 or recent_buy:
            buy_conditions.append("最近出现均线金叉，属于低频确认型买点")
        if latest.get('ma_signal', 0) == -1 or recent_sell:
            sell_conditions.append("最近出现均线死叉，属于趋势转弱提示")
    if is_volume_up and price_up:
        buy_conditions.append("上涨时放量，说明买盘参与度提高")
    if is_volume_up and not price_up:
        sell_conditions.append("下跌或滞涨时放量，说明分歧和卖压加大")
    if pd.notna(resistance_gap) and resistance_gap < 1:
        sell_conditions.append("价格已经靠近近20根K线压力位，追高风险上升")
    if pd.notna(support_gap) and support_gap < 1.2 and price_up:
        buy_conditions.append("价格靠近短线支撑后回升，可以作为低吸观察点")
    if is_volume_down and pd.notna(ma5) and close > ma5:
        details.append("当前缩量站在短均线上方，说明抛压不重，但上涨确认度不如放量。")

    if len(buy_conditions) >= 2 and len(sell_conditions) == 0:
        status, tone = "偏买入观察", "positive"
        summary = "当前短线条件偏多，可以等待回踩不破MA5/MA20或放量突破压力位时考虑买入。"
    elif len(sell_conditions) >= 2:
        status, tone = "偏卖出/减仓", "danger"
        summary = "当前短线风险信号较多，若跌破MA5或放量跌破近20根K线支撑，优先考虑卖出或减仓。"
    elif buy_conditions and sell_conditions:
        status, tone = "多空分歧", "warning"
        summary = "买卖条件同时存在，说明当前更适合等待确认，不宜追涨杀跌。"
    elif buy_conditions:
        status, tone = "买点待确认", "warning"
        summary = "有短线转强迹象，但最好等成交量或关键价位确认后再行动。"
    else:
        status, tone = "观望为主", "neutral"
        summary = "当前没有清晰买点，先看MA20和近20根K线支撑压力。"

    if buy_conditions:
        details.append("偏买条件：" + "；".join(buy_conditions[:3]) + "。")
    if sell_conditions:
        details.append("偏卖条件：" + "；".join(sell_conditions[:3]) + "。")
    details.append(f"实操参考：突破 {resistance:.2f} 且放量，偏买入确认；跌破 {support:.2f} 或跌破MA20，偏卖出/止损。")
    details.append("分钟K线噪音很大，这里的“买/卖”是短线观察提示，不是确定性指令。")
    return {"status": status, "tone": tone, "summary": summary, "details": details}


def analyze_macd_system(df):
    latest = df.iloc[-1]
    details = []
    if pd.isna(latest.get('dif')) or pd.isna(latest.get('dea')) or pd.isna(latest.get('macd')):
        return "数据不足", "neutral", "MACD数据不足，暂无法判断动能。", ["至少需要一段历史数据用于EMA平滑计算。"]

    dif, dea, macd = latest['dif'], latest['dea'], latest['macd']
    prev_macd = df['macd'].iloc[-2] if len(df) >= 2 and pd.notna(df['macd'].iloc[-2]) else macd
    if dif > dea and dif > 0 and macd > prev_macd:
        status, tone = "多头增强", "positive"
        summary = "DIF在DEA上方且位于0轴上方，红柱扩张，动能偏强。"
    elif dif > dea:
        status, tone = "金叉偏多", "positive"
        summary = "DIF位于DEA上方，MACD短线偏多，但仍需观察0轴位置和柱体变化。"
    elif dif < dea and macd < prev_macd:
        status, tone = "空头增强", "danger"
        summary = "DIF在DEA下方且柱体走弱，短线动能偏空。"
    else:
        status, tone = "死叉偏弱", "warning"
        summary = "DIF位于DEA下方，MACD偏谨慎，等待重新金叉或柱体收敛。"

    details.append(f"最新：DIF={dif:.3f}，DEA={dea:.3f}，MACD柱={macd:.3f}。")
    details.append("0轴上方的金叉通常更强，0轴下方的金叉更像反弹，需要价格站稳关键均线确认。")
    if int((df.tail(10)['macd_signal'] == 1).sum()) or int((df.tail(10)['macd_signal'] == -1).sum()):
        details.append(f"近10日MACD金叉{int((df.tail(10)['macd_signal'] == 1).sum())}次，死叉{int((df.tail(10)['macd_signal'] == -1).sum())}次。")
    return status, tone, summary, details


def analyze_rsi_kdj_system(df):
    latest = df.iloc[-1]
    if pd.isna(latest.get('rsi')) or pd.isna(latest.get('k')) or pd.isna(latest.get('d')):
        return "数据不足", "neutral", "RSI/KDJ数据不足，暂无法判断超买超卖。", ["需要足够历史高低点来计算KDJ。"]

    rsi, k, d = latest['rsi'], latest['k'], latest['d']
    details = [f"最新：RSI={rsi:.0f}，K={k:.0f}，D={d:.0f}。"]
    if rsi > 70 or k > 80:
        status, tone = "高位过热", "danger"
        summary = "RSI或KDJ进入高位，说明短期涨幅较大，追高风险上升。"
        details.append("高位不代表马上下跌，但若出现KDJ死叉、放量滞涨或跌破MA5，回调概率会提高。")
    elif rsi < 30 or k < 20:
        status, tone = "低位超卖", "positive"
        summary = "RSI或KDJ处于低位，说明短期抛压释放较充分，可能进入反弹观察区。"
        details.append("超卖不代表马上上涨，需要观察是否出现放量阳线、底背离或站回短期均线。")
    elif rsi > 50 and k > d:
        status, tone = "情绪偏强", "positive"
        summary = "RSI在中轴上方且KDJ偏多，短线市场情绪较积极。"
    elif rsi < 50 and k < d:
        status, tone = "情绪偏弱", "warning"
        summary = "RSI在中轴下方且KDJ偏空，短线情绪偏谨慎。"
    else:
        status, tone = "中性震荡", "neutral"
        summary = "RSI/KDJ处于中间区域，短线方向并不极端。"

    details.append("RSI/KDJ更适合判断短期情绪和位置，不能单独当作买卖依据。")
    return status, tone, summary, details


def analyze_boll_system(df):
    latest = df.iloc[-1]
    if pd.isna(latest.get('bup')) or pd.isna(latest.get('bdn')):
        return "数据不足", "neutral", "BOLL数据不足，暂无法判断通道位置。", ["BOLL需要20日均线和标准差。"]

    close, bup, bmid, bdn = latest['close'], latest['bup'], latest['bmid'], latest['bdn']
    pos = (close - bdn) / (bup - bdn) * 100 if bup != bdn else 50
    width = (bup - bdn) / bmid * 100 if bmid else 0
    details = [f"最新布林位置 {pos:.0f}%，通道宽度约 {width:.1f}%。"]
    if pos > 85:
        status, tone = "接近上轨", "danger"
        summary = "价格接近布林上轨，短期压力和波动风险上升。"
        details.append("强势股可能沿上轨运行，但如果放量滞涨或跌回中轨，回调风险会提高。")
    elif pos < 15:
        status, tone = "接近下轨", "positive"
        summary = "价格接近布林下轨，短期可能出现技术支撑或反弹。"
        details.append("弱势股可能沿下轨下行，只有站回中轨才算修复更明确。")
    elif pos >= 60:
        status, tone = "中上区间", "warning"
        summary = "价格位于布林中上区，走势偏强但继续上行空间需看量能。"
    elif pos <= 40:
        status, tone = "中下区间", "neutral"
        summary = "价格位于布林中下区，走势偏弱但未到极端。"
    else:
        status, tone = "中轨附近", "neutral"
        summary = "价格靠近布林中轨，当前更偏震荡平衡。"

    details.append(f"上轨{bup:.2f}，中轨{bmid:.2f}，下轨{bdn:.2f}。")
    return status, tone, summary, details


SIGNAL_EXPLAIN = {
    'MA金叉': ('趋势转强', '短期均线上穿中期均线，说明短线趋势开始修复。', '若价格站稳MA20且成交量放大，信号更可靠。'),
    'MA死叉': ('趋势转弱', '短期均线下穿中期均线，说明短线趋势转弱。', '若价格跌破MA20且放量，回调压力会更明显。'),
    'MACD金叉': ('动能转强', 'DIF上穿DEA，代表上涨动能开始改善。', '0轴上方金叉更强，0轴下方金叉更像反弹。'),
    'MACD死叉': ('动能转弱', 'DIF下穿DEA，代表上涨动能减弱或空头增强。', '若绿柱继续放大，需要防范趋势走弱。'),
    'KDJ金叉': ('短线反弹', 'K值上穿D值，短线情绪转强。', '低位金叉更有参考价值，高位金叉容易钝化。'),
    'KDJ死叉': ('短线回落', 'K值下穿D值，短线情绪转弱。', '高位死叉更要警惕，低位死叉可能只是弱势震荡。'),
    '触及下轨': ('接近支撑', '价格触及布林下轨，短期位置偏低。', '需要观察是否收回下轨或出现放量反弹。'),
    '触及上轨': ('接近压力', '价格触及布林上轨，短期位置偏高。', '强势股可沿上轨运行，但放量滞涨时风险增大。'),
    '底背离': ('动能修复', '价格创新低但指标没有同步创新低，说明下跌动能可能衰减。', '不等于立刻上涨，需要放量阳线或站回均线确认。'),
    '顶背离': ('动能衰减', '价格创新高但指标没有同步走强，说明上涨动能可能不足。', '不等于马上下跌，但跌破短期均线要提高警惕。'),
}


def explain_signal_name(name):
    if '底背离' in name:
        return SIGNAL_EXPLAIN['底背离']
    if '顶背离' in name:
        return SIGNAL_EXPLAIN['顶背离']
    return SIGNAL_EXPLAIN.get(name, ('信号提示', '该信号提示技术状态发生变化。', '需要结合趋势、量能和位置确认。'))


def build_signal_records(df):
    records = []
    for _, row in df.iterrows():
        signals_here = []
        if row['ma_signal'] == 1: signals_here.append('MA金叉')
        if row['ma_signal'] == -1: signals_here.append('MA死叉')
        if row['macd_signal'] == 1: signals_here.append('MACD金叉')
        if row['macd_signal'] == -1: signals_here.append('MACD死叉')
        if row['kdj_signal'] == 1: signals_here.append('KDJ金叉')
        if row['kdj_signal'] == -1: signals_here.append('KDJ死叉')
        if row['boll_signal'] == 1: signals_here.append('触及下轨')
        if row['boll_signal'] == -1: signals_here.append('触及上轨')
        if row['bottom_divergence'] == 1: signals_here.append(row['divergence_note'] or '底背离')
        if row['top_divergence'] == -1: signals_here.append(row['divergence_note'] or '顶背离')

        if not signals_here:
            continue

        has_buy = any('金叉' in s or '下轨' in s or '底背离' in s for s in signals_here)
        has_sell = any('死叉' in s or '上轨' in s or '顶背离' in s for s in signals_here)
        direction = '偏多' if has_buy else '偏空'
        if has_buy and has_sell:
            direction = '多空混合'
        strength = '强' if len(signals_here) >= 3 else ('中' if len(signals_here) == 2 else '弱')
        explanations = [explain_signal_name(s)[1] for s in signals_here[:3]]
        confirms = [explain_signal_name(s)[2] for s in signals_here[:3]]

        records.append({
            '日期': row['date'],
            '收盘价': f"{row['close']:.2f}",
            '方向': direction,
            '强度': strength,
            '信号': ' + '.join(signals_here),
            '含义': '；'.join(dict.fromkeys(explanations)),
            '确认/风险': '；'.join(dict.fromkeys(confirms)),
            'RSI': f"{row['rsi']:.1f}" if pd.notna(row['rsi']) else '-',
            'KDJ_K': f"{row['k']:.1f}" if pd.notna(row['k']) else '-',
        })
    return records


def fmt_num(value, digits=2, fallback='--'):
    try:
        if value is None or pd.isna(value):
            return fallback
        return f"{float(value):.{digits}f}"
    except Exception:
        return fallback


def render_realtime_quote_panel(rt):
    if not rt:
        return ""
    up = rt['chg_pct'] >= 0
    main_color = "#e93030" if up else "#07936f"
    sign = "+" if rt['chg_pct'] > 0 else ""
    high = max(rt['high'], rt['open'], rt['price'])
    low = min(rt['low'], rt['open'], rt['price'])
    rng = high - low if high != low else max(rt['price'] * 0.01, 0.01)
    current_top = (high - rt['price']) / rng * 100
    body_top = (high - max(rt['open'], rt['price'])) / rng * 100
    body_bottom = (high - min(rt['open'], rt['price'])) / rng * 100
    body_height = max(body_bottom - body_top, 4)
    line_top = 6
    line_height = 88
    pos_pct = (rt['price'] - low) / rng * 100 if rng else 50
    candle_color = "#e93030" if rt['price'] >= rt['open'] else "#07936f"
    amount_yi = rt['amount'] / 1e8 if rt['amount'] > 1e6 else rt['amount'] / 10000
    amount_text = f"{amount_yi:.2f}亿"
    return f"""
    <div class="quote-terminal">
        <div>
            <div class="quote-price-label">最新价</div>
            <span class="quote-price" style="color:{main_color};">{rt['price']:.2f}</span>
            <span class="quote-change" style="color:{main_color};">{sign}{rt['chg_pct']:.2f}%</span>
            <div class="quote-subline">
                涨跌额 {sign}{rt['chg']:.2f}<br>
                昨收 {rt['pre_close']:.2f} · 今开 {rt['open']:.2f}<br>
                价格处于今日区间 {pos_pct:.0f}%
            </div>
        </div>
        <div class="rt-candle-card">
            <div class="rt-candle-title">
                <span>实时日K</span>
                <span class="fresh-badge realtime">腾讯实时</span>
            </div>
            <div class="rt-candle-box">
                <div class="rt-candle-price" style="top:4px;">高 {high:.2f}</div>
                <div class="rt-candle-price" style="bottom:4px;">低 {low:.2f}</div>
                <div class="rt-candle-current" style="top:{current_top:.1f}%;"></div>
                <div class="rt-candle-line" style="top:{line_top}%;height:{line_height}%;background:{candle_color};"></div>
                <div class="rt-candle-body" style="top:{body_top:.1f}%;height:{body_height:.1f}%;background:{candle_color};"></div>
            </div>
        </div>
        <div>
            <div class="quote-grid">
                <div><div class="quote-cell-label">最高</div><div class="quote-cell-value" style="color:#e93030 !important;">{rt['high']:.2f}</div></div>
                <div><div class="quote-cell-label">最低</div><div class="quote-cell-value" style="color:#07936f !important;">{rt['low']:.2f}</div></div>
                <div><div class="quote-cell-label">成交量</div><div class="quote-cell-value">{rt['vol']/10000:.1f}万手</div></div>
                <div><div class="quote-cell-label">成交额</div><div class="quote-cell-value">{amount_text}</div></div>
                <div><div class="quote-cell-label">量比</div><div class="quote-cell-value" style="color:{'#e93030' if rt['vol_ratio'] > 1.5 else '#1f2633'} !important;">{rt['vol_ratio']:.2f}</div></div>
                <div><div class="quote-cell-label">振幅</div><div class="quote-cell-value">{rt['amplitude']:.2f}%</div></div>
                <div><div class="quote-cell-label">换手</div><div class="quote-cell-value">{rt['turn']:.2f}%</div></div>
                <div><div class="quote-cell-label">市净率</div><div class="quote-cell-value">{rt['pb']:.2f}</div></div>
                <div><div class="quote-cell-label">市盈率(动)</div><div class="quote-cell-value">{rt['pe_dyn']:.1f}</div></div>
                <div><div class="quote-cell-label">均价</div><div class="quote-cell-value">{rt['avg_price']:.2f}</div></div>
                <div><div class="quote-cell-label">涨停</div><div class="quote-cell-value" style="color:#e93030 !important;">{rt['limit_up']:.2f}</div></div>
                <div><div class="quote-cell-label">跌停</div><div class="quote-cell-value" style="color:#07936f !important;">{rt['limit_down']:.2f}</div></div>
            </div>
        </div>
        <div class="quote-footer">
            更新时间 {rt['time']} · 52周 {rt['low_52w']:.2f}~{rt['high_52w']:.2f}
        </div>
    </div>
    """


def load_northbound_data(uploaded_file=None):
    """读取北向持仓数据；默认读取同目录 northbound_holdings.csv，也支持页面上传。"""
    source = uploaded_file if uploaded_file is not None else NORTHBOUND_FILE
    if uploaded_file is None and not NORTHBOUND_FILE.exists():
        return pd.DataFrame()
    try:
        df_nb = pd.read_csv(source)
    except Exception:
        return pd.DataFrame()

    rename_map = {
        '股票代码': 'code',
        '代码': 'code',
        '日期': 'date',
        '持股数量': 'holding_shares',
        '持股市值': 'holding_value',
        '持股占比': 'holding_pct',
        '占流通股比例': 'holding_pct',
    }
    df_nb = df_nb.rename(columns={k: v for k, v in rename_map.items() if k in df_nb.columns})
    if 'code' not in df_nb.columns or 'date' not in df_nb.columns:
        return pd.DataFrame()

    df_nb['code'] = df_nb['code'].astype(str).str.extract(r'(\d{6})', expand=False)
    df_nb['date'] = pd.to_datetime(df_nb['date'], errors='coerce')
    for col in ['holding_shares', 'holding_value', 'holding_pct']:
        if col in df_nb.columns:
            df_nb[col] = pd.to_numeric(df_nb[col], errors='coerce')
    df_nb = df_nb.dropna(subset=['code', 'date']).sort_values(['code', 'date'])
    return df_nb


def analyze_northbound(code, nb_df):
    """基于北向持股日度数据生成增减持结论。"""
    if nb_df is None or nb_df.empty:
        return None, pd.DataFrame()
    code = normalize_code(code)
    data = nb_df[nb_df['code'] == code].copy().sort_values('date')
    if data.empty:
        return None, data

    primary = 'holding_shares' if 'holding_shares' in data.columns else None
    if primary is None and 'holding_value' in data.columns:
        primary = 'holding_value'
    if primary is None and 'holding_pct' in data.columns:
        primary = 'holding_pct'
    if primary is None:
        return None, data

    data['flow'] = data[primary].diff()
    latest = data.iloc[-1]
    flow_5 = data['flow'].tail(5).sum(skipna=True)
    flow_20 = data['flow'].tail(20).sum(skipna=True)

    streak = 0
    for val in data['flow'].dropna().iloc[::-1]:
        if val > 0 and streak >= 0:
            streak += 1
        elif val < 0 and streak <= 0:
            streak -= 1
        else:
            break

    if flow_20 > 0 and flow_5 > 0:
        stance = "持续增持"
        tone = "positive"
        note = "北向近20日和近5日都在增加持仓，说明中短期资金方向较一致。"
    elif flow_20 > 0 and flow_5 < 0:
        stance = "长增短减"
        tone = "warning"
        note = "中期仍是增持，但最近5日出现减仓，可能是短线获利回吐或节奏切换。"
    elif flow_20 < 0 and flow_5 > 0:
        stance = "短线回补"
        tone = "warning"
        note = "中期仍偏减持，但最近5日有回补，适合观察是否形成连续净增。"
    elif flow_20 < 0 and flow_5 < 0:
        stance = "持续减持"
        tone = "danger"
        note = "近20日和近5日均为减持，资金面没有形成支撑，需要降低技术信号权重。"
    else:
        stance = "变化不明显"
        tone = "neutral"
        note = "北向持仓变化不大，当前不应把北向作为主要判断依据。"

    summary = {
        'latest_date': latest['date'].strftime('%Y-%m-%d'),
        'latest_value': latest[primary],
        'primary': primary,
        'flow_5': flow_5,
        'flow_20': flow_20,
        'streak': streak,
        'stance': stance,
        'tone': tone,
        'note': note,
    }
    return summary, data


def format_northbound_value(value, primary):
    if pd.isna(value):
        return "--"
    if primary == 'holding_value':
        return f"{value / 1e8:.2f}亿"
    if primary == 'holding_pct':
        return f"{value:.2f}%"
    return f"{value / 10000:.1f}万股"


def render_product_step(title, body, tag):
    return f"""
    <div class="indicator-analysis-card">
        <div class="indicator-analysis-head">
            <span class="volume-status positive">{tag}</span>
            <strong style="color:#1f2633;">{title}</strong>
        </div>
        <p>{body}</p>
    </div>
    """


# ============================================================
# 初始化 Session State
# ============================================================
if 'target_code' not in st.session_state:
    st.session_state.target_code = None
if 'date_range' not in st.session_state:
    st.session_state.date_range = "近6个月"
if 'active_tab' not in st.session_state:
    st.session_state.active_tab = "综合概览"
if 'auto_refresh' not in st.session_state:
    st.session_state.auto_refresh = True
if 'kline_period' not in st.session_state:
    st.session_state.kline_period = '日K'
if 'refresh_interval' not in st.session_state:
    st.session_state.refresh_interval = 5
if 'compare_codes' not in st.session_state:
    st.session_state.compare_codes = ["600519", "300750", "601318"]

# ============================================================
# 自定义CSS样式
# ============================================================
st.markdown("""
<style>
    :root {
        --df-red: #e93030;
        --df-green: #07936f;
        --df-blue: #1769e0;
        --df-bg: #f3f5f9;
        --df-panel: #ffffff;
        --df-border: #d9e0ea;
        --df-text: #1f2633;
        --df-muted: #667085;
    }
    .stApp {
        background: var(--df-bg);
        color: var(--df-text);
    }
    .block-container {
        padding-top: 0.8rem;
        padding-left: 1.4rem;
        padding-right: 1.4rem;
        max-width: 1680px;
    }
    h1, h2, h3, h4, h5, h6, p, label, span {
        color: var(--df-text);
    }
    h1 {
        color: #111827 !important;
        font-size: 2.1rem !important;
        font-weight: 800 !important;
        padding-bottom: 0.1rem;
    }
    div[data-testid="stCaptionContainer"], .stCaption {
        color: var(--df-muted) !important;
    }
    hr {
        border-color: #dfe5ee;
        margin: 1.1rem 0;
    }
    .market-bar {
        background: var(--df-panel);
        border-radius: 6px;
        padding: 10px 20px;
        display: flex;
        justify-content: center;
        gap: 30px;
        margin-bottom: 10px;
        border: 1px solid var(--df-border);
    }
    .market-item {
        text-align: center;
    }
    .market-name {
        color: var(--df-muted);
        font-size: 12px;
    }
    .market-price {
        color: var(--df-text);
        font-size: 18px;
        font-weight: bold;
    }
    .stTabs [data-baseweb="tab-list"] {
        gap: 4px;
        border-bottom: 1px solid var(--df-border);
        background: var(--df-panel);
        padding: 0 10px;
        border-radius: 6px 6px 0 0;
    }
    .stTabs [data-baseweb="tab"] {
        border-radius: 4px 4px 0 0;
        padding: 10px 20px;
        font-size: 15px;
        color: #475467;
    }
    .stTabs [aria-selected="true"] {
        background-color: #fff4f4;
        border-bottom: 3px solid var(--df-red);
        color: var(--df-red);
    }
    div[data-testid="stMetric"] {
        background: var(--df-panel);
        border: 1px solid var(--df-border);
        border-radius: 6px;
        padding: 10px 12px;
        box-shadow: 0 1px 2px rgba(16,24,40,0.04);
    }
    .watch-card {
        background: var(--df-panel);
        border: 1px solid var(--df-border);
        border-radius:6px;
        padding:10px;
        min-height:86px;
        box-shadow: 0 1px 2px rgba(16,24,40,0.04);
    }
    .ai-commentary-card {
        background: #ffffff !important;
        color: #1f2633 !important;
        border: 1px solid #d9e0ea !important;
        border-radius: 6px !important;
        padding: 20px 24px !important;
        line-height: 1.9 !important;
        font-size: 15px !important;
        box-shadow: 0 1px 2px rgba(16,24,40,0.04);
    }
    .ai-commentary-card, .ai-commentary-card * {
        color: #1f2633 !important;
    }
    .ai-commentary-card b {
        color: #d82424 !important;
        font-weight: 800;
    }
    .pro-snapshot {
        display: grid;
        grid-template-columns: repeat(4, minmax(0, 1fr));
        gap: 12px;
        margin: 12px 0 16px;
    }
    .pro-card {
        background: #ffffff;
        border: 1px solid #d9e0ea;
        border-radius: 6px;
        padding: 14px 16px;
        box-shadow: 0 1px 2px rgba(16,24,40,0.04);
        min-height: 92px;
    }
    .pro-card-label {
        color: #667085 !important;
        font-size: 12px;
        margin-bottom: 6px;
    }
    .pro-card-value {
        color: #1f2633 !important;
        font-size: 22px;
        font-weight: 850;
        line-height: 1.2;
    }
    .pro-card-note {
        color: #667085 !important;
        font-size: 12px;
        margin-top: 8px;
    }
    .report-grid {
        display: grid;
        grid-template-columns: repeat(4, minmax(0, 1fr));
        gap: 12px;
        margin-top: 8px;
    }
    .report-card {
        background: #ffffff;
        border: 1px solid #d9e0ea;
        border-radius: 6px;
        padding: 16px 18px;
        min-height: 190px;
        box-shadow: 0 1px 2px rgba(16,24,40,0.04);
    }
    .report-card-title {
        color: #1f2633 !important;
        font-size: 16px;
        font-weight: 850;
        margin-bottom: 10px;
    }
    .report-card ul {
        margin: 0;
        padding-left: 18px;
    }
    .report-card li {
        color: #344054 !important;
        font-size: 14px;
        line-height: 1.75;
        margin: 4px 0;
    }
    .risk-strip {
        display: inline-flex;
        align-items: center;
        flex-wrap: wrap;
        gap: 8px;
        background: #fff1f1;
        border: 1px solid #ffb4b4;
        border-left: 4px solid #e93030;
        color: #b42318 !important;
        border-radius: 6px;
        padding: 10px 12px;
        margin: 2px 0 14px;
        font-size: 14px;
        font-weight: 750;
    }
    .risk-chip {
        display: inline-flex;
        align-items: center;
        background: #ffe4e4;
        border: 1px solid #ffb4b4;
        color: #b42318 !important;
        border-radius: 999px;
        padding: 2px 9px;
        font-size: 13px;
        font-weight: 750;
    }
    .risk-strip.low-risk {
        background: #eefbf5;
        border-color: #a8e4c8;
        border-left-color: #07936f;
        color: #05603a !important;
    }
    .risk-strip.low-risk .risk-chip {
        background: #dff7eb;
        border-color: #a8e4c8;
        color: #05603a !important;
    }
    .fresh-badge {
        display: inline-flex;
        align-items: center;
        border-radius: 999px;
        padding: 2px 8px;
        font-size: 12px;
        font-weight: 750;
        line-height: 1.4;
    }
    .fresh-badge.realtime {
        background: #eefbf5;
        color: #05603a !important;
        border: 1px solid #a8e4c8;
    }
    .fresh-badge.history {
        background: #fff7ed;
        color: #b54708 !important;
        border: 1px solid #fed7aa;
    }
    .kline-status {
        display: inline-flex;
        align-items: center;
        gap: 8px;
        background: #ffffff;
        border: 1px solid #d9e0ea;
        border-radius: 6px;
        padding: 8px 10px;
        margin: 2px 0 10px;
        color: #344054 !important;
        font-size: 13px;
    }
    .volume-analysis-card {
        background: #ffffff;
        border: 1px solid #d9e0ea;
        border-radius: 6px;
        padding: 16px 18px;
        margin-top: 10px;
        box-shadow: 0 1px 2px rgba(16,24,40,0.04);
    }
    .volume-analysis-head {
        display: flex;
        align-items: center;
        gap: 10px;
        margin-bottom: 10px;
    }
    .volume-status {
        border-radius: 999px;
        padding: 3px 10px;
        font-size: 13px;
        font-weight: 850;
    }
    .volume-status.positive {
        background: #eefbf5;
        color: #05603a !important;
        border: 1px solid #a8e4c8;
    }
    .volume-status.warning {
        background: #fff7ed;
        color: #b54708 !important;
        border: 1px solid #fed7aa;
    }
    .volume-status.danger {
        background: #fff1f1;
        color: #b42318 !important;
        border: 1px solid #ffb4b4;
    }
    .volume-status.neutral {
        background: #f2f4f7;
        color: #475467 !important;
        border: 1px solid #d0d5dd;
    }
    .volume-analysis-card p {
        color: #344054 !important;
        margin: 6px 0;
        font-size: 14px;
        line-height: 1.75;
    }
    .volume-analysis-card li {
        color: #475467 !important;
        font-size: 13px;
        line-height: 1.7;
        margin: 2px 0;
    }
    .indicator-analysis-card {
        background: #ffffff;
        border: 1px solid #d9e0ea;
        border-radius: 6px;
        padding: 16px 18px;
        margin-top: 10px;
        box-shadow: 0 1px 2px rgba(16,24,40,0.04);
    }
    .indicator-analysis-head {
        display: flex;
        align-items: center;
        gap: 10px;
        margin-bottom: 10px;
    }
    .indicator-analysis-card p {
        color: #344054 !important;
        margin: 6px 0;
        font-size: 14px;
        line-height: 1.75;
    }
    .indicator-analysis-card li {
        color: #475467 !important;
        font-size: 13px;
        line-height: 1.7;
        margin: 2px 0;
    }
    .quote-terminal {
        background: #ffffff;
        border: 1px solid #d9e0ea;
        border-radius: 6px;
        box-shadow: 0 2px 6px rgba(16,24,40,0.05);
        padding: 14px 16px;
        display: grid;
        grid-template-columns: 1.15fr 0.9fr 2.2fr;
        gap: 18px;
        align-items: stretch;
    }
    .quote-price-label {
        color: #667085 !important;
        font-size: 12px;
        margin-bottom: 4px;
    }
    .quote-price {
        font-size: 46px;
        font-weight: 900;
        line-height: 1;
        letter-spacing: 0;
    }
    .quote-change {
        font-size: 22px;
        font-weight: 850;
        margin-left: 8px;
    }
    .quote-subline {
        margin-top: 12px;
        color: #667085 !important;
        font-size: 12px;
        line-height: 1.7;
    }
    .rt-candle-card {
        border-left: 1px solid #edf1f6;
        border-right: 1px solid #edf1f6;
        padding: 0 16px;
    }
    .rt-candle-title {
        display: flex;
        justify-content: space-between;
        align-items: center;
        color: #1f2633 !important;
        font-weight: 850;
        font-size: 14px;
        margin-bottom: 8px;
    }
    .rt-candle-box {
        position: relative;
        height: 118px;
        background: linear-gradient(to bottom, #fff8f8 0%, #ffffff 50%, #f4fbf8 100%);
        border: 1px solid #edf1f6;
        border-radius: 6px;
        overflow: hidden;
    }
    .rt-candle-line {
        position: absolute;
        left: 50%;
        width: 2px;
        transform: translateX(-50%);
        border-radius: 2px;
    }
    .rt-candle-body {
        position: absolute;
        left: 50%;
        width: 34px;
        transform: translateX(-50%);
        border-radius: 3px;
        opacity: 0.9;
    }
    .rt-candle-price {
        position: absolute;
        right: 8px;
        font-size: 11px;
        color: #667085 !important;
        background: rgba(255,255,255,0.82);
        padding: 1px 4px;
        border-radius: 4px;
    }
    .rt-candle-current {
        position: absolute;
        left: 0;
        right: 0;
        border-top: 1px dashed #1769e0;
    }
    .quote-grid {
        display: grid;
        grid-template-columns: repeat(4, minmax(0, 1fr));
        gap: 10px 18px;
    }
    .quote-cell-label {
        color: #667085 !important;
        font-size: 12px;
        margin-bottom: 2px;
    }
    .quote-cell-value {
        color: #1f2633 !important;
        font-size: 16px;
        font-weight: 780;
    }
    .quote-footer {
        grid-column: 1 / -1;
        text-align: right;
        color: #667085 !important;
        font-size: 11px;
        border-top: 1px solid #edf1f6;
        padding-top: 8px;
    }
    @media (max-width: 900px) {
        .pro-snapshot, .report-grid {
            grid-template-columns: repeat(2, minmax(0, 1fr));
        }
        .quote-terminal {
            grid-template-columns: 1fr;
        }
        .rt-candle-card {
            border-left: 0;
            border-right: 0;
            padding: 0;
        }
    }
    div.stButton > button {
        border-radius: 6px;
        border: 1px solid #cfd7e3;
        background: #ffffff;
        color: #1f2633;
        font-weight: 650;
        min-height: 42px;
    }
    div.stButton > button[kind="primary"] {
        background: var(--df-red);
        color: #ffffff;
        border-color: var(--df-red);
    }
    div.stButton > button:hover {
        border-color: var(--df-red);
        color: var(--df-red);
        background: #fff8f8;
    }
    div.stButton > button[kind="primary"]:hover {
        background: #d82424;
        color: #ffffff;
    }
    div[data-baseweb="input"], div[data-baseweb="select"] > div {
        background: #ffffff;
        border-color: #cfd7e3;
        color: var(--df-text);
    }
    section[data-testid="stSidebar"] {
        display: none;
    }
</style>
""", unsafe_allow_html=True)

# ============================================================
# 顶部标题
# ============================================================
st.title("📈 A股智能分析系统")
st.caption("AI综合评分 · 多指标共振分析 · 买卖信号标记 · 新手友好")

# ---- 自动刷新控制 ----
col_refresh, col_interval, col_status = st.columns([1, 1.5, 3])
with col_refresh:
    auto = st.toggle("🔄 实时刷新", value=st.session_state.auto_refresh, key="toggle_refresh",
                     help="开启后页面自动刷新，模拟看盘软件实时更新行情数据")
    st.session_state.auto_refresh = auto
with col_interval:
    if st.session_state.auto_refresh:
        interval = st.select_slider("刷新间隔", options=[3, 5, 10, 15, 30],
                                     value=st.session_state.refresh_interval, key="slider_interval")
        st.session_state.refresh_interval = interval
with col_status:
    pass

# 执行自动刷新
refresh_target = st.session_state.get('target_code')
if st.session_state.auto_refresh and refresh_target is not None:
    interval_sec = st.session_state.refresh_interval
    st_autorefresh(interval=interval_sec * 1000, limit=None, key="auto_refresher")
    st.caption(f"🟢 实时刷新中（每{interval_sec}秒）· 仅刷新行情数据，历史数据有缓存不重复计算")
elif st.session_state.auto_refresh:
    st.caption("🟡 实时刷新已就绪 · 选择股票后自动刷新行情，选股页暂停刷新以保证输入稳定")
else:
    st.caption("⚪ 实时刷新已关闭 · 点击上方开关开启自动更新")

# ============================================================
# 市场指数栏
# ============================================================
indices = get_index_data()
if indices:
    index_mini_data = get_index_mini_kline_data()
    cols = st.columns(len(indices))
    for i, (name, data) in enumerate(indices.items()):
        with cols[i]:
            color = "#e93030" if data['chg_pct'] > 0 else ("#07936f" if data['chg_pct'] < 0 else "#667085")
            arrow = "↑" if data['chg_pct'] > 0 else ("↓" if data['chg_pct'] < 0 else "→")
            with st.container(border=True):
                st.markdown(f"""
                <div style="background:#ffffff;border-radius:6px;padding:4px 2px 0;">
                    <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;">
                        <div>
                            <span style="color:#667085;font-size:12px;">{name}</span><br>
                            <span style="color:#1f2633;font-size:22px;font-weight:800;">{data['price']:.2f}</span>
                        </div>
                        <span style="color:{color};font-size:15px;font-weight:bold;margin-top:18px;">{arrow} {data['chg_pct']:+.2f}%</span>
                    </div>
                </div>
                """, unsafe_allow_html=True)
                render_mini_kline_chart(index_mini_data.get(name), name, height=96)
else:
    st.caption("市场指数暂不可用")

st.divider()

# ============================================================
# 选股区域
# ============================================================
fav_codes = load_favorites()

select_tab, trend_tab, compare_tab = st.tabs(["行情分析", "🚀 趋势推荐", "多股对比"])

with select_tab:
    card_codes = list(dict.fromkeys(fav_codes + [cd for cd, _ in [
        ("600519", "贵州茅台"), ("000858", "五粮液"), ("300750", "宁德时代"),
        ("002594", "比亚迪"), ("601318", "中国平安"), ("000333", "美的集团"),
        ("600036", "招商银行"), ("300059", "东方财富"), ("601899", "紫金矿业"),
        ("000001", "平安银行"),
    ]]))
    card_mini_data = get_mini_kline_data(card_codes) if card_codes else {}

    if fav_codes:
        st.markdown("### ⭐ 自选股")
        fav_cols = st.columns(min(6, max(1, len(fav_codes))))
        for i, fav_code in enumerate(fav_codes):
            fav_rt = get_rt(fav_code)
            fav_color = "#e93030" if fav_rt and fav_rt['chg_pct'] > 0 else ("#07936f" if fav_rt and fav_rt['chg_pct'] < 0 else "#667085")
            fav_price = f"{fav_rt['price']:.2f}" if fav_rt else "--"
            fav_chg = f"{fav_rt['chg_pct']:+.2f}%" if fav_rt else "--"
            fav_rt_date = _parse_rt_date(fav_rt) if fav_rt else ""
            today_str = datetime.now().strftime("%Y-%m-%d")
            fav_fresh_cls = "realtime" if fav_rt_date == today_str else "history"
            fav_fresh_text = "今日实时" if fav_rt_date == today_str else "历史行情"
            with fav_cols[i % len(fav_cols)]:
                with st.container(border=True):
                    st.markdown(f"""
                    <div style="background:#ffffff;border-radius:6px;padding:4px 2px 0;">
                        <div style="display:flex;justify-content:space-between;gap:8px;align-items:flex-start;">
                            <div>
                                <div style="color:#1f2633;font-size:14px;font-weight:800;">{STOCK_NAMES.get(fav_code, fav_code)}</div>
                                <div style="color:#667085;font-size:12px;">{fav_code}</div>
                            </div>
                            <span class="fresh-badge {fav_fresh_cls}">{fav_fresh_text}</span>
                        </div>
                        <div style="display:flex;justify-content:space-between;align-items:end;margin-top:8px;">
                            <span style="color:#1f2633;font-size:20px;font-weight:800;">{fav_price}</span>
                            <span style="color:{fav_color};font-size:14px;font-weight:700;">{fav_chg}</span>
                        </div>
                    </div>
                    """, unsafe_allow_html=True)
                    render_mini_kline_chart(card_mini_data.get(fav_code), stock_label(fav_code), height=96)
                c_open, c_del = st.columns(2)
                with c_open:
                    if st.button("查看", key=f"fav_open_{fav_code}", width='stretch'):
                        st.session_state.target_code = fav_code
                        st.session_state.active_tab = "综合概览"
                        st.rerun()
                with c_del:
                    if st.button("移除", key=f"fav_del_{fav_code}", width='stretch'):
                        remove_favorite(fav_code)
                        st.rerun()

    st.markdown("### 🔥 热门股票")

    # ---- 首页小K线数据缓存 ----
    popular = [
        ("600519", "贵州茅台"), ("000858", "五粮液"), ("300750", "宁德时代"),
        ("002594", "比亚迪"), ("601318", "中国平安"), ("000333", "美的集团"),
        ("600036", "招商银行"), ("300059", "东方财富"), ("601899", "紫金矿业"),
        ("000001", "平安银行"),
    ]
    pop_codes = [cd for cd, _ in popular]
    mini_data = {cd: card_mini_data.get(cd) for cd in pop_codes}

    # 按钮行
    cols = st.columns(10)
    for i, (cd, nm) in enumerate(popular):
        with cols[i]:
            if st.button(f"**{nm}**\n\n{cd}", key=f"pop_{cd}", width='stretch'):
                st.session_state.target_code = cd
                st.session_state.date_range = "近6个月"
                st.session_state.active_tab = "综合概览"
                st.rerun()

    # 首页小K线缩略图
    mini_cols = st.columns(10)
    for i, (cd, nm) in enumerate(popular):
        with mini_cols[i]:
            if mini_data.get(cd) is not None:
                mdf = mini_data[cd]
                chg_30 = ((mdf['close'].iloc[-1] - mdf['close'].iloc[0]) / mdf['close'].iloc[0] * 100) if mdf['close'].iloc[0] > 0 else 0
                render_mini_kline_chart(mdf, nm, height=100)
                st.caption(f"{mdf['close'].iloc[-1]:.2f} | 近1月 {chg_30:+.1f}%")
            else:
                st.caption("—")

    st.markdown("### 🔍 或输入代码")
    with st.form("stock_search_form", clear_on_submit=False):
        c1, c2, c3, c4 = st.columns([2, 1, 1, 1])
        with c1:
            mc = st.text_input("6位股票代码", placeholder="例如：000001 / 600519", max_chars=6, key="ci", label_visibility="collapsed")
        with c2:
            selected_range = st.selectbox(
                "时间范围",
                ["近1个月", "近3个月", "近6个月", "近1年"],
                index=["近1个月", "近3个月", "近6个月", "近1年"].index(st.session_state.date_range),
                key="date_range_select"
            )
        with c3:
            analyze_submitted = st.form_submit_button("🚀 开始分析", type="primary", width='stretch')
        with c4:
            fav_submitted = st.form_submit_button("⭐ 加入自选", width='stretch')

        code_from_input = normalize_code(mc)
        if analyze_submitted:
            if code_from_input:
                st.session_state.target_code = code_from_input
                st.session_state.date_range = selected_range
                st.session_state.active_tab = "综合概览"
                st.rerun()
            else:
                st.session_state.se = "请输入有效的6位股票代码"
        if fav_submitted:
            if code_from_input:
                add_favorite(code_from_input)
                st.success(f"已加入自选：{stock_label(code_from_input)}")
            else:
                st.session_state.se = "请输入有效的6位股票代码"

    preview_code = normalize_code(st.session_state.get("ci", ""))
    if preview_code:
        preview_rt = get_rt(preview_code)
        preview_data = get_mini_kline_data((preview_code,)).get(preview_code)
        preview_color = "#e93030" if preview_rt and preview_rt['chg_pct'] > 0 else ("#07936f" if preview_rt and preview_rt['chg_pct'] < 0 else "#667085")
        preview_price = f"{preview_rt['price']:.2f}" if preview_rt else "--"
        preview_chg = f"{preview_rt['chg_pct']:+.2f}%" if preview_rt else "--"
        st.markdown("#### 搜索预览")
        with st.container(border=True):
            st.markdown(f"""
            <div style="background:#ffffff;border-radius:6px;padding:4px 2px 0;">
                <div style="display:flex;justify-content:space-between;gap:12px;align-items:flex-start;">
                    <div>
                        <div style="color:#1f2633;font-size:16px;font-weight:800;">{stock_label(preview_code)}</div>
                        <div style="color:#667085;font-size:12px;">近30日K线 · 输入后可直接查看走势</div>
                    </div>
                    <div style="text-align:right;">
                        <div style="color:#1f2633;font-size:22px;font-weight:800;">{preview_price}</div>
                        <div style="color:{preview_color};font-size:14px;font-weight:800;">{preview_chg}</div>
                    </div>
                </div>
            </div>
            """, unsafe_allow_html=True)
            render_mini_kline_chart(preview_data, stock_label(preview_code), height=130)

with trend_tab:
    st.subheader("🚀 全A股趋势扫描")
    st.caption("从全市场5000+只A股中，智能筛选上涨趋势最强的股票。先用实时行情初筛，再对候选股做多维度技术分析。")

    col_scan1, col_scan2, col_scan3 = st.columns([2, 1, 1])
    with col_scan1:
        scan_mode = st.radio(
            "扫描范围",
            ["全市场扫描 (5000+只)", "自选+热门池 (约30只)"],
            horizontal=True,
            key="scan_mode"
        )
    with col_scan2:
        min_score = st.slider("最低趋势分", 40, 80, 55, 5, key="min_trend_score")
    with col_scan3:
        st.markdown("<br>", unsafe_allow_html=True)
        run_scan = st.button("🔍 开始扫描", type="primary", width="stretch", key="btn_full_scan")

    if run_scan:
        if scan_mode.startswith("全市场"):
            with st.spinner("正在获取全A股实时行情预筛..."):
                trend_df, scan_msg = scan_all_market_trending(min_score=min_score, top_n=30)
        else:
            default_pool = list(dict.fromkeys(list(STOCK_NAMES.keys()) + fav_codes))
            scan_start = (datetime.now() - timedelta(days=120)).strftime("%Y-%m-%d")
            scan_end = datetime.now().strftime("%Y-%m-%d")
            with st.spinner(f"正在扫描 {len(default_pool)} 只股票..."):
                trend_df = cached_scan_uptrend_candidates(tuple(default_pool), scan_start, scan_end, min_score)
            scan_msg = f"扫描了 {len(default_pool)} 只内置股票"

        if trend_df is None or (hasattr(trend_df, 'empty') and trend_df.empty):
            st.warning(f"未发现满足趋势分 ≥ {min_score} 的股票。{scan_msg if scan_msg else ''}")
            st.caption("筛选标准：均线多头/MACD偏多/RSI适中/量能配合/无顶背离。可降低最低趋势分重试。")
        else:
            m1, m2, m3 = st.columns(3)
            m1.metric("符合条件", f"{len(trend_df)}只")
            m2.metric("最高趋势分", f"{int(trend_df['趋势分'].max())}分")
            m3.metric("Top3平均分", f"{trend_df['趋势分'].head(3).mean():.0f}分")

            st.dataframe(
                trend_df[['代码', '名称', '趋势分', '最新价', '今日涨跌幅', '20日涨幅', 'MA20斜率', '量比', '上涨依据', '风险提示']],
                width='stretch',
                height=480,
                hide_index=True
            )

            st.markdown("#### 一键查看推荐股")
            top_cols = st.columns(min(5, len(trend_df)))
            for i, (_, row) in enumerate(trend_df.head(5).iterrows()):
                with top_cols[i]:
                    label = f"{row['名称'] or row['代码']}\n\n{int(row['趋势分'])}分 · {row['代码']}"
                    if st.button(label, key=f"trend_open_{row['代码']}", width='stretch'):
                        st.session_state.target_code = row['代码']
                        st.session_state.date_range = "近6个月"
                        st.session_state.kline_period = "日K"
                        st.rerun()

            st.info("以上为AI技术指标筛选结果，不构成投资建议。扫描结果缓存30分钟，期间无需重复扫描。")
    else:
        st.info("👆 点击「开始扫描」按钮，系统将对全A股进行趋势筛选。全市场扫描约需2-4分钟。")

st.divider()

# ============================================================
# 主分析区域
# ============================================================
target = st.session_state.get('target_code')

# 返回选股按钮
if target is not None:
    name_show = STOCK_NAMES.get(target, "")
    col_back, col_empty = st.columns([2, 6])
    with col_back:
        if st.button("⬅ 返回选股", key="btn_back"):
            st.session_state.target_code = None
            st.rerun()

if target is None:
    st.info("👆 点击上方热门股票，或输入代码后点击「开始分析」即可查看分析报告")
else:
    code = target
    dr = st.session_state.date_range

    days = {"近1个月": 30, "近3个月": 90, "近6个月": 180, "近1年": 365}
    sd = (datetime.now() - timedelta(days=days[dr])).strftime("%Y-%m-%d")
    ed = datetime.now().strftime("%Y-%m-%d")

    name = STOCK_NAMES.get(code, "")

    # ---- 实时行情 ----
    rt = get_rt(code)

    # ---- 加载历史数据 ----
    with st.spinner("正在获取数据..."):
        df = get_history(code, sd, ed)
        if df is None or len(df) == 0:
            st.error("未获取到历史数据，请稍后重试")
            st.stop()

    df, rt_bar_merged, rt_bar_date = merge_realtime_bar(df, rt)
    df = calc_all(df)
    lt = df.iloc[-1]
    ft = df.iloc[0]
    pchg = (lt['close'] - ft['close']) / ft['close'] * 100

    # AI评分
    ai_score, score_detail = calc_ai_score(lt, df)

    # 信号统计
    buy_ma = df[df['ma_signal'] == 1]
    sell_ma = df[df['ma_signal'] == -1]
    buy_macd = df[df['macd_signal'] == 1]
    sell_macd = df[df['macd_signal'] == -1]
    buy_kdj = df[df['kdj_signal'] == 1]
    sell_kdj = df[df['kdj_signal'] == -1]
    buy_boll = df[df['boll_signal'] == 1]
    sell_boll = df[df['boll_signal'] == -1]
    bottom_div = df[df['bottom_divergence'] == 1]
    top_div = df[df['top_divergence'] == -1]

    recent_5 = df.tail(5)
    buy_5 = int(((recent_5['ma_signal'] == 1).sum() + (recent_5['macd_signal'] == 1).sum() +
                 (recent_5['kdj_signal'] == 1).sum() + (recent_5['boll_signal'] == 1).sum() +
                 (recent_5['bottom_divergence'] == 1).sum()))
    sell_5 = int(((recent_5['ma_signal'] == -1).sum() + (recent_5['macd_signal'] == -1).sum() +
                  (recent_5['kdj_signal'] == -1).sum() + (recent_5['boll_signal'] == -1).sum() +
                  (recent_5['top_divergence'] == -1).sum()))

    total_buy = len(buy_ma) + len(buy_macd) + len(buy_kdj) + len(buy_boll) + len(bottom_div)
    total_sell = len(sell_ma) + len(sell_macd) + len(sell_kdj) + len(sell_boll) + len(top_div)

    zone_data, resistance_levels, support_levels = price_zone_analysis(df, rt)
    score_level, score_level_color = get_score_level(ai_score)
    first_resist = f"{resistance_levels[0][1]:.2f}" if resistance_levels else "--"
    first_support = f"{support_levels[0][1]:.2f}" if support_levels else "--"

    realtime_note = " · 实时行情" if rt_bar_merged else ""
    st.caption(f"数据范围：{df['date'].iloc[0]} ~ {df['date'].iloc[-1]} · {len(df)}个交易日{realtime_note}")

    # ---- 股票标题 + 价格 ----
    title_col, fav_col = st.columns([5, 1])
    with title_col:
        price_color = "#e93030" if rt and rt['chg_pct'] > 0 else ("#07936f" if rt and rt['chg_pct'] < 0 else "#667085")
        chg_sign = "+" if rt and rt['chg_pct'] > 0 else ""
        price_str = f"{rt['price']:.2f}" if rt else f"{lt['close']:.2f}"
        chg_str = f"{chg_sign}{rt['chg_pct']:.2f}%" if rt else f"{pchg:+.2f}%"
        st.markdown(f"## 📊 {code} {name}  <span style='font-size:28px;color:{price_color};'>{price_str}</span>  <span style='font-size:20px;color:{price_color};'>{chg_str}</span>", unsafe_allow_html=True)
    with fav_col:
        if code in load_favorites():
            if st.button("⭐ 已自选", width='stretch', key=f"remove_current_{code}"):
                remove_favorite(code)
                st.rerun()
        else:
            if st.button("☆ 加自选", width='stretch', key=f"add_current_{code}"):
                add_favorite(code)
                st.rerun()

    # ---- 简洁概览条 ----
    level_text = "强势" if ai_score >= 75 else ("偏强" if ai_score >= 55 else ("中性" if ai_score >= 40 else ("偏弱" if ai_score >= 25 else "弱势")))
    st.markdown(f"""
    <div style="background:#ffffff;border-radius:6px;padding:14px 20px;margin:10px 0;border:1px solid #d9e0ea;display:flex;gap:30px;flex-wrap:wrap;align-items:center;">
        <div><span style="color:#667085;font-size:12px;">AI综合评分</span><br><span style="color:{score_level_color};font-size:22px;font-weight:800;">{ai_score}分 · {level_text}</span></div>
        <div><span style="color:#667085;font-size:12px;">区间涨跌</span><br><span style="color:{'#e93030' if pchg >= 0 else '#07936f'};font-size:18px;font-weight:700;">{pchg:+.2f}%</span></div>
        <div><span style="color:#667085;font-size:12px;">下方支撑</span><br><span style="color:#07936f;font-size:18px;font-weight:700;">{first_support}</span></div>
        <div><span style="color:#667085;font-size:12px;">上方压力</span><br><span style="color:#e93030;font-size:18px;font-weight:700;">{first_resist}</span></div>
        <div><span style="color:#667085;font-size:12px;">5日信号</span><br><span style="color:#1f2633;font-size:18px;font-weight:700;">{buy_5}买 / {sell_5}卖</span></div>
    </div>
    """, unsafe_allow_html=True)

    # ============================================================
    # 3个主标签页
    # ============================================================
    tabs = st.tabs(["📈 走势图表", "📊 综合分析", "📋 信号记录"])

    # ============================================================
    # Tab 1: 走势图表
    # ============================================================
    with tabs[0]:
        period_options = ['分时走势', '1分钟', '5分钟', '15分钟', '30分钟', '60分钟', '120分钟', '日K', '周K', '月K']
        selected_period = st.radio(
            "选择周期",
            period_options,
            index=period_options.index(st.session_state.kline_period) if st.session_state.kline_period in period_options else 1,
            horizontal=True,
            key="period_selector"
        )
        st.session_state.kline_period = selected_period

        # ---- 分时图 ----
        if selected_period == '分时走势':
            st.caption("当日盘中每分钟价格走势 · 白线=价格 · 黄线=均线 · 蓝虚线=昨收 · 绿/红标记=盘中买卖信号")
            df_raw = get_minute_kline(code, period='m1', count=240)
            if df_raw is not None and len(df_raw) > 0:
                today_str = datetime.now().strftime('%Y%m%d')
                df_today = df_raw[df_raw['date'] == today_str].copy()
                if len(df_today) < 2:
                    latest_date = df_raw['date'].max()
                    df_today = df_raw[df_raw['date'] == latest_date].copy()

                df_today['ma'] = df_today['close'].rolling(10).mean()
                df_today['ma5'] = df_today['close'].rolling(5).mean()
                pre_close = rt['pre_close'] if rt else df_today['close'].iloc[0]

                # ---- 盘中信号检测 ----
                ts_signals = []
                for i in range(2, len(df_today)):
                    c = df_today['close'].iloc[i]
                    c_prev = df_today['close'].iloc[i-1]
                    vol_cur = df_today['vol'].iloc[i]
                    avg_vol = df_today['vol'].iloc[max(0,i-20):i].mean() if i > 0 else vol_cur

                    # 1) 价格上穿均线 = 盘中转强
                    if pd.notna(df_today['ma'].iloc[i]) and pd.notna(df_today['ma'].iloc[i-1]):
                        if df_today['close'].iloc[i-1] <= df_today['ma'].iloc[i-1] and c > df_today['ma'].iloc[i]:
                            ts_signals.append({
                                'time': df_today['time_label'].iloc[i],
                                'price': c,
                                'type': 'buy', 'reason': '价格上穿10分钟均线',
                                'detail': f'价格在{df_today["time_label"].iloc[i]}站上均线，说明盘中开始转强，短线可以关注'
                            })
                    # 2) 价格下穿均线 = 盘中转弱
                    if pd.notna(df_today['ma'].iloc[i]) and pd.notna(df_today['ma'].iloc[i-1]):
                        if df_today['close'].iloc[i-1] >= df_today['ma'].iloc[i-1] and c < df_today['ma'].iloc[i]:
                            ts_signals.append({
                                'time': df_today['time_label'].iloc[i],
                                'price': c,
                                'type': 'sell', 'reason': '价格跌破10分钟均线',
                                'detail': f'价格在{df_today["time_label"].iloc[i]}跌破均线，说明盘中转弱，短线注意风险'
                            })
                    # 3) 放量突破昨收（从下方突破）
                    if c > pre_close and c_prev <= pre_close and vol_cur > avg_vol * 1.3:
                        ts_signals.append({
                            'time': df_today['time_label'].iloc[i],
                            'price': c,
                            'type': 'buy', 'reason': '放量突破昨收价',
                            'detail': f'在{df_today["time_label"].iloc[i]}放量突破昨日收盘价{pre_close:.2f}，量能配合的突破信号，可能打开上涨空间'
                        })
                    # 4) 放量跌破昨收
                    if c < pre_close and c_prev >= pre_close and vol_cur > avg_vol * 1.3:
                        ts_signals.append({
                            'time': df_today['time_label'].iloc[i],
                            'price': c,
                            'type': 'sell', 'reason': '放量跌破昨收价',
                            'detail': f'在{df_today["time_label"].iloc[i]}放量跌破昨日收盘价{pre_close:.2f}，量能配合的破位信号，可能继续下探'
                        })

                # 取最近6个信号去重
                ts_buy = [s for s in ts_signals if s['type'] == 'buy']
                ts_sell = [s for s in ts_signals if s['type'] == 'sell']
                ts_buy_df = pd.DataFrame(ts_buy).tail(6) if ts_buy else pd.DataFrame()
                ts_sell_df = pd.DataFrame(ts_sell).tail(6) if ts_sell else pd.DataFrame()

                chg_pct_ts = ((df_today['close'].iloc[-1] - pre_close) / pre_close * 100) if pre_close > 0 else 0
                chg_color_ts = '#EF5350' if chg_pct_ts > 0 else '#26A69A'

                fig_ts = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.7, 0.3], vertical_spacing=0.03)
                fig_ts.add_trace(go.Scatter(x=df_today['time_label'], y=df_today['close'], mode='lines', name='价格', line=dict(color='white', width=1.5), fill='tozeroy', fillcolor='rgba(255,255,255,0.04)'), row=1, col=1)
                fig_ts.add_trace(go.Scatter(x=df_today['time_label'], y=df_today['ma'], mode='lines', name='10分钟均线', line=dict(color='#FFA726', width=1.2)), row=1, col=1)
                fig_ts.add_hline(y=pre_close, line_color='#42A5F5', line_dash='dot', line_width=1, annotation_text=f'昨收 {pre_close:.2f}', annotation_position='bottom right', row=1, col=1)

                # 盘中信号标记
                if not ts_buy_df.empty:
                    fig_ts.add_trace(go.Scatter(x=ts_buy_df['time'], y=ts_buy_df['price'] * 0.997,
                        mode='markers', name='盘中买点', marker=dict(symbol='triangle-up', size=12, color='#00E676', line=dict(width=1, color='#ffffff')),
                        hovertemplate='<b>🟢 盘中买点</b><br>%{x}<br>%{text}<extra></extra>',
                        text=ts_buy_df['reason'].tolist()), row=1, col=1)
                if not ts_sell_df.empty:
                    fig_ts.add_trace(go.Scatter(x=ts_sell_df['time'], y=ts_sell_df['price'] * 1.003,
                        mode='markers', name='盘中卖点', marker=dict(symbol='triangle-down', size=12, color='#FF5252', line=dict(width=1, color='#ffffff')),
                        hovertemplate='<b>🔴 盘中卖点</b><br>%{x}<br>%{text}<extra></extra>',
                        text=ts_sell_df['reason'].tolist()), row=1, col=1)

                vol_colors = ['#EF5350' if i > 0 and df_today['close'].iloc[i] >= df_today['close'].iloc[i-1] else '#26A69A' for i in range(len(df_today))]
                fig_ts.add_trace(go.Bar(x=df_today['time_label'], y=df_today['vol'], name='成交量', marker_color=vol_colors, opacity=0.7), row=2, col=1)

                today_high = df_today['high'].max()
                today_low = df_today['low'].min()
                fig_ts.update_layout(template='plotly_dark', height=500, hovermode='x unified',
                    title=f'{code} {name} · 分时走势 · 涨幅 {chg_pct_ts:+.2f}% · 今日最高{today_high:.2f} 最低{today_low:.2f}', title_font_color=chg_color_ts,
                    legend=dict(orientation='h', yanchor='bottom', y=1.02), xaxis_rangeslider_visible=False)
                fig_ts.update_yaxes(title_text='价格(元)', row=1, col=1)
                fig_ts.update_yaxes(title_text='成交量', row=2, col=1)
                st.plotly_chart(fig_ts, use_container_width=True)

                # ---- 盘中信号解读 ----
                if ts_signals:
                    st.markdown("---")
                    st.subheader("🔍 盘中信号解读")
                    latest_sig = ts_signals[-1]
                    latest_color = '#00B050' if latest_sig['type'] == 'buy' else '#E93030'
                    latest_icon = '🟢' if latest_sig['type'] == 'buy' else '🔴'
                    st.markdown(f"""
                    <div style="padding:12px 16px;border-left:4px solid {latest_color};background:#f9fafb;border-radius:6px;margin:8px 0;">
                        <strong>{latest_icon} 最新信号：{latest_sig['reason']}</strong><br>
                        <span style="color:#667085;font-size:13px;">{latest_sig['detail']}</span>
                    </div>
                    """, unsafe_allow_html=True)

                    sig_table_data = []
                    for s in ts_signals[-8:]:
                        sig_table_data.append({
                            '时间': s['time'],
                            '方向': '🟢 买点' if s['type'] == 'buy' else '🔴 卖点',
                            '价格': f"{s['price']:.2f}",
                            '信号': s['reason'],
                            '解读': s['detail'],
                        })
                    with st.expander(f"📋 查看全部盘中信号（共{len(ts_signals)}个）", expanded=len(ts_signals) <= 4):
                        st.dataframe(pd.DataFrame(sig_table_data[::-1]), width='stretch', height=min(350, len(sig_table_data)*70+40), hide_index=True,
                            column_config={'解读': st.column_config.TextColumn('详细解读（为什么是信号？）', width='large')})
                else:
                    st.caption("今日盘中暂未出现明显的买卖信号。价格在均线附近窄幅波动。")

                # 今日强弱评估
                if len(df_today) > 10:
                    above_ma_pct = (df_today['close'].iloc[-10:] > df_today['ma'].iloc[-10:]).mean() * 100
                    vol_trend = "放量" if df_today['vol'].iloc[-10:].mean() > df_today['vol'].mean() else "缩量"
                    strength = "强势" if above_ma_pct > 60 else ("弱势" if above_ma_pct < 40 else "震荡")
                    st.caption(f"盘中强度评估：近10分钟 **{strength}**（{above_ma_pct:.0f}%时间在均线上方）| 成交量：{vol_trend} | 今日振幅：{((today_high-today_low)/pre_close*100):.2f}%")

                with st.expander("📖 分时图怎么看？"):
                    st.markdown("""
                    - **白线** = 每分钟实时成交价格
                    - **黄线** = 10分钟均线（反映均价走势）
                    - **蓝虚线** = 昨日收盘价（参考基准）
                    - **红柱** = 当前分钟涨了 | **绿柱** = 当前分钟跌了
                    - **🟢 绿三角** = 盘中买入信号（价格上穿均线/放量突破昨收等）
                    - **🔴 红三角** = 盘中卖出信号（价格跌破均线/放量破位等）
                    - 白线在黄线上方 = 偏强势 | 白线在黄线下方 = 偏弱势
                    - ⚠️ 盘中信号基于1分钟数据，噪音较大，建议结合日K趋势综合判断
                    """)
            else:
                st.info("分时数据暂不可用（可能非交易时段）")

        # ---- K线图（分钟/日K/周K/月K）----
        else:
            freq_map = {'1分钟': '1', '5分钟': '5', '15分钟': '15', '30分钟': '30', '60分钟': '60', '120分钟': '120', '日K': 'd', '周K': 'w', '月K': 'm'}
            freq = freq_map.get(selected_period, 'd')
            is_intraday_kline = freq in ['1', '5', '15', '30', '60', '120']

            if freq == 'd':
                df_use = df
                _buy_ma = buy_ma
                _sell_ma = sell_ma
                _buy_macd = buy_macd
                _sell_macd = sell_macd
                _buy_kdj = buy_kdj
                _sell_kdj = sell_kdj
                _buy_boll = buy_boll
                _sell_boll = sell_boll
                _bottom_div = bottom_div
                _top_div = top_div
                _is_day_k = True
            else:
                df_period = get_history(code, sd, ed, frequency=freq)
                if df_period is not None and len(df_period) > 0:
                    df_use = calc_all(df_period)
                else:
                    df_use = df
                _buy_ma = df_use[df_use['ma_signal'] == 1]
                _sell_ma = df_use[df_use['ma_signal'] == -1]
                _buy_macd = df_use[df_use['macd_signal'] == 1]
                _sell_macd = df_use[df_use['macd_signal'] == -1]
                _buy_kdj = df_use[df_use['kdj_signal'] == 1]
                _sell_kdj = df_use[df_use['kdj_signal'] == -1]
                _buy_boll = df_use[df_use['boll_signal'] == 1]
                _sell_boll = df_use[df_use['boll_signal'] == -1]
                _bottom_div = pd.DataFrame()
                _top_div = pd.DataFrame()
                _is_day_k = False

            if df_use is None or len(df_use) == 0:
                st.info(f"{selected_period} 数据暂不可用，请稍后重试")
                st.stop()

            max_points_map = {'1': 120, '5': 140, '15': 150, '30': 120, '60': 100, '120': 80}
            df_plot = df_use.tail(max_points_map.get(freq, len(df_use))).copy()
            if is_intraday_kline:
                raw_x = df_plot['date'].astype(str)
                parsed_x = pd.to_datetime(raw_x, format='%Y%m%d%H%M', errors='coerce')
                df_plot['x_label'] = np.where(parsed_x.notna(), parsed_x.dt.strftime('%m-%d %H:%M'), raw_x)
                visible_dates = set(df_plot['date'].astype(str))
                if len(_buy_ma) > 0:
                    _buy_ma = _buy_ma[_buy_ma['date'].astype(str).isin(visible_dates)].copy()
                    parsed_buy = pd.to_datetime(_buy_ma['date'].astype(str), format='%Y%m%d%H%M', errors='coerce')
                    _buy_ma['x_label'] = np.where(parsed_buy.notna(), parsed_buy.dt.strftime('%m-%d %H:%M'), _buy_ma['date'].astype(str))
                if len(_sell_ma) > 0:
                    _sell_ma = _sell_ma[_sell_ma['date'].astype(str).isin(visible_dates)].copy()
                    parsed_sell = pd.to_datetime(_sell_ma['date'].astype(str), format='%Y%m%d%H%M', errors='coerce')
                    _sell_ma['x_label'] = np.where(parsed_sell.notna(), parsed_sell.dt.strftime('%m-%d %H:%M'), _sell_ma['date'].astype(str))
                # 为MACD/KDJ/BOLL信号过滤可见范围
                _buy_macd_v = _buy_macd[_buy_macd['date'].astype(str).isin(visible_dates)].copy() if len(_buy_macd) > 0 else _buy_macd
                _sell_macd_v = _sell_macd[_sell_macd['date'].astype(str).isin(visible_dates)].copy() if len(_sell_macd) > 0 else _sell_macd
                _buy_kdj_v = _buy_kdj[_buy_kdj['date'].astype(str).isin(visible_dates)].copy() if len(_buy_kdj) > 0 else _buy_kdj
                _sell_kdj_v = _sell_kdj[_sell_kdj['date'].astype(str).isin(visible_dates)].copy() if len(_sell_kdj) > 0 else _sell_kdj

                recent_signal_rows = []
                # MA信号
                for _, sig_row in _buy_ma.tail(5).iterrows():
                    recent_signal_rows.append({
                        '时间': sig_row.get('x_label', sig_row['date']),
                        '方向': '🟢 买点', '类型': '均线金叉',
                        '价格': round(float(sig_row['close']), 2),
                        '说明': '短期均线(MA5)上穿中期均线(MA20)，说明短线趋势开始转强，通常被视为买入观察信号',
                    })
                for _, sig_row in _sell_ma.tail(5).iterrows():
                    recent_signal_rows.append({
                        '时间': sig_row.get('x_label', sig_row['date']),
                        '方向': '🔴 卖点', '类型': '均线死叉',
                        '价格': round(float(sig_row['close']), 2),
                        '说明': '短期均线(MA5)下穿中期均线(MA20)，说明短线趋势转弱，通常被视为卖出或避险信号',
                    })
                # MACD信号
                for _, sig_row in _buy_macd.tail(5).iterrows():
                    recent_signal_rows.append({
                        '时间': sig_row.get('x_label', sig_row['date']),
                        '方向': '🟢 买点', '类型': 'MACD金叉',
                        '价格': round(float(sig_row['close']), 2),
                        '说明': '快线(DIF)上穿慢线(DEA)，上涨动能增强，是常见的动能转多信号',
                    })
                for _, sig_row in _sell_macd.tail(5).iterrows():
                    recent_signal_rows.append({
                        '时间': sig_row.get('x_label', sig_row['date']),
                        '方向': '🔴 卖点', '类型': 'MACD死叉',
                        '价格': round(float(sig_row['close']), 2),
                        '说明': '快线(DIF)下穿慢线(DEA)，上涨动能减弱或空头增强，需防范趋势走弱',
                    })
                # KDJ信号
                for _, sig_row in _buy_kdj.tail(3).iterrows():
                    recent_signal_rows.append({
                        '时间': sig_row.get('x_label', sig_row['date']),
                        '方向': '🟢 买点', '类型': 'KDJ金叉',
                        '价格': round(float(sig_row['close']), 2),
                        '说明': 'K线上穿D线，短线超卖后反弹，是常见的短线抄底信号（但分钟级别噪音大，需谨慎）',
                    })
                for _, sig_row in _sell_kdj.tail(3).iterrows():
                    recent_signal_rows.append({
                        '时间': sig_row.get('x_label', sig_row['date']),
                        '方向': '🔴 卖点', '类型': 'KDJ死叉',
                        '价格': round(float(sig_row['close']), 2),
                        '说明': 'K线下穿D线，短线超买后回调，是常见的短线见顶信号',
                    })
                # BOLL信号
                for _, sig_row in _buy_boll.tail(3).iterrows():
                    recent_signal_rows.append({
                        '时间': sig_row.get('x_label', sig_row['date']),
                        '方向': '🟢 买点', '类型': '触及下轨',
                        '价格': round(float(sig_row['close']), 2),
                        '说明': '价格触及布林带下轨，通常代表超跌，可能获得支撑反弹（但需确认不破位）',
                    })
                for _, sig_row in _sell_boll.tail(3).iterrows():
                    recent_signal_rows.append({
                        '时间': sig_row.get('x_label', sig_row['date']),
                        '方向': '🔴 卖点', '类型': '触及上轨',
                        '价格': round(float(sig_row['close']), 2),
                        '说明': '价格触及布林带上轨，通常代表短期过热，可能面临回调压力',
                    })
                recent_signal_df = pd.DataFrame(recent_signal_rows)
                if not recent_signal_df.empty:
                    recent_signal_df = recent_signal_df.sort_values('时间').tail(12).reset_index(drop=True)
            else:
                df_plot['x_label'] = df_plot['date']
                recent_signal_df = pd.DataFrame()

            # ---- K线图 + 均线 + 信号 ----
            st.caption("🟢 绿色上三角 = 买入信号  |  🔴 红色下三角 = 卖出信号  |  悬停图表上的标记可查看详情")

            fig1 = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.7, 0.3], vertical_spacing=0.03)
            fig1.add_trace(go.Candlestick(x=df_plot['x_label'], open=df_plot['open'], high=df_plot['high'],
                                           low=df_plot['low'], close=df_plot['close'], name='K线',
                                           increasing_line_color='#EF5350', decreasing_line_color='#26A69A'), row=1, col=1)
            fig1.add_trace(go.Scatter(x=df_plot['x_label'], y=df_plot['ma5'], mode='lines', name='MA5(5周期均线)', line=dict(color='#42A5F5', width=1)), row=1, col=1)
            fig1.add_trace(go.Scatter(x=df_plot['x_label'], y=df_plot['ma20'], mode='lines', name='MA20(20周期均线)', line=dict(color='#FFA726', width=1.5)), row=1, col=1)
            fig1.add_trace(go.Scatter(x=df_plot['x_label'], y=df_plot['ma60'], mode='lines', name='MA60(60周期均线)', line=dict(color='#AB47BC', width=1)), row=1, col=1)

            if len(_buy_ma) > 0:
                fig1.add_trace(go.Scatter(x=_buy_ma['x_label'] if is_intraday_kline else _buy_ma['date'], y=_buy_ma['low'] * 0.98,
                    mode='markers' if is_intraday_kline else 'markers+text', name='买点: MA金叉',
                    marker=dict(symbol='triangle-up', size=12 if is_intraday_kline else 14, color='#00B050', line=dict(width=1, color='#ffffff')),
                    text=None if is_intraday_kline else ['买']*len(_buy_ma), textposition='bottom center', textfont=dict(color='#00B050', size=11),
                    hovertemplate='<b>🟢 均线金叉买点</b><br>%{x}<br>价格 %{y:.2f}<br>MA5上穿MA20，短线趋势转强<extra></extra>'), row=1, col=1)
            if len(_sell_ma) > 0:
                fig1.add_trace(go.Scatter(x=_sell_ma['x_label'] if is_intraday_kline else _sell_ma['date'], y=_sell_ma['high'] * 1.02,
                    mode='markers' if is_intraday_kline else 'markers+text', name='卖点: MA死叉',
                    marker=dict(symbol='triangle-down', size=12 if is_intraday_kline else 14, color='#E93030', line=dict(width=1, color='#ffffff')),
                    text=None if is_intraday_kline else ['卖']*len(_sell_ma), textposition='top center', textfont=dict(color='#E93030', size=11),
                    hovertemplate='<b>🔴 均线死叉卖点</b><br>%{x}<br>价格 %{y:.2f}<br>MA5下穿MA20，短线趋势转弱<extra></extra>'), row=1, col=1)

            # MACD信号标记
            if is_intraday_kline and len(_buy_macd_v) > 0:
                fig1.add_trace(go.Scatter(x=_buy_macd_v['date'], y=_buy_macd_v['low'] * 0.97,
                    mode='markers', name='买点: MACD金叉',
                    marker=dict(symbol='triangle-up', size=10, color='#66BB6A', line=dict(width=1, color='#ffffff')),
                    hovertemplate='<b>🟢 MACD金叉</b><br>%{x}<br>DIF上穿DEA，动能转多<extra></extra>'), row=1, col=1)
            if is_intraday_kline and len(_sell_macd_v) > 0:
                fig1.add_trace(go.Scatter(x=_sell_macd_v['date'], y=_sell_macd_v['high'] * 1.03,
                    mode='markers', name='卖点: MACD死叉',
                    marker=dict(symbol='triangle-down', size=10, color='#EF5350', line=dict(width=1, color='#ffffff')),
                    hovertemplate='<b>🔴 MACD死叉</b><br>%{x}<br>DIF下穿DEA，动能转弱<extra></extra>'), row=1, col=1)
            if is_intraday_kline and len(_buy_kdj_v) > 0:
                fig1.add_trace(go.Scatter(x=_buy_kdj_v['date'], y=_buy_kdj_v['low'] * 0.96,
                    mode='markers', name='买点: KDJ金叉',
                    marker=dict(symbol='diamond', size=8, color='#4FC3F7', line=dict(width=1, color='#ffffff')),
                    hovertemplate='<b>🟢 KDJ金叉</b><br>%{x}<br>K上穿D，短线反弹<extra></extra>'), row=1, col=1)
            if is_intraday_kline and len(_sell_kdj_v) > 0:
                fig1.add_trace(go.Scatter(x=_sell_kdj_v['date'], y=_sell_kdj_v['high'] * 1.04,
                    mode='markers', name='卖点: KDJ死叉',
                    marker=dict(symbol='diamond', size=8, color='#FF8A65', line=dict(width=1, color='#ffffff')),
                    hovertemplate='<b>🔴 KDJ死叉</b><br>%{x}<br>K下穿D，短线回调<extra></extra>'), row=1, col=1)

            # 背离标记
            if len(_bottom_div) > 0:
                fig1.add_trace(go.Scatter(x=_bottom_div['date'], y=_bottom_div['low'] * 0.965, mode='markers+text', name='底背离',
                    marker=dict(symbol='star', size=13, color='#00BCD4', line=dict(width=1, color='#ffffff')),
                    text=['底背']*len(_bottom_div), textposition='bottom center', textfont=dict(color='#00BCD4', size=10),
                    customdata=_bottom_div['divergence_note'],
                    hovertemplate='<b>%{{customdata}}</b><br>%{{x}}<extra></extra>'), row=1, col=1)
            if len(_top_div) > 0:
                fig1.add_trace(go.Scatter(x=_top_div['date'], y=_top_div['high'] * 1.035, mode='markers+text', name='顶背离',
                    marker=dict(symbol='star', size=13, color='#FFB300', line=dict(width=1, color='#ffffff')),
                    text=['顶背']*len(_top_div), textposition='top center', textfont=dict(color='#FFB300', size=10),
                    customdata=_top_div['divergence_note'],
                    hovertemplate='<b>%{{customdata}}</b><br>%{{x}}<extra></extra>'), row=1, col=1)

            vc = ['#EF5350' if df_plot.iloc[i]['close'] >= df_plot.iloc[i]['open'] else '#26A69A' for i in range(len(df_plot))]
            fig1.add_trace(go.Bar(x=df_plot['x_label'], y=df_plot['vol'], name='成交量', marker_color=vc), row=2, col=1)

            _lt_use = df_use.iloc[-1]
            if pd.notna(_lt_use['ma5']) and pd.notna(_lt_use['ma20']):
                if _lt_use['close'] > _lt_use['ma5'] > _lt_use['ma20']:
                    ma_status = "多头排列（偏强）"
                elif _lt_use['ma5'] > _lt_use['ma20']:
                    ma_status = "金叉状态（偏多）"
                else:
                    ma_status = "死叉状态（偏弱）"
            else:
                ma_status = "数据不足"

            chart_height = {'1': 430, '5': 430, '15': 420, '30': 420, '60': 420, '120': 420}.get(freq, 560)
            fig1.update_layout(template='plotly_white', height=chart_height, hovermode='x unified', xaxis_rangeslider_visible=False,
                                legend=dict(orientation='h', yanchor='bottom', y=1.02, xanchor='left', x=0))
            fig1.update_yaxes(title_text='价格(元)', row=1, col=1)
            fig1.update_yaxes(title_text='成交量', row=2, col=1)
            if is_intraday_kline:
                fig1.update_xaxes(type='category', nticks=8, tickangle=0)
            st.plotly_chart(fig1, use_container_width=True)

            # 简单状态说明
            st.markdown(f"**均线状态：{ma_status}** | 最新收盘 {_lt_use['close']:.2f} | MA5 {_lt_use['ma5']:.2f} | MA20 {_lt_use['ma20']:.2f}")

            # ---- 分钟K线买卖信号解读 ----
            if is_intraday_kline:
                trade_plan = analyze_kline_trade_plan(df_use, selected_period)
                st.markdown("---")
                st.subheader(f"🔍 {selected_period}买卖信号解读")

                # 买入/卖出条件统计
                buy_count = len(_buy_ma_v) + len(_buy_macd_v) + len(_buy_kdj_v)
                sell_count = len(_sell_ma_v) + len(_sell_macd_v) + len(_sell_kdj_v)

                c1, c2, c3 = st.columns(3)
                with c1:
                    st.metric("🟢 买入信号", f"{buy_count}个", delta="偏多" if buy_count > sell_count else None)
                with c2:
                    st.metric("🔴 卖出信号", f"{sell_count}个", delta="偏空" if sell_count > buy_count else None, delta_color="inverse")
                with c3:
                    net = buy_count - sell_count
                    st.metric("⚖️ 多空对比", f"{'净偏多' if net > 0 else '净偏空' if net < 0 else '多空平衡'}", delta=f"{net:+d}")

                # 交易计划卡片
                st.markdown(render_indicator_analysis(
                    f"{selected_period}综合判断", trade_plan['status'], trade_plan['tone'],
                    trade_plan['summary'], trade_plan['details']
                ), unsafe_allow_html=True)

                # 信号明细表
                if not recent_signal_df.empty:
                    with st.expander(f"📋 查看全部信号明细（共{len(recent_signal_df)}条）", expanded=len(recent_signal_df) <= 5):
                        st.dataframe(
                            recent_signal_df[['时间', '方向', '类型', '价格', '说明']],
                            width='stretch', height=min(400, len(recent_signal_df) * 65 + 40),
                            hide_index=True,
                            column_config={
                                '说明': st.column_config.TextColumn('信号说明（为什么是买/卖点？）', width='large'),
                            }
                        )
                else:
                    st.caption("当前可见区间内暂无明显的技术信号。")

            # 图表阅读指南
            with st.expander("📖 图表怎么看？"):
                if is_intraday_kline:
                    st.markdown(f"""
                    **{selected_period}K线图阅读指南**
                    - **红K线** = 这个{selected_period}涨了（收盘高于开盘）| **绿K线** = 跌了
                    - **蓝线(MA5)** = 5周期均线（短线趋势）| **橙线(MA20)** = 20周期均线（中线趋势）
                    - **🟢 绿色上三角** = MA金叉买点（短期均线上穿中期均线，趋势转好）
                    - **🔴 红色下三角** = MA死叉卖点（短期均线下穿中期均线，趋势转弱）
                    - **浅绿小三角** = MACD金叉（动能增强）| **浅红小三角** = MACD死叉（动能减弱）
                    - **蓝菱形** = KDJ金叉 | **橙菱形** = KDJ死叉
                    - 蓝线在橙线上方运行 = 短期走势偏强 | 蓝线在橙线下方 = 短期走势偏弱
                    - ⚠️ 分钟级别信号噪音较大，建议结合日K线趋势综合判断
                    """)
                else:
                    st.markdown("""
                    - **红K线** = 当天涨了（收盘高于开盘）| **绿K线** = 当天跌了
                    - **蓝线(MA5)** = 近5天平均价（短期趋势）| **橙线(MA20)** = 近20天平均价（中期趋势）
                    - **🟢 绿色「买」箭头** = MA5上穿MA20（金叉），短期趋势转好
                    - **🔴 红色「卖」箭头** = MA5下穿MA20（死叉），短期趋势转弱
                    - 蓝线在橙线上方运行 = 短期走势偏强 | 蓝线在橙线下方 = 短期走势偏弱
                    """)

            # ---- MACD 图 ----
            st.divider()
            st.subheader("📐 MACD 动能指标")
            st.caption("红柱 = 上涨动能 | 绿柱 = 下跌动能 | 蓝线上穿橙线 = 金叉")

            fig2 = go.Figure()
            mc2 = ['#EF5350' if v > 0 else '#26A69A' for v in df['macd']]
            fig2.add_trace(go.Bar(x=df['date'], y=df['macd'], name='MACD柱', marker_color=mc2))
            fig2.add_trace(go.Scatter(x=df['date'], y=df['dif'], mode='lines', name='DIF(快线)', line=dict(color='#42A5F5', width=1.5)))
            fig2.add_trace(go.Scatter(x=df['date'], y=df['dea'], mode='lines', name='DEA(慢线)', line=dict(color='#FFA726', width=1.5)))
            fig2.add_hline(y=0, line_color='#98a2b3', line_width=0.8)

            if len(buy_macd) > 0:
                buy_y = df.loc[df['macd_signal'] == 1, 'dif'].values
                fig2.add_trace(go.Scatter(x=buy_macd['date'], y=buy_y, mode='markers+text', name='MACD金叉',
                    marker=dict(symbol='triangle-up', size=13, color='#00E676', line=dict(width=1, color='#ffffff')),
                    text=['买']*len(buy_macd), textposition='bottom center', textfont=dict(color='#00E676', size=10)))
            if len(sell_macd) > 0:
                sell_y = df.loc[df['macd_signal'] == -1, 'dif'].values
                fig2.add_trace(go.Scatter(x=sell_macd['date'], y=sell_y, mode='markers+text', name='MACD死叉',
                    marker=dict(symbol='triangle-down', size=13, color='#FF5252', line=dict(width=1, color='#ffffff')),
                    text=['卖']*len(sell_macd), textposition='top center', textfont=dict(color='#FF5252', size=10)))

            fig2.update_layout(template='plotly_white', height=380, hovermode='x unified', legend=dict(orientation='h', yanchor='bottom', y=1.02))
            st.plotly_chart(fig2, use_container_width=True)

            macd_dir = "多头（偏强）" if pd.notna(lt['dif']) and lt['dif'] > lt['dea'] else "空头（偏弱）"
            st.caption(f"MACD状态：{macd_dir} | DIF={lt['dif']:.3f} | DEA={lt['dea']:.3f} | 柱={lt['macd']:.3f}")

            # ---- RSI/KDJ 和 BOLL 放在折叠区 ----
            with st.expander("📏 查看更多指标（RSI / KDJ / 布林带）"):
                st.markdown("**RSI + KDJ — 超买超卖**")
                fig3 = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.5, 0.5], vertical_spacing=0.08)
                fig3.add_trace(go.Scatter(x=df['date'], y=df['rsi'], mode='lines', name='RSI', line=dict(color='#AB47BC', width=2)), row=1, col=1)
                fig3.add_hline(y=70, line_color='#EF5350', line_dash='dash', line_width=1, annotation_text='超买线 70', annotation_position='top right', row=1, col=1)
                fig3.add_hline(y=30, line_color='#26A69A', line_dash='dash', line_width=1, annotation_text='超卖线 30', annotation_position='bottom right', row=1, col=1)
                fig3.add_hline(y=50, line_color='#98a2b3', line_width=0.5, row=1, col=1)

                fig3.add_trace(go.Scatter(x=df['date'], y=df['k'], mode='lines', name='K值', line=dict(color='#42A5F5', width=1.5)), row=2, col=1)
                fig3.add_trace(go.Scatter(x=df['date'], y=df['d'], mode='lines', name='D值', line=dict(color='#FFA726', width=1.5)), row=2, col=1)
                fig3.add_trace(go.Scatter(x=df['date'], y=df['j'], mode='lines', name='J值', line=dict(color='#EF5350', width=1), opacity=0.5), row=2, col=1)
                fig3.add_hline(y=80, line_color='#EF5350', line_dash='dash', line_width=1, row=2, col=1)
                fig3.add_hline(y=20, line_color='#26A69A', line_dash='dash', line_width=1, row=2, col=1)

                if len(buy_kdj) > 0:
                    buy_kdj_y = df.loc[df['kdj_signal'] == 1, 'k'].values
                    fig3.add_trace(go.Scatter(x=buy_kdj['date'], y=buy_kdj_y, mode='markers', name='KDJ金叉', marker=dict(symbol='triangle-up', size=10, color='#00E676')), row=2, col=1)
                if len(sell_kdj) > 0:
                    sell_kdj_y = df.loc[df['kdj_signal'] == -1, 'k'].values
                    fig3.add_trace(go.Scatter(x=sell_kdj['date'], y=sell_kdj_y, mode='markers', name='KDJ死叉', marker=dict(symbol='triangle-down', size=10, color='#FF5252')), row=2, col=1)

                fig3.update_layout(template='plotly_white', height=450, hovermode='x unified', legend=dict(orientation='h', yanchor='bottom', y=1.02))
                fig3.update_yaxes(range=[0, 100], row=1, col=1)
                fig3.update_yaxes(range=[0, 100], row=2, col=1)
                st.plotly_chart(fig3, use_container_width=True)

                rsi_text = "超买区" if pd.notna(lt['rsi']) and lt['rsi'] > 70 else ("超卖区" if pd.notna(lt['rsi']) and lt['rsi'] < 30 else "正常")
                kdj_dir = "金叉" if pd.notna(lt['k']) and pd.notna(lt['d']) and lt['k'] > lt['d'] else "死叉"
                st.caption(f"RSI={lt['rsi']:.0f}（{rsi_text}）| KDJ={kdj_dir} K={lt['k']:.0f} D={lt['d']:.0f}")

                st.divider()
                st.markdown("**布林带 BOLL — 压力支撑**")
                fig4 = go.Figure()
                fig4.add_trace(go.Scatter(x=pd.concat([df['date'], df['date'][::-1]]),
                    y=pd.concat([df['bup'], df['bdn'][::-1]]),
                    fill='toself', fillcolor='rgba(66,165,245,0.08)', line=dict(color='rgba(66,165,245,0)'), name='布林通道', hoverinfo='skip'))
                fig4.add_trace(go.Scatter(x=df['date'], y=df['close'], mode='lines', name='收盘价', line=dict(color='#1f2633', width=1.8)))
                fig4.add_trace(go.Scatter(x=df['date'], y=df['bup'], mode='lines', name='上轨(压力)', line=dict(color='#EF5350', width=1.2, dash='dash')))
                fig4.add_trace(go.Scatter(x=df['date'], y=df['bmid'], mode='lines', name='中轨', line=dict(color='#FFA726', width=1.5)))
                fig4.add_trace(go.Scatter(x=df['date'], y=df['bdn'], mode='lines', name='下轨(支撑)', line=dict(color='#26A69A', width=1.2, dash='dash')))

                if len(buy_boll) > 0:
                    fig4.add_trace(go.Scatter(x=buy_boll['date'], y=buy_boll['low'], mode='markers', name='触及下轨', marker=dict(symbol='circle', size=10, color='#00E676', line=dict(width=2, color='#ffffff'))))
                if len(sell_boll) > 0:
                    fig4.add_trace(go.Scatter(x=sell_boll['date'], y=sell_boll['high'], mode='markers', name='触及上轨', marker=dict(symbol='circle', size=10, color='#FF5252', line=dict(width=2, color='#ffffff'))))

                fig4.update_layout(template='plotly_white', height=400, hovermode='x unified', legend=dict(orientation='h', yanchor='bottom', y=1.02))
                st.plotly_chart(fig4, use_container_width=True)

                boll_pos = (lt['close'] - lt['bdn']) / (lt['bup'] - lt['bdn']) * 100 if pd.notna(lt['bup']) and pd.notna(lt['bdn']) and lt['bup'] != lt['bdn'] else 50
                boll_text = "接近上轨(偏高)" if boll_pos > 80 else ("接近下轨(偏低)" if boll_pos < 20 else "中轨附近(正常)")
                st.caption(f"布林带：{boll_text} | 位置 {boll_pos:.0f}% | 上轨 {lt['bup']:.2f} | 中轨 {lt['bmid']:.2f} | 下轨 {lt['bdn']:.2f}")

    # ============================================================
    # Tab 2: 综合分析
    # ============================================================
    with tabs[1]:
        col1, col2 = st.columns([1, 2])

        with col1:
            # 简洁评分展示
            level_emoji = "🟢" if ai_score >= 65 else ("🟡" if ai_score >= 40 else "🔴")
            st.markdown(f"""
            <div style="background:#ffffff;border-radius:8px;padding:24px;text-align:center;border:2px solid {score_level_color};">
                <span style="font-size:48px;">{level_emoji}</span><br>
                <span style="font-size:52px;font-weight:900;color:{score_level_color};">{ai_score}</span><br>
                <span style="font-size:18px;color:#667085;">/ 100分</span><br>
                <span style="font-size:20px;font-weight:800;color:{score_level_color};">{level_text}</span>
            </div>
            """, unsafe_allow_html=True)

            st.markdown("<br>", unsafe_allow_html=True)
            st.markdown("**各维度得分**")
            for dim, s in score_detail.items():
                bar_color = "#00E676" if s >= 12 else ("#FFEE58" if s >= 6 else "#EF5350")
                max_s = 25 if dim in ['均线', 'MACD'] else (20 if dim == 'RSI' else 15)
                bar_pct = max(0, min(100, (s + 5) / (max_s + 5) * 100))
                st.markdown(f"""
                <div style="margin:3px 0;display:flex;align-items:center;gap:8px;">
                    <span style="width:60px;color:#475467;font-size:13px;">{dim}</span>
                    <span style="width:36px;color:#1f2633;font-size:13px;text-align:right;">{s:+d}</span>
                    <div style="flex:1;height:8px;background:#e6ebf2;border-radius:4px;">
                        <div style="width:{bar_pct}%;height:8px;background:{bar_color};border-radius:4px;"></div>
                    </div>
                </div>
                """, unsafe_allow_html=True)

        with col2:
            st.markdown("### 📝 AI综合解读")

            # 生成解读文字
            commentary_parts = []

            # 总评
            if ai_score >= 75:
                commentary_parts.append(f"当前技术面**偏强**（{ai_score}分），多项指标显示走势较为健康。")
            elif ai_score >= 55:
                commentary_parts.append(f"当前技术面**中性偏强**（{ai_score}分），整体走势尚可。")
            elif ai_score >= 40:
                commentary_parts.append(f"当前技术面**中性**（{ai_score}分），方向尚不明确，建议观望。")
            elif ai_score >= 25:
                commentary_parts.append(f"当前技术面**偏弱**（{ai_score}分），空方力量占优，需注意风险。")
            else:
                commentary_parts.append(f"当前技术面**弱势**（{ai_score}分），多个指标发出警示。")

            # 均线
            if pd.notna(lt['ma5']) and pd.notna(lt['ma20']):
                if lt['close'] > lt['ma5'] > lt['ma20']:
                    commentary_parts.append("均线呈多头排列，价格站上所有短期均线，短期趋势向上。")
                elif lt['ma5'] > lt['ma20']:
                    commentary_parts.append("短期均线在长期均线上方（金叉状态），趋势偏多。")
                else:
                    commentary_parts.append("短期均线在长期均线下方（死叉状态），趋势偏弱。")

            # MACD
            if pd.notna(lt['dif']):
                if lt['dif'] > lt['dea']:
                    commentary_parts.append("MACD处于金叉状态，多头动能占优。")
                else:
                    commentary_parts.append("MACD处于死叉状态，空头动能占优。")

            # RSI
            if pd.notna(lt['rsi']):
                if lt['rsi'] > 70:
                    commentary_parts.append(f"RSI={lt['rsi']:.0f}，处于超买区，短期涨幅已大，追高需谨慎。")
                elif lt['rsi'] < 30:
                    commentary_parts.append(f"RSI={lt['rsi']:.0f}，处于超卖区，短期跌幅已大，可能出现反弹。")
                elif lt['rsi'] > 50:
                    commentary_parts.append(f"RSI={lt['rsi']:.0f}，处于偏强区域，市场情绪较为积极。")
                else:
                    commentary_parts.append(f"RSI={lt['rsi']:.0f}，处于偏弱区域，市场情绪较为谨慎。")

            # 信号
            if buy_5 >= 3:
                commentary_parts.append(f"近5日出现{buy_5}个买入信号，信号共振较强。")
            elif sell_5 >= 3:
                commentary_parts.append(f"近5日出现{sell_5}个卖出信号，需警惕回调风险。")

            # 价格位置
            if zone_data:
                high_warn = []
                low_sig = []
                for pn, info in zone_data.items():
                    if info['position'] >= 90:
                        high_warn.append(pn)
                    elif info['position'] <= 10:
                        low_sig.append(pn)
                if high_warn:
                    commentary_parts.append(f"注意：{'、'.join(high_warn)}处于价格高位，短期见顶风险较高。")
                if low_sig:
                    commentary_parts.append(f"提示：{'、'.join(low_sig)}处于价格低位，短期见底概率较大。")

            for i, part in enumerate(commentary_parts):
                st.markdown(f"{i+1}. {part}")

            # 信号统计
            st.divider()
            st.markdown("### 🎯 近期信号统计")
            sig1, sig2, sig3, sig4 = st.columns(4)
            with sig1:
                st.metric("5日买入信号", f"{buy_5}个", delta="积极" if buy_5 >= 2 else "偏少")
            with sig2:
                st.metric("5日卖出信号", f"{sell_5}个", delta="警惕" if sell_5 >= 2 else "偏少", delta_color="inverse")
            with sig3:
                ratio_text = "偏多" if total_buy > total_sell else ("偏空" if total_sell > total_buy else "均衡")
                st.metric("全期买卖比", f"{total_buy}/{total_sell}", delta=ratio_text)
            with sig4:
                trend_text = "上升" if pchg > 5 else ("下降" if pchg < -5 else "震荡")
                st.metric("区间趋势", trend_text, delta=f"{pchg:+.2f}%")

            # 背离提示
            bottom_20 = int((df.tail(20)['bottom_divergence'] == 1).sum())
            top_20 = int((df.tail(20)['top_divergence'] == -1).sum())
            if bottom_20 > 0:
                st.info(f"💡 近20日出现 **{bottom_20}次底背离**，下跌动能可能衰减，关注反弹机会")
            if top_20 > 0:
                st.warning(f"⚠️ 近20日出现 **{top_20}次顶背离**，上涨动能可能衰减，注意冲高回落")

    # ============================================================
    # Tab 3: 信号记录
    # ============================================================
    with tabs[2]:
        st.subheader("📋 近期买卖信号记录")
        st.caption("以下是技术指标检测到的买卖信号，仅供参考，不构成投资建议")

        all_signals = build_signal_records(df)

        if all_signals:
            signals_df = pd.DataFrame(all_signals)
            recent_signals_df = signals_df.tail(15).iloc[::-1].reset_index(drop=True)

            st.dataframe(
                recent_signals_df[['日期', '收盘价', '方向', '强度', '信号', '含义', '确认/风险']],
                width='stretch', height=400
            )

            st.divider()
            st.subheader("📊 各类信号统计")
            c1, c2, c3 = st.columns(3)
            with c1:
                st.metric("均线金叉", f"{len(buy_ma)}次", delta=f"近5日: {int((df.tail(5)['ma_signal']==1).sum())}次")
                st.metric("均线死叉", f"{len(sell_ma)}次", delta=f"近5日: {int((df.tail(5)['ma_signal']==-1).sum())}次", delta_color="inverse")
                st.metric("MACD金叉", f"{len(buy_macd)}次", delta=f"近5日: {int((df.tail(5)['macd_signal']==1).sum())}次")
                st.metric("MACD死叉", f"{len(sell_macd)}次", delta=f"近5日: {int((df.tail(5)['macd_signal']==-1).sum())}次", delta_color="inverse")
            with c2:
                st.metric("KDJ金叉", f"{len(buy_kdj)}次", delta=f"近5日: {int((df.tail(5)['kdj_signal']==1).sum())}次")
                st.metric("KDJ死叉", f"{len(sell_kdj)}次", delta=f"近5日: {int((df.tail(5)['kdj_signal']==-1).sum())}次", delta_color="inverse")
                st.metric("触及下轨(支撑)", f"{len(buy_boll)}次", delta=f"近5日: {int((df.tail(5)['boll_signal']==1).sum())}次")
                st.metric("触及上轨(压力)", f"{len(sell_boll)}次", delta=f"近5日: {int((df.tail(5)['boll_signal']==-1).sum())}次", delta_color="inverse")
            with c3:
                st.metric("底背离", f"{len(bottom_div)}次", delta=f"近20日: {bottom_20}次")
                st.metric("顶背离", f"{len(top_div)}次", delta=f"近20日: {top_20}次", delta_color="inverse")
        else:
            st.info("当前时间段内未检测到明显的买卖信号")

        # 完整数据表
        with st.expander("📊 查看原始技术数据（最近30日）"):
            st.dataframe(
                df[['date', 'close', 'pct', 'vol', 'ma5', 'ma20', 'rsi', 'k', 'd', 'dif', 'dea',
                    'ma_signal', 'macd_signal', 'kdj_signal', 'boll_signal',
                    'bottom_divergence', 'top_divergence', 'divergence_note']].tail(30),
                width='stretch', height=400
            )
            st.caption("信号列：1=买点/底背离，-1=卖点/顶背离，0=无信号")

    # ============================================================
    # 底部免责声明
    # ============================================================
    st.divider()
    st.warning("⚠️ 免责声明：以上所有AI评分及买卖信号均为技术指标自动生成，仅供学习参考，不构成投资建议。请结合基本面、市场环境和自身判断做出决策。股市有风险，投资需谨慎。")
