"""标准抛物线 SAR（Wilder, step=0.02, max=0.2）。

返回与 bars 对齐的序列：{"t":..., "sar": float, "trend": 1 或 -1}
trend = 1 表示 SAR 在价格下方（多头/持仓），-1 表示 SAR 在价格上方（空头/观望）。
趋势翻转即为买入/卖出信号。
"""


def sar_series(bars, step=0.02, max_af=0.2):
    n = len(bars)
    if n < 3:
        return []
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    closes = [b["close"] for b in bars]

    long = closes[1] >= closes[0]
    af = step
    if long:
        sar = lows[0]
        ep = highs[1]
    else:
        sar = highs[0]
        ep = lows[1]

    out = []
    for i in range(n):
        if i >= 1:
            prev_sar = sar
            sar = prev_sar + af * (ep - prev_sar)
            if i >= 2:
                if long:
                    sar = min(sar, lows[i - 1], lows[i - 2])
                else:
                    sar = max(sar, highs[i - 1], highs[i - 2])
            else:
                sar = min(sar, lows[i - 1]) if long else max(sar, highs[i - 1])

            if long:
                if lows[i] < sar:
                    long = False
                    sar = ep
                    ep = lows[i]
                    af = step
                elif highs[i] > ep:
                    ep = highs[i]
                    af = min(af + step, max_af)
            else:
                if highs[i] > sar:
                    long = True
                    sar = ep
                    ep = highs[i]
                    af = step
                elif lows[i] < ep:
                    ep = lows[i]
                    af = min(af + step, max_af)

        out.append({"t": bars[i]["t"], "sar": round(sar, 4), "trend": 1 if long else -1})
    return out
