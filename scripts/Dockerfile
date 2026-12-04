# 네이버 증권 투자 지표 조회 스크립트 (의존성 없음, 표준 라이브러리만 사용)
FROM python:3.13-slim

ENV TZ=Asia/Seoul \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY naver_stock.py .

RUN useradd --create-home --uid 1000 app \
    && mkdir /data && chown app:app /data
USER app

VOLUME /data

# 인자를 덧붙일 수 있습니다. 예: docker run ... naver-stock --code 000660
ENTRYPOINT ["python3", "naver_stock.py", "--out", "/data"]
