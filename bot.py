import asyncio
import functools
import io
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

import aiohttp
import discord
from discord.ext import commands
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont

load_dotenv()  # .env 파일을 읽어서 환경변수로 등록

LEAGUE_ID = 47  # FotMob 프리미어리그 ID. 이 리그 순위표에 있는 20팀 일정을 전부 불러옴

# 강조할 팀 (상징색 + 굵게). 팀 ID -> 한글 이름
FOCUS = {
    9825: "아스날",
    8455: "첼시",
    10260: "맨유",
    8456: "맨시티",
    8586: "토트넘",
    8650: "리버풀",
}

# 강조 팀 상징색 (디스코드 ```ansi 코드블록 글자색, PC에서만 보임)
# 쓸 수 있는 색: 30 회색, 31 빨강, 32 초록, 33 노랑, 34 파랑, 35 분홍, 36 청록, 37 흰색
TEAM_COLORS = {
    9825: 31,   # 아스날 - 빨강
    8455: 34,   # 첼시 - 파랑
    10260: 31,  # 맨유 - 빨강
    8456: 36,   # 맨시티 - 하늘색(청록)
    8586: 37,   # 토트넘 - 흰색
    8650: 31,   # 리버풀 - 빨강
}

# 나머지 팀 한글 이름 (없는 팀은 영어 그대로 나옴, 필요하면 계속 추가)
OTHERS = {
    8678: "본머스",
    10204: "브라이튼",
    8191: "번리",
    9826: "크리스탈 팰리스",
    8668: "에버턴",
    9879: "풀럼",
    10252: "애스턴 빌라",
    10203: "노팅엄 포레스트",
    10261: "뉴캐슬",
    8654: "웨스트햄",
    8602: "울버햄튼",
    8472: "선덜랜드",
    8463: "리즈",
    9937: "브렌트퍼드",
    9902: "입스위치",
    8667: "헐 시티",
    8669: "코번트리",
}
NAMES = {**OTHERS, **FOCUS}

# 대회 이름 줄임말 (없는 대회는 영어 그대로)
LEAGUES = {
    "Premier League": "EPL",
    "Champions League": "UCL",
    "Europa League": "UEL",
    "Conference League": "UECL",
    "FA Cup": "FA컵",
    "EFL Cup": "리그컵",
}

DAYS = 7
CACHE_SECONDS = 600  # 10분 동안은 다시 요청하지 않음
CONCURRENCY = 5  # 20팀 페이지를 한꺼번에 때리지 않도록 동시 요청 수 제한
CHECK = "⚽"  # 볼 경기 표시용 반응 (사용자가 직접 담)
WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"]
KST = timezone(timedelta(hours=9))
HEADERS = {"User-Agent": "Mozilla/5.0"}
TIMEOUT = aiohttp.ClientTimeout(total=15)
NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)

_cache = {"at": 0.0, "data": None, "table": None}  # data: 경기 id로 중복 제거한 경기 목록 (시간순)
_refresh_lock = asyncio.Lock()  # 캐시가 만료된 순간 명령어가 여러 개 와도 요청은 한 번만


class FetchError(Exception):
    """FotMob에서 데이터를 못 가져왔을 때"""


def kr(team: dict) -> str:
    """팀 한글 이름 반환 (매핑에 없으면 영어 이름 그대로)"""
    return NAMES.get(int(team["id"])) or team["name"]


def is_focus(team: dict) -> bool:
    return int(team["id"]) in FOCUS


def colored(team: dict) -> str:
    """강조 팀은 상징색 + 굵게 (ANSI 코드)"""
    tid = int(team["id"])
    if tid not in FOCUS:
        return kr(team)
    return f"\u001b[1;{TEAM_COLORS.get(tid, 37)}m{kr(team)}\u001b[0m"


def kickoff(m: dict) -> datetime:
    """경기 시작 시각 (refresh 때 한 번만 파싱해서 저장해 둔 값)"""
    return m["_kickoff"]


async def fetch_page_props(session: aiohttp.ClientSession, url: str) -> dict:
    """FotMob 페이지 HTML의 __NEXT_DATA__ 에서 pageProps 꺼내기
    (예전 /api/matches 는 404, /api/data/* 는 인증 필요라서 이 방식 사용)"""
    async with session.get(url, headers=HEADERS) as resp:
        if resp.status != 200:
            raise FetchError(f"{url} -> HTTP {resp.status}")
        html = await resp.text()

    m = NEXT_DATA.search(html)
    if not m:
        raise FetchError(f"{url} -> __NEXT_DATA__ 없음 (페이지 구조 변경?)")
    try:
        return json.loads(m.group(1))["props"]["pageProps"]
    except (KeyError, TypeError, ValueError) as e:
        raise FetchError(f"{url} -> 데이터 구조 변경: {e!r}")


async def fetch_league_table(session: aiohttp.ClientSession) -> list:
    """리그 순위표 (팀별 경기/승/무/패/득실/승점). 참가 팀 목록도 여기서 뽑음 (승격/강등 자동 반영)"""
    url = f"https://www.fotmob.com/leagues/{LEAGUE_ID}/overview"
    props = await fetch_page_props(session, url)
    try:
        rows = props["table"][0]["data"]["table"]["all"]
        for r in rows:
            int(r["id"])
        return rows
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise FetchError(f"{url} -> 순위표 구조 변경: {e!r}")


async def fetch_team(session: aiohttp.ClientSession, sem: asyncio.Semaphore, team_id: int) -> list:
    """팀 페이지에 들어 있는 시즌 전체 일정 (리그 + 컵대회 + 유럽대항전)"""
    url = f"https://www.fotmob.com/teams/{team_id}/fixtures"
    async with sem:
        props = await fetch_page_props(session, url)
    try:
        return props["fallback"][f"team-{team_id}"]["fixtures"]["allFixtures"]["fixtures"]
    except (KeyError, TypeError) as e:
        raise FetchError(f"{url} -> 데이터 구조 변경: {e!r}")


def _expired() -> bool:
    return _cache["data"] is None or time.monotonic() - _cache["at"] > CACHE_SECONDS


async def refresh():
    """순위표 + 20팀 일정을 받아 캐시에 저장 (10분 지나야 다시 요청)"""
    if not _expired():
        return
    async with _refresh_lock:
        if not _expired():  # 기다리는 동안 다른 명령어가 이미 새로 받아 옴
            return
        async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
            try:
                table = await fetch_league_table(session)
                team_ids = [int(t["id"]) for t in table]
            except (FetchError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                # 순위표를 못 읽으면 이름표에 있는 팀으로 대신 진행 (!승점은 실패 안내)
                print(f"[fotmob] {e!r} -> 저장된 팀 목록으로 대체")
                table = None
                team_ids = list(NAMES)
            sem = asyncio.Semaphore(CONCURRENCY)
            results = await asyncio.gather(
                *[fetch_team(session, sem, tid) for tid in team_ids], return_exceptions=True
            )
        errors = [r for r in results if isinstance(r, BaseException)]
        for e in errors:
            print(f"[fotmob] {e!r}")
        if len(errors) == len(results):  # 전부 실패했을 때만 에러 (일부 실패는 있는 것만 보여줌)
            raise FetchError("모든 팀 요청 실패")
        # 리그 팀끼리 붙는 경기는 양쪽 팀 페이지에 다 있으니 id로 중복 제거 + 시간 파싱은 여기서 한 번만
        matches = {}
        for r in results:
            if isinstance(r, BaseException):
                continue
            for m in r:
                if m["id"] not in matches:
                    m["_kickoff"] = datetime.fromisoformat(m["status"]["utcTime"].replace("Z", "+00:00"))
                    matches[m["id"]] = m
        _cache["data"] = sorted(matches.values(), key=kickoff)
        _cache["table"] = table
        _cache["at"] = time.monotonic()


async def get_fixtures(days: int = DAYS) -> list:
    await refresh()
    # 한국시간 기준 오늘 0시 ~ (days)일 뒤 0시 직전까지 (embed 상단 날짜 범위와 맞춤)
    today = datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    until = today + timedelta(days=days)
    # 캐시는 이미 중복 제거 + 시간순 정렬돼 있음
    return [
        m for m in _cache["data"]
        if kickoff(m) < until and not (m["status"].get("finished") or m["status"].get("cancelled"))
    ]


def match_line(m: dict) -> str:
    """경기 한 줄 (날짜 + 시간 + 팀, 주요 팀은 ANSI 색)"""
    dt = kickoff(m).astimezone(KST)
    league = m.get("tournament", {}).get("name", "")
    tag = f" · {LEAGUES.get(league, league)}" if league else ""
    live = "🔴 " if m["status"].get("started") else ""
    when = f"{dt.month}/{dt.day}({WEEKDAYS[dt.weekday()]}) {dt:%H:%M}"
    return f"{live}{when} {colored(m['home'])} vs {colored(m['away'])}{tag}"


def match_message(m: dict) -> str:
    """경기 한 개짜리 메시지. 사용자가 볼 경기에 직접 ⚽ 반응을 달아 표시"""
    return f"```ansi\n{match_line(m)}\n```"


def build_header(fixtures: list) -> discord.Embed:
    """일정 맨 위 안내 embed (경기 목록은 아래에 한 경기씩 따로 보냄)"""
    today = datetime.now(KST)
    end = today + timedelta(days=DAYS - 1)
    embed = discord.Embed(
        title="⚽ 이번 주 경기 일정",
        description=(
            f"{today:%m/%d} ~ {end:%m/%d} · 한국시간 기준\n"
            f"볼 경기에 {CHECK} 반응을 달아 주세요."
        ),
        color=0xDB0007,
    )
    embed.set_footer(text=f"데이터: FotMob · 경기 {len(fixtures)}개")
    return embed


async def schedule() -> tuple:
    """명령어/미리보기 공용: (안내 embed, 경기 목록). 실패하면 안내 embed와 빈 목록"""
    try:
        fixtures = await get_fixtures(DAYS)
    except (FetchError, aiohttp.ClientError, asyncio.TimeoutError) as e:
        print(f"[fotmob] {e!r}")
        return discord.Embed(
            title="⚠️ 일정을 불러오지 못했어요",
            description="FotMob 응답이 없거나 구조가 바뀌었어요. 잠시 후 다시 시도해 주세요.",
            color=0x808080,
        ), []
    if not fixtures:
        return discord.Embed(
            title="⚽ 이번 주 경기 일정",
            description=f"앞으로 {DAYS}일 안에 프리미어리그 팀 경기가 없어요.",
            color=0x808080,
        ), []
    return build_header(fixtures), fixtures


FORM_COUNT = 5  # 기록: 최근 리그 경기 수

# 순위표 이미지용 팀 색 (RGB). 어두운 배경에서 읽히도록 약간 밝게 조정한 상징색
TEAM_RGB = {
    9825: (239, 1, 7),      # 아스날 - 빨강
    8455: (61, 123, 224),   # 첼시 - 파랑
    10260: (218, 41, 28),   # 맨유 - 빨강
    8456: (108, 171, 221),  # 맨시티 - 하늘색
    8586: (235, 235, 245),  # 토트넘 - 흰색
    8650: (200, 16, 46),    # 리버풀 - 빨강
}
FORM_RGB = {"승": (0, 168, 89), "무": (120, 124, 130), "패": (221, 53, 53)}

# 한글 글꼴 후보 (윈도우: 맑은 고딕 / 리눅스: 나눔고딕). 없으면 글자 목록으로 대신 보냄
FONT_CANDIDATES = [
    ("C:/Windows/Fonts/malgun.ttf", "C:/Windows/Fonts/malgunbd.ttf"),
    ("/usr/share/fonts/truetype/nanum/NanumGothic.ttf", "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf"),
]


def recent_forms(team_ids) -> dict:
    """팀별 최근 리그 경기 결과 {팀 ID: ['승', '무', '패', ...]} (오래된 것 -> 최근 순)
    캐시를 한 번만 훑어서 여러 팀을 같이 계산 (캐시는 이미 시간순)"""
    games = {tid: [] for tid in team_ids}
    for m in _cache["data"] or []:
        if not m["status"].get("finished") or m.get("tournament", {}).get("leagueId") != LEAGUE_ID:
            continue
        for side in ("home", "away"):
            tid = int(m[side]["id"])
            if tid in games:
                games[tid].append(m)
    forms = {}
    for tid, ms in games.items():
        form = []
        for m in ms[-FORM_COUNT:]:
            home, away = m["home"].get("score"), m["away"].get("score")
            if home is None or away is None:
                continue
            mine, theirs = (home, away) if int(m["home"]["id"]) == tid else (away, home)
            form.append("승" if mine > theirs else "무" if mine == theirs else "패")
        forms[tid] = form
    return forms


def standings_rows() -> list:
    """주요 6팀 순위표 행 (순위 높은 팀부터)"""
    forms = recent_forms(FOCUS)
    rows = []
    for r in sorted((r for r in _cache["table"] if int(r["id"]) in FOCUS), key=lambda r: r["idx"]):
        tid = int(r["id"])
        rows.append({
            "id": tid,
            "순위": str(r["idx"]),
            "팀": FOCUS[tid],
            "경기": str(r["played"]),
            "승": str(r["wins"]),
            "무": str(r["draws"]),
            "패": str(r["losses"]),
            "+/-": r["scoresStr"],
            "득실": f"{r['goalConDiff']:+d}",
            "승점": str(r["pts"]),
            "기록": forms[tid],
        })
    return rows


S = 2  # 순위표 이미지를 2배로 그려서 선명하게


@functools.cache
def load_fonts():
    """(보통, 굵게, 작은 굵게) 글꼴. 처음 한 번만 찾고 읽어 둠. 한글 글꼴이 없으면 None"""
    for regular, bold in FONT_CANDIDATES:
        if os.path.exists(regular) and os.path.exists(bold):
            return (
                ImageFont.truetype(regular, 15 * S),
                ImageFont.truetype(bold, 15 * S),
                ImageFont.truetype(bold, 12 * S),
            )
    return None


def render_standings(rows: list, fonts: tuple) -> io.BytesIO:
    """순위표를 PNG로 그림 (칸마다 위치를 픽셀로 잡아서 기기/글꼴 상관없이 딱 맞음)"""
    regular, bold, small = fonts

    # (제목, 칸 너비, 정렬)
    cols = [("순위", 44, "c"), ("팀", 92, "l"), ("경기", 44, "c"), ("승", 36, "c"), ("무", 36, "c"),
            ("패", 36, "c"), ("+/-", 62, "c"), ("득실", 50, "c"), ("승점", 50, "c"),
            ("기록", FORM_COUNT * 26 + 8, "l")]
    pad_x, head_h, row_h = 16, 36, 40
    width = pad_x * 2 + sum(w for _, w, _ in cols)
    height = head_h + row_h * len(rows) + 8

    bg, line, head_fg, fg = (43, 45, 49), (64, 66, 72), (160, 164, 172), (230, 232, 236)
    img = Image.new("RGB", (width * S, height * S), bg)
    d = ImageDraw.Draw(img)

    def text(x, w, y, h, s, font, color, align):
        box = d.textbbox((0, 0), s, font=font)
        tw, th = box[2] - box[0], box[3] - box[1]
        tx = x + (w * S - tw) / 2 if align == "c" else x + 6 * S
        ty = y + (h * S - th) / 2 - box[1]
        d.text((tx, ty), s, font=font, fill=color)

    # 머리줄
    x = pad_x * S
    for title, w, align in cols:
        text(x, w, 0, head_h, title, small, head_fg, align)
        x += w * S
    d.line([(pad_x * S, head_h * S), ((width - pad_x) * S, head_h * S)], fill=line, width=S)

    # 팀별 줄
    for i, r in enumerate(rows):
        y = (head_h + row_h * i) * S
        color = TEAM_RGB.get(r["id"], fg)
        d.rectangle([pad_x * S, y + 8 * S, pad_x * S + 4 * S, y + (row_h - 8) * S], fill=color)
        x = pad_x * S
        for title, w, align in cols:
            if title == "기록":
                for j, res in enumerate(r["기록"]):
                    bx, by = x + 6 * S + j * 26 * S, y + 9 * S
                    d.rounded_rectangle([bx, by, bx + 22 * S, by + 22 * S], radius=5 * S, fill=FORM_RGB[res])
                    text(bx, 22, by, 22, res, small, (255, 255, 255), "c")
            elif title == "팀":
                text(x, w, y, row_h, r[title], bold, color, align)
            else:
                font = bold if title == "승점" else regular
                text(x, w, y, row_h, r[title], font, fg, align)
            x += w * S
        if i < len(rows) - 1:
            yy = y + row_h * S
            d.line([(pad_x * S, yy), ((width - pad_x) * S, yy)], fill=line, width=S)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def standings_text(rows: list) -> str:
    """글꼴이 없을 때 대신 보내는 글자 목록 (칸 맞춤이 필요 없는 형태)"""
    lines = [
        f"**{r['순위']}위 {r['팀']}** · {r['경기']}경기 {r['승']}승 {r['무']}무 {r['패']}패 · "
        f"{r['+/-']} · 득실 {r['득실']} · **{r['승점']}점** · {''.join(r['기록']) or '-'}"
        for r in rows
    ]
    return "\n".join(lines)


STANDINGS_TITLE = f"**🏆 프리미어리그 주요 팀 순위** (기록: 최근 리그 {FORM_COUNT}경기, 왼쪽이 오래된 경기)"


async def standings() -> tuple:
    """!승점 결과 (글, 이미지 또는 None). 실패하면 안내 문구만"""
    try:
        await refresh()
    except (FetchError, aiohttp.ClientError, asyncio.TimeoutError) as e:
        print(f"[fotmob] {e!r}")
    if not _cache["table"]:
        return "⚠️ 순위표를 불러오지 못했어요. 잠시 후 다시 시도해 주세요.", None
    try:
        rows = standings_rows()
    except (KeyError, TypeError, ValueError) as e:
        print(f"[fotmob] 순위표 구조 변경: {e!r}")
        return "⚠️ 순위표 구조가 바뀌어서 보여 줄 수 없어요.", None
    fonts = load_fonts()
    if not fonts:
        print("[standings] 한글 글꼴이 없어 글자 목록으로 보냄")
        return f"{STANDINGS_TITLE}\n{standings_text(rows)}", None
    # 이미지 그리기는 CPU 작업이라 별도 스레드에서 (그동안 봇이 다른 명령어에 응답 가능)
    return STANDINGS_TITLE, await asyncio.to_thread(render_standings, rows, fonts)


intents = discord.Intents.default()
intents.message_content = True  # 개발자 포털에서도 Message Content Intent 켜야 함
bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    help_command=None,  # 기본 help를 끄고 아래 커스텀 도움말 사용
    activity=discord.Activity(
        type=discord.ActivityType.playing, name="명령어 정리 : !일정, !승점"
    ),
)


@bot.event
async def on_ready():
    print(f"로그인 완료: {bot.user}")


@bot.command(name="일정", aliases=["경기", "경기일정"])
async def match_cmd(ctx, sub: str = None):
    """!일정 (예전 !경기, !경기 일정, !경기일정도 같은 일정 출력)"""
    if sub not in (None, "일정"):
        await ctx.send("사용법: `!일정`")
        return
    async with ctx.typing():
        embed, fixtures = await schedule()
    await ctx.send(embed=embed)

    # 경기마다 메시지를 따로 보냄. 반응은 봇이 달지 않고 사용자가 볼 경기에만 직접 ⚽
    for m in fixtures:
        await ctx.send(match_message(m))

    # 다음 채팅과 구분되도록 끝 표시 (경기가 없거나 실패했을 땐 생략)
    if fixtures:
        await ctx.send(f"━━━━━━━━ 일정 끝 · 경기 {len(fixtures)}개 ━━━━━━━━")


@bot.command(name="승점")
async def standings_cmd(ctx):
    """주요 6팀의 경기/승/무/패/+/-/득실/승점/기록"""
    async with ctx.typing():
        text, image = await standings()
    if image:
        await ctx.send(text, file=discord.File(image, filename="standings.png"))
    else:
        await ctx.send(text)


@bot.command(name="도움말", aliases=["help", "명령어"])
async def help_cmd(ctx):
    """사용할 수 있는 명령어 안내"""
    embed = discord.Embed(
        title="📖 도움말",
        description="사용할 수 있는 명령어예요.",
        color=0x3498DB,
    )
    embed.add_field(name="!일정", value="앞으로 7일 프리미어리그 경기 일정 (주요 6팀은 색으로 강조)", inline=False)
    embed.add_field(name="!승점", value="주요 6팀 순위표 (경기·승무패·득실·승점·최근 5경기)", inline=False)
    embed.add_field(name="!도움말", value="이 도움말 보기 (`!help`, `!명령어`도 가능)", inline=False)
    await ctx.send(embed=embed)


def print_embed(embed: discord.Embed):
    """토큰 없이 터미널에서 결과 확인용"""
    print(f"\n{embed.title}\n{embed.description or ''}\n")
    for f in embed.fields:
        print(f.name)
        print(f.value, end="\n\n")
    if embed.footer.text:
        print(f"-- {embed.footer.text}")


async def preview():
    """토큰 없이 일정 + 순위표를 터미널에 출력 (이벤트 루프 하나에서 캐시 공유)"""
    embed, fixtures = await schedule()
    print_embed(embed)
    for m in fixtures:
        print(match_message(m))
    return await standings()


if __name__ == "__main__":
    if "--preview" in sys.argv:
        sys.stdout.reconfigure(encoding="utf-8")
        text, image = asyncio.run(preview())
        print("\n" + text)
        if image:
            path = os.path.join(tempfile.gettempdir(), "fotmob_standings_preview.png")
            with open(path, "wb") as f:
                f.write(image.getvalue())
            print(f"(순위표 이미지 저장: {path})")
    else:
        token = os.getenv("DISCORD_TOKEN")
        if not token or token == "your_discord_bot_token_here":
            raise SystemExit(
                "DISCORD_TOKEN이 없습니다. .env에 토큰을 넣거나, "
                "토큰 없이 결과만 보려면: python bot.py --preview"
            )
        bot.run(token)
