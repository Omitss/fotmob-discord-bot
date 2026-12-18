# FotMob 경기 일정 디스코드 봇

FotMob 데이터를 이용해 프리미어리그 20팀 전체의 앞으로 7일 경기 일정(리그·컵·유럽대항전)을
디스코드에서 보여 주는 봇입니다. 참가 팀은 FotMob 순위표에서 자동으로 불러오고,
주요 팀(아스날, 첼시, 맨유, 맨시티, 토트넘, 리버풀)은 팀 상징색 글자로 강조합니다
(디스코드 ANSI 코드블록이라 PC에서만 색이 보이고 모바일에서는 기본색으로 나옵니다).

## 명령어

| 명령어 | 설명 |
|---|---|
| `!일정` (예전 `!경기`, `!경기 일정`, `!경기일정`도 가능) | 앞으로 7일간 프리미어리그 20팀의 경기 일정을 한국시간(KST)으로 출력. 경기마다 메시지를 따로 보내므로 볼 경기에 직접 ⚽ 반응을 달아 표시 |
| `!승점` | 주요 6팀의 순위·경기·승·무·패·+/-(득점-실점)·득실·승점·기록(최근 리그 5경기)을 표 이미지로 출력 |
| `!도움말` (`!help`, `!명령어`) | 명령어 안내 |

## 설치

```bash
git clone <this-repo-url>
cd fotmob_bot
pip install -r requirements.txt
cp .env.example .env   # Windows: copy .env.example .env
```

`.env`에 디스코드 봇 토큰을 입력합니다.

```
DISCORD_TOKEN=your_discord_bot_token_here
```

## 실행

```bash
python bot.py
```

토큰 없이 결과만 터미널에서 확인하려면:

```bash
python bot.py --preview
```

## 주의

- 디스코드 개발자 포털 > Bot 탭에서 **Message Content Intent**를 켜야 합니다.
- FotMob의 비공식(비문서화) API를 사용합니다. 예고 없이 동작이 바뀌거나 막힐 수 있으며,
  개인 학습용으로만 사용하세요. FotMob과 관련이 없습니다.
