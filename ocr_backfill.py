#!/usr/bin/env python3
"""
過去日次データのOCRバックフィル。
one-carat.com の各記事に貼られている「早見表PNG」をダウンロードし、
tesseract OCR でテキスト化、表構造を解析して data.json の _d (daily) に追記する。

依存:
  - tesseract-ocr (システム): apt-get install tesseract-ocr tesseract-ocr-jpn
  - pip: pillow

実行:
  python3 ocr_backfill.py
"""

import urllib.request
import urllib.error
import re
import json
import sys
import os
import time
import subprocess
import tempfile
import shutil
from pathlib import Path
from datetime import datetime, timezone, timedelta
from io import BytesIO

DEBUG = os.environ.get('OCR_DEBUG') == '1'
LIMIT = int(os.environ.get('OCR_LIMIT') or 0)  # 0=無制限

USER_AGENT = "Mozilla/5.0 (compatible; PocochaBorderOCR/1.0)"
CATEGORY_URL = "https://one-carat.com/campus/archives/category/streamer-tips/pococha-rank-border"
RANKS = ['D1','D2','D3','C1','C2','C3','B1','B2','B3','A1','A2','A3','S1','S2','S3','S4','S5','S6']
# 早見表画像は3組のランク帯ごとに2枚（日付前半/後半）。alt属性で「早見表」とマークされている。
RANK_GROUPS = [
    ['D1','D2','D3','C1','C2','C3'],
    ['B1','B2','B3','A1','A2','A3'],
    ['S1','S2','S3','S4','S5','S6'],
]
JST = timezone(timedelta(hours=9))
INDEX_PAGES_TO_SCAN = 6  # OCRバックフィルは過去広めに巡回


def fetch(url, retries=2):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    last_err = None
    for i in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
            if i < retries:
                time.sleep(2 ** i)
    raise last_err


def find_articles_on_index(html):
    out = []
    a_pat = re.compile(
        r'<a[^>]*href="(https://one-carat\.com/campus/archives/\d+)/?"[^>]*>(.*?)</a>',
        re.DOTALL
    )
    title_pat = re.compile(r'【(\d{4})年(\d{1,2})月】[^<]*?《(\d{1,2})時締め》')
    for am in a_pat.finditer(html):
        url, inner = am.group(1), am.group(2)
        tm = title_pat.search(inner)
        if not tm:
            continue
        year, month, t = int(tm.group(1)), int(tm.group(2)), tm.group(3)
        if t not in ('13', '22', '24'):
            continue
        out.append((year, month, t, url))
    return out


def extract_chart_image_urls(html):
    """記事HTMLから早見表PNGを抽出（出現順）。戻り値: [(url, group_idx or None, fmt)]
    fmt: 'v1' = 旧形式（alt に「早見表」、6枚=日付前半/後半）
         'v2' = 新形式（alt が「22時締め_D1-C3」など、ランク帯ごとに1枚で月全体）
    """
    out = []
    seen = set()
    for m in re.finditer(r'<img[^>]+>', html):
        tag = m.group(0)
        src_m = re.search(r'src="([^"]+\.png)"', tag)
        if not src_m:
            continue
        url = src_m.group(1)
        if url in seen:
            continue
        alt_m = re.search(r'alt="([^"]*)"', tag)
        alt = alt_m.group(1) if alt_m else ''
        v2 = re.search(r'\d{1,2}時締め_([A-Z])\d', alt)
        if v2:
            first = v2.group(1)
            gi = {'D': 0, 'C': 0, 'B': 1, 'A': 1, 'S': 2}.get(first)
            out.append((url, gi, 'v2'))
            seen.add(url)
        elif '早見表' in tag:
            out.append((url, None, 'v1'))
            seen.add(url)
    return out


def ocr_image(image_bytes):
    """画像をtesseractでOCRしテキストを返す。失敗時は空文字列。"""
    if not shutil.which('tesseract'):
        raise RuntimeError("tesseract コマンドが見つかりません。apt-get install tesseract-ocr が必要です。")
    with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as tf:
        tf.write(image_bytes)
        img_path = tf.name
    try:
        # 数字+少数の日本語のみの表なので、汎用設定でOK
        # --psm 6: 単一のテキストブロックと想定
        result = subprocess.run(
            ['tesseract', img_path, '-', '--psm', '6', '-l', 'jpn+eng'],
            capture_output=True, text=True, timeout=60
        )
        return result.stdout
    finally:
        Path(img_path).unlink(missing_ok=True)


def parse_chart_text(text, rank_group):
    """OCR結果テキストから {day: {rank: [±0,+1,+2]}} を構築。

    実観測パターン（tesseract 出力例）:
      "20     2,500      7,600     12,900    39,800    62,600    89,500"   <- day1 ±0 ("20" は "+0"/"±0" の誤認識)
      "1    金    1     10,800     27,800    56,300    87,000   136,500  206,500"  <- day1 +1
      "2     21,600    48,500    99,600    127,600   184,900   269,300"   <- day1 +2

    戦略:
      - 全行から「値が6個並ぶ行」を抽出
      - そのうち +1 行（行頭= day数値, 次トークン= 曜日, さらに次= "1"）を特定
      - +1 行の前後の行を ±0 / +2 とみなす
      - ±0 < +1 < +2 の単調性で検証
    """
    # OCR後処理: 全角→半角、ピリオド→カンマ（"8.900" -> "8,900"）、エスケープ系記号除去
    t = text.replace('，', ',').replace('．', ',')
    # 数字間ピリオド（OCR誤認識） -> カンマ
    t = re.sub(r'(\d)\.(\d{3})\b', r'\1,\2', t)
    # 括弧やコロンなどを空白化
    t = re.sub(r'[\(\)\[\]\|:;©®]', ' ', t)
    t = re.sub(r'[ \t]+', ' ', t)
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]

    # 数値抽出: 3桁以上 もしくは カンマ区切り
    num_pat = re.compile(r'\d{1,3}(?:,\d{3})+|\d{3,}')
    # +1 行の検出: 行頭 day(1-31) + 区切り + 曜日らしきトークン + "1" + 値
    plus1_pat = re.compile(r'^(\d{1,2})\s+\S{1,4}\s+1[\s\d]')

    # 各行のパース結果: (is_plus1_with_day_or_None, [values...])
    parsed = []
    for ln in lines:
        nums = []
        for s in num_pat.findall(ln):
            try:
                v = int(s.replace(',', ''))
                if 100 <= v <= 50_000_000:
                    nums.append(v)
            except ValueError:
                pass
        if len(nums) < len(rank_group):
            parsed.append((None, None))
            continue
        # 値は行末側の rank_group 個
        vals = nums[-len(rank_group):]
        # +1 行かどうか
        m = plus1_pat.match(ln)
        day = None
        if m:
            d = int(m.group(1))
            if 1 <= d <= 31:
                day = d
        parsed.append((day, vals))

    # 値だけ持つ行のリスト（インデックス付き）
    daily = {}
    for i, (day, vals) in enumerate(parsed):
        if day is None or vals is None:
            continue
        # +1 行と判定 → 前後の行を ±0 / +2 として採用
        # 直近で値を持つ前の行
        prev_vals = None
        for j in range(i - 1, max(i - 4, -1), -1):
            if parsed[j][1] is not None:
                prev_vals = parsed[j][1]
                break
        next_vals = None
        for j in range(i + 1, min(i + 4, len(parsed))):
            if parsed[j][1] is not None:
                next_vals = parsed[j][1]
                break
        if prev_vals is None or next_vals is None:
            continue

        rdata = {}
        violations = 0
        for ri, r in enumerate(rank_group):
            triple = [prev_vals[ri], vals[ri], next_vals[ri]]
            # 単調性チェック ±0 <= +1 <= +2 を緩めに（±10%許容）
            if not (triple[0] <= triple[1] * 1.05 and triple[1] <= triple[2] * 1.05):
                violations += 1
                continue
            if all(100 <= v <= 50_000_000 for v in triple):
                rdata[r] = triple
        # 6ランク中4以上正常 & 単調性違反が1以下なら採用
        if len(rdata) >= max(4, len(rank_group) - 1) and violations <= 2:
            # 既存と競合しない場合のみ追加（同日のデータは最初の検出を優先）
            if str(day) not in daily:
                daily[str(day)] = rdata
    return daily


def parse_chart_text_v2(text, rank_group):
    """新形式（1枚に月全体、各日 ±0/+1/+2 の3行、日付ラベルは +1 行）用。
    日付ラベルはOCRで崩れやすいので使わず、値を持つ行を上から順に3行ずつ
    1日, 2日, 3日… と割り当てる。単調性 ±0<=+1<=+2 が崩れた時点で打ち切る
    （行の読み落としでズレたまま誤登録しないため）。"""
    t = text.replace('，', ',').replace('．', ',')
    t = re.sub(r'(\d)\.(\d{3})\b', r'\1,\2', t)
    t = re.sub(r'[ \t]+', ' ', t)
    num_pat = re.compile(r'\d{1,3}(?:,\d{3})+|\d{3,}')
    n = len(rank_group)
    rows = []
    for ln in t.splitlines():
        nums = []
        for s_ in num_pat.findall(ln):
            v = int(s_.replace(',', ''))
            if 100 <= v <= 50_000_000:
                nums.append(v)
        if len(nums) >= n:
            rows.append(nums[-n:])
    daily = {}
    for k in range(len(rows) // 3):
        z, p1, p2 = rows[3 * k], rows[3 * k + 1], rows[3 * k + 2]
        rdata = {}
        bad = 0
        for ri, r in enumerate(rank_group):
            tri = [z[ri], p1[ri], p2[ri]]
            if tri[0] <= tri[1] * 1.05 and tri[1] <= tri[2] * 1.05:
                rdata[r] = tri
            else:
                bad += 1
        if bad > 1:
            break  # ズレの可能性 → 以降は採用しない
        daily[str(k + 1)] = rdata
    return daily


def alignment_ok(daily_partial, bucket):
    """OCR結果のうち既存の日（HTMLから取得済み）と突き合わせ、日付のズレを検出。
    比較できる日のうち、値の一致率が低い日があれば False。"""
    checked = 0
    for day, ranks in daily_partial.items():
        ex = bucket.get(day)
        if not ex:
            continue
        common = [r for r in ranks if r in ex]
        if not common:
            continue
        hit = sum(1 for r in common if ranks[r] == ex[r])
        checked += 1
        if hit / len(common) < 0.5:
            return False
    return True


def load_existing(path):
    if path.exists():
        with path.open(encoding='utf-8') as f:
            return json.load(f)
    return {"source": CATEGORY_URL, "updated": "initial", "data": {}}


def merge_daily(data, month_key, t, daily_partial):
    """daily_partial = {day: {rank: [...]}} を data[month_key][t]['_d'] にマージ。
    既存値があれば優先（OCR誤認識から既存正解を守る）。"""
    bucket = data.setdefault(month_key, {}).setdefault(t, {}).setdefault('_d', {})
    merged_days = 0
    for day, ranks in daily_partial.items():
        existing = bucket.get(day, {})
        # ランクをマージ: 既存にあるランクは温存
        for r, v in ranks.items():
            existing.setdefault(r, v)
        bucket[day] = existing
        merged_days += 1
    return merged_days


def process_article(year, month, t, url, data):
    """1記事をOCR処理して daily に追記"""
    print(f"[ocr] {year}-{month:02d} {t}h -> {url}", file=sys.stderr)
    try:
        html_bytes = fetch(url)
        html = html_bytes.decode('utf-8', errors='ignore')
    except Exception as e:
        print(f"[warn] article fetch failed: {e}", file=sys.stderr)
        return 0

    img_urls = extract_chart_image_urls(html)
    if not img_urls:
        print(f"[warn] no chart images in {url}", file=sys.stderr)
        return 0

    print(f"[ocr]   {len(img_urls)} chart images", file=sys.stderr)

    # 画像は通常6枚（3ランク帯 × 2: 日付前半/後半）
    # ランク帯の順序は記事内に [D-C], [B-A], [S] の順で並ぶ
    month_key = f"{year}-{month:02d}"
    total_days = 0

    for idx, (img_url, gi, fmt) in enumerate(img_urls):
        if gi is not None:
            group_idx = gi
        elif len(img_urls) >= 6:
            # 旧形式: 6枚なら 0,1->D-C / 2,3->B-A / 4,5->S
            group_idx = idx // 2
        elif len(img_urls) >= 3:
            group_idx = idx
        else:
            group_idx = idx % 3
        if group_idx >= len(RANK_GROUPS):
            continue
        rank_group = RANK_GROUPS[group_idx]

        try:
            img_bytes = fetch(img_url)
            text = ocr_image(img_bytes)
        except Exception as e:
            print(f"[warn]   image OCR failed {img_url}: {e}", file=sys.stderr)
            continue

        if fmt == 'v2':
            daily_partial = parse_chart_text_v2(text, rank_group)
        else:
            daily_partial = parse_chart_text(text, rank_group)

        bucket = data.get(month_key, {}).get(t, {}).get('_d', {})
        if daily_partial and not alignment_ok(daily_partial, bucket):
            print(f"[warn]   img{idx} ({fmt}) 既存データと日付が合わないため不採用", file=sys.stderr)
            daily_partial = {}

        if daily_partial:
            n = merge_daily(data, month_key, t, daily_partial)
            print(f"[ocr]   img{idx} ({fmt}) group={rank_group[0]}-{rank_group[-1]}  parsed {len(daily_partial)} days", file=sys.stderr)
            total_days += n
        else:
            print(f"[warn]   img{idx} ({fmt}) parse yielded 0 days", file=sys.stderr)
            if DEBUG:
                print(f"[debug] === OCR raw text for img{idx} ===", file=sys.stderr)
                print(text, file=sys.stderr)
                print(f"[debug] === END ===", file=sys.stderr)
        time.sleep(0.5)

    return total_days


def main():
    data_path = Path(__file__).parent / 'data.json'
    existing = load_existing(data_path)
    data = existing.get('data', {})

    # 索引から記事を収集
    articles = []
    for page in range(1, INDEX_PAGES_TO_SCAN + 1):
        url = CATEGORY_URL if page == 1 else f"{CATEGORY_URL}/page/{page}"
        try:
            html = fetch(url).decode('utf-8', errors='ignore')
        except Exception as e:
            print(f"[warn] index page {page} fetch failed: {e}", file=sys.stderr)
            continue
        articles.extend(find_articles_on_index(html))
        time.sleep(1)

    seen = set()
    unique = []
    for year, month, t, url in articles:
        key = (year, month, t)
        if key in seen:
            continue
        seen.add(key)
        unique.append((year, month, t, url))

    print(f"[info] {len(unique)} articles to OCR", file=sys.stderr)

    total = 0
    processed = 0
    for year, month, t, url in unique:
        if LIMIT and processed >= LIMIT:
            print(f"[info] OCR_LIMIT={LIMIT} reached, stopping", file=sys.stderr)
            break
        total += process_article(year, month, t, url, data)
        processed += 1

    now = datetime.now(JST)
    existing['data'] = data
    existing['updated'] = now.strftime('%Y-%m-%d %H:%M JST (OCR)')

    with data_path.open('w', encoding='utf-8') as f:
        json.dump(existing, f, ensure_ascii=False, indent=2)

    print(f"[done] daily_days_merged={total}", file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
