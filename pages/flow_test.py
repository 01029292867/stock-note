"""외국인 연속 순매수 과거 성적표.
신호: 장 마감 뒤 확인 -> 다음 거래일 종가에 샀다고 가정 -> N거래일 뒤 종가에 매도.
비교: 같은 날 같은 종목군을 똑같이 나눠 샀을 때의 평균 수익률."""
import hmac
import re
import time

import numpy as np
import pandas as pd
import requests
import streamlit as st

import discover as dv
import flows

HORIZONS = (5, 20)
SKIP = re.compile(r"KODEX|TIGER|KBSTAR|RISE|ACE |SOL |PLUS |HANARO|ETN|스팩|리츠")


# ---------- 계산 (화면과 무관) ----------
def positive_streak(s):
    """날마다 '오늘까지 며칠 연속 순매수인지'. 순매도·0·빈 값이면 0."""
    out, n = [], 0
    for v in s:
        n = n + 1 if v == v and v > 0 else 0
        out.append(n)
    return np.array(out)


def build(data, need=5, max_rise=10.0, cost=0.3, horizons=HORIZONS):
    """data: {코드: DataFrame(날짜, 종가, 외국인)} -> (신호별 결과, 제외한 종목)"""
    px, skipped = {}, []
    for code, d in data.items():
        s = d.set_index("날짜")["종가"].astype(float).sort_index()
        # 하루 가격제한폭(30%)을 넘는 변화는 액면분할 등으로 보고 종목째 뺀다
        if (s <= 0).any() or (s.pct_change().abs() > 0.31).any():
            skipped.append(code)
        else:
            px[code] = s
    if not px:
        return pd.DataFrame(), skipped
    P = pd.DataFrame(px).sort_index()
    fwd = {h: (P.shift(-1 - h) / P.shift(-1) - 1) * 100 for h in horizons}
    bench = {h: fwd[h].mean(axis=1) for h in horizons}
    rows = []
    for code in P.columns:
        d = data[code].set_index("날짜").sort_index()
        f = d["외국인"].reindex(P.index)
        k = positive_streak(f)
        for i in np.flatnonzero(k == need):   # 연속 기간마다 한 번만 센다
            if i < need:
                continue
            now, before = P[code].iloc[i], P[code].iloc[i - need]
            if not (now == now and before == before):
                continue
            rise = (now / before - 1) * 100
            if rise > max_rise:
                continue
            r = {"신호일": P.index[i], "종목코드": code, "매수 전 상승(%)": rise}
            for h in horizons:
                g = fwd[h][code].iloc[i]
                r[f"{h}일 수익(%)"] = g - cost
                r[f"{h}일 초과(%)"] = g - cost - bench[h].iloc[i]
            rows.append(r)
    return pd.DataFrame(rows), skipped


def summary(sig, horizons=HORIZONS):
    out = []
    for h in horizons:
        d = sig.dropna(subset=[f"{h}일 수익(%)"])
        if d.empty:
            continue
        r, e = d[f"{h}일 수익(%)"], d[f"{h}일 초과(%)"]
        m = e.groupby(d["신호일"].dt.to_period("M")).mean()
        out.append({"보유": f"{h}거래일", "신호 수": len(d), "이익 난 비율(%)": (r > 0).mean() * 100,
                    "평균 수익(%)": r.mean(), "중간값 수익(%)": r.median(),
                    "평균을 이긴 비율(%)": (e > 0).mean() * 100, "평균 초과(%)": e.mean(),
                    "이긴 달": f"{int((m > 0).sum())}/{len(m)}"})
    return pd.DataFrame(out)


def verdict(sig, h=20):
    d = sig.dropna(subset=[f"{h}일 초과(%)"]) if len(sig) else sig
    if len(d) < 100:
        return "info", f"{h}일 결과가 {len(d)}건이라 아직 판단하기 일러요. 종목 수나 기간을 늘려 보세요."
    e = d[f"{h}일 초과(%)"]
    m = e.groupby(d["신호일"].dt.to_period("M")).mean()
    if len(m) < 6:
        return "info", "신호가 6개월 미만에 몰려 있어 판단하기 일러요."
    if e.mean() > 0 and e.median() > 0 and (m > 0).mean() >= 0.6:
        return "success", "비용을 빼고도 종목군 평균보다 나았고, 여러 달에 걸쳐 나타났어요. 돈을 넣지 않고 앞으로의 신호를 기록해 볼 만해요."
    if e.mean() > 0:
        return "warning", "평균은 앞섰지만 일부 종목이나 일부 달에 기댄 결과예요. 믿고 쓰기엔 부족해요."
    return "error", "비용을 빼면 종목군 평균보다 못했어요. 이 조건만으로는 살 이유가 안 돼요."


# ---------- 데이터 ----------
@st.cache_data(ttl=86400, show_spinner=False)
def top_list(market, n):
    """종목 발굴과 같은 목록을 쓴다. 시가총액이 비면 네이버 순위로 채운다."""
    d = dv.load_listing()
    if d["Marcap"].notna().sum() < n:
        d = dv.fill_from_naver(d)
    if market != "전체":
        d = d[d["Market"].astype(str).str.upper().str.startswith(market)]
    ok = [dv.is_common_stock(c, x) and not SKIP.search(x) for c, x in zip(d["Code"], d["Name"])]
    d = d[ok].dropna(subset=["Marcap"]).sort_values("Marcap", ascending=False).head(n)
    if d.empty:
        raise RuntimeError("시가총액이 있는 종목이 없어요")
    return list(zip(d["Code"], d["Name"]))


CHUNK = 40  # 기존 앱이 문제없이 쓰는 크기. 한 번에 크게 요청하면 거절될 수 있다


def _chunk(code, extra):
    """모바일 API에서 40일치를 받는다. 실패하면 한 번 더 시도한다."""
    for attempt in (1, 2):
        try:
            r = requests.get(flows.MOBILE.format(code=code), params=dict({"pageSize": CHUNK}, **extra),
                             headers=dict(flows.HEADERS, Referer="https://m.stock.naver.com/"), timeout=12)
            if r.status_code != 200:
                raise flows.FlowError(f"HTTP {r.status_code}")
            js = r.json()
            if js == []:
                return None
            return flows.parse_trend_json(js)
        except (requests.RequestException, ValueError, flows.FlowError) as e:
            if attempt == 2:
                raise flows.FlowError(f"모바일 API {extra or '첫 요청'}: {str(e)[:120]}")
            time.sleep(1.0)


def mobile_history(code, days):
    """가장 오래된 날짜를 넘겨 가며 과거로 이어 받는다. 날짜 방식이 안 먹히면 쪽 번호로 받는다."""
    first = _chunk(code, {})
    if first is None:
        raise flows.FlowError("모바일 API: 빈 응답")
    best, why = first, ""
    for mode in ("bizdate", "page"):
        d, page = first, 2
        while len(d) < days:
            extra = {"bizdate": d["날짜"].min().strftime("%Y%m%d")} if mode == "bizdate" else {"page": page}
            time.sleep(0.2)
            try:
                more = _chunk(code, extra)
            except flows.FlowError as e:
                why = str(e)
                break
            older = more[more["날짜"] < d["날짜"].min()] if more is not None else None
            if older is None or older.empty:
                break
            d = pd.concat([older, d], ignore_index=True)
            page += 1
        if len(d) > len(best):
            best = d
        if len(best) > len(first):
            break
    if why:
        raise flows.FlowError(why)
    return best


@st.cache_data(ttl=43200, show_spinner=False, max_entries=400)
def history(code, days):
    return mobile_history(code, days)[["날짜", "종가", "외국인"]].tail(days).reset_index(drop=True)


# ---------- 화면 ----------
def gate():
    pw = st.secrets.get("APP_PASSWORD", "")
    if not pw:
        st.error("Secrets에 APP_PASSWORD가 없어요.")
        st.stop()
    if st.session_state.get("flow_test_ok"):
        return
    x = st.text_input("비밀번호", type="password")
    if x and hmac.compare_digest(x.encode(), str(pw).encode()):
        st.session_state.flow_test_ok = True
        st.rerun()
    if x:
        st.error("비밀번호가 달라요.")
    st.stop()


def main():
    st.title("외국인 연속 매수 성적표")
    gate()
    st.caption("외국인이 며칠 연속 순매수한 종목을 다음 날 종가에 샀다면 어땠는지, 안 오른 종목까지 모두 세어 봐요.")
    a, b, c = st.columns(3)
    market = a.selectbox("시장", ["전체", "KOSPI", "KOSDAQ"])
    n = b.selectbox("시총 상위", [30, 50, 100, 150], index=1, format_func=lambda x: f"{x}종목")
    days = c.selectbox("기간", [250, 500, 750], format_func=lambda x: f"약 {x // 250}년")
    a, b, c = st.columns(3)
    need = a.number_input("연속 순매수(일)", 2, 15, 5)
    rise = b.number_input("그동안 상승 한도(%)", 1.0, 50.0, 10.0, 1.0)
    cost = c.number_input("왕복 비용(%)", 0.0, 2.0, 0.3, 0.05)

    key = (market, n, days)
    if st.button("데이터 가져오기", type="primary"):
        try:
            names = dict(top_list(market, n))
        except Exception as e:
            st.error(f"종목 목록을 가져오지 못했어요: {str(e)[:120]}")
            st.stop()
        data, fail, why, bar = {}, [], "", st.progress(0.0)
        for i, (code, name) in enumerate(names.items(), 1):
            bar.progress(i / len(names), text=f"{name} ({i}/{len(names)})")
            try:
                data[code] = history(code, days)
            except Exception as e:
                fail.append(name)
                why = f"{name}: {type(e).__name__} {str(e)[:200]}"
                if len(fail) >= 5 and not data:
                    break
        bar.empty()
        st.session_state.flow_test = {"key": key, "names": names, "data": data, "fail": fail, "why": why}

    box = st.session_state.get("flow_test")
    if not box or box["key"] != key:
        st.info("시장·종목 수·기간을 고르고 '데이터 가져오기'를 누르세요. 처음에는 50종목 1년으로 해보세요.")
        return
    if not box["data"]:
        st.error("수급을 하나도 가져오지 못했어요. 아래 이유를 캡처해서 보여주세요.")
        st.code(box["why"])
        return
    lens = [len(d) for d in box["data"].values()]
    st.caption(f"{len(lens)}종목, 종목당 중간값 {int(np.median(lens))}거래일을 읽었어요."
               + (f" 실패 {len(box['fail'])}종목." if box["fail"] else ""))
    if box["fail"]:
        st.caption("마지막 실패 이유: " + box["why"])
    if np.median(lens) < days * 0.8:
        st.warning("요청한 기간보다 짧게 받아졌어요. 결과를 그 기간만큼만 믿으세요.")

    sig, skipped = build(box["data"], int(need), rise, cost)
    if skipped:
        st.caption("액면분할 등으로 보여 뺀 종목: " + ", ".join(box["names"].get(x, x) for x in skipped))
    if sig.empty:
        st.info("조건에 맞는 신호가 없었어요.")
        return
    kind, text = verdict(sig)
    getattr(st, kind)(text)
    st.dataframe(summary(sig).round(2), hide_index=True)
    st.caption("'평균'은 같은 날 같은 종목군을 똑같이 나눠 샀을 때예요. 수익은 비용을 뺀 값이에요.")
    sig.insert(1, "종목", sig["종목코드"].map(box["names"]))
    sig = sig.sort_values("신호일", ascending=False)
    sig["신호일"] = sig["신호일"].dt.strftime("%Y-%m-%d")
    with st.expander("신호 전체 보기 (안 오른 종목 포함)"):
        st.dataframe(sig.round(2), hide_index=True)
    st.caption("주의: 지금 시총이 큰 종목으로 과거를 보기 때문에 수익률 자체는 실제보다 좋게 나와요. "
               "그래서 '평균 초과'를 보세요. 숫자를 바꿔 가며 가장 좋은 조건을 고르면 우연을 고르기 쉬워요.")


if __name__ == "__main__":
    main()
